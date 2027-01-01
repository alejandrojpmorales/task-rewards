import os
import re
import json
import math
import uuid
import base64
import random
import string
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from flask import Flask, redirect, request, session, jsonify, render_template, make_response, has_request_context
import requests
from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# Game-day helper — resets at 03:00 CET so late nights count as the same day
# ---------------------------------------------------------------------------
_CET = ZoneInfo("Europe/Amsterdam")

def game_today() -> str:
    """Return the current game-date string (YYYY-MM-DD).
    Before 03:00 CET the day hasn't turned over yet."""
    now = datetime.now(_CET)
    d = now.date() if now.hour >= 3 else now.date() - timedelta(days=1)
    return d.isoformat()

_ROOT = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, template_folder=os.path.join(_ROOT, "templates"))
app.secret_key = os.environ.get("SECRET_KEY", "change-this-in-production")
# Stay signed in: without a lifetime the cookie dies when the browser closes,
# which on phones is all the time. Every visit renews it.
app.config.update(
    PERMANENT_SESSION_LIFETIME=timedelta(days=365),
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=bool(os.environ.get("VERCEL_ENV")),
)


@app.before_request
def keep_signed_in():
    """Also upgrades cookies issued before sessions were made permanent."""
    if "access_token" in session and not session.permanent:
        session.permanent = True

CLIENT_ID = os.environ.get("TICKTICK_CLIENT_ID")
CLIENT_SECRET = os.environ.get("TICKTICK_CLIENT_SECRET")
REDIRECT_URI = os.environ.get("REDIRECT_URI", "http://localhost:5000/callback")
BASE_URL = "https://api.ticktick.com/open/v1"

FROG_TAG = "🐸"
POMODORO_TAG_2 = "2⏱️"
POMODORO_TAG_4 = "4⏱️"
POMODORO_TAG_6 = "6⏱️"
POMODORO_TAG_8 = "8⏱️"
HIGH_PRIORITY = 5

# Maps TickTick timer name → scoring key
FOCUS_NAME_MAP = {
    "Work":                  "focus_work",
    "Homework":              "focus_homework",
    "Thesis":                "focus_thesis",
    "LONG meeting":          "focus_long_meeting",
    "SHORT meeting":         "focus_short_meeting",
    "Digital Housekeeping":  "focus_digital_housekeeping",
    "Cleaning and ordering": "focus_cleaning",
    "Morning routine":       "focus_morning_routine",
    "Cooking":               "focus_cooking",
    "Class":                 "focus_class",
}

DEFAULT_SCORING = {
    "base_task":          1.0,
    "priority_high":      0.5,
    "tag_frog":           0.8,
    "tag_pomo2":          0.3,
    "tag_pomo4":          0.8,
    "tag_pomo6":          1.2,
    "tag_pomo8":          1.6,
    "habit":              1.0,
    "habit_important":    1.5,
    "forfeit_goal":       2.0,
    "forfeit_missed":     2.0,   # points taken for each missed (failed) Forfeit goal day
    "focus_work":                 1.0,
    "focus_homework":             1.2,
    "focus_thesis":               2.0,
    "focus_long_meeting":         0.5,
    "focus_short_meeting":        0.3,
    "focus_digital_housekeeping": 0.5,
    "focus_cleaning":             0.5,
    "focus_morning_routine":      0.3,
    "focus_cooking":              0.3,
    "focus_class":                0.2,
}

# Fair reward prices. Everything is valued in euros first, so bought and free
# rewards share one scale, then turned into points through a full day's effort:
#   value = euros + hours * free_hour
#   euros per point = hourly_pay * goal_hours * treat_percent% / daily goal
DEFAULT_REWARD_RATES = {
    "hourly_pay":    40.0,   # what an hour of work pays
    "goal_hours":    6.0,    # hours of effort behind a day that reaches the goal
    "treat_percent": 5.0,    # share of those earnings that goes to treats
    "free_hour":     15.0,   # what an hour of a free treat is worth
}

DEFAULT_HABIT_LOW_COMPLETION_THRESHOLD = 15.0
DEFAULT_HABIT_LOW_COMPLETION_BONUS = 0.8
DEFAULT_INACTIVITY_GRACE_DAYS = 7
DEFAULT_INACTIVITY_PENALTY_PERCENT = 25

# Upstash Redis credentials (set in production env vars; absent = use local files)
UPSTASH_URL   = os.environ.get("UPSTASH_REDIS_REST_URL")
UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN")

# Shared secret for the Forfeit bridge (Forfeit has no public API, so approved
# goals are pushed to /api/forfeit/sync instead of being pulled)
FORFEIT_SYNC_TOKEN = os.environ.get("FORFEIT_SYNC_TOKEN")
FORFEIT_SYNC_MAX_DAYS_BACK = 7
# Edge Config connection string (https://edge-config.vercel.com/ecfg_...?token=...).
# A routine writes Forfeit results to the "forfeit_goals" item; the app reads it.
EDGE_CONFIG = os.environ.get("EDGE_CONFIG")
FORFEIT_EDGE_KEY = "forfeit_goals"
FORFEIT_EDGE_CHECK_SECONDS = 300
# Forfeit statuses that count as a missed goal day (penalised once per goal and day)
FORFEIT_MISSED_STATUSES = {"failed", "fail", "missed", "rejected", "expired"}

_DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).parent))

REWARD_CATEGORIES = [
    {"id": "food",     "name": "Food & treats", "emoji": "🍽️"},
    {"id": "wellness", "name": "Self-care",     "emoji": "💆"},
    {"id": "shopping", "name": "Shopping",      "emoji": "🛍️"},
    {"id": "fun",      "name": "Fun & plans",   "emoji": "🎬"},
    {"id": "travel",   "name": "Trips & experiences", "emoji": "✈️"},
    {"id": "other",    "name": "Other",         "emoji": "🎁"},
]
REWARD_CATEGORY_IDS = {c["id"] for c in REWARD_CATEGORIES}

# Real-life treats (no social media). Costs assume a daily goal of ~8 pts.
TREAT_REWARDS = [
    {"name": "Favourite pastry or snack",        "cost": 6,   "category": "food",     "emoji": "🥐"},
    {"name": "Special coffee or bubble tea",     "cost": 8,   "category": "food",     "emoji": "🧋"},
    {"name": "Takeaway night",                   "cost": 30,  "category": "food",     "emoji": "🍕"},
    {"name": "Dinner out somewhere I love",      "cost": 60,  "category": "food",     "emoji": "🍣"},
    {"name": "Bath, face mask & slow evening",   "cost": 10,  "category": "wellness", "emoji": "🛁"},
    {"name": "Massage",                          "cost": 150, "category": "wellness", "emoji": "💆"},
    {"name": "Small buy (book, plant, up to 15 €)", "cost": 40,  "category": "shopping", "emoji": "📚"},
    {"name": "Something from my wishlist (up to 50 €)", "cost": 120, "category": "shopping", "emoji": "🛍️"},
    {"name": "Cinema, concert or a plan out",    "cost": 50,  "category": "fun",      "emoji": "🎟️"},
    {"name": "Trip or special experience",       "cost": 250, "category": "travel",   "emoji": "✈️"},
]

DEFAULT_REWARDS = [
    {"id": str(uuid.uuid4()), "name": "30 min walk",         "cost": 8,  "category": "wellness", "emoji": "🚶"},
    {"id": str(uuid.uuid4()), "name": "Full movie",          "cost": 20, "category": "fun", "emoji": "🎬"},
] + [dict(r, id=str(uuid.uuid4())) for r in TREAT_REWARDS]

# Words that mark a reward as social media (removed by the v2 migration)
SOCIAL_MEDIA_WORDS = ("social", "instagram", "tiktok", "twitter", "reels", "redes",
                      "facebook", "scroll", "threads", "x.com")

def is_break_reward(r: dict) -> bool:
    """Breaks are for mental health, not something to earn, so they are not rewards."""
    n = r.get("name", "").lower()
    return (r.get("unlock_minutes") or 0) > 0 or r.get("category") == "break" or \
        any(w in n for w in ("break", "pausa", "descanso"))


def guess_category(name: str) -> str:
    n = name.lower()
    if any(w in n for w in ("trip", "travel", "viaje", "experience", "experiencia", "getaway", "escapada")):
        return "travel"
    if any(w in n for w in ("movie", "tv", "youtube", "gaming", "game", "cine", "peli", "concert")):
        return "fun"
    if any(w in n for w in ("massage", "masaje", "walk", "bath", "spa", "nap", "siesta")):
        return "wellness"
    if any(w in n for w in ("food", "snack", "coffee", "café", "cafe", "dinner", "lunch", "comida",
                            "cena", "pizza", "sushi", "dessert", "postre", "tea")):
        return "food"
    if any(w in n for w in ("buy", "shop", "compra", "book", "libro", "clothes", "ropa")):
        return "shopping"
    return "other"

DEFAULT_PUNISHMENTS = [
    {"id": str(uuid.uuid4()), "name": "Used a reward for free",  "cost": 5},
    {"id": str(uuid.uuid4()), "name": "Opened a blocked app",    "cost": 10},
]

DEFAULT_MOOD_MULTIPLIERS = {
    "awesome":  1.0,
    "good":     1.1,
    "fine":     1.25,
    "bad":      1.35,
    "terrible": 1.5,
}

MOOD_ORDER = ["awesome", "good", "fine", "bad", "terrible"]

# ---------------------------------------------------------------------------
# Game layer: XP & levels, streak freezes, daily quests, badges
# ---------------------------------------------------------------------------

VERCEL_ENV = os.environ.get("VERCEL_ENV", "")
# Preview deployments share the production database, so they keep their data
# under their own prefix and never touch the real wallet.
KEY_PREFIX = "preview:" if VERCEL_ENV == "preview" else ""
# The sample-data demo is never available on production.
DEMO_ENABLED = VERCEL_ENV != "production"

GAME_VERSION = 3  # 2: game layer; 3: no break rewards, trips added
MAX_STREAK_FREEZES = 2
STREAK_FREEZE_EVERY = 7          # earn a freeze every 7 days of streak

LEVEL_TITLES = ["Spark", "Seedling", "Sprout", "Sapling", "Explorer", "Builder",
                "Achiever", "Trailblazer", "Champion", "Master", "Legend"]


def xp_needed(level: int) -> int:
    """XP needed to go from `level` to `level + 1` (20, 30, 40, ...)."""
    return 20 + 10 * (level - 1)


def level_info(xp: float) -> dict:
    level, rest = 1, max(0.0, float(xp or 0))
    while rest >= xp_needed(level):
        rest -= xp_needed(level)
        level += 1
    title = LEVEL_TITLES[level - 1] if level <= len(LEVEL_TITLES) else f"Legend {level - len(LEVEL_TITLES) + 1}"
    need = xp_needed(level)
    return {"level": level, "title": title, "xp_in_level": round(rest, 1),
            "xp_for_next": need, "xp_to_next": round(need - rest, 1)}


def streak_daily_bonus_for(streak: int) -> int:
    if streak >= 30: return 5
    if streak >= 14: return 3
    if streak >= 7:  return 2
    if streak >= 3:  return 1
    return 0


QUEST_POOL = [
    {"id": "tasks3",    "icon": "✅", "title": "Complete 3 tasks",           "metric": "tasks",    "target": 3, "reward": 2.0},
    {"id": "tasks5",    "icon": "🚀", "title": "Complete 5 tasks",           "metric": "tasks",    "target": 5, "reward": 3.0},
    {"id": "frog",      "icon": "🐸", "title": "Eat a frog",                 "metric": "frogs",    "target": 1, "reward": 2.0},
    {"id": "habits2",   "icon": "🌱", "title": "Check in 2 habits",          "metric": "habits",   "target": 2, "reward": 1.5},
    {"id": "focus2",    "icon": "🍅", "title": "Finish 2 focus sessions",    "metric": "focus",    "target": 2, "reward": 1.5},
    {"id": "priority1", "icon": "⚡", "title": "Finish a high-priority task", "metric": "priority", "target": 1, "reward": 1.5},
]
GOAL_QUEST = {"id": "goal", "icon": "🎯", "title": "Reach your daily goal", "metric": "goal", "target": 1, "reward": 3.0}

ACHIEVEMENTS = [
    {"id": "first_task", "icon": "👣", "title": "First step",     "desc": "Complete your first task",        "stat": "tasks",      "target": 1},
    {"id": "tasks_50",   "icon": "🏅", "title": "Half century",   "desc": "Complete 50 tasks",               "stat": "tasks",      "target": 50},
    {"id": "tasks_200",  "icon": "🏆", "title": "Task machine",   "desc": "Complete 200 tasks",              "stat": "tasks",      "target": 200},
    {"id": "frog_10",    "icon": "🐸", "title": "Frog eater",     "desc": "Eat 10 frogs",                    "stat": "frogs",      "target": 10},
    {"id": "habits_25",  "icon": "🌱", "title": "Habit builder",  "desc": "25 habit check-ins",              "stat": "habits",     "target": 25},
    {"id": "focus_25",   "icon": "🍅", "title": "Deep diver",     "desc": "25 focus sessions",               "stat": "focus",      "target": 25},
    {"id": "goals_10",   "icon": "🎯", "title": "Goal getter",    "desc": "Reach your daily goal 10 times",  "stat": "goals_hit",  "target": 10},
    {"id": "quests_20",  "icon": "🗺️", "title": "Quest master",   "desc": "Finish 20 daily quests",          "stat": "quests",     "target": 20},
    {"id": "streak_7",   "icon": "🔥", "title": "On fire",        "desc": "Reach a 7-day streak",            "stat": "best_streak", "target": 7},
    {"id": "streak_30",  "icon": "☄️", "title": "Unstoppable",    "desc": "Reach a 30-day streak",           "stat": "best_streak", "target": 30},
    {"id": "level_5",    "icon": "⭐", "title": "Level 5",        "desc": "Reach level 5",                   "stat": "level",      "target": 5},
    {"id": "level_10",   "icon": "🌟", "title": "Level 10",       "desc": "Reach level 10",                  "stat": "level",      "target": 10},
    {"id": "treat_1",    "icon": "🎁", "title": "Treat yourself", "desc": "Redeem your first reward",        "stat": "redeemed",   "target": 1},
    {"id": "comeback",   "icon": "🌅", "title": "Welcome back",   "desc": "Come back after a few days away", "stat": "comebacks",  "target": 1},
]


