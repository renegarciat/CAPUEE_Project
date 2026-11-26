"""Unified Edge-AI runtime facade designed to run on a local PC or Raspberry Pi."""

from datetime import datetime, timedelta
from typing import Dict, List, Optional
import numpy as np

from .config import BOILER_80L, PlantConfig
from .draw_detector import DrawEvent, SensorlessDrawDetector
from .habit_forecaster import HabitForecaster
from .mpc_scheduler import LookAheadMPCScheduler, SchedulePlan
from .storage import EdgeDatabase
from .thermal_twin import ThermalParams, ThermalTwin1R1C


class EdgeAIEngine:
    """
    Coordinates all four Edge-AI modules on the local host computer (PC or Raspberry Pi),
    while the ESP32 operates strictly as a 5-second UART data sender and relay actuator.
    """

    def __init__(
        self,
        plant: PlantConfig = BOILER_80L,
        db_path: str = "history.db",
        grid_voltage_v: float = 230.0,
        hysteresis_band_c: float = 2.0,
    ):
        self.plant = plant
        self.grid_voltage_v = grid_voltage_v
        self.hysteresis_band_c = hysteresis_band_c

        self.db = EdgeDatabase(db_path=db_path)
        self.twin = ThermalTwin1R1C(plant=plant)
        self.detector = SensorlessDrawDetector(plant=plant)
        self.forecaster = HabitForecaster()
        self.scheduler = LookAheadMPCScheduler(plant=plant, twin=self.twin)

        self.current_target_c: float = plant.t_comfort_c
        self.latest_plan: Optional[SchedulePlan] = None
        self.away_mode: bool = False
        self.boost_until: Optional[datetime] = None
        self._last_legionella_ts: Optional[datetime] = None
        self._last_frame_ts: Optional[datetime] = None

    def set_away_mode(self, enabled: bool) -> None:
        """Enable or disable /holiday away mode."""
        self.away_mode = bool(enabled)

    def trigger_manual_boost(self, now: datetime, duration_minutes: int = 30) -> None:
        """Activate /boost manual comfort override."""
        self.away_mode = False
        self.boost_until = now + timedelta(minutes=duration_minutes)

    def is_boost_active(self, now: datetime) -> bool:
        return self.boost_until is not None and now < self.boost_until

    def ingest_esp32_frame(
        self,
        timestamp: datetime,
        t_water_c: float,
        i_rms_a: float,
        relay_state: int,
        price_eur_kwh: float,
        csv_path: Optional[str] = None,
        mode_override: Optional[str] = None,
    ) -> Optional[DrawEvent]:
        """
        Process one incoming telemetry frame (T_water;I_rms;relay_state) from the ESP32.
        Logs telemetry, computes power/cost, and runs sensorless water-draw detection.
        """
        dt_s = 5.0
        if self._last_frame_ts is not None:
            dt_obs = (timestamp - self._last_frame_ts).total_seconds()
            if 0.5 <= dt_obs <= 3600.0:
                dt_s = dt_obs
        self._last_frame_ts = timestamp

        power_w = self.grid_voltage_v * max(0.0, i_rms_a)
        step_kwh = (power_w * (dt_s / 3600.0)) / 1000.0
        step_cost_eur = step_kwh * price_eur_kwh

        if t_water_c >= self.plant.legionella_temp_c - 0.5:
            self._last_legionella_ts = timestamp

        mode = mode_override or ("BOOST" if self.is_boost_active(timestamp) else ("AWAY" if self.away_mode else "EDGE_AI"))
        self.db.log_telemetry(
            timestamp=timestamp,
            t_water_c=t_water_c,
            i_rms_a=i_rms_a,
            power_w=power_w,
            relay_state=relay_state,
            price_eur_kwh=price_eur_kwh,
            t_target_c=self.current_target_c,
            mode=mode,
            step_cost_eur=step_cost_eur,
            csv_path=csv_path,
        )

        event = self.detector.update(timestamp, t_water_c, relay_state)
        if event is not None:
            self.db.log_water_draw(
                timestamp=event.timestamp,
                duration_s=event.duration_s,
                delta_t_c=event.delta_t_c,
                est_energy_kwh=event.est_energy_kwh,
                est_liters=event.est_liters,
            )
        return event

    def update_thermal_twin_from_db(self, limit: int = 5000) -> ThermalParams:
        """Refit 1R1C thermal parameters from recent logged telemetry."""
        rows = self.db.get_recent_telemetry(limit=limit)
        if len(rows) < 20:
            return self.twin.params

        ts_list = [datetime.fromisoformat(r["timestamp"]) for r in rows]
        temps = np.array([r["t_water_c"] for r in rows], dtype=float)
        powers = np.array([r["power_w"] for r in rows], dtype=float)
        dts = np.array([(ts_list[i + 1] - ts_list[i]).total_seconds() for i in range(len(ts_list) - 1)], dtype=float)

        params = self.twin.fit_from_traces(temps, powers, dts)
        self.detector.update_thermal_params(params.r_th_k_per_w, params.c_th_j_per_k)
        self.db.log_thermal_params(
            timestamp=ts_list[-1],
            r_th_k_per_w=params.r_th_k_per_w,
            c_th_j_per_k=params.c_th_j_per_k,
            heater_power_w=params.heater_power_w,
            fit_rmse_c=params.fit_rmse_c,
        )
        return params

    def train_habit_model_from_db(self) -> Dict[str, float]:
        """Build hourly training dataset from SQLite telemetry + water_draws and fit HabitForecaster."""
        telem = self.db.get_recent_telemetry(limit=50000)
        draws = self.db.get_draw_events()
        if len(telem) < 24:
            return {"trained": 0.0, "samples": 0.0}

        t_start = datetime.fromisoformat(telem[0]["timestamp"]).replace(minute=0, second=0, microsecond=0)
        t_end = datetime.fromisoformat(telem[-1]["timestamp"]).replace(minute=0, second=0, microsecond=0)
        n_hours = int((t_end - t_start).total_seconds() // 3600) + 1
        if n_hours < 24:
            return {"trained": 0.0, "samples": float(n_hours)}

        draw_map: Dict[datetime, float] = {}
        for d in draws:
            h_key = datetime.fromisoformat(d["timestamp"]).replace(minute=0, second=0, microsecond=0)
            draw_map[h_key] = draw_map.get(h_key, 0.0) + float(d["est_energy_kwh"])

        hours = [t_start + timedelta(hours=i) for i in range(n_hours)]
        y = np.array([1.0 if h in draw_map else 0.0 for h in hours], dtype=float)
        energies = np.array([draw_map.get(h, 0.0) for h in hours], dtype=float)
        return self.forecaster.fit(hours, y, draw_energies_kwh=energies)

    def plan_next_24h(
        self,
        now: datetime,
        t_current_c: float,
        prices_24h: np.ndarray,
        co2_24h: Optional[np.ndarray] = None,
    ) -> SchedulePlan:
        """Compute optimal 24-hour target temperature schedule and update active setpoint."""
        horizon = len(prices_24h)
        p_demand, expected_q_j = self.forecaster.forecast_24h(now, horizon_hours=horizon)

        hours_since_leg = 0.0
        if self._last_legionella_ts is not None:
            hours_since_leg = (now - self._last_legionella_ts).total_seconds() / 3600.0

        plan = self.scheduler.solve(
            t_current_c=t_current_c,
            prices_eur_kwh=prices_24h,
            p_demand=p_demand,
            expected_q_draw_j=expected_q_j,
            co2_g_per_kwh=co2_24h,
            hours_since_legionella=hours_since_leg,
            away_mode=self.away_mode,
            manual_boost_active=self.is_boost_active(now),
        )
        self.latest_plan = plan
        self.current_target_c = float(plan.t_target_schedule_c[0])
        return plan

    def decide_relay_command(self, now: datetime, t_water_c: float, current_relay_state: int) -> str:
        """
        Convert active target temperature into an ASCII UART relay command ('H' or 'L')
        using a ±hysteresis deadband and software safety limit.
        """
        # Hard software safety ceiling (mirrors ESP32 C++ hard cutoff)
        if t_water_c >= self.plant.t_hard_cutoff_c:
            return "L"

        target = self.plant.t_comfort_c + 3.0 if self.is_boost_active(now) else self.current_target_c
        target = min(target, self.plant.t_max_safe_c)

        if t_water_c <= target - self.hysteresis_band_c:
            return "H"
        if t_water_c >= target + self.hysteresis_band_c:
            return "L"
        return "H" if current_relay_state == 1 else "L"

    def close(self) -> None:
        self.db.close()
