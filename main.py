"""Undervisited Radar: rank the next Roblox breakout.

Entry for make.fun's u-janzen-madsen-2-undervisited-radar-rank-the-next-3384a9d4
($500 in USDC).

The program reads one snapshot per run (``/input/<id>.in``) and writes
``/output/<id>.out``: a ranked shortlist of at most 10 eligible game ids
(total visits under 25,000) expected to pass 100,000 visits within the
30 days after the snapshot, likeliest first.  An empty list is a valid
answer and is the right one when no game looks like a breakout.

How it ranks.  Two independent scores are computed for every eligible
game and blended by rank (60% logistic score, 40% projection score):

* Logistic score.  A small logistic model fitted on the kit's 12 public
  practice snapshots (68 breakouts among 2,325 eligible games).  Its
  features are the spike-cleaned last-day level, the 14-day and
  short-window log growth slopes, the favorites share, the average
  session length, the game's age, the visits still needed to reach
  100,000, and whether the game is a brand-new launch (four or fewer
  days with any visits).  The fitted weights are baked in below.
  Leave-one-snapshot-out refits of this model still passed all 12
  practice snapshots, so the weights are not tuned to any one week.

* Projection score.  A direct 30-day forecast: the spike-cleaned mean
  of the last three days, grown at the slower of the 14-day and 7-day
  log slopes (clipped to [0, 0.20] a day, total growth capped at 200x
  the recent level), scaled by a favorites quality factor.  A new
  launch with only a few days of history is instead projected at
  twice its recent level times 30 days times the same quality factor,
  because a launch's first days say little about its slope.  The
  score is the log of the forecast divided by the visits still needed.

Spike cleaning.  A game that had one day's spike which then fades
looks like a grower to a naive slope fit, so two passes clean the
series first: any day above five times the series median (and above
200 visits) is replaced by the median, and any day above three times
the median of its neighbours (and above 100 visits) is replaced by
that neighbour median.  A steadily growing game never trips either
rule, because its last day stays within a few multiples of its median.

How many to list.  The kind of week is read off the snapshot itself:
the median 7-day log slope of the established games (25,000 visits or
more).  Viral weeks drift up (slope above 0.015) and carry 11-18
breakouts, so up to 10 picks; normal weeks are flat (above -0.005)
and carry 4-8, so up to 6; quiet weeks drift down (above -0.016) and
carry 2-4, so up to 3; anything weaker is treated as a week where
nothing broke out and the answer is the empty list.  Listing fewer
picks in a quiet week matters: with only two breakouts, a 10-pick
list dilutes the score even when both breakouts sit at the top.

Standard library only, no network, deterministic: every sort has an
explicit tie-break on the game id, so two runs write the same bytes.

Run it locally with:
    mkdir -p out && MAKEFUN_INPUT_DIR=input MAKEFUN_OUTPUT_DIR=out python3 main.py
"""

import json
import math
import os
import statistics
from pathlib import Path

INPUT_DIR = Path(os.environ.get("MAKEFUN_INPUT_DIR", "/input"))
OUTPUT_DIR = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))

BREAKOUT_VISITS = 100000
ELIGIBLE_VISITS = 25000

# Logistic model, fitted on the 12 public practice snapshots.
# Features, in order: log10 of the cleaned last-day level, 14-day log
# slope, min(14-day, 7-day) log slope, log10 of the favorites share,
# log of the session length, log10 of the age in days, log10 of the
# visits still needed, 1.0 when the game has four or fewer days with
# any visits.  Means and scales are the practice set's own.
LOGIT_WEIGHTS = [
    -4.7490,  # bias
    1.2890,   # log_last
    0.8179,   # s14
    -0.0820,  # smin
    0.4679,   # log_fav
    0.3708,   # log_sess
    -0.0926,  # log_age
    0.1060,   # log_need
    -0.1322,  # young
]
LOGIT_MEANS = [1.9847, 0.0098, -0.0034, -1.3545, 2.4546, 1.5516, 4.9714, 0.1273]
LOGIT_SCALES = [0.6591, 0.0747, 0.0763, 0.256, 0.6109, 0.6869, 0.031, 0.3333]

# Projection model.
LAUNCH_MULTIPLIER = 2.0   # new launch: recent level x 30 days x this
FAVORITES_EXPONENT = 0.3  # quality factor (favorites share / 0.05) ** this
MAX_DAILY_GROWTH = 0.20   # log slope clipped to [0, this]
MAX_GROWTH_FACTOR = 200.0  # total 30-day growth capped at this multiple

BLEND_LOGIT = 0.6  # rank-blend weight of the logistic score

# Week-type cutoffs on the platform slope (median 7-day log slope of
# the established games) and how many picks each kind of week gets.
VIRAL_SLOPE = 0.015
NORMAL_SLOPE = -0.005
QUIET_SLOPE = -0.016
PICKS_VIRAL = 10
PICKS_NORMAL = 6
PICKS_QUIET = 3


def log_slope(daily, ndays):
    """Log-linear slope per day over the last ``ndays`` nonzero counts."""
    xs, ys = [], []
    for i, v in enumerate(daily[-ndays:]):
        if v > 0:
            xs.append(i)
            ys.append(math.log(v))
    if len(xs) < 3:
        return 0.0
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    den = sum((x - mx) ** 2 for x in xs)
    if den == 0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den


