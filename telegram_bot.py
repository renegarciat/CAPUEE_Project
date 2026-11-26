"""
Telegram Bot Remote Control & Override Bridge (Local PC)
--------------------------------------------------------
Integrates the functionality of Arduino/TelegramRelay/TelegramRelay.ino into our
Local PC architecture so the ESP32 stays dedicated to fast 1ms RMS sampling & safety.

Commands supported in Telegram:
  /go         - Force relay ON (manual override; 95°C hardware safety still active)
  /stop       - Force relay OFF (manual override)
  /boost      - 30-minute manual comfort pre-heat boost (alias: /preheat)
  /holiday    - Enable Away / Eco-Slumber mode (alias: /away)
  /auto       - Clear overrides and return to automatic Edge-AI / Price control (alias: /back_home)
  /status     - Reply with live temperature, current, power, price, relay, and mode
  /help       - Show command list

Credentials (loaded automatically from environment or CAPUEE_Project/.env):
  TELEGRAM_BOT_TOKEN
  TELEGRAM_CHAT_ID   (optional; if set, restricts control strictly to your chat ID)

Can run embedded inside main_loop.py (--telegram) OR standalone:
    python3 telegram_bot.py
"""

import csv
import json
import os
import threading
import time
from datetime import datetime, timedelta
from typing import Dict, Optional, Tuple

try:
    import requests
except ImportError:
    requests = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
CSV_PATH = os.path.join(DATA_DIR, "telemetry_log.csv")
PRICES_PATH = os.path.join(DATA_DIR, "prices_today.json")
OVERRIDE_PATH = os.path.join(DATA_DIR, "state_override.json")
ENV_PATH = os.path.join(BASE_DIR, ".env")