# ---------------------------------------------------------------------------
# Storage abstraction — Upstash Redis in production, JSON files locally
# ---------------------------------------------------------------------------

def _kv_key(key: str) -> str:
    prefix = KEY_PREFIX
    if has_request_context() and session.get("demo"):
        prefix += "demo:"
    return prefix + key


def kv_get(key: str):
    key = _kv_key(key)
    if UPSTASH_URL:
        r = requests.post(
            UPSTASH_URL,
            headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
            json=["GET", key],
        )
        if r.ok:
            result = r.json().get("result")
            if result:
                return json.loads(result)
        return None
    else:
        path = _DATA_DIR / f"{key.replace(':', '_')}.json"
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return None


def kv_set(key: str, value):
    key = _kv_key(key)
    if UPSTASH_URL:
        requests.post(
            UPSTASH_URL,
            headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
            json=["SET", key, json.dumps(value, ensure_ascii=False)],
        )
    else:
        path = _DATA_DIR / f"{key.replace(':', '_')}.json"
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def task_score(task, scoring=None):
    s = scoring or DEFAULT_SCORING
    score = s.get("base_task", DEFAULT_SCORING["base_task"])
    breakdown = []
    if task.get("priority") == HIGH_PRIORITY:
        b = s.get("priority_high", DEFAULT_SCORING["priority_high"])
        score += b
        breakdown.append(f"high priority +{b}")
    tags = task.get("tags") or []
    if FROG_TAG in tags:
        b = s.get("tag_frog", DEFAULT_SCORING["tag_frog"])
        score += b
        breakdown.append(f"🐸 +{b}")
    for tag, key in [(POMODORO_TAG_2, "tag_pomo2"), (POMODORO_TAG_4, "tag_pomo4"), (POMODORO_TAG_6, "tag_pomo6"), (POMODORO_TAG_8, "tag_pomo8")]:
        if tag in tags:
            b = s.get(key, DEFAULT_SCORING[key])
            score += b
            breakdown.append(f"{tag} +{b}")
    return round(score, 1), breakdown


def points_guide(scoring: dict) -> dict:
    """What task_score adds for each thing, so the editor can show it live."""
    get = lambda k: scoring.get(k, DEFAULT_SCORING[k])
    return {"base": get("base_task"), "high": get("priority_high"), "tags": {
        FROG_TAG: get("tag_frog"), POMODORO_TAG_2: get("tag_pomo2"), POMODORO_TAG_4: get("tag_pomo4"),
        POMODORO_TAG_6: get("tag_pomo6"), POMODORO_TAG_8: get("tag_pomo8")}}


def habit_completion_percent(habit):
    """Return TickTick's habit completion percentage when the API exposes it."""
    for key in ("completionRate", "completionPercentage", "accomplishment", "progress"):
        value = habit.get(key)
        if isinstance(value, dict):
            value = value.get("percentage", value.get("percent", value.get("value")))
        try:
            value = float(value)
        except (TypeError, ValueError):
            continue
        if 0 <= value <= 1:
            value *= 100
        if 0 <= value <= 100:
            return value

    count_pairs = (
        ("completedCount", "totalCount"),
        ("completedCycles", "totalCycles"),
        ("totalCheckIns", "targetDays"),
        ("completedCheckIns", "totalCheckIns"),
    )
    for completed_key, total_key in count_pairs:
        try:
            completed = float(habit.get(completed_key))
            total = float(habit.get(total_key))
        except (TypeError, ValueError):
            continue
        if total > 0 and 0 <= completed <= total:
            return completed / total * 100
    return None


def habit_score(habit, scoring, wallet):
    is_important = "❗" in (habit.get("name") or "")
    score_key = "habit_important" if is_important else "habit"
    score = scoring.get(score_key, DEFAULT_SCORING[score_key])
    breakdown = []
    if is_important:
        breakdown.append("❗ important habit")
    completion = habit_completion_percent(habit)
    threshold = wallet.get("habit_low_completion_threshold",
                           DEFAULT_HABIT_LOW_COMPLETION_THRESHOLD)
    bonus = wallet.get("habit_low_completion_bonus",
                       DEFAULT_HABIT_LOW_COMPLETION_BONUS)
    if (wallet.get("habit_low_completion_bonus_enabled", False)
            and completion is not None and completion < threshold):
        score += bonus
        breakdown.append(f"low completion ({completion:.0f}%) +{bonus}")
    return round(score, 1), breakdown, completion


# ---------------------------------------------------------------------------
# Daily state
# ---------------------------------------------------------------------------

def load_state(today: str) -> dict:
    s = kv_get(f"state:{today}")
    if isinstance(s, dict) and s.get("date") == today:
        if "focuses" not in s:
            s["focuses"] = []
        s.setdefault("forfeits", [])
        return s
    return {"date": today, "tasks": [], "habits": [], "focuses": [], "forfeits": []}


def state_items(state: dict) -> list:
    return (state.get("tasks", []) + state.get("habits", [])
            + state.get("focuses", []) + state.get("forfeits", []))


def save_state(state: dict):
    kv_set(f"state:{state['date']}", state)


# ---------------------------------------------------------------------------
# Wallet
# ---------------------------------------------------------------------------

def load_wallet() -> dict:
    w = kv_get("wallet")
    if isinstance(w, dict):
        if "scoring" not in w:
            w["scoring"] = DEFAULT_SCORING.copy()
        else:
            if "tag_pomo" in w["scoring"] and "tag_pomo4" not in w["scoring"]:
                w["scoring"]["tag_pomo4"] = w["scoring"].pop("tag_pomo")
            for key, default in DEFAULT_SCORING.items():
                w["scoring"].setdefault(key, default)
        w.setdefault("secure_folder", {"password": None, "active_unlock": None})
        w.setdefault("punishments", DEFAULT_PUNISHMENTS)
        w.setdefault("last_activity_at", None)
        w.setdefault("inactivity_punished_at", None)  # kept for migration compat
        w.setdefault("inactivity_days_penalized", 0)
        w.setdefault("inactivity_reference_balance", None)
        w.setdefault("inactivity_grace_days", DEFAULT_INACTIVITY_GRACE_DAYS)
        w.setdefault("inactivity_penalty_percent", DEFAULT_INACTIVITY_PENALTY_PERCENT)
        w.setdefault("streak", 0)
        w.setdefault("last_active_date", None)
        w.setdefault("daily_goal", 8.0)
        w.setdefault("balance_cap", None)
        w.setdefault("active_multiplier", 1.0)
        w.setdefault("transactions", [])
        w.setdefault("last_break_at", None)
        w.setdefault("daily_break_count", 0)
        w.setdefault("daily_break_date", None)
        w.setdefault("max_breaks_per_day", 3)
        w.setdefault("custom_focus_names", {})
        w.setdefault("forfeit_goals", {})
        w.setdefault("forfeit_goal_values", {})
        w.setdefault("forfeit_goal_penalties", {})
        w.setdefault("forfeit_penalized", {})
        # Missed-goal penalties start on the day this feature first runs (no back-charging)
        w.setdefault("forfeit_penalty_since", game_today())
        w.setdefault("today_mood", None)
        w.setdefault("mood_date", None)
        w.setdefault("mood_history", {})
        if w.get("today_mood") and w.get("mood_date") and w["mood_date"] not in w["mood_history"]:
            w["mood_history"][w["mood_date"]] = w["today_mood"]
        w.setdefault("mood_multipliers", DEFAULT_MOOD_MULTIPLIERS.copy())
        for mood in MOOD_ORDER:
            w["mood_multipliers"].setdefault(mood, DEFAULT_MOOD_MULTIPLIERS[mood])
        w.setdefault("streak_daily_bonus_date", None)
        w.setdefault("habit_low_completion_bonus_enabled", False)
        w.setdefault("habit_low_completion_threshold", DEFAULT_HABIT_LOW_COMPLETION_THRESHOLD)
        w.setdefault("habit_low_completion_bonus", DEFAULT_HABIT_LOW_COMPLETION_BONUS)
        migrate_game(w)
        return w
    return {"balance": 0.0, "credited_date": "", "credited_today": 0.0,
            "rewards": DEFAULT_REWARDS, "punishments": DEFAULT_PUNISHMENTS,
            "scoring": DEFAULT_SCORING.copy(),
            "secure_folder": {"password": None, "active_unlock": None},
            "last_activity_at": None, "inactivity_punished_at": None,
            "streak": 0, "last_active_date": None, "daily_goal": 8.0,
            "balance_cap": None, "active_multiplier": 1.0, "transactions": [],
            "inactivity_penalty_schedule": 2,
            "inactivity_grace_days": DEFAULT_INACTIVITY_GRACE_DAYS,
            "inactivity_penalty_percent": DEFAULT_INACTIVITY_PENALTY_PERCENT,
            "last_break_at": None, "daily_break_count": 0,
            "daily_break_date": None, "max_breaks_per_day": 3,
            "custom_focus_names": {}, "today_mood": None, "mood_date": None,
            "forfeit_goals": {}, "forfeit_goal_values": {},
            "forfeit_goal_penalties": {}, "forfeit_penalized": {},
            "forfeit_penalty_since": game_today(),
            "mood_multipliers": DEFAULT_MOOD_MULTIPLIERS.copy(),
            "streak_daily_bonus_date": None,
            "habit_low_completion_bonus_enabled": False,
            "habit_low_completion_threshold": DEFAULT_HABIT_LOW_COMPLETION_THRESHOLD,
            "habit_low_completion_bonus": DEFAULT_HABIT_LOW_COMPLETION_BONUS,
            "game_version": GAME_VERSION, "xp": 0.0, "streak_freezes": 1,
            "best_streak": 0, "active_dates": [], "freeze_used_dates": [],
            "daily_totals": {}, "stats": {}, "achievements": {},
            "quests_date": None, "quests_claimed": [], "bonus_date": None,
            "bonus_today": 0.0, "goal_hit_date": None, "level_seen": 1,
            }


def migrate_game(w: dict):
    """Add the game-layer fields to an existing wallet (runs once)."""
    w.setdefault("xp", None)
    w.setdefault("streak_freezes", 1)
    w.setdefault("best_streak", w.get("streak", 0))
    w.setdefault("active_dates", [])
    w.setdefault("freeze_used_dates", [])
    w.setdefault("daily_totals", {})
    w.setdefault("stats", {})
    w.setdefault("achievements", {})
    w.setdefault("quests_date", None)
    w.setdefault("quests_claimed", [])
    w.setdefault("bonus_date", None)
    w.setdefault("bonus_today", 0.0)
    w.setdefault("goal_hit_date", None)
    version = w.get("game_version", 0)
    if version >= GAME_VERSION:
        return
    if version < 2:
        _migrate_game_layer(w)
    # Rewards: drop social media and breaks, add real-life treats, give everything a category.
    _migrate_rewards(w)
    w["level_seen"] = w.get("level_seen") or level_info(w["xp"] or 0)["level"]
    w["game_version"] = GAME_VERSION


def _migrate_game_layer(w: dict):
    """XP, recent activity and counters for wallets from before the game layer."""
    # Lifetime XP: everything earned so far = what's left + what was spent.
    spent = sum(-t.get("amount", 0) for t in w.get("transactions", [])
                if t.get("type") in ("redeem",) and t.get("amount", 0) < 0)
    if w.get("xp") is None:
        w["xp"] = round(max(0.0, w.get("balance", 0.0)) + spent, 1)
    # Rebuild recent activity and counters from the last 14 days.
    today = date.fromisoformat(game_today())
    stats = w["stats"]
    for i in range(14):
        d = (today - timedelta(days=i)).isoformat()
        st = kv_get(f"state:{d}")
        if not (isinstance(st, dict) and st.get("date") == d):
            continue
        items = state_items(st)
        if items and d not in w["active_dates"]:
            w["active_dates"].append(d)
        w["daily_totals"].setdefault(d, round(sum(x["score"] for x in items), 1))
        stats["tasks"] = stats.get("tasks", 0) + len(st.get("tasks", []))
        stats["frogs"] = stats.get("frogs", 0) + sum(1 for t in st.get("tasks", []) if FROG_TAG in (t.get("tags") or []))
        stats["habits"] = stats.get("habits", 0) + len(st.get("habits", []))
        stats["focus"] = stats.get("focus", 0) + len(st.get("focuses", []))
    w["active_dates"] = sorted(w["active_dates"])[-60:]
    w["level_seen"] = level_info(w["xp"])["level"]


def _migrate_rewards(w: dict):
    kept = [r for r in w.get("rewards", [])
            if not any(word in r.get("name", "").lower() for word in SOCIAL_MEDIA_WORDS)
            and not is_break_reward(r)]
    names = {r.get("name", "").lower() for r in kept}
    for r in kept:
        if r.get("category") not in REWARD_CATEGORY_IDS:
            r["category"] = guess_category(r.get("name", ""))
        r.setdefault("emoji", next((c["emoji"] for c in REWARD_CATEGORIES if c["id"] == r["category"]), "🎁"))
    for t in TREAT_REWARDS:
        if t["name"].lower() not in names:
            kept.append(dict(t, id=str(uuid.uuid4())))
    w["rewards"] = kept


