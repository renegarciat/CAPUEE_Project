"""
Iteration 1 Controller: Dynamic Price-Percentile Thermostat
-----------------------------------------------------------
Maps the current hour's electricity price tier (CHEAP / NORMAL / PEAK)
to a dynamic water temperature target with a ±2°C hysteresis deadband.
"""

from dataclasses import dataclass
from typing import Tuple

from edge_ai.config import KETTLE_PROTOTYPE, PlantConfig


@dataclass
class Iter1Decision:
    command: str          # 'H' (ON) or 'L' (OFF)
    t_target_c: float     # Dynamic setpoint (°C)
    price_tier: str       # 'CHEAP', 'NORMAL', 'PEAK', or 'BOOST'/'AWAY'


class PricePercentileController:
    def __init__(self, plant: PlantConfig = KETTLE_PROTOTYPE, hysteresis_c: float = 2.0):
        self.plant = plant
        self.hysteresis_c = hysteresis_c

        # Dynamic setpoints adapted to kettle prototype vs domestic 80L boiler
        if plant.volume_liters < 10.0:
            self.t_cheap_c = 90.0
            self.t_normal_c = 75.0
            self.t_peak_c = 60.0
        else:
            self.t_cheap_c = 70.0
            self.t_normal_c = 60.0
            self.t_peak_c = 50.0

    def evaluate(
        self,
        t_water_c: float,
        current_relay_state: int,
        price_eur_kwh: float,
        p25_eur_kwh: float,
        p75_eur_kwh: float,
        away_mode: bool = False,
        boost_active: bool = False,
    ) -> Iter1Decision:
        if t_water_c >= self.plant.t_hard_cutoff_c:
            return Iter1Decision("L", self.t_peak_c, "SAFETY_CUTOFF")

        if boost_active:
            target = self.t_normal_c + 5.0
            tier = "BOOST"
        elif away_mode:
            target = self.plant.t_min_eco_c
            tier = "AWAY"
        elif price_eur_kwh <= p25_eur_kwh:
            target = self.t_cheap_c
            tier = "CHEAP"
        elif price_eur_kwh >= p75_eur_kwh:
            target = self.t_peak_c
            tier = "PEAK"
        else:
            target = self.t_normal_c
            tier = "NORMAL"

        if t_water_c <= target - self.hysteresis_c:
            cmd = "H"
        elif t_water_c >= target + self.hysteresis_c:
            cmd = "L"
        else:
            cmd = "H" if current_relay_state == 1 else "L"

        return Iter1Decision(command=cmd, t_target_c=target, price_tier=tier)
