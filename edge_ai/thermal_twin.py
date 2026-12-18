"""Module B: Online 1R1C Thermal Digital Twin for Kettle / Domestic Boiler."""

from dataclasses import dataclass
from typing import Optional, Tuple
import numpy as np

from .config import PlantConfig


@dataclass
class ThermalParams:
    r_th_k_per_w: float       # Thermal resistance to ambient [K/W]
    c_th_j_per_k: float       # Thermal capacitance of water mass [J/K]
    heater_power_w: float     # Effective electrical heating power [W]
    fit_rmse_c: float = 0.0   # One-step prediction RMSE [°C]

    @property
    def tau_loss_hours(self) -> float:
        """Standby exponential cooling time constant τ = R_th * C_th [hours]."""
        return (self.r_th_k_per_w * self.c_th_j_per_k) / 3600.0

    @property
    def heating_rate_c_per_min(self) -> float:
        """No-loss heating slope P / C_th [°C/min]."""
        return (self.heater_power_w / self.c_th_j_per_k) * 60.0


class ThermalTwin1R1C:
    """
    Identifies and simulates a first-order 1R1C thermodynamic model:

        C_th * dT/dt = P_elec * u(t) - (T(t) - T_amb) / R_th - Q_draw(t)

    In discrete form (no-draw intervals):
        (T_{k+1} - T_k) / dt = a * P_elec_k - b * (T_k - T_amb)
    where a = 1 / C_th and b = 1 / (R_th * C_th).

    Because this is linear in (a, b), ordinary least squares (with robust outlier
    filtering to exclude water-draw drops) recovers both C_th and R_th reliably in <1 ms.
    """

    def __init__(self, plant: PlantConfig, params: Optional[ThermalParams] = None):
        self.plant = plant
        self.params = params or ThermalParams(
            r_th_k_per_w=plant.r_th_init_k_per_w,
            c_th_j_per_k=plant.c_th_init_j_per_k,
            heater_power_w=plant.heater_power_w,
            fit_rmse_c=0.0,
        )

    def fit_from_traces(
        self,
        t_water: np.ndarray,
        power_w: np.ndarray,
        dt_s: np.ndarray,
        draw_mask: Optional[np.ndarray] = None,
        t_amb_c: Optional[float] = None,
        blend_prior: float = 0.15,
    ) -> ThermalParams:
        """
        Estimate (R_th, C_th) from logged time-series traces.

        Args:
            t_water: 1D array of measured water temperatures [°C], length N.
            power_w: 1D array of measured electrical power [W] (from SCT-013), length N.
            dt_s: 1D array of step durations [s], length N-1 (or scalar).
            draw_mask: Optional boolean mask (length N-1) where True = active water draw (excluded).
            t_amb_c: Ambient temperature [°C] (defaults to plant.t_ambient_c).
            blend_prior: Small regularization weight toward previous parameters for online stability.
        """
        t_water = np.asarray(t_water, dtype=float)
        power_w = np.asarray(power_w, dtype=float)
        n = len(t_water)
        if n < 10:
            return self.params

        if t_amb_c is None:
            t_amb_arr = np.full(n - 1, float(self.plant.t_ambient_c), dtype=float)
        elif np.ndim(t_amb_c) == 0:
            t_amb_arr = np.full(n - 1, float(t_amb_c), dtype=float)
        else:
            t_amb_raw = np.asarray(t_amb_c, dtype=float)
            t_amb_arr = t_amb_raw[:-1] if len(t_amb_raw) == n else t_amb_raw

        if np.ndim(dt_s) == 0:
            dt = np.full(n - 1, float(dt_s), dtype=float)
        else:
            dt = np.asarray(dt_s, dtype=float)

        valid = (dt > 0.5) & (dt <= 300.0)
        if draw_mask is not None:
            valid = valid & (~np.asarray(draw_mask, dtype=bool))

        dT_dt = (t_water[1:] - t_water[:-1]) / np.maximum(dt, 1e-6)
        p_k = power_w[:-1]
        delta_amb = t_water[:-1] - t_amb_arr

        # Filter out extreme negative cooling spikes (unflagged showers) on BOTH off and on segments
        off_mask = valid & (p_k < 50.0)
        if np.sum(off_mask) >= 10:
            off_rates = dT_dt[off_mask]
            q25, q75 = np.percentile(off_rates, [25, 75])
            iqr = max(q75 - q25, 1e-6)
            valid = valid & (~((p_k < 50.0) & (dT_dt < q25 - 2.5 * iqr)))

        on_mask = valid & (p_k > 200.0)
        if np.sum(on_mask) >= 10:
            on_rates = dT_dt[on_mask]
            q25_on, q75_on = np.percentile(on_rates, [25, 75])
            iqr_on = max(q75_on - q25_on, 1e-6)
            valid = valid & (~((p_k > 200.0) & ((dT_dt < q25_on - 2.0 * iqr_on) | (dT_dt <= 0.0))))

        if np.sum(valid) < 8:
            return self.params

        # Linear regression: y = a * P_k - b * (T_k - T_amb)
        X = np.column_stack([p_k[valid], -delta_amb[valid]])
        y = dT_dt[valid]

        # Ensure sufficient excitation in both heating and cooling before updating
        has_heat = np.any(p_k[valid] > 200.0)
        has_cool = np.any(p_k[valid] < 50.0)
        if not (has_heat and has_cool):
            return self.params

        coef, _, _, _ = np.linalg.lstsq(X, y, rcond=None)
        a_est, b_est = float(coef[0]), float(coef[1])

        # Enforce physical positivity bounds
        if a_est <= 1e-8 or b_est <= 1e-9:
            return self.params

        c_est = 1.0 / a_est
        r_est = a_est / b_est

        # Clamp to physically realistic range around nominal tank size (0.3x to 3.0x)
        c_nom = self.plant.c_th_init_j_per_k
        r_nom = self.plant.r_th_init_k_per_w
        c_est = float(np.clip(c_est, 0.35 * c_nom, 3.0 * c_nom))
        r_est = float(np.clip(r_est, 0.25 * r_nom, 4.0 * r_nom))

        # Smooth online update with previous estimate
        c_new = (1.0 - blend_prior) * c_est + blend_prior * self.params.c_th_j_per_k
        r_new = (1.0 - blend_prior) * r_est + blend_prior * self.params.r_th_k_per_w

        # Update effective heater power from observed ON power readings
        on_powers = p_k[valid & (p_k > 200.0)]
        p_eff = float(np.median(on_powers)) if len(on_powers) > 0 else self.params.heater_power_w

        # Compute 1-step temperature prediction RMSE on valid samples
        t_pred_next = t_water[:-1][valid] + dt[valid] * (
            (p_k[valid] / c_new) - (delta_amb[valid] / (r_new * c_new))
        )
        rmse = float(np.sqrt(np.mean((t_water[1:][valid] - t_pred_next) ** 2)))

        self.params = ThermalParams(
            r_th_k_per_w=r_new,
            c_th_j_per_k=c_new,
            heater_power_w=p_eff,
            fit_rmse_c=rmse,
        )
        return self.params

    def step_temperature(
        self,
        t_curr_c: float,
        relay_u: float,
        dt_s: float,
        q_draw_j: float = 0.0,
        t_amb_c: Optional[float] = None,
    ) -> float:
        """Exact exponential step update for the 1R1C ODE over interval dt_s."""
        t_amb = self.plant.t_ambient_c if t_amb_c is None else t_amb_c
        r_th = self.params.r_th_k_per_w
        c_th = self.params.c_th_j_per_k
        p_w = self.params.heater_power_w * float(relay_u)
        tau = r_th * c_th

        # Exact solution of C dT/dt = P - (T - T_amb)/R - Q_draw/dt
        p_net = p_w - (q_draw_j / max(dt_s, 1e-6))
        t_eq = t_amb + r_th * p_net
        alpha = np.exp(-dt_s / tau)
        t_next = t_eq + (t_curr_c - t_eq) * alpha
        return float(np.clip(t_next, self.plant.t_cold_inlet_c, self.plant.t_hard_cutoff_c + 2.0))

    def simulate_horizon(
        self,
        t0_c: float,
        u_schedule: np.ndarray,
        dt_s: float = 3600.0,
        q_draw_j_schedule: Optional[np.ndarray] = None,
    ) -> np.ndarray:
        """Simulate water temperature trajectory over a control horizon."""
        h = len(u_schedule)
        temps = np.zeros(h + 1, dtype=float)
        temps[0] = t0_c
        for k in range(h):
            q_j = 0.0 if q_draw_j_schedule is None else float(q_draw_j_schedule[k])
            temps[k + 1] = self.step_temperature(temps[k], u_schedule[k], dt_s, q_draw_j=q_j)
        return temps
