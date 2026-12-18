"""
Simulate and plot the 1R1C lumped-capacitance thermal model for the characterized 1.0 L lab kettle:
  1) docs/thermal_model_kettle.png         - Baseline fixed-boundary hysteresis (66 ± 2 °C)
  2) docs/thermal_model_price_control.png  - Price-driven shifting hysteresis (66 -> 76 -> 55 °C)
  3) docs/thermal_model_shower.png         - Standby graph interrupted by a shower / water-draw event
"""

import os
import matplotlib
matplotlib.use("Agg")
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

    t_setpoint = 66.0             # Fixed normal setpoint (66 °C)
    hyst_c = 2.0                  # Standard ±2 °C hysteresis deadband
    t_low = t_setpoint - hyst_c   # Lower boundary (64 °C)
    t_high = t_setpoint + hyst_c  # Upper boundary (68 °C)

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
        label=f"Hysteresis Range ({t_setpoint:.0f} ± 2 °C)",
    )
    ax1.axhline(t_high, color="tab:red", linestyle="--", linewidth=1.3, label=f"Upper Boundary ({t_high:.0f} °C)")
    ax1.axhline(t_setpoint, color="tab:green", linestyle=":", linewidth=1.2, label=f"Target Setpoint ({t_setpoint:.0f} °C)")
    ax1.axhline(t_low, color="gray", linestyle="--", linewidth=1.3, label=f"Lower Boundary ({t_low:.0f} °C)")
    ax1.plot(t_hours, t_water, color="tab:blue", linewidth=2.0, label="Kettle Water Temp. T(t)")

    ax1.set_title(f"Baseline Hysteresis Behavior: Fixed {t_setpoint:.0f} ± 2 °C Band (1.01 L Kettle)")
    ax1.set_ylabel("Water Temperature (°C)")
    ax1.set_ylim(60, 74.5)
    ax1.set_axisbelow(True)
    ax1.grid(True, alpha=0.3)
    ax1.legend(loc="upper right", framealpha=1.0)

    power_kw = (plant.heater_power_w / 1000.0) * relay_u
    ax2.step(t_hours, power_kw, where="post", color="tab:orange", linewidth=1.8, label="Heater Power (kW)")
    ax2.fill_between(t_hours, 0, power_kw, step="post", color="tab:orange", alpha=0.2)
    ax2.set_xlabel("Time [h]")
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
    ax1.set_title("Price-Driven Hysteresis Control: Shifting Setpoint Band Across 3 Price Regimes (1.01 L Kettle)")
    ax1.set_ylabel("Water Temperature (°C)")
    ax1.set_ylim(46, 84)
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
    ax2.text(0.5, 0.175, f"1. NORMAL (0.16 €/kWh)\nBand: {ctrl.t_normal_c-2:.0f} - {ctrl.t_normal_c+2:.0f} °C", ha="center", va="bottom", fontsize=9.5, bbox=label_box)
    ax2.text(1.5, 0.125, f"2. CHEAP (0.05 €/kWh)\nBand: {ctrl.t_cheap_c-2:.0f} - {ctrl.t_cheap_c+2:.0f} °C (Pre-heat)", ha="center", va="bottom", fontsize=9.5, bbox=label_box)
    ax2.text(2.5, 0.145, f"3. EXPENSIVE (0.32 €/kWh)\nBand: {ctrl.t_peak_c-2:.0f} - {ctrl.t_peak_c+2:.0f} °C (Coast)", ha="center", va="bottom", fontsize=9.5, bbox=label_box)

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
    ax3.set_xlabel("Time [h]")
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
    """
    Simulate the worst-case shower scenario on the characterized 1.01 L kettle:
    the tank is in its lowest expensive-peak hysteresis band (55 ± 2 °C -> 53 to 57 °C)
    and the tap opens right as temperature reaches the 53 °C lower boundary.
    """
    plant = KETTLE_PROTOTYPE
    twin = ThermalTwin1R1C(plant=plant)

    dt_s = 0.2
    total_hours = 0.45  # 27-minute window: standby before & after, clearly resolving the 40 s shower gap
    n_steps = int((total_hours * 3600.0) / dt_s) + 1
    t_hours = np.arange(n_steps) * (dt_s / 3600.0)

    t_setpoint = 55.0             # Lowest Iteration 1 peak-hour target on kettle (55 °C)
    hyst_c = 2.0
    t_low = t_setpoint - hyst_c   # 53 °C lower boundary
    t_high = t_setpoint + hyst_c  # 57 °C upper boundary
    t_shower_comfort = 38.0       # Minimum comfortable shower water temperature (°C)

    t_water = np.zeros(n_steps)
    relay_u = np.zeros(n_steps)

    t_water[0] = t_setpoint
    heater_on = False

    # Trigger the 40 s emulated shower right when the 2nd standby cycle hits the 53 °C lower boundary (worst case)
    draw_dur_s = 40.0
    q_shower_power_w = 3400.0  # Constant-energy 38 °C shower draw scaled to the 1.01 L kettle (> 2.08 kW heater)
    draw_start_s = None
    low_hits = 0

    for k in range(n_steps - 1):
        cur_t = t_water[k]
        t_sec = k * dt_s

        if cur_t <= t_low:
            if not heater_on:
                low_hits += 1
                if low_hits == 2 and draw_start_s is None:
                    draw_start_s = t_sec
            heater_on = True
        elif cur_t >= t_high:
            heater_on = False

        relay_u[k] = 1.0 if heater_on else 0.0

        q_draw_j = 0.0
        if draw_start_s is not None and draw_start_s <= t_sec < (draw_start_s + draw_dur_s):
            q_draw_j = q_shower_power_w * dt_s

        t_water[k + 1] = twin.step_temperature(cur_t, relay_u[k], dt_s, q_draw_j=q_draw_j)

    draw_start_h = (draw_start_s or 0.0) / 3600.0
    draw_end_h = ((draw_start_s or 0.0) + draw_dur_s) / 3600.0

    fig, (ax1, ax2) = plt.subplots(
        2, 1, figsize=(12, 6), sharex=True, gridspec_kw={"height_ratios": [3, 1]}
    )

    ax1.fill_between(
        t_hours,
        t_low,
        t_high,
        color="tab:green",
        alpha=0.16,
        label=f"Lowest Peak Band ({t_setpoint:.0f} ± 2 °C)",
    )
    ax1.axvspan(
        draw_start_h,
        draw_end_h,
        color="tab:red",
        alpha=0.18,
        label=f"Tap Open (40 s at {t_low:.0f} °C)",
    )
    ax1.axhline(t_high, color="tab:red", linestyle="--", linewidth=1.3, label=f"Upper Boundary ({t_high:.0f} °C)")
    ax1.axhline(t_low, color="gray", linestyle="--", linewidth=1.3, label=f"Lower Boundary ({t_low:.0f} °C)")
    ax1.axhline(t_shower_comfort, color="black", linestyle=":", linewidth=1.4, label="Min. Shower Comfort (38 °C)")
    ax1.plot(t_hours, t_water, color="tab:blue", linewidth=2.0, label="Kettle Water Temp. T(t)")

    min_idx = int(np.argmin(t_water))
    rec_idx = min_idx
    while rec_idx < n_steps - 1 and t_water[rec_idx] < t_high:
        rec_idx += 1

    ax1.annotate(
        f"Draw ({draw_dur_s:.0f} s)\nStarts at {t_low:.0f} °C, bottoms at {t_water[min_idx]:.1f} °C (> 38 °C)",
        xy=(t_hours[min_idx], t_water[min_idx]),
        xytext=(0.015, 41.0),
        fontsize=9.5,
        arrowprops={"arrowstyle": "->"},
        bbox={"boxstyle": "round,pad=0.3", "facecolor": "white", "alpha": 1.0},
    )
    ax1.annotate(
        f"Tap Closed -> Recovery ({(t_hours[rec_idx] - draw_end_h) * 60:.1f} min)\nHeater stays ON back to {t_high:.0f} °C",
        xy=((draw_end_h + t_hours[rec_idx]) / 2.0, 48.0),
        xytext=(0.285, 44.5),
        fontsize=9.5,
        arrowprops={"arrowstyle": "->"},
        bbox={"boxstyle": "round,pad=0.3", "facecolor": "white", "alpha": 1.0},
    )

    ax1.set_title(f"Shower Scenario: Draw Starts at {t_low:.0f} °C (1.01 L Kettle)")
    ax1.set_ylabel("Water Temperature (°C)")
    ax1.set_ylim(34, 65)
    ax1.set_axisbelow(True)
    ax1.grid(True, alpha=0.3)
    ax1.legend(loc="upper right", ncol=2, framealpha=1.0, fontsize=9.0)

    power_kw = (plant.heater_power_w / 1000.0) * relay_u
    ax2.axvspan(draw_start_h, draw_end_h, color="tab:red", alpha=0.18)
    ax2.step(t_hours, power_kw, where="post", color="tab:orange", linewidth=1.8, label="Heater Power (kW)")
    ax2.fill_between(t_hours, 0, power_kw, step="post", color="tab:orange", alpha=0.2)
    ax2.set_xlabel("Time [h]")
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
    print(f"Saved worst-case shower plot to {out_path} (start={draw_start_h:.3f}h, min={t_water[min_idx]:.1f}C, rec={(t_hours[rec_idx]-draw_end_h)*60:.1f} min)")


if __name__ == "__main__":
    base_dir = os.path.dirname(os.path.abspath(__file__))
    plot_baseline_no_price(base_dir)
    plot_price_driven_hysteresis(base_dir)
    plot_standby_with_shower(base_dir)
