"""
End-to-End Validation & Savings Benchmark for the Smart Boiler Edge-AI Package.

Run from CAPUEE_Project/ directory:
    python3 -m edge_ai.benchmark_savings

Validates:
  1. Module A (SensorlessDrawDetector): Precision & Recall on noisy temperature traces
  2. Module B (ThermalTwin1R1C): Online R_th and C_th recovery accuracy
  3. Module C (HabitForecaster): Held-out 7-day Brier Score & ROC-AUC
  4. Module D (LookAheadMPCScheduler): 7-day cost, energy & comfort benchmark comparing:
       - Baseline: Conventional Fixed Thermostat (60°C ± 2°C)
       - Iteration 1: Price-Percentile Rule Controller (P25 -> 70°C, Normal -> 60°C, P75 -> 50°C)
       - Iteration 2: Edge-AI Habit Forecaster + Bellman DP Look-Ahead Optimizer
"""

import os
from datetime import datetime, timedelta
from typing import Dict, List, Tuple
import numpy as np

from .config import BOILER_80L, PlantConfig
from .draw_detector import SensorlessDrawDetector
from .habit_forecaster import HabitForecaster
from .mpc_scheduler import LookAheadMPCScheduler
from .thermal_twin import ThermalParams, ThermalTwin1R1C


def generate_spanish_esios_prices(n_days: int, rng: np.random.Generator) -> np.ndarray:
    """
    Generate realistic hourly Spanish PVPC / ESIOS electricity prices [€/kWh]:
    - Night valley (02:00-06:00): low (~0.09 €/kWh)
    - Morning shoulder (07:00-10:00): moderate-high (~0.17 €/kWh)
    - Midday solar surplus (11:00-16:00): very cheap (~0.04-0.06 €/kWh)
    - Evening peak (19:00-22:00): expensive (~0.26-0.31 €/kWh)
    """
    base_24h = np.array([
        0.11, 0.09, 0.08, 0.07, 0.07, 0.08,
        0.13, 0.18, 0.19, 0.15, 0.09, 0.05,
        0.04, 0.03, 0.04, 0.05, 0.09, 0.15,
        0.22, 0.28, 0.30, 0.27, 0.20, 0.14,
    ], dtype=float)
    prices = []
    for d in range(n_days):
        # Day-to-day solar/wind volatility
        day_scale = rng.uniform(0.85, 1.18)
        noise = rng.normal(0.0, 0.012, size=24)
        day_curve = np.clip(base_24h * day_scale + noise, 0.02, 0.38)
        prices.append(day_curve)
    return np.concatenate(prices)


def generate_household_draws(start_ts: datetime, n_days: int, rng: np.random.Generator) -> Tuple[List[datetime], np.ndarray, np.ndarray]:
    """
    Simulate realistic household hot-water routine:
    - Weekdays: morning shower ~07:00 (88% prob), evening shower ~21:00 (82% prob)
    - Weekends: late morning shower ~10:00 (85% prob), evening shower ~20:00 (70% prob)
    - Small background probability of occasional random draws.
    """
    n_hours = n_days * 24
    timestamps = [start_ts + timedelta(hours=i) for i in range(n_hours)]
    y_draw = np.zeros(n_hours, dtype=float)
    q_draw_kwh = np.zeros(n_hours, dtype=float)

    for i, ts in enumerate(timestamps):
        h = ts.hour
        is_wknd = ts.weekday() >= 5
        if not is_wknd:
            if h == 7:
                p = 0.88
            elif h == 8:
                p = 0.18
            elif h == 21:
                p = 0.82
            elif h == 20:
                p = 0.15
            else:
                p = 0.015
        else:
            if h == 10:
                p = 0.85
            elif h == 11:
                p = 0.22
            elif h == 20:
                p = 0.70
            elif h == 19:
                p = 0.18
            else:
                p = 0.02

        if rng.random() < p:
            y_draw[i] = 1.0
            # Typical 30-45L shower extracts ~1.2-1.8 kWh of thermal energy
            q_draw_kwh[i] = float(rng.uniform(1.2, 1.8))

    return timestamps, y_draw, q_draw_kwh


