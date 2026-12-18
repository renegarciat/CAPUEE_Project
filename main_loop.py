"""
Main Local PC Runtime Orchestrator (ESP32 <-> Python Control & Edge-AI)
-----------------------------------------------------------------------
Runs on your laptop or Raspberry Pi:
  1. Loads today's 24h Spanish PVPC electricity prices via REE API (cached in data/prices_today.json)
  2. Connects to the ESP32 over USB serial (115200 bps) or runs --mock for offline testing
  3. On every ~5-second telemetry frame (T_water;I_rms;relay_state):
       - Reads optional Manual Relay (/go, /stop) or Away override from data/state_override.json
       - Logs Power (W), Energy (Wh), and Cost (€) to data/telemetry_log.csv & data/history.db
       - Evaluates Iteration 1 (Price P25/P75) OR Iteration 2 (Edge-AI Habit + Bellman DP MPC)
       - Sends 'H' (Relay ON) or 'L' (Relay OFF) back to the ESP32 over USB UART

Examples:
  # Real ESP32 plugged into /dev/ttyUSB0 (Iteration 1 price control on kettle)
  python3 main_loop.py --port /dev/ttyUSB0 --mode iter1 --plant kettle

  # Real ESP32 with Iteration 2 Edge-AI optimizer
  python3 main_loop.py --port /dev/ttyUSB0 --mode edge_ai --plant kettle

  # Offline test without ESP32 plugged in (15 simulated steps)
  python3 main_loop.py --mock --mode edge_ai --plant kettle --steps 15
"""

import argparse
from dataclasses import replace
import json
import os
from datetime import datetime
from typing import Dict, Optional, Tuple

from controller_v1 import PricePercentileController
from edge_ai import BOILER_80L, KETTLE_PROTOTYPE, EdgeAIEngine
from redElectricaAPI import fetch_or_load_daily_prices, get_24h_co2_vector, get_24h_price_vector
from serial_manager import MockSerialManager, SerialManager
from telegram_bot import TelegramBotBridge, load_telegram_credentials, read_override


