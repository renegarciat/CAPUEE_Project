"""Local SQLite (history.db) and CSV persistence layer for Edge-AI telemetry and events."""

import csv
import os
import sqlite3
from datetime import datetime
from typing import Dict, List, Optional, Tuple


class EdgeDatabase:
    """Lightweight local database running on the PC or Raspberry Pi."""

    def __init__(self, db_path: str = "history.db"):
        self.db_path = db_path
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        cur = self.conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS telemetry (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                t_water_c REAL NOT NULL,
                i_rms_a REAL NOT NULL,
                power_w REAL NOT NULL,
                relay_state INTEGER NOT NULL,
                price_eur_kwh REAL NOT NULL,
                t_target_c REAL NOT NULL,
                mode TEXT NOT NULL,
                step_cost_eur REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS water_draws (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                duration_s REAL NOT NULL,
                delta_t_c REAL NOT NULL,
                est_energy_kwh REAL NOT NULL,
                est_liters REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS thermal_params (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                r_th_k_per_w REAL NOT NULL,
                c_th_j_per_k REAL NOT NULL,
                heater_power_w REAL NOT NULL,
                fit_rmse_c REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS ai_schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                hour_iso TEXT NOT NULL,
                p_demand REAL NOT NULL,
                price_eur_kwh REAL NOT NULL,
                planned_relay INTEGER NOT NULL,
                planned_t_target_c REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_telemetry_ts ON telemetry(timestamp);
            CREATE INDEX IF NOT EXISTS idx_draws_ts ON water_draws(timestamp);
            """
        )
        self.conn.commit()

    def log_telemetry(
        self,
        timestamp: datetime,
        t_water_c: float,
        i_rms_a: float,
        power_w: float,
        relay_state: int,
        price_eur_kwh: float,
        t_target_c: float,
        mode: str,
        step_cost_eur: float,
        csv_path: Optional[str] = None,
    ) -> None:
        ts_iso = timestamp.isoformat()
        self.conn.execute(
            """
            INSERT INTO telemetry
            (timestamp, t_water_c, i_rms_a, power_w, relay_state, price_eur_kwh, t_target_c, mode, step_cost_eur)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ts_iso, t_water_c, i_rms_a, power_w, int(relay_state), price_eur_kwh, t_target_c, mode, step_cost_eur),
        )
        self.conn.commit()

        if csv_path:
            file_exists = os.path.exists(csv_path)
            with open(csv_path, "a", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                if not file_exists:
                    writer.writerow([
                        "timestamp", "t_water_c", "i_rms_a", "power_w",
                        "relay_state", "price_eur_kwh", "t_target_c", "mode", "step_cost_eur",
                    ])
                writer.writerow([
                    ts_iso, f"{t_water_c:.2f}", f"{i_rms_a:.3f}", f"{power_w:.1f}",
                    int(relay_state), f"{price_eur_kwh:.5f}", f"{t_target_c:.2f}", mode, f"{step_cost_eur:.6f}",
                ])

    def log_water_draw(
        self,
        timestamp: datetime,
        duration_s: float,
        delta_t_c: float,
        est_energy_kwh: float,
        est_liters: float,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO water_draws (timestamp, duration_s, delta_t_c, est_energy_kwh, est_liters)
            VALUES (?, ?, ?, ?, ?)
            """,
            (timestamp.isoformat(), duration_s, delta_t_c, est_energy_kwh, est_liters),
        )
        self.conn.commit()

    def log_thermal_params(
        self,
        timestamp: datetime,
        r_th_k_per_w: float,
        c_th_j_per_k: float,
        heater_power_w: float,
        fit_rmse_c: float,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO thermal_params (timestamp, r_th_k_per_w, c_th_j_per_k, heater_power_w, fit_rmse_c)
            VALUES (?, ?, ?, ?, ?)
            """,
            (timestamp.isoformat(), r_th_k_per_w, c_th_j_per_k, heater_power_w, fit_rmse_c),
        )
        self.conn.commit()

    def get_draw_events(self) -> List[Dict]:
        rows = self.conn.execute("SELECT * FROM water_draws ORDER BY timestamp ASC").fetchall()
        return [dict(r) for r in rows]

    def get_recent_telemetry(self, limit: int = 5000) -> List[Dict]:
        rows = self.conn.execute(
            "SELECT * FROM telemetry ORDER BY timestamp DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def close(self) -> None:
        self.conn.close()