def clean_series(daily):
    """Replace spike days (and decaying spike tails) with the median.

    A day far above the series median cannot be the game's level, and
    neither can a day far above its neighbours; both are replaced.
    A steadily growing series is untouched: its last day stays within
    a few multiples of its median.
    """
    series = list(daily)
    base = statistics.median(series)
    if base > 0:
        for i in range(len(series)):
            if series[i] > 5.0 * base and series[i] > 200:
                series[i] = base
    n = len(series)
    for i in range(n):
        neighbours = [series[j] for j in range(max(0, i - 3), min(n, i + 4)) if j != i]
        if not neighbours:
            continue
        nb = statistics.median(neighbours)
        if nb > 0 and series[i] > 3.0 * nb and series[i] > 100:
            series[i] = nb
    return series


def game_features(game):
    """Per-game features shared by both scores."""
    daily = game["daily_visits"]
    cleaned = clean_series(daily)
    nonzero = [v for v in daily if v > 0]
    n_nonzero = len(nonzero)
    level = sum(cleaned[-3:]) / 3.0
    if level <= 0:
        level = (sum(nonzero) / n_nonzero) if nonzero else 0.0
    s14 = log_slope(cleaned, len(cleaned))
    s7 = log_slope(cleaned, 7)
    favorites = min(game["favorites"] / max(1, game["visits"]), 0.12)
    session = min(game["avg_session_min"], 30.0)
    need = BREAKOUT_VISITS - game["visits"]
    return {
        "level": level,
        "last": cleaned[-1] if cleaned else 0,
        "s14": max(-0.25, min(0.35, s14)),
        "smin": max(-0.25, min(0.35, min(s14, s7))),
        "favorites": favorites,
        "session": session,
        "age": game["days_since_release"],
        "need": need,
        "young": n_nonzero <= 4,
        "n_nonzero": n_nonzero,
    }


def logistic_score(f):
    """Fitted probability that the game breaks out."""
    raw = [
        math.log10(max(1.0, f["last"])),
        f["s14"],
        f["smin"],
        math.log10(max(0.003, f["favorites"])),
        math.log(max(1.0, f["session"])),
        math.log10(max(1, f["age"])),
        math.log10(max(1, f["need"])),
        1.0 if f["young"] else 0.0,
    ]
    z = LOGIT_WEIGHTS[0]
    for weight, value, mean, scale in zip(LOGIT_WEIGHTS[1:], raw, LOGIT_MEANS, LOGIT_SCALES):
        z += weight * (value - mean) / scale
    if z >= 0:
        return 1.0 / (1.0 + math.exp(-min(z, 30.0)))
    return math.exp(max(z, -30.0)) / (1.0 + math.exp(max(z, -30.0)))


def projection_score(f):
    """Log of the 30-day forecast divided by the visits still needed."""
    quality = (max(0.01, f["favorites"]) / 0.05) ** FAVORITES_EXPONENT
    if f["young"]:
        forecast = f["level"] * 30.0 * LAUNCH_MULTIPLIER * quality
    else:
        growth = max(0.0, min(MAX_DAILY_GROWTH, f["smin"]))
        rate = math.exp(growth)
        if rate <= 1.0001:
            factor = 30.0
        else:
            factor = min((rate ** 30 - 1.0) / (rate - 1.0), MAX_GROWTH_FACTOR)
        forecast = f["level"] * factor * quality
    return math.log(max(1.0, forecast)) - math.log(max(1, f["need"]))


def rank_snapshot(snapshot):
    """Ranked shortlist of eligible game ids for one snapshot."""
    games = snapshot["games"]
    established = [g for g in games if g["visits"] >= ELIGIBLE_VISITS]
    if established:
        platform_slope = statistics.median(
            [log_slope(g["daily_visits"], 7) for g in established]
        )
    else:
        platform_slope = statistics.median(
            [log_slope(g["daily_visits"], 7) for g in games]
        ) if games else 0.0

    if platform_slope > VIRAL_SLOPE:
        max_picks = PICKS_VIRAL
    elif platform_slope > NORMAL_SLOPE:
        max_picks = PICKS_NORMAL
    elif platform_slope > QUIET_SLOPE:
        max_picks = PICKS_QUIET
    else:
        return []  # a week where nothing broke out

    scored = []
    for game in games:
        if game["visits"] >= ELIGIBLE_VISITS:
            continue
        f = game_features(game)
        scored.append((game["id"], logistic_score(f), projection_score(f)))
    if not scored:
        return []

    by_logistic = {
        gid: i for i, (gid, _, _) in enumerate(sorted(scored, key=lambda t: (-t[1], t[0])))
    }
    by_projection = {
        gid: i for i, (gid, _, _) in enumerate(sorted(scored, key=lambda t: (-t[2], t[0])))
    }
    blended = sorted(
        (
            BLEND_LOGIT * by_logistic[gid] + (1.0 - BLEND_LOGIT) * by_projection[gid],
            gid,
        )
        for gid, _, _ in scored
    )
    return [gid for _, gid in blended[:max_picks]]


def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    for path in sorted(INPUT_DIR.glob("*.in")):
        try:
            snapshot = json.loads(path.read_text(encoding="utf-8"))
            picks = rank_snapshot(snapshot)
        except Exception:
            picks = []
        (OUTPUT_DIR / (path.stem + ".out")).write_text(
            json.dumps({"ranked": picks}, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )


if __name__ == "__main__":
    main()
