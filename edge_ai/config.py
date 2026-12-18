"""Physical configuration presets for domestic boiler and benchtop kettle prototype."""

from dataclasses import dataclass

WATER_CP_J_PER_KG_K = 4186.0  # Specific heat capacity of liquid water [J/(kg*K)]


@dataclass
class PlantConfig:
    name: str
    volume_liters: float         # Water mass in tank [L ≈ kg]
    heater_power_w: float        # Rated resistive heating power [W]
    r_th_init_k_per_w: float     # Initial thermal resistance to ambient [K/W]
    t_ambient_c: float           # Ambient room temperature [°C]
    t_cold_inlet_c: float        # Cold tap water inlet temperature [°C]
    t_min_eco_c: float           # Lowest allowed eco-slumber floor [°C]
    t_comfort_c: float           # Target comfort temperature for showers [°C]
    t_max_safe_c: float          # Maximum thermal storage charge limit [°C]
    t_hard_cutoff_c: float       # ESP32 hardware safety cutoff [°C]
    legionella_temp_c: float     # Weekly disinfection target [°C]
    draw_residual_thresh_c_per_min: float  # Excess cooling threshold to flag draw [°C/min]

    @property
    def c_th_init_j_per_k(self) -> float:
        """Theoretical thermal capacitance C_th = m * c_p [J/K]."""
        return self.volume_liters * WATER_CP_J_PER_KG_K


# Standard 80L insulated domestic electric water heater (target real-world product)
BOILER_80L = PlantConfig(
    name="domestic_boiler_80L",
    volume_liters=80.0,
    heater_power_w=2000.0,
    r_th_init_k_per_w=0.65,       # ~60W standby heat loss at ΔT=40°C (τ ≈ 60 hours)
    t_ambient_c=20.0,
    t_cold_inlet_c=15.0,
    t_min_eco_c=38.0,
    t_comfort_c=55.0,
    t_max_safe_c=70.0,
    t_hard_cutoff_c=75.0,
    legionella_temp_c=70.0,
    draw_residual_thresh_c_per_min=0.06,
)

# Benchtop 1.0L electric kettle prototype (unconstrained OLS characterized lab plant)
KETTLE_PROTOTYPE = PlantConfig(
    name="benchtop_kettle_1.0L",
    volume_liters=1.01,           # Unconstrained OLS inferred effective mass (C_th ≈ 4.21 kJ/K)
    heater_power_w=2079.0,
    r_th_init_k_per_w=0.910,      # Characterized thermal resistance (τ ≈ 63.9 min)
    t_ambient_c=23.5,
    t_cold_inlet_c=18.0,
    t_min_eco_c=45.0,
    t_comfort_c=65.0,
    t_max_safe_c=78.0,
    t_hard_cutoff_c=80.0,
    legionella_temp_c=75.0,
    draw_residual_thresh_c_per_min=1.5,
)
