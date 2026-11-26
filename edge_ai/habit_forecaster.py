"""Module C: Edge-AI User Habit Forecaster (L2 Logistic Regression + Cyclic Time Features)."""

import json
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
import numpy as np
from scipy.optimize import minimize


def _sigmoid(z: np.ndarray) -> np.ndarray:
    z = np.clip(z, -30.0, 30.0)
    return 1.0 / (1.0 + np.exp(-z))


class HabitForecaster:
    """
    Lightweight, transparent Machine Learning model that learns household hot-water routines
    locally on a PC or Raspberry Pi.

    Features per hour slot t:
      - Bias term (1.0)
      - Cyclic Fourier harmonics of hour-of-day: sin/cos for k = 1, 2, 3, 4 (periods 24h, 12h, 8h, 6h)
      - Weekend indicator (Saturday / Sunday)
      - Weekend x hour-of-day Fourier interactions (captures sleeping in on weekends!)
      - Empirical same-hour historical draw rate (Laplace-smoothed rolling memory)

    Cold-Start Protection:
      When fewer than `cold_start_days` of real data exist, blends the trained model smoothly
      with a sensible residential prior (morning & evening shower peaks) so the controller
      never leaves the user with cold water on Day 1.
    """

    def __init__(self, l2_reg: float = 0.5, cold_start_days: float = 7.0):
        self.l2_reg = l2_reg
        self.cold_start_days = cold_start_days
        self.weights: Optional[np.ndarray] = None
        self.is_trained: bool = False
        self.days_observed: float = 0.0
        # Empirical hourly statistics (weekday vs weekend) for probability & mean draw energy (kWh)
        self.weekday_hour_counts = np.zeros(24, dtype=float)
        self.weekday_hour_totals = np.zeros(24, dtype=float)
        self.weekend_hour_counts = np.zeros(24, dtype=float)
        self.weekend_hour_totals = np.zeros(24, dtype=float)
        self.mean_draw_kwh: float = 1.4  # Typical ~35L shower energy (~1.4 kWh)

    @staticmethod
    def _default_prior(hour: int, is_weekend: bool) -> float:
        """Generic residential hot-water probability prior before personal data is gathered."""
        if not is_weekend:
            # Weekday: morning shower peak (06-08), minor midday, evening peak (19-22)
            priors = [
                0.02, 0.01, 0.01, 0.01, 0.01, 0.05,
                0.35, 0.65, 0.45, 0.12, 0.06, 0.06,
                0.08, 0.10, 0.08, 0.06, 0.08, 0.12,
                0.20, 0.35, 0.50, 0.45, 0.25, 0.08,
            ]
        else:
            # Weekend: later morning peak (08-11), spread afternoon/evening
            priors = [
                0.03, 0.02, 0.01, 0.01, 0.01, 0.02,
                0.05, 0.15, 0.35, 0.55, 0.50, 0.30,
                0.15, 0.12, 0.10, 0.10, 0.12, 0.18,
                0.25, 0.35, 0.40, 0.35, 0.20, 0.08,
            ]
        return priors[hour % 24]

    def _empirical_rate(self, hour: int, is_weekend: bool) -> float:
        if is_weekend:
            return float((self.weekend_hour_counts[hour] + 0.5) / (self.weekend_hour_totals[hour] + 3.0))
        return float((self.weekday_hour_counts[hour] + 0.5) / (self.weekday_hour_totals[hour] + 3.0))

    def _featurize(self, ts: datetime) -> np.ndarray:
        h = ts.hour
        wknd = 1.0 if ts.weekday() >= 5 else 0.0
        feats = [1.0, wknd]
        for k in (1, 2, 3, 4):
            angle = 2.0 * np.pi * k * h / 24.0
            s, c = np.sin(angle), np.cos(angle)
            feats.extend([s, c, wknd * s, wknd * c])
        feats.append(self._empirical_rate(h, bool(wknd)))
        return np.array(feats, dtype=float)

    def fit(self, hourly_timestamps: List[datetime], y_draw: np.ndarray, draw_energies_kwh: Optional[np.ndarray] = None) -> Dict[str, float]:
        """
        Train L2-regularized Logistic Regression on hourly labeled observations.

        Args:
            hourly_timestamps: List of hourly datetime slots.
            y_draw: Binary array (1 if hot-water draw occurred during that hour, else 0).
            draw_energies_kwh: Optional array of estimated energy per draw [kWh].
        """
        y = np.asarray(y_draw, dtype=float)
        n = len(y)
        if n < 24:
            return {"trained": 0.0, "samples": float(n)}

        # Reset and compute empirical counts first
        self.weekday_hour_counts[:] = 0.0
        self.weekday_hour_totals[:] = 0.0
        self.weekend_hour_counts[:] = 0.0
        self.weekend_hour_totals[:] = 0.0

        for ts, yi in zip(hourly_timestamps, y):
            if ts.weekday() >= 5:
                self.weekend_hour_totals[ts.hour] += 1.0
                self.weekend_hour_counts[ts.hour] += yi
            else:
                self.weekday_hour_totals[ts.hour] += 1.0
                self.weekday_hour_counts[ts.hour] += yi

        if draw_energies_kwh is not None:
            pos_e = np.asarray(draw_energies_kwh, dtype=float)[y > 0.5]
            pos_e = pos_e[pos_e > 0.02]
            if len(pos_e) > 0:
                self.mean_draw_kwh = float(np.mean(pos_e))

        X = np.vstack([self._featurize(ts) for ts in hourly_timestamps])
        d = X.shape[1]
        w0 = np.zeros(d, dtype=float)

        def loss_and_grad(w: np.ndarray) -> Tuple[float, np.ndarray]:
            logits = X @ w
            probs = _sigmoid(logits)
            eps = 1e-9
            nll = -np.mean(y * np.log(probs + eps) + (1.0 - y) * np.log(1.0 - probs + eps))
            reg = 0.5 * (self.l2_reg / n) * np.sum(w[1:] ** 2)
            grad = (X.T @ (probs - y)) / n
            grad[1:] += (self.l2_reg / n) * w[1:]
            return float(nll + reg), grad

        res = minimize(loss_and_grad, w0, jac=True, method="L-BFGS-B")
        self.weights = res.x
        self.is_trained = True
        self.days_observed = n / 24.0

        train_probs = _sigmoid(X @ self.weights)
        brier = float(np.mean((train_probs - y) ** 2))
        return {"trained": 1.0, "samples": float(n), "train_brier": brier}

    def predict_hour(self, ts: datetime) -> float:
        """Predict probability P(hot water draw during hour ts) in [0, 1]."""
        prior = self._default_prior(ts.hour, ts.weekday() >= 5)
        if not self.is_trained or self.weights is None:
            return prior

        x = self._featurize(ts)
        p_ml = float(_sigmoid(np.dot(x, self.weights)))
        # Smooth Bayesian confidence ramp from 0 -> 1 as observed days approach cold_start_days
        confidence = min(1.0, self.days_observed / max(self.cold_start_days, 1.0))
        return float(np.clip(confidence * p_ml + (1.0 - confidence) * prior, 0.005, 0.995))

    def forecast_24h(self, start_ts: datetime, horizon_hours: int = 24) -> Tuple[np.ndarray, np.ndarray]:
        """
        Forecast hourly draw probabilities and expected thermal draw energy [J]
        for the next `horizon_hours`.
        """
        probs = np.zeros(horizon_hours, dtype=float)
        expected_q_j = np.zeros(horizon_hours, dtype=float)
        for i in range(horizon_hours):
            ts = start_ts + timedelta(hours=i)
            p = self.predict_hour(ts)
            probs[i] = p
            expected_q_j[i] = p * self.mean_draw_kwh * 3_600_000.0
        return probs, expected_q_j

    def save(self, path: str) -> None:
        payload = {
            "l2_reg": self.l2_reg,
            "cold_start_days": self.cold_start_days,
            "is_trained": self.is_trained,
            "days_observed": self.days_observed,
            "mean_draw_kwh": self.mean_draw_kwh,
            "weights": None if self.weights is None else self.weights.tolist(),
            "weekday_hour_counts": self.weekday_hour_counts.tolist(),
            "weekday_hour_totals": self.weekday_hour_totals.tolist(),
            "weekend_hour_counts": self.weekend_hour_counts.tolist(),
            "weekend_hour_totals": self.weekend_hour_totals.tolist(),
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)

    @classmethod
    def load(cls, path: str) -> "HabitForecaster":
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        obj = cls(l2_reg=d["l2_reg"], cold_start_days=d["cold_start_days"])
        obj.is_trained = bool(d["is_trained"])
        obj.days_observed = float(d["days_observed"])
        obj.mean_draw_kwh = float(d["mean_draw_kwh"])
        obj.weights = None if d["weights"] is None else np.array(d["weights"], dtype=float)
        obj.weekday_hour_counts = np.array(d["weekday_hour_counts"], dtype=float)
        obj.weekday_hour_totals = np.array(d["weekday_hour_totals"], dtype=float)
        obj.weekend_hour_counts = np.array(d["weekend_hour_counts"], dtype=float)
        obj.weekend_hour_totals = np.array(d["weekend_hour_totals"], dtype=float)
        return obj
