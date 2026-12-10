"""
Red Electrica de Espana (REE) Electricity Price API Client
----------------------------------------------------------
Unified team module (based on Amanda's redElectricaAPI.py) with:
  - Mainland Spain (peninsular, geo_id=8741) & Europe/Madrid timezone handling
  - Full 24-hour day-ahead fetch (00:00 to 23:59) so P25/P75 tiers & 24h MPC look-ahead work
  - Clean PVPC indicator selection + €/MWh -> €/kWh unit conversion + DST-safe 24h alignment
  - Daily JSON caching (data/prices_today.json) + graceful offline fallback
  - Standalone CLI mode still prints prices and saves data/electricity_prices.csv
"""

import csv
import json
import os
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np

try:
    import requests
except ImportError:
    requests = None
    import urllib.parse
    import urllib.request

# ==========================================
# CONFIGURATION
# ==========================================

BASE_URL = (
    "https://apidatos.ree.es/es/datos/"
    "mercados/precios-mercados-tiempo-real"
)
ESIOS_CARBON_INDICATOR_ID = "10355"
ESIOS_CARBON_URL = f"https://api.esios.ree.es/indicators/{ESIOS_CARBON_INDICATOR_ID}"

TIMEZONE = ZoneInfo("Europe/Madrid")

# Mainland Spain (Península)
GEO_LIMIT = "peninsular"
GEO_ID = "8741"

# Representative Spanish PVPC curve (€/kWh) used only if offline & no cache exists
FALLBACK_PRICES_24H = [
    0.115, 0.095, 0.082, 0.075, 0.072, 0.080,
    0.130, 0.180, 0.195, 0.148, 0.088, 0.052,
    0.041, 0.035, 0.039, 0.050, 0.092, 0.152,
    0.225, 0.285, 0.305, 0.272, 0.198, 0.142,
]


# ==========================================
# FETCH DATA (FULL 24-HOUR DAY)
# ==========================================

def fetch_electricity_prices(
    target_date: Optional[datetime] = None,
    full_day: bool = True,
    timeout_s: float = 12.0,
) -> Optional[Dict]:
    """
    Fetch hourly electricity prices for Mainland Spain from REE apidatos.
    Defaults to the full day (00:00 to 23:59 Europe/Madrid) so controllers
    and dashboards always have the complete 24-hour price curve.
    """
    now = target_date.astimezone(TIMEZONE) if (target_date and target_date.tzinfo) else (
        target_date.replace(tzinfo=TIMEZONE) if target_date else datetime.now(TIMEZONE)
    )

    start_date = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end_date = now.replace(hour=23, minute=59, second=0, microsecond=0) if full_day else now

    params = {
        "start_date": start_date.strftime("%Y-%m-%dT%H:%M"),
        "end_date": end_date.strftime("%Y-%m-%dT%H:%M"),
        "time_trunc": "hour",
        "geo_trunc": "electric_system",
        "geo_limit": GEO_LIMIT,
        "geo_ids": GEO_ID,
    }

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "CAPUEE-SmartBoiler/1.0",
    }

    try:
        if requests is not None:
            response = requests.get(
                BASE_URL,
                params=params,
                headers=headers,
                timeout=timeout_s,
            )
            response.raise_for_status()
            return response.json()

        query = urllib.parse.urlencode(params)
        req = urllib.request.Request(f"{BASE_URL}?{query}", headers=headers)
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            if 200 <= resp.status < 300:
                return json.loads(resp.read().decode("utf-8"))
        return None

    except Exception as error:
        print(f"[REE API] Request failed (will use cache/fallback): {error}")
        return None


def load_esios_token(env_path: Optional[str] = None) -> str:
    """Read optional ESIOS_TOKEN from environment or local .env file (never hardcode tokens)."""
    token = os.getenv("ESIOS_TOKEN", "").strip()
    if not token:
        path = env_path or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    for raw_line in f:
                        line = raw_line.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        if k.strip() == "ESIOS_TOKEN":
                            token = v.strip().strip('"').strip("'")
                            break
            except Exception:
                pass
    if token.lower() in ("", "your_esios_token_here"):
        return ""
    return token


