#!/usr/bin/env python3
"""
InfoRadar CLV Pro Bot v2
========================
ONE prediction per match. No repeat until match ends.
After match ends → result check → WIN or LOSS reported.
Then hunts for next match.

FLOW:
  1. Scan all live games
  2. Find the single strongest CLV signal
  3. Send prediction + lock that match (no more alerts for it)
  4. Every scan: check if locked matches have finished
  5. If finished → compare final score vs prediction → send result
  6. Unlock → ready for next match hunt
"""

import requests
import time
import logging
from datetime import datetime
from typing import Optional

# ============================================================
BOT_TOKEN      = "8251147492:AAFdWUHtXxBwj1jg5kqAzWzgdJxLFLkbLMA"
CHAT_ID        = "7200809630"
API_BASE       = "https://inforadar.live/api/v1"
CHECK_EVERY    = 90      # seconds between scans
MIN_CLV_EDGE   = 7.0     # minimum CLV edge % to alert
MIN_TRUE_PROB  = 40.0    # skip longshots below this
MAX_TRUE_PROB  = 80.0    # skip near-certainties above this
KELLY_FRACTION = 0.25    # 25% fractional Kelly (safe mode)
MAX_BET_PCT    = 5.0     # max bet % of bankroll
MIN_BET_PCT    = 0.5     # min bet % (below = not worth it)
# ============================================================

HEADERS = {
    "Host": "inforadar.live",
    "User-Agent": "Mozilla/5.0 (Linux; Android 12; Infinix X6817) AppleWebKit/537.36",
    "Accept": "application/json, text/plain, */*",
    "X-Requested-With": "com.extenzo.inforadar",
    "Referer": "https://inforadar.live/",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger(__name__)

# ── State ─────────────────────────────────────────────────────────────────────
# active_prediction: the ONE match currently being tracked
# {
#   "eid":        event id
#   "signal":     "OVER" | "UNDER"
#   "line":       float
#   "alerted_at": datetime
#   "home":       str
#   "away":       str
#   "league":     str
#   "confidence": int
#   "clv_edge":   float
#   "bet_pct":    float
#   "true_prob":  float
#   "ev":         float
#   "minute":     int   (minute when alerted)
# }
active_prediction = None

# Stats across sessions
stats = {"total": 0, "wins": 0, "losses": 0}

sess = requests.Session()
sess.headers.update(HEADERS)
sess.verify = False

import urllib3
urllib3.disable_warnings()


# ── Telegram ──────────────────────────────────────────────────────────────────

def send_telegram(text: str):
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML"},
            timeout=10,
        )
        ok = r.json().get("ok")
        log.info("TG: OK" if ok else f"TG error: {r.text[:100]}")
    except Exception as e:
        log.error(f"TG: {e}")


# ── API ───────────────────────────────────────────────────────────────────────

def get_live_games() -> list:
    try:
        r = sess.get(
            f"{API_BASE}/live_games/?sport_id=1&page=1&per_page=10000",
            timeout=15,
        )
        data = r.json()
        games = data if isinstance(data, list) else data.get("results", data.get("data", []))
        log.info(f"Live games: {len(games)}")
        return games
    except Exception as e:
        log.error(f"get_live_games: {e}")
        return []


def get_odds(event_id, retries: int = 3) -> list:
    for attempt in range(retries):
        try:
            r = requests.get(
                f"{API_BASE}/soccer/game/odds?event_id={event_id}&odds_market=8,5,6,1,2,3",
                headers=HEADERS,
                timeout=30,
                verify=False,
            )
            data = r.json()
            if isinstance(data, list) and len(data) > 0:
                return data
            return []
        except requests.exceptions.Timeout:
            log.warning(f"Timeout attempt {attempt+1}/3 — event {event_id}")
            time.sleep(3)
        except Exception as e:
            log.error(f"get_odds: {e}")
            return []
    return []


