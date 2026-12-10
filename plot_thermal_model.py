"""
Simulate and plot the 1R1C lumped-capacitance thermal model for the 1.7 L lab kettle:
  1) docs/thermal_model_kettle.png         - Baseline fixed-boundary hysteresis (no price control)
  2) docs/thermal_model_price_control.png  - Price-driven shifting hysteresis (Normal -> Cheap -> Expensive)
  3) docs/thermal_model_shower.png         - Standby graph interrupted by a shower / water-draw event
"""

import os
import matplotlib.pyplot as plt
import numpy as np

from controller_v1 import PricePercentileController
from edge_ai.config import KETTLE_PROTOTYPE, WATER_CP_J_PER_KG_K
from edge_ai.thermal_twin import ThermalTwin1R1C


def plot_baseline_no_price(repo_dir: str) -> None:
    plant = KETTLE_PROTOTYPE
    twin = ThermalTwin1R1C(plant=plant)

    dt_s = 0.2  # Fine step to approximate continuous-time theoretical 1R1C dynamics
    total_hours = 1.0
    n_steps = int((total_hours * 3600.0) / dt_s) + 1
    t_hours = np.arange(n_steps) * (dt_s / 3600.0)

    t_setpoint = 75.0             # Fixed normal setpoint (75 °C)
    hyst_c = 2.0                  # Standard ±2 °C hysteresis deadband
    t_low = t_setpoint - hyst_c   # Lower boundary (73 °C)
    t_high = t_setpoint + hyst_c  # Upper boundary (77 °C)

    t_water = np.zeros(n_steps)
    relay_u = np.zeros(n_steps)

    t_water[0] = t_setpoint
    heater_on = False

    for k in range(n_steps - 1):
        cur_t = t_water[k]
        if cur_t <= t_low:
            heater_on = True
        elif cur_t >= t_high:
            heater_on = False

        relay_u[k] = 1.0 if heater_on else 0.0
        t_water[k + 1] = twin.step_temperature(cur_t, relay_u[k], dt_s)

    fig, (ax1, ax2) = plt.subplots(
        2, 1, figsize=(12, 6), sharex=True, gridspec_kw={"height_ratios": [3, 1]}
    )

    ax1.fill_between(
        t_hours,
        t_low,
        t_high,
        color="tab:green",
        alpha=0.18,
        label="Fixed Hysteresis Range (75 ± 2 °C)",
    )
    ax1.axhline(t_high, color="tab:red", linestyle="--", linewidth=1.3, label=f"Upper Boundary ({t_high:.0f} °C)")
    ax1.axhline(t_setpoint, color="tab:green", linestyle=":", linewidth=1.2, label=f"Target Setpoint ({t_setpoint:.0f} °C)")
    ax1.axhline(t_low, color="gray", linestyle="--", linewidth=1.3, label=f"Lower Boundary ({t_low:.0f} °C)")
    ax1.plot(t_hours, t_water, color="tab:blue", linewidth=2.0, label="Kettle Water Temp. T(t)")

    ax1.set_title("Baseline 1R1C Hysteresis Behavior: Fixed 75 ± 2 °C Band (No Price Control)")
    ax1.set_ylabel("Water Temperature (°C)")
    ax1.set_ylim(69, 83.5)
    ax1.set_axisbelow(True)
    ax1.grid(True, alpha=0.3)
    ax1.legend(loc="upper right", framealpha=1.0)

    power_kw = (plant.heater_power_w / 1000.0) * relay_u
    ax2.step(t_hours, power_kw, where="post", color="tab:orange", linewidth=1.8, label="Heater Power (kW)")
    ax2.fill_between(t_hours, 0, power_kw, step="post", color="tab:orange", alpha=0.2)
    ax2.set_xlabel("Elapsed Time (hours)")
    ax2.set_ylabel("Heater (kW)")
    ax2.set_ylim(-0.15, 2.4)
    ax2.set_yticks([0.0, 2.0])
    ax2.set_xlim(0, total_hours)
    ax2.set_axisbelow(True)
    ax2.grid(True, alpha=0.3)

    plt.tight_layout()
    out_path = os.path.join(repo_dir, "docs", "thermal_model_kettle.png")
    fig.savefig(out_path, dpi=150, bbox_inches="tight")
    plt.close(fig)
    print(f"Saved baseline plot to {out_path}")


