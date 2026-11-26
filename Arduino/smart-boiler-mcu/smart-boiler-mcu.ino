/*
 * CAPUEE Smart Water Boiler - ESP32 Data Sender & Relay Actuator
 * ---------------------------------------------------------------
 * Follows the UPC CAPUEE course communication style:
 *   - ESP32 -> PC (every ~5s at 115200 bps):  T_water;filteredIrms;relay_state\n
 *   - PC -> ESP32 (single ASCII char):        'H' (Relay ON) or 'L' (Relay OFF)
 *
 * Reuses:
 *   - ADS1115 I2C 16-bit ADC + 1ms RMS current loop from current-measure.ino
 *   - Analog temperature probe read on A0 from lc2.ino (or optional DS18B20)
 *
 * Safety:
 *   - Unconditional C++ hard cutoff: forces RELAY OFF if T_water >= T_HARD_CUTOFF_C
 *   - 60-second USB serial watchdog: turns RELAY OFF if PC host stops sending commands
 */

#include <Wire.h>

// =========================================================================
// HARDWARE CONFIGURATION (Select FireBeetle-ESP32 in Tools -> Board -> esp32)
// =========================================================================
#define ADS1115_ADDRESS   0x48
#define RELAY_PIN         D0      // 5V/230V Relay control pin (Normally Open)
#define T_SENSOR_PIN      A0      // Analog temperature probe pin (from lc2.ino)

// Set to 1 if using a waterproof digital DS18B20 probe on D2 instead of analog A0
// (Requires OneWire + DallasTemperature libraries installed in Arduino IDE)
#define USE_DS18B20       0
#if USE_DS18B20
  #include <OneWire.h>
  #include <DallasTemperature.h>
  #define ONE_WIRE_BUS    D2
  OneWire oneWire(ONE_WIRE_BUS);
  DallasTemperature ds18b20(&oneWire);
#endif

// Relay logic (Normally Open wiring: HIGH energizes coil -> closes 230V circuit)
#define RELAY_ON          HIGH
#define RELAY_OFF         LOW

// Hardware thermal safety & USB watchdog limits
const double T_HARD_CUTOFF_C       = 95.0;   // Unconditional kettle safety limit (°C)
const double T_SENSOR_MIN_VALID_C  = 0.0;    // Detect disconnected sensor fault
const unsigned long WATCHDOG_MS    = 60000;  // 60s timeout if PC stops responding

// Current sensor calibration (SCT-013-030: 30A / 1V, midpoint offset ~1.64V)
const double V_OFFSET_CALIB        = 1.64;   // Calibrate at 0A load
const double CT_AMPS_PER_VOLT      = 30.0;   // 30A per 1V shunt output
const double GRID_FREQ_HZ          = 50.0;   // European mains frequency

// Analog temperature calibration (from Data_acquisition_actuation.pdf slide 13)
const double T_ANALOG_OFFSET_C     = 0.0;    // Adjust empirically against reference thermometer

// =========================================================================
// RUNTIME STATE VARIABLES
// =========================================================================
byte writeBuf[3];
unsigned long time_ant_us          = 0;
double quadratic_sum_rms           = 0.0;
int quadratic_sum_counter          = 0;
double accumulated_current         = 0.0;
int accumulated_counter            = 0;

int current_relay_state            = 0;      // 0 = OFF, 1 = ON
int requested_relay_state          = 0;      // Last command received from Python PC
unsigned long last_pc_cmd_ms       = 0;      // Watchdog timestamp

// =========================================================================
// HELPER FUNCTIONS (Divide et impera)
// =========================================================================
void config_i2c() {
  Wire.begin();
  writeBuf[0] = 1;           // Config register
  writeBuf[1] = 0b11010010;  // AIN1 & GND, ±4.096V PGA, Continuous conversion mode
  writeBuf[2] = 0b11100101;  // 860 SPS data rate

  Wire.beginTransmission(ADS1115_ADDRESS);
  Wire.write(writeBuf[0]);
  Wire.write(writeBuf[1]);
  Wire.write(writeBuf[2]);
  Wire.endTransmission();
  delay(200);
}

float read_ads_voltage() {
  Wire.beginTransmission(ADS1115_ADDRESS);
  Wire.write(0x00);  // Conversion register
  Wire.endTransmission();

  Wire.requestFrom(ADS1115_ADDRESS, 2);
  if (Wire.available() < 2) {
    return V_OFFSET_CALIB;  // Safe zero-current fallback if I2C glitch
  }
  int16_t raw = (Wire.read() << 8) | Wire.read();
  return raw * 4.096f / 32768.0f;
}

