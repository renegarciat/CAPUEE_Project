# Smart Thermal Storage: Boiler Prototype & Edge-AI Architecture

## 1. Project Concept

Traditional domestic boilers boilers use simple mechanical thermostats that turn the heating element on whenever the water temperature drops below a fixed threshold, and turn off once a certain temperature is reached.

This project proposes an intelligent thermal storage controller. **The concept is simple:** we treat the water tank as a thermal battery. When electricity prices on the grid are lower than average (such as during midday solar peaks), our system actively pre-heats the water to a higher target temperature. Later in the evening, when grid demand spikes and electricity prices increase, the controller lowers the temperature threshold to a safe comfort minimum and keeps the relay off. The tank coasts on the stored thermal energy, allowing the user to have a warm shower during peak hours without consuming expensive electricity.
<!-- <img src="image-1.png" alt="alt text" width="50%"> -->

After reviewing currently installed boilers and assessing the purchase of a real boiler, our team concluded that it is viable to validate the concept in the laboratory using a household electric kettle as our mock boiler. The main reasons were that most of boilers already a built-in temperature regulation function that is difficult to de-active.

<!-- <img src="image-2.png" alt="alt text" width="50%"> -->

---
## 2. System Definition

We first define our real-life scenario before translating it into code. Because we are building a scaled prototype, we compare our target full-size residential water heater directly against our toy model. Using the same `~2,000 W` heating power on a `~1.0 L` uninsulated mass compresses a multi-hour domestic heating and cooling cycle into a few minutes, which lets us test the full closed-loop hardware and price-control stack live in the lab.

| Physical / Control Parameter | Domestic Boiler | Kettle | Notes |
| :--- | :--- | :--- | :--- |
| **Water Volume ($V$)** | `80.0 L` | `1.01 L` (effective, OLS) | `~79x` smaller (filled to `1.1 L`, `1.01 L` inferred automatically) |
| **Rated Heater Power ($P_{\text{heater}}$)** | `2,000 W` (`~8.7 A` at `230 V`) | `2,079 W` (`9.04 A` measured at `230 V`) | Measured with SCT-013 CT clamp |
| **Thermal Capacitance ($C_{\text{th}} = m c_p$)** | `334.9 kJ/K` (`93.0 Wh/K`) | `4.21 kJ/K` (`1.17 Wh/K`) | Kettle heats up `~79x` faster per degree (`~29.6 °C/min`) |
| **Operating Temp. Swing ($T_{\text{min,eco}}$ to $T_{\text{max,safe}}$)** | `38 °C` to `70 °C` | `45 °C` to `78 °C` | Capped below `80 °C` to protect the submerged DS18B20 probe cable |
| **Hardware Safety Cutoff ($T_{\text{cutoff}}$)** | `75 °C` | `80 °C` | Prevents boiling and protects the probe cable |
| **Usable Stored Energy ($\Delta Q$ across swing)** | `2.98 kWh` (`~89 min` full charge) | `0.039 kWh` (`38.6 Wh`, `~1.1 min` full charge) | Full charge cycle completes inside a short lab demo |
| **Thermal Resistance ($R_{\text{th}}$ to ambient)** | `0.65 K/W` (polyurethane foam insulation) | `0.910 K/W` (unconstrained OLS fit) | Validated by `67 mL` sensorless estimate on a real `60 mL` pour |
| **Cooling Time Constant ($\tau = R_{\text{th}} C_{\text{th}}$)** | `~60.5 hours` | `~63.9 minutes` | Scales a multi-day thermal battery cycle down to `~1 hour` |
| **Ambient / Cold Inlet Temp. ($T_{\text{amb}} / T_{\text{inlet}}$)** | `20 °C` / `15 °C` | `23.5 °C` / `18 °C` | Live ambient measured with LM35; cold refills simulate showers |

### Part 1: Base Model Definition

We model the tank using a standard **first-order lumped-capacitance energy balance**:

$$C_{\text{th}} \frac{dT_{\text{water}}(t)}{dt} = P_{\text{heater}} \cdot u(t) - \frac{T_{\text{water}}(t) - T_{\text{amb}}}{R_{\text{th}}} - \dot{Q}_{\text{draw}}(t)$$

![alt text](image.png) 

In this formulation, $C_{\text{th}} = m \cdot c_p$ (`J/K`) is the thermal capacitance of the water mass, $R_{\text{th}}$ (`K/W`) is the effective thermal resistance of the tank walls to the surrounding room ($T_{\text{amb}}$), $P_{\text{heater}} \cdot u(t)$ is the electrical power controlled by the relay ($u(t) \in \{0, 1\}$), and $\dot{Q}_{\text{draw}}(t) = \dot{m}(t) c_p (T_{\text{water}}(t) - T_{\text{inlet}})$ is the thermal power extracted during a hot-water draw.

 With no water draw ($\dot{Q}_{\text{draw}} = 0$) and constant relay state $u \in \{0, 1\}$, this differential equation has an exponential solution with time constant $\tau = R_{\text{th}} C_{\text{th}}$ and steady-state asymptote $T_{\infty} = T_{\text{amb}} + R_{\text{th}} P_{\text{heater}} u$:

