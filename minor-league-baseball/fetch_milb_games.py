#!/usr/bin/env python3
"""
Fetch per-game attendance for all full-season affiliated baseball in 2025.
Covers MLB (sportId 1), AAA (11), AA (12), High-A (13), Single-A (14).

Uses the public MLB Stats API — no key required, informal rate limit.
Each API call fetches one month's schedule for one level, hydrated with
gameInfo (for attendance) and venue.

Output: /mnt/user-data/outputs/baseball_games_2025.csv
"""
import csv
import json
import os
import sys
import time
import urllib.request
import urllib.error
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv, dotenv_values

env_path = Path.cwd().parent / ".env"
# Loads .env from your current working directory (or specify an explicit path)
load_dotenv(dotenv_path="/Users/rmaxwell/Documents/personal/mini-projects/.env", override=True)

DATA_DIR = Path(os.environ['MINOR_LEAGUE_BASEBALL']).expanduser()

LEVELS = {
    1:  "MLB",
    11: "AAA",
    12: "AA",
    13: "A+",    # High-A
    14: "A",     # Single-A
}

# MiLB 2025 ran March 28 → September 21 (regular season). Buffer both ends.
START = date(2025, 3, 20)
END   = date(2025, 9, 25)

BASE = "https://statsapi.mlb.com/api/v1/schedule"


def fetch_range(sport_id: int, start: date, end: date) -> dict:
    """Fetch schedule for one sport over a date range. Retries on failure."""
    url = (
        f"{BASE}?sportId={sport_id}"
        f"&startDate={start.isoformat()}"
        f"&endDate={end.isoformat()}"
        f"&hydrate=gameInfo,venue,team"
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=45) as r:
                return json.loads(r.read().decode())
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            if attempt == 2:
                raise RuntimeError(f"failed after 3 attempts: {url}: {e}") from e
            time.sleep(2 ** attempt)


def month_chunks(start: date, end: date, days: int = 30):
    """Yield (chunk_start, chunk_end) windows covering [start, end]."""
    cur = start
    while cur <= end:
        chunk_end = min(cur + timedelta(days=days - 1), end)
        yield cur, chunk_end
        cur = chunk_end + timedelta(days=1)


def extract_games(payload: dict, level_name: str) -> list[dict]:
    """Walk one schedule payload and return one row per game."""
    rows = []
    for d in payload.get("dates", []):
        for g in d.get("games", []):
            # Regular season only. gameType values: R=regular, E=exhibition,
            # S=spring, A=all-star, D/L/W/F=playoffs.
            if g.get("gameType") != "R":
                continue
            status = g.get("status", {}).get("detailedState", "")
            if status in ("Cancelled", "Postponed"):
                continue

            # Attendance lives under gameInfo when hydrated.
            gi = g.get("gameInfo") or {}
            att = gi.get("attendance")

            # Scores (missing for in-progress games — none expected for 2025 now)
            home = g["teams"]["home"]
            away = g["teams"]["away"]

            dt_str = g.get("officialDate") or d["date"]
            try:
                dow = datetime.fromisoformat(dt_str).strftime("%A")
            except ValueError:
                dow = ""

            venue = g.get("venue") or {}
            rows.append({
                "game_pk":        g["gamePk"],
                "level":          level_name,
                "date":           dt_str,
                "day_of_week":    dow,
                "game_number":    g.get("gameNumber", 1),
                "doubleheader":   g.get("doubleHeader", "N"),
                "status":         status,
                "game_datetime_utc": g.get("gameDate", ""),  # ISO-8601 Z
                "home_team_id":   home["team"]["id"],
                "home_team":      home["team"]["name"],
                "away_team_id":   away["team"]["id"],
                "away_team":      away["team"]["name"],
                "venue_id":       venue.get("id"),
                "venue":          venue.get("name", ""),
                "day_night":      g.get("dayNight", ""),
                "attendance":     att,
                "home_score":     home.get("score"),
                "away_score":     away.get("score"),
            })
    return rows


def main():
    all_rows = []
    for sport_id, level_name in LEVELS.items():
        print(f"=== {level_name}  (sportId {sport_id}) ===", flush=True)
        for cs, ce in month_chunks(START, END):
            payload = fetch_range(sport_id, cs, ce)
            rows = extract_games(payload, level_name)
            all_rows.extend(rows)
            print(f"  {cs} → {ce}: {len(rows):>4} regular-season games", flush=True)
            time.sleep(0.4)  # polite pacing

    # Dedupe on (game_pk, game_number) just in case
    seen, unique = set(), []
    for r in all_rows:
        key = (r["game_pk"], r["game_number"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(r)

    os.makedirs(DATA_DIR / "outputs", exist_ok=True)
    out = DATA_DIR / "outputs" / "milb_games_2025.csv"
    fields = ["game_pk", "level", "date", "day_of_week", "game_number",
              "doubleheader", "status", "game_datetime_utc",
              "home_team_id", "home_team", "away_team_id", "away_team",
              "venue_id", "venue", "day_night",
              "attendance", "home_score", "away_score"]
    with open(out, "w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=fields)
        wr.writeheader()
        wr.writerows(unique)

    print()
    print(f"Wrote {len(unique):,} games to {out}")

    by_level = Counter(r["level"] for r in unique)
    with_att = Counter(r["level"] for r in unique
                       if r["attendance"] not in (None, 0, ""))
    print("Games per level:")
    for lvl in ["MLB", "AAA", "AA", "A+", "A"]:
        g = by_level.get(lvl, 0)
        a = with_att.get(lvl, 0)
        pct = (a / g * 100) if g else 0
        print(f"  {lvl:3}  {g:>5} games   {a:>5} with attendance   ({pct:5.1f}%)")


if __name__ == "__main__":
    main()