def plot_price_driven_hysteresis(repo_dir: str) -> None:
    plant = KETTLE_PROTOTYPE
    twin = ThermalTwin1R1C(plant=plant)
    ctrl = PricePercentileController(plant=plant, hysteresis_c=2.0)

    dt_s = 0.2  # Fine step to approximate continuous-time theoretical 1R1C dynamics
    total_hours = 3.0
    n_steps = int((total_hours * 3600.0) / dt_s) + 1
    t_hours = np.arange(n_steps) * (dt_s / 3600.0)

    p25 = 0.10
    p75 = 0.25

    t_water = np.zeros(n_steps)
    relay_u = np.zeros(n_steps)
    price_eur_kwh = np.zeros(n_steps)
    t_low_band = np.zeros(n_steps)
    t_high_band = np.zeros(n_steps)

    # Start in Normal regime at 75 °C with relay OFF
    t_water[0] = ctrl.t_normal_c
    relay_state = 0

    for k in range(n_steps):
        hr = t_hours[k]
        # 3 consecutive 1-hour price regimes: Normal -> Cheap -> Expensive
        if hr < 1.0:
            p_now = 0.16   # Normal price (between P25 and P75)
        elif hr < 2.0:
            p_now = 0.05   # Cheap price (<= P25)
        else:
            p_now = 0.32   # Expensive price (>= P75)

        price_eur_kwh[k] = p_now
        decision = ctrl.evaluate(
            t_water_c=t_water[k],
            current_relay_state=relay_state,
            price_eur_kwh=p_now,
            p25_eur_kwh=p25,
            p75_eur_kwh=p75,
        )
        t_low_band[k] = decision.t_target_c - ctrl.hysteresis_c
        t_high_band[k] = decision.t_target_c + ctrl.hysteresis_c
        relay_state = 1 if decision.command == "H" else 0
        relay_u[k] = float(relay_state)

        if k < n_steps - 1:
            t_water[k + 1] = twin.step_temperature(t_water[k], relay_u[k], dt_s)

    fig, (ax1, ax2, ax3) = plt.subplots(
        3, 1, figsize=(12, 7.5), sharex=True, gridspec_kw={"height_ratios": [3.0, 1.2, 1.0]}
    )

    # Top panel: Water temperature and shifting hysteresis range
    ax1.fill_between(
        t_hours,
        t_low_band,
        t_high_band,
        step="post",
        color="tab:green",
        alpha=0.18,
        label="Active Hysteresis Range (±2 °C)",
    )
    ax1.step(t_hours, t_high_band, where="post", color="tab:red", linestyle="--", linewidth=1.3, label="Upper Boundary")
    ax1.step(t_hours, t_low_band, where="post", color="gray", linestyle="--", linewidth=1.3, label="Lower Boundary")
    ax1.plot(t_hours, t_water, color="tab:blue", linewidth=2.0, label="Kettle Water Temp. T(t)")

    ax1.axvline(1.0, color="gray", linestyle=":", linewidth=1.0)
    ax1.axvline(2.0, color="gray", linestyle=":", linewidth=1.0)
    ax1.set_title("Price-Driven Hysteresis Control: Shifting Setpoint Band Across 3 Price Regimes")
    ax1.set_ylabel("Water Temperature (°C)")
    ax1.set_ylim(50, 98)
    ax1.set_axisbelow(True)
    ax1.grid(True, alpha=0.3)
    ax1.legend(loc="lower left", framealpha=1.0)

    # Middle panel: Grid electricity price regimes
    ax2.step(t_hours, price_eur_kwh, where="post", color="tab:purple", linewidth=2.0, label="Grid Price (€/kWh)")
    ax2.axhline(p75, color="tab:red", linestyle=":", linewidth=1.0, label="P75 Peak Threshold (0.25 €/kWh)")
    ax2.axhline(p25, color="tab:green", linestyle=":", linewidth=1.0, label="P25 Cheap Threshold (0.10 €/kWh)")
    ax2.axvline(1.0, color="gray", linestyle=":", linewidth=1.0)
    ax2.axvline(2.0, color="gray", linestyle=":", linewidth=1.0)

    label_box = {"facecolor": "white", "edgecolor": "none", "pad": 1.5}
    ax2.text(0.5, 0.175, "1. NORMAL (0.16 €/kWh)\nBand: 73 - 77 °C", ha="center", va="bottom", fontsize=9.5, bbox=label_box)
    ax2.text(1.5, 0.125, "2. CHEAP (0.05 €/kWh)\nBand: 88 - 92 °C (Pre-heat)", ha="center", va="bottom", fontsize=9.5, bbox=label_box)
    ax2.text(2.5, 0.145, "3. EXPENSIVE (0.32 €/kWh)\nBand: 58 - 62 °C (Coast)", ha="center", va="bottom", fontsize=9.5, bbox=label_box)

    ax2.set_ylabel("Price (€/kWh)")
    ax2.set_ylim(0.0, 0.40)
    ax2.set_axisbelow(True)
    ax2.grid(True, alpha=0.3)

    # Bottom panel: Relay heater actuation
    power_kw = (plant.heater_power_w / 1000.0) * relay_u
    ax3.step(t_hours, power_kw, where="post", color="tab:orange", linewidth=1.8, label="Heater Power (kW)")
    ax3.fill_between(t_hours, 0, power_kw, step="post", color="tab:orange", alpha=0.2)
    ax3.axvline(1.0, color="gray", linestyle=":", linewidth=1.0)
    ax3.axvline(2.0, color="gray", linestyle=":", linewidth=1.0)
    ax3.set_xlabel("Elapsed Time (hours)")
    ax3.set_ylabel("Heater (kW)")
    ax3.set_ylim(-0.15, 2.4)
    ax3.set_yticks([0.0, 2.0])
    ax3.set_xlim(0, total_hours)
    ax3.set_axisbelow(True)
    ax3.grid(True, alpha=0.3)

    plt.tight_layout()
    out_path = os.path.join(repo_dir, "docs", "thermal_model_price_control.png")
    fig.savefig(out_path, dpi=150, bbox_inches="tight")
    plt.close(fig)
    print(f"Saved price-control plot to {out_path}")