$$T_{\text{water}}(t) = T_{\infty} + \left(T_0 - T_{\infty}\right) e^{-t / \tau}$$

#### Part 1.1. Kettle Model
Plugging in our unconstrained OLS kettle parameters ($C_{\text{th}} = 4{,}214\text{ J/K} \Rightarrow V_{\text{eff}} \approx 1.01\text{ L}$, $R_{\text{th}} = 0.910\text{ K/W}$, $P_{\text{heater}} = 2{,}079\text{ W}$, $T_{\text{amb}} = 23.5^\circ\text{C}$) gives $\tau = 3{,}835\text{ s} \approx 1.07\text{ h}$ (`63.9 min`), which lets us simulate how a baseline thermostat holding a fixed `66 ± 2 °C` (`64 °C to 68 °C`) hysteresis band behaves over a 1-hour window:
* **Initial cooling from setpoint ($u = 0$):** Starting at $T_0 = 66^\circ\text{C}$ with the relay off ($T_{\infty} = 23.5^\circ\text{C}$), standby losses cool the water down to the lower boundary ($64^\circ\text{C}$) in `~3.1 min`.
* **Short heating pulse ($u = 1$):** Reaching $64^\circ\text{C}$ switches the `2.08 kW` heater on, driving the water right up to the upper boundary ($68^\circ\text{C}$) in `~8.3 seconds`.
* **Repeated cycling ($u = 0 \leftrightarrow 1$):** At $68^\circ\text{C}$, the relay switches off and the water cools back to $64^\circ\text{C}$ every `~6.2 min`, firing roughly `9 to 10` short `2.08 kW` pulses every hour.

![Baseline 1R1C Hysteresis Behavior](docs/thermal_model_kettle.png)

#### Part 1.2. Shower Event
We now analyze how can we shift the hysteresis band to save energy. The first intuitive action we think of is lowering the average temperature of the boiler, which will produce less turning on's of the heater per hour. But we have to analuyze how low can we go.
A shower event will be modelled as a sudden extraction of hot water from the tank, and a replacement with cold water. For a real boiler, we bear in mind that since the addition of new water is done from the bottom of the tank and through a diffusing baffle, the water doesn't mix, thus simplifying this model even more in a step function (either hot water is coming out from it or cold) but since the kettle is small, we stick to the model where we assume that the cold water is mixed with the hot water.

If you've ever taken a long time in the shower (highly discouraged!) you probably noticed that suddenly the temperature dropped and you ran out of hot water. That is because the hot water (which can be viewed as energy) is extracted faster from the system than what the heater is replacing for. Thus, we must ensure that right after a shower, the boiler's temperature should be at least the confortable temperature.
For our scaled down model, we represent an `8-minute` shower with a `40 s` event.

![Standby Hysteresis Interrupted by a Shower Event](docs/thermal_model_shower.png)

As we can see in the previous graph, the lowest peak band should stay at `55 ± 2 °C` (`53 °C to 57 °C`), while on the upper end we cap the kettle at `78 °C` (`80 °C` hard cutoff) to avoid boiling and protect the submerged temperature probe cable.

#### Part 1.3. Pricing Ranges 
Now that we know the operating temperature range of our 1.0 L kettle prototype, we introduce a price term into our controller that shifts the hysteresis band across three electricity price regimes:
* **Normal Price (between $P_{25}$ and $P_{75}$):** The average temperature is **`66 °C`** (`64 °C to 68 °C`).
* **Cheap Price ($\le P_{25}$):** The average temperature is **`76 °C`** (`74 °C to 78 °C`).
* **Expensive Price ($\ge P_{75}$):** The average temperature is **`55 °C`** (`53 °C to 57 °C`).

![Price-Driven Hysteresis Control](docs/thermal_model_price_control.png)


### Part 2: Shower Tracking and Predictive Scheduling

The presented model guarantees at least one comfortable shower at any time of day, but at 03:00 AM when everyone is asleep or during work hours when nobody is home, it is rare that someone wants to take a shower. At the same time, it pre-heats during cheap hours without knowing whether the next shower is two or twelve hours away, losing heat to the room in the meantime.

If we track recent shower events (their time and duration), we can optimize the model further by avoiding unnecessary heating during idle hours. To achieve this mathematically, we extend the base 1R1C model with three coupled stages: sensorless event detection and parameter calibration, behavioral demand forecasting, and 24-hour predictive optimization.