def add_points(wallet: dict, amount: float):
    """Add spendable points and the same amount of lifetime XP."""
    wallet["balance"] = round(wallet.get("balance", 0.0) + amount, 1)
    if amount > 0:
        wallet["xp"] = round((wallet.get("xp") or 0.0) + amount, 1)


def bump_stat(wallet: dict, key: str, n: int = 1):
    stats = wallet.setdefault("stats", {})
    stats[key] = stats.get(key, 0) + n


def add_bonus_today(wallet: dict, today: str, amount: float):
    if wallet.get("bonus_date") != today:
        wallet["bonus_date"] = today
        wallet["bonus_today"] = 0.0
    wallet["bonus_today"] = round(wallet.get("bonus_today", 0.0) + amount, 1)


def daily_quests(today: str) -> list:
    rnd = random.Random(f"quests-{today}")
    return rnd.sample(QUEST_POOL, 2) + [GOAL_QUEST]


def quest_metrics(state: dict, today_total: float, daily_goal: float) -> dict:
    tasks = state.get("tasks", [])
    return {
        "tasks": len(tasks),
        "frogs": sum(1 for t in tasks if FROG_TAG in (t.get("tags") or [])),
        "priority": sum(1 for t in tasks if t.get("priority") == HIGH_PRIORITY),
        "habits": len(state.get("habits", [])),
        "focus": len(state.get("focuses", [])),
        "goal": 1 if daily_goal and today_total >= daily_goal else 0,
    }


def run_quests(wallet: dict, state: dict, today: str, today_total: float) -> tuple:
    """Return (quests with progress, newly completed quests). Credits rewards once."""
    if wallet.get("quests_date") != today:
        wallet["quests_date"] = today
        wallet["quests_claimed"] = []
    metrics = quest_metrics(state, today_total, wallet.get("daily_goal", 8.0))
    out, new = [], []
    for q in daily_quests(today):
        progress = min(metrics.get(q["metric"], 0), q["target"])
        done = progress >= q["target"]
        if done and q["id"] not in wallet["quests_claimed"]:
            wallet["quests_claimed"].append(q["id"])
            add_points(wallet, q["reward"])
            add_bonus_today(wallet, today, q["reward"])
            bump_stat(wallet, "quests")
            add_transaction(wallet, "quest", f"Quest done: {q['title']} {q['icon']}", q["reward"])
            new.append(q)
        out.append({**q, "progress": progress, "done": done})
    return out, new


def check_achievements(wallet: dict) -> list:
    stats = dict(wallet.get("stats", {}))
    stats["best_streak"] = wallet.get("best_streak", 0)
    stats["level"] = level_info(wallet.get("xp", 0))["level"]
    got = wallet.setdefault("achievements", {})
    new = []
    for a in ACHIEVEMENTS:
        if a["id"] not in got and stats.get(a["stat"], 0) >= a["target"]:
            got[a["id"]] = game_today()
            new.append(a)
    return new


def achievements_view(wallet: dict) -> list:
    stats = dict(wallet.get("stats", {}))
    stats["best_streak"] = wallet.get("best_streak", 0)
    stats["level"] = level_info(wallet.get("xp", 0))["level"]
    got = wallet.get("achievements", {})
    return [{**a, "unlocked": a["id"] in got, "date": got.get(a["id"]),
             "progress": min(stats.get(a["stat"], 0), a["target"])} for a in ACHIEVEMENTS]


def week_view(wallet: dict, today: str) -> list:
    t = date.fromisoformat(today)
    active = set(wallet.get("active_dates", []))
    frozen = set(wallet.get("freeze_used_dates", []))
    days = []
    for i in range(6, -1, -1):
        d = (t - timedelta(days=i)).isoformat()
        days.append({"date": d, "active": d in active, "frozen": d in frozen, "today": d == today})
    return days


def average_daily(wallet: dict, today: str) -> float:
    t = date.fromisoformat(today)
    totals = wallet.get("daily_totals", {})
    vals = [totals.get((t - timedelta(days=i)).isoformat(), 0) for i in range(1, 8)]
    vals = [v for v in vals if v > 0]
    return round(sum(vals) / len(vals), 1) if vals else 0.0


def save_wallet(wallet: dict):
    kv_set("wallet", wallet)


def _slug(name: str) -> str:
    """Convert a timer display name to a scoring key, e.g. 'My Class' → 'focus_my_class'."""
    import re
    return "focus_" + re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def resolve_focus_key(name: str, wallet: dict) -> str:
    """Return the scoring key for a focus timer name, auto-creating it if unknown."""
    # Check static map first
    if name in FOCUS_NAME_MAP:
        return FOCUS_NAME_MAP[name]
    # Check custom map
    custom = wallet.setdefault("custom_focus_names", {})
    if name in custom:
        return custom[name]
    # New timer — register it
    key = _slug(name)
    custom[name] = key
    wallet["scoring"].setdefault(key, 0.2)
    return key


def all_focus_names(wallet: dict) -> dict:
    """Return {scoring_key: display_name} for every known focus timer."""
    result = {v: k for k, v in FOCUS_NAME_MAP.items()}
    for display, key in wallet.get("custom_focus_names", {}).items():
        result[key] = display
    return result


def forfeit_goal_penalty(goal_id: str, wallet: dict) -> float:
    """Per-goal penalty if set in Settings, otherwise the default missed-goal penalty."""
    value = wallet.get("forfeit_goal_penalties", {}).get(goal_id)
    if value is None:
        value = wallet["scoring"].get("forfeit_missed", DEFAULT_SCORING["forfeit_missed"])
    return float(value)


def apply_forfeit_miss(wallet: dict, goal_id: str, name: str, day: str) -> dict | None:
    """Take points for a missed Forfeit goal day, once per goal and day.
    Returns what was taken, or None if this day was already penalised."""
    key = f"{goal_id}:{day}"
    penalized = wallet.setdefault("forfeit_penalized", {})
    if key in penalized or day < wallet.get("forfeit_penalty_since", day):
        return None
    amount = round(forfeit_goal_penalty(goal_id, wallet), 1)
    taken = round(min(amount, max(0.0, wallet.get("balance", 0.0))), 1)
    wallet["balance"] = round(wallet.get("balance", 0.0) - taken, 1)
    penalized[key] = taken
    if len(penalized) > 400:  # keep the newest entries only
        for old in sorted(penalized, key=lambda k: k.rsplit(":", 1)[-1])[:len(penalized) - 400]:
            penalized.pop(old, None)
    if amount > 0:
        add_transaction(wallet, "forfeit_missed", f"Missed Forfeit goal ({day}): {name}", -taken)
    return {"goal_id": goal_id, "date": day, "name": name, "penalty": taken}


def refund_forfeit_miss(wallet: dict, goal_id: str, name: str, day: str) -> float:
    """If a penalised day is later approved (e.g. an appeal won), give the points back."""
    taken = wallet.get("forfeit_penalized", {}).pop(f"{goal_id}:{day}", None)
    if not taken:
        return 0.0
    wallet["balance"] = round(wallet.get("balance", 0.0) + taken, 1)
    add_transaction(wallet, "forfeit", f"Penalty refunded, goal approved ({day}): {name}", taken)
    return taken


def forfeit_goal_points(goal_id: str, wallet: dict) -> float:
    """Per-goal value if set in Settings, otherwise the default Forfeit goal score."""
    value = wallet.get("forfeit_goal_values", {}).get(goal_id)
    if value is None:
        value = wallet["scoring"].get("forfeit_goal", DEFAULT_SCORING["forfeit_goal"])
    return value


def credit_points(wallet: dict, today: str, today_total: float):
    if wallet.get("credited_date") != today:
        wallet["credited_date"] = today
        wallet["credited_today"] = 0.0
    prev = wallet.get("credited_today", 0.0)
    if today_total > prev:
        add_points(wallet, today_total - prev)
        wallet["credited_today"] = today_total
    totals = wallet.setdefault("daily_totals", {})
    totals[today] = max(totals.get(today, 0), today_total)
    for d in sorted(totals)[:-30]:
        totals.pop(d, None)


# ---------------------------------------------------------------------------
# Streak & transactions
# ---------------------------------------------------------------------------

def update_streak(wallet: dict, today: str, had_activity: bool) -> dict:
    """Update the streak. A missed day uses a streak freeze instead of
    breaking the streak. Returns events for the UI."""
    t = date.fromisoformat(today)
    yesterday = (t - timedelta(days=1)).isoformat()
    last = wallet.get("last_active_date")
    events = {}
    if had_activity and last != today:
        missed = (t - date.fromisoformat(last)).days - 1 if last else 0
        freezes = wallet.get("streak_freezes", 0)
        if last == yesterday:
            wallet["streak"] = wallet.get("streak", 0) + 1
        elif last and 0 < missed <= freezes and wallet.get("streak", 0) > 0:
            wallet["streak_freezes"] = freezes - missed
            wallet["streak"] = wallet.get("streak", 0) + 1
            used = [(t - timedelta(days=i)).isoformat() for i in range(1, missed + 1)]
            wallet["freeze_used_dates"] = sorted(set(wallet.get("freeze_used_dates", []) + used))[-30:]
            events["freeze_used"] = missed
        else:
            wallet["streak"] = 1
            if last and missed >= 3:
                bump_stat(wallet, "comebacks")
                events["comeback"] = True
        wallet["last_active_date"] = today
        dates = wallet.setdefault("active_dates", [])
        if today not in dates:
            dates.append(today)
        wallet["active_dates"] = sorted(dates)[-60:]
        streak = wallet["streak"]
        wallet["best_streak"] = max(wallet.get("best_streak", 0), streak)
        if streak % STREAK_FREEZE_EVERY == 0 and wallet.get("streak_freezes", 0) < MAX_STREAK_FREEZES:
            wallet["streak_freezes"] = wallet.get("streak_freezes", 0) + 1
            events["freeze_earned"] = True
        events["streak_extended"] = streak
    elif not had_activity and last and last < yesterday:
        missed = (t - date.fromisoformat(last)).days - 1
        if missed > wallet.get("streak_freezes", 0):
            wallet["streak"] = 0
    return events


def streak_status(wallet: dict, today: str) -> str:
    """done | waiting (alive, today not done yet) | frozen (alive thanks to a freeze) | none"""
    last = wallet.get("last_active_date")
    if wallet.get("streak", 0) <= 0 or not last:
        return "none"
    if last == today:
        return "done"
    missed = (date.fromisoformat(today) - date.fromisoformat(last)).days - 1
    if missed <= 0:
        return "waiting"
    if missed <= wallet.get("streak_freezes", 0):
        return "frozen"
    return "none"


def add_transaction(wallet: dict, type_: str, description: str, amount: float):
    txns = wallet.setdefault("transactions", [])
    txns.append({
        "ts":      datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "type":    type_,
        "desc":    description,
        "amount":  round(amount, 1),
        "balance": round(wallet.get("balance", 0), 1),
    })
    wallet["transactions"] = txns[-100:]


# ---------------------------------------------------------------------------
# Inactivity punishment
# ---------------------------------------------------------------------------

def check_inactivity_punishment(wallet: dict, state: dict) -> dict:
    """Wait for the configured grace period, then progressively penalize inactivity.
    Habits, tasks, and focus sessions all count as activity.
    Returns a dict: {applied, pct, amount, days}"""
    empty = {"applied": False, "pct": 0, "amount": 0.0, "days": 0}

    # Existing wallets tracked penalties on the old 24-hour schedule. Preserve
    # any balance already removed, but start tracking future penalties anew.
    if wallet.get("inactivity_penalty_schedule") != 2:
        wallet["inactivity_days_penalized"] = 0
        wallet["inactivity_reference_balance"] = None
        wallet["inactivity_penalty_schedule"] = 2

    last_activity = wallet.get("last_activity_at")
    if not last_activity:
        return empty

    # Any items in today's stored state = user was active today (habits count!)
    all_items = state_items(state)
    if all_items:
        # Reset inactivity tracking if there is already stored activity
        wallet["inactivity_days_penalized"] = 0
        wallet["inactivity_reference_balance"] = None
        return empty

    now = datetime.now(timezone.utc)
    last_dt = datetime.fromisoformat(last_activity)
    hours_inactive = (now - last_dt).total_seconds() / 3600

    grace_days = wallet.get("inactivity_grace_days", DEFAULT_INACTIVITY_GRACE_DAYS)
    penalty_percent = wallet.get("inactivity_penalty_percent",
                                  DEFAULT_INACTIVITY_PENALTY_PERCENT)
    if hours_inactive < grace_days * 24:
        return empty

    # The first penalty lands at the end of the grace period, then daily.
    days_inactive = min(
        int(hours_inactive / 24) - grace_days + 1,
        (100 + penalty_percent - 1) // penalty_percent,
    )
    days_penalized = wallet.get("inactivity_days_penalized", 0)

    if days_inactive <= days_penalized:
        return empty  # Already applied for this many days

    # On the first penalty day, snapshot the reference balance
    if days_penalized == 0:
        wallet["inactivity_reference_balance"] = wallet.get("balance", 0.0)
        wallet["streak"] = 0  # break streak on day 1

    ref = wallet.get("inactivity_reference_balance") or wallet.get("balance", 0.0)

    # Cumulative penalty vs the reference balance, then subtract what's already been taken
    penalty_fraction = penalty_percent / 100
    old_pct = min(days_penalized * penalty_fraction, 1.0)
    new_pct = min(days_inactive * penalty_fraction, 1.0)
    penalty_amount = round((new_pct - old_pct) * ref, 1)

    wallet["balance"] = max(0.0, round(wallet.get("balance", 0.0) - penalty_amount, 1))
    wallet["inactivity_days_penalized"] = days_inactive
    wallet["inactivity_punished_at"] = now.isoformat()

    pct_label = int(new_pct * 100)
    desc = f"Inactivity day {days_inactive}: −{pct_label}% of balance 💀"
    add_transaction(wallet, "inactivity", desc, -penalty_amount)

    return {"applied": True, "pct": pct_label, "amount": penalty_amount, "days": days_inactive}