def plot_standby_with_shower(repo_dir: str) -> None:
    plant = KETTLE_PROTOTYPE
    twin = ThermalTwin1R1C(plant=plant)

    dt_s = 0.2
    total_hours = 1.0
    n_steps = int((total_hours * 3600.0) / dt_s) + 1
    t_hours = np.arange(n_steps) * (dt_s / 3600.0)

    t_setpoint = 75.0
    hyst_c = 2.0
    t_low = t_setpoint - hyst_c   # 73 °C
    t_high = t_setpoint + hyst_c  # 77 °C

    t_water = np.zeros(n_steps)
    relay_u = np.zeros(n_steps)

    t_water[0] = t_setpoint
    heater_on = False

    # Single tap/shower draw right in the middle of standby (t = 0.45 h):
    # Cold inflow rate (~6.5 kW) exceeds the 2.0 kW heater, just like a real domestic shower (~9.6 kW vs 2.0 kW)
    draw_start_s = 0.45 * 3600.0
    draw_dur_s = 40.0
    draw_liters = 1.15

    for k in range(n_steps - 1):
        cur_t = t_water[k]
        t_sec = k * dt_s

        if cur_t <= t_low:
            heater_on = True
        elif cur_t >= t_high:
            heater_on = False

        relay_u[k] = 1.0 if heater_on else 0.0

        q_draw_j = 0.0
        if draw_start_s <= t_sec < (draw_start_s + draw_dur_s):
            dm = draw_liters * (dt_s / draw_dur_s)
            q_draw_j = dm * WATER_CP_J_PER_KG_K * (cur_t - plant.t_cold_inlet_c)

        t_water[k + 1] = twin.step_temperature(cur_t, relay_u[k], dt_s, q_draw_j=q_draw_j)

    fig, (ax1, ax2) = plt.subplots(
        2, 1, figsize=(12, 6), sharex=True, gridspec_kw={"height_ratios": [3, 1]}
    )

    ax1.fill_between(
        t_hours,
        t_low,
        t_high,
        color="tab:green",
        alpha=0.18,
        label="Hysteresis Range (75 ± 2 °C)",
    )
    ax1.axhline(t_high, color="tab:red", linestyle="--", linewidth=1.3, label=f"Upper Boundary ({t_high:.0f} °C)")
    ax1.axhline(t_setpoint, color="tab:green", linestyle=":", linewidth=1.2, label=f"Target Setpoint ({t_setpoint:.0f} °C)")
    ax1.axhline(t_low, color="gray", linestyle="--", linewidth=1.3, label=f"Lower Boundary ({t_low:.0f} °C)")
    ax1.plot(t_hours, t_water, color="tab:blue", linewidth=2.0, label="Kettle Water Temp. T(t)")

    min_idx = int(np.argmin(t_water))
    ax1.annotate(
        f"Shower / Water Draw Event\nSteep drop to {t_water[min_idx]:.1f} °C (heater stays ON continuously to recover)",
        xy=(t_hours[min_idx], t_water[min_idx]),
        xytext=(0.54, 57.5),
        fontsize=9.5,
        arrowprops={"arrowstyle": "->"},
        bbox={"boxstyle": "round,pad=0.3", "facecolor": "white", "alpha": 1.0},
    )

    ax1.set_title("Standby Hysteresis Interrupted by a Hot-Water Draw Event")
    ax1.set_ylabel("Water Temperature (°C)")
    ax1.set_ylim(52, 83.5)
    ax1.set_axisbelow(True)
    ax1.grid(True, alpha=0.3)
    ax1.legend(loc="upper right", framealpha=1.0)

    power_kw = (plant.heater_power_w / 1000.0) * relay_u
    ax2.step(t_hours, power_kw, where="post", color="tab:orange", linewidth=1.8, label="Heater Power (kW)")
    ax2.fill_between(t_hours, 0, power_kw, step="post", color="tab:orange", alpha=0.2)
    ax2.set_xlabel("Elapsed Time (hours)")
    ax2.set_ylabel("Heater (kW)")
    ax2.set_ylim(-0.15, 2.4)
    ax2.set_yticks([0.0, 2.0])
    ax2.set_xlim(0, total_hours)
    ax2.set_axisbelow(True)
    ax2.grid(True, alpha=0.3)

    plt.tight_layout()
    out_path = os.path.join(repo_dir, "docs", "thermal_model_shower.png")
    fig.savefig(out_path, dpi=150, bbox_inches="tight")
    plt.close(fig)
    print(f"Saved shower-in-standby plot to {out_path} (min temp={t_water[min_idx]:.1f}C)")


if __name__ == "__main__":
    base_dir = os.path.dirname(os.path.abspath(__file__))
    plot_baseline_no_price(base_dir)
    plot_price_driven_hysteresis(base_dir)
    plot_standby_with_shower(base_dir)