#### Part 2.1. Parameter Calibration
During quiet intervals with no water draw ($\dot{Q}_{\text{draw}} = 0$), the discrete energy balance is linear in $a = 1/C_{\text{th}}$ and $b = 1/(R_{\text{th}} C_{\text{th}})$:

$$\frac{T_{k+1} - T_k}{\Delta t_k} = a\, P_{\text{elec},k} - b\,(T_k - T_{\text{amb}})$$

Fitting $(a, b)$ via ordinary least squares over logged heating and cooling segments (while excluding draw spikes) recovers $C_{\text{th}} = 1/a$ and $R_{\text{th}} = a/b$. Because of this, the model continuously calibrates itself to the actual physical tank rather than relying solely on datasheet estimates.

#### Part 2.2. Sensorless Draw Detection 
Instead of adding a plumbing flow meter, we reuse the 1R1C energy balance from Part 1 to predict the expected temperature slope for the active relay state $u_k \in \{0, 1\}$:

$$\left(\frac{dT}{dt}\right)_{\text{expected}} = \frac{P_{\text{heater}}\, u_k}{C_{\text{th}}} - \frac{T_k - T_{\text{amb}}}{R_{\text{th}} C_{\text{th}}}$$

We compare the measured slope (after light exponential smoothing to filter sensor noise) against this expectation to compute the residual $r_k = (dT/dt)_{\text{obs}} - (dT/dt)_{\text{expected}}$. Whenever $r_k$ falls sharply below a negative threshold, the model flags an active hot-water draw, integrates the excess temperature drop $\Delta T_{\text{draw}} = \sum (-r_k)\Delta t_k$, and estimates the extracted thermal energy as $Q_{\text{draw}} = C_{\text{th}}\,\Delta T_{\text{draw}}$.

#### Part 2.2. Behavioral Demand Forecasting
Once logged draw events accumulate, we estimate the probability $p_{\text{demand}}(h)$ that hot water will be used during each upcoming hour $h \in \{0, \dots, 23\}$. We model this using $L_2$-regularized logistic regression:

$$p_{\text{ML}}(h) = \sigma(\mathbf{w}^\top \mathbf{x}_h) = \frac{1}{1 + e^{-\mathbf{w}^\top \mathbf{x}_h}}$$

The feature vector $\mathbf{x}_h$ encodes cyclic time of day through Fourier harmonics ($\sin(2\pi k h / 24)$ and $\cos(2\pi k h / 24)$ for $k = 1, \dots, 4$), a weekend indicator along with its interactions with those harmonics (capturing different weekday and weekend schedules), and the smoothed empirical draw rate for that hour.

To protect user comfort during the first week before enough local history exists, we blend the learned probability smoothly with a generic residential prior $p_{\text{prior}}(h)$ using a confidence weight $\alpha = \min(1, d / d_0)$ over $d$ observed days ($d_0 = 7$):

$$p_{\text{demand}}(h) = \alpha\, p_{\text{ML}}(h) + (1 - \alpha)\, p_{\text{prior}}(h)$$

Multiplying $p_{\text{demand}}(h)$ by the household's average draw energy $\bar{Q}_{\text{draw}}$ yields the expected hourly thermal draw $\hat{Q}_{\text{draw}}(h) = p_{\text{demand}}(h)\,\bar{Q}_{\text{draw}}$ used in the predictive scheduler.

#### Part 2.3. 24-Hour Predictive Optimization
Every hour, we combine the 24-hour electricity price curve $c_{\text{grid}}(t)$ (optionally weighted with grid carbon intensity as $c_{\text{eff}}(t) = c_{\text{grid}}(t) + \lambda_{\text{CO}_2}\cdot \text{CO}_2(t)$), the calibrated 1R1C dynamics, and the demand forecast $p_{\text{demand}}(t)$ to choose the optimal hourly heating duty cycle $u_t \in \{0, 0.25, 0.5, 0.75, 1.0\}$ over a $H = 24\text{ h}$ horizon:

$$\min_{u_0, \dots, u_{H-1}} \sum_{t=0}^{H-1} \Big[\, \underbrace{c_{\text{eff}}(t)\, E_{\text{step}}\, u_t}_{\text{Energy \& CO}_2\text{ Cost}} \;+\; \underbrace{\lambda_{\text{comfort}}\, p_{\text{demand}}(t)\, \max\!\left(0,\, T_{\text{comfort}} - \bar{T}_t\right)^2}_{\text{Discomfort Penalty}} \;+\; \phi_{\text{bounds}}(T_{t+1}) \,\Big] + V_H(T_H)$$