# ---------------------------------------------------------------------------
# Secure Folder helpers
# ---------------------------------------------------------------------------

def get_secure_folder_status(wallet: dict) -> dict:
    sf = wallet.get("secure_folder") or {}
    unlock = sf.get("active_unlock")
    if not unlock:
        return {"unlocked": False, "password": None, "expires_at": None, "seconds_left": 0, "reward_name": None}
    expires_at = datetime.fromisoformat(unlock["expires_at"])
    now = datetime.now(timezone.utc)
    seconds_left = max(0, int((expires_at - now).total_seconds()))
    if seconds_left == 0:
        wallet["secure_folder"]["active_unlock"] = None
        return {"unlocked": False, "password": None, "expires_at": None, "seconds_left": 0, "reward_name": None}
    return {
        "unlocked": True,
        "password": sf.get("password"),
        "expires_at": unlock["expires_at"],
        "seconds_left": seconds_left,
        "reward_name": unlock.get("reward_name"),
    }


# ---------------------------------------------------------------------------
# TickTick helpers
# ---------------------------------------------------------------------------

def auth_headers():
    return {"Authorization": f"Bearer {session.get('access_token')}"}


def token_rejected(errors: list) -> bool:
    """True when TickTick no longer accepts the token, so the user must reconnect."""
    return any(" 401" in (e or "") for e in errors)


def local_date(stamp: str) -> str:
    """Calendar day of a TickTick timestamp. They come in UTC, so an all-day task
    for the 2nd reads "…-01T23:00:00+0000" and must be converted first."""
    if not stamp:
        return ""
    try:
        return datetime.strptime(stamp.replace("Z", "+0000"), "%Y-%m-%dT%H:%M:%S%z").astimezone(_CET).date().isoformat()
    except ValueError:
        try:
            return datetime.strptime(stamp.replace("Z", "+0000"), "%Y-%m-%dT%H:%M:%S.%f%z").astimezone(_CET).date().isoformat()
        except ValueError:
            return stamp[:10]


def parse_stamp(stamp: str) -> datetime:
    """TickTick timestamp as wall-clock time in the app's time zone."""
    fmt = "%Y-%m-%dT%H:%M:%S.%f%z" if "." in stamp else "%Y-%m-%dT%H:%M:%S%z"
    return datetime.strptime(stamp.replace("Z", "+0000"), fmt).astimezone(_CET).replace(tzinfo=None)


def to_stamp(wall: datetime) -> str:
    return wall.replace(tzinfo=_CET).strftime("%Y-%m-%dT%H:%M:%S%z")


def local_time(stamp: str) -> str:
    try:
        return parse_stamp(stamp).strftime("%H:%M")
    except ValueError:
        return ""


def reschedule(task: dict, day: str, time_: str) -> dict:
    """Date fields that put a task on a day, all day or at a time. A block keeps
    its length. Raises ValueError for an invalid day or time."""
    if not day:
        return {"startDate": None, "dueDate": None}
    target = datetime.strptime(f"{day} {time_ or '00:00'}", "%Y-%m-%d %H:%M")
    start, due = task.get("startDate") or task.get("dueDate"), task.get("dueDate") or task.get("startDate")
    length = timedelta()
    if start:
        s, d = parse_stamp(start), parse_stamp(due)
        if bool(task.get("isAllDay", True)) == (not time_) and d > s:
            length = d - s
            # The day shown for a task is the one it is due on
            target -= timedelta(days=(d.date() - s.date()).days)
    return {"startDate": to_stamp(target), "dueDate": to_stamp(target + length), "isAllDay": not time_}


def get_basic_auth():
    creds = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    return f"Basic {creds}"


def fetch_completed_tasks(headers):
    if session.get("demo"):
        return demo_completed_tasks(), None
    today = game_today()
    start = f"{today}T00:00:00.000+0000"
    end   = f"{today}T23:59:59.000+0000"
    resp = requests.post(
        f"{BASE_URL}/task/completed",
        headers=headers,
        json={"startDate": start, "endDate": end},
    )
    if not resp.ok:
        return None, f"task/completed failed {resp.status_code}: {resp.text}"
    data = resp.json()
    return data if isinstance(data, list) else [], None


def fetch_habits(headers):
    if session.get("demo"):
        return demo_habits(), None
    resp = requests.get(f"{BASE_URL}/habit", headers=headers)
    if not resp.ok:
        return None, f"habit list failed {resp.status_code}: {resp.text}"
    data = resp.json()
    return data if isinstance(data, list) else [], None


def fetch_pomodoros(headers):
    """GET /open/v1/focus — fetch completed pomodoros for today (type=0)."""
    if session.get("demo"):
        return demo_focuses(), None
    today = game_today()
    resp = requests.get(
        f"{BASE_URL}/focus",
        headers=headers,
        params={
            "from": f"{today}T00:00:00+0000",
            "to":   f"{today}T23:59:59+0000",
            "type": 0,
        },
    )
    if not resp.ok:
        return None, f"focus failed {resp.status_code}: {resp.text}"
    data = resp.json()
    return data if isinstance(data, list) else [], None


def focus_name(focus: dict) -> str:
    """Extract the timer name from a focus record."""
    tasks = focus.get("tasks") or []
    if tasks and tasks[0].get("timerName"):
        return tasks[0]["timerName"]
    return focus.get("note") or ""


# ---------------------------------------------------------------------------
# Pending tasks
# ---------------------------------------------------------------------------

def estimate_task_hours(task: dict) -> tuple:
    """Return (min_hours, max_hours) estimate for a task.
    Calendar blocks (startDate != dueDate) return exact duration.
    Otherwise uses ⏱️ tag ranges."""
    start = task.get("startDate") or ""
    due   = task.get("dueDate")   or ""

    # Calendar block: both dates set, different times
    if start and due and start[:10] == due[:10] and start != due:
        try:
            from datetime import timezone as _tz
            s = datetime.fromisoformat(start.replace("Z", "+00:00"))
            d = datetime.fromisoformat(due.replace("Z", "+00:00"))
            if d > s:
                h = round((d - s).total_seconds() / 3600, 2)
                return h, h
        except Exception:
            pass

    tags = task.get("tags") or []
    if "8⏱️" in tags: return 6.0, 8.0
    if "6⏱️" in tags: return 4.0, 6.0
    if "4⏱️" in tags: return 2.0, 4.0
    if "2⏱️" in tags: return 1.0, 2.0
    return 0.0, 1.0   # no tag → ≤ 1 h


def pending_entry(task: dict, project: dict, scoring: dict) -> dict:
    score, breakdown = task_score(task, scoring)
    due, start = task.get("dueDate") or "", task.get("startDate") or ""
    today = game_today()
    due_date = local_date(due or start)
    is_calendar = bool(start and due and start != due and local_date(start) == today)
    h_min, h_max = estimate_task_hours(task)
    return {
        "id": task.get("id"),
        "title": task.get("title") or "Untitled",
        "project": project.get("name", ""),
        "project_id": project.get("id"),
        "priority": task.get("priority", 0),
        "tags": task.get("tags") or [],
        "score": score,
        "breakdown": breakdown,
        "dueDate": due,
        "startDate": start,
        "due_date": due_date,
        "time": "" if task.get("isAllDay", True) or not (start or due) else local_time(start or due),
        "content": task.get("content") or "",
        "has_notes": task.get("kind") != "CHECKLIST",
        "all_day": bool(task.get("isAllDay", True)),
        "is_today": due_date == today or is_calendar,
        "is_calendar": is_calendar,
        "hours_min": h_min,
        "hours_max": h_max,
    }


def fetch_pending_tasks(headers, scoring=None):
    """Return (active tasks with estimated scores, their lists, tags, error)."""
    if session.get("demo"):
        groups, tags = demo_pending_groups(), DEMO_TAGS
    else:
        resp = requests.get(f"{BASE_URL}/project", headers=headers)
        if not resp.ok:
            return None, None, None, f"projects failed {resp.status_code}"
        data = resp.json()
        projects = [p for p in data if not p.get("closed") and p.get("kind") != "NOTE"] \
            if isinstance(data, list) else []
        # The Inbox is not in the project list
        if not any(str(p.get("id", "")).startswith("inbox") for p in projects):
            projects.insert(0, {"id": "inbox", "name": "Inbox"})

        def load(project):
            r = requests.get(f"{BASE_URL}/project/{project['id']}/data", headers=headers)
            d = r.json() if r.ok else None
            return project, (d.get("tasks") or []) if isinstance(d, dict) else None

        with ThreadPoolExecutor(max_workers=8) as pool:
            tag_request = pool.submit(requests.get, f"{BASE_URL}/tag", headers=headers)
            groups = [(p, t) for p, t in pool.map(load, projects) if t is not None]
        r = tag_request.result()
        tags = r.json() if r.ok else []

    results = [pending_entry(t, p, scoring) for p, tasks in groups for t in tasks
               if t.get("status", 0) == 0]
    results.sort(key=lambda t: t["score"], reverse=True)
    lists = [{"id": p["id"], "name": p.get("name", ""), "color": p.get("color") or ""} for p, _ in groups]
    return results, lists, merge_tags(tags, results), None


def merge_tags(tags, tasks: list) -> list:
    """The account's tags in TickTick's order, plus any only seen on tasks."""
    out = {}
    for t in sorted((t for t in tags if isinstance(t, dict) and t.get("name")), key=lambda t: t.get("sortOrder") or 0) \
            if isinstance(tags, list) else []:
        out[t["name"].lower()] = {"name": t["name"], "label": t.get("label") or t["name"], "color": t.get("color") or ""}
    for task in tasks:
        for name in task["tags"]:
            out.setdefault(name.lower(), {"name": name, "label": name, "color": ""})
    return list(out.values())


# ---------------------------------------------------------------------------
# Demo mode (preview / local only): sample data instead of TickTick
# ---------------------------------------------------------------------------

DEMO_DONE_TASKS = [
    {"id": "demo-t1", "title": "Reply to the Brazil team", "priority": 5, "tags": []},
    {"id": "demo-t2", "title": "Draft the toolkit outline", "priority": 0, "tags": ["🐸", "2⏱️"]},
]
DEMO_EXTRA_TASKS = [
    {"title": "Water the plants", "priority": 0, "tags": []},
    {"title": "Book the dentist", "priority": 5, "tags": []},
    {"title": "Finish the campaign script", "priority": 0, "tags": ["🐸", "4⏱️"]},
    {"title": "Tidy the desk", "priority": 0, "tags": []},
    {"title": "Send the invoice", "priority": 5, "tags": ["2⏱️"]},
    {"title": "Prepare Monday's call", "priority": 0, "tags": ["2⏱️"]},
]
DEMO_PROJECTS = [
    {"id": "inbox", "name": "Inbox"},
    {"id": "demo-unicef", "name": "UNICEF", "color": "#4a90d9"},
    {"id": "demo-personal", "name": "Personal", "color": "#e0a030"},
    {"id": "demo-creative", "name": "Creative", "color": "#b565c9"},
    {"id": "demo-health", "name": "Health", "color": "#3fa66b"},
]
DEMO_TAGS = [{"name": "🐸", "label": "🐸", "color": "#3fa66b"}, {"name": "2⏱️", "label": "2⏱️"}, {"name": "4⏱️", "label": "4⏱️"},
             {"name": "calls", "label": "Calls", "color": "#4a90d9"}, {"name": "someday", "label": "Someday"}]
# "day" is the due day relative to today (None = no date)
DEMO_PENDING = [
    {"id": "demo-p1", "title": "Review the Peru creative pack", "project": "demo-unicef", "priority": 5, "tags": ["🐸", "4⏱️"], "day": 0},
    {"id": "demo-p2", "title": "Call the bank", "project": "demo-personal", "priority": 3, "tags": ["calls"], "day": -1},
    {"id": "demo-p3", "title": "Global Shapers meeting notes", "project": "inbox", "priority": 1, "tags": ["2⏱️"], "day": 0},
    {"id": "demo-p6", "title": "Buy oat milk and fruit", "project": "demo-personal", "priority": 0, "tags": [], "day": 0},
    {"id": "demo-p4", "title": "Paint study: portrait eyes", "project": "demo-creative", "priority": 0, "tags": ["2⏱️"], "day": 1},
    {"id": "demo-p5", "title": "Gym session", "project": "demo-health", "priority": 5, "tags": [], "day": 3},
    {"id": "demo-p7", "title": "Sort holiday photos", "project": "demo-creative", "priority": 0, "tags": ["2⏱️"], "day": None},
]


def demo_pending_groups() -> list:
    done = {t["id"] for t in _demo_extra()}
    added = kv_get("demo_added")
    edits = kv_get("demo_edits") or {}
    groups = {p["id"]: (p, []) for p in DEMO_PROJECTS}
    for t in DEMO_PENDING + (added if isinstance(added, list) else []):
        if t["id"] in done:
            continue
        due = ""
        if t["day"] is not None:
            d = date.fromisoformat(game_today()) + timedelta(days=t["day"])
            due = datetime(d.year, d.month, d.day, tzinfo=_CET).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+0000")
        t = {**t, "dueDate": due, "startDate": due, "isAllDay": True, **edits.get(t["id"], {})}
        groups[t["project"]][1].append(t)
    return list(groups.values())


