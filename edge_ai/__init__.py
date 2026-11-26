"""
CAPUEE Smart Water Boiler - Edge-AI Package (Iteration 2)
Runs locally on a PC or Raspberry Pi; the ESP32 acts strictly as sensor sender & relay actuator.

Modules:
- config: Plant physical configurations (80L Domestic Boiler vs. 1.7L Benchtop Kettle)
- storage: Local SQLite (history.db) and CSV telemetry logger
- draw_detector: Sensorless shower / hot-water draw detection from dT/dt
- thermal_twin: Online 1R1C thermal digital twin parameter estimation
- habit_forecaster: L2-regularized Logistic Regression with cyclic time features & Bayesian prior
- mpc_scheduler: Globally optimal 24-hour Bellman Dynamic Programming pre-heat optimizer
- engine: Unified EdgeAIEngine facade for runtime integration
"""

from .config import PlantConfig, BOILER_80L, KETTLE_PROTOTYPE
from .storage import EdgeDatabase
from .draw_detector import SensorlessDrawDetector, DrawEvent
from .thermal_twin import ThermalTwin1R1C, ThermalParams
from .habit_forecaster import HabitForecaster
from .mpc_scheduler import LookAheadMPCScheduler, SchedulePlan
from .engine import EdgeAIEngine

__all__ = [
    "PlantConfig",
    "BOILER_80L",
    "KETTLE_PROTOTYPE",
    "EdgeDatabase",
    "SensorlessDrawDetector",
    "DrawEvent",
    "ThermalTwin1R1C",
    "ThermalParams",
    "HabitForecaster",
    "LookAheadMPCScheduler",
    "SchedulePlan",
    "EdgeAIEngine",
]
