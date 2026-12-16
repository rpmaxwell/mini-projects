#!/usr/bin/env python3
"""
Build an interactive W-L × attendance trajectory visualization for one level
of affiliated baseball (MLB, AAA, AA, A+, or A). Produces a self-contained
HTML file (no CDN dependencies).

Run examples:
  # Default: MLB, raw running mean of home attendance
  python build_trajectory_viz.py

  # Different level
  python build_trajectory_viz.py --level AAA

  # Percent of stadium capacity instead of raw attendance
  python build_trajectory_viz.py --metric pct_cap

  # Residuals from a day-of-week + weather regression
  # (if weather columns are present; falls back to DOW-only otherwise)
  python build_trajectory_viz.py --metric residual --games-csv outputs/baseball_games_2025_with_weather.csv

  # Combine
  python build_trajectory_viz.py --level AA --metric pct_cap

Inputs:
  --games-csv:  per-game CSV with at minimum columns
      date, home_team, away_team, home_score, away_score, attendance, level
      Optional columns for residual mode: day_of_week, day_night,
      temp_f, precip_in, wind_mph, is_opening_day
  --market-csv: team metadata CSV with at minimum team, level, capacity_2025
                (defaults to baseball_market_attendance_2025.csv)

Output:
  --out: HTML path (default: ./mlb_attendance_wl_trajectory.html)

Color scale: diverging blue → white → red, normalized to the 5th-95th percentile
of the chosen metric across all teams and all dates (so outliers don't compress
the palette). For `residual`, the scale is centered on 0 and uses symmetric
blue-to-red bounds based on the 5th/95th percentile of absolute values.
"""
import argparse
import json
from datetime import datetime, date
from pathlib import Path
import pandas as pd
import numpy as np


# -----------------------------------------------------------------------------
# Team abbreviations for labels. Add/edit freely.
# -----------------------------------------------------------------------------
TEAM_ABBR = {
    # MLB
    'Arizona Diamondbacks': 'ARI', 'Athletics': 'ATH', 'Atlanta Braves': 'ATL',
    'Baltimore Orioles': 'BAL', 'Boston Red Sox': 'BOS', 'Chicago Cubs': 'CHC',
    'Chicago White Sox': 'CHW', 'Cincinnati Reds': 'CIN', 'Cleveland Guardians': 'CLE',
    'Colorado Rockies': 'COL', 'Detroit Tigers': 'DET', 'Houston Astros': 'HOU',
    'Kansas City Royals': 'KC', 'Los Angeles Angels': 'LAA', 'Los Angeles Dodgers': 'LAD',
    'Miami Marlins': 'MIA', 'Milwaukee Brewers': 'MIL', 'Minnesota Twins': 'MIN',
    'New York Mets': 'NYM', 'New York Yankees': 'NYY', 'Philadelphia Phillies': 'PHI',
    'Pittsburgh Pirates': 'PIT', 'San Diego Padres': 'SD', 'San Francisco Giants': 'SF',
    'Seattle Mariners': 'SEA', 'St. Louis Cardinals': 'STL', 'Tampa Bay Rays': 'TB',
    'Texas Rangers': 'TEX', 'Toronto Blue Jays': 'TOR', 'Washington Nationals': 'WSH',
    # MiLB teams fall back to first-letter-of-each-word slug, done below.
}


def default_abbr(team_name: str) -> str:
    """Fallback abbreviation for teams without an explicit entry."""
    if team_name in TEAM_ABBR:
        return TEAM_ABBR[team_name]
    # Use first letter of each word, up to 4 chars
    return ''.join(w[0] for w in team_name.split() if w and w[0].isalpha())[:4].upper()