This minimization is subject to the discrete 1R1C state transition $T_{t+1} = T_{\text{eq}}(u_t) + \left(T_t - T_{\text{eq}}(u_t)\right) e^{-\Delta t / \tau}$, where $T_{\text{eq}}(u_t) = T_{\text{amb}} + R_{\text{th}}\!\left(P_{\text{heater}} u_t - \hat{Q}_{\text{draw}}(t)/\Delta t\right)$ and $\bar{T}_t = \frac{1}{2}(T_t + T_{t+1})$ is the average temperature available during hour $t$. The boundary term $\phi_{\text{bounds}}$ enforces the minimum eco floor, maximum safe temperature, and a weekly $70^\circ\text{C}$ Legionella disinfection target scheduled on the single cheapest hour, while the terminal value $V_H(T_H)$ credits the heat remaining in the tank at hour 24 so the optimizer does not drain it artificially.

Because the system state is one-dimensional (tank temperature discretized on a $1^\circ\text{C}$ grid), we find the exact global optimum via backward Bellman Dynamic Programming rather than heuristic rules:

$$V_t(T) = \min_{u_t} \Big\{\, g_t(T, u_t) + V_{t+1}\!\big(T_{t+1}(T, u_t)\big) \,\Big\}$$

Rolling the resulting policy forward from the current measured temperature produces a continuous 24-hour target trajectory $T_{\text{target}}(0 \dots 23)$ instead of three flat price bands. In practice, the tank coasts down to its eco floor (`38 °C` on the boiler) during hours when $p_{\text{demand}}(t) \approx 0$, and automatically balances cheaper earlier tariffs against standby heat losses right before predicted showers.

---

## 3. System Architecture Definition
### System Entities
1. **Kettle:** The physical water container and resistive heating element. It acts as our thermal mass.
2. **Temperature Sensor:** A waterproof temperature probe immersed in the kettle water to provide real-time thermal feedback ($T_{\text{water}}$).
3. **Current Sensor (Load Monitoring):** **SCT-013-030** current transformer ($30\text{ A} / 1\text{ V}$, $R_{\text{shunt}} = 33.3\ \Omega$) paired with an **ADS1115 16-bit I2C ADC**. This measures the AC current ($I_{\text{rms}}$) drawn by the kettle to verify relay actuation and compute exact energy consumption ($\text{Wh}$) and cost savings (€).
4. **MCU (ESP32 + FireBeetle Gravity I/O Shield, Data Sender & Actuator Only):** It samples the sensors, streams the telemetry frame over USB UART to the local computer, toggles the relay when commanded, and enforces a single local safety cutoff ($T_{\text{water}} \ge 80^\circ\text{C}$).
5. **Relay:** A $5\text{ V}$ control / $230\text{ V AC}$ power relay connected in series with the kettle's power cord. It switches the heating element `ON` or `OFF` based on commands from the MCU.
6. **Local Host Computer (Laptop) & Cloud APIs:** A local computer runs all the Python intelligence: querying Red Eléctrica (ESIOS) and Electricity Maps APIs, logging telemetry to `.csv`/SQLite, running both Iteration 1 control and Iteration 2 AI models, and serving the live **Streamlit** dashboard.
### Schematic

![Electrical and Hardware Wiring Schematic](docs/schematic_hardware.png)

### System Architecture

![Complete System Architecture](docs/architecture.png)

## 4. Software Architecture Definition

![Software Architecture](docs/software_architecture.png)

```mermaid
flowchart LR
    subgraph Cloud["Cloud (Red Eléctrica / Market APIs)"]
        ESIOS["ESIOS / REE API\n(€/kWh Hourly Price)"]
        EMAPS["Electricity Maps API\n(gCO2eq/kWh)"]
    end

    subgraph EdgeHost["Laptop / Edge Controller (Python)"]
        API_CLIENT["API Fetcher\n(HTTP GET / JSON)"]
        PRICE_CTRL["Iteration 1 Controller\n(Dynamic Setpoint Logic)"]
        LOGGER["CSV Data Logger\n(Telemetry & Cost)"]
        DASH["Streamlit Dashboard\n& Telegram Alerts"]
    end

    subgraph Embedded["MCU Layer (ESP32 + Expansion Shield)"]
        SER_BRIDGE["UART Serial Handler\n(115200 bps)"]
        SAFETY["Local Safety Interlock\n(Hard Cutoff T > T_max)"]
        ADS["ADS1115 16-bit ADC\n(I2C 0x48, 1ms RMS Loop)"]
    end

    subgraph Physical["Physical Benchtop Plant"]
        CT["SCT-013 Current Sensor"]
        TEMP["DS18B20 / Analog Temp Probe"]
        RELAY["5V/230V Relay (Pin D0)"]
        KETTLE["Electric Kettle\n(Mock Boiler Water Tank)"]
    end

    ESIOS -->|"REST JSON"| API_CLIENT
    EMAPS -->|"REST JSON"| API_CLIENT
    API_CLIENT --> PRICE_CTRL
    PRICE_CTRL -->|"Serial Cmd ('H' / 'L'\nor Target Temp)"| SER_BRIDGE
    SER_BRIDGE -->|"T_water ; I_rms ; Relay"| LOGGER
    LOGGER --> PRICE_CTRL
    LOGGER --> DASH

    SER_BRIDGE --> SAFETY
    SAFETY -->|"GPIO D0 (HIGH/LOW)"| RELAY
    RELAY -->|"230V AC Power"| KETTLE
    KETTLE -->|"Thermal State"| TEMP
    KETTLE -->|"AC Load Current"| CT
    CT -->|"Shunt Voltage"| ADS
    ADS -->|"I2C"| SER_BRIDGE
    TEMP -->|"1-Wire / Analog A0"| SER_BRIDGE
```