def _demo_extra() -> list:
    extra = kv_get(f"demo_extra:{game_today()}")
    return extra if isinstance(extra, list) else []


def demo_completed_tasks():
    return [dict(t) for t in DEMO_DONE_TASKS] + _demo_extra()


def demo_habits():
    now = datetime.now(_CET).replace(microsecond=0)
    stamp = game_today() + now.isoformat()[10:]
    return [
        {"id": "demo-h1", "name": "Breakfast before 11:30", "modifiedTime": stamp, "totalCheckIns": 40},
        {"id": "demo-h2", "name": "❗ Evening walk", "modifiedTime": "2000-01-01T00:00:00", "totalCheckIns": 12},
    ]


def demo_focuses():
    return [{"id": "demo-f1", "tasks": [{"timerName": "Work"}]}]


DEMO_FORFEIT_GOALS = {"demo_breakfast": "Breakfast by 11:30", "demo_walk": "Night walk",
                      "demo_review": "Evening task review"}


def seed_demo_wallet():
    """Give the demo a lived-in history: level 6, an 11-day streak, some badges."""
    today = date.fromisoformat(game_today())
    w = load_wallet()  # brand-new wallet with defaults
    rnd = random.Random(7)
    active = []
    for i in range(1, 14):
        d = (today - timedelta(days=i)).isoformat()
        if i == 12:
            continue  # one quiet day
        n_tasks = rnd.randint(2, 5)
        st = {"date": d, "tasks": [
                  {"id": f"seed-{d}-{k}", "title": "Sample task", "score": round(1 + rnd.random() * 1.5, 1),
                   "breakdown": [], "priority": 0, "tags": [], "type": "task"} for k in range(n_tasks)],
              "habits": [{"id": f"seed-h-{d}", "title": "Breakfast before 11:30", "score": 1.0,
                          "breakdown": [], "type": "habit"}],
              "focuses": [], "forfeits": []}
        kv_set(f"state:{d}", st)
        active.append(d)
        w["daily_totals"][d] = round(sum(x["score"] for x in state_items(st)), 1)
    w.update({
        "balance": 46.0, "xp": 318.0, "streak": 11, "best_streak": 11,
        "last_active_date": (today - timedelta(days=1)).isoformat(),
        "last_activity_at": datetime.now(timezone.utc).isoformat(),
        "active_dates": sorted(active), "streak_freezes": 1,
        "stats": {"tasks": 41, "frogs": 6, "habits": 19, "focus": 9, "goals_hit": 7,
                  "quests": 12, "redeemed": 3},
        "achievements": {"first_task": (today - timedelta(days=13)).isoformat(),
                         "streak_7": (today - timedelta(days=4)).isoformat(),
                         "level_5": (today - timedelta(days=3)).isoformat(),
                         "treat_1": (today - timedelta(days=9)).isoformat()},
        "level_seen": level_info(318)["level"],
        "game_version": GAME_VERSION,
    })
    w["rewards"] = [dict(r, id=str(uuid.uuid4())) for r in DEFAULT_REWARDS]
    w["forfeit_goals"] = dict(DEMO_FORFEIT_GOALS)
    w["forfeit_goal_values"], w["forfeit_goal_penalties"], w["forfeit_penalized"] = {}, {}, {}
    w["forfeit_penalty_since"] = (today - timedelta(days=7)).isoformat()
    mood_seq = ["good", "fine", "bad", "fine", "good", "awesome", "fine", "terrible", "bad", "fine",
                "good", "good", "fine", "bad", "fine", "good", "awesome", "good", "fine", "fine",
                "bad", "good", "fine", "good", "awesome", "fine", "bad", "fine", "good"]
    w["mood_history"] = {}
    for i, m in enumerate(mood_seq, start=1):
        if i in (5, 17):
            continue  # a couple of days without a check-in
        d = (today - timedelta(days=i)).isoformat()
        w["mood_history"][d] = m
        if d not in w["daily_totals"]:
            w["daily_totals"][d] = {"awesome": 11, "good": 9, "fine": 7, "bad": 5, "terrible": 3}[m] + rnd.randint(-2, 2)
    for desc, amt in [("Redeemed: 🧋 Special coffee or bubble tea", -8), ("Quest done: Eat a frog 🐸", 2),
                      ("Streak bonus (10 days) 🔥", 2)]:
        add_transaction(w, "redeem" if amt < 0 else "quest", desc, amt)
    apply_forfeit_miss(w, "demo_breakfast", DEMO_FORFEIT_GOALS["demo_breakfast"],
                       (today - timedelta(days=2)).isoformat())
    save_wallet(w)


@app.route("/demo")
def demo_login():
    if not DEMO_ENABLED:
        return "Not available", 404
    session.clear()
    session["demo"] = True
    session["access_token"] = "demo"
    w = kv_get("wallet")
    if w is None or any(is_break_reward(r) for r in (w.get("rewards") or [])):
        seed_demo_wallet()
    return redirect("/")


@app.route("/api/demo/complete", methods=["POST"])
def demo_complete():
    if not session.get("demo"):
        return jsonify({"error": "demo_only"}), 403
    extra = _demo_extra()
    tpl = DEMO_EXTRA_TASKS[len(extra) % len(DEMO_EXTRA_TASKS)]
    extra.append({**tpl, "id": f"demo-x{len(extra)}-{random.randint(1000, 9999)}"})
    kv_set(f"demo_extra:{game_today()}", extra)
    return jsonify({"ok": True, "title": tpl["title"]})


@app.route("/api/demo/forfeit-miss", methods=["POST"])
def demo_forfeit_miss():
    """Demo only: act as if the bridge reported a missed Forfeit goal today."""
    if not session.get("demo"):
        return jsonify({"error": "demo_only"}), 403
    wallet = load_wallet()
    today = game_today()
    for gid, name in DEMO_FORFEIT_GOALS.items():
        wallet["forfeit_goals"].setdefault(gid, name)
        miss = apply_forfeit_miss(wallet, gid, name, today)
        if miss:
            save_wallet(wallet)
            return jsonify({"ok": True, **miss, "balance": wallet["balance"]})
    return jsonify({"ok": False, "reason": "all_sample_goals_already_missed_today"})


@app.route("/api/demo/reset", methods=["POST"])
def demo_reset():
    if not session.get("demo"):
        return jsonify({"error": "demo_only"}), 403
    kv_set(f"demo_extra:{game_today()}", [])
    kv_set("demo_added", [])
    kv_set("demo_edits", {})
    kv_set(f"state:{game_today()}", {"date": game_today(), "tasks": [], "habits": [], "focuses": [], "forfeits": []})
    seed_demo_wallet()
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Auth routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    resp = make_response(render_template(
        "index.html", logged_in="access_token" in session,
        demo_enabled=DEMO_ENABLED, is_demo=bool(session.get("demo"))))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/sw.js")
def service_worker():
    sw_code = """
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(clients.claim()));
self.addEventListener('notificationclick', e => {
  e.notification.close();
  e.waitUntil(clients.matchAll({type:'window'}).then(list => {
    if (list.length) return list[0].focus();
    return clients.openWindow('/');
  }));
});
"""
    from flask import Response
    return Response(sw_code, mimetype="application/javascript",
                    headers={"Service-Worker-Allowed": "/",
                             "Cache-Control": "no-cache"})