# -----------------------------------------------------------------------------
# Metric computation
# -----------------------------------------------------------------------------
def _ols_residuals(X: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Return residuals of y ~ X (with intercept prepended)."""
    X1 = np.hstack([np.ones((len(y), 1)), X])
    beta, *_ = np.linalg.lstsq(X1, y, rcond=None)
    return y - X1 @ beta


def compute_home_metric(games: pd.DataFrame, metric: str, capacity_lookup: dict) -> pd.DataFrame:
    """
    Return `games` with a new column `home_metric` that is the thing used for
    the running mean / color encoding.

    - raw:        attendance itself (color = running mean of attendance)
    - pct_cap:    attendance / stadium capacity (0..1+)
    - residual:   residual of attendance ~ day_of_week (+ weather if available)
                  The residual is centered on 0; positive = team drew more than
                  predicted on that date, negative = drew less.

    Only rows that are home games get a metric value; away rows get NaN.
    """
    g = games.copy()
    is_home = g['home_team'].notna()  # always True in a per-game CSV

    if metric == 'raw':
        g['home_metric'] = g['attendance']

    elif metric == 'pct_cap':
        cap = g['home_team'].map(capacity_lookup).astype(float)
        with np.errstate(divide='ignore', invalid='ignore'):
            g['home_metric'] = g['attendance'] / cap
        # Clip any pathological values (should be 0..~1.2)
        g['home_metric'] = g['home_metric'].clip(lower=0, upper=2)

    elif metric == 'residual':
        # Fit a per-team regression of attendance on the available predictors,
        # then take residuals. Baseline predictors: day-of-week dummies plus
        # day/night. If the games CSV also has is_opening_day, temp_f,
        # precip_in, or wind_mph (from join_weather.py), those get folded in
        # automatically.
        g = g.reset_index(drop=True)  # positional indices throughout
        n = len(g)

        if 'day_of_week' in g.columns:
            dow = pd.get_dummies(g['day_of_week'], drop_first=True).astype(float)
        else:
            dow = pd.DataFrame(index=g.index)

        if 'day_night' in g.columns:
            night = pd.DataFrame({'is_night': (g['day_night'].fillna('night') == 'night').astype(float)})
        else:
            night = pd.DataFrame(index=g.index)

        extras_cols = [c for c in ['is_opening_day', 'temp_f', 'precip_in', 'wind_mph'] if c in g.columns]
        if extras_cols:
            extras = g[extras_cols].astype(float)
            extras = extras.fillna(extras.mean())
        else:
            extras = pd.DataFrame(index=g.index)

        X_all = pd.concat([dow, night, extras], axis=1).astype(float).values
        y_all = g['attendance'].astype(float).values
        resids = np.full(n, np.nan)

        # Fit one regression per team so each team's residuals are around its own
        # baseline. (If you want a single global fit instead, replace this loop
        # with: resids[:] = _ols_residuals(X_all, y_all).)
        for team, pos in g.groupby('home_team').indices.items():
            if len(pos) < 10 or X_all.shape[1] == 0:
                resids[pos] = y_all[pos] - y_all[pos].mean()
                continue
            Xi = X_all[pos]
            keep = Xi.var(axis=0) > 1e-12
            Xi = Xi[:, keep]
            yi = y_all[pos]
            try:
                resids[pos] = _ols_residuals(Xi, yi) if Xi.shape[1] > 0 else yi - yi.mean()
            except np.linalg.LinAlgError:
                resids[pos] = yi - yi.mean()

        g['home_metric'] = resids

    else:
        raise ValueError(f"unknown metric: {metric}")

    # Only home games carry a metric (away games get NaN so they don't update the running mean)
    g.loc[g.get('is_home_row', True) == False, 'home_metric'] = np.nan
    return g


# -----------------------------------------------------------------------------
# Per-team timeline
# -----------------------------------------------------------------------------
def build_team_timeline(team: str, games: pd.DataFrame) -> pd.DataFrame:
    """For one team, return a per-game chronological frame with cumulative
    win-loss differential and the running mean of `home_metric` (updated only
    on home games)."""
    tg = games[(games['home_team'] == team) | (games['away_team'] == team)].copy()
    tg = tg.sort_values(['date', 'game_number'] if 'game_number' in tg.columns else ['date']).reset_index(drop=True)

    tg['is_home_row']  = (tg['home_team'] == team).astype(int)
    tg['team_score']   = np.where(tg['is_home_row'] == 1, tg['home_score'], tg['away_score'])
    tg['opp_score']    = np.where(tg['is_home_row'] == 1, tg['away_score'], tg['home_score'])
    tg['win']          = (tg['team_score'] > tg['opp_score']).astype(int)
    tg['loss']         = (tg['team_score'] < tg['opp_score']).astype(int)
    tg['wl_diff']      = tg['win'].cumsum() - tg['loss'].cumsum()

    # Running home metric — expanding mean of the metric on home-game rows,
    # then forward-filled across subsequent away-game dates.
    home_metric_this_team = tg.where(tg['is_home_row'] == 1)['home_metric'] if 'home_metric' in tg.columns else None
    if home_metric_this_team is not None:
        tg['running_metric'] = home_metric_this_team.expanding().mean().ffill()
    else:
        tg['running_metric'] = np.nan

    return tg[['date', 'wl_diff', 'running_metric']]


# -----------------------------------------------------------------------------
# HTML rendering
# -----------------------------------------------------------------------------
HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>__TITLE__</title>
<style>
  :root {
    --bg: #0a0b10;
    --panel: #15171f;
    --fg: #e8ebf3;
    --fg-dim: #8a8fa0;
    --grid: #22252f;
    --accent: #ffcb47;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0; background: var(--bg); color: var(--fg);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
    font-feature-settings: "tnum" 1;
  }
  .wrap { padding: 20px 28px 28px; max-width: 1500px; margin: 0 auto; }
  h1 { font-size: 19px; font-weight: 600; margin: 0 0 4px; }
  p.sub { margin: 0 0 18px; font-size: 13px; color: var(--fg-dim); max-width: 920px; line-height: 1.5; }
  .chart-wrap {
    background: var(--panel); border-radius: 10px; padding: 14px 18px 8px;
    box-shadow: 0 1px 2px rgba(0,0,0,0.3); position: relative;
  }
  svg { display: block; width: 100%; height: auto; }
  .axis-line { stroke: #3b404e; stroke-width: 1; }
  .axis-text { fill: var(--fg-dim); font-size: 11px; }
  .gridline { stroke: var(--grid); stroke-dasharray: 2 3; stroke-width: 1; fill: none; }
  .zero-line { stroke: #4a5068; stroke-width: 1; stroke-dasharray: 3 3; }
  .tracker { stroke: #565c6e; stroke-width: 1; stroke-dasharray: 3 3; pointer-events: none; }
  .team-label {
    font-size: 10px; font-weight: 700; fill: var(--fg);
    paint-order: stroke; stroke: var(--bg); stroke-width: 2.5; stroke-linejoin: round;
    pointer-events: none;
  }
  .team-line {
    fill: none; stroke-width: 1.3; stroke-linecap: round; stroke-linejoin: round;
    opacity: 0.95;
  }
  .team.dim .team-line { opacity: 0.1; }
  .team.hot .team-line { stroke-width: 2.6; opacity: 1; }
  .leader { stroke: #4a5068; stroke-width: 0.6; }
  .legend-wrap {
    display: flex; align-items: center; gap: 14px; margin: 2px 0 2px 36px;
    font-size: 11px; color: var(--fg-dim);
  }
  .legend-bar { width: 220px; height: 10px; }
  .tooltip {
    position: absolute; pointer-events: none;
    background: rgba(18,19,25,0.98); border: 1px solid #343845;
    border-radius: 6px; padding: 7px 10px; font-size: 12px; color: var(--fg);
    box-shadow: 0 4px 12px rgba(0,0,0,0.5);
    opacity: 0; transition: opacity 120ms;
    line-height: 1.45; min-width: 170px;
    transform: translate(-50%, -115%);
  }
  .tooltip strong { color: var(--accent); font-weight: 700; letter-spacing: 0.3px; }
  .tooltip .row { display: flex; justify-content: space-between; gap: 10px; }
  .tooltip .label { color: var(--fg-dim); }
</style>
</head>
<body>
<div class="wrap">
  <h1>__TITLE__</h1>
  <p class="sub">__SUBTITLE__</p>

  <div class="chart-wrap" id="chartWrap">
    <div class="legend-wrap">
      <div>__LEGEND_LABEL__:</div>
      <svg class="legend-bar" viewBox="0 0 220 10" preserveAspectRatio="none">
        <defs><linearGradient id="legendGradient" x1="0" x2="1">
          <stop offset="0"    stop-color="#2166ac"/>
          <stop offset="0.25" stop-color="#67a9cf"/>
          <stop offset="0.5"  stop-color="#f7f7f7"/>
          <stop offset="0.75" stop-color="#ef8a62"/>
          <stop offset="1"    stop-color="#b2182b"/>
        </linearGradient></defs>
        <rect x="0" y="0" width="220" height="10" fill="url(#legendGradient)" />
      </svg>
      <div>__LEGEND_RANGE__</div>
    </div>
    __SVG__
    <div class="tooltip" id="tt"></div>
  </div>
</div>

<script>
const DATA = __DATA__;
const METRIC_LABEL = __METRIC_LABEL_JS__;
const METRIC_FMT   = __METRIC_FMT_JS__;

const parseDate = s => { const [y,m,d] = s.split('-').map(Number); return new Date(y, m-1, d); };
const dateMin = parseDate(DATA.date_min);
const dateMax = parseDate(DATA.date_max);
const dateSpan = (dateMax - dateMin) / 86400000;

DATA.teams.forEach(t => {
  t.dates = t.pts.map(p => parseDate(p[0]));
  t.wls   = t.pts.map(p => p[1]);
  t.mets  = t.pts.map(p => p[2]);
});

const xOf = d => DATA.M_left + ((d - dateMin) / 86400000 / dateSpan) * DATA.PW;
const yOf = wl => DATA.M_top + (1 - (wl - DATA.wl_min) / (DATA.wl_max - DATA.wl_min)) * DATA.PH;

const svg = document.getElementById('chart');
const overlay = document.getElementById('overlay');
const tracker = document.getElementById('tracker');
const tt = document.getElementById('tt');
const chartWrap = document.getElementById('chartWrap');
const teamGroups = Array.from(document.querySelectorAll('.team'));

function monthDay(dt) { return dt.toLocaleDateString('en-US', { month: 'short', day: 'numeric' }); }
function sign(v) { return v > 0 ? `+${v}` : `${v}`; }
function fmtMetric(v) {
  if (v == null || isNaN(v)) return '—';
  if (METRIC_FMT === 'pct')    return (v * 100).toFixed(1) + '%';
  if (METRIC_FMT === 'signed') return (v >= 0 ? '+' : '') + Math.round(v).toLocaleString('en-US');
  return Math.round(v).toLocaleString('en-US');
}

function bisectRight(dates, target) {
  let lo = 0, hi = dates.length;
  while (lo < hi) { const mid = (lo + hi) >> 1; if (dates[mid] <= target) lo = mid + 1; else hi = mid; }
  return lo - 1;
}

function clientToSvg(ev) {
  const pt = svg.createSVGPoint(); pt.x = ev.clientX; pt.y = ev.clientY;
  return pt.matrixTransform(svg.getScreenCTM().inverse());
}

overlay.addEventListener('mousemove', ev => {
  const p = clientToSvg(ev);
  const fracX = (p.x - DATA.M_left) / DATA.PW;
  const targetDate = new Date(dateMin.getTime() + fracX * dateSpan * 86400000);
  let best = { dist: Infinity, team: null, idx: -1 };
  for (const team of DATA.teams) {
    const i = Math.max(0, bisectRight(team.dates, targetDate));
    const x = xOf(team.dates[i]), y = yOf(team.wls[i]);
    const dx = x - p.x, dy = y - p.y;
    const d = dx * dx + dy * dy;
    if (d < best.dist) best = { dist: d, team, idx: i };
  }
  if (best.dist < 3600 && best.team) {
    teamGroups.forEach(g => {
      const name = DATA.teams[+g.dataset.team].name;
      g.classList.toggle('dim', name !== best.team.name);
      g.classList.toggle('hot', name === best.team.name);
    });
    const activeIdx = DATA.teams.findIndex(t => t.name === best.team.name);
    const activeG = teamGroups[activeIdx];
    activeG.parentNode.appendChild(activeG);
    tracker.setAttribute('x1', p.x); tracker.setAttribute('x2', p.x); tracker.setAttribute('opacity', 0.5);
    const d = best.team.dates[best.idx], wl = best.team.wls[best.idx], met = best.team.mets[best.idx];
    const rect = chartWrap.getBoundingClientRect();
    tt.style.left = (ev.clientX - rect.left) + 'px';
    tt.style.top  = (ev.clientY - rect.top)  + 'px';
    tt.style.opacity = 1;
    tt.innerHTML = `
      <strong>${best.team.abbr}</strong> &nbsp;${best.team.name}<br>
      <div class="row"><span class="label">Date</span><span>${monthDay(d)}</span></div>
      <div class="row"><span class="label">W − L</span><span>${sign(wl)}</span></div>
      <div class="row"><span class="label">${METRIC_LABEL}</span><span>${fmtMetric(met)}</span></div>
    `;
  } else {
    teamGroups.forEach(g => { g.classList.remove('dim'); g.classList.remove('hot'); });
    tracker.setAttribute('opacity', 0); tt.style.opacity = 0;
  }
});
overlay.addEventListener('mouseleave', () => {
  teamGroups.forEach(g => { g.classList.remove('dim'); g.classList.remove('hot'); });
  tracker.setAttribute('opacity', 0); tt.style.opacity = 0;
});
</script>
</body>
</html>
"""


def _interpolate_color(stops, t: float) -> str:
    """Linearly interpolate RGB between a list of [(t, (r,g,b)), ...] stops."""
    t = max(0.0, min(1.0, t))
    for i in range(len(stops) - 1):
        a, b = stops[i], stops[i + 1]
        if t <= b[0]:
            if b[0] == a[0]:
                r, g, bb = a[1]
            else:
                f = (t - a[0]) / (b[0] - a[0])
                r = a[1][0] + (b[1][0] - a[1][0]) * f
                g = a[1][1] + (b[1][1] - a[1][1]) * f
                bb = a[1][2] + (b[1][2] - a[1][2]) * f
            return f'#{int(r):02x}{int(g):02x}{int(bb):02x}'
    return '#ffffff'


# Diverging RdBu palette (blue → white → red)
PALETTE = [
    (0.00, (33, 102, 172)),
    (0.25, (103, 169, 207)),
    (0.50, (247, 247, 247)),
    (0.75, (239, 138, 98)),
    (1.00, (178, 24, 43)),
]


def render_html(timelines, meta, metric, level, out_path):
    """Turn computed timelines + metadata into a self-contained HTML file."""
    # Canvas dimensions
    W, H = 1400, 620
    M = dict(top=20, right=58, bottom=36, left=52)
    PW, PH = W - M['left'] - M['right'], H - M['top'] - M['bottom']

    # Scales
    date_min = meta['date_min']; date_max = meta['date_max']
    date_span = max(1, (date_max - date_min).days)

    all_wl = [p[1] for t in timelines for p in t['points']]
    wl_min, wl_max = min(all_wl) - 4, max(all_wl) + 4

    def x_of(dstr):
        d = datetime.strptime(dstr, '%Y-%m-%d')
        return M['left'] + ((d.date() - date_min.date()).days / date_span) * PW

    def y_of(wl):
        return M['top'] + (1 - (wl - wl_min) / (wl_max - wl_min)) * PH

    # Color normalization — depends on metric
    if metric == 'residual':
        # Symmetric around 0: ±p95(|resid|)
        abs_vals = [abs(p[2]) for t in timelines for p in t['points'] if p[2] is not None]
        bound = float(np.percentile(abs_vals, 95)) if abs_vals else 1.0
        met_lo, met_hi = -bound, bound
    else:
        met_vals = [p[2] for t in timelines for p in t['points'] if p[2] is not None]
        met_lo = float(np.percentile(met_vals, 5))
        met_hi = float(np.percentile(met_vals, 95))

    def color_of(v):
        if v is None:
            return "#555b6e"
        if met_hi == met_lo:
            return _interpolate_color(PALETTE, 0.5)
        t = (v - met_lo) / (met_hi - met_lo)
        return _interpolate_color(PALETTE, t)

    # Build per-team segment geometry
    team_blocks = []
    for team in timelines:
        pts = team['points']
        segs = []
        for i in range(len(pts) - 1):
            a, b = pts[i], pts[i + 1]
            x1, y1 = x_of(a[0]), y_of(a[1])
            x2, y2 = x_of(b[0]), y_of(b[1])
            met = b[2] if b[2] is not None else a[2]
            segs.append((round(x1,1), round(y1,1), round(x2,1), round(y2,1), color_of(met)))
        last = pts[-1]
        team_blocks.append({
            'name': team['name'], 'abbr': team['abbr'], 'segs': segs,
            'label_x': round(x_of(last[0]), 1), 'label_y': round(y_of(last[1]), 1),
        })

    # Collision-avoid labels
    LABEL_H = 11
    sorted_t = sorted(enumerate(team_blocks), key=lambda it: it[1]['label_y'])
    adj_y = {}
    for rank, (_, t) in enumerate(sorted_t):
        y_target = t['label_y']
        if rank > 0:
            prev = adj_y[sorted_t[rank - 1][1]['abbr']]
            if y_target - prev < LABEL_H:
                y_target = prev + LABEL_H
        adj_y[t['abbr']] = y_target

    # Months for x-axis
    months = []
    cur = date(date_min.year, date_min.month, 1)
    while cur <= date_max.date():
        months.append(cur)
        y, m = cur.year, cur.month + 1
        if m > 12: y, m = y + 1, 1
        cur = date(y, m, 1)

    # Y ticks
    y_ticks = []
    step = max(10, int(round((wl_max - wl_min) / 10 / 5) * 5))
    tick = int(np.floor(wl_min / step) * step)
    while tick <= wl_max + 2:
        if wl_min - 2 <= tick <= wl_max + 2:
            y_ticks.append((tick, round(y_of(tick), 1)))
        tick += step

    # SVG
    svg = [f'<svg id="chart" viewBox="0 0 {W} {H}" preserveAspectRatio="xMidYMid meet">']
    svg.append('<g class="gridlines">')
    for mo in months:
        x = round(x_of(mo.strftime('%Y-%m-%d')), 1)
        svg.append(f'<line class="gridline" x1="{x}" x2="{x}" y1="{M["top"]}" y2="{M["top"]+PH}"/>')
    for val, y in y_ticks:
        svg.append(f'<line class="gridline" x1="{M["left"]}" x2="{M["left"]+PW}" y1="{y}" y2="{y}"/>')
    svg.append('</g>')
    zy = y_of(0)
    svg.append(f'<line class="zero-line" x1="{M["left"]}" x2="{M["left"]+PW}" y1="{zy}" y2="{zy}"/>')

    svg.append('<g class="lines">')
    for i, t in enumerate(team_blocks):
        svg.append(f'<g class="team" data-team="{i}">')
        for x1, y1, x2, y2, c in t['segs']:
            svg.append(f'<line class="team-line" x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{c}"/>')
        svg.append('</g>')
    svg.append('</g>')

    svg.append('<g class="labels">')
    for t in team_blocks:
        y = adj_y[t['abbr']]
        svg.append(f'<text class="team-label" x="{t["label_x"]+4}" y="{y+3}">{t["abbr"]}</text>')
        if abs(y - t['label_y']) > 1.5:
            svg.append(f'<line class="leader" x1="{t["label_x"]+1}" y1="{t["label_y"]}" x2="{t["label_x"]+3}" y2="{y}"/>')
    svg.append('</g>')

    svg.append(f'<line class="axis-line" x1="{M["left"]}" x2="{M["left"]+PW}" y1="{M["top"]+PH}" y2="{M["top"]+PH}"/>')
    svg.append(f'<line class="axis-line" x1="{M["left"]}" x2="{M["left"]}" y1="{M["top"]}" y2="{M["top"]+PH}"/>')
    for mo in months:
        x = round(x_of(mo.strftime('%Y-%m-%d')), 1)
        svg.append(f'<text class="axis-text" x="{x}" y="{M["top"]+PH+16}" text-anchor="middle">{mo.strftime("%b")}</text>')
    for val, y in y_ticks:
        lbl = f'+{val}' if val > 0 else f'{val}'
        svg.append(f'<text class="axis-text" x="{M["left"]-8}" y="{y+3}" text-anchor="end">{lbl}</text>')
    svg.append(f'<text class="axis-text" x="{M["left"]}" y="{M["top"]-6}" text-anchor="start">← losses  |  wins → (cumulative W − L)</text>')
    svg.append(f'<line id="tracker" class="tracker" x1="0" x2="0" y1="{M["top"]}" y2="{M["top"]+PH}" opacity="0"/>')
    svg.append(f'<rect id="overlay" x="{M["left"]}" y="{M["top"]}" width="{PW}" height="{PH}" fill="transparent"/>')
    svg.append('</svg>')

    # Client-side data
    client_data = {
        'teams': [{'name': t['name'], 'abbr': t['abbr'],
                   'pts': [[p[0], int(p[1]), (None if p[2] is None else float(p[2]))] for p in next(tl['points'] for tl in timelines if tl['name']==t['name'])]}
                  for t in team_blocks],
        'date_min': date_min.strftime('%Y-%m-%d'),
        'date_max': date_max.strftime('%Y-%m-%d'),
        'W': W, 'H': H, 'M_left': M['left'], 'M_top': M['top'],
        'PW': PW, 'PH': PH, 'wl_min': wl_min, 'wl_max': wl_max,
    }

    # Metric labels + format
    if metric == 'pct_cap':
        metric_label = 'Capacity %'; metric_fmt = 'pct'
        legend_label = 'Running mean % of capacity'
        legend_range = f'{met_lo*100:.0f}%  →  {met_hi*100:.0f}%'
        subtitle = (
            'One line per team. X = date, Y = cumulative wins − losses. '
            'Line color = running mean of <b>attendance ÷ stadium capacity</b> '
            '(<span style="color:#4a92d1">blue</span> = empty, '
            '<span style="color:#d94c3e">red</span> = full). Hover to isolate a team.'
        )
    elif metric == 'residual':
        metric_label = 'Resid. (fans)'; metric_fmt = 'signed'
        legend_label = 'Running mean residual vs day-of-week baseline'
        legend_range = f'{met_lo:+,.0f}  →  {met_hi:+,.0f} fans'
        subtitle = (
            'One line per team. X = date, Y = cumulative wins − losses. '
            'Line color = running mean of the <b>residual</b> from a per-team OLS '
            'of attendance on day-of-week (+ weather if available): '
            '<span style="color:#4a92d1">blue</span> = drawing less than expected, '
            '<span style="color:#d94c3e">red</span> = drawing more than expected. '
            'Hover to isolate a team.'
        )
    else:
        metric_label = 'Home avg'; metric_fmt = 'int'
        legend_label = 'Running home attendance'
        legend_range = f'{int(met_lo/1000)}k  →  {int(met_hi/1000)}k fans/game'
        subtitle = (
            'One line per team. X = date, Y = cumulative wins − losses. '
            'Line color = running mean home-game attendance up to that date '
            '(<span style="color:#4a92d1">blue</span> = low, '
            '<span style="color:#d94c3e">red</span> = high). Hover to isolate a team.'
        )

    title = f'{level} 2025 — Win/loss trajectory × ' + (
        'stadium occupancy' if metric == 'pct_cap'
        else 'attendance residuals' if metric == 'residual'
        else 'running home attendance'
    )

    html = (HTML_TEMPLATE
        .replace('__TITLE__', title)
        .replace('__SUBTITLE__', subtitle)
        .replace('__LEGEND_LABEL__', legend_label)
        .replace('__LEGEND_RANGE__', legend_range)
        .replace('__SVG__', ''.join(svg))
        .replace('__DATA__', json.dumps(client_data, separators=(',',':')))
        .replace('__METRIC_LABEL_JS__', json.dumps(metric_label))
        .replace('__METRIC_FMT_JS__',   json.dumps(metric_fmt))
    )

    Path(out_path).write_text(html)
    print(f'Wrote {out_path}  ({len(html):,} bytes)')
    print(f'  level={level}  metric={metric}')
    print(f'  teams: {len(team_blocks)}   W-L range: {int(min(all_wl))} to {int(max(all_wl))}')
    print(f'  metric 5th-95th pct: {met_lo:.2f} to {met_hi:.2f}')


# -----------------------------------------------------------------------------
# Main
# -----------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--games-csv',  default='outputs/baseball_games_2025.csv',
                    help='Per-game CSV (with attendance, scores, dates). Use the weather-joined version for residual-with-weather.')
    ap.add_argument('--market-csv', default='outputs/baseball_market_attendance_2025.csv',
                    help='Per-team metadata (for stadium capacity).')
    ap.add_argument('--level', default='MLB', choices=['MLB','AAA','AA','A+','A'],
                    help='Which level to visualize.')
    ap.add_argument('--metric', default='raw', choices=['raw','pct_cap','residual'],
                    help='Color encoding: raw attendance, % of capacity, or residual from DOW/weather regression.')
    ap.add_argument('--out', default=None,
                    help='Output HTML path (default: ./<level>_<metric>_trajectory.html)')
    args = ap.parse_args()

    games = pd.read_csv(args.games_csv, parse_dates=['date'])
    print(f'Loaded {len(games):,} games from {args.games_csv}')

    # Filter to Final / Completed games with real attendance
    status_col = games.get('status')
    if status_col is not None:
        games = games[games.status.isin(['Final', 'Completed Early'])]
    games = games[games.attendance.notna() & (games.attendance > 0)].copy()
    games = games[games.level == args.level]
    print(f'  → {len(games):,} after filtering to {args.level}')

    # Capacity lookup from market CSV
    market = pd.read_csv(args.market_csv)
    cap_lookup = dict(zip(market.team, market.capacity_2025))

    # Compute the home metric
    games['is_home_row'] = True  # per-row, is this a home game FOR the home_team? (always yes in games CSV)
    games = compute_home_metric(games, args.metric, cap_lookup)

    # Build timelines per team
    teams = sorted(games.home_team.unique())
    timelines = []
    for team in teams:
        tl = build_team_timeline(team, games)
        if len(tl) < 5:
            continue
        points = [
            [row.date.strftime('%Y-%m-%d'),
             int(row.wl_diff),
             None if pd.isna(row.running_metric) else float(row.running_metric)]
            for row in tl.itertuples(index=False)
        ]
        # Prepend a (season-start, 0, None) so every line starts at zero on day 1
        season_start = games.date.min().strftime('%Y-%m-%d')
        if points[0][0] != season_start:
            points = [[season_start, 0, None]] + points
        timelines.append({
            'name': team,
            'abbr': default_abbr(team),
            'points': points,
        })

    meta = {'date_min': games.date.min(), 'date_max': games.date.max()}
    out = args.out or f'./{args.level.replace("+","plus")}_{args.metric}_trajectory.html'
    render_html(timelines, meta, args.metric, args.level, out)

if __name__ == '__main__':
    main()