def load_telegram_credentials() -> Tuple[Optional[str], Optional[str]]:
    """Read TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID from env vars or local .env file."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")

    if (not token or not chat_id) and os.path.exists(ENV_PATH):
        try:
            with open(ENV_PATH, "r", encoding="utf-8") as f:
                for raw_line in f:
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, val = line.split("=", 1)
                    key, val = key.strip(), val.strip().strip('"').strip("'")
                    if key == "TELEGRAM_BOT_TOKEN" and not token:
                        token = val
                    elif key == "TELEGRAM_CHAT_ID" and not chat_id:
                        chat_id = val
        except Exception:
            pass

    return (token or None), (chat_id or None)


def write_override(
    away_mode: bool = False,
    boost_minutes: int = 0,
    manual_relay: Optional[str] = None,
    source: str = "telegram",
) -> Dict:
    """
    Persist override state to data/state_override.json read by main_loop.py & dashboard.
      - manual_relay: 'H' (force ON), 'L' (force OFF), or None (automatic / boost / away)
    """
    os.makedirs(DATA_DIR, exist_ok=True)
    now = datetime.now()
    boost_until = (now + timedelta(minutes=boost_minutes)).isoformat() if boost_minutes > 0 else None
    payload = {
        "away_mode": bool(away_mode),
        "boost_until": boost_until,
        "manual_relay": manual_relay if manual_relay in ("H", "L") else None,
        "updated_at": now.isoformat(),
        "source": source,
    }
    with open(OVERRIDE_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    return payload


def read_override(now: Optional[datetime] = None) -> Dict:
    """Read current override state from data/state_override.json."""
    now = now or datetime.now()
    default = {"away_mode": False, "boost_active": False, "boost_until": None, "manual_relay": None}
    if not os.path.exists(OVERRIDE_PATH):
        return default
    try:
        with open(OVERRIDE_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        away = bool(raw.get("away_mode", False))
        boost_until_str = raw.get("boost_until")
        boost_active = bool(boost_until_str and now < datetime.fromisoformat(boost_until_str))
        manual_relay = raw.get("manual_relay")
        if manual_relay not in ("H", "L"):
            manual_relay = None
        return {
            "away_mode": away,
            "boost_active": boost_active,
            "boost_until": boost_until_str if boost_active else None,
            "manual_relay": manual_relay,
        }
    except Exception:
        return default


def format_live_status() -> str:
    """Build a crisp status message from data/telemetry_log.csv and data/state_override.json."""
    ov = read_override()
    if ov["manual_relay"] == "H":
        ov_str = "MANUAL FORCE ON (/go)"
    elif ov["manual_relay"] == "L":
        ov_str = "MANUAL FORCE OFF (/stop)"
    elif ov["boost_active"]:
        ov_str = "MANUAL BOOST 30m (/boost)"
    elif ov["away_mode"]:
        ov_str = "HOLIDAY / AWAY (/holiday)"
    else:
        ov_str = "AUTO (Edge-AI / Price)"

    if not os.path.exists(CSV_PATH):
        return f"Smart Boiler Status\nOverride: {ov_str}\nNo ESP32 telemetry logged yet."

    try:
        with open(CSV_PATH, "r", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        if not rows:
            return f"Smart Boiler Status\nOverride: {ov_str}\nTelemetry CSV is empty."
        last = rows[-1]
        relay_txt = "ON (Heating)" if int(float(last["relay_state"])) == 1 else "OFF (Coasting)"
        return (
            f"Smart Boiler Live Status\n"
            f"• Water Temp: {float(last['t_water_c']):.1f} °C (Target: {float(last['t_target_c']):.1f} °C)\n"
            f"• Power / RMS: {float(last['power_w']):.0f} W ({float(last['i_rms_a']):.2f} A)\n"
            f"• Relay: {relay_txt}\n"
            f"• Grid Price: €{float(last['price_eur_kwh']):.4f}/kWh\n"
            f"• Mode: {last['mode']} | Override: {ov_str}\n"
            f"• Last sample: {last['timestamp'][:19]}"
        )
    except Exception as exc:
        return f"Smart Boiler Status\nOverride: {ov_str}\nError reading telemetry: {exc}"


def handle_command_text(text: str) -> str:
    """
    Process a Telegram command string, update state_override.json accordingly,
    and return the reply message text. Pure function (easy to unit test offline!).
    """
    cmd = text.strip().split()[0].lower() if text and text.strip() else ""
    # Strip optional @BotUsername suffix (e.g. /go@MyBoilerBot)
    if "@" in cmd:
        cmd = cmd.split("@", 1)[0]

    if cmd == "/go":
        write_override(away_mode=False, boost_minutes=0, manual_relay="H")
        return "Relay FORCED ON (/go). Circuit will close on next tick (95°C safety cutoff remains active). Send /auto to resume smart control."

    if cmd == "/stop":
        write_override(away_mode=False, boost_minutes=0, manual_relay="L")
        return "Relay FORCED OFF (/stop). Circuit will stay open until you send /auto or /go."

    if cmd in ("/boost", "/preheat"):
        write_override(away_mode=False, boost_minutes=30, manual_relay=None)
        return "Manual Boost ACTIVE for 30 minutes (/boost). Water will pre-heat to comfort temperature, then return to Auto mode."

    if cmd in ("/holiday", "/away"):
        write_override(away_mode=True, boost_minutes=0, manual_relay=None)
        return "Holiday / Away mode ACTIVE (/holiday). Boiler is entering eco-slumber to minimize standby losses. Send /back_home when returning."

    if cmd in ("/auto", "/back_home", "/back-home"):
        write_override(away_mode=False, boost_minutes=0, manual_relay=None)
        return "Returned to AUTO smart control (/auto). Price-aware / Edge-AI scheduling resumed."

    if cmd == "/status":
        return format_live_status()

    if cmd in ("/start", "/help"):
        return (
            "Smart Boiler Telegram Commands:\n"
            "• /status - Live temperature, power, price & relay state\n"
            "• /go - Force relay ON (manual override)\n"
            "• /stop - Force relay OFF (manual override)\n"
            "• /boost or /preheat - 30-min comfort pre-heat\n"
            "• /holiday - Away / eco-slumber mode\n"
            "• /auto or /back_home - Resume automatic smart control"
        )

    return "Command not recognized. Send /help to see valid commands (/status, /go, /stop, /boost, /holiday, /auto)."


def parse_allowed_chat_ids(raw_chat_ids: Optional[str]) -> Optional[set]:
    """Parse one or more comma-separated Telegram chat IDs into a set of strings."""
    if not raw_chat_ids:
        return None
    ids = {cid.strip() for cid in str(raw_chat_ids).split(",") if cid.strip()}
    return ids or None


class TelegramBotBridge:
    """Lightweight long-polling Telegram Bot client running on the Local PC."""

    def __init__(self, token: str, allowed_chat_id: Optional[str] = None, poll_interval_s: float = 1.5):
        if requests is None:
            raise RuntimeError("The 'requests' library is required for TelegramBotBridge.")
        self.token = token
        self.allowed_chat_ids = parse_allowed_chat_ids(allowed_chat_id)
        self.poll_interval_s = poll_interval_s
        self.api_base = f"https://api.telegram.org/bot{self.token}"
        self.offset: int = 0
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def send_message(self, chat_id: str, text: str) -> bool:
        try:
            resp = requests.post(
                f"{self.api_base}/sendMessage",
                json={"chat_id": str(chat_id), "text": text},
                timeout=10,
            )
            return resp.ok
        except Exception:
            return False

    def poll_once(self) -> int:
        """Fetch and handle new Telegram updates once. Returns number of messages handled."""
        handled = 0
        try:
            resp = requests.get(
                f"{self.api_base}/getUpdates",
                params={"offset": self.offset, "timeout": 10},
                timeout=15,
            )
            if not resp.ok:
                return 0
            data = resp.json()
            for update in data.get("result", []):
                self.offset = max(self.offset, int(update["update_id"]) + 1)
                msg = update.get("message") or {}
                text = msg.get("text")
                chat_id = str(msg.get("chat", {}).get("id", ""))
                if not text or not chat_id:
                    continue
                if self.allowed_chat_ids is not None and chat_id not in self.allowed_chat_ids:
                    continue  # Ignore unauthorized Telegram users
                reply = handle_command_text(text)
                print(f"[TELEGRAM] Received '{text.strip()}' from chat {chat_id} -> {reply.splitlines()[0]}")
                self.send_message(chat_id, reply)
                handled += 1
        except Exception as exc:
            print(f"[TELEGRAM] Poll warning: {exc}")
        return handled

    def _run_loop(self) -> None:
        if self.allowed_chat_ids:
            for cid in sorted(self.allowed_chat_ids):
                self.send_message(
                    cid,
                    "Smart Boiler Bot started on Local PC. Send /status or /help.",
                )
        while not self._stop_event.is_set():
            self.poll_once()
            self._stop_event.wait(self.poll_interval_s)

    def start_background(self) -> None:
        """Start Telegram polling in a non-blocking background daemon thread."""
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="TelegramBotThread", daemon=True)
        self._thread.start()
        print("[TELEGRAM] Background bot listener active (/status, /go, /stop, /boost, /holiday, /auto).")

    def stop(self) -> None:
        self._stop_event.set()


if __name__ == "__main__":
    tok, cid = load_telegram_credentials()
    if not tok:
        print("Missing TELEGRAM_BOT_TOKEN. Create CAPUEE_Project/.env (see .env.example) or export TELEGRAM_BOT_TOKEN.")
        raise SystemExit(1)
    bot = TelegramBotBridge(token=tok, allowed_chat_id=cid)
    print(f"[TELEGRAM] Standalone bot running (allowed chat: {cid or 'ANY'}). Press Ctrl+C to stop.")
    try:
        bot._run_loop()
    except KeyboardInterrupt:
        print("\n[TELEGRAM] Stopped.")
