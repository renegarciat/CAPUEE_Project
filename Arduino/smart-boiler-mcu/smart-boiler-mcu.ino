/*
 * CAPUEE Smart Water Boiler - ESP32 Data Sender & Relay Actuator
 * ---------------------------------------------------------------
 * Follows the UPC CAPUEE course communication style:
 *   - ESP32 -> PC (every ~5s at 115200 bps):  T_water;filteredIrms;relay_state;T_amb\n
 *   - PC -> ESP32 (single ASCII char):        'H' (Relay ON) or 'L' (Relay OFF)
 *
 * Sensors:
 *   - DS18B20 waterproof probe on D2 (4.7 kOhm pull-up to 3.3V) -> T_water (submerged)
 *   - LM35 on ADS1115 channel A0                                -> T_amb (room air)
 *   - SCT-013-030 CT clamp on ADS1115 channel A1                -> I_rms (heater current)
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
#define RELAY_PIN         D7      // Do NOT use D0/D1 with USB Serial (on FireBeetle-ESP32, D0=RX0, D1=TX0!)
#define T_SENSOR_PIN      A0      // Analog temperature probe pin (from lc2.ino)

// Temperature sensor configuration:
//   - Water temperature (submerged): Waterproof digital DS18B20 probe on D2 (USE_DS18B20 = 1)
//     (Requires OneWire + DallasTemperature libraries + 4.7 kOhm pull-up between DATA and 3.3V)
//   - Ambient room temperature: Existing LM35 on ADS1115 channel A0 (USE_ADS1115_AMBIENT = 1)
#define USE_TEMP_SENSOR     1
#define USE_DS18B20         1
#define USE_ADS1115_AMBIENT 1
#define ADS1115_TEMP_CH     0       // ADS1115 channel for ambient LM35: 0=A0 (A1 is SCT-013 CT)
#define ADS1115_CT_CH       1       // ADS1115 channel for SCT-013 current transformer (A1)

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
const double T_HARD_CUTOFF_C       = 80.0;   // Unconditional kettle safety limit (°C) — protects DS18B20 probe cable
const double T_SENSOR_MIN_VALID_C  = 0.0;    // Detect disconnected sensor fault
const unsigned long WATCHDOG_MS    = 60000;  // 60s timeout if PC stops responding

// Current sensor calibration (SCT-013-030: 30A / 1V, auto-zeroed DC midpoint ~1.64V)
const double V_OFFSET_CALIB        = 1.64;   // Nominal midpoint reference (actual DC bias is subtracted live)
const double CT_AMPS_PER_VOLT      = 30.0;   // 30A per 1V shunt output
const double I_NOISE_FLOOR_A       = 0.15;   // Clamp tiny residual ADC / breadboard hum below 0.15A to 0.0A
const int SAMPLES_PER_RMS_BLOCK    = 500;    // ~0.5s block (~25 full 50Hz cycles) for exact live DC removal
const int BLOCKS_PER_FRAME         = 10;     // 10 x 0.5s = ~5s telemetry frame

// Analog temperature calibration (from Data_acquisition_actuation.pdf slide 13)
const double T_ANALOG_OFFSET_C     = 0.0;    // Adjust empirically against reference thermometer

// =========================================================================
// RUNTIME STATE VARIABLES
// =========================================================================
byte writeBuf[3];
unsigned long time_ant_us          = 0;
double block_sum_x_dt              = 0.0;
double block_sum_x2_dt             = 0.0;
double block_sum_dt                = 0.0;
int block_sample_counter           = 0;
double accumulated_current         = 0.0;
int accumulated_counter            = 0;

int current_relay_state            = 0;      // 0 = OFF, 1 = ON
int requested_relay_state          = 0;      // Last command received from Python PC
unsigned long last_pc_cmd_ms       = 0;      // Watchdog timestamp
double last_t_water_c              = 25.0;   // Latest measured water temperature (°C)

// =========================================================================
// HELPER FUNCTIONS (Divide et impera)
// =========================================================================
void select_ads1115_channel(uint8_t channel) {
  // MUX bits [14:12]: 100=AIN0, 101=AIN1, 110=AIN2, 111=AIN3; PGA=001 (±4.096V); MODE=0 (Continuous)
  uint8_t mux_bits = (0b100 | (channel & 0x03)) << 4;
  writeBuf[0] = 1;                       // Config register
  writeBuf[1] = 0b10000010 | mux_bits;   // Single-ended AINx vs GND, ±4.096V, Continuous
  writeBuf[2] = 0b11100101;              // 860 SPS data rate

  Wire.beginTransmission(ADS1115_ADDRESS);
  Wire.write(writeBuf[0]);
  Wire.write(writeBuf[1]);
  Wire.write(writeBuf[2]);
  Wire.endTransmission();
}

void config_i2c() {
  Wire.begin();
  select_ads1115_channel(ADS1115_CT_CH);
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

double read_lm35_ads1115() {
  // Switch ADS1115 momentarily from CT channel (A1) to LM35 channel (A0)
  select_ads1115_channel(ADS1115_TEMP_CH);
  delay(5);  // Wait >2 conversion periods at 860 SPS (1.16 ms/sample) for settled reading

  double v_sum = 0.0;
  for (int i = 0; i < 5; i++) {
    v_sum += read_ads_voltage();
    delay(2);
  }
  double v_lm35 = v_sum / 5.0;

  // Switch ADS1115 right back to SCT-013 current channel (A1)
  select_ads1115_channel(ADS1115_CT_CH);
  delay(5);

  // LM35 outputs 10 mV per °C (0.01 V/°C) with zero dead-zone on ADS1115
  return (v_lm35 / 0.01) + T_ANALOG_OFFSET_C;
}

double read_water_temperature() {
#if !USE_TEMP_SENSOR
  return 25.0;
#elif USE_DS18B20
  ds18b20.requestTemperatures();
  double tempC = ds18b20.getTempCByIndex(0);
  // Reset RMS loop timer after DS18B20 conversion (~750 ms) so next dt_s stays accurate
  time_ant_us = micros();
  return tempC;
#elif USE_ADS1115_AMBIENT
  double tempC = read_lm35_ads1115();
  time_ant_us = micros();
  return tempC;
#else
  long adc_sum = 0;
  for (int i = 0; i < 10; i++) {
    adc_sum += analogRead(T_SENSOR_PIN);
  }
  double adc_avg = adc_sum / 10.0;
  double v_sens = adc_avg * 3.3 / 4095.0;
  return (v_sens / 0.01) + T_ANALOG_OFFSET_C;
#endif
}

double read_ambient_temperature() {
#if USE_ADS1115_AMBIENT
  double tempC = read_lm35_ads1115();
  time_ant_us = micros();
  return tempC;
#else
  return 21.0;  // Default room temperature fallback if no ambient sensor is wired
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
  bool got_cmd = false;
  while (Serial.available() > 0) {
    char cmd = Serial.read();
    if (cmd == 'H' || cmd == 'h') {
      requested_relay_state = 1;
      last_pc_cmd_ms = millis();
      got_cmd = true;
    } else if (cmd == 'L' || cmd == 'l') {
      requested_relay_state = 0;
      last_pc_cmd_ms = millis();
      got_cmd = true;
    }
  }
  if (got_cmd) {
    // React immediately to Python / Telegram commands instead of waiting 5 seconds
    apply_relay_with_safety(last_t_water_c);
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

  // 2. Sample instantaneous CT voltage every 1 ms and accumulate time-weighted AC variance
  unsigned long act_time_us = micros();
  unsigned long dif_time_us = act_time_us - time_ant_us;

  if (dif_time_us >= 1000) {
    time_ant_us = act_time_us;
    double dt_s = dif_time_us / 1000000.0;
    double v_rel = read_ads_voltage() - V_OFFSET_CALIB;
    block_sum_dt += dt_s;
    block_sum_x_dt += v_rel * dt_s;
    block_sum_x2_dt += v_rel * v_rel * dt_s;
    block_sample_counter++;
  }

  // 3. Every 500 samples (~0.5 s = ~25 AC cycles), remove live DC bias drift and compute AC I_rms
  if (block_sample_counter >= SAMPLES_PER_RMS_BLOCK) {
    double mean_v = (block_sum_dt > 0.0) ? (block_sum_x_dt / block_sum_dt) : 0.0;
    double var_v = (block_sum_dt > 0.0) ? ((block_sum_x2_dt / block_sum_dt) - (mean_v * mean_v)) : 0.0;
    double v_rms_ac = (var_v > 0.0) ? sqrt(var_v) : 0.0;
    double i_rms = v_rms_ac * CT_AMPS_PER_VOLT;

    block_sum_x_dt = 0.0;
    block_sum_x2_dt = 0.0;
    block_sum_dt = 0.0;
    block_sample_counter = 0;

    if (i_rms < I_NOISE_FLOOR_A) {
      i_rms = 0.0;  // Suppress residual ADC / 50Hz hum floor
    }
    accumulated_current += i_rms;
    accumulated_counter++;
  }

  // 4. Every 10 blocks (~5 seconds), read temp, enforce safety, and send telemetry frame
  if (accumulated_counter >= BLOCKS_PER_FRAME) {
    double filtered_irms = accumulated_current / accumulated_counter;
    accumulated_current = 0.0;
    accumulated_counter = 0;

    double t_water = read_water_temperature();
    double t_amb = read_ambient_temperature();
    last_t_water_c = t_water;
    apply_relay_with_safety(t_water);

    // Course semicolon-separated format: T_water;I_rms;relay_state;T_amb\n
    Serial.print(t_water, 2);
    Serial.print(";");
    Serial.print(filtered_irms, 3);
    Serial.print(";");
    Serial.print(current_relay_state);
    Serial.print(";");
    Serial.println(t_amb, 2);
  }
}
