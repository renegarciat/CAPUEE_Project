#!/usr/bin/env python3
"""
Plant Thermal Characterization Tool (1R1C Heating + Cooling Fit)
----------------------------------------------------------------
Logs live 5-second telemetry from the ESP32 (DS18B20 submerged water probe,
LM35 ambient room probe, and SCT-013 current clamp), saves every frame to CSV,
and fits the exact physical 1R1C thermal parameters (C_th, R_th, tau, P_heater).

Usage:
  # 1) Passive logging (kettle plugged into wall / manual switch, Ctrl+C to fit):
  .venv/bin/python characterize_plant.py --port /dev/ttyUSB0

  # 2) Automated relay heat -> cool cycle (when ESP32 relay is wired):
  .venv/bin/python characterize_plant.py --port /dev/ttyUSB0 --auto-cycle --t-high 80 --t-low 55

  # 3) Offline re-analysis of an existing CSV file:
  .venv/bin/python characterize_plant.py --csv data/char_20261217_180000.csv

  # 4) Fast dry-run without hardware:
  .venv/bin/python characterize_plant.py --mock --auto-cycle --t-high 80 --t-low 62 --duration-min 10
"""

import argparse
import csv
import os
import time
from datetime import datetime
from typing import Dict, List, Optional

import numpy as np

from edge_ai.config import BOILER_80L, KETTLE_PROTOTYPE, WATER_CP_J_PER_KG_K, PlantConfig
from edge_ai.draw_detector import DrawEvent, SensorlessDrawDetector
from edge_ai.thermal_twin import ThermalTwin1R1C
from serial_manager import MockSerialManager, SerialManager

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
CSV_FIELDS = ["timestamp", "elapsed_s", "t_water_c", "t_amb_c", "i_rms_a", "power_w", "relay_state"]


def record_live_session(
    plant: PlantConfig,
    port: str,
    baud: int,
    csv_path: str,
    mock: bool = False,
    auto_cycle: bool = False,
    t_high: float = 80.0,
    t_low: float = 55.0,
    duration_min: Optional[float] = None,
    voltage_v: float = 230.0,
) -> str:
    """Stream frames from ESP32 (or mock), write every sample to CSV, return csv_path."""
    os.makedirs(os.path.dirname(csv_path), exist_ok=True)

    if mock:
        print(f"[CHAR] Running in --mock mode ({plant.name}) | Saving to {csv_path}")
        ser_mgr = MockSerialManager(plant=plant, t_init_c=45.0, dt_sim_s=5.0, sleep_s=0.02)
    else:
        print(f"[CHAR] Connecting to ESP32 on {port} at {baud} bps | Saving to {csv_path}")
        ser_mgr = SerialManager(port=port, baudrate=baud)

    # Clamp auto-cycle upper target below 85°C hard safety limit to protect the probe cable
    t_hard_safe = 85.0
    t_high = min(t_high, t_hard_safe)
    phase = "HEAT" if auto_cycle else "PASSIVE"
    if auto_cycle:
        print(f"[CHAR] Auto-cycle ON: heating to {t_high:.1f}°C (hard cutoff {t_hard_safe:.1f}°C), then cooling to {t_low:.1f}°C.")
        ser_mgr.send_command("H")
    else:
        print("[CHAR] Passive logging: heat the water, then let it cool down. Press Ctrl+C when done.")

    print("-" * 86)
    print(f"{'Time':<10} {'Elapsed':>8} {'T_water':>9} {'T_amb':>8} {'I_rms':>8} {'Power':>8} {'Phase':<10}")
    print("-" * 86)

    start_wall = time.time()
    sim_elapsed_s = 0.0
    sample_count = 0

    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        f.flush()

        try:
            while True:
                frame = ser_mgr.read_frame()
                if frame is None:
                    continue

                now = datetime.now()
                if mock:
                    sim_elapsed_s += 5.0
                    elapsed_s = sim_elapsed_s
                else:
                    elapsed_s = time.time() - start_wall

                t_amb = frame.t_amb_c if frame.t_amb_c is not None else plant.t_ambient_c
                power_w = frame.i_rms_a * voltage_v

                if auto_cycle:
                    if frame.t_water_c >= t_hard_safe:
                        phase = "COOL"
                        ser_mgr.send_command("L")
                    elif phase == "HEAT" and frame.t_water_c >= t_high:
                        phase = "COOL"
                        ser_mgr.send_command("L")
                    elif phase == "COOL" and frame.t_water_c <= t_low:
                        ser_mgr.send_command("L")
                        print("[CHAR] Completed full HEAT -> COOL cycle.")
                        break
                    else:
                        ser_mgr.send_command("H" if phase == "HEAT" else "L")

                row = {
                    "timestamp": now.isoformat(timespec="seconds"),
                    "elapsed_s": f"{elapsed_s:.2f}",
                    "t_water_c": f"{frame.t_water_c:.3f}",
                    "t_amb_c": f"{t_amb:.3f}",
                    "i_rms_a": f"{frame.i_rms_a:.3f}",
                    "power_w": f"{power_w:.2f}",
                    "relay_state": int(frame.relay_state),
                }
                writer.writerow(row)
                f.flush()
                sample_count += 1

                if not mock or sample_count % 5 == 0 or sample_count <= 3:
                    print(
                        f"{now.strftime('%H:%M:%S'):<10} "
                        f"{elapsed_s / 60.0:>6.1f} m "
                        f"{frame.t_water_c:>7.2f}°C "
                        f"{t_amb:>6.2f}°C "
                        f"{frame.i_rms_a:>6.2f} A "
                        f"{power_w:>6.0f} W "
                        f"{phase:<10}"
                    )

                if duration_min is not None and elapsed_s >= duration_min * 60.0:
                    print(f"[CHAR] Reached target duration ({duration_min:.1f} min).")
                    break

        except KeyboardInterrupt:
            print("\n[CHAR] Recording stopped by user (Ctrl+C).")
        finally:
            ser_mgr.close()

    print(f"[CHAR] Saved {sample_count} samples to {csv_path}")
    return csv_path


