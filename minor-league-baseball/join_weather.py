#!/usr/bin/env python3
"""
Join weather-at-first-pitch to milb_games_2025.csv.

Approach:
1. Read the games CSV produced by fetch_milb_games.py.
2. For each unique venue_id, fetch lat/lon/timezone from MLB Stats API.
3. For each venue, fetch the full season's hourly weather (one Open-Meteo
   call covers all games there — ~90 total API calls, not 6,500).
4. Convert each game's UTC first-pitch time into the venue's local hour,
   look up the matching hourly weather row, and write it alongside.

Output: milb_games_2025_with_weather.csv

Weather source: Open-Meteo Historical Weather API (archive-api.open-meteo.com),
ERA5 reanalysis. Free, no API key, reliable for anything past ~5 days ago.
"""
import csv
import json
import time
import urllib.request
import urllib.error
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

GAMES_CSV = "outputs/milb_games_2025.csv"
OUT_CSV   = "outputs/milb_games_2025_with_weather.csv"

# Window to fetch (should cover the entire MiLB regular season).
SEASON_START = "2025-03-20"
SEASON_END   = "2025-09-25"

MLB_VENUE   = "https://statsapi.mlb.com/api/v1/venues/{vid}?hydrate=location,timezone"
OPEN_METEO  = "https://archive-api.open-meteo.com/v1/archive"
WEATHER_VARS = ("temperature_2m,precipitation,wind_speed_10m,wind_direction_10m,"
                "relative_humidity_2m,cloud_cover")

UA = "milb-attendance-research/1.0"


def fetch_json(url, retries=3):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=45) as r:
                return json.loads(r.read().decode())
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            if attempt == retries - 1:
                raise RuntimeError(f"failed after {retries} attempts: {url}: {e}") from e
            time.sleep(2 ** attempt)


def load_games(path):
    with open(path) as f:
        return list(csv.DictReader(f))


def unique_venue_ids(games):
    return sorted({int(g["venue_id"]) for g in games if g.get("venue_id")})


def fetch_venue_meta(venue_ids):
    """Returns {venue_id: {name, lat, lon, tz}}."""
    meta = {}
    for vid in venue_ids:
        d = fetch_json(MLB_VENUE.format(vid=vid))
        v = d["venues"][0]
        loc = v.get("location") or {}
        coords = loc.get("defaultCoordinates") or {}
        tz_id = (v.get("timeZone") or {}).get("id") or "America/New_York"
        meta[vid] = {
            "name": v.get("name", f"venue_{vid}"),
            "lat":  coords.get("latitude"),
            "lon":  coords.get("longitude"),
            "tz":   tz_id,
        }
        lat, lon = meta[vid]["lat"], meta[vid]["lon"]
        print(f"  venue {vid:>4}  {meta[vid]['name']:38}  "
              f"{lat if lat is not None else '???':>8}, "
              f"{lon if lon is not None else '???':>9}  {tz_id}")
        time.sleep(0.25)
    return meta


def fetch_hourly_weather(lat, lon, tz_id, start, end):
    """One call per venue. Returns {(date_str, hour_int): row_dict}."""
    url = (f"{OPEN_METEO}?latitude={lat}&longitude={lon}"
           f"&start_date={start}&end_date={end}"
           f"&hourly={WEATHER_VARS}"
           f"&temperature_unit=fahrenheit"
           f"&wind_speed_unit=mph"
           f"&precipitation_unit=inch"
           f"&timezone={urllib.parse.quote(tz_id, safe='')}")
    d = fetch_json(url)
    h = d.get("hourly") or {}
    out = {}
    for i, ts in enumerate(h.get("time", [])):
        # ts format: "2025-07-15T19:00"
        date_str, hhmm = ts.split("T")
        hr = int(hhmm[:2])
        out[(date_str, hr)] = {
            "temp_f":       h["temperature_2m"][i],
            "precip_in":    h["precipitation"][i],
            "wind_mph":     h["wind_speed_10m"][i],
            "wind_dir_deg": h["wind_direction_10m"][i],
            "humidity_pct": h["relative_humidity_2m"][i],
            "cloud_pct":    h["cloud_cover"][i],
        }
    return out


def local_hour(game_utc_iso, tz_id):
    """Convert UTC ISO-8601 to local (date_str, hour_int) at venue."""
    if not game_utc_iso:
        return None, None
    # Normalize trailing 'Z' for fromisoformat
    s = game_utc_iso.replace("Z", "+00:00")
    try:
        utc_dt = datetime.fromisoformat(s)
    except ValueError:
        return None, None
    local = utc_dt.astimezone(ZoneInfo(tz_id))
    return local.strftime("%Y-%m-%d"), local.hour


def main():
    import urllib.parse  # noqa: F401 (imported above lazily to keep top clean)

    games = load_games(GAMES_CSV)
    print(f"Loaded {len(games):,} games from {GAMES_CSV}")

    vids = unique_venue_ids(games)
    print(f"\nFetching metadata for {len(vids)} unique venues...")
    venue_meta = fetch_venue_meta(vids)

    print(f"\nFetching hourly weather for each venue "
          f"({SEASON_START} → {SEASON_END})...")
    weather_by_venue = {}
    for i, vid in enumerate(vids, 1):
        m = venue_meta[vid]
        if m["lat"] is None or m["lon"] is None:
            print(f"  [{i:>3}/{len(vids)}] SKIP {m['name']} (no coords)")
            weather_by_venue[vid] = {}
            continue
        try:
            wx = fetch_hourly_weather(m["lat"], m["lon"], m["tz"],
                                       SEASON_START, SEASON_END)
            weather_by_venue[vid] = wx
            print(f"  [{i:>3}/{len(vids)}] {m['name']:38} {len(wx):>5} hourly records")
        except RuntimeError as e:
            print(f"  [{i:>3}/{len(vids)}] FAIL {m['name']}: {e}")
            weather_by_venue[vid] = {}
        time.sleep(0.25)

    # Join and write
    print(f"\nJoining weather to games → {OUT_CSV}")
    base_fields = list(games[0].keys())
    extra = ["first_pitch_local_date", "first_pitch_local_hour",
             "temp_f", "precip_in", "wind_mph", "wind_dir_deg",
             "humidity_pct", "cloud_pct"]

    n_matched = 0
    with open(OUT_CSV, "w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=base_fields + extra)
        wr.writeheader()
        for g in games:
            vid = int(g["venue_id"]) if g.get("venue_id") else None
            m = venue_meta.get(vid, {})
            tz_id = m.get("tz", "America/New_York")
            d_local, h_local = local_hour(g.get("game_datetime_utc", ""), tz_id)
            row = dict(g)
            row["first_pitch_local_date"] = d_local or ""
            row["first_pitch_local_hour"] = h_local if h_local is not None else ""
            wx = weather_by_venue.get(vid, {}).get((d_local, h_local)) if d_local else None
            for k in ("temp_f", "precip_in", "wind_mph", "wind_dir_deg",
                      "humidity_pct", "cloud_pct"):
                row[k] = wx[k] if wx else ""
            if wx:
                n_matched += 1
            wr.writerow(row)

    print(f"\nMatched weather on {n_matched:,} of {len(games):,} games "
          f"({n_matched/len(games)*100:.1f}%)")


if __name__ == "__main__":
    import urllib.parse  # needed inside main; also imported here for top-level use
    main()
