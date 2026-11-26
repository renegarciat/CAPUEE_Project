"""
Smart Boiler Dashboard - Integrated with Local PC Backend (ESP32 + REE API + Edge-AI)
-------------------------------------------------------------------------------------
Preserves the dark-mode SVG/CSS dashboard design while feeding LIVE measurements from:
  - data/telemetry_log.csv   (5-second ESP32 telemetry & step costs from main_loop.py)
  - data/prices_today.json   (24-hour Spanish PVPC / REE electricity prices)
  - data/history.db          (detected hot-water draws from Edge-AI SQLite store)
  - data/state_override.json (interactive Auto / 30-min Boost / Holiday Away controls)

Runs in TWO modes:
  1) Native Streamlit:   streamlit run smart_boiler_dashboard.py
  2) Zero-dependency:    python3 smart_boiler_dashboard.py   (opens on http://localhost:8501)
"""

import csv
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from redElectricaAPI import fetch_or_load_daily_prices

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
CSV_PATH = os.path.join(DATA_DIR, "telemetry_log.csv")
DB_PATH = os.path.join(DATA_DIR, "history.db")
PRICES_PATH = os.path.join(DATA_DIR, "prices_today.json")
OVERRIDE_PATH = os.path.join(DATA_DIR, "state_override.json")