DATA_DIR = os.environ.get("CAPUEE_DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
CSV_PATH = os.path.join(DATA_DIR, "telemetry_log.csv")
DB_PATH = os.path.join(DATA_DIR, "history.db")
PRICES_PATH = os.path.join(DATA_DIR, "prices_today.json")
OVERRIDE_PATH = os.path.join(DATA_DIR, "state_override.json")

# Optional bench-test fixed target temperature override (°C).
# Leave as None for normal dynamic setpoints, or pass --target-temp 35 on the CLI.
TEST_TARGET_TEMP_C: Optional[float] = None


def read_override_state(now: datetime, override_path: Optional[str] = None) -> Tuple[bool, str]:
    """Read (away_mode, manual_relay) written by Telegram bot or dashboard."""
    path = override_path or OVERRIDE_PATH
    if override_path and os.path.abspath(path) != os.path.abspath(OVERRIDE_PATH):
        if not os.path.exists(path):
            return False, ""
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            return bool(raw.get("away_mode", False)), (raw.get("manual_relay") or "")
        except Exception:
            return False, ""
    ov = read_override(now)
    return ov["away_mode"], (ov["manual_relay"] or "")


def main() -> None:
    parser = argparse.ArgumentParser(description="CAPUEE Smart Water Boiler - Local PC Runtime")
    parser.add_argument("--port", default="/dev/ttyUSB0", help="ESP32 serial port (e.g. /dev/ttyUSB0 or COM3)")
    parser.add_argument("--baud", type=int, default=115200, help="Serial baud rate (must match ESP32)")
    parser.add_argument("--mode", choices=["iter1", "edge_ai"], default="edge_ai", help="Control algorithm")
    parser.add_argument("--plant", choices=["kettle", "boiler"], default="kettle", help="Physical plant preset")
    parser.add_argument("--mock", action="store_true", help="Run with simulated kettle instead of physical ESP32")
    parser.add_argument("--steps", type=int, default=0, help="Stop after N telemetry frames (0 = run forever)")
    parser.add_argument("--force-api", action="store_true", help="Force fresh REE API fetch ignoring today's cache")
    parser.add_argument("--no-telegram", action="store_true", help="Disable background Telegram bot listener even if .env is configured")
    parser.add_argument(
        "--data-dir",
        default=DATA_DIR,
        help="Output folder for telemetry_log.csv, history.db, prices_today.json, and state_override.json",
    )
    parser.add_argument(
        "--target-temp",
        type=float,
        default=TEST_TARGET_TEMP_C,
        help="Temporary fixed target temperature in °C for bench testing (0 to use normal dynamic setpoints)",
    )
    args = parser.parse_args()

    data_dir = os.path.abspath(args.data_dir)
    csv_path = os.path.join(data_dir, "telemetry_log.csv")
    db_path = os.path.join(data_dir, "history.db")
    prices_path = os.path.join(data_dir, "prices_today.json")
    override_path = os.path.join(data_dir, "state_override.json")

    os.makedirs(data_dir, exist_ok=True)
    plant = KETTLE_PROTOTYPE if args.plant == "kettle" else BOILER_80L
    target_override_c = args.target_temp if (args.target_temp is not None and args.target_temp > 0) else None
    if target_override_c is not None:
        safe_target_c = min(float(target_override_c), plant.t_hard_cutoff_c - 5.0)
        plant = replace(
            plant,
            t_min_eco_c=safe_target_c,
            t_comfort_c=safe_target_c,
            t_max_safe_c=safe_target_c,
        )
        print(
            f"[TEST] Fixed target override active: {safe_target_c:.1f}°C "
            f"(ON <= {safe_target_c - 2.0:.1f}°C, OFF >= {safe_target_c + 2.0:.1f}°C)"
        )

    # Optional integrated Telegram Bot listener (auto-starts if TELEGRAM_BOT_TOKEN is in .env or env)
    tg_bot = None
    if not args.no_telegram:
        tg_token, tg_chat_id = load_telegram_credentials()
        if tg_token:
            tg_bot = TelegramBotBridge(token=tg_token, allowed_chat_id=tg_chat_id)
            tg_bot.start_background()
        else:
            print("[TELEGRAM] Disabled (set TELEGRAM_BOT_TOKEN in .env to enable remote commands).")

    # 1. Fetch or load today's 24-hour electricity prices from Red Electrica (REE)
    prices_data = fetch_or_load_daily_prices(cache_path=prices_path, force_refresh=args.force_api)
    p25 = float(prices_data["p25_eur_kwh"])
    p75 = float(prices_data["p75_eur_kwh"])
    print(f"[API] Loaded {prices_data['date']} prices ({prices_data['source']}) | P25=€{p25:.4f} | P75=€{p75:.4f}")

    # 2. Initialize Edge-AI Engine (handles SQLite + CSV logging, draw detection, Twin, and MPC) & Iter 1 controller
    engine = EdgeAIEngine(plant=plant, db_path=db_path)
    iter1_ctrl = PricePercentileController(plant=plant)
    if target_override_c is not None:
        iter1_ctrl.t_cheap_c = plant.t_comfort_c
        iter1_ctrl.t_normal_c = plant.t_comfort_c
        iter1_ctrl.t_peak_c = plant.t_comfort_c

    # 3. Connect to physical ESP32 or Mock simulator
    if args.mock:
        print(f"[SERIAL] Running in --mock mode ({plant.name})")
        ser_mgr = MockSerialManager(plant=plant, t_init_c=52.0, dt_sim_s=5.0, sleep_s=0.15)
    else:
        print(f"[SERIAL] Connecting to ESP32 on {args.port} at {args.baud} bps...")
        ser_mgr = SerialManager(port=args.port, baudrate=args.baud)

    print(f"[CTRL] Active mode: {args.mode.upper()} | Logging to {csv_path}")
    print("-" * 92)
    print(f"{'Time':<10} {'T_water':>8} {'I_rms':>7} {'Power':>7} {'Price':>9} {'Target':>8} {'Mode':<10} {'Cmd':>4}")
    print("-" * 92)

    last_plan_hour = -1
    step_count = 0

    try:
        while True:
            frame = ser_mgr.read_frame()
            if frame is None:
                continue

            now = datetime.now()
            hour_idx = now.hour

            # Refresh prices automatically if calendar day rolls over
            if now.strftime("%Y-%m-%d") != prices_data["date"]:
                prices_data = fetch_or_load_daily_prices(cache_path=prices_path)
                p25 = float(prices_data["p25_eur_kwh"])
                p75 = float(prices_data["p75_eur_kwh"])

            price_now = float(prices_data["hours"][hour_idx]["price_eur_kwh"])
            away_mode, manual_relay = read_override_state(now, override_path=override_path)
            engine.set_away_mode(away_mode)

            # Decide target setpoint & relay command ('H' or 'L')
            # Highest priority: explicit manual relay override from Telegram (/go or /stop)
            if manual_relay in ("H", "L"):
                if frame.t_water_c >= plant.t_hard_cutoff_c:
                    cmd = "L"
                    mode_tag = "SAFETY_CUT"
                else:
                    cmd = manual_relay
                    mode_tag = "FORCE_ON" if cmd == "H" else "FORCE_OFF"
                engine.current_target_c = plant.t_max_safe_c if cmd == "H" else plant.t_min_eco_c
                last_plan_hour = -1  # Force Edge-AI replan immediately when returning to /auto
            elif args.mode == "iter1":
                decision = iter1_ctrl.evaluate(
                    t_water_c=frame.t_water_c,
                    current_relay_state=frame.relay_state,
                    price_eur_kwh=price_now,
                    p25_eur_kwh=p25,
                    p75_eur_kwh=p75,
                    away_mode=away_mode,
                )
                engine.current_target_c = decision.t_target_c
                cmd = decision.command
                mode_tag = decision.price_tier
            else:
                # Refresh 1R1C calibration, retrain habit model, and re-solve 24h Bellman DP every hour
                if hour_idx != last_plan_hour:
                    twin_params = engine.update_thermal_twin_from_db()
                    habit_stats = engine.train_habit_model_from_db()
                    prices_24h = get_24h_price_vector(prices_data, start_hour=hour_idx)
                    co2_24h = get_24h_co2_vector(prices_data, start_hour=hour_idx)
                    engine.plan_next_24h(now, t_current_c=frame.t_water_c, prices_24h=prices_24h, co2_24h=co2_24h)
                    print(
                        f"  [EDGE-AI] 1R1C: R_th={twin_params.r_th_k_per_w:.3f} K/W, "
                        f"C_th={twin_params.c_th_j_per_k / 1000.0:.2f} kJ/K | "
                        f"Habit ML: {'trained' if habit_stats.get('trained', 0.0) > 0 else 'prior'} "
                        f"({int(habit_stats.get('samples', 0))} h) | Target: {engine.current_target_c:.1f}°C"
                    )
                    last_plan_hour = hour_idx
                cmd = engine.decide_relay_command(now, frame.t_water_c, frame.relay_state)
                mode_tag = "AWAY" if away_mode else "EDGE_AI"

            # Send relay command back to ESP32 over USB UART
            ser_mgr.send_command(cmd)

            # Log telemetry to SQLite + CSV and run sensorless water-draw detection
            draw_event = engine.ingest_esp32_frame(
                timestamp=now,
                t_water_c=frame.t_water_c,
                i_rms_a=frame.i_rms_a,
                relay_state=frame.relay_state,
                price_eur_kwh=price_now,
                csv_path=csv_path,
                mode_override=mode_tag,
            )

            power_w = 230.0 * frame.i_rms_a
            print(
                f"{now.strftime('%H:%M:%S'):<10} {frame.t_water_c:>6.2f}°C {frame.i_rms_a:>6.2f}A "
                f"{power_w:>6.0f}W €{price_now:>7.4f} {engine.current_target_c:>6.1f}°C "
                f"{mode_tag:<10} {cmd:>4}"
            )
            if draw_event is not None:
                print(
                    f"  [DRAW DETECTED] ΔT={draw_event.delta_t_c:.1f}°C | "
                    f"Est. {draw_event.est_energy_kwh:.2f} kWh (~{draw_event.est_liters:.1f} L)"
                )

            step_count += 1
            if args.steps > 0 and step_count >= args.steps:
                break

    except KeyboardInterrupt:
        print("\n[INFO] Stopped by user.")
    finally:
        if tg_bot is not None:
            tg_bot.stop()
        ser_mgr.close()
        engine.close()
        print("[INFO] Serial port closed safely (Relay OFF) and database saved.")


if __name__ == "__main__":
    main()