double read_water_temperature() {
#if USE_DS18B20
  ds18b20.requestTemperatures();
  double tempC = ds18b20.getTempCByIndex(0);
  return tempC;
#else
  // Average 10 quick analog reads to reduce ESP32 ADC noise
  long adc_sum = 0;
  for (int i = 0; i < 10; i++) {
    adc_sum += analogRead(T_SENSOR_PIN);
  }
  double adc_avg = adc_sum / 10.0;
  double v_sens = adc_avg * 3.3 / 4095.0;
  double tempC = (v_sens / 0.01) + T_ANALOG_OFFSET_C;
  return tempC;
#endif
}

void apply_relay_with_safety(double t_water_c) {
  unsigned long now_ms = millis();
  bool watchdog_expired = (last_pc_cmd_ms == 0) || ((now_ms - last_pc_cmd_ms) > WATCHDOG_MS);
  bool sensor_fault = (t_water_c < T_SENSOR_MIN_VALID_C) || (t_water_c > 120.0);
  bool over_temp = (t_water_c >= T_HARD_CUTOFF_C);

  if (over_temp || sensor_fault || watchdog_expired) {
    current_relay_state = 0;
    digitalWrite(RELAY_PIN, RELAY_OFF);
  } else {
    current_relay_state = requested_relay_state;
    digitalWrite(RELAY_PIN, current_relay_state ? RELAY_ON : RELAY_OFF);
  }
}

void handle_incoming_serial() {
  while (Serial.available() > 0) {
    char cmd = Serial.read();
    if (cmd == 'H' || cmd == 'h') {
      requested_relay_state = 1;
      last_pc_cmd_ms = millis();
    } else if (cmd == 'L' || cmd == 'l') {
      requested_relay_state = 0;
      last_pc_cmd_ms = millis();
    }
  }
}

// =========================================================================
// SETUP
// =========================================================================
void setup() {
  Serial.begin(115200);
  config_i2c();

#if USE_DS18B20
  ds18b20.begin();
#endif

  pinMode(RELAY_PIN, OUTPUT);
  digitalWrite(RELAY_PIN, RELAY_OFF);
  current_relay_state = 0;
  requested_relay_state = 0;
  time_ant_us = micros();
}

// =========================================================================
// MAIN NON-BLOCKING LOOP (1ms RMS Sampling + 5s Serial Frame)
// =========================================================================
void loop() {
  // 1. Check incoming PC commands ('H' / 'L') continuously
  handle_incoming_serial();

  // 2. Sample instantaneous current every 1 ms (20 samples = 1 power cycle at 50 Hz)
  unsigned long act_time_us = micros();
  unsigned long dif_time_us = act_time_us - time_ant_us;

  if (dif_time_us >= 1000) {
    time_ant_us = act_time_us;
    double v_inst = read_ads_voltage() - V_OFFSET_CALIB;
    double i_inst = v_inst * CT_AMPS_PER_VOLT;
    quadratic_sum_rms += i_inst * i_inst * (dif_time_us / 1000000.0);
    quadratic_sum_counter++;
  }

  // 3. Every 20 samples (~20 ms = 1 AC cycle), compute single-cycle I_rms
  if (quadratic_sum_counter >= 20) {
    double i_rms = sqrt(GRID_FREQ_HZ * quadratic_sum_rms);
    quadratic_sum_rms = 0.0;
    quadratic_sum_counter = 0;

    if (i_rms < 0.1) {
      i_rms = 0.0;  // Suppress ADC noise floor
    }
    accumulated_current += i_rms;
    accumulated_counter++;
  }

  // 4. Every 250 AC cycles (~5 seconds), read temp, enforce safety, and send telemetry frame
  if (accumulated_counter >= 250) {
    double filtered_irms = accumulated_current / accumulated_counter;
    accumulated_current = 0.0;
    accumulated_counter = 0;

    double t_water = read_water_temperature();
    apply_relay_with_safety(t_water);

    // Course semicolon-separated format: T_water;I_rms;relay_state\n
    Serial.print(t_water, 2);
    Serial.print(";");
    Serial.print(filtered_irms, 3);
    Serial.print(";");
    Serial.println(current_relay_state);
  }
}