def fetch_esios_co2_hourly(
    target_date: Optional[datetime] = None,
    token: Optional[str] = None,
    timeout_s: float = 12.0,
) -> Optional[Dict[int, float]]:
    """
    Fetch real-time Spanish grid CO2 intensity from REE ESIOS indicator 10355.
    Converts tCO2/MWh -> gCO2/kWh (x1000) and averages values by Europe/Madrid hour (0..23).
    Returns None gracefully if ESIOS_TOKEN is not configured or the request fails.
    """
    api_token = (token if token is not None else load_esios_token()).strip()
    if not api_token:
        return None

    now = target_date.astimezone(TIMEZONE) if (target_date and target_date.tzinfo) else (
        target_date.replace(tzinfo=TIMEZONE) if target_date else datetime.now(TIMEZONE)
    )
    start_date = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end_date = now.replace(hour=23, minute=59, second=0, microsecond=0)

    params = {
        "start_date": start_date.strftime("%Y-%m-%dT%H:%M"),
        "end_date": end_date.strftime("%Y-%m-%dT%H:%M"),
    }
    headers = {
        "Accept": "application/json; application/vnd.esios-api-v1+json",
        "Content-Type": "application/json",
        "x-api-key": api_token,
    }

    try:
        if requests is not None:
            response = requests.get(
                ESIOS_CARBON_URL,
                params=params,
                headers=headers,
                timeout=timeout_s,
            )
            response.raise_for_status()
            payload = response.json()
        else:
            query = urllib.parse.urlencode(params)
            req = urllib.request.Request(f"{ESIOS_CARBON_URL}?{query}", headers=headers)
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                if not (200 <= resp.status < 300):
                    return None
                payload = json.loads(resp.read().decode("utf-8"))

        values = payload.get("indicator", {}).get("values", [])
        if not values:
            return None

        buckets: Dict[int, List[float]] = {}
        for entry in values:
            geo_id = entry.get("geo_id")
            if geo_id not in (None, 8741, "8741"):
                continue
            raw_val = entry.get("value")
            dt_str = entry.get("datetime")
            if raw_val is None or not dt_str:
                continue
            try:
                dt_local = datetime.fromisoformat(str(dt_str)).astimezone(TIMEZONE)
                val_f = float(raw_val)
            except (ValueError, TypeError):
                continue
            # ESIOS indicator 10355 reports tCO2/MWh (~0.10-0.35); convert to gCO2/kWh
            g_per_kwh = round(val_f * 1000.0, 2) if val_f < 5.0 else round(val_f, 2)
            buckets.setdefault(dt_local.hour, []).append(g_per_kwh)

        if not buckets:
            return None
        return {hr: round(float(np.mean(vals)), 2) for hr, vals in buckets.items()}

    except Exception as error:
        print(f"[ESIOS CO2] Request failed (using tier estimate): {error}")
        return None


# ==========================================
# EXTRACT & NORMALIZE PRICE DATA
# ==========================================

def _to_eur_kwh(raw_val: float, magnitude: str = "", title: str = "") -> float:
    """
    REE apidatos 'precios-mercados-tiempo-real' returns prices in €/MWh even when
    attributes.magnitude is 'price' or empty. Always convert €/MWh -> €/kWh safely.
    """
    unit_hint = f"{magnitude} {title}".lower()
    if "kwh" in unit_hint and abs(raw_val) < 5.0:
        return round(raw_val, 5)
    return round(raw_val / 1000.0, 5)


def extract_prices(data: Optional[Dict]) -> List[Dict]:
    """Extract all indicators from raw REE JSON, adding normalized €/kWh field."""
    if not data:
        return []

    prices: List[Dict] = []
    for indicator in data.get("included", []):
        attributes = indicator.get("attributes", {})
        title = attributes.get("title", "Unknown")
        magnitude = attributes.get("magnitude", "€/MWh")
        values = attributes.get("values", [])

        for entry in values:
            raw_val = float(entry.get("value", 0.0))
            eur_kwh = _to_eur_kwh(raw_val, str(magnitude), str(title))
            prices.append({
                "indicator": title,
                "datetime": entry.get("datetime"),
                "price_eur_mwh": round(raw_val, 2),
                "price_eur_kwh": eur_kwh,
                "price": raw_val,  # Backward compatibility with original CSV columns
                "unit": "€/MWh",
            })
    return prices