def get_finished_game(event_id):
    """Try to fetch a finished/resulted game to check final score."""
    try:
        r = sess.get(
            f"{API_BASE}/soccer/game/result?event_id={event_id}",
            timeout=15,
        )
        return r.json()
    except:
        return None


# ── Parsers ───────────────────────────────────────────────────────────────────

def get_minute(game) -> int:
    t = game.get("time", {})
    if isinstance(t, dict):
        try:
            return int(t.get("tm", 0)) + int(t.get("ta", 0))
        except:
            return 0
    try:
        return int(str(t).split("+")[0].replace("'", "").strip())
    except:
        return 0


def get_event_id(game):
    return game.get("id") or game.get("event_id")


def get_score(game) -> str:
    s = game.get("scores", game.get("score", "0-0"))
    return str(s) if s else "0-0"


def get_goals(score: str, ss=None) -> int:
    if ss:
        try:
            return int(ss[0]) + int(ss[1])
        except:
            pass
    try:
        parts = score.replace(" ", "").split("-")
        return int(parts[0]) + int(parts[1])
    except:
        return 0


def get_team(game, side: str) -> str:
    t = game.get(side, {})
    return t.get("name", side) if isinstance(t, dict) else str(t)


def get_league(game) -> str:
    lg = game.get("league", {})
    return lg.get("name", "Unknown") if isinstance(lg, dict) else str(lg)


def is_game_finished(game) -> bool:
    """Check if a game is finished based on status or time fields."""
    status = str(game.get("status", "")).lower()
    time_status = str(game.get("time_status", "")).lower()
    finished_keywords = ["finished", "ended", "ft", "full time", "aet", "ap", "3"]
    for kw in finished_keywords:
        if kw in status or kw in time_status:
            return True
    # Also check if minute >= 90 and no more time added
    minute = get_minute(game)
    if minute >= 92:
        return True
    return False


def find_totals_market(odds_data: list):
    if not isinstance(odds_data, list):
        return None
    for m in odds_data:
        name = str(m.get("name", "")).lower()
        rn   = m.get("rowsNames", [])
        if "total" in name or any("over" in str(x).lower() for x in rn):
            return m
    return None


def parse_line(rows_names: list) -> float:
    for rn in rows_names:
        for p in str(rn).split():
            try:
                v = float(p)
                if 0.5 <= v <= 9.5:
                    return v
            except:
                pass
    return 2.5


def fv(row: dict, key: str) -> float:
    try:
        return float(row.get(key, 0))
    except:
        return 0.0


# ── Math ──────────────────────────────────────────────────────────────────────

def odds_to_prob(odd: float) -> float:
    if odd <= 1.0:
        return 100.0
    return 100.0 / odd


def remove_margin(p1: float, p2: float):
    total = p1 + p2
    if total <= 0:
        return p1, p2
    margin = total - 100.0
    return (
        round(p1 - (p1 / total) * margin, 3),
        round(p2 - (p2 / total) * margin, 3),
    )


def fair_odds_from_prob(true_prob_pct: float) -> float:
    if true_prob_pct <= 0:
        return 999.0
    return round(100.0 / true_prob_pct, 3)


def clv_edge(current_odds: float, predicted_closing: float) -> float:
    if predicted_closing <= 1.0:
        return 0.0
    return round((current_odds / predicted_closing - 1) * 100, 2)


def kelly_bet(true_prob_pct: float, odds: float) -> float:
    p = true_prob_pct / 100.0
    q = 1.0 - p
    b = odds - 1.0
    if b <= 0:
        return 0.0
    full_kelly = (b * p - q) / b
    if full_kelly <= 0:
        return 0.0
    return round(min(full_kelly * KELLY_FRACTION * 100, MAX_BET_PCT), 2)


# ── LAYER 1: Drift ────────────────────────────────────────────────────────────