APP_ICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><rect width="512" height="512" fill="#5b54d6"/><path d="M256 112l43 92 101 12-75 69 20 99-89-50-89 50 20-99-75-69 101-12z" fill="#fff"/></svg>"""


@app.route("/icon.svg")
def app_icon():
    return app.response_class(APP_ICON, mimetype="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})


@app.route("/manifest.webmanifest")
def manifest():
    """Lets the browser install the page as an app, on desktop and phone."""
    resp = jsonify({
        "id": "/", "name": "Task Rewards", "short_name": "Rewards", "start_url": "/", "scope": "/",
        "display": "standalone", "background_color": "#f6f5f2", "theme_color": "#f6f5f2",
        "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": p}
                  for p in ("any", "maskable")],
    })
    resp.mimetype = "application/manifest+json"
    return resp


@app.route("/login")
def login():
    auth_url = (
        "https://ticktick.com/oauth/authorize"
        f"?client_id={CLIENT_ID}"
        "&response_type=code"
        f"&redirect_uri={REDIRECT_URI}"
        "&scope=tasks:read%20tasks:write"
    )
    return redirect(auth_url)


@app.route("/callback")
def callback():
    code = request.args.get("code")
    error = request.args.get("error")
    if error or not code:
        return f"Auth failed: {error or 'no code received'}", 400
    resp = requests.post(
        "https://ticktick.com/oauth/token",
        headers={"Authorization": get_basic_auth(), "Content-Type": "application/x-www-form-urlencoded"},
        data={"code": code, "grant_type": "authorization_code", "redirect_uri": REDIRECT_URI},
    )
    if not resp.ok:
        return f"Token exchange failed: {resp.text}", 400
    data = resp.json()
    session.pop("demo", None)
    session.permanent = True
    session["access_token"] = data["access_token"]
    session["can_write"] = "tasks:write" in (data.get("scope") or "tasks:write")
    if "refresh_token" in data:
        session["refresh_token"] = data["refresh_token"]
    return redirect("/")


@app.route("/logout")
def logout():
    session.clear()
    return redirect("/")


# ---------------------------------------------------------------------------
# Score
# ---------------------------------------------------------------------------

@app.route("/api/score")
def get_score():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    pull_forfeit_from_edge()

    today = game_today()
    state = load_state(today)
    wallet = load_wallet()
    inactivity_punished = check_inactivity_punishment(wallet, state)
    headers = auth_headers()
    errors = []

    raw_tasks, err = fetch_completed_tasks(headers)
    if err:
        errors.append(err)
        raw_tasks = []

    scoring = wallet.get("scoring", DEFAULT_SCORING)
    counted_task_ids = {t["id"] for t in state["tasks"]}
    for task in raw_tasks:
        tid = task.get("id")
        if not tid or tid in counted_task_ids:
            continue
        score, breakdown = task_score(task, scoring)
        state["tasks"].append({
            "id": tid, "title": task.get("title", "Untitled"),
            "score": score, "breakdown": breakdown,
            "priority": task.get("priority", 0),
            "tags": task.get("tags") or [], "type": "task",
        })
        counted_task_ids.add(tid)
        bump_stat(wallet, "tasks")
        if FROG_TAG in (task.get("tags") or []):
            bump_stat(wallet, "frogs")

    habits, err = fetch_habits(headers)
    if err:
        errors.append(err)
        habits = []

    counted_habit_ids = {h["id"] for h in state["habits"]}
    for habit in habits:
        hid = habit.get("id")
        if not hid or hid in counted_habit_ids:
            continue
        modified_today = (habit.get("modifiedTime") or "")[:10] == today
        if hid in state.get("checked", []) or (modified_today and habit.get("totalCheckIns", 0) > 0):
            score, breakdown, completion = habit_score(habit, scoring, wallet)
            state["habits"].append({
                "id": hid, "title": habit.get("name", "Habit"),
                "score": score, "breakdown": breakdown, "type": "habit",
                "completion": completion,
            })
            counted_habit_ids.add(hid)
            bump_stat(wallet, "habits")

    # Pomodoros
    pomodoros, err = fetch_pomodoros(headers)
    if err:
        errors.append(err)
        pomodoros = []

    counted_focus_ids = {f["id"] for f in state["focuses"]}
    for focus in pomodoros:
        fid = focus.get("id")
        if not fid or fid in counted_focus_ids:
            continue
        name = focus_name(focus)
        key = resolve_focus_key(name, wallet)
        score = scoring.get(key, wallet["scoring"].get(key, 0.2))
        state["focuses"].append({
            "id": fid, "title": name,
            "score": score, "breakdown": [], "type": "focus",
        })
        counted_focus_ids.add(fid)
        bump_stat(wallet, "focus")

    save_state(state)

    # Reset mood if it's a new day
    if wallet.get("mood_date") != today:
        wallet["today_mood"] = None
        wallet["mood_date"] = today
        # Reset multiplier to 1.0 when no mood is set yet
        if wallet.get("active_multiplier", 1.0) != 1.0:
            wallet["active_multiplier"] = 1.0

    all_items = state_items(state)
    multiplier = wallet.get("active_multiplier", 1.0)
    raw_total = round(sum(i["score"] for i in all_items), 1)
    today_total = round(raw_total * multiplier, 1)

    credit_points(wallet, today, today_total)

    # Activity = any completed task, habit, focus or Forfeit goal
    had_activity = bool(all_items)
    level_before = wallet.get("level_seen") or level_info(wallet.get("xp", 0))["level"]
    streak_events = update_streak(wallet, today, had_activity)

    if had_activity:
        wallet["last_activity_at"] = datetime.now(timezone.utc).isoformat()
        # Coming back after inactivity: reset penalty tracking so fresh points are safe
        wallet["inactivity_days_penalized"] = 0
        wallet["inactivity_reference_balance"] = None

    # Streak bonus once a day: +1 from 3 days, +2 from 7, +3 from 14, +5 from 30
    streak_daily_bonus = 0
    streak_val = wallet.get("streak", 0)
    if had_activity and wallet.get("streak_daily_bonus_date") != today:
        streak_daily_bonus = streak_daily_bonus_for(streak_val)
        wallet["streak_daily_bonus_date"] = today
        if streak_daily_bonus:
            add_points(wallet, streak_daily_bonus)
            add_bonus_today(wallet, today, streak_daily_bonus)
            add_transaction(wallet, "streak_bonus", f"Streak bonus ({streak_val} days) 🔥", streak_daily_bonus)

    # Daily goal reached (counted once a day)
    daily_goal = wallet.get("daily_goal", 8.0)
    goal_hit_now = False
    if daily_goal and today_total >= daily_goal and wallet.get("goal_hit_date") != today:
        wallet["goal_hit_date"] = today
        bump_stat(wallet, "goals_hit")
        goal_hit_now = True

    quests, new_quests = run_quests(wallet, state, today, today_total)
    new_badges = check_achievements(wallet)

    lvl = level_info(wallet.get("xp", 0))
    level_up = lvl["level"] > level_before
    wallet["level_seen"] = lvl["level"]
    new_badges += [b for b in check_achievements(wallet) if b not in new_badges]

    cap = wallet.get("balance_cap")
    if cap and wallet["balance"] > cap:
        wallet["balance"] = float(cap)

    bonus_today = wallet.get("bonus_today", 0.0) if wallet.get("bonus_date") == today else 0.0
    save_wallet(wallet)

    hours_since = None
    if wallet.get("last_activity_at"):
        diff = (datetime.now(timezone.utc) - datetime.fromisoformat(wallet["last_activity_at"])).total_seconds()
        hours_since = round(diff / 3600, 1)

    return jsonify({
        "date": today,
        "today_total": today_total,
        "task_count": len(state["tasks"]),
        "habit_count": len(state["habits"]),
        "focus_count": len(state["focuses"]),
        "forfeit_count": len(state["forfeits"]),
        "items": sorted(all_items, key=lambda i: i["score"], reverse=True),
        "balance": wallet["balance"],
        "streak": wallet.get("streak", 0),
        "streak_bonus": 0,
        "streak_daily_bonus": streak_daily_bonus,
        "streak_status": streak_status(wallet, today),
        "streak_freezes": wallet.get("streak_freezes", 0),
        "max_streak_freezes": MAX_STREAK_FREEZES,
        "best_streak": wallet.get("best_streak", 0),
        "streak_events": streak_events,
        "week": week_view(wallet, today),
        "xp": wallet.get("xp", 0),
        "level": lvl,
        "level_up": level_up,
        "bonus_today": bonus_today,
        "goal_hit_now": goal_hit_now,
        "quests": quests,
        "new_quests": new_quests,
        "new_badges": new_badges,
        "avg_daily": average_daily(wallet, today),
        "is_demo": bool(session.get("demo")),
        "daily_goal": wallet.get("daily_goal", 8.0),
        "active_multiplier": multiplier,
        "today_mood": wallet.get("today_mood"),
        "mood_multipliers": wallet.get("mood_multipliers", DEFAULT_MOOD_MULTIPLIERS),
        "habit_low_completion_bonus_enabled": wallet.get("habit_low_completion_bonus_enabled", False),
        "habit_low_completion_threshold": wallet.get("habit_low_completion_threshold", DEFAULT_HABIT_LOW_COMPLETION_THRESHOLD),
        "habit_low_completion_bonus": wallet.get("habit_low_completion_bonus", DEFAULT_HABIT_LOW_COMPLETION_BONUS),
        "inactivity_grace_days": wallet.get("inactivity_grace_days", DEFAULT_INACTIVITY_GRACE_DAYS),
        "inactivity_penalty_percent": wallet.get("inactivity_penalty_percent", DEFAULT_INACTIVITY_PENALTY_PERCENT),
        "hours_since_activity": hours_since,
        "inactivity_punished": inactivity_punished.get("applied", False),
        "inactivity_info": inactivity_punished,
        "errors": errors,
        "needs_reconnect": token_rejected(errors),
    })


# ---------------------------------------------------------------------------
# Wallet / Rewards
# ---------------------------------------------------------------------------

@app.route("/api/pending")
def get_pending():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    wallet = load_wallet()
    tasks, lists, tags, err = fetch_pending_tasks(auth_headers(), wallet.get("scoring", DEFAULT_SCORING))
    if err:
        if token_rejected([err]):
            return jsonify({"error": "reconnect"}), 401
        return jsonify({"error": err}), 502

    today_tasks = [t for t in tasks if t.get("is_today")]
    total_min = round(sum(t["hours_min"] for t in today_tasks), 1)
    total_max = round(sum(t["hours_max"] for t in today_tasks), 1)
    calendar_count = sum(1 for t in today_tasks if t.get("is_calendar"))

    return jsonify({
        "tasks": tasks,
        "lists": lists,
        "tags": tags,
        "points": points_guide(wallet.get("scoring", DEFAULT_SCORING)),
        "today": game_today(),
        "can_write": can_write(),
        "count": len(tasks),
        "today_count": len(today_tasks),
        "hours_min": total_min,
        "hours_max": total_max,
        "calendar_count": calendar_count,
    })


# ── Windows popups (companion/popups.pyw) ───────────────────────────────────
@app.route("/api/companion/code", methods=["POST"])
def companion_code():
    """This browser's own session, to paste into the popups program. It gives the
    same access as being signed in here, so it is only made on request."""
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    cookie = app.session_interface.get_signing_serializer(app).dumps(dict(session))
    resp = jsonify({"code": f"TRPOPUP1.{cookie}"})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/companion/pulse")
def companion_pulse():
    """Cheap, read-only check for newly completed tasks: one TickTick request."""
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    tasks, err = fetch_completed_tasks(auth_headers())
    if err:
        if token_rejected([err]):
            return jsonify({"error": "reconnect"}), 401
        return jsonify({"error": "ticktick_unavailable"}), 502
    return jsonify({"date": game_today(), "ids": [t["id"] for t in tasks if t.get("id")]})


def can_write() -> bool:
    """Connections made before tasks:write was requested can only read."""
    return bool(session.get("demo") or session.get("can_write"))


_TICKTICK_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def ticktick_write(path: str, payload=None, method="POST"):
    """Write to TickTick. Returns (response, None) or (None, error response)."""
    if not can_write():
        return None, (jsonify({"error": "reconnect"}), 403)
    try:
        send = requests.patch if method == "PATCH" else requests.post
        resp = send(f"{BASE_URL}{path}", headers=auth_headers(), json=payload, timeout=15)
    except requests.RequestException:
        return None, (jsonify({"error": "ticktick_unreachable"}), 502)
    if resp.status_code in (401, 403):
        return None, (jsonify({"error": "reconnect"}), 403)
    if not resp.ok:
        return None, (jsonify({"error": f"ticktick_{resp.status_code}"}), 502)
    return resp, None


@app.route("/api/tasks/complete", methods=["POST"])
def complete_task():
    """Check a task off in TickTick. Points are credited by /api/score, which
    reads TickTick's completed tasks, so nothing can be counted twice."""
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    data = request.get_json(silent=True) or {}
    pid, tid = str(data.get("project_id") or ""), str(data.get("task_id") or "")
    if not (_TICKTICK_ID.fullmatch(pid) and _TICKTICK_ID.fullmatch(tid)):
        return jsonify({"error": "invalid_task"}), 400
    if session.get("demo"):
        task = next((t for _, ts in demo_pending_groups() for t in ts if t["id"] == tid), None)
        if task:
            kv_set(f"demo_extra:{game_today()}", _demo_extra() + [
                {k: task[k] for k in ("id", "title", "priority", "tags")}])
        return jsonify({"ok": True})
    _, err = ticktick_write(f"/project/{pid}/task/{tid}/complete")
    return err or jsonify({"ok": True})


def clean_tags(tags):
    """Trimmed, without repeats; None when the value is not a list of tag names."""
    if not isinstance(tags, list) or len(tags) > 50 or not all(isinstance(t, str) for t in tags):
        return None
    out = {}
    for t in (t.strip() for t in tags):
        if not t or len(t) > 64:
            return None
        out.setdefault(t.lower(), t)
    return list(out.values())


@app.route("/api/tasks/<task_id>", methods=["PATCH"])
def edit_task(task_id):
    """Change only the fields that were sent, so reminders, repeats and subtasks
    set in TickTick stay as they are."""
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    data = request.get_json(silent=True) or {}
    pid, dest = str(data.get("project_id") or ""), str(data.get("move_to") or "")
    bad = (jsonify({"error": "invalid_task"}), 400)
    if not all(_TICKTICK_ID.fullmatch(i) for i in (task_id, pid, dest or pid)):
        return bad
    fields = {}
    if "title" in data:
        fields["title"] = str(data["title"] or "").strip()[:500]
        if not fields["title"]:
            return bad
    if "content" in data:
        fields["content"] = str(data["content"] or "")[:20000]
    if "priority" in data:
        if data["priority"] not in (0, 1, 3, 5):
            return bad
        fields["priority"] = data["priority"]
    if "tags" in data:
        fields["tags"] = clean_tags(data["tags"])
        if fields["tags"] is None:
            return bad
    new_tags = clean_tags(data.get("new_tags") or [])
    if new_tags is None:
        return bad
    if not can_write():
        return jsonify({"error": "reconnect"}), 403

    demo = session.get("demo")
    if "day" in data:
        if demo:
            current = next((t for _, ts in demo_pending_groups() for t in ts if t["id"] == task_id), None)
        else:
            try:
                r = requests.get(f"{BASE_URL}/project/{pid}/task/{task_id}", headers=auth_headers(), timeout=15)
            except requests.RequestException:
                return jsonify({"error": "ticktick_unreachable"}), 502
            if r.status_code == 401:
                return jsonify({"error": "reconnect"}), 403
            current = r.json() if r.ok else None
        if not current:
            return jsonify({"error": "task_not_found"}), 404
        try:
            fields.update(reschedule(current, str(data["day"] or ""), str(data.get("time") or "")))
        except ValueError:
            return bad

    if demo:
        edits = kv_get("demo_edits") or {}
        if dest:
            if dest not in {p["id"] for p in DEMO_PROJECTS}:
                return bad
            fields["project"] = dest
        edits[task_id] = {**edits.get(task_id, {}), **fields}
        kv_set("demo_edits", edits)
        return jsonify({"ok": True})

    for tag in new_tags:
        _, err = ticktick_write("/tag", {"name": tag.lower(), "label": tag})
        if err:
            return err
    # Emptying tags or notes is only documented for PATCH, with null
    cleared = {k: None for k in ("tags", "content") if k in fields and not fields[k]}
    changed = {k: v for k, v in fields.items() if k not in cleared}
    if changed.get("startDate"):
        changed["timeZone"] = current.get("timeZone") or _CET.key
    if changed:
        _, err = ticktick_write(f"/task/{task_id}", {"id": task_id, "projectId": pid, **changed})
        if err:
            return err
    if cleared:
        _, err = ticktick_write(f"/task/{task_id}", {"projectId": pid, **cleared}, "PATCH")
        if err:
            return err
    if dest and dest != pid:
        _, err = ticktick_write("/task/move", [{"fromProjectId": pid, "toProjectId": dest, "taskId": task_id}])
        if err:
            return err
    return jsonify({"ok": True})


@app.route("/api/tasks", methods=["POST"])
def create_task():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    data = request.get_json(silent=True) or {}
    title = str(data.get("title") or "").strip()[:500]
    pid = str(data.get("project_id") or "inbox")
    tags = clean_tags(data.get("tags") or [])
    if not title or not _TICKTICK_ID.fullmatch(pid) or tags is None:
        return jsonify({"error": "invalid_task"}), 400
    if session.get("demo"):
        added = kv_get("demo_added")
        kv_set("demo_added", (added if isinstance(added, list) else []) + [
            {"id": f"demo-n{uuid.uuid4().hex[:8]}", "title": title, "project": pid, "priority": 0,
             "tags": tags, "day": 0 if data.get("today") else None}])
        return jsonify({"ok": True})
    payload = {"title": title, "projectId": pid}
    if tags:
        payload["tags"] = tags
    if data.get("today"):
        d = date.fromisoformat(game_today())
        stamp = datetime(d.year, d.month, d.day, tzinfo=_CET).strftime("%Y-%m-%dT%H:%M:%S%z")
        payload.update(startDate=stamp, dueDate=stamp, isAllDay=True, timeZone=_CET.key)
    _, err = ticktick_write("/task", payload)
    return err or jsonify({"ok": True})


@app.route("/api/config", methods=["GET"])
def get_config():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    wallet = load_wallet()
    return jsonify({
        "scoring": wallet.get("scoring", DEFAULT_SCORING),
        "daily_goal": wallet.get("daily_goal", 8.0),
        "reward_rates": reward_rates(wallet),
        "balance_cap": wallet.get("balance_cap"),
        "active_multiplier": wallet.get("active_multiplier", 1.0),
        "max_breaks_per_day": wallet.get("max_breaks_per_day", 3),
        "daily_break_count": wallet.get("daily_break_count", 0),
        "focus_names": all_focus_names(wallet),
        "forfeit_goals": [
            {"id": gid, "name": name, "value": wallet["forfeit_goal_values"].get(gid),
             "penalty": wallet["forfeit_goal_penalties"].get(gid)}
            for gid, name in sorted(wallet["forfeit_goals"].items(), key=lambda kv: kv[1].lower())
        ],
        "mood_multipliers": wallet.get("mood_multipliers", DEFAULT_MOOD_MULTIPLIERS),
        "inactivity_grace_days": wallet.get("inactivity_grace_days", DEFAULT_INACTIVITY_GRACE_DAYS),
        "inactivity_penalty_percent": wallet.get("inactivity_penalty_percent", DEFAULT_INACTIVITY_PENALTY_PERCENT),
    })