def load_csv_trace(csv_path: str) -> Dict[str, np.ndarray]:
    """Load recorded characterization CSV into NumPy arrays."""
    elapsed, t_water, t_amb, i_rms, power_w = [], [], [], [], []
    with open(csv_path, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            try:
                elapsed.append(float(row["elapsed_s"]))
                t_water.append(float(row["t_water_c"]))
                t_amb.append(float(row.get("t_amb_c", 21.0)))
                i_rms.append(float(row.get("i_rms_a", 0.0)))
                power_w.append(float(row["power_w"]))
            except (KeyError, ValueError):
                continue

    return {
        "elapsed_s": np.asarray(elapsed, dtype=float),
        "t_water": np.asarray(t_water, dtype=float),
        "t_amb": np.asarray(t_amb, dtype=float),
        "i_rms": np.asarray(i_rms, dtype=float),
        "power_w": np.asarray(power_w, dtype=float),
    }


def analyze_and_plot(csv_path: str, plant: PlantConfig, show_plot: bool = False) -> None:
    """Fit pure 1R1C parameters from CSV trace, print summary, and save diagnostic PNG."""
    data = load_csv_trace(csv_path)
    n = len(data["t_water"])
    if n < 12:
        print(f"[WARN] Only {n} samples in {csv_path}; need at least 12 samples with both heating and cooling.")
        return

    elapsed = data["elapsed_s"]
    t_water = data["t_water"]
    t_amb = data["t_amb"]
    power_w = data["power_w"]
    dts = np.diff(elapsed)

    # Pure physics fit (blend_prior=0.0 so nominal preset does not bias characterization)
    twin = ThermalTwin1R1C(plant=plant)
    params = twin.fit_from_traces(
        t_water=t_water,
        power_w=power_w,
        dt_s=dts,
        t_amb_c=t_amb,
        blend_prior=0.0,
    )

    # Open-loop rollout using fitted parameters and actual measured power & ambient temp
    t_sim = np.empty_like(t_water)
    t_sim[0] = t_water[0]
    p_eff = max(params.heater_power_w, 1.0)
    for k in range(n - 1):
        u_k = power_w[k] / p_eff
        t_sim[k + 1] = twin.step_temperature(
            t_curr_c=t_sim[k],
            relay_u=u_k,
            dt_s=max(dts[k], 0.1),
            t_amb_c=float(t_amb[k]),
        )

    rollout_rmse = float(np.sqrt(np.mean((t_water - t_sim) ** 2)))
    n_on = int(np.sum(power_w[:-1] > 200.0))
    n_off = int(np.sum(power_w[:-1] < 50.0))
    eq_liters = params.c_th_j_per_k / WATER_CP_J_PER_KG_K
    tau_s = params.r_th_k_per_w * params.c_th_j_per_k

    print("\n" + "=" * 72)
    print(f"1R1C PLANT CHARACTERIZATION SUMMARY ({os.path.basename(csv_path)})")
    print("=" * 72)
    print(f"  Samples logged       : {n}  ({elapsed[-1] / 60.0:.1f} min total)")
    print(f"  Heating / Cooling    : {n_on} ON pairs  |  {n_off} OFF pairs")
    print(f"  Mean ambient T_amb   : {float(np.mean(t_amb)):.2f} °C  (min {float(np.min(t_amb)):.2f}, max {float(np.max(t_amb)):.2f})")
    print(f"  Measured P_heater    : {params.heater_power_w:.1f} W")
    print("-" * 72)
    print(f"  C_th (Thermal Mass)  : {params.c_th_j_per_k:.1f} J/K  ({params.c_th_j_per_k / 1000.0:.2f} kJ/K  ≈ {eq_liters:.2f} L water)")
    print(f"  R_th (Insulation)    : {params.r_th_k_per_w:.4f} K/W")
    print(f"  tau = R_th * C_th    : {tau_s / 60.0:.1f} min  ({tau_s / 3600.0:.2f} h)")
    print(f"  1-step fit RMSE      : {params.fit_rmse_c:.4f} °C")
    print(f"  Full rollout RMSE    : {rollout_rmse:.3f} °C")
    print("=" * 72)
    if n_on == 0 or n_off == 0:
        print("  [NOTE] Both heating (ON) and cooling (OFF) segments are required to fit C_th and R_th.")

    # Save 3-panel characterization plot
    try:
        import matplotlib
        if not show_plot:
            matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("[WARN] matplotlib not installed; skipping PNG plot generation.")
        return

    t_min = elapsed / 60.0
    dT_dt_min = (np.diff(t_water) / np.maximum(dts, 1e-6)) * 60.0
    delta_amb = t_water[:-1] - t_amb[:-1]
    on_mask = power_w[:-1] > 200.0
    off_mask = power_w[:-1] < 50.0

    fig = plt.figure(figsize=(11, 7.5))
    gs = fig.add_gridspec(2, 2, height_ratios=[1.25, 1.0], hspace=0.35, wspace=0.25)

    # Panel 1 (top, full width): Measured T_water vs Fitted 1R1C Rollout
    ax1 = fig.add_subplot(gs[0, :])
    ax1.plot(t_min, t_water, label="Measured T_water (DS18B20)", color="#1f77b4", lw=2.0)
    ax1.plot(t_min, t_sim, "--", label=f"1R1C Fit (RMSE={rollout_rmse:.2f}°C)", color="#2ca02c", lw=2.0)
    ax1.plot(t_min, t_amb, ":", label=f"Measured T_amb (LM35, avg {np.mean(t_amb):.1f}°C)", color="#64748b", lw=1.4)
    for k in range(n - 1):
        if on_mask[k]:
            ax1.axvspan(t_min[k], t_min[k + 1], color="#e67e22", alpha=0.14, lw=0)
    ax1.set_title(
        f"1R1C Characterization: C_th={params.c_th_j_per_k/1000:.2f} kJ/K (~{eq_liters:.2f} L), "
        f"R_th={params.r_th_k_per_w:.3f} K/W, tau={tau_s/60:.1f} min, P={params.heater_power_w:.0f} W"
    )
    ax1.set_xlabel("Elapsed Time (min)")
    ax1.set_ylabel("Temperature (°C)")
    ax1.grid(True, alpha=0.3)
    ax1.legend(loc="best", fontsize=9)

    # Panel 2 (bottom-left): Slopes dT/dt vs (T_water - T_amb)
    ax2 = fig.add_subplot(gs[1, 0])
    if np.any(off_mask):
        ax2.scatter(delta_amb[off_mask], dT_dt_min[off_mask], s=18, alpha=0.65, color="#1f77b4", label="Cooling (OFF)")
    if np.any(on_mask):
        ax2.scatter(delta_amb[on_mask], dT_dt_min[on_mask], s=18, alpha=0.65, color="#e67e22", label="Heating (ON)")
    x_line = np.linspace(max(0.0, float(np.min(delta_amb)) - 2.0), float(np.max(delta_amb)) + 2.0, 50)
    b_est = 1.0 / max(params.r_th_k_per_w * params.c_th_j_per_k, 1e-6)
    a_est = 1.0 / max(params.c_th_j_per_k, 1e-6)
    ax2.plot(x_line, -b_est * x_line * 60.0, color="#1e3a8a", lw=1.8, label="OFF fit (-b)")
    ax2.plot(x_line, (a_est * params.heater_power_w - b_est * x_line) * 60.0, color="#9a3412", lw=1.8, label="ON fit (aP - bΔT)")
    ax2.axhline(0.0, color="#94a3b8", lw=0.9)
    ax2.set_xlabel("T_water - T_amb (°C)")
    ax2.set_ylabel("Slope dT/dt (°C/min)")
    ax2.set_title("Extracted Heating & Cooling Slopes")
    ax2.grid(True, alpha=0.3)
    ax2.legend(loc="best", fontsize=8)

    # Panel 3 (bottom-right): Measured Power & Ambient Temp
    ax3 = fig.add_subplot(gs[1, 1])
    ax3.plot(t_min, power_w, color="#e67e22", lw=1.8, label="Measured Power (W)")
    ax3.set_xlabel("Elapsed Time (min)")
    ax3.set_ylabel("Electrical Power (W)", color="#c2410c")
    ax3.grid(True, alpha=0.3)
    ax3_r = ax3.twinx()
    ax3_r.plot(t_min, t_amb, color="#475569", lw=1.5, ls="--", label="T_amb (°C)")
    ax3_r.set_ylabel("Ambient Temp (°C)", color="#475569")
    ax3.set_title("Heater Power (CT) & Room Ambient (LM35)")

    png_path = os.path.splitext(csv_path)[0] + "_fit.png"
    fig.savefig(png_path, dpi=150, bbox_inches="tight")
    print(f"[CHAR] Saved diagnostic plot to {png_path}")
    if show_plot:
        plt.show()
    plt.close(fig)


def run_draw_test(
    plant: PlantConfig,
    port: str,
    baud: int,
    csv_path: str,
    r_th: float,
    c_th: float,
    mock: bool = False,
    duration_min: Optional[float] = None,
    voltage_v: float = 230.0,
    show_plot: bool = False,
) -> None:
    """
    Live Sensorless Draw Detector test (assumes kettle is already hot, relay stays OFF).
    Logs every 5s frame to a new timestamped CSV, detects cold-water pours live, and saves a 2-panel plot.
    """
    os.makedirs(os.path.dirname(csv_path), exist_ok=True)
    detector = SensorlessDrawDetector(plant=plant, r_th_k_per_w=r_th, c_th_j_per_k=c_th)

    if mock:
        print(f"[DRAW] Running in --mock draw-test mode | Saving to {csv_path}")
        ser_mgr = MockSerialManager(plant=plant, t_init_c=70.0, dt_sim_s=5.0, sleep_s=0.05)
    else:
        print(f"[DRAW] Connecting to ESP32 on {port} at {baud} bps | Saving to {csv_path}")
        ser_mgr = SerialManager(port=port, baudrate=baud)

    ser_mgr.send_command("L")  # Keep relay OFF (kettle is already hot)
    print(f"[DRAW] Using calibrated model: C_th={c_th:.1f} J/K, R_th={r_th:.3f} K/W, thresh=-{plant.draw_residual_thresh_c_per_min:.2f} °C/min")
    print("[DRAW] Wait ~1 min for a quiet baseline, pour your 3 syringes of cold water, wait ~2 min, then press Ctrl+C.")
    print("-" * 92)
    print(f"{'Time':<10} {'Elapsed':>8} {'T_water':>9} {'T_amb':>8} {'Slope':>11} {'Residual':>11} {'State':<14}")
    print("-" * 92)

    start_wall = time.time()
    sim_elapsed_s = 0.0
    events: List[DrawEvent] = []
    elapsed_hist: List[float] = []
    temp_hist: List[float] = []
    res_hist: List[float] = []
    flag_hist: List[bool] = []
    prev_t: Optional[float] = None
    prev_el: Optional[float] = None
    ema_t: Optional[float] = None
    ema_prev_t: Optional[float] = None
    ema_exp: float = 0.0

    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        f.flush()

        try:
            while True:
                frame = ser_mgr.read_frame()
                if frame is None:
                    continue

                ser_mgr.send_command("L")  # Keep watchdog alive with relay OFF
                now = datetime.now()
                if mock:
                    sim_elapsed_s += 5.0
                    elapsed_s = sim_elapsed_s
                    # Inject a synthetic 4.5°C cold pour around t = 60..75s in mock mode
                    if 60.0 <= elapsed_s <= 75.0:
                        ser_mgr.t_water_c -= 1.2
                        frame.t_water_c = ser_mgr.t_water_c
                else:
                    elapsed_s = time.time() - start_wall

                t_amb = frame.t_amb_c if frame.t_amb_c is not None else plant.t_ambient_c
                power_w = frame.i_rms_a * voltage_v

                # Compute live matched-EMA residual for display & plotting
                dt_s = (elapsed_s - prev_el) if prev_el is not None else 5.0
                if ema_t is None:
                    ema_t = frame.t_water_c
                    ema_prev_t = frame.t_water_c
                    obs_rate = 0.0
                    res_rate = 0.0
                else:
                    alpha = detector.ema_alpha
                    ema_t = alpha * frame.t_water_c + (1.0 - alpha) * ema_t
                    dt_min = max(dt_s / 60.0, 1e-4)
                    obs_rate = (ema_t - ema_prev_t) / dt_min
                    raw_exp = -((ema_prev_t - t_amb) / (r_th * c_th)) * 60.0
                    ema_exp = alpha * raw_exp + (1.0 - alpha) * ema_exp
                    res_rate = obs_rate - ema_exp
                    ema_prev_t = ema_t

                prev_t = frame.t_water_c
                prev_el = elapsed_s

                ts_for_det = datetime.fromtimestamp(start_wall + elapsed_s) if mock else now
                ev = detector.update(ts_for_det, frame.t_water_c, 0)
                if ev is not None:
                    events.append(ev)
                    print(
                        f"\n>>> DRAW DETECTED! duration={ev.duration_s:.0f}s | "
                        f"deltaT={ev.delta_t_c:.2f}°C | energy={ev.est_energy_kwh * 1000:.1f} Wh | "
                        f"est_volume={ev.est_liters * 1000:.0f} mL ({ev.est_liters:.3f} L)\n"
                    )

                flagged = res_rate < -plant.draw_residual_thresh_c_per_min
                elapsed_hist.append(elapsed_s)
                temp_hist.append(frame.t_water_c)
                res_hist.append(res_rate)
                flag_hist.append(flagged)

                writer.writerow({
                    "timestamp": now.isoformat(timespec="seconds"),
                    "elapsed_s": f"{elapsed_s:.2f}",
                    "t_water_c": f"{frame.t_water_c:.3f}",
                    "t_amb_c": f"{t_amb:.3f}",
                    "i_rms_a": f"{frame.i_rms_a:.3f}",
                    "power_w": f"{power_w:.2f}",
                    "relay_state": int(frame.relay_state),
                })
                f.flush()

                state_str = "DRAW!" if flagged else "cooling"
                print(
                    f"{now.strftime('%H:%M:%S'):<10} "
                    f"{elapsed_s / 60.0:>6.1f} m "
                    f"{frame.t_water_c:>7.2f}°C "
                    f"{t_amb:>6.2f}°C "
                    f"{obs_rate:>+8.2f}/m "
                    f"{res_rate:>+8.2f}/m "
                    f"{state_str:<14}"
                )

                if duration_min is not None and elapsed_s >= duration_min * 60.0:
                    break
        except KeyboardInterrupt:
            print("\n[DRAW] Test stopped by user (Ctrl+C).")
        finally:
            ser_mgr.close()

    final_ev = detector.flush()
    if final_ev is not None:
        events.append(final_ev)

    print("\n" + "=" * 72)
    print(f"DRAW DETECTION TEST SUMMARY ({os.path.basename(csv_path)})")
    print("=" * 72)
    print(f"  Samples logged : {len(temp_hist)}  ({(elapsed_hist[-1] / 60.0) if elapsed_hist else 0.0:.1f} min)")
    print(f"  Draws detected : {len(events)}")
    for idx, ev in enumerate(events, 1):
        print(
            f"    Draw #{idx}: duration={ev.duration_s:.0f} s | deltaT={ev.delta_t_c:.2f} °C | "
            f"energy={ev.est_energy_kwh * 1000:.1f} Wh | est_volume={ev.est_liters * 1000:.0f} mL ({ev.est_liters:.3f} L)"
        )
    print("=" * 72)

    if len(temp_hist) < 4:
        return
    try:
        import matplotlib
        if not show_plot:
            matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return

    t_min = np.asarray(elapsed_hist) / 60.0
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(10, 6.2), sharex=True, gridspec_kw={"height_ratios": [1.1, 1.0]})
    ax1.plot(t_min, temp_hist, color="#1f77b4", lw=2.0, label="Measured T_water (DS18B20)")
    for k in range(len(t_min) - 1):
        if flag_hist[k]:
            ax1.axvspan(t_min[k], t_min[k + 1], color="#d62728", alpha=0.18, lw=0)
            ax2.axvspan(t_min[k], t_min[k + 1], color="#d62728", alpha=0.18, lw=0)
    ax1.set_ylabel("Water Temp (°C)")
    ax1.set_title(f"Sensorless Draw Detection Test ({len(events)} draw(s) detected)")
    ax1.grid(True, alpha=0.3)
    ax1.legend(loc="best", fontsize=9)

    ax2.plot(t_min, res_hist, color="#7c3aed", lw=1.9, label="Residual r_k (°C/min)")
    ax2.axhline(-plant.draw_residual_thresh_c_per_min, color="#d62728", ls="--", lw=1.6, label=f"Threshold (-{plant.draw_residual_thresh_c_per_min:.2f} °C/min)")
    ax2.axhline(0.0, color="#94a3b8", lw=0.9)
    ax2.set_xlabel("Elapsed Time (min)")
    ax2.set_ylabel("Residual r_k (°C/min)")
    ax2.grid(True, alpha=0.3)
    ax2.legend(loc="best", fontsize=9)

    png_path = os.path.splitext(csv_path)[0] + "_plot.png"
    fig.savefig(png_path, dpi=150, bbox_inches="tight")
    print(f"[DRAW] Saved draw-detection plot to {png_path}")
    if show_plot:
        plt.show()
    plt.close(fig)