def compute_roc_auc(y_true: np.ndarray, y_score: np.ndarray) -> float:
    """Exact Mann-Whitney U ROC-AUC without scikit-learn."""
    pos = y_score[y_true > 0.5]
    neg = y_score[y_true <= 0.5]
    if len(pos) == 0 or len(neg) == 0:
        return 0.5
    diffs = pos[:, None] - neg[None, :]
    return float(np.mean((diffs > 0) + 0.5 * (diffs == 0)))


def validate_detector_and_twin(plant: PlantConfig, rng: np.random.Generator) -> None:
    """Test Module A (Sensorless Draw Detector) and Module B (1R1C Thermal Twin) on 1-min noisy traces."""
    # True physical boiler slightly different from nominal guess to verify parameter learning!
    true_params = ThermalParams(
        r_th_k_per_w=0.58,
        c_th_j_per_k=85.0 * 4186.0,   # 85L effective thermal mass
        heater_power_w=1950.0,
    )
    true_twin = ThermalTwin1R1C(plant=plant, params=true_params)

    # Simulate 3 days at 1-minute resolution (4320 steps) under a simple thermostat + 6 showers
    n_mins = 3 * 24 * 60
    dt_s = 60.0
    t0 = datetime(2026, 11, 2, 0, 0)
    shower_starts_min = [7 * 60, 21 * 60, 31 * 60, 45 * 60, 55 * 60, 69 * 60]
    shower_dur_min = 10

    temps_true = np.zeros(n_mins)
    temps_meas = np.zeros(n_mins)
    powers = np.zeros(n_mins)
    relays = np.zeros(n_mins, dtype=int)
    temps_true[0] = 58.0
    relay = 0

    for k in range(n_mins):
        # Sensor noise (~0.04°C std, realistic for 12-bit DS18B20)
        temps_meas[k] = temps_true[k] + rng.normal(0.0, 0.04)
        # Simple hysteresis thermostat
        if temps_meas[k] < 56.0:
            relay = 1
        elif temps_meas[k] > 62.0:
            relay = 0
        relays[k] = relay
        powers[k] = true_params.heater_power_w * relay

        # Check if inside a true 10-min shower (1.5 kWh spread over 10 mins)
        q_step_j = 0.0
        for s_start in shower_starts_min:
            if s_start <= k < s_start + shower_dur_min:
                q_step_j = (1.5 * 3_600_000.0) / shower_dur_min
                break

        if k < n_mins - 1:
            temps_true[k + 1] = true_twin.step_temperature(temps_true[k], relay, dt_s, q_draw_j=q_step_j)

    # 1) Test Module B: Thermal Twin Identification starting from perturbed nominal guess
    est_twin = ThermalTwin1R1C(plant=plant)
    learned = est_twin.fit_from_traces(temps_meas, powers, dt_s, blend_prior=0.0)
    r_err = abs(learned.r_th_k_per_w - true_params.r_th_k_per_w) / true_params.r_th_k_per_w * 100.0
    c_err = abs(learned.c_th_j_per_k - true_params.c_th_j_per_k) / true_params.c_th_j_per_k * 100.0

    # 2) Test Module A: Sensorless Draw Detector
    detector = SensorlessDrawDetector(plant=plant, r_th_k_per_w=learned.r_th_k_per_w, c_th_j_per_k=learned.c_th_j_per_k)
    detected_events = []
    for k in range(n_mins):
        ev = detector.update(t0 + timedelta(minutes=k), temps_meas[k], int(relays[k]))
        if ev is not None:
            detected_events.append(ev)
    last_ev = detector.flush()
    if last_ev is not None:
        detected_events.append(last_ev)

    # Match detected events within ±15 min of ground-truth shower starts
    matched = 0
    for s_start in shower_starts_min:
        s_ts = t0 + timedelta(minutes=s_start)
        if any(abs((ev.timestamp - s_ts).total_seconds()) <= 900 for ev in detected_events):
            matched += 1
    precision = matched / max(len(detected_events), 1)
    recall = matched / len(shower_starts_min)

    print("=" * 78)
    print("1. PHYSICAL DIGITAL TWIN & SENSORLESS DRAW DETECTOR VALIDATION (3-Day 1-min)")
    print("=" * 78)
    print(f"  1R1C Thermal Twin Recovery:")
    print(f"    True  R_th = {true_params.r_th_k_per_w:.3f} K/W | Learned R_th = {learned.r_th_k_per_w:.3f} K/W (error: {r_err:.1f}%)")
    print(f"    True  C_th = {true_params.c_th_j_per_k/1000:.1f} kJ/K | Learned C_th = {learned.c_th_j_per_k/1000:.1f} kJ/K (error: {c_err:.1f}%)")
    print(f"    1-Step Temp Fit RMSE: {learned.fit_rmse_c:.4f} °C  |  Learned τ_cool = {learned.tau_loss_hours:.1f} h")
    print(f"  Sensorless Water-Draw Detector (No Flow Meter):")
    print(f"    True Showers: {len(shower_starts_min)} | Detected: {len(detected_events)} | Precision: {precision*100:.0f}% | Recall: {recall*100:.0f}%")
    if detected_events:
        avg_e = np.mean([e.est_energy_kwh for e in detected_events])
        print(f"    Estimated Mean Shower Energy: {avg_e:.2f} kWh (True: 1.50 kWh)")


