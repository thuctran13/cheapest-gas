#!/usr/bin/env python3
"""Fetch Ontario corridor gas prices from Cardog and write ontario.json.

Runs server-side only (GitHub Actions). The API key comes from the
CARDOG_API_KEY environment variable / GitHub secret — never hardcode it,
and never put it in index.html (the page is public).

Three search centres cover the Montréal→Toronto corridor towns:
  1. Cornwall / Brockville
  2. Kingston / Belleville / Cobourg
  3. Oshawa / Toronto
Each call costs 1 Cardog credit, so one run = 3 credits.

Output shape (read by index.html loadOntario()):
  {"updatedAt": ISO, "source": "...",
   "cities": {slug: {"city": name, "stations": [
       {"n": name, "b": brand, "a": address, "lat": .., "lng": ..,
        "r": regular, "p": premium, "d": diesel, "u": postedAt ISO}]}}}
Prices are Canadian cents per litre; missing grades are null.

On any error the existing ontario.json is left untouched.
"""
import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API_URL = "https://api.cardog.app/v2/fuel/stations"
OUT = Path(__file__).resolve().parent / "ontario.json"

# slug -> (display name, lat, lng); stations are assigned to the nearest one.
CITIES = {
    "toronto": ("Toronto", 43.6532, -79.3832),
    "cornwall": ("Cornwall", 45.0213, -74.7303),
    "brockville": ("Brockville", 44.5895, -75.6843),
    "kingston": ("Kingston", 44.2312, -76.4860),
    "belleville": ("Belleville", 44.1628, -77.3832),
    "cobourg": ("Cobourg", 43.9597, -78.1650),
    "oshawa": ("Oshawa", 43.8971, -78.8658),
}

# (label, lat, lng, radius_km). FETCH_CENTRES env selects which run:
#   "toronto" (default) = 1 call, Oshawa/Toronto only — test phase
#   "all"               = 3 calls, full Montréal→Toronto corridor
ALL_CENTRES = {
    "cornwall": ("Cornwall/Brockville", 44.90, -75.19, 75),
    "belleville": ("Kingston/Belleville/Cobourg", 44.16, -77.38, 100),
    "toronto": ("Oshawa/Toronto", 43.85, -79.02, 60),
}


def selected_centres():
    choice = os.environ.get("FETCH_CENTRES", "toronto").strip().lower()
    if choice == "all":
        return list(ALL_CENTRES.values())
    return [ALL_CENTRES.get(choice, ALL_CENTRES["toronto"])]

FUEL_KEYS = {"regular": "r", "premium": "p", "diesel": "d"}


def hav_km(lat1, lng1, lat2, lng2):
    r = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlng = math.radians(lng2 - lng1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2))
         * math.sin(dlng / 2) ** 2)
    return 2 * r * math.asin(math.sqrt(a))