# =============================================================================
# BACKEND DATA ADAPTERS (CSV + SQLite + REE JSON + Override State)
# =============================================================================
def read_override_state() -> Dict:
    now = datetime.now()
    if not os.path.exists(OVERRIDE_PATH):
        return {"away_mode": False, "boost_active": False, "boost_until": None, "manual_relay": None, "label": "Auto mode"}
    try:
        with open(OVERRIDE_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        away = bool(raw.get("away_mode", False))
        boost_until_str = raw.get("boost_until")
        boost_active = False
        if boost_until_str:
            boost_active = now < datetime.fromisoformat(boost_until_str)
        manual_relay = raw.get("manual_relay")
        if manual_relay == "H":
            label = "Force ON (/go)"
        elif manual_relay == "L":
            label = "Force OFF (/stop)"
        elif boost_active:
            label = "Manual boost (30m)"
        elif away:
            label = "Away / Holiday"
        else:
            label = "Auto mode"
        return {
            "away_mode": away,
            "boost_active": boost_active,
            "boost_until": boost_until_str if boost_active else None,
            "manual_relay": manual_relay if manual_relay in ("H", "L") else None,
            "label": label,
        }
    except Exception:
        return {"away_mode": False, "boost_active": False, "boost_until": None, "manual_relay": None, "label": "Auto mode"}


def write_override_state(mode: str) -> Dict:
    """mode in {'auto', 'boost', 'away', 'force_on', 'force_off'}"""
    os.makedirs(DATA_DIR, exist_ok=True)
    now = datetime.now()
    if mode == "boost":
        payload = {"away_mode": False, "boost_until": (now + timedelta(minutes=30)).isoformat(), "manual_relay": None}
    elif mode == "away":
        payload = {"away_mode": True, "boost_until": None, "manual_relay": None}
    elif mode == "force_on":
        payload = {"away_mode": False, "boost_until": None, "manual_relay": "H"}
    elif mode == "force_off":
        payload = {"away_mode": False, "boost_until": None, "manual_relay": "L"}
    else:
        payload = {"away_mode": False, "boost_until": None, "manual_relay": None}
    with open(OVERRIDE_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    return read_override_state()


def _load_csv_rows(period: str) -> List[Dict]:
    if not os.path.exists(CSV_PATH):
        return []
    now = datetime.now()
    if period == "today":
        cutoff = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == "month":
        cutoff = now - timedelta(days=30)
    else:
        cutoff = now - timedelta(days=7)

    rows: List[Dict] = []
    with open(CSV_PATH, "r", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            try:
                ts = datetime.fromisoformat(r["timestamp"])
                if ts >= cutoff:
                    rows.append({
                        "ts": ts,
                        "t_water_c": float(r["t_water_c"]),
                        "i_rms_a": float(r["i_rms_a"]),
                        "power_w": float(r["power_w"]),
                        "relay_state": int(float(r["relay_state"])),
                        "price_eur_kwh": float(r["price_eur_kwh"]),
                        "t_target_c": float(r["t_target_c"]),
                        "mode": str(r.get("mode", "AUTO")),
                        "step_cost_eur": float(r["step_cost_eur"]),
                    })
            except Exception:
                continue
    return rows


def _load_hourly_water_draws() -> Tuple[List[float], bool]:
    """Return 24-hour litres/hour profile from SQLite water_draws, or fallback demo profile."""
    hourly_liters = [0.0] * 24
    has_real = False
    if os.path.exists(DB_PATH):
        try:
            conn = sqlite3.connect(DB_PATH)
            cur = conn.execute("SELECT timestamp, est_liters FROM water_draws")
            for ts_str, liters in cur.fetchall():
                h = datetime.fromisoformat(ts_str).hour
                hourly_liters[h] += float(liters)
                has_real = True
            conn.close()
        except Exception:
            pass
    if not has_real:
        # Illustrative profile until sensorless showers are logged
        hourly_liters = [0, 0, 0, 0, 0, 0, 3, 7, 11, 5, 1, 0, 0, 0, 0, 1, 2, 4, 8, 12, 7, 2, 0, 0]
    return [round(v, 2) for v in hourly_liters], has_real


def build_dashboard_state(period: str = "today") -> Dict:
    """Aggregate live ESP32 telemetry, REE 24h prices, and Edge-AI draws into one JSON state."""
    prices_data = fetch_or_load_daily_prices(cache_path=PRICES_PATH)
    hours_info = prices_data["hours"]
    price_24h = [round(float(h["price_eur_kwh"]), 4) for h in hours_info]
    tiers_24h = [str(h["price_tier"]) for h in hours_info]
    p25 = float(prices_data["p25_eur_kwh"])
    p75 = float(prices_data["p75_eur_kwh"])
    mean_day_price = sum(price_24h) / 24.0

    rows = _load_csv_rows(period)
    override = read_override_state()
    water_24h, has_real_draws = _load_hourly_water_draws()
    now_hour = datetime.now().hour

    # Find next upcoming CHEAP hour window
    next_cheap = None
    for offset in range(1, 25):
        h_idx = (now_hour + offset) % 24
        if tiers_24h[h_idx] == "CHEAP":
            next_cheap = f"{h_idx:02d}:00 - {(h_idx + 1) % 24:02d}:00"
            break
    if next_cheap is None:
        min_h = int(min(range(24), key=lambda i: price_24h[i]))
        next_cheap = f"{min_h:02d}:00 - {(min_h + 1) % 24:02d}:00"

    if not rows:
        # Graceful synthetic demo fallback if telemetry_log.csv has no data yet
        demo_power = [0, 0, 0, 0, 0, 0, 1.8, 1.8, 0, 0, 0, 0, 0, 0, 0, 0, 1.8, 1.8, 1.8, 0, 0, 0, 0, 0]
        return {
            "is_live": False,
            "period": period,
            "status_pill": "System standby · Demo data (run main_loop.py)",
            "price_source": f"{prices_data['source']} ({prices_data['date']})",
            "prices_24h": price_24h,
            "tiers_24h": tiers_24h,
            "power_24h_kw": demo_power,
            "water_24h_l": water_24h,
            "has_real_draws": has_real_draws,
            "kpis": {
                "energy_kwh": 18.6,
                "energy_delta": "↓ 8.2% vs. baseline",
                "cost_eur": 3.42,
                "cost_delta": "↓ €1.16 vs. baseline",
                "avg_price": 0.184,
                "cheap_pct": 58,
                "cheap_delta": "+21 percentage points",
            },
            "live": {
                "temp_c": 54.2,
                "target_c": 60.0,
                "temp_pct": 68,
                "heating": True,
                "price_now": price_24h[now_hour],
                "power_kw": 1.80,
                "i_rms_a": 7.83,
                "control_mode": "Demo mode",
                "next_heating": next_cheap,
                "availability": "Available",
                "avail_class": "green",
                "last_seen": "Waiting for ESP32",
            },
            "distribution": {"low": 58, "med": 25, "high": 17},
            "comparison": {
                "base_kwh": 20.1, "smart_kwh": 18.6,
                "base_cost": 4.58, "smart_cost": 3.42,
                "base_price": 0.228, "smart_price": 0.184,
                "base_cheap": 37, "smart_cheap": 58,
                "savings_pct": 25.3,
            },
            "override": override,
            "rows_count": 0,
        }

    # Compute exact live metrics from logged ESP32 rows
    hourly_power_sums = [0.0] * 24
    hourly_power_counts = [0] * 24
    low_kwh = 0.0
    med_kwh = 0.0
    high_kwh = 0.0
    total_kwh = 0.0
    total_cost = 0.0

    for idx, r in enumerate(rows):
        if idx > 0:
            dt_s = (r["ts"] - rows[idx - 1]["ts"]).total_seconds()
            dt_s = dt_s if (0.5 <= dt_s <= 60.0) else 5.0
        else:
            dt_s = 5.0

        step_kwh = (r["power_w"] * (dt_s / 3600.0)) / 1000.0
        total_kwh += step_kwh
        total_cost += r["step_cost_eur"]

        h = r["ts"].hour
        hourly_power_sums[h] += r["power_w"] / 1000.0
        hourly_power_counts[h] += 1

        if r["price_eur_kwh"] <= p25:
            low_kwh += step_kwh
        elif r["price_eur_kwh"] >= p75:
            high_kwh += step_kwh
        else:
            med_kwh += step_kwh

    power_24h_kw = [
        round(hourly_power_sums[h] / hourly_power_counts[h], 3) if hourly_power_counts[h] > 0 else 0.0
        for h in range(24)
    ]

    if total_kwh > 1e-6:
        avg_price = total_cost / total_kwh
        low_pct = round(low_kwh / total_kwh * 100)
        high_pct = round(high_kwh / total_kwh * 100)
        med_pct = max(0, 100 - low_pct - high_pct)
    else:
        avg_price = price_24h[now_hour]
        low_pct, med_pct, high_pct = 0, 100, 0

    # Baseline comparison: conventional thermostat runs unshifted (~6% extra standby + avg/peak tariff)
    base_kwh = total_kwh * 1.06 if total_kwh > 0 else 0.0
    base_avg_price = max(mean_day_price * 1.12, p25)
    base_cost = base_kwh * base_avg_price
    cost_diff = base_cost - total_cost
    savings_pct = ((base_cost - total_cost) / base_cost * 100.0) if base_cost > 1e-6 else 0.0

    latest = rows[-1]
    t_now = latest["t_water_c"]
    temp_pct = int(max(5, min(100, (t_now - 15.0) / (95.0 - 15.0) * 100.0)))
    heating = latest["relay_state"] == 1
    if t_now >= 50.0:
        avail_txt, avail_cls = "Available", "green"
    elif t_now >= 38.0:
        avail_txt, avail_cls = "Warming up", "amber"
    else:
        avail_txt, avail_cls = "Cold / Heating needed", "amber"

    age_s = (datetime.now() - latest["ts"]).total_seconds()
    online_str = "Live ESP32 stream" if age_s < 30 else f"Last sample {latest['ts'].strftime('%H:%M:%S')}"

    return {
        "is_live": True,
        "period": period,
        "status_pill": f"{online_str} · {len(rows)} samples",
        "price_source": f"{prices_data['source']} ({prices_data['date']})",
        "prices_24h": price_24h,
        "tiers_24h": tiers_24h,
        "power_24h_kw": power_24h_kw,
        "water_24h_l": water_24h,
        "has_real_draws": has_real_draws,
        "kpis": {
            "energy_kwh": round(total_kwh, 3),
            "energy_delta": f"Measured across {len(rows)} ESP32 ticks",
            "cost_eur": round(total_cost, 4),
            "cost_delta": f"vs. €{base_cost:.4f} baseline ({'saved' if cost_diff >= 0 else 'extra'} €{abs(cost_diff):.4f})",
            "avg_price": round(avg_price, 4),
            "cheap_pct": low_pct,
            "cheap_delta": f"Cheap threshold <= €{p25:.3f}/kWh",
        },
        "live": {
            "temp_c": round(t_now, 1),
            "target_c": round(latest["t_target_c"], 1),
            "temp_pct": temp_pct,
            "heating": heating,
            "price_now": round(latest["price_eur_kwh"], 4),
            "power_kw": round(latest["power_w"] / 1000.0, 2),
            "i_rms_a": round(latest["i_rms_a"], 2),
            "control_mode": f"{latest['mode']} (Target {latest['t_target_c']:.0f}°C)",
            "next_heating": next_cheap,
            "availability": avail_txt,
            "avail_class": avail_cls,
            "last_seen": latest["ts"].strftime("%Y-%m-%d %H:%M:%S"),
        },
        "distribution": {"low": low_pct, "med": med_pct, "high": high_pct},
        "comparison": {
            "base_kwh": round(base_kwh, 3), "smart_kwh": round(total_kwh, 3),
            "base_cost": round(base_cost, 4), "smart_cost": round(total_cost, 4),
            "base_price": round(base_avg_price, 4), "smart_price": round(avg_price, 4),
            "base_cheap": 25, "smart_cheap": low_pct,
            "savings_pct": round(savings_pct, 1),
        },
        "override": override,
        "rows_count": len(rows),
    }


# =============================================================================
# HTML / CSS / SVG TEMPLATE (Preserving Jona's Exact Dark-Mode Design)
# =============================================================================
HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Smart Boiler | Energy Management Dashboard</title>
<style>
:root{
  --bg:#080d16;
  --panel:#111b2a;
  --ink:#e8f1fb;
  --muted:#8fa4bb;
  --line:#26384d;
  --blue:#39a9f5;
  --blue-deep:#0879c9;
  --blue2:#132c43;
  --green:#19c995;
  --green-bg:#12392f;
  --amber:#f0b64a;
  --amber-bg:#3b2c16;
  --red:#ff6875;
  --shadow:0 10px 28px rgba(0,0,0,.24);
}
*{box-sizing:border-box}
body{
  margin:0;
  background:radial-gradient(ellipse at 50% -20%,#17324b 0%,#0b1421 42%,#070b12 100%);
  color:var(--ink);
  font:14px/1.45 Inter,ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,Arial;
}
.wrap{max-width:1440px;margin:auto;padding:28px}
header{
  display:flex;justify-content:space-between;align-items:flex-start;gap:20px;
  margin-bottom:24px;padding:24px 26px;
  background:linear-gradient(115deg,#092b45 0%,#06466c 58%,#075d61 100%);
  border:1px solid #1c5872;border-radius:18px;box-shadow:0 12px 32px rgba(0,0,0,.28);
  color:#fff;
}
header .eyebrow{color:#65e0bd;font-weight:800;letter-spacing:.11em;text-transform:uppercase;font-size:11px}
header h1{font-size:29px;line-height:1.15;margin:7px 0 8px;letter-spacing:-.035em;color:#fff}
header .sub{color:#c3d8e9;margin:0}
.header-right{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.pill{border:1px solid rgba(181,218,240,.25);background:rgba(4,15,27,.35);padding:8px 12px;border-radius:999px;color:#e8f4fc;font-size:12px}
.live-dot{display:inline-block;width:7px;height:7px;border-radius:50%;background:#31d6a5;margin-right:7px;box-shadow:0 0 0 3px rgba(49,214,165,.15)}
select,button{font:inherit;border:1px solid #38516b;border-radius:10px;padding:9px 12px;background:#142337;color:#e8f1fb}
button{cursor:pointer;font-weight:700}
button.active{background:#087cbd;border-color:#159bdc;color:#fff}
button.boost-active{background:#0f766e;border-color:#19c995;color:#fff}
.grid{display:grid;gap:16px}
.kpis{grid-template-columns:repeat(4,minmax(0,1fr));margin-bottom:16px}
.card{
  background:linear-gradient(145deg,#142235 0%,#101a29 100%);
  border:1px solid #263b52;border-radius:16px;padding:18px;
  box-shadow:var(--shadow);min-width:0;
}
.kpis .card{border-top:3px solid #269de5}
.kpis .card:nth-child(2){border-top-color:#19c995}
.kpis .card:nth-child(3){border-top-color:#5bb8e8}
.kpis .card:nth-child(4){border-top-color:#19c995}
.kpi-top{display:flex;justify-content:space-between;align-items:center;color:#9bb0c5;font-size:12px;font-weight:750}
.kpi-icon{width:32px;height:32px;border-radius:10px;background:#18334d;color:#60bdf4;display:grid;place-items:center;font-size:16px}
.value{font-size:28px;font-weight:800;letter-spacing:-.045em;margin:12px 0 4px;color:#f0f7ff}
.delta{font-size:11px;color:#42d7a8;font-weight:800}
.hint{font-size:11px;color:#849bb2;margin-top:4px}
.main-grid{grid-template-columns:1.55fr 1fr;margin-bottom:16px}
.bottom-grid{grid-template-columns:1fr 1fr 1fr}
.card-head{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;margin-bottom:12px}
.card h2{font-size:15px;margin:0 0 4px;letter-spacing:-.01em;color:#e4f1fc}
.card-head p{margin:0;color:#849bb2;font-size:11px}
.legend{display:flex;gap:14px;flex-wrap:wrap;color:#91a7bc;font-size:11px;margin:8px 0 0}
.key{display:inline-block;width:9px;height:9px;border-radius:3px;margin-right:5px}
.chart{width:100%;height:230px;display:block;overflow:visible}
.chart text{font-family:inherit;fill:#8fa6bc;font-size:10px}
.chart .gridline{stroke:#293b50;stroke-width:1}
.chart .axis{stroke:#40566d;stroke-width:1}
.chart .price{fill:none;stroke:#f0b64a;stroke-width:2.7;stroke-linecap:round;stroke-linejoin:round}
.chart .power{fill:none;stroke:#39a9f5;stroke-width:2.9;stroke-linecap:round;stroke-linejoin:round}
.chart .area{fill:#39a9f5;opacity:.14}
.chart .bar{fill:#347da9}.chart .bar.cheap{fill:#19c995}
.status-row{display:flex;align-items:center;justify-content:space-between;padding:11px 0;border-bottom:1px solid #26384d}
.status-row:last-child{border:0}
.status-label{color:#91a7bc;font-size:12px}
.status-value{font-weight:750;font-size:13px;color:#e5f0fa}
.status-badge{padding:5px 9px;border-radius:999px;font-size:11px;font-weight:800}
.green{background:#123c31;color:#5de0b6}
.amber{background:#3d301b;color:#ffd17a}
.blue{background:#153651;color:#79caff}
.temp-wrap{display:flex;align-items:center;gap:15px;margin:8px 0 18px}
.temp{font-size:39px;font-weight:850;letter-spacing:-.055em;color:#64c4fa}
.thermo{height:9px;width:240px;background:#26394d;border-radius:20px;overflow:hidden;margin-top:7px}
.thermo span{display:block;width:68%;height:100%;background:linear-gradient(90deg,#19c995,#39a9f5);border-radius:20px;transition:width .4s ease}
.small{font-size:11px;color:#849bb2}
.donut-row{display:flex;align-items:center;gap:18px;padding:8px 0 3px}
.donut{width:112px;height:112px;border-radius:50%;position:relative;flex:none}
.donut:after{content:"";position:absolute;inset:15px;background:#111b2a;border-radius:50%}
.donut-center{position:absolute;inset:0;display:grid;place-items:center;z-index:1;font-weight:850;font-size:18px;color:#eff7ff}
.donut-legend{display:grid;gap:10px;flex:1}
.legend-row{display:flex;justify-content:space-between;gap:10px;font-size:11px;color:#91a7bc}
.legend-row b{color:#e5f0fa}
.insight{margin-top:16px;background:#142d40;border:1px solid #24516a;border-left:4px solid #19c995;border-radius:12px;padding:13px 15px;color:#b4c9d9;font-size:12px}
.insight strong{color:#62dabb}
.table{width:100%;border-collapse:collapse;font-size:11px}
.table th{text-align:left;color:#8fa6bc;font-weight:750;padding:9px 6px;border-bottom:1px solid #2b3d51}
.table td{padding:10px 6px;border-bottom:1px solid #223347;color:#c5d5e3}
.table tr:last-child td{border:0}
.table tbody tr:hover{background:#172a3d}
.right{text-align:right}
.footer{margin:18px 2px 0;color:#728ba3;font-size:10px;display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap}
@media(max-width:1000px){.kpis{grid-template-columns:repeat(2,1fr)}.main-grid{grid-template-columns:1fr}.bottom-grid{grid-template-columns:1fr 1fr}}
@media(max-width:650px){.wrap{padding:16px}header{display:block;padding:20px}.header-right{margin-top:16px}.kpis,.bottom-grid{grid-template-columns:1fr 1fr}.value{font-size:23px}.card{padding:14px}.chart{height:205px}}
</style>
</head>
<body>
<div class="wrap">
<header>
  <div>
    <div class="eyebrow">Home energy management · CAPUEE Local PC + ESP32</div>
    <h1>Smart Boiler Dashboard</h1>
    <p class="sub">Intelligent hot water management · Price-aware &amp; Edge-AI heating</p>
  </div>
  <div class="header-right">
    <span class="pill"><span class="live-dot"></span><span id="statusPill">Loading...</span></span>
    <select id="period" aria-label="Select dashboard period">
      <option value="today" selected>Today</option>
      <option value="week">Last 7 days</option>
      <option value="month">Last 30 days</option>
    </select>
    <button id="boostBtn">Boost 30m</button>
    <button id="modeBtn" class="active">Auto mode</button>
  </div>
</header>

<section class="grid kpis">
  <div class="card">
    <div class="kpi-top"><span>Electricity consumed</span><span class="kpi-icon">ϟ</span></div>
    <div class="value" id="energyKpi">--</div>
    <div class="delta" id="energyDelta">--</div>
    <div class="hint">Boiler heating energy · selected period</div>
  </div>
  <div class="card">
    <div class="kpi-top"><span>Estimated energy cost</span><span class="kpi-icon">€</span></div>
    <div class="value" id="costKpi">--</div>
    <div class="delta" id="costDelta">--</div>
    <div class="hint" id="priceSourceHint">Based on hourly tariff prices</div>
  </div>
  <div class="card">
    <div class="kpi-top"><span>Average heating price</span><span class="kpi-icon">↘</span></div>
    <div class="value" id="priceKpi">--</div>
    <div class="hint">€/kWh · weighted by energy used</div>
  </div>
  <div class="card">
    <div class="kpi-top"><span>Energy in cheap hours</span><span class="kpi-icon">◷</span></div>
    <div class="value" id="shiftKpi">--</div>
    <div class="delta" id="shiftDelta">--</div>
    <div class="hint">Share of heating energy in low-price periods</div>
  </div>
</section>

<section class="grid main-grid">
  <div class="card">
    <div class="card-head">
      <div><h2>Electricity price vs. boiler power</h2><p id="comboSub">Live hourly profile · today</p></div>
      <span class="status-badge blue">24-hour view</span>
    </div>
    <svg id="comboChart" class="chart" viewBox="0 0 680 250" role="img" aria-label="Electricity price and boiler power over 24 hours"></svg>
    <div class="legend">
      <span><i class="key" style="background:#f0b64a"></i>Electricity price (€/kWh)</span>
      <span><i class="key" style="background:#39a9f5"></i>Boiler power (kW)</span>
      <span><i class="key" style="background:#19c995"></i>Low-price window (P25)</span>
    </div>
  </div>
  <div class="card">
    <div class="card-head">
      <div><h2>Live boiler status</h2><p id="lastSeen">Current operating conditions</p></div>
      <span class="status-badge green" id="boilerBadge">--</span>
    </div>
    <div class="temp-wrap">
      <div>
        <div class="temp" id="tempValue">--°</div>
        <div class="small" id="tempSub">Water temperature</div>
        <div class="thermo"><span id="tempBar"></span></div>
      </div>
    </div>
    <div class="status-row"><span class="status-label">Current electricity price</span><span class="status-value" id="priceNowVal">--</span></div>
    <div class="status-row"><span class="status-label">Measured power / RMS</span><span class="status-value" id="powerValue">--</span></div>
    <div class="status-row"><span class="status-label">Control mode</span><span class="status-value" id="controlModeVal">--</span></div>
    <div class="status-row"><span class="status-label">Next cheap heating window</span><span class="status-value" id="nextHeatingVal">--</span></div>
    <div class="status-row"><span class="status-label">Hot water availability</span><span class="status-badge green" id="availBadge">--</span></div>
  </div>
</section>

<section class="grid bottom-grid">
  <div class="card">
    <div class="card-head"><div><h2>Hot water consumption</h2><p id="waterSub">Estimated / detected volume by hour</p></div></div>
    <svg id="waterChart" class="chart" viewBox="0 0 420 220" role="img" aria-label="Hot water consumption by hour"></svg>
    <div class="small" id="waterNote">Morning and evening demand peaks.</div>
  </div>
  <div class="card">
    <div class="card-head"><div><h2>Heating energy distribution</h2><p>Share by electricity price category</p></div></div>
    <div class="donut-row">
      <div class="donut" id="donutChart"><div class="donut-center" id="donutCenter">--%</div></div>
      <div class="donut-legend">
        <div class="legend-row"><span><i class="key" style="background:#19c995"></i>Low price</span><b id="distLow">--%</b></div>
        <div class="legend-row"><span><i class="key" style="background:#398fbd"></i>Medium price</span><b id="distMed">--%</b></div>
        <div class="legend-row"><span><i class="key" style="background:#64748b"></i>High price</span><b id="distHigh">--%</b></div>
      </div>
    </div>
    <div class="insight" id="flexInsight"><strong>Flexibility insight:</strong> Loading energy distribution...</div>
  </div>
  <div class="card">
    <div class="card-head"><div><h2>Performance comparison</h2><p>Smart operation vs. conventional baseline</p></div></div>
    <table class="table">
      <thead><tr><th>Metric</th><th class="right">Baseline</th><th class="right">Smart</th></tr></thead>
      <tbody>
        <tr><td>Energy use</td><td class="right" id="cmpBaseKwh">--</td><td class="right" id="cmpSmartKwh">--</td></tr>
        <tr><td>Electricity cost</td><td class="right" id="cmpBaseCost">--</td><td class="right" id="cmpSmartCost">--</td></tr>
        <tr><td>Avg. heating price</td><td class="right" id="cmpBasePrice">--</td><td class="right" id="cmpSmartPrice">--</td></tr>
        <tr><td>Energy in cheap hours</td><td class="right" id="cmpBaseCheap">--</td><td class="right" id="cmpSmartCheap">--</td></tr>
      </tbody>
    </table>
    <div class="insight" id="savingsInsight"><strong>Estimated cost reduction: --%</strong></div>
  </div>
</section>

<div class="footer">
  <span>SMART BOILER · CAPUEE PROJECT</span>
  <span id="footerNote">Connected to local telemetry_log.csv and prices_today.json</span>
</div>
</div>

<script>
const $=id=>document.getElementById(id);
const STANDALONE_POLL = __STANDALONE_POLL__;
let STATE = __INITIAL_STATE_JSON__;

function svgEl(tag,attrs={},txt=""){
  const e=document.createElementNS("http://www.w3.org/2000/svg",tag);
  Object.entries(attrs).forEach(([k,v])=>e.setAttribute(k,v));
  if(txt)e.textContent=txt;
  return e;
}

function drawCombo(price, power, tiers){
  const s=$("comboChart"); s.innerHTML="";
  const x0=44, y0=18, w=590, h=184;
  const maxP = Math.max(0.30, Math.ceil(Math.max(...price)*10)/10);
  const maxW = Math.max(2.2, Math.ceil(Math.max(...power)*1.15));

  // Shaded low-price windows (P25)
  tiers.forEach((tier, i)=>{
    if(tier==="CHEAP"){
      s.append(svgEl("rect",{x:x0+i*(w/24), y:y0, width:(w/24)+0.5, height:h, fill:"#19c995", opacity:"0.15"}));
    }
  });

  for(let i=0;i<=4;i++){
    let y=y0+i*h/4;
    s.append(svgEl("line",{x1:x0,y1:y,x2:x0+w,y2:y,class:"gridline"}));
    s.append(svgEl("text",{x:4,y:y+4},(maxP - i*(maxP/4)).toFixed(2)));
    s.append(svgEl("text",{x:x0+w+6,y:y+4},(maxW - i*(maxW/4)).toFixed(1)+"kW"));
  }
  for(let i=0;i<=6;i++){
    let x=x0+i*w/6;
    s.append(svgEl("text",{x:x-12,y:y0+h+19},String(i*4).padStart(2,"0")+":00"));
  }
  const pts=(arr,mx)=>arr.map((v,i)=>`${x0+i*(w/23)},${y0+h-(v/mx)*h}`).join(" ");
  const area=`${x0},${y0+h} ${pts(power,maxW)} ${x0+w},${y0+h}`;
  s.append(svgEl("polygon",{points:area,class:"area"}));
  s.append(svgEl("polyline",{points:pts(price,maxP),class:"price"}));
  s.append(svgEl("polyline",{points:pts(power,maxW),class:"power"}));
  s.append(svgEl("line",{x1:x0,y1:y0+h,x2:x0+w,y2:y0+h,class:"axis"}));
  s.append(svgEl("text",{x:44,y:12},"€/kWh"));
  s.append(svgEl("text",{x:x0+w-16,y:12},"Power"));
}

function drawWater(water, tiers){
  const s=$("waterChart"); s.innerHTML="";
  const x0=32, y0=16, w=370, h=155;
  const maxL = Math.max(15, Math.ceil(Math.max(...water)/5)*5);
  for(let i=0;i<=3;i++){
    let y=y0+i*h/3;
    s.append(svgEl("line",{x1:x0,y1:y,x2:x0+w,y2:y,class:"gridline"}));
    s.append(svgEl("text",{x:2,y:y+4},String(Math.round(maxL - i*(maxL/3)))));
  }
  water.forEach((v,i)=>{
    let bw=9, x=x0+i*(w/24), bh=(v/maxL)*h;
    let cls=(tiers[i]==="CHEAP")?"bar cheap":"bar";
    s.append(svgEl("rect",{x:x+1,y:y0+h-bh,width:bw,height:bh,rx:2,class:cls}));
  });
  [0,6,12,18,23].forEach(i=>s.append(svgEl("text",{x:x0+i*(w/24)-5,y:y0+h+19},String(i).padStart(2,"0")+":00")));
  s.append(svgEl("text",{x:34,y:11},"Litres / hour"));
}

function renderState(st){
  STATE = st;
  $("statusPill").textContent = st.status_pill;
  $("energyKpi").innerHTML = `${st.kpis.energy_kwh} <small style="font-size:14px">kWh</small>`;
  $("energyDelta").textContent = st.kpis.energy_delta;
  $("costKpi").textContent = `€${st.kpis.cost_eur.toFixed(st.is_live ? 4 : 2)}`;
  $("costDelta").textContent = st.kpis.cost_delta;
  $("priceSourceHint").textContent = st.price_source;
  $("priceKpi").textContent = `€${st.kpis.avg_price.toFixed(3)}`;
  $("shiftKpi").textContent = `${st.kpis.cheap_pct}%`;
  $("shiftDelta").textContent = st.kpis.cheap_delta;

  $("lastSeen").textContent = st.is_live ? `Last update: ${st.live.last_seen}` : "Waiting for ESP32 data";
  const badge = $("boilerBadge");
  badge.textContent = st.live.heating ? "Heating (ON)" : "Coasting (OFF)";
  badge.className = "status-badge " + (st.live.heating ? "green" : "amber");

  $("tempValue").textContent = `${st.live.temp_c.toFixed(1)}°`;
  $("tempSub").textContent = `Water temperature · target ${st.live.target_c.toFixed(0)}°C`;
  $("tempBar").style.width = `${st.live.temp_pct}%`;
  $("priceNowVal").textContent = `€${st.live.price_now.toFixed(4)} / kWh`;
  $("powerValue").textContent = `${st.live.power_kw.toFixed(2)} kW (${st.live.i_rms_a.toFixed(2)} A)`;
  $("controlModeVal").textContent = st.live.control_mode;
  $("nextHeatingVal").textContent = st.live.next_heating;
  const av = $("availBadge");
  av.textContent = st.live.availability;
  av.className = "status-badge " + st.live.avail_class;

  // Distribution Donut
  const low=st.distribution.low, med=st.distribution.med, high=st.distribution.high;
  $("donutChart").style.background = `conic-gradient(#19c995 0 ${low}%, #398fbd ${low}% ${low+med}%, #475569 ${low+med}% 100%)`;
  $("donutCenter").textContent = `${low}%`;
  $("distLow").textContent = `${low}%`;
  $("distMed").textContent = `${med}%`;
  $("distHigh").textContent = `${high}%`;
  $("flexInsight").innerHTML = `<strong>Flexibility insight:</strong> ${low}% of logged boiler heating energy ran during low-price hours (P25).`;

  // Comparison Table
  const c = st.comparison;
  $("cmpBaseKwh").textContent = `${c.base_kwh} kWh`;
  $("cmpSmartKwh").textContent = `${c.smart_kwh} kWh`;
  $("cmpBaseCost").textContent = `€${c.base_cost}`;
  $("cmpSmartCost").textContent = `€${c.smart_cost}`;
  $("cmpBasePrice").textContent = `€${c.base_price}`;
  $("cmpSmartPrice").textContent = `€${c.smart_price}`;
  $("cmpBaseCheap").textContent = `${c.base_cheap}%`;
  $("cmpSmartCheap").textContent = `${c.smart_cheap}%`;
  $("savingsInsight").innerHTML = `<strong>Estimated cost reduction: ${c.savings_pct}%</strong><br>${st.is_live ? "Computed live from telemetry_log.csv." : "Illustrative demo values until ESP32 logs data."}`;

  $("waterNote").textContent = st.has_real_draws ? "Live draws detected sensorlessly via Edge-AI dT/dt." : "Illustrative draw profile until Edge-AI logs real showers.";
  $("footerNote").textContent = st.is_live ? `Live backend: ${st.rows_count} rows loaded from data/telemetry_log.csv` : "Synthetic demo data — run main_loop.py to stream live ESP32 data.";

  // Update header buttons
  $("modeBtn").textContent = st.override.away_mode ? "Away mode" : "Auto mode";
  $("modeBtn").className = st.override.away_mode ? "" : "active";
  $("boostBtn").className = st.override.boost_active ? "boost-active" : "";
  $("boostBtn").textContent = st.override.boost_active ? "Boost ACTIVE" : "Boost 30m";

  drawCombo(st.prices_24h, st.power_24h_kw, st.tiers_24h);
  drawWater(st.water_24h_l, st.tiers_24h);
}

async function fetchLive(){
  if(!STANDALONE_POLL) return;
  try{
    const p = $("period").value;
    const res = await fetch(`/api/state?period=${encodeURIComponent(p)}`);
    if(res.ok){
      renderState(await res.json());
    }
  }catch(err){}
}

async function sendOverride(mode){
  if(!STANDALONE_POLL) return;
  try{
    const res = await fetch(`/api/override?mode=${encodeURIComponent(mode)}`, {method:"POST"});
    if(res.ok){
      await fetchLive();
    }
  }catch(err){}
}

$("period").addEventListener("change", ()=>fetchLive());
$("boostBtn").addEventListener("click", ()=>sendOverride(STATE.override.boost_active ? "auto" : "boost"));
$("modeBtn").addEventListener("click", ()=>sendOverride(STATE.override.away_mode ? "auto" : "away"));

renderState(STATE);
if(STANDALONE_POLL){
  setInterval(fetchLive, 5000);
}
</script>
</body>
</html>"""


def render_html(state: Dict, standalone_poll: bool = False) -> str:
    html = HTML_TEMPLATE.replace("__INITIAL_STATE_JSON__", json.dumps(state))
    html = html.replace("__STANDALONE_POLL__", "true" if standalone_poll else "false")
    return html


# =============================================================================
# RUNNER 1: STREAMLIT MODE (streamlit run smart_boiler_dashboard.py)
# =============================================================================
def run_streamlit_app() -> None:
    import streamlit as st
    import streamlit.components.v1 as components

    st.set_page_config(page_title="Smart Boiler Dashboard", layout="wide")

    with st.sidebar:
        st.header("Smart Boiler Controls")
        period = st.selectbox("Reporting Period", ["today", "week", "month"], index=0)
        if st.button("Shower Now (30-min Boost)", type="primary"):
            write_override_state("boost")
            st.success("30-min Manual Boost sent to main_loop.py")
        if st.button("Holiday / Away Mode"):
            write_override_state("away")
            st.info("Away Mode sent to main_loop.py")
        if st.button("Return to Auto Mode"):
            write_override_state("auto")
            st.info("Auto Mode restored")
        if st.button("Refresh Live Data"):
            st.rerun()

    state = build_dashboard_state(period=period)
    components.html(render_html(state, standalone_poll=False), height=1180, scrolling=True)


# =============================================================================
# RUNNER 2: STANDALONE LOCAL SERVER (python3 smart_boiler_dashboard.py)
# =============================================================================
def run_standalone_server(host: str = "127.0.0.1", port: int = 8501) -> None:
    class Handler(BaseHTTPRequestHandler):
        def _send_bytes(self, body: bytes, content_type: str, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            period = qs.get("period", ["today"])[0]
            if parsed.path == "/api/state":
                data = json.dumps(build_dashboard_state(period=period)).encode("utf-8")
                self._send_bytes(data, "application/json; charset=utf-8")
            elif parsed.path in ("/", "/index.html"):
                html = render_html(build_dashboard_state(period=period), standalone_poll=True).encode("utf-8")
                self._send_bytes(html, "text/html; charset=utf-8")
            else:
                self._send_bytes(b"Not found", "text/plain", status=404)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/api/override":
                qs = parse_qs(parsed.query)
                mode = qs.get("mode", ["auto"])[0]
                ov = write_override_state(mode)
                self._send_bytes(json.dumps(ov).encode("utf-8"), "application/json; charset=utf-8")
            else:
                self._send_bytes(b"Not found", "text/plain", status=404)

        def log_message(self, format: str, *args) -> None:
            return  # Keep terminal clean

    server = HTTPServer((host, port), Handler)
    print(f"[DASHBOARD] Smart Boiler Dashboard live at http://{host}:{port} (auto-refreshes every 5s)")
    print("[DASHBOARD] Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[DASHBOARD] Stopped.")
    finally:
        server.server_close()


def _running_under_streamlit() -> bool:
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx
        return get_script_run_ctx() is not None
    except Exception:
        return False


if _running_under_streamlit():
    run_streamlit_app()
elif __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8501
    run_standalone_server(port=port)