def layer_drift(rows, over_key, under_key) -> dict:
    if len(rows) < 2:
        return {"direction": "NEUTRAL", "strength": 0,
                "over_drift": 0, "under_drift": 0,
                "over_now": 0, "under_now": 0,
                "over_open": 0, "under_open": 0}

    latest  = rows[0]
    opening = rows[-1]

    over_now   = fv(latest,  over_key)
    under_now  = fv(latest,  under_key)
    over_open  = fv(opening, over_key)
    under_open = fv(opening, under_key)

    if any(x <= 0 for x in [over_now, under_now, over_open, under_open]):
        return {"direction": "NEUTRAL", "strength": 0,
                "over_drift": 0, "under_drift": 0,
                "over_now": over_now, "under_now": under_now,
                "over_open": over_open, "under_open": under_open}

    over_drift  = (over_now  - over_open)  / over_open  * 100
    under_drift = (under_now - under_open) / under_open * 100

    if over_drift < -8 and over_drift < under_drift:
        direction = "OVER"
        strength  = min(abs(over_drift) * 1.5, 100)
    elif under_drift < -8 and under_drift < over_drift:
        direction = "UNDER"
        strength  = min(abs(under_drift) * 1.5, 100)
    else:
        direction = "NEUTRAL"
        strength  = 0

    return {
        "direction":   direction,
        "strength":    round(strength, 1),
        "over_drift":  round(over_drift, 2),
        "under_drift": round(under_drift, 2),
        "over_now":    over_now,
        "under_now":   under_now,
        "over_open":   over_open,
        "under_open":  under_open,
    }


# ── LAYER 2: Sharp Money ──────────────────────────────────────────────────────

def layer_sharp(rows, over_key, under_key) -> dict:
    if len(rows) < 3:
        return {"is_sharp": False, "sharpness_score": 0, "signal": None}

    recent = rows[:3]
    over_vals  = [fv(r, over_key)  for r in recent]
    under_vals = [fv(r, under_key) for r in recent]

    if any(v <= 0 for v in over_vals + under_vals):
        return {"is_sharp": False, "sharpness_score": 0, "signal": None}

    over_drops  = [over_vals[i]  - over_vals[i+1]  for i in range(len(over_vals)-1)]
    under_drops = [under_vals[i] - under_vals[i+1] for i in range(len(under_vals)-1)]

    max_over_drop  = max(over_drops)  if over_drops  else 0
    max_under_drop = max(under_drops) if under_drops else 0

    signal    = None
    sharpness = 0

    if max_over_drop > 0:
        drop_pct = max_over_drop / over_vals[-1] * 100
        if drop_pct >= 15:
            signal    = "OVER"
            sharpness = min(drop_pct * 2, 100)
        elif drop_pct >= 8:
            signal    = "OVER"
            sharpness = min(drop_pct * 1.5, 60)

    if max_under_drop > 0:
        drop_pct = max_under_drop / under_vals[-1] * 100
        if drop_pct >= 15:
            if sharpness == 0 or drop_pct * 2 > sharpness:
                signal    = "UNDER"
                sharpness = min(drop_pct * 2, 100)
        elif drop_pct >= 8:
            if sharpness == 0:
                signal    = "UNDER"
                sharpness = min(drop_pct * 1.5, 60)

    return {
        "is_sharp":        sharpness >= 30,
        "sharpness_score": round(sharpness, 1),
        "signal":          signal,
    }


# ── LAYER 3: Closing Line Prediction ─────────────────────────────────────────

def layer_closing(rows, over_key, under_key, minute: int) -> dict:
    over_now  = fv(rows[0], over_key)
    under_now = fv(rows[0], under_key)

    if len(rows) < 3:
        return {
            "pred_close_over":  over_now,
            "pred_close_under": under_now,
        }

    sample = rows[:min(5, len(rows))]
    over_vals  = [fv(r, over_key)  for r in sample]
    under_vals = [fv(r, under_key) for r in sample]

    if any(v <= 0 for v in over_vals + under_vals):
        return {"pred_close_over": over_now, "pred_close_under": under_now}

    n = len(sample) - 1
    vel_over  = (over_vals[0]  - over_vals[-1])  / n
    vel_under = (under_vals[0] - under_vals[-1]) / n

    remaining_ticks = max(90 - minute, 1) / 3.0

    pred_over  = max(1.01, min(over_vals[0]  + vel_over  * remaining_ticks, 50.0))
    pred_under = max(1.01, min(under_vals[0] + vel_under * remaining_ticks, 50.0))

    return {
        "pred_close_over":  round(pred_over,  3),
        "pred_close_under": round(pred_under, 3),
    }