### Iteration 1: Control Logic & Dynamic Temperature Setpoints
Instead of waiting for water to get cold and paying whatever price the grid asks at that moment, Iteration 1 dynamically shifts the thermostat setpoint ($T_{\text{target}}$) based on the daily price distribution fetched from the ESIOS/REE API:

| Market Regime | Price Condition ($P_{\text{now}}$) | Boiler Target ($T_{\text{target}}$) | Prototype Target ($T_{\text{target}}$) | Physical Behavior |
| :--- | :--- | :--- | :--- | :--- |
| **Off-Peak / Solar Valley** | $P_{\text{now}} \le P_{25\text{th percentile}}$ (e.g., $€0.04/\text{kWh}$) | **$70^\circ\text{C}$** (Thermal Charge) | **$76^\circ\text{C}$** (`74–78 °C`) | Relay switches **ON** until water reaches max storage temperature. Stores cheap energy as thermal mass. |
| **Normal / Mid-Tier** | $P_{25\text{th}} < P_{\text{now}} < P_{75\text{th}}$ | **$60^\circ\text{C}$** (Standard Comfort) | **$66^\circ\text{C}$** (`64–68 °C`) | Standard hysteresis control ($\pm 2^\circ\text{C}$ deadband) maintains normal hot water readiness. |
| **Peak Price Spike** | $P_{\text{now}} \ge P_{75\text{th percentile}}$ (e.g., $€0.29/\text{kWh}$) | **$50^\circ\text{C}$** (Safety Minimum) | **$55^\circ\text{C}$** (`53–57 °C`) | Target drops to minimum acceptable level. Relay stays **OFF** and the tank coasts on stored heat. |
| **Hardware Safety Limit** | Any price | **$75^\circ\text{C}$ Hard Cutoff** | **$80^\circ\text{C}$ Hard Cutoff** | Enforced directly in C++ on the ESP32 regardless of Python commands to prevent boiling dry or overheating the probe cable. |

---

### Iteration 2: Edge-AI Integration

Iteration 2 introduces an **Edge-AI Layer** to keep  of usage habits and optimize the heating algorithm. Keeping the AI running locally on the host computer ensures that sensitive data, such as daily routines, are never sent to the internet.

```mermaid
flowchart TD
    subgraph Inputs["1. Edge Data Sources"]
        TELEM["Real-TimeESP32 Stream\n(T_water, I_rms, Relay_State)"]
        GRID["Day-Ahead Market API\n(24h Price & CO2 Vector)"]
        CLOCK["Temporal Features\n(Hour, Day of Week, Weekend/Holiday)"]
    end

    subgraph FeatureEng["2. Event Detection & Thermal Identification"]
        DRAW_DET["Water Draw Event Detector\n(Detects negative dT/dt residuals for Relay ON or OFF)"]
        RC_EST["1R1C Thermal Parameter Estimator\n(Learns cooling constant τ_loss & heating rate k_heat)"]
        DB[("Local Time-Series Store\n(Historical CSV / SQLite)")]
    end

    subgraph EdgeAI["3. Edge-AI Prediction & Optimization Engine"]
        HABIT_ML["User Habit Forecaster\n(Hourly Probability of Hot Water Demand P_shower(t))"]
        MPC["Smart Pre-Heat Scheduler (MPC / DP)\nMinimizes: Cost(t) + λ · Discomfort_Risk(t)"]
    end

    subgraph Execution["4. Dynamic Execution & Feedback"]
        SETPOINT["Dynamic Trajectory Generator\nOutputs T_target(t) for next 24h"]
        OVERRIDE["User Comfort Override\n(Dashboard / Telegram 'Shower Now' Button)"]
        ESP_ACT["ESP32 Hysteresis & Safety Controller"]
    end

    TELEM --> DRAW_DET
    TELEM --> RC_EST
    DRAW_DET -->|"Logged Draw Events"| DB
    RC_EST -->|"Updated R_th, C_th"| MPC
    DB --> HABIT_ML
    CLOCK --> HABIT_ML
    HABIT_ML -->|"24h Demand Forecast"| MPC
    GRID -->|"24h Price Forecast"| MPC
    MPC --> SETPOINT
    OVERRIDE -->|"Immediate Boost"| SETPOINT
    SETPOINT -->|"Current Hour T_target"| ESP_ACT
```