@app.route("/api/config", methods=["PUT"])
def update_config():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    data = request.get_json() or {}
    incoming = data.get("scoring", {})
    wallet = load_wallet()
    old_inactivity_criteria = (
        wallet.get("inactivity_grace_days", DEFAULT_INACTIVITY_GRACE_DAYS),
        wallet.get("inactivity_penalty_percent", DEFAULT_INACTIVITY_PENALTY_PERCENT),
    )
    # Build clean scoring: start with all DEFAULT_SCORING keys, then add any
    # custom focus keys already known in the wallet
    clean = {}
    all_keys = dict(DEFAULT_SCORING)
    for key in wallet.get("scoring", {}):
        if key.startswith("focus_") and key not in all_keys:
            all_keys[key] = 0.2  # default for unknown custom timers
    for key, default in all_keys.items():
        try:
            clean[key] = round(max(0.0, float(incoming.get(key, default))), 2)
        except (ValueError, TypeError):
            clean[key] = default
    wallet["scoring"] = clean
    try:
        wallet["daily_goal"] = max(0.0, float(data.get("daily_goal", wallet.get("daily_goal", 8.0))))
    except (ValueError, TypeError):
        pass
    if isinstance(data.get("reward_rates"), dict):
        now = reward_rates(wallet)
        wallet["reward_rates"] = {
            k: number(data["reward_rates"].get(k), now[k], 0.0 if k == "free_hour" else 0.01,
                      100.01 if k == "treat_percent" else 1e4)
            for k in DEFAULT_REWARD_RATES}
    price_rewards(wallet)
    try:
        cap = data.get("balance_cap")
        wallet["balance_cap"] = max(0.0, float(cap)) if cap not in (None, "", 0) else None
    except (ValueError, TypeError):
        pass
    try:
        wallet["active_multiplier"] = max(1.0, float(data.get("active_multiplier", 1.0)))
    except (ValueError, TypeError):
        pass
    try:
        wallet["max_breaks_per_day"] = max(1, int(data.get("max_breaks_per_day", wallet.get("max_breaks_per_day", 3))))
    except (ValueError, TypeError):
        pass
    try:
        wallet["inactivity_grace_days"] = min(
            365, max(1, int(data.get(
                "inactivity_grace_days",
                wallet.get("inactivity_grace_days", DEFAULT_INACTIVITY_GRACE_DAYS)))))
    except (ValueError, TypeError):
        pass
    try:
        wallet["inactivity_penalty_percent"] = min(
            100, max(1, int(data.get(
                "inactivity_penalty_percent",
                wallet.get("inactivity_penalty_percent",
                           DEFAULT_INACTIVITY_PENALTY_PERCENT)))))
    except (ValueError, TypeError):
        pass
    if old_inactivity_criteria != (
        wallet["inactivity_grace_days"],
        wallet["inactivity_penalty_percent"],
    ):
        wallet["inactivity_days_penalized"] = 0
        wallet["inactivity_reference_balance"] = None
        if wallet.get("last_activity_at"):
            wallet["last_activity_at"] = datetime.now(timezone.utc).isoformat()
    incoming_goal_values = data.get("forfeit_goal_values")
    if isinstance(incoming_goal_values, dict):
        goal_values = {}
        for gid, value in incoming_goal_values.items():
            if gid not in wallet["forfeit_goals"] or value in (None, ""):
                continue  # blank = use the default Forfeit goal score
            try:
                goal_values[gid] = round(max(0.0, float(value)), 2)
            except (ValueError, TypeError):
                pass
        wallet["forfeit_goal_values"] = goal_values
    incoming_goal_penalties = data.get("forfeit_goal_penalties")
    if isinstance(incoming_goal_penalties, dict):
        goal_penalties = {}
        for gid, value in incoming_goal_penalties.items():
            if gid not in wallet["forfeit_goals"] or value in (None, ""):
                continue  # blank = use the default missed-goal penalty
            try:
                goal_penalties[gid] = round(max(0.0, float(value)), 2)
            except (ValueError, TypeError):
                pass
        wallet["forfeit_goal_penalties"] = goal_penalties
    incoming_mood = data.get("mood_multipliers", {})
    mood_mults = wallet.setdefault("mood_multipliers", DEFAULT_MOOD_MULTIPLIERS.copy())
    for mood, default in DEFAULT_MOOD_MULTIPLIERS.items():
        try:
            mood_mults[mood] = round(max(1.0, float(incoming_mood.get(mood, default))), 2)
        except (ValueError, TypeError):
            pass
    wallet["habit_low_completion_bonus_enabled"] = bool(
        data.get("habit_low_completion_bonus_enabled",
                 wallet.get("habit_low_completion_bonus_enabled", False))
    )
    try:
        wallet["habit_low_completion_threshold"] = min(
            100.0, max(0.0, float(data.get(
                "habit_low_completion_threshold",
                wallet.get("habit_low_completion_threshold",
                           DEFAULT_HABIT_LOW_COMPLETION_THRESHOLD)))))
    except (ValueError, TypeError):
        pass
    try:
        wallet["habit_low_completion_bonus"] = max(
            0.0, float(data.get(
                "habit_low_completion_bonus",
                wallet.get("habit_low_completion_bonus",
                           DEFAULT_HABIT_LOW_COMPLETION_BONUS))))
    except (ValueError, TypeError):
        pass
    save_wallet(wallet)
    return jsonify({
        "scoring": clean,
        "daily_goal": wallet["daily_goal"],
        "balance_cap": wallet["balance_cap"],
        "active_multiplier": wallet["active_multiplier"],
        "max_breaks_per_day": wallet["max_breaks_per_day"],
        "inactivity_grace_days": wallet["inactivity_grace_days"],
        "inactivity_penalty_percent": wallet["inactivity_penalty_percent"],
        "mood_multipliers": wallet["mood_multipliers"],
        "habit_low_completion_bonus_enabled": wallet["habit_low_completion_bonus_enabled"],
        "habit_low_completion_threshold": wallet["habit_low_completion_threshold"],
        "habit_low_completion_bonus": wallet["habit_low_completion_bonus"],
    })


@app.route("/api/redeem", methods=["POST"])
def redeem():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    data = request.get_json() or {}
    wallet = load_wallet()
    reward = next((r for r in wallet["rewards"] if r["id"] == data.get("reward_id")), None)
    if not reward:
        return jsonify({"error": "reward not found"}), 404
    if wallet["balance"] < reward["cost"]:
        return jsonify({"error": "insufficient_balance", "balance": wallet["balance"]}), 400

    # Break cooldown + daily budget enforcement
    is_break = int(reward.get("unlock_minutes") or 0) > 0
    if is_break:
        now = datetime.now(timezone.utc)
        today_str = now.date().isoformat()

        # Reset daily count if it's a new day
        if wallet.get("daily_break_date") != today_str:
            wallet["daily_break_count"] = 0
            wallet["daily_break_date"] = today_str

        # Check daily budget
        max_breaks = int(wallet.get("max_breaks_per_day") or 3)
        if wallet["daily_break_count"] >= max_breaks:
            return jsonify({
                "error": "daily_break_limit",
                "breaks_today": wallet["daily_break_count"],
                "max_breaks": max_breaks,
            }), 400

        # Check 25-min cooldown
        last_break_at = wallet.get("last_break_at")
        if last_break_at:
            elapsed = (now - datetime.fromisoformat(last_break_at)).total_seconds()
            cooldown = 25 * 60
            if elapsed < cooldown:
                minutes_left = int((cooldown - elapsed) // 60) + 1
                return jsonify({
                    "error": "break_cooldown",
                    "minutes_left": minutes_left,
                }), 400

        wallet["last_break_at"] = now.isoformat()
        wallet["daily_break_count"] = wallet.get("daily_break_count", 0) + 1

    wallet["balance"] = round(wallet["balance"] - reward["cost"], 1)
    bump_stat(wallet, "redeemed")
    new_badges = check_achievements(wallet)
    add_transaction(wallet, "redeem", f"Redeemed: {reward.get('emoji', '🎁')} {reward['name']}", -reward["cost"])

    sf_status = None
    if reward.get("show_password") and wallet["secure_folder"].get("password"):
        unlock_minutes = int(reward.get("unlock_minutes") or 0) or 5
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=unlock_minutes)
        wallet["secure_folder"]["active_unlock"] = {
            "expires_at": expires_at.isoformat(),
            "reward_name": reward["name"],
        }
        sf_status = get_secure_folder_status(wallet)

    save_wallet(wallet)
    unlock_minutes_out = int(reward.get("unlock_minutes") or 0)
    return jsonify({
        "balance": wallet["balance"],
        "redeemed": reward["name"],
        "unlock_minutes": unlock_minutes_out,
        "secure_folder": sf_status,
        "breaks_today": wallet.get("daily_break_count", 0),
        "max_breaks_per_day": wallet.get("max_breaks_per_day", 3),
        "notif_enabled": reward.get("notif_enabled", True),
        "notif_title": reward.get("notif_title", ""),
        "notif_body": reward.get("notif_body", ""),
        "new_badges": new_badges,
    })


@app.route("/api/rewards", methods=["GET"])
def get_rewards():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    wallet = load_wallet()
    return jsonify({"rewards": wallet["rewards"], "balance": wallet["balance"],
                    "categories": REWARD_CATEGORIES, "rates": reward_rates(wallet)})


@app.route("/api/punish", methods=["POST"])
def punish():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    data = request.get_json() or {}
    wallet = load_wallet()
    punishment = next((p for p in wallet.get("punishments", []) if p["id"] == data.get("punishment_id")), None)
    if not punishment:
        return jsonify({"error": "punishment not found"}), 404
    wallet["balance"] = max(0.0, round(wallet["balance"] - punishment["cost"], 1))
    add_transaction(wallet, "punish", f"Punishment: {punishment['name']}", -punishment["cost"])
    save_wallet(wallet)
    return jsonify({"balance": wallet["balance"], "applied": punishment["name"]})


@app.route("/api/punishments", methods=["GET"])
def get_punishments():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    wallet = load_wallet()
    return jsonify({"punishments": wallet.get("punishments", []), "balance": wallet["balance"]})


@app.route("/api/punishments", methods=["PUT"])
def update_punishments():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    data = request.get_json() or {}
    clean = []
    for p in data.get("punishments", []):
        name = str(p.get("name", "")).strip()
        try:
            cost = float(p.get("cost", 1))
        except (ValueError, TypeError):
            cost = 1.0
        if name:
            clean.append({"id": p.get("id") or str(uuid.uuid4()), "name": name, "cost": cost})
    wallet = load_wallet()
    wallet["punishments"] = clean
    save_wallet(wallet)
    return jsonify({"punishments": wallet["punishments"]})


@app.route("/api/rewards/<reward_id>", methods=["DELETE"])
def delete_reward(reward_id):
    """Take one reward out of the shop, e.g. a one-time treat already redeemed.
    Its redemption stays in History. Removing it twice is harmless."""
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    wallet = load_wallet()
    wallet["rewards"] = [r for r in wallet["rewards"] if r["id"] != reward_id]
    save_wallet(wallet)
    return jsonify({"rewards": wallet["rewards"]})


def number(value, default: float, low: float = 0.0, high: float = 1e6) -> float:
    """value as a number within bounds, or default (also for NaN)."""
    try:
        value = float(value)
    except (ValueError, TypeError):
        return default
    return value if low <= value < high else default


def reward_rates(wallet: dict) -> dict:
    saved = wallet.get("reward_rates") or {}
    rates = {k: saved.get(k, d) for k, d in DEFAULT_REWARD_RATES.items()}
    rates["daily_goal"] = wallet.get("daily_goal") or 8.0
    rates["euro_per_point"] = (rates["hourly_pay"] * rates["goal_hours"]
                               * rates["treat_percent"] / 100 / rates["daily_goal"])
    return rates


def price_rewards(wallet: dict):
    """Work out the price of every reward that follows the formula."""
    rates = reward_rates(wallet)
    for r in wallet["rewards"]:
        if r.get("auto_price"):
            value = r["euros"] + r["hours"] * rates["free_hour"]
            r["cost"] = max(0.5, math.floor(value / rates["euro_per_point"] * 2 + 0.5) / 2)


def clean_reward(r: dict):
    """A reward ready to store, or None when it has no name."""
    name = str(r.get("name") or "").strip()[:120]
    if not name:
        return None
    euros, hours = number(r.get("euros"), 0.0), number(r.get("hours"), 0.0)
    try:
        unlock_minutes = max(0, int(r.get("unlock_minutes") or 0))
    except (ValueError, TypeError):
        unlock_minutes = 0
    category = r.get("category") if r.get("category") in REWARD_CATEGORY_IDS else guess_category(name)
    emoji = str(r.get("emoji") or "").strip()[:8] or next(
        (c["emoji"] for c in REWARD_CATEGORIES if c["id"] == category), "🎁")
    return {
        "id": r.get("id") or str(uuid.uuid4()),
        "name": name, "cost": number(r.get("cost", 1), 1.0), "unlock_minutes": unlock_minutes,
        "euros": euros, "hours": hours, "auto_price": bool(r.get("auto_price")) and euros + hours > 0,
        "category": category, "emoji": emoji,
        "show_password": bool(r.get("show_password", False)),
        "notif_enabled": bool(r.get("notif_enabled", True)),
        "notif_title": str(r.get("notif_title") or "").strip(),
        "notif_body":  str(r.get("notif_body")  or "").strip(),
    }


@app.route("/api/rewards", methods=["POST"])
def add_reward():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    data = request.get_json(silent=True) or {}
    reward = clean_reward({**data, "id": None})
    if not reward:
        return jsonify({"error": "name_required"}), 400
    wallet = load_wallet()
    wallet["rewards"].append(reward)
    price_rewards(wallet)
    save_wallet(wallet)
    return jsonify({"rewards": wallet["rewards"]})