# ── MASTER ANALYZER ───────────────────────────────────────────────────────────

def analyze_match(game, odds_data: list) -> Optional[dict]:
    market = find_totals_market(odds_data)
    if not market:
        return None

    rows       = market.get("odds", [])
    rows_names = market.get("rowsNames", [])

    if len(rows) < 3:
        return None

    over_key  = "row1"
    under_key = "row2"
    for i, rn in enumerate(rows_names):
        rn_lower = str(rn).lower()
        if "over" in rn_lower:
            over_key  = f"row{i+1}"
        elif "under" in rn_lower:
            under_key = f"row{i+1}"

    line   = parse_line(rows_names)
    latest = rows[0]
    ss     = latest.get("ss", [])
    score  = get_score(game)
    goals  = get_goals(score, ss)
    minute = get_minute(game)

    if goals > line:
        return None

    remaining    = max(90 - minute, 1)
    goals_needed = int(line) + 1 - goals

    drift   = layer_drift(rows, over_key, under_key)
    sharp   = layer_sharp(rows, over_key, under_key)
    closing = layer_closing(rows, over_key, under_key, minute)

    drift_dir = drift["direction"]
    sharp_dir = sharp["signal"]

    if drift_dir == "NEUTRAL" and not sharp_dir:
        return None

    # Direction conflict → skip
    if drift_dir != "NEUTRAL" and sharp_dir and drift_dir != sharp_dir:
        return None

    signal = drift_dir if drift_dir != "NEUTRAL" else sharp_dir

    if signal == "OVER":
        current_odds      = fv(rows[0], over_key)
        predicted_closing = closing["pred_close_over"]
        other_odds        = fv(rows[0], under_key)
    else:
        current_odds      = fv(rows[0], under_key)
        predicted_closing = closing["pred_close_under"]
        other_odds        = fv(rows[0], over_key)

    if current_odds <= 1.0 or predicted_closing <= 1.0:
        return None

    edge = clv_edge(current_odds, predicted_closing)
    if edge < MIN_CLV_EDGE:
        return None

    p_current = odds_to_prob(current_odds)
    p_other   = odds_to_prob(other_odds)
    true_prob, _ = remove_margin(p_current, p_other)

    if true_prob < MIN_TRUE_PROB or true_prob > MAX_TRUE_PROB:
        return None

    bet_pct = kelly_bet(true_prob, current_odds)
    if bet_pct < MIN_BET_PCT:
        return None

    p      = true_prob / 100.0
    ev     = round((current_odds * p) - 1, 4)

    # Confidence score
    confidence = 0.0
    confidence += min(edge * 3, 35)
    confidence += min(drift["strength"] * 0.3, 25)
    confidence += min(sharp["sharpness_score"] * 0.3, 25)
    confidence += min(ev * 20, 15)
    confidence  = min(int(confidence), 95)

    reasons = []
    reasons.append(
        f"📈 CLV Edge: +{edge:.1f}% "
        f"(current {current_odds:.2f} vs predicted close {predicted_closing:.2f})"
    )
    if drift_dir != "NEUTRAL":
        reasons.append(
            f"📉 Market drifting to {signal} "
            f"(Over: {drift['over_drift']:+.1f}%  Under: {drift['under_drift']:+.1f}%)"
        )
    if sharp["is_sharp"]:
        reasons.append(
            f"🦈 Sharp money on {signal} "
            f"(score: {sharp['sharpness_score']:.0f}/100)"
        )
    elif sharp_dir:
        reasons.append(f"📊 Soft money movement on {signal}")

    reasons.append(
        f"🎯 True probability: {true_prob:.1f}%  "
        f"(fair odds: {fair_odds_from_prob(true_prob):.2f})"
    )
    reasons.append(
        f"💰 Kelly: {bet_pct:.1f}% of bankroll  "
        f"(EV: {ev:+.3f} per unit)"
    )
    if signal == "OVER" and goals_needed == 1 and remaining <= 30:
        reasons.append(f"⏰ 1 goal needed, {remaining}' left — pressure on")
    if signal == "UNDER" and goals_needed >= 2 and remaining <= 20:
        reasons.append(f"⏰ {goals_needed} goals needed in {remaining}' — Under safe")

    return {
        "signal":       signal,
        "line":         line,
        "confidence":   confidence,
        "clv_edge":     edge,
        "current_odds": current_odds,
        "pred_closing": predicted_closing,
        "true_prob":    true_prob,
        "bet_pct":      bet_pct,
        "ev":           ev,
        "is_sharp":     sharp["is_sharp"],
        "over_now":     fv(rows[0], over_key),
        "under_now":    fv(rows[0], under_key),
        "over_open":    fv(rows[-1], over_key),
        "under_open":   fv(rows[-1], under_key),
        "goals":        goals,
        "remaining":    remaining,
        "minute":       minute,
        "goals_needed": goals_needed,
        "reasons":      reasons,
        "score":        score,
    }