### Core Structural Modules of the Edge-AI Layer

#### Module A: Sensorless Shower / Water-Draw Detector
We do not need an expensive plumbing flow-meter to know when the user uses hot water. By comparing the measured temperature slope ($\frac{dT_{\text{water}}}{dt}$) against the matched-EMA slope predicted by our 1R1C model for the active relay state (`ON` or `OFF`), the system distinguishes between normal operation and an open tap:
* **Normal Heating or Standby Cooling:** The observed slope matches the 1R1C expectation ($\frac{dT}{dt} \approx -0.5^\circ\text{C/hour}$ when `OFF` in a real boiler, or rising at $P_{\text{heater}}/C_{\text{th}}$ when `ON`), keeping the residual near zero.
* **Active Hot Water Draw (Shower Event):** When hot water leaves the tank and cold tap water enters, the temperature drops far below the expected slope ($r_k \ll 0$) regardless of whether the heater is `ON` or `OFF`. The detector flags these negative residuals and logs a draw event along with its duration, temperature drop, and estimated thermal energy extracted.

#### Module B: Online Thermal Digital Twin (1R1C Model Identification)
To know *how early* to start heating before a 07:30 AM shower, the AI learns the physical thermodynamics of the specific kettle or boiler using a first-order thermal resistance-capacitance model:

$$C_{\text{th}} \frac{dT_{\text{water}}(t)}{dt} = P_{\text{elec}} \cdot u(t) - \frac{T_{\text{water}}(t) - T_{\text{amb}}}{R_{\text{th}}} - \dot{Q}_{\text{draw}}(t)$$

Where $u(t) \in \{0, 1\}$ is the relay state and $P_{\text{elec}} = V_{\text{grid}} \cdot I_{\text{rms}}$ is measured directly by our SCT-013 current sensor. By fitting the heating slope when $u(t)=1$ and the cooling curve when $u(t)=0$, the Edge-AI continuously calibrates the heating time constant and standby heat-loss rate.

#### Module C: User Habit Forecaster (Behavioral Learning)
Using the logged history of water-draw events, a lightweight machine learning model (such as a Logistic Regression, Random Forest, or Markov Transition Matrix over 24 hourly bins and day-of-week features) predicts the probability $p_{\text{demand}}(t)$ that the user will request hot water in each upcoming hour $t \in \{1 \dots 24\}$:
* **High-Probability Windows (e.g., Weekday 07:00 - 08:30, 21:00 - 22:30):** The system enforces a strict comfort constraint ($T_{\text{water}} \ge 60^\circ\text{C}$).
* **Zero-Probability Windows (e.g., Weekday 09:30 - 17:00 while at university/work, or 01:00 - 06:00 while asleep):** The system relaxes the minimum temperature floor down to $35^\circ\text{C} - 40^\circ\text{C}$, eliminating standby thermal losses when nobody is home.

#### Module D: Look-Ahead Pre-Heat Optimizer (Predictive Control)
Every hour, the optimizer combines the 24-hour ESIOS price curve $P_{\text{grid}}(t)$, the learned thermal loss model, and the user demand forecast $p_{\text{demand}}(t)$ to solve for the optimal heating schedule over the next 24 hours:

$$\min_{u(t)} \sum_{t=1}^{24} \left( \underbrace{P_{\text{grid}}(t) \cdot P_{\text{elec}} \cdot u(t) \cdot \Delta t}_{\text{Electricity Cost (€)}} + \underbrace{\lambda \cdot p_{\text{demand}}(t) \cdot \max\left(0, T_{\text{comfort}} - T_{\text{water}}(t)\right)^2}_{\text{User Discomfort Penalty}} \right)$$

In practice, this produces three intelligent behaviors:
1. **Just-In-Time Cheapest Pre-Heating:** If the user showers at 07:30 AM and electricity is cheapest at 04:00 AM, the optimizer calculates whether heating at 04:00 AM (cheaper tariff, more heat lost waiting until 07:30) or 06:45 AM (slightly higher tariff, zero standby loss) yields the lowest total cost.
2. **Invisible Eco-Slumber:** When the user leaves for the day, the boiler stops maintaining temperature altogether, saving pennies every hour on standby losses without the user ever noticing.
3. **Legionella Sanitation Cycle:** In a real domestic boiler, dropping temperature to $40^\circ\text{C}$ requires a periodic thermal disinfection check. The optimizer automatically schedules a once-a-week $70^\circ\text{C}$ sterilization cycle during the single cheapest solar hour of the week.