def main() -> None:
    parser = argparse.ArgumentParser(description="Characterize kettle/boiler 1R1C thermal parameters from live or CSV data.")
    parser.add_argument("--plant", choices=["kettle", "boiler"], default="kettle", help="Nominal tank preset for bounds.")
    parser.add_argument("--port", default="/dev/ttyUSB0", help="ESP32 USB serial port.")
    parser.add_argument("--baud", type=int, default=115200, help="Serial baud rate.")
    parser.add_argument("--mock", action="store_true", help="Run with software mock ESP32 (no hardware needed).")
    parser.add_argument("--auto-cycle", action="store_true", help="Automatically cycle relay ON to --t-high then OFF to --t-low.")
    parser.add_argument("--t-high", type=float, default=75.0, help="Auto-cycle upper temperature (°C, capped at 85°C).")
    parser.add_argument("--t-low", type=float, default=55.0, help="Auto-cycle lower temperature (°C).")
    parser.add_argument("--duration-min", type=float, default=None, help="Optional maximum recording duration in minutes.")
    parser.add_argument("--draw-test", action="store_true", help="Live cold-water pour test (kettle already hot, relay OFF).")
    parser.add_argument("--r-th", type=float, default=0.910, help="Calibrated R_th [K/W] for --draw-test (default: 0.910).")
    parser.add_argument("--c-th", type=float, default=4213.9, help="Calibrated C_th [J/K] for --draw-test (default: 4213.9).")
    parser.add_argument("--csv", default=None, help="Offline mode: analyze an existing characterization CSV file.")
    parser.add_argument("--show", action="store_true", help="Display matplotlib plot window interactively.")
    args = parser.parse_args()

    plant = KETTLE_PROTOTYPE if args.plant == "kettle" else BOILER_80L

    if args.csv:
        analyze_and_plot(args.csv, plant=plant, show_plot=args.show)
        return

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if args.draw_test:
        csv_path = os.path.join(DATA_DIR, f"draw_test_{args.plant}_{stamp}.csv")
        run_draw_test(
            plant=plant,
            port=args.port,
            baud=args.baud,
            csv_path=csv_path,
            r_th=args.r_th,
            c_th=args.c_th,
            mock=args.mock,
            duration_min=args.duration_min,
            show_plot=args.show,
        )
        return

    csv_path = os.path.join(DATA_DIR, f"char_{args.plant}_{stamp}.csv")
    record_live_session(
        plant=plant,
        port=args.port,
        baud=args.baud,
        csv_path=csv_path,
        mock=args.mock,
        auto_cycle=args.auto_cycle,
        t_high=args.t_high,
        t_low=args.t_low,
        duration_min=args.duration_min,
    )
    analyze_and_plot(csv_path, plant=plant, show_plot=args.show)


if __name__ == "__main__":
    main()