# ── Alert Formatter ───────────────────────────────────────────────────────────

def format_prediction(game, pred: dict) -> str:
    home   = get_team(game, "home")
    away   = get_team(game, "away")
    score  = get_score(game)
    league = get_league(game)

    conf  = pred["confidence"]
    bar   = "█" * (conf // 10) + "░" * (10 - conf // 10)
    arrow = "⬆️" if pred["signal"] == "OVER" else "⬇️"

    if conf >= 80:
        level = "🟢 HIGH CONFIDENCE"
    elif conf >= 65:
        level = "🟡 MODERATE"
    else:
        level = "🟠 SPECULATIVE"

    sharp_badge = "🦈 SHARP MONEY" if pred["is_sharp"] else "📊 SOFT SIGNAL"

    prob = pred["true_prob"]
    if 48 <= prob <= 65:
        safety = "🟢 SAFE RANGE"
    elif 40 <= prob < 48 or 65 < prob <= 75:
        safety = "🟡 MODERATE RISK"
    else:
        safety = "🟠 HIGHER RISK"

    reason_text = "\n".join(f"  {r}" for r in pred["reasons"])

    return (
        f"{'═'*34}\n"
        f"⚽ <b>{league}</b>\n"
        f"<b>{home}  vs  {away}</b>\n"
        f"🕐 Minute: {pred['minute']}'  |  ~{pred['remaining']}' remaining\n"
        f"📊 Score: {score}  |  Goals: {pred['goals']}  |  Line: {pred['line']}\n"
        f"{'─'*34}\n"
        f"<b>CLV PRO  |  {sharp_badge}</b>\n"
        f"{arrow} <b>PREDICTION: {pred['signal']} {pred['line']}  @  {pred['current_odds']:.2f}</b>\n"
        f"{level}: {conf}%\n"
        f"[{bar}]\n"
        f"{'─'*34}\n"
        f"<b>📐 CLV ANALYSIS</b>\n"
        f"  Current odds:     {pred['current_odds']:.3f}\n"
        f"  Predicted close:  {pred['pred_closing']:.3f}\n"
        f"  📈 CLV Edge:      <b>+{pred['clv_edge']:.1f}%</b>\n"
        f"{'─'*34}\n"
        f"<b>🎯 PROBABILITY</b>\n"
        f"  True probability: <b>{pred['true_prob']:.1f}%</b>\n"
        f"  Fair odds:        {fair_odds_from_prob(pred['true_prob']):.3f}\n"
        f"  {safety}\n"
        f"{'─'*34}\n"
        f"<b>💰 KELLY CRITERION</b>\n"
        f"  Bet size:         <b>{pred['bet_pct']:.1f}% of bankroll</b>\n"
        f"  Expected value:   {pred['ev']:+.3f} per unit\n"
        f"  ({int(KELLY_FRACTION*100)}% fractional Kelly — safe mode)\n"
        f"{'─'*34}\n"
        f"<b>🔍 SIGNALS</b>\n"
        f"{reason_text}\n"
        f"{'─'*34}\n"
        f"⏳ <b>Tracking until match ends...</b>\n"
        f"🕒 Predicted at: {datetime.now().strftime('%H:%M:%S')}"
    )


def format_result(pred_info: dict, final_goals: int, final_score: str) -> str:
    signal = pred_info["signal"]
    line   = pred_info["line"]
    won    = (signal == "OVER"  and final_goals > line) or \
             (signal == "UNDER" and final_goals <= line)

    result_emoji = "✅ WIN" if won else "❌ LOSS"
    stats["total"] += 1
    if won:
        stats["wins"] += 1
    else:
        stats["losses"] += 1

    win_rate = round(stats["wins"] / stats["total"] * 100, 1) if stats["total"] > 0 else 0

    return (
        f"{'═'*34}\n"
        f"🏁 <b>MATCH RESULT</b>\n"
        f"{'─'*34}\n"
        f"⚽ {pred_info['league']}\n"
        f"<b>{pred_info['home']}  vs  {pred_info['away']}</b>\n"
        f"{'─'*34}\n"
        f"📊 Final Score: <b>{final_score}</b>  |  Total Goals: <b>{final_goals}</b>\n"
        f"Line: {line}  |  Prediction was: <b>{signal} {line}</b>\n"
        f"{'─'*34}\n"
        f"<b>{result_emoji}</b>\n"
        f"{'─'*34}\n"
        f"<b>📈 SESSION STATS</b>\n"
        f"  Total predictions: {stats['total']}\n"
        f"  Wins:   {stats['wins']}  ✅\n"
        f"  Losses: {stats['losses']}  ❌\n"
        f"  Win rate: {win_rate}%\n"
        f"{'─'*34}\n"
        f"🔍 Hunting for next match...\n"
        f"🕒 {datetime.now().strftime('%H:%M:%S')}"
    )


# ── Result Checker ────────────────────────────────────────────────────────────

def check_active_prediction(live_games: list) -> bool:
    """
    Check if the active prediction match has ended.
    Returns True if match ended and result was sent (ready for new prediction).
    Returns False if match is still live.
    """
    global active_prediction

    if not active_prediction:
        return True  # no active prediction → ready

    eid = active_prediction["eid"]

    # Look for this match in current live games
    match_in_live = None
    for g in live_games:
        if str(get_event_id(g)) == str(eid):
            match_in_live = g
            break

    if match_in_live:
        # Match still live — check if finished
        if is_game_finished(match_in_live):
            score      = get_score(match_in_live)
            final_goals = get_goals(score)
            msg        = format_result(active_prediction, final_goals, score)
            send_telegram(msg)
            log.info(f"Match {eid} finished. Goals={final_goals}. Prediction was {active_prediction['signal']} {active_prediction['line']}")
            active_prediction = None
            return True
        else:
            minute = get_minute(match_in_live)
            log.info(f"Tracking: {active_prediction['home']} vs {active_prediction['away']} — {minute}' played")
            return False
    else:
        # Match disappeared from live feed = likely finished
        # Try result endpoint
        result = get_finished_game(eid)
        if result:
            score = "?"
            goals = 0
            # Try to parse result
            try:
                if isinstance(result, dict):
                    sc = result.get("score", result.get("scores", "0-0"))
                    score = str(sc)
                    goals = get_goals(score)
            except:
                pass

            msg = format_result(active_prediction, goals, score)
            send_telegram(msg)
            log.info(f"Match {eid} ended (left live feed). Result sent.")
        else:
            # Could not get result — send timeout notice
            send_telegram(
                f"⚠️ <b>Match ended (no result data)</b>\n"
                f"{active_prediction['home']} vs {active_prediction['away']}\n"
                f"Prediction was: <b>{active_prediction['signal']} {active_prediction['line']}</b>\n"
                f"Could not verify final score.\n"
                f"🔍 Hunting for next match..."
            )
            log.info(f"Match {eid} left live feed, no result available.")

        active_prediction = None
        return True


# ── Main Loop ─────────────────────────────────────────────────────────────────

def main():
    global active_prediction

    log.info("CLV Pro Bot v2 starting...")
    send_telegram(
        "🤖 <b>InfoRadar CLV Pro Bot v2</b>\n\n"
        "<b>ONE prediction per match — no repeat.</b>\n\n"
        "🔍 Finds strongest CLV signal\n"
        "📌 Locks on that match until it ends\n"
        "🏁 Sends WIN/LOSS result after match\n"
        "🔄 Then hunts for next match\n\n"
        "<b>4-Layer System:</b>\n"
        "  📉 Odds Drift\n"
        "  🦈 Sharp Money\n"
        "  🔮 Closing Line Prediction\n"
        "  📐 Kelly Criterion\n\n"
        f"Min CLV edge: {MIN_CLV_EDGE}%  |  Kelly: {int(KELLY_FRACTION*100)}% fractional\n"
        f"Prob range: {MIN_TRUE_PROB}%–{MAX_TRUE_PROB}%\n"
        f"Scan every: {CHECK_EVERY}s\n\n"
        "Starting hunt... 🎯"
    )

    while True:
        try:
            live_games = get_live_games()

            # ── Step 1: Check if active prediction match has ended ────────────
            ready_for_new = check_active_prediction(live_games)

            # ── Step 2: If locked on a match, skip prediction hunting ─────────
            if not ready_for_new:
                log.info(f"Locked on: {active_prediction['home']} vs {active_prediction['away']} — waiting for result")
                time.sleep(CHECK_EVERY)
                continue

            # ── Step 3: Hunt for the best new prediction ──────────────────────
            best_edge = 0.0
            best_game = None
            best_pred = None

            for game in live_games:
                eid = get_event_id(game)
                if not eid:
                    continue

                # Skip already-finished games
                if is_game_finished(game):
                    continue

                odds = get_odds(eid)
                if not odds:
                    time.sleep(0.4)
                    continue

                pred = analyze_match(game, odds)
                if pred and pred["clv_edge"] > best_edge:
                    best_edge = pred["clv_edge"]
                    best_game = game
                    best_pred = pred

                time.sleep(3)

            # ── Step 4: Lock on best match and send prediction ────────────────
            if best_game and best_pred:
                eid = get_event_id(best_game)

                # Lock this match
                active_prediction = {
                    "eid":        str(eid),
                    "signal":     best_pred["signal"],
                    "line":       best_pred["line"],
                    "alerted_at": datetime.now(),
                    "home":       get_team(best_game, "home"),
                    "away":       get_team(best_game, "away"),
                    "league":     get_league(best_game),
                    "confidence": best_pred["confidence"],
                    "clv_edge":   best_pred["clv_edge"],
                    "bet_pct":    best_pred["bet_pct"],
                    "true_prob":  best_pred["true_prob"],
                    "ev":         best_pred["ev"],
                    "minute":     best_pred["minute"],
                }

                log.info(
                    f"PREDICTION LOCKED: {active_prediction['home']} vs {active_prediction['away']} "
                    f"→ {best_pred['signal']} {best_pred['line']} "
                    f"CLV={best_pred['clv_edge']:.1f}% "
                    f"prob={best_pred['true_prob']:.1f}%"
                )

                send_telegram(format_prediction(best_game, best_pred))

            else:
                log.info("No CLV signal found this round — scanning again soon")

        except Exception as e:
            log.error(f"Loop error: {e}")

        log.info(f"Next scan in {CHECK_EVERY}s...")
        time.sleep(CHECK_EVERY)


if __name__ == "__main__":
    main()