def select_hourly_pvpc_24h(data: Optional[Dict]) -> Optional[List[Tuple[str, float]]]:
    """
    Select the PVPC indicator (falling back to Spot market if PVPC missing),
    convert €/MWh -> €/kWh, sort chronologically (DST-safe), and align to 24 hours.
    """
    if not data:
        return None

    included = data.get("included", [])
    chosen = None
    for item in included:
        title = str(item.get("attributes", {}).get("title", "")).upper()
        if "PVPC" in title:
            chosen = item
            break
    if chosen is None and included:
        chosen = included[0]
    if chosen is None:
        return None

    attrs = chosen.get("attributes", {})
    title = str(attrs.get("title", ""))
    magnitude = str(attrs.get("magnitude", "€/MWh"))
    values = attrs.get("values", [])
    if not values:
        return None

    # Sort by parsed timezone-aware timestamp to stay safe across DST transitions
    parsed_entries: List[Tuple[datetime, str, float]] = []
    for entry in values:
        dt_str = str(entry.get("datetime", ""))
        raw_val = float(entry.get("value", 0.0))
        eur_kwh = _to_eur_kwh(raw_val, magnitude, title)
        try:
            dt_obj = datetime.fromisoformat(dt_str)
        except ValueError:
            continue
        parsed_entries.append((dt_obj, dt_str, eur_kwh))

    if len(parsed_entries) < 20:
        return None

    parsed_entries.sort(key=lambda x: x[0])

    # Map cleanly into 24 hour buckets (0..23) handling 23h/25h DST days safely
    by_hour: Dict[int, Tuple[str, float]] = {}
    for dt_obj, dt_str, eur_kwh in parsed_entries:
        by_hour[dt_obj.hour] = (dt_str, eur_kwh)

    aligned: List[Tuple[str, float]] = []
    last_known = (parsed_entries[0][1], parsed_entries[0][2])
    for h in range(24):
        if h in by_hour:
            last_known = by_hour[h]
        aligned.append(last_known)
    return aligned


def _classify_tiers(prices: List[float]) -> Tuple[List[str], float, float]:
    p25 = float(np.percentile(prices, 25))
    p75 = float(np.percentile(prices, 75))
    tiers = [
        "CHEAP" if p <= p25 else ("PEAK" if p >= p75 else "NORMAL")
        for p in prices
    ]
    return tiers, p25, p75


# ==========================================
# SHARED PROJECT CONTRACT (JSON CACHE + 24H VECTOR)
# ==========================================