def fetch_centre(api_key, lat, lng, radius_km):
    params = urllib.parse.urlencode({
        "lat": lat, "lng": lng, "radius_km": radius_km,
        "limit": 100, "sort": "price", "fuel": "premium",
    })
    req = urllib.request.Request(
        f"{API_URL}?{params}",
        headers={
            "x-api-key": api_key,
            "Cardog-Version": "2026-10-26",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    # Docs examples wrap the body in "response"; tolerate both shapes.
    if isinstance(payload, dict) and isinstance(payload.get("response"), dict):
        payload = payload["response"]
    stations = payload.get("stations") if isinstance(payload, dict) else None
    if not isinstance(stations, list):
        raise ValueError(f"unexpected Cardog response shape: {str(payload)[:200]}")
    return stations


def map_station(raw):
    """Cardog station -> app station dict, or None if unusable."""
    loc = raw.get("location") or {}
    lat, lng = loc.get("latitude"), loc.get("longitude")
    if not isinstance(lat, (int, float)) or not isinstance(lng, (int, float)):
        return None
    prices = {"r": None, "p": None, "d": None}
    posted = {}
    for entry in raw.get("prices") or []:
        key = FUEL_KEYS.get(entry.get("fuel"))
        cents = entry.get("centsPerLitre")
        if key is None or not isinstance(cents, (int, float)) or cents <= 0:
            continue
        # Prefer the card (credit) price; keep cash only if no card price.
        if prices[key] is None or entry.get("payment") == "credit":
            if prices[key] is None or posted.get(key + "_payment") != "credit":
                prices[key] = cents
                posted[key] = entry.get("postedAt")
                posted[key + "_payment"] = entry.get("payment")
    # Drop implausible prices instead of letting one bad community report
    # top the cheapest list (e.g. Toronto Premium 147.9, only 1c over
    # Regular, seen 2026-12-11). Premium normally runs well above Regular;
    # a spread under 8c almost certainly means a mis-reported grade.
    for key in prices:
        if prices[key] is not None and not 80 <= prices[key] <= 300:
            prices[key] = None
    if (prices["r"] is not None and prices["p"] is not None
            and prices["p"] < prices["r"] + 8):
        prices["p"] = None
    if all(v is None for v in prices.values()):
        return None
    addr = raw.get("address") or {}
    street = (addr.get("street") or "").strip()
    city = (addr.get("city") or "").strip()
    address = ", ".join(part for part in (street, city) if part)
    brand = (raw.get("brand") or raw.get("name") or "Gas station").strip()
    name = (raw.get("name") or brand).strip()
    latest = max((posted[k] for k in ("r", "p", "d") if posted.get(k)),
                 default=None)
    return {
        "n": name, "b": brand, "a": address,
        "lat": lat, "lng": lng,
        "r": prices["r"], "p": prices["p"], "d": prices["d"],
        "u": latest,
    }


def preserved_stations(centres):
    """Existing stations outside every fetched centre's radius.

    A partial run (default: Oshawa/Toronto only, 1 credit) must not wipe
    the Montréal→Toronto corridor data fetched earlier; only the area
    actually re-fetched is replaced.
    """
    try:
        existing = json.loads(OUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    kept = []
    for city in (existing.get("cities") or {}).values():
        for station in city.get("stations") or []:
            lat, lng = station.get("lat"), station.get("lng")
            if not isinstance(lat, (int, float)) or not isinstance(lng, (int, float)):
                continue
            if all(hav_km(lat, lng, c_lat, c_lng) > radius
                   for _, c_lat, c_lng, radius in centres):
                kept.append(station)
    return kept


def main():
    api_key = os.environ.get("CARDOG_API_KEY", "").strip()
    if not api_key:
        print("CARDOG_API_KEY is not set; leaving ontario.json untouched.",
              file=sys.stderr)
        return 1

    centres = selected_centres()
    seen = {}
    try:
        for label, lat, lng, radius in centres:
            raw_stations = fetch_centre(api_key, lat, lng, radius)
            print(f"{label}: {len(raw_stations)} stations returned")
            for raw in raw_stations:
                mapped = map_station(raw)
                if mapped is None:
                    continue
                dedupe_key = (raw.get("id") or raw.get("ref")
                              or f"{mapped['lat']:.5f},{mapped['lng']:.5f}")
                seen.setdefault(dedupe_key, mapped)
    except (urllib.error.URLError, ValueError, TimeoutError) as exc:
        print(f"Fetch failed ({exc}); leaving ontario.json untouched.",
              file=sys.stderr)
        return 1

    if not seen:
        print("No usable stations returned; leaving ontario.json untouched.",
              file=sys.stderr)
        return 1

    kept = preserved_stations(centres)
    if kept:
        print(f"Preserving {len(kept)} stations outside the fetched area")

    cities = {slug: {"city": name, "stations": []}
              for slug, (name, _, _) in CITIES.items()}
    for station in list(seen.values()) + kept:
        slug = min(CITIES,
                   key=lambda s: hav_km(station["lat"], station["lng"],
                                        CITIES[s][1], CITIES[s][2]))
        cities[slug]["stations"].append(station)
    for city in cities.values():
        city["stations"].sort(
            key=lambda s: (s["p"] is None, s["p"] if s["p"] is not None else 0))

    payload = {
        "updatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "source": "Cardog (community-reported prices, refreshed daily; "
                  "each price at most 7 days old)",
        "cities": cities,
    }
    tmp = OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    tmp.replace(OUT)
    counts = ", ".join(f"{slug}={len(c['stations'])}"
                       for slug, c in cities.items())
    print(f"Wrote {OUT.name}: {len(seen) + len(kept)} stations ({counts})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