### Running the Edge-AI Package Locally (PC or Raspberry Pi)
The complete Edge-AI implementation lives in [`edge_ai/`](edge_ai/) using only `numpy`, `scipy`, and the Python standard library (zero heavy ML framework dependencies, running in milliseconds on a laptop or Raspberry Pi):
* [`edge_ai/config.py`](edge_ai/config.py): Presets for both `BOILER_80L` and `KETTLE_PROTOTYPE`.
* [`edge_ai/draw_detector.py`](edge_ai/draw_detector.py): Sensorless shower / hot-water draw detector from `dT/dt` residuals.
* [`edge_ai/thermal_twin.py`](edge_ai/thermal_twin.py): Online `1R1C` thermal resistance/capacitance estimator (`R_th`, `C_th`).
* [`edge_ai/habit_forecaster.py`](edge_ai/habit_forecaster.py): L2-regularized Logistic Regression with cyclic Fourier time features and cold-start Bayesian prior blending.
* [`edge_ai/mpc_scheduler.py`](edge_ai/mpc_scheduler.py): Globally optimal 24-hour Bellman Dynamic Programming pre-heat optimizer (with Away Mode, Manual Boost, and weekly Legionella scheduling).
* [`edge_ai/storage.py`](edge_ai/storage.py) & [`edge_ai/engine.py`](edge_ai/engine.py): Local SQLite (`history.db`) + CSV telemetry store and the unified `EdgeAIEngine` runtime class.

To run the unit tests and the 21-day simulation benchmark from `CAPUEE_Project/`:
```bash
.venv/bin/python -m unittest edge_ai/test_edge_ai.py -v
.venv/bin/python -m edge_ai.benchmark_savings
```

---

## 5. How to Run (Command Summary)

Run all commands from inside `CAPUEE_Project/` using the local virtual environment (`.venv/bin/python`).

### 1. Live Closed-Loop Controller (`main_loop.py`)
```bash
# Edge-AI mode (24h Bellman DP MPC + online 1R1C calibration + draw detection)
.venv/bin/python main_loop.py --port /dev/ttyUSB0 --mode edge_ai

# Iteration 1 mode (Price-adaptive hysteresis from daily REE P25/P75 percentiles)
.venv/bin/python main_loop.py --port /dev/ttyUSB0 --mode iter1

# Log into a clean, isolated output folder (keeps existing data/ untouched)
.venv/bin/python main_loop.py --port /dev/ttyUSB0 --mode edge_ai --data-dir data/fresh_run

# Offline dry-run without hardware plugged in
.venv/bin/python main_loop.py --mock --mode edge_ai --steps 20 --no-telegram
```
*(Useful flags: `--plant boiler` for 80 L preset, `--target-temp 65` for a fixed bench setpoint, `--force-api` to refresh REE prices, `--no-telegram` to disable the Telegram bot.)*

### 2. Live Web Dashboard GUI (`smart_boiler_dashboard.py`)
Open a second terminal to monitor live telemetry and toggle `Auto`, `Force ON`, `Force OFF`, or `Away` at `http://localhost:8501`:
```bash
# Default data/ folder
.venv/bin/python smart_boiler_dashboard.py

# Point GUI to the same isolated folder used by main_loop.py --data-dir
CAPUEE_DATA_DIR=data/fresh_run .venv/bin/python smart_boiler_dashboard.py
```

### 3. Hardware Characterization & Draw Tests (`characterize_plant.py`)
Every run saves a timestamped `.csv` and diagnostic `.png` plot in `data/` without overwriting previous runs:
```bash
# Automated 1R1C heat -> cool characterization cycle (relay wired, capped below 80°C)
.venv/bin/python characterize_plant.py --port /dev/ttyUSB0 --auto-cycle --t-high 75 --t-low 65

# Passive logging (manual ON/OFF via wall plug, press Ctrl+C when done to fit)
.venv/bin/python characterize_plant.py --port /dev/ttyUSB0

# Live sensorless draw detection test (kettle already hot, relay stays OFF while pouring cold water)
.venv/bin/python characterize_plant.py --port /dev/ttyUSB0 --draw-test

# Re-analyze any saved characterization CSV offline
.venv/bin/python characterize_plant.py --csv data/char_kettle_YYYYMMDD_HHMMSS.csv --show
```

