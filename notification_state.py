#!/usr/bin/env python3
"""Shared storage helpers for the notification decision agent."""
import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
NOTIFICATION_DIR = APP_DIR / "notification-agent"
RULES_PATH = NOTIFICATION_DIR / "rules.json"
PREFERENCES_PATH = NOTIFICATION_DIR / "preferences.json"
PREFERENCE_EVENTS_PATH = NOTIFICATION_DIR / "preferences.events.jsonl"
DECISIONS_PATH = NOTIFICATION_DIR / "decisions.jsonl"
CONVERSATIONS_PATH = NOTIFICATION_DIR / "conversations.jsonl"

_LOCK = threading.Lock()

DEFAULT_RULES = {
    "version": 1,
    "description": "Fast deterministic filters before calling Claude. Edit freely.",
    "important_people": [],
    "discard_people": [],
    "discard_chats": [],
    "discard_non_important_people": False,
    "never_discard_calls": True,
    "never_discard_people": [],
    "discard_group_messages_unless_mentioned": True,
    "my_names": ["@your_username", "Your Name"],
    "discard_media_without_text_from_non_important": False,
    "dnd": {
        "enabled": False,
        "expires_at": None,
        "reason": None,
        "updated_at": None,
    },
    "custom_rules": [
        {
            "id": "default-calls",
            "enabled": True,
            "created_at": "2026-07-08T00:00:00+00:00",
            "expires_at": None,
            "description": "Notify me if someone calls or videocalls me.",
            "action": "notify",
            "conditions": {"call": True},
            "decision": {
                "urgency": "high",
                "reason": "call_matched_fast_rule",
                "notification_text": "{sender}: {event_label}",
            },
        }
    ],
}

DEFAULT_PREFERENCES = {
    "version": 1,
    "active": [
        {
            "id": "default",
            "created_at": "2026-07-08T00:00:00+00:00",
            "source": "default",
            "created_by": None,
            "text": (
                "Only notify me for direct messages or explicit group mentions if "
                "they are genuinely urgent or need immediate attention. Calls and "
                "videocalls are handled by fast rules. Avoid low-value chatter."
            ),
        }
    ],
    "updated_at": "2026-07-08T00:00:00+00:00",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def ensure_notification_files() -> None:
    NOTIFICATION_DIR.mkdir(exist_ok=True)
    if not RULES_PATH.exists():
        RULES_PATH.write_text(json.dumps(DEFAULT_RULES, indent=2, ensure_ascii=False))
    if not PREFERENCES_PATH.exists():
        PREFERENCES_PATH.write_text(
            json.dumps(DEFAULT_PREFERENCES, indent=2, ensure_ascii=False)
        )


def read_json(path: Path, fallback: dict) -> dict:
    ensure_notification_files()
    try:
        return json.loads(path.read_text())
    except Exception:
        return fallback.copy()


def write_json(path: Path, data: dict) -> None:
    ensure_notification_files()
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False))


def append_jsonl(path: Path, entry: dict) -> None:
    ensure_notification_files()
    line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
    with _LOCK:
        with open(path, "a") as f:
            f.write(line)


def prune_expired_rules(rules: dict) -> tuple[dict, list[dict]]:
    now = datetime.now(timezone.utc)
    active = []
    expired = []
    for rule in rules.get("custom_rules", []):
        expires_at = parse_iso_datetime(rule.get("expires_at"))
        if expires_at and expires_at <= now:
            expired.append(rule)
        else:
            active.append(rule)
    if expired:
        rules = {**rules, "custom_rules": active}
    dnd = rules.get("dnd") or {}
    dnd_expires_at = parse_iso_datetime(dnd.get("expires_at"))
    if dnd.get("enabled") and dnd_expires_at and dnd_expires_at <= now:
        rules = {
            **rules,
            "dnd": {
                **dnd,
                "enabled": False,
                "expired_at": utc_now(),
            },
        }
    return rules, expired


def load_rules() -> dict:
    rules = read_json(RULES_PATH, DEFAULT_RULES)
    changed = False
    for key, value in DEFAULT_RULES.items():
        if key not in rules:
            rules[key] = value
            changed = True
    rules, expired = prune_expired_rules(rules)
    if changed or expired:
        write_json(RULES_PATH, rules)
    if expired:
        for rule in expired:
            append_jsonl(
                PREFERENCE_EVENTS_PATH,
                {
                    "timestamp": utc_now(),
                    "event": "fast_rule_expired",
                    "rule": rule,
                },
            )
    return rules


def load_preferences() -> dict:
    return read_json(PREFERENCES_PATH, DEFAULT_PREFERENCES)


def load_preference_events(limit: int = 50) -> list[dict]:
    ensure_notification_files()
    if not PREFERENCE_EVENTS_PATH.exists():
        return []
    events = []
    try:
        with open(PREFERENCE_EVENTS_PATH) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return events[-limit:]


def add_preference(text: str, source: str = "manual", user_id: int | None = None) -> dict:
    pref = {
        "id": uuid.uuid4().hex[:12],
        "created_at": utc_now(),
        "source": source,
        "created_by": user_id,
        "text": text.strip(),
    }
    data = load_preferences()
    data.setdefault("active", []).append(pref)
    data["updated_at"] = utc_now()
    write_json(PREFERENCES_PATH, data)
    append_jsonl(PREFERENCE_EVENTS_PATH, {"timestamp": utc_now(), "event": "added", **pref})
    return pref


def clear_preferences(source: str = "manual", user_id: int | None = None) -> int:
    data = load_preferences()
    count = len(data.get("active", []))
    data["active"] = []
    data["updated_at"] = utc_now()
    write_json(PREFERENCES_PATH, data)
    append_jsonl(
        PREFERENCE_EVENTS_PATH,
        {
            "timestamp": utc_now(),
            "event": "cleared",
            "source": source,
            "created_by": user_id,
            "cleared_count": count,
        },
    )
    return count


def summarize_preferences(max_items: int = 12) -> str:
    prefs = load_preferences().get("active", [])
    if not prefs:
        return "No hay preferencias activas."
    lines = []
    for pref in prefs[-max_items:]:
        created = pref.get("created_at", "?")
        lines.append(f"- {pref.get('id')}: {pref.get('text')} ({created})")
    extra = len(prefs) - len(lines)
    if extra > 0:
        lines.insert(0, f"... {extra} preferencias anteriores omitidas")
    return "\n".join(lines)
