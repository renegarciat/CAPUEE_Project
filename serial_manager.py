"""
Full-Duplex USB Serial Manager (ESP32 <-> Local PC)
---------------------------------------------------
Follows CAPUEE Class 4 (Communications - pyserial) style:
  - Reads semicolon-separated lines:  T_water;I_rms;relay_state\n
  - Supports regex fallback (reusing serial_reader.py logic) for older sketches
  - Sends single-char ASCII commands: 'H' (Relay ON) or 'L' (Relay OFF)
  - Includes MockSerialManager (--mock) so the full pipeline runs without hardware plugged in
"""

import glob
import os
import re
import sys
import time
from dataclasses import dataclass
from typing import Optional

from edge_ai.config import KETTLE_PROTOTYPE, PlantConfig
from edge_ai.thermal_twin import ThermalTwin1R1C


def _import_pyserial():
    """Import pyserial, checking local .venv site-packages automatically if needed."""
    try:
        import serial  # type: ignore
        return serial
    except ImportError:
        repo_dir = os.path.dirname(os.path.abspath(__file__))
        venv_sites = glob.glob(os.path.join(repo_dir, ".venv", "lib", "python*", "site-packages"))
        for sp in venv_sites:
            if sp not in sys.path:
                sys.path.insert(0, sp)
        try:
            import serial  # type: ignore
            return serial
        except ImportError:
            return None


@dataclass
class TelemetryFrame:
    t_water_c: float
    i_rms_a: float
    relay_state: int
    t_amb_c: Optional[float] = None
    raw_line: str = ""


def parse_serial_line(line: str, fallback_temp_c: float = 25.0) -> Optional[TelemetryFrame]:
    """
    Parse incoming ESP32 serial line:
      1) Preferred semicolon format (smart-boiler-mcu.ino):  "64.50;7.820;1"
      2) Legacy regex fallback (current-measure.ino):        "Filtered RMS current (A): 7.82"
    """
    clean = line.strip()
    if not clean:
        return None

    # Preferred course semicolon format: float;float;int[;float]
    if ";" in clean:
        parts = [p.strip() for p in clean.split(";") if p.strip() != ""]
        if len(parts) >= 3:
            try:
                t_amb = float(parts[3]) if len(parts) >= 4 else None
                return TelemetryFrame(
                    t_water_c=float(parts[0]),
                    i_rms_a=max(0.0, float(parts[1])),
                    relay_state=1 if int(float(parts[2])) != 0 else 0,
                    t_amb_c=t_amb,
                    raw_line=clean,
                )
            except ValueError:
                return None

    # Regex fallback matching serial_reader.py for legacy current-measure.ino output
    if "RMS" in clean or "current" in clean.lower():
        nums = re.findall(r"[-+]?\d*\.\d+|[-+]?\d+", clean)
        if nums:
            i_rms = max(0.0, float(nums[0]))
            return TelemetryFrame(
                t_water_c=fallback_temp_c,
                i_rms_a=i_rms,
                relay_state=1 if i_rms > 0.5 else 0,
                raw_line=clean,
            )
    return None


class SerialManager:
    """Real USB UART serial bridge to the ESP32."""

    def __init__(self, port: str = "/dev/ttyUSB0", baudrate: int = 115200, timeout: float = 1.0):
        serial_mod = _import_pyserial()
        if serial_mod is None:
            raise RuntimeError(
                "pyserial is not installed. Run with --mock or install it via: pip install pyserial"
            )
        self.port = port
        self.baudrate = baudrate
        self.ser = serial_mod.Serial(port, baudrate, timeout=timeout)
        time.sleep(2.0)  # Wait for ESP32 auto-reset after opening port (Class 4 slide 11)
        self.ser.reset_input_buffer()

    def read_frame(self) -> Optional[TelemetryFrame]:
        if self.ser.in_waiting <= 0:
            raw = self.ser.readline()
        else:
            raw = self.ser.readline()
        if not raw:
            return None
        line = raw.decode("utf-8", errors="ignore").strip()
        return parse_serial_line(line)

    def send_command(self, cmd: str) -> None:
        ch = "H" if str(cmd).upper().startswith("H") else "L"
        self.ser.write(ch.encode("ascii"))
        self.ser.flush()

    def close(self) -> None:
        if self.ser and self.ser.is_open:
            try:
                self.send_command("L")  # Fail-safe OFF on clean shutdown
            except Exception:
                pass
            self.ser.close()


class MockSerialManager:
    """
    Software-simulated ESP32 + Electric Kettle for offline testing on any PC.
    Simulates real 1R1C thermal physics, hard 95°C ESP32 cutoff, and 5-second telemetry.
    """

    def __init__(
        self,
        plant: PlantConfig = KETTLE_PROTOTYPE,
        t_init_c: float = 52.0,
        dt_sim_s: float = 5.0,
        sleep_s: float = 0.2,
    ):
        self.plant = plant
        self.twin = ThermalTwin1R1C(plant=plant)
        self.t_water_c = t_init_c
        self.dt_sim_s = dt_sim_s
        self.sleep_s = sleep_s
        self.relay_state = 0
        self.requested_relay = 0

    def read_frame(self) -> TelemetryFrame:
        if self.sleep_s > 0:
            time.sleep(self.sleep_s)

        # Enforce simulated ESP32 hard cutoff
        if self.t_water_c >= self.plant.t_hard_cutoff_c:
            self.relay_state = 0
        else:
            self.relay_state = self.requested_relay

        # Step physical kettle temperature forward
        self.t_water_c = self.twin.step_temperature(self.t_water_c, self.relay_state, self.dt_sim_s)
        i_rms = (self.plant.heater_power_w / 230.0) if self.relay_state == 1 else 0.0
        t_amb = self.plant.t_ambient_c
        raw = f"{self.t_water_c:.2f};{i_rms:.3f};{self.relay_state};{t_amb:.2f}"
        return TelemetryFrame(
            t_water_c=self.t_water_c,
            i_rms_a=i_rms,
            relay_state=self.relay_state,
            t_amb_c=t_amb,
            raw_line=raw,
        )

    def send_command(self, cmd: str) -> None:
        self.requested_relay = 1 if str(cmd).upper().startswith("H") else 0

    def close(self) -> None:
        self.requested_relay = 0
        self.relay_state = 0