@app.route("/api/rewards/<reward_id>", methods=["PATCH"])
def edit_reward(reward_id):
    """Change one reward, leaving the others and any field not sent as they are."""
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    data = request.get_json(silent=True) or {}
    wallet = load_wallet()
    i = next((i for i, r in enumerate(wallet["rewards"]) if r["id"] == reward_id), None)
    if i is None:
        return jsonify({"error": "reward not found"}), 404
    reward = clean_reward({**wallet["rewards"][i], **data, "id": reward_id})
    if not reward:
        return jsonify({"error": "name_required"}), 400
    wallet["rewards"][i] = reward
    price_rewards(wallet)
    save_wallet(wallet)
    return jsonify({"rewards": wallet["rewards"]})


@app.route("/api/rewards", methods=["PUT"])
def update_rewards():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    data = request.get_json() or {}
    wallet = load_wallet()
    wallet["rewards"] = [c for c in map(clean_reward, data.get("rewards", [])) if c]
    price_rewards(wallet)
    save_wallet(wallet)
    return jsonify({"rewards": wallet["rewards"]})


# ---------------------------------------------------------------------------
# Secure Folder routes
# ---------------------------------------------------------------------------

@app.route("/api/secure-folder", methods=["GET"])
def secure_folder_status():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    wallet = load_wallet()
    status = get_secure_folder_status(wallet)
    if not status["unlocked"] and wallet["secure_folder"].get("active_unlock") is None:
        pass
    else:
        save_wallet(wallet)
    has_password = bool(wallet["secure_folder"].get("password"))
    return jsonify({**status, "has_password": has_password})


@app.route("/api/secure-folder/password", methods=["PUT"])
def set_sf_password():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    data = request.get_json() or {}
    password = str(data.get("password", "")).strip()
    wallet = load_wallet()
    wallet["secure_folder"]["password"] = password if password else None
    save_wallet(wallet)
    return jsonify({"ok": True, "has_password": bool(password)})


@app.route("/api/secure-folder/generate", methods=["POST"])
def generate_sf_password():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    alphabet = string.ascii_letters  # a-z + A-Z
    password = "".join(random.choices(alphabet, k=10))
    wallet = load_wallet()
    wallet["secure_folder"]["password"] = password
    save_wallet(wallet)
    return jsonify({"ok": True, "password": password})


@app.route("/api/secure-folder/lock", methods=["POST"])
def lock_sf():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    wallet = load_wallet()
    wallet["secure_folder"]["active_unlock"] = None
    save_wallet(wallet)
    return jsonify({"ok": True, "unlocked": False})


# ---------------------------------------------------------------------------
# History & transactions
# ---------------------------------------------------------------------------

@app.route("/api/mood", methods=["POST"])
def set_mood():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    data = request.get_json() or {}
    mood = data.get("mood")
    if mood not in MOOD_ORDER:
        return jsonify({"error": "invalid mood"}), 400
    wallet = load_wallet()
    today = game_today()
    wallet["today_mood"] = mood
    wallet["mood_date"] = today
    hist = wallet.setdefault("mood_history", {})
    hist[today] = mood
    for old in sorted(hist)[:-400]:
        del hist[old]
    multiplier = wallet["mood_multipliers"].get(mood, DEFAULT_MOOD_MULTIPLIERS[mood])
    wallet["active_multiplier"] = multiplier
    save_wallet(wallet)
    return jsonify({"mood": mood, "active_multiplier": multiplier})


@app.route("/api/moods")
def get_moods():
    """Mood per day for the last N days, with that day's points, for the mood panel."""
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    try:
        days_n = max(7, min(int(request.args.get("days", 30)), 365))
    except ValueError:
        days_n = 30
    wallet = load_wallet()
    today = date.fromisoformat(game_today())
    hist = wallet.get("mood_history", {})
    totals = wallet.get("daily_totals", {})
    days = []
    for i in range(days_n - 1, -1, -1):
        d = (today - timedelta(days=i)).isoformat()
        days.append({"date": d, "mood": hist.get(d), "points": totals.get(d, 0)})
    return jsonify({"days": days, "moods": MOOD_ORDER})


@app.route("/api/history")
def get_history():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    today = date.fromisoformat(game_today())
    days = []
    for i in range(14):
        d = (today - timedelta(days=i)).isoformat()
        state = kv_get(f"state:{d}")
        if isinstance(state, dict) and state.get("date") == d:
            all_items = state_items(state)
            days.append({
                "date": d,
                "total": round(sum(x["score"] for x in all_items), 1),
                "task_count":  len(state.get("tasks", [])),
                "habit_count": len(state.get("habits", [])),
                "focus_count": len(state.get("focuses", [])),
                "forfeit_count": len(state.get("forfeits", [])),
            })
        else:
            days.append({"date": d, "total": 0, "task_count": 0, "habit_count": 0,
                         "focus_count": 0, "forfeit_count": 0})
    wallet = load_wallet()
    return jsonify({
        "days": days,
        "streak": wallet.get("streak", 0),
        "daily_goal": wallet.get("daily_goal", 8.0),
        "transactions": list(reversed(wallet.get("transactions", [])))[:30],
        "achievements": achievements_view(wallet),
        "best_streak": wallet.get("best_streak", 0),
        "level": level_info(wallet.get("xp", 0)),
        "xp": wallet.get("xp", 0),
        "stats": wallet.get("stats", {}),
    })


# ---------------------------------------------------------------------------
# Forfeit sync
# ---------------------------------------------------------------------------

@app.route("/api/forfeit/sync", methods=["POST"])
def forfeit_sync():
    """Credit approved Forfeit goals and penalise missed ones, pushed by the bridge.
    Body: {"goals": [{"goal_id", "name", "date": "YYYY-MM-DD", "status"}]}
    "approved" earns points; "failed" (and similar) costs points. Each goal and
    date is credited or penalised once, so re-sending is safe."""
    if not FORFEIT_SYNC_TOKEN:
        return jsonify({"error": "forfeit_sync_disabled"}), 503
    if request.headers.get("Authorization") != f"Bearer {FORFEIT_SYNC_TOKEN}":
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    return jsonify(process_forfeit_goals(data.get("goals", [])))


def process_forfeit_goals(goals, wallet=None):
    """Credit approved goals, penalise missed ones. Safe to repeat."""
    today = game_today()
    oldest = (date.fromisoformat(today) - timedelta(days=FORFEIT_SYNC_MAX_DAYS_BACK)).isoformat()
    wallet = wallet or load_wallet()
    states = {}
    credited, skipped, penalized, refunded = [], [], [], []

    for g in goals or []:
        if not isinstance(g, dict):
            continue
        goal_id = str(g.get("goal_id") or "").strip()
        name = str(g.get("name") or "Forfeit goal").strip()
        day = str(g.get("date") or today)
        try:
            day = date.fromisoformat(day).isoformat()
        except ValueError:
            skipped.append({"goal_id": goal_id, "date": day, "reason": "bad_date"})
            continue
        if goal_id:
            # Every goal the bridge sends shows up in Settings, approved or not
            wallet["forfeit_goals"][goal_id] = name
        status = str(g.get("status") or "").strip().lower()
        if goal_id and status in FORFEIT_MISSED_STATUSES:
            if not (oldest <= day <= today):
                skipped.append({"goal_id": goal_id, "date": day, "reason": "out_of_range"})
                continue
            miss = apply_forfeit_miss(wallet, goal_id, name, day)
            if miss:
                penalized.append(miss)
            else:
                skipped.append({"goal_id": goal_id, "date": day, "reason": "already_penalized_or_before_start"})
            continue
        if not goal_id or status != "approved":
            skipped.append({"goal_id": goal_id, "date": day, "reason": "not_approved"})
            continue
        if not (oldest <= day <= today):
            skipped.append({"goal_id": goal_id, "date": day, "reason": "out_of_range"})
            continue
        back = refund_forfeit_miss(wallet, goal_id, name, day)
        if back:
            refunded.append({"goal_id": goal_id, "date": day, "name": name, "refund": back})

        state = states.setdefault(day, load_state(day))
        item_id = f"{goal_id}:{day}"
        if any(f["id"] == item_id for f in state["forfeits"]):
            skipped.append({"goal_id": goal_id, "date": day, "reason": "already_credited"})
            continue
        points = forfeit_goal_points(goal_id, wallet)
        state["forfeits"].append({
            "id": item_id, "title": name, "score": points,
            "breakdown": [], "type": "forfeit",
        })
        # Today's points are credited through the daily total (mood multiplier
        # included); past days were already closed, so credit them directly.
        bump_stat(wallet, "forfeits")
        if day != today:
            add_points(wallet, points)
            add_transaction(wallet, "forfeit", f"Forfeit goal ({day}): {name} 🎯", points)
        credited.append({"goal_id": goal_id, "date": day, "name": name, "score": points})

    for state in states.values():
        save_state(state)

    if today in states:
        today_state = states[today]
        multiplier = wallet.get("active_multiplier", 1.0) if wallet.get("mood_date") == today else 1.0
        today_total = round(sum(i["score"] for i in state_items(today_state)) * multiplier, 1)
        credit_points(wallet, today, today_total)

    if credited:
        wallet["last_activity_at"] = datetime.now(timezone.utc).isoformat()
        wallet["inactivity_days_penalized"] = 0
        wallet["inactivity_reference_balance"] = None
        cap = wallet.get("balance_cap")
        if cap and wallet["balance"] > cap:
            wallet["balance"] = float(cap)

    save_wallet(wallet)
    return {"credited": credited, "penalized": penalized, "refunded": refunded,
            "skipped": skipped, "balance": wallet["balance"]}


def _edge_item_url(key):
    """https://edge-config.vercel.com/<id>?token=<t>  ->  .../<id>/item/<key>?token=<t>"""
    from urllib.parse import urlsplit, urlunsplit
    parts = urlsplit(EDGE_CONFIG)
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/") + f"/item/{key}", parts.query, ""))


def pull_forfeit_from_edge():
    """Read Forfeit results the routine wrote to Edge Config, at most every few minutes."""
    if not EDGE_CONFIG or session.get("demo"):
        return None
    wallet = load_wallet()
    now = datetime.now(timezone.utc)
    last = wallet.get("forfeit_edge_checked_at")
    try:
        if last and (now - datetime.fromisoformat(last)).total_seconds() < FORFEIT_EDGE_CHECK_SECONDS:
            return None
    except ValueError:
        pass
    wallet["forfeit_edge_checked_at"] = now.isoformat()
    try:
        r = requests.get(_edge_item_url(FORFEIT_EDGE_KEY), timeout=4)
        if r.status_code != 200:
            save_wallet(wallet)
            return None
        item = r.json() or {}
    except Exception:
        save_wallet(wallet)
        return None
    stamp = str(item.get("updated_at") or "")
    if stamp and stamp == wallet.get("forfeit_edge_seen"):
        save_wallet(wallet)
        return None
    result = process_forfeit_goals(item.get("goals") or [], wallet)
    wallet = load_wallet()
    wallet["forfeit_edge_seen"] = stamp
    wallet["forfeit_edge_checked_at"] = now.isoformat()
    save_wallet(wallet)
    return result


@app.route("/api/habits/<habit_id>/checkin", methods=["POST"])
def check_in_habit(habit_id):
    """Mark a habit done today in TickTick. /api/score then credits it, once."""
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401
    if not _TICKTICK_ID.fullmatch(habit_id):
        return jsonify({"error": "invalid_habit"}), 400
    if not can_write():
        return jsonify({"error": "reconnect"}), 403
    habits, err = fetch_habits(auth_headers())
    if err:
        return jsonify({"error": "ticktick_unreachable"}), 502
    habit = next((h for h in habits if h.get("id") == habit_id), None)
    if not habit:
        return jsonify({"error": "habit_not_found"}), 404
    today = game_today()
    if not session.get("demo"):
        goal = habit.get("goal") or 1.0   # "8 glasses" is done when all 8 are logged
        _, err = ticktick_write(f"/habit/{habit_id}/checkin",
                                {"stamp": int(today.replace("-", "")), "value": goal, "goal": goal})
        if err:
            return err
    state = load_state(today)
    if habit_id not in state.setdefault("checked", []):
        state["checked"].append(habit_id)
        save_state(state)
    return jsonify({"ok": True})


@app.route("/api/habits/map")
def habits_map():
    if "access_token" not in session:
        return jsonify({"error": "not_authenticated"}), 401

    headers = {"Authorization": f"Bearer {session['access_token']}"}
    habits_list, err = fetch_habits(headers)
    if err or not habits_list:
        habits_list = []

    # Master list of habits (current ones in TickTick)
    wallet = load_wallet()
    scoring = wallet.get("scoring", DEFAULT_SCORING)
    all_habits = [
        {"id": h["id"], "name": h.get("name", "Habit"), "points": habit_score(h, scoring, wallet)[0]}
        for h in habits_list if h.get("id")
    ]
    habit_ids = {h["id"] for h in all_habits}

    today = date.fromisoformat(game_today())
    num_days = 21  # 3 weeks

    # Build day list oldest → newest
    days = [(today - timedelta(days=num_days - 1 - i)).isoformat() for i in range(num_days)]

    # checkins[habit_id] = list of booleans (one per day, oldest first)
    checkins = {h["id"]: [] for h in all_habits}

    for d in days:
        state = kv_get(f"state:{d}")
        completed_ids = set()
        if isinstance(state, dict) and state.get("date") == d:
            for item in state.get("habits", []):
                completed_ids.add(item.get("id", ""))
        for hid in habit_ids:
            checkins[hid].append(hid in completed_ids)

    return jsonify({
        "habits": all_habits,
        "days": days,
        "checkins": checkins,
        "can_write": can_write(),
    })


if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=5000)