### 4. Interactive System Explorable, Unit Tests & 21-Day Benchmark
* **Interactive web explorable:** Open [`docs/index.html`](docs/index.html) directly in any browser (zero dependencies, works offline).
* **Unit tests (`edge_ai/test_edge_ai.py`):** Automated software checks that verify sensorless draw detection (no false positives on relay switches), online 1R1C calibration, habit retraining, SQLite/CSV logging, and weekly Legionella scheduling without needing hardware plugged in.
* **21-day savings benchmark (`edge_ai/benchmark_savings.py`):** An offline 3-week simulation comparing a standard fixed thermostat, Iteration 1 (price-adaptive hysteresis), and Iteration 2 (Bellman DP Edge-AI) against Spanish PVPC prices to measure total electricity cost (€) and energy savings.
  ```bash
  .venv/bin/python -m unittest edge_ai/test_edge_ai.py -v
  .venv/bin/python -m edge_ai.benchmark_savings
  ```

---

### Integration Milestones & Timeline
1. **Milestone 1: Hardware & Serial Handshake (End of Week 1)**
   * Member 1 finishes **Tasks 1.1 - 1.3**; Member 2 finishes **Tasks 2.1 & 2.4**.
   * *Verification:* The ESP32 streams live kettle temperature and RMS current to the laptop over USB, and Python logs it cleanly to `telemetry_log.csv`.
2. **Milestone 2: Closed-Loop Price Control & Live Dashboard (End of Week 2)**
   * Member 1 completes **Task 1.4** (Relay enclosure + safety cutoff); Member 2 completes **Tasks 2.2 - 2.3** (ESIOS API + cost logger); Member 3 completes **Task 3.1** (`controller_v1.py`); Member 4 completes **Tasks 4.1 - 4.2** (`smart_boiler_dashboard.py`).
   * *Verification:* Full Iteration 1 closed-loop demo where the kettle automatically turns on during cheap price windows, turns off during peak prices, and updates the Streamlit dashboard live.
3. **Milestone 3: Savings Proof, Edge-AI Blueprint & Final Pitch (Week 3)**
   * All members complete their remaining Iteration 2 design tasks (**Tasks 1.5, 2.5, 3.2 - 3.4, 4.3 - 4.5**) and rehearse the final live pitch.
Switching between the lab prototype (`--plant kettle`) and a full-scale home installation (`--plant boiler`) requires zero changes to our control loop, draw detector, or scheduling algorithms, and our online estimator can even learn $R_{\text{th}}$ and $C_{\text{th}}$ directly from measured sensor traces.
### Reusing Our Existing Arduino & Python Code

* **AC Current & Relay Driver ([`CAPUEE_Project/Arduino/current-measure/current-measure.ino`](Arduino/current-measure/current-measure.ino)):** This file already contains working I2C driver functions (`config_i2c()` and `read_voltage()`) for the ADS1115 at address `0x48` ($860\text{ SPS}$), our $1\text{ ms}$ discrete integration loop over $20\text{ samples}$ ($50\text{ Hz}$ cycle) to calculate $I_{\text{rms}}$, a $250\text{-cycle}$ ($\approx 5\text{ s}$) moving average filter (`filteredIrms`), and digital output actuation on pin `RELAY (D0)`. We will keep the entire ADC and RMS pipeline intact, replacing only the hardcoded current threshold (`if (filteredIrms > 6)`) with our temperature-and-price control logic.
* **Temperature Acquisition ([`lc2/lc2.ino`](../lc2/lc2.ino)):** This sketch reads analog temperature voltage on pin `A0` (`V_sens = val * 3.3 / 4095.0; T = V_sens / 0.01`). We will merge this temperature reading function into the main `5-second` reporting block of `current-measure.ino` (or swap the analog read for the `DallasTemperature` library if using the digital DS18B20 waterproof probe) so that the ESP32 outputs both `filteredIrms` and `T_water` in a single serial frame: `T_water;filteredIrms;relay_state\n`.
* **Serial Telemetry Bridge ([`CAPUEE_Project/Arduino/python-regex/serial_reader.py`](Arduino/python-regex/serial_reader.py)):** This script already opens `/dev/ttyUSB0` via `pyserial` and extracts numerical values using regular expressions (`re.findall(r"[-+]?\d*\.\d+|[-+]?\d+", line)`). We will upgrade this script in two ways: first, aligning its baud rate (`9600` vs `115200` in `current-measure.ino`) and saving parsed rows with timestamps to a `.csv` file; second, adding a `ser.write(command.encode())` call so Python can send `'H'` (Heat ON) or `'L'` (Heat OFF) commands back to the ESP32.
The real-time inner hysteresis and C++ hardware safety loop (Iteration 1) nested inside the outer predictive Edge-AI supervisory loop (Iteration 2).

![Closed-Loop Control and Edge-AI Signal Schematic](docs/schematic_control.png)