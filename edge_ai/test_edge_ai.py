"""Unit and end-to-end integration tests for the Smart Boiler Edge-AI package."""

import os
import tempfile
import unittest
from datetime import datetime, timedelta
import numpy as np

from edge_ai import (
    BOILER_80L,
    KETTLE_PROTOTYPE,
    EdgeAIEngine,
    HabitForecaster,
)


class TestEdgeAIPackage(unittest.TestCase):
    def test_engine_end_to_end_sqlite_csv_boost_and_away(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "history.db")
            csv_path = os.path.join(tmpdir, "telemetry_log.csv")
            model_path = os.path.join(tmpdir, "habit_model.json")

            engine = EdgeAIEngine(plant=KETTLE_PROTOTYPE, db_path=db_path)
            t0 = datetime(2026, 11, 20, 7, 0, 0)

            # Feed 20 frames (heating then cooling)
            for i in range(20):
                ts = t0 + timedelta(seconds=5 * i)
                relay = 1 if i < 10 else 0
                i_rms = 8.5 if relay == 1 else 0.0
                t_water = 45.0 + 1.5 * i if i < 10 else 60.0 - 0.1 * (i - 10)
                engine.ingest_esp32_frame(ts, t_water, i_rms, relay, 0.05, csv_path=csv_path)

            # Check CSV and SQLite persistence
            self.assertTrue(os.path.exists(csv_path))
            rows = engine.db.get_recent_telemetry(limit=50)
            self.assertEqual(len(rows), 20)

            # Test 24h planning + Legionella + Away Mode + Manual Boost
            prices_24h = np.linspace(0.04, 0.28, 24)
            plan = engine.plan_next_24h(t0, t_current_c=55.0, prices_24h=prices_24h)
            self.assertEqual(len(plan.t_target_schedule_c), 24)

            # Away mode should suppress heating and keep target near eco floor
            engine.set_away_mode(True)
            away_plan = engine.plan_next_24h(t0, t_current_c=55.0, prices_24h=prices_24h)
            self.assertLessEqual(float(np.sum(away_plan.u_schedule)), 0.01)

            # Manual boost should override away mode and command relay 'H' when cold
            engine.trigger_manual_boost(t0, duration_minutes=30)
            cmd_cold = engine.decide_relay_command(t0 + timedelta(minutes=5), t_water_c=50.0, current_relay_state=0)
            self.assertEqual(cmd_cold, "H")

            # Hard safety ceiling must ALWAYS return 'L' even during boost
            cmd_hot = engine.decide_relay_command(t0 + timedelta(minutes=5), t_water_c=95.5, current_relay_state=1)
            self.assertEqual(cmd_hot, "L")

            # Test model JSON save/load roundtrip
            engine.forecaster.save(model_path)
            loaded = HabitForecaster.load(model_path)
            self.assertAlmostEqual(
                engine.forecaster.predict_hour(t0),
                loaded.predict_hour(t0),
                places=6,
            )
            engine.close()

    def test_legionella_weekly_disinfection_scheduling(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            engine = EdgeAIEngine(plant=BOILER_80L, db_path=os.path.join(tmpdir, "h.db"))
            t_old = datetime(2026, 11, 1, 12, 0)
            t_now = t_old + timedelta(days=8)
            engine._last_legionella_ts = t_old

            # Cheapest hour is index 13 (midday solar)
            prices = np.full(24, 0.20)
            prices[13] = 0.03
            plan = engine.plan_next_24h(t_now, t_current_c=50.0, prices_24h=prices)
            self.assertEqual(plan.legionella_hour, 13)
            self.assertGreaterEqual(plan.t_trajectory_c[14], 68.0)
            engine.close()


if __name__ == "__main__":
    unittest.main()
