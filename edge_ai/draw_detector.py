"""Module A: Sensorless Hot-Water Draw (Shower) Detector using dT/dt physics."""

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from .config import PlantConfig, WATER_CP_J_PER_KG_K


@dataclass
class DrawEvent:
    timestamp: datetime
    duration_s: float
    delta_t_c: float
    est_energy_kwh: float
    est_liters: float


class SensorlessDrawDetector:
    """
    Detects hot-water usage events (showers, dishwashing) without a plumbing flow meter.

    Principle:
    For any active relay state u in {0, 1}, a water tank with no hot-water draw follows
    a predictable 1R1C temperature slope:
        (dT/dt)_expected = (P_heater * u) / C_th - (T_water - T_amb) / (R_th * C_th)

    Both the measured temperature and the expected slope pass through the same EMA filter
    so relay 0 <-> 1 transitions stay flat near zero residual. When hot water leaves the
    tank and cold tap water enters, the residual drops sharply below a negative threshold
    (whether the heater is ON or OFF). Grouping consecutive anomalous ticks yields a clean
    DrawEvent with estimated thermal energy (kWh) and volume (liters).
    """

    def __init__(
        self,
        plant: PlantConfig,
        r_th_k_per_w: Optional[float] = None,
        c_th_j_per_k: Optional[float] = None,
        ema_alpha: float = 0.35,
        min_event_delta_t_c: float = 0.8,
    ):
        self.plant = plant
        self.r_th = r_th_k_per_w or plant.r_th_init_k_per_w
        self.c_th = c_th_j_per_k or plant.c_th_init_j_per_k
        self.ema_alpha = ema_alpha
        self.min_event_delta_t_c = min_event_delta_t_c

        self._prev_ts: Optional[datetime] = None
        self._prev_temp: Optional[float] = None
        self._prev_relay: Optional[int] = None
        self._ema_temp: Optional[float] = None
        self._ema_expected_rate: float = 0.0

        # Active draw event accumulator
        self._in_draw: bool = False
        self._draw_start_ts: Optional[datetime] = None
        self._draw_start_temp: float = 0.0
        self._draw_excess_delta_t: float = 0.0
        self._draw_duration_s: float = 0.0
        self._quiet_ticks: int = 0

    def update_thermal_params(self, r_th_k_per_w: float, c_th_j_per_k: float) -> None:
        self.r_th = max(r_th_k_per_w, 0.05)
        self.c_th = max(c_th_j_per_k, 1000.0)

    def _standby_rate_c_per_min(self, t_water_c: float) -> float:
        tau_s = self.r_th * self.c_th
        return -((t_water_c - self.plant.t_ambient_c) / tau_s) * 60.0

    def update(self, timestamp: datetime, t_water_c: float, relay_state: int) -> Optional[DrawEvent]:
        """
        Feed one new temperature reading from the ESP32.
        Returns a finalized DrawEvent when an active hot-water draw ends, else None.
        """
        # Ignore disconnected-sensor glitches (e.g. DS18B20 -127.0°C 1-Wire CRC hiccup)
        if t_water_c <= 0.0 or t_water_c >= 120.0:
            return None

        if self._ema_temp is None:
            self._ema_temp = t_water_c
            self._prev_temp = t_water_c
            self._prev_relay = relay_state
            self._prev_ts = timestamp
            self._ema_expected_rate = 0.0
            return None

        dt_s = (timestamp - self._prev_ts).total_seconds()
        if dt_s <= 0.5:
            return None
        if dt_s > 300.0:
            # Reset filter state across disconnected session gaps
            completed = self.flush()
            self._ema_temp = t_water_c
            self._prev_temp = t_water_c
            self._prev_relay = relay_state
            self._prev_ts = timestamp
            self._ema_expected_rate = 0.0
            return completed

        # Use the relay state that was active during the interval (prev_relay)
        active_relay = self._prev_relay if self._prev_relay is not None else relay_state

        # Smooth sensor jitter slightly with EMA
        t_smooth = self.ema_alpha * t_water_c + (1.0 - self.ema_alpha) * self._ema_temp
        dt_min = dt_s / 60.0
        observed_rate_c_per_min = (t_smooth - self._prev_temp) / dt_min

        # Expected rate based on active relay state, filtered with the exact same EMA
        # so relay 0 <-> 1 transitions ramp identically to observed_rate_c_per_min
        standby_rate = self._standby_rate_c_per_min(self._prev_temp)
        if active_relay == 0:
            raw_expected_rate = standby_rate
        else:
            heat_rate_c_per_min = (self.plant.heater_power_w / self.c_th) * 60.0
            raw_expected_rate = standby_rate + heat_rate_c_per_min

        expected_rate = (
            self.ema_alpha * raw_expected_rate
            + (1.0 - self.ema_alpha) * self._ema_expected_rate
        )
        self._ema_expected_rate = expected_rate

        residual_c_per_min = observed_rate_c_per_min - expected_rate
        is_anomalous_drop = residual_c_per_min < -self.plant.draw_residual_thresh_c_per_min

        completed_event: Optional[DrawEvent] = None

        if is_anomalous_drop:
            if not self._in_draw:
                self._in_draw = True
                self._draw_start_ts = self._prev_ts
                self._draw_start_temp = self._prev_temp
                self._draw_excess_delta_t = 0.0
                self._draw_duration_s = 0.0
            self._quiet_ticks = 0
            self._draw_excess_delta_t += (-residual_c_per_min) * dt_min
            self._draw_duration_s += dt_s
        else:
            if self._in_draw:
                self._quiet_ticks += 1
                if self._quiet_ticks >= 2:
                    completed_event = self._finalize_event()

        self._ema_temp = t_smooth
        self._prev_temp = t_smooth
        self._prev_relay = relay_state
        self._prev_ts = timestamp
        return completed_event

    def flush(self) -> Optional[DrawEvent]:
        """Finalize any in-progress draw event at the end of a stream."""
        if self._in_draw:
            return self._finalize_event()
        return None

    def _finalize_event(self) -> Optional[DrawEvent]:
        self._in_draw = False
        delta_t = self._draw_excess_delta_t
        if delta_t < self.min_event_delta_t_c:
            return None

        # Thermal energy extracted: Q = C_th * ΔT [J] -> kWh
        energy_j = self.c_th * delta_t
        energy_kwh = energy_j / 3_600_000.0

        # Approximate hot water liters withdrawn: V = Q / (c_p * (T_tank - T_cold))
        temp_lift = max(self._draw_start_temp - self.plant.t_cold_inlet_c, 10.0)
        est_liters = min(energy_j / (WATER_CP_J_PER_KG_K * temp_lift), self.plant.volume_liters * 1.5)

        return DrawEvent(
            timestamp=self._draw_start_ts,
            duration_s=self._draw_duration_s,
            delta_t_c=delta_t,
            est_energy_kwh=energy_kwh,
            est_liters=est_liters,
        )