def fetch_or_load_daily_prices(
    cache_path: str = "data/prices_today.json",
    target_date: Optional[datetime] = None,
    force_refresh: bool = False,
) -> Dict:
    """
    Return the standardized 24-hour market price payload used by main_loop.py,
    controller_v1.py, EdgeAIEngine, and smart_boiler_dashboard.py.
    """
    day = target_date.astimezone(TIMEZONE) if (target_date and target_date.tzinfo) else (
        target_date.replace(tzinfo=TIMEZONE) if target_date else datetime.now(TIMEZONE)
    )
    day_str = day.strftime("%Y-%m-%d")

    # 1. Reuse today's cached file if already fetched (avoids unnecessary API hits or 5s offline stalls)
    cached_any: Optional[Dict] = None
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                cached_any = json.load(f)
            # Auto-repair any older cache that stored €/MWh values (> 5.0) as €/kWh
            if cached_any.get("p75_eur_kwh", 0.0) > 5.0:
                cached_any["p25_eur_kwh"] = round(float(cached_any["p25_eur_kwh"]) / 1000.0, 5)
                cached_any["p75_eur_kwh"] = round(float(cached_any["p75_eur_kwh"]) / 1000.0, 5)
                for h_row in cached_any.get("hours", []):
                    h_row["price_eur_kwh"] = round(float(h_row["price_eur_kwh"]) / 1000.0, 5)
                with open(cache_path, "w", encoding="utf-8") as f:
                    json.dump(cached_any, f, indent=2)
            same_day = cached_any.get("date") == day_str and len(cached_any.get("hours", [])) == 24
            if (not force_refresh) and same_day:
                if cached_any.get("source") == "REE_APIDATOS_PVPC":
                    return cached_any
                # If offline fallback was written recently (<10 min), reuse it without stalling dashboard
                fetched_at = cached_any.get("fetched_at")
                if fetched_at:
                    age_s = (datetime.now(TIMEZONE) - datetime.fromisoformat(fetched_at)).total_seconds()
                    if age_s < 600:
                        return cached_any
        except Exception:
            cached_any = None

    # 2. Fetch live 24-hour Mainland Spain PVPC prices from REE apidatos
    raw_json = fetch_electricity_prices(target_date=day, full_day=True)
    parsed = select_hourly_pvpc_24h(raw_json) if raw_json else None

    if parsed is not None:
        source = "REE_APIDATOS_PVPC"
        hour_isos = [p[0] for p in parsed]
        prices = [p[1] for p in parsed]
    elif cached_any is not None and len(cached_any.get("hours", [])) == 24:
        # Offline fallback: prefer last real cached REE curve and stamp retry cooldown
        cached_any["fetched_at"] = datetime.now(TIMEZONE).isoformat()
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(cached_any, f, indent=2)
        return cached_any
    else:
        source = "FALLBACK_SPANISH_PVPC"
        base_dt = day.replace(hour=0, minute=0, second=0, microsecond=0)
        hour_isos = [(base_dt + timedelta(hours=h)).isoformat() for h in range(24)]
        prices = list(FALLBACK_PRICES_24H)

    tiers, p25, p75 = _classify_tiers(prices)
    co2_by_hour = fetch_esios_co2_hourly(target_date=day)
    co2_source = "REE_ESIOS_10355" if co2_by_hour else "PRICE_TIER_ESTIMATE"

    hours_list = []
    last_co2 = None
    if co2_by_hour:
        first_hr = sorted(co2_by_hour.keys())[0]
        last_co2 = co2_by_hour[first_hr]

    for h in range(24):
        if co2_by_hour and h in co2_by_hour:
            co2_val = co2_by_hour[h]
            last_co2 = co2_val
        elif last_co2 is not None:
            co2_val = last_co2
        else:
            co2_val = 90.0 if tiers[h] == "CHEAP" else (210.0 if tiers[h] == "PEAK" else 145.0)
        hours_list.append({
            "hour": h,
            "hour_iso": hour_isos[h],
            "price_eur_kwh": prices[h],
            "co2_g_kwh": co2_val,
            "price_tier": tiers[h],
        })

    result = {
        "date": day_str,
        "fetched_at": datetime.now(TIMEZONE).isoformat(),
        "timezone": "Europe/Madrid",
        "geo_limit": GEO_LIMIT,
        "geo_id": GEO_ID,
        "source": source,
        "co2_source": co2_source,
        "p25_eur_kwh": round(p25, 5),
        "p75_eur_kwh": round(p75, 5),
        "hours": hours_list,
    }

    parent = os.path.dirname(os.path.abspath(cache_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(cache_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)

    return result


def get_24h_price_vector(prices_payload: Dict, start_hour: int) -> np.ndarray:
    """Return a 24-hour rolling price vector (€/kWh) starting at `start_hour`."""
    all_24 = [float(h["price_eur_kwh"]) for h in prices_payload["hours"]]
    return np.array([all_24[(start_hour + i) % 24] for i in range(24)], dtype=float)


def get_24h_co2_vector(prices_payload: Dict, start_hour: int) -> np.ndarray:
    """Return a 24-hour rolling CO2 intensity vector (gCO2/kWh) starting at `start_hour`."""
    all_24 = [float(h.get("co2_g_kwh", 145.0)) for h in prices_payload["hours"]]
    return np.array([all_24[(start_hour + i) % 24] for i in range(24)], dtype=float)


# ==========================================
# DISPLAY AND SAVE RESULTS (CLI)
# ==========================================

def display_prices(prices: List[Dict]) -> None:
    if not prices:
        print("No price data available.")
        return

    print("\nREAL-TIME ELECTRICITY PRICES (MAINLAND SPAIN)")
    print("=" * 82)
    for item in prices:
        print(
            f"{item['datetime']} | {item['indicator']} | "
            f"€{item['price_eur_kwh']:.4f}/kWh ({item['price_eur_mwh']:.2f} {item['unit']})"
        )
    print("=" * 82)

    latest: Dict[str, Tuple[datetime, Dict]] = {}
    for item in prices:
        key = item["indicator"]
        try:
            dt_obj = datetime.fromisoformat(str(item["datetime"]))
        except ValueError:
            continue
        if key not in latest or dt_obj > latest[key][0]:
            latest[key] = (dt_obj, item)

    print("\nLATEST AVAILABLE PRICES")
    for indicator, (_, item) in latest.items():
        print(
            f"  {indicator}: €{item['price_eur_kwh']:.4f}/kWh "
            f"({item['price_eur_mwh']:.2f} {item['unit']}) at {item['datetime']}"
        )


def save_to_csv(prices: List[Dict], filename: str = "data/electricity_prices.csv") -> None:
    if not prices:
        return

    parent = os.path.dirname(os.path.abspath(filename))
    if parent:
        os.makedirs(parent, exist_ok=True)

    with open(filename, "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(
            file,
            fieldnames=["indicator", "datetime", "price_eur_kwh", "price_eur_mwh", "unit"],
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(prices)

    print(f"\nData saved to {filename}")


# ==========================================
# MAIN
# ==========================================

if __name__ == "__main__":
    raw = fetch_electricity_prices(full_day=True)
    if raw:
        extracted = extract_prices(raw)
        display_prices(extracted)
        save_to_csv(extracted)

    daily = fetch_or_load_daily_prices(cache_path="data/prices_today.json")
    print(f"\nCached 24h PVPC schedule ({daily['source']}) for {daily['date']}:")
    print(f"  P25 (CHEAP <=): €{daily['p25_eur_kwh']:.4f}/kWh | P75 (PEAK >=): €{daily['p75_eur_kwh']:.4f}/kWh")
    for row in daily["hours"]:
        print(f"  {row['hour']:02d}:00  €{row['price_eur_kwh']:.4f}/kWh  [{row['price_tier']}]")