def simulate_strategy(
    mode: str,
    plant: PlantConfig,
    twin: ThermalTwin1R1C,
    timestamps: List[datetime],
    prices: np.ndarray,
    y_draw: np.ndarray,
    q_draw_kwh: np.ndarray,
    forecaster: HabitForecaster,
) -> Dict:
    """Simulate 7-day operation at 5-minute resolution for fair comparison across all 3 controllers."""
    n_hours = len(prices)
    sub_steps = 12  # 5-minute steps per hour
    dt_s = 3600.0 / sub_steps
    e_step_kwh = (twin.params.heater_power_w * (dt_s / 3600.0)) / 1000.0

    scheduler = LookAheadMPCScheduler(plant=plant, twin=twin, lambda_comfort=0.045)

    t_curr = 58.0
    relay = 0
    total_kwh = 0.0
    total_cost = 0.0
    low_price_kwh = 0.0
    shower_temps: List[float] = []

    hourly_temps = np.zeros(n_hours)
    hourly_targets = np.zeros(n_hours)
    hourly_power_kw = np.zeros(n_hours)
    hourly_probs = np.zeros(n_hours)

    # Precompute daily P25 / P75 thresholds for Iteration 1
    daily_p25 = [np.percentile(prices[d * 24 : (d + 1) * 24], 25) for d in range(n_hours // 24)]
    daily_p75 = [np.percentile(prices[d * 24 : (d + 1) * 24], 75) for d in range(n_hours // 24)]

    for h in range(n_hours):
        day_idx = h // 24
        p_now = prices[h]
        p25, p75 = daily_p25[day_idx], daily_p75[day_idx]

        # Decide hour's target temperature according to controller strategy
        if mode == "baseline":
            t_target = 60.0
        elif mode == "iter1_price":
            if p_now <= p25:
                t_target = 70.0
            elif p_now >= p75:
                t_target = 50.0
            else:
                t_target = 60.0
        elif mode == "iter2_edge_ai":
            # Receding-horizon 24h MPC look-ahead (wrap final hours gently if <24 left)
            if h + 24 <= n_hours:
                p_slice = prices[h : h + 24]
            else:
                p_slice = np.concatenate([prices[h:], prices[: (h + 24) - n_hours]])
            p_dem, q_exp = forecaster.forecast_24h(timestamps[h], horizon_hours=24)
            hourly_probs[h] = p_dem[0]
            plan = scheduler.solve(
                t_current_c=t_curr,
                prices_eur_kwh=p_slice,
                p_demand=p_dem,
                expected_q_draw_j=q_exp,
            )
            t_target = float(plan.t_target_schedule_c[0])
        else:
            raise ValueError(f"Unknown mode: {mode}")

        hourly_temps[h] = t_curr
        hourly_targets[h] = t_target

        # Record shower comfort temperature at start of shower hour
        if y_draw[h] > 0.5:
            shower_temps.append(t_curr)

        # Simulate 5-minute physical substeps within hour h
        hour_kwh = 0.0
        q_step_j = (q_draw_kwh[h] * 3_600_000.0) / 2.0 if y_draw[h] > 0.5 else 0.0  # Shower takes first 10 mins (2 substeps)
        for s in range(sub_steps):
            # ±2°C hysteresis around t_target
            if t_curr <= t_target - 2.0:
                relay = 1
            elif t_curr >= t_target + 2.0:
                relay = 0
            if t_curr >= plant.t_hard_cutoff_c:
                relay = 0

            step_q = q_step_j if s < 2 else 0.0
            t_curr = twin.step_temperature(t_curr, relay, dt_s, q_draw_j=step_q)

            if relay == 1:
                hour_kwh += e_step_kwh
                total_kwh += e_step_kwh
                total_cost += e_step_kwh * p_now
                if p_now <= p25:
                    low_price_kwh += e_step_kwh

        hourly_power_kw[h] = hour_kwh

    avg_price = total_cost / max(total_kwh, 1e-6)
    low_price_share = (low_price_kwh / max(total_kwh, 1e-6)) * 100.0
    comfort_ok = np.mean([t >= plant.t_comfort_c - 3.0 for t in shower_temps]) * 100.0 if shower_temps else 100.0
    min_shower_t = float(np.min(shower_temps)) if shower_temps else 60.0

    return {
        "mode": mode,
        "total_kwh": total_kwh,
        "total_cost_eur": total_cost,
        "avg_price_eur_kwh": avg_price,
        "low_price_share_pct": low_price_share,
        "comfort_ok_pct": comfort_ok,
        "min_shower_temp_c": min_shower_t,
        "hourly_temps": hourly_temps,
        "hourly_targets": hourly_targets,
        "hourly_power_kw": hourly_power_kw,
        "hourly_probs": hourly_probs,
    }


def save_benchmark_plot(
    prices_test: np.ndarray,
    y_test: np.ndarray,
    res_base: Dict,
    res_i1: Dict,
    res_ai: Dict,
    out_path: str,
) -> None:
    """Save clean zero-blue 3-panel report figure comparing the 3 control strategies over 48 hours."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("Matplotlib unavailable; skipping plot generation.")
        return

    INK = "#18181B"
    SAGE = "#4A6B53"
    BRICK = "#B9382C"
    SAND = "#D6C5B3"
    MUTED = "#71717A"

    # Show 48 hours (2 representative days: Weekday + Weekend transition)
    sl = slice(72, 120)  # Days 4 & 5 of test week
    hours = np.arange(48)
    p_48 = prices_test[sl]
    draws_48 = np.where(y_test[sl] > 0.5)[0]

    fig, (ax1, ax2, ax3) = plt.subplots(3, 1, figsize=(11.5, 9.0), dpi=220, sharex=True)
    fig.patch.set_facecolor("#FFFFFF")

    # Panel 1: ESIOS Electricity Price + Learned Shower Probability
    ax1.set_title("Smart Boiler 48-Hour Benchmark: ESIOS Prices, Learned Habits & Thermal Trajectory", fontsize=13, fontweight="bold", color=INK, pad=10)
    ax1.fill_between(hours, 0, p_48, color=SAND, alpha=0.45, label="ESIOS Electricity Price (€/kWh)")
    ax1.plot(hours, p_48, color=INK, lw=2.0)
    ax1.set_ylabel("Price (€/kWh)", fontsize=10.5, fontweight="bold", color=INK)
    ax1.set_ylim(0, 0.36)
    ax1.grid(axis="y", linestyle=":", alpha=0.5)

    ax1_r = ax1.twinx()
    ax1_r.bar(hours, res_ai["hourly_probs"][sl] * 100.0, width=0.55, color=SAGE, alpha=0.65, label="Edge-AI Shower Prob. (%)")
    ax1_r.set_ylabel("Shower Prob. (%)", fontsize=10.5, fontweight="bold", color=SAGE)
    ax1_r.set_ylim(0, 110)
    for d_h in draws_48:
        ax1.axvline(d_h, color=BRICK, linestyle="--", lw=1.3, alpha=0.8)
    ax1.plot([], [], color=BRICK, linestyle="--", lw=1.3, label="Actual Shower Event")

    lines1, labels1 = ax1.get_legend_handles_labels()
    lines2, labels2 = ax1_r.get_legend_handles_labels()
    ax1.legend(lines1 + lines2, labels1 + labels2, loc="upper right", fontsize=8.8, frameon=True, facecolor="#FFFFFF")

    # Panel 2: Water Tank Temperature Trajectories
    ax2.plot(hours, res_base["hourly_temps"][sl], color=MUTED, linestyle="--", lw=1.8, label="Baseline: Fixed 60°C Thermostat")
    ax2.plot(hours, res_i1["hourly_temps"][sl], color=BRICK, linestyle="-.", lw=1.9, label="Iteration 1: Price-Percentile (P25/P75)")
    ax2.plot(hours, res_ai["hourly_temps"][sl], color=SAGE, lw=2.5, label="Iteration 2: Edge-AI Habit + Look-Ahead MPC")
    ax2.axhline(55.0, color=INK, linestyle=":", lw=1.2, label="Shower Comfort Target (55°C)")
    for d_h in draws_48:
        ax2.axvline(d_h, color=BRICK, linestyle="--", lw=1.1, alpha=0.55)
    ax2.set_ylabel("Tank Temp (°C)", fontsize=10.5, fontweight="bold", color=INK)
    ax2.set_ylim(35, 76)
    ax2.grid(axis="y", linestyle=":", alpha=0.5)
    ax2.legend(loc="lower right", fontsize=8.8, ncol=2, frameon=True, facecolor="#FFFFFF")

    # Panel 3: Hourly Energy Consumption Comparison (Shifting to Cheap Solar Hours)
    w = 0.36
    ax3.bar(hours - w/2, res_base["hourly_power_kw"][sl], width=w, color=MUTED, alpha=0.75, label="Baseline Energy (kWh)")
    ax3.bar(hours + w/2, res_ai["hourly_power_kw"][sl], width=w, color=SAGE, alpha=0.90, label="Edge-AI Energy (kWh)")
    ax3.set_ylabel("Hourly Energy (kWh)", fontsize=10.5, fontweight="bold", color=INK)
    ax3.set_xlabel("Simulation Hour (48-Hour Window)", fontsize=10.5, fontweight="bold", color=INK)
    ax3.grid(axis="y", linestyle=":", alpha=0.5)
    ax3.legend(loc="upper right", fontsize=9.0, frameon=True, facecolor="#FFFFFF")

    plt.tight_layout()
    plt.savefig(out_path, dpi=220, bbox_inches="tight", facecolor="#FFFFFF")
    plt.close(fig)
    print(f"\nSaved 48-hour benchmark plot to: {out_path}")


def main() -> None:
    rng = np.random.default_rng(42)
    plant = BOILER_80L

    # Step 1: Validate Module A & Module B on 1-minute noisy traces
    validate_detector_and_twin(plant, rng)

    # Step 2: Generate 21-day household dataset (14 days train, 7 days held-out test)
    start_ts = datetime(2026, 11, 2, 0, 0)  # Monday
    timestamps, y_draw, q_draw_kwh = generate_household_draws(start_ts, n_days=21, rng=rng)
    prices = generate_spanish_esios_prices(n_days=21, rng=rng)

    split = 14 * 24
    ts_train, y_train, q_train = timestamps[:split], y_draw[:split], q_draw_kwh[:split]
    ts_test, y_test, q_test = timestamps[split:], y_draw[split:], q_draw_kwh[split:]
    prices_test = prices[split:]

    # Step 3: Train Module C (HabitForecaster) on Days 1-14 and evaluate on Days 15-21
    forecaster = HabitForecaster(l2_reg=0.5, cold_start_days=7.0)
    train_stats = forecaster.fit(ts_train, y_train, draw_energies_kwh=q_train)
    test_probs = np.array([forecaster.predict_hour(ts) for ts in ts_test])
    test_brier = float(np.mean((test_probs - y_test) ** 2))
    test_auc = compute_roc_auc(y_test, test_probs)

    print("\n" + "=" * 78)
    print("2. HABIT FORECASTER ML VALIDATION (Train: Days 1-14 | Test: Unseen Days 15-21)")
    print("=" * 78)
    print(f"  Training Samples : {int(train_stats['samples'])} hours ({int(np.sum(y_train))} draw events)")
    print(f"  Test Brier Score : {test_brier:.4f} (lower is better; random = 0.25)")
    print(f"  Test ROC-AUC     : {test_auc:.4f} (1.00 = perfect discrimination)")
    print(f"  Sample Predictions -> Weekday 07:00: {forecaster.predict_hour(datetime(2026, 11, 16, 7, 0))*100:.0f}% | "
          f"Weekday 14:00: {forecaster.predict_hour(datetime(2026, 11, 16, 14, 0))*100:.0f}% | "
          f"Saturday 10:00: {forecaster.predict_hour(datetime(2026, 11, 21, 10, 0))*100:.0f}%")

    # Step 4: Benchmark all 3 strategies on the unseen 7-day test week
    twin = ThermalTwin1R1C(plant=plant)
    res_base = simulate_strategy("baseline", plant, twin, ts_test, prices_test, y_test, q_test, forecaster)
    res_i1 = simulate_strategy("iter1_price", plant, twin, ts_test, prices_test, y_test, q_test, forecaster)
    res_ai = simulate_strategy("iter2_edge_ai", plant, twin, ts_test, prices_test, y_test, q_test, forecaster)

    print("\n" + "=" * 78)
    print("3. 7-DAY UNSEEN TEST BENCHMARK: BASELINE vs. ITERATION 1 vs. ITERATION 2 EDGE-AI")
    print("=" * 78)
    header = f"{'Strategy':<28} {'kWh':>7} {'Cost €':>8} {'€/kWh':>8} {'Cost Sav':>9} {'Ene Sav':>8} {'Cheap%':>8} {'Comfort':>8}"
    print(header)
    print("-" * len(header))

    base_cost = res_base["total_cost_eur"]
    base_kwh = res_base["total_kwh"]
    for label, r in [
        ("Baseline (Fixed 60°C)", res_base),
        ("Iter 1 (Price P25/P75)", res_i1),
        ("Iter 2 (Edge-AI + MPC)", res_ai),
    ]:
        cost_sav = (1.0 - r["total_cost_eur"] / base_cost) * 100.0
        ene_sav = (1.0 - r["total_kwh"] / base_kwh) * 100.0
        print(
            f"{label:<28} {r['total_kwh']:>7.2f} {r['total_cost_eur']:>8.2f} "
            f"{r['avg_price_eur_kwh']:>8.3f} {cost_sav:>8.1f}% {ene_sav:>7.1f}% "
            f"{r['low_price_share_pct']:>7.1f}% {r['comfort_ok_pct']:>7.1f}%"
        )

    out_plot = os.path.join(os.path.dirname(os.path.abspath(__file__)), "benchmark_results.png")
    save_benchmark_plot(prices_test, y_test, res_base, res_i1, res_ai, out_plot)


if __name__ == "__main__":
    main()
