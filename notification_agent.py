#!/usr/bin/env python3
"""
Notification decision agent for Telegram triggers.

Input: a JSON object on stdin or via --input-json with fields such as:
sender_name, sender_id, chat_title, is_private, event_type, text, media, timestamp.

Output: a JSON decision. Every input and decision is appended to
notification-agent/decisions.jsonl for future evaluation datasets.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import requests
from dotenv import load_dotenv

from notification_state import (
    CONVERSATIONS_PATH,
    DECISIONS_PATH,
    APP_DIR,
    append_jsonl,
    load_preference_events,
    load_preferences,
    load_rules,
    parse_iso_datetime,
    utc_now,
)

load_dotenv(APP_DIR / ".env")

MODEL = os.environ.get("NOTIFICATION_CLAUDE_MODEL", "claude-haiku-4-5")
CLAUDE_TIMEOUT = int(os.environ.get("NOTIFICATION_CLAUDE_TIMEOUT", "90"))
OWN_BOT_SENDERS = os.environ.get("NOTIFICATION_OWN_BOT_SENDERS", "")
CONVERSATION_MAX_MESSAGES = int(os.environ.get("NOTIFICATION_CONTEXT_MESSAGES", "20"))
CONVERSATION_MAX_GAP_HOURS = int(os.environ.get("NOTIFICATION_CONTEXT_GAP_HOURS", "24"))
CRITICAL_NTFY_TAGS = os.environ.get("NTFY_CRITICAL_TAGS", "rotating_light")


def norm(value) -> str:
    return str(value or "").strip().casefold()


def list_norm(values) -> set[str]:
    return {norm(v) for v in values or [] if str(v).strip()}


def csv_norm(value: str) -> set[str]:
    return {norm(part) for part in str(value or "").split(",") if part.strip()}


def trigger_sender(trigger: dict) -> str:
    return (
        trigger.get("sender_name")
        or trigger.get("sender_username")
        or trigger.get("sender_id")
        or "desconocido"
    )


def trigger_event_label(trigger: dict) -> str:
    return str(
        trigger.get("event_type")
        or trigger.get("media")
        or trigger.get("label")
        or "mensaje"
    )


def event_is_call(trigger: dict) -> bool:
    if trigger.get("call_state") not in (None, "entrante", "incoming"):
        return False
    event_type = str(trigger.get("event_type") or "").casefold()
    return event_type in ("call", "videocall")


def event_is_videocall(trigger: dict) -> bool:
    event_type = str(trigger.get("event_type") or "").casefold()
    return event_type == "videocall"


def is_group_message(trigger: dict) -> bool:
    if "is_private" in trigger:
        return not bool(trigger.get("is_private"))
    return bool(trigger.get("chat_title") or trigger.get("group_title"))


def is_private_human_trigger(trigger: dict) -> bool:
    return bool(trigger.get("is_private")) and not bool(trigger.get("sender_is_bot"))


def trigger_peer_id(trigger: dict):
    return trigger.get("conversation_peer_id") or trigger.get("sender_id") or trigger.get("chat_id")


def message_timestamp(message: dict) -> datetime | None:
    return parse_iso_datetime(message.get("timestamp") or message.get("telegram_date"))


def load_conversation_context(trigger: dict) -> dict | None:
    peer_id = trigger_peer_id(trigger)
    if not is_private_human_trigger(trigger) or peer_id is None:
        return None
    if not CONVERSATIONS_PATH.exists():
        return {
            "available": False,
            "reason": "conversation_history_file_missing",
            "peer_id": peer_id,
        }

    trigger_time = parse_iso_datetime(trigger.get("timestamp") or trigger.get("telegram_date"))
    max_gap = timedelta(hours=CONVERSATION_MAX_GAP_HOURS)
    messages = []
    try:
        with open(CONVERSATIONS_PATH) as f:
            for line in f:
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if str(message.get("peer_id")) != str(peer_id):
                    continue
                timestamp = message_timestamp(message)
                if not timestamp:
                    continue
                if trigger_time and timestamp > trigger_time + timedelta(minutes=5):
                    continue
                messages.append((timestamp, message))
    except OSError as exc:
        return {
            "available": False,
            "reason": f"conversation_history_read_failed:{exc}",
            "peer_id": peer_id,
        }

    messages.sort(key=lambda item: item[0])
    selected = []
    newer_timestamp = None
    for timestamp, message in reversed(messages):
        if newer_timestamp and newer_timestamp - timestamp > max_gap:
            break
        selected.append(message)
        newer_timestamp = timestamp
        if len(selected) >= CONVERSATION_MAX_MESSAGES:
            break
    selected.reverse()

    return {
        "available": True,
        "definition": (
            f"Private human conversation segment for this peer. Includes up to "
            f"{CONVERSATION_MAX_MESSAGES} messages, walking backward from the "
            f"latest message while gaps are <= {CONVERSATION_MAX_GAP_HOURS}h."
        ),
        "peer_id": peer_id,
        "message_count": len(selected),
        "messages": selected,
        "complete_conversation_access": {
            "local_jsonl_path": str(CONVERSATIONS_PATH),
            "filter": {"peer_id": peer_id},
            "note": (
                "The JSONL file stores lightweight private-message history seen by "
                "the listener. Filter by peer_id to inspect more than the clipped context."
            ),
        },
    }


def mentioned_me(trigger: dict, rules: dict) -> bool:
    text = norm(trigger.get("text") or trigger.get("raw_text"))
    if not text:
        return False
    for name in rules.get("my_names", []):
        if re.search(rf"(^|\W){re.escape(norm(name))}($|\W)", text):
            return True
    return False


def field_matches(value: str, expected: list[str] | None) -> bool:
    if not expected:
        return True
    normalized = norm(value)
    return normalized in list_norm(expected)


def text_contains_any(trigger: dict, needles: list[str] | None) -> bool:
    if not needles:
        return True
    text = norm(trigger.get("text") or trigger.get("raw_text"))
    return any(norm(needle) in text for needle in needles)


def immediate_presence_signal(trigger: dict) -> bool:
    if not is_private_human_trigger(trigger):
        return False
    text = norm(trigger.get("text") or trigger.get("raw_text"))
    if not text:
        return False
    patterns = [
        r"^\W*puerta+\W*$",
        r"\b(estoy|estamos|toy|tamos)\s+(en\s+)?(la\s+)?puerta\b",
        r"\b(ya\s+)?(estoy|estamos|toy|tamos)\s+(abajo|afuera|fuera)\b",
        r"^\W*(ya\s+)?llegu[eé]\W*$",
        r"^\W*(ya\s+)?llegamos\W*$",
        r"\b(ya\s+)?llegu[eé]\s+(a\s+)?(tu\s+)?(casa|dpto|depto|departamento|puerta)\b",
        r"\bacabo\s+de\s+llegar\b",
        r"\brecien\s+llegu[eé]\b",
    ]
    return any(re.search(pattern, text) for pattern in patterns)


def custom_rule_matches(rule: dict, trigger: dict) -> bool:
    if not rule.get("enabled", True):
        return False

    conditions = rule.get("conditions") or {}
    if conditions.get("call") is True and not event_is_call(trigger):
        return False
    if conditions.get("videocall") is True and not event_is_videocall(trigger):
        return False
    if conditions.get("private") is True and is_group_message(trigger):
        return False
    if conditions.get("private") is False and not is_group_message(trigger):
        return False

    event_types = conditions.get("event_types")
    if event_types and not field_matches(trigger_event_label(trigger), event_types):
        return False
    if not field_matches(trigger_sender(trigger), conditions.get("senders")):
        return False
    chat = trigger.get("chat_title") or trigger.get("group_title") or ""
    if not field_matches(chat, conditions.get("chats")):
        return False
    if not text_contains_any(trigger, conditions.get("text_contains")):
        return False
    return True


def render_rule_notification(rule: dict, trigger: dict) -> str:
    decision = rule.get("decision") or {}
    template = decision.get("notification_text") or "{sender}: {text}"
    text = trigger.get("text") or trigger.get("raw_text") or trigger_event_label(trigger)
    values = {
        "sender": trigger_sender(trigger),
        "text": str(text).strip(),
        "event_label": trigger_event_label(trigger),
        "chat": trigger.get("chat_title") or trigger.get("group_title") or "DM",
        "rule": rule.get("description") or rule.get("id") or "fast rule",
    }
    try:
        return template.format(**values)
    except Exception:
        return fallback_notification_text(
            trigger,
            {"reason": decision.get("reason") or rule.get("description")},
        )


def apply_custom_rules(trigger: dict, rules: dict) -> dict | None:
    for rule in reversed(rules.get("custom_rules", [])):
        if not custom_rule_matches(rule, trigger):
            continue
        action = rule.get("action")
        if action not in ("discard", "notify", "defer_to_claude"):
            continue
        return {
            "action": action,
            "reason": f"custom_rule:{rule.get('id')}",
            "matched": {"rule": rule},
        }
    return None


def apply_fast_rules(trigger: dict, rules: dict) -> dict:
    if (
        trigger.get("event_type") in ("call", "videocall", "call_history")
        and trigger.get("call_state") not in (None, "entrante", "incoming")
    ):
        return {
            "action": "discard",
            "reason": "non_incoming_call_state",
            "matched": {"call_state": trigger.get("call_state")},
        }

    custom_result = apply_custom_rules(trigger, rules)
    if custom_result:
        return custom_result

    sender = norm(trigger_sender(trigger))
    chat = norm(trigger.get("chat_title") or trigger.get("group_title"))
    important = list_norm(rules.get("important_people"))
    never_discard = list_norm(
        rules.get("never_discard_people", rules.get("always_allow_people", []))
    )
    discard_people = list_norm(rules.get("discard_people"))
    discard_chats = list_norm(rules.get("discard_chats"))
    is_important = sender in important or sender in never_discard
    is_call = event_is_call(trigger)

    if sender in csv_norm(OWN_BOT_SENDERS):
        return {
            "action": "discard",
            "reason": "own_bot_sender_discarded",
            "matched": {"sender": sender},
        }

    if immediate_presence_signal(trigger):
        return {
            "action": "defer_to_claude",
            "reason": "immediate_presence_signal",
            "matched": {"sender": sender, "candidate": "immediate_presence"},
        }

    if is_call and rules.get("never_discard_calls", rules.get("always_allow_calls", True)):
        return {
            "action": "defer_to_claude",
            "reason": "call_or_videocall_never_discarded_by_rule",
            "matched": {"sender": sender, "is_call": True},
        }
    if sender in never_discard:
        return {
            "action": "defer_to_claude",
            "reason": "sender_never_discarded_by_rule",
            "matched": {"sender": sender},
        }
    if sender in discard_people:
        return {
            "action": "discard",
            "reason": "sender_discarded_by_rule",
            "matched": {"sender": sender},
        }
    if chat and chat in discard_chats:
        return {
            "action": "discard",
            "reason": "chat_discarded_by_rule",
            "matched": {"chat": chat},
        }
    if rules.get("discard_non_important_people") and not is_important:
        return {
            "action": "discard",
            "reason": "sender_not_in_important_people",
            "matched": {"sender": sender},
        }
    if (
        rules.get("discard_group_messages_unless_mentioned")
        and is_group_message(trigger)
        and not is_important
        and not mentioned_me(trigger, rules)
    ):
        return {
            "action": "discard",
            "reason": "group_message_without_mention",
            "matched": {"chat": chat, "sender": sender},
        }
    if (
        rules.get("discard_media_without_text_from_non_important")
        and trigger.get("media")
        and not (trigger.get("text") or trigger.get("raw_text"))
        and not is_important
    ):
        return {
            "action": "discard",
            "reason": "media_without_text_from_non_important",
            "matched": {"sender": sender, "media": trigger.get("media")},
        }

    return {
        "action": "defer_to_claude",
        "reason": "no_fast_rule_discarded_trigger",
        "matched": {"sender": sender, "is_important": is_important},
    }


def build_prompt(
    trigger: dict,
    rules_result: dict,
    preferences: dict,
    preference_history: list[dict],
    conversation_context: dict | None,
) -> str:
    payload = {
        "current_time": datetime.now().astimezone().isoformat(),
        "task": (
            "Decide if this Telegram trigger should create a phone notification. "
            "Consider the user's active preferences, historical preference records, "
            "the sender, whether it is a call/videocall, the current message, and "
            "the recent private conversation context when provided."
        ),
        "output_contract": {
            "notify": "boolean",
            "urgency": "low|normal|high|critical",
            "reason": "short human-readable reason",
            "notification_text": "short phone notification text in Spanish if notify=true, else empty string",
            "confidence": "number from 0 to 1",
        },
        "policy": [
            "For direct messages and explicit group mentions, notify only if the content is genuinely urgent or needs immediate attention.",
            "For private human chats, treat time-sensitive coordination as notify-worthy even when it is not an emergency: meeting today, visiting today, current availability, current location, 'are you home?', 'can we meet today?', 'I am coming at 13', confirmations or updates for plans happening today/now.",
            "For private human chats, notify with critical urgency for immediate physical-presence messages such as 'Estoy en la puerta', 'Puertaaa', 'Estoy abajo', 'Estoy afuera', 'Llegué', or 'Ya llegamos', when context indicates they are physically waiting for the user now.",
            "Do not treat travel/status updates as immediate physical presence unless they imply waiting for the user now. For example, 'ya estamos en Mexico' should usually not be critical just because it says 'estamos'.",
            "If the current message completes or updates a prior same-day coordination thread in conversation_context, notify. Example: after 'I may pass by today, I will confirm later' and the user says 'ok, let me know', a later 'I organized myself, I will pass by at 13' should notify.",
            "Do not notify for ordinary chat, FYI messages, jokes, acknowledgements, or low-value bot messages.",
            "Calls and videocalls should usually be handled by fast notify rules before this model is called.",
            "Respect temporary preferences such as 'for today' using current_time.",
            "If preferences conflict, newer active preferences should generally win.",
            "For group messages, always start notification_text with the group name in brackets, e.g. '[Group Name] Sender: message text'.",
            "For private messages, use 'Sender: message text' without a group prefix.",
            "Always include the actual message text in notification_text, never just the event type.",
        ],
        "fast_rules_result": rules_result,
        "active_preferences": preferences.get("active", []),
        "recent_preference_history": preference_history,
        "preferences_updated_at": preferences.get("updated_at"),
        "telegram_trigger": trigger,
        "conversation_context": conversation_context,
    }
    return (
        "Return only valid JSON matching output_contract. No markdown.\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
    )


def parse_claude_json(stdout: str) -> tuple[dict | None, str]:
    stdout = stdout.strip()
    if not stdout:
        return None, ""
    try:
        data = json.loads(stdout)
        if isinstance(data, dict) and "result" in data:
            raw = data.get("result") or ""
            return json.loads(raw), raw
        return data, stdout
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", stdout, re.DOTALL)
        if not match:
            return None, stdout
        try:
            return json.loads(match.group(0)), stdout
        except json.JSONDecodeError:
            return None, stdout


def ask_claude(prompt: str) -> tuple[dict, dict]:
    cmd = [
        "claude",
        "--dangerously-skip-permissions",
        "--model",
        MODEL,
        "-p",
        prompt,
        "--output-format",
        "json",
    ]
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=CLAUDE_TIMEOUT,
        cwd=str(APP_DIR),
        env={**os.environ, "TERM": "xterm", "HOME": os.path.expanduser("~")},
    )
    parsed, raw = parse_claude_json(result.stdout)
    meta = {
        "model": MODEL,
        "returncode": result.returncode,
        "stdout": result.stdout.strip(),
        "stderr": result.stderr.strip(),
        "raw_result": raw,
    }
    if parsed is None:
        return {
            "notify": False,
            "urgency": "low",
            "reason": "Claude did not return parseable JSON.",
            "notification_text": "",
            "confidence": 0,
        }, meta
    return normalize_decision(parsed), meta


def normalize_decision(decision: dict) -> dict:
    return {
        "notify": bool(decision.get("notify")),
        "urgency": str(decision.get("urgency") or "normal"),
        "reason": str(decision.get("reason") or ""),
        "notification_text": str(decision.get("notification_text") or ""),
        "confidence": decision.get("confidence", None),
    }


def fallback_notification_text(trigger: dict, decision: dict) -> str:
    sender = trigger_sender(trigger)
    text = trigger.get("text") or trigger.get("raw_text") or trigger.get("media") or trigger.get("event_type") or ""
    text = str(text).strip()
    if len(text) > 200:
        text = text[:197] + "..."
    chat = trigger.get("chat_title") or trigger.get("group_title") or ""
    if chat and not trigger.get("is_private", True):
        return f"[{chat}] {sender}: {text}".strip()
    return f"{sender}: {text}".strip()


def ntfy_priority(urgency: str) -> str:
    return {
        "low": "low",
        "normal": "default",
        "high": "high",
        "critical": "urgent",
    }.get(str(urgency).lower(), "default")


def ntfy_tags(urgency: str) -> str:
    if str(urgency).lower() == "critical":
        return CRITICAL_NTFY_TAGS
    return os.environ.get("NTFY_NOTIFICATION_TAGS", "bell")


def send_ntfy_notification(text: str, decision: dict) -> tuple[bool, str]:
    topic = os.environ.get("NTFY_TOPIC")
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    if not topic:
        return False, "Missing NTFY_TOPIC"

    try:
        response = requests.post(
            f"{server}/{topic}",
            data=text.encode("utf-8"),
            headers={
                "Title": os.environ.get("NTFY_NOTIFICATION_TITLE", "Secretary"),
                "Priority": ntfy_priority(decision.get("urgency", "normal")),
                "Tags": ntfy_tags(decision.get("urgency", "normal")),
            },
            timeout=10,
        )
    except requests.RequestException as exc:
        return False, str(exc)
    if response.status_code >= 400:
        return False, response.text[-1000:]
    return True, response.text


def decide(trigger: dict, send: bool = True) -> dict:
    rules = load_rules()
    preferences = load_preferences()
    preference_history = load_preference_events()
    rules_result = apply_fast_rules(trigger, rules)
    claude_meta = None
    conversation_context = None

    if rules_result["action"] == "discard":
        decision = {
            "notify": False,
            "urgency": "low",
            "reason": rules_result["reason"],
            "notification_text": "",
            "confidence": 1,
        }
    elif rules_result["action"] == "notify":
        rule = rules_result.get("matched", {}).get("rule", {})
        rule_decision = rules_result.get("decision") or rule.get("decision") or {}
        decision = {
            "notify": True,
            "urgency": rule_decision.get("urgency", "normal"),
            "reason": rule_decision.get("reason") or rules_result["reason"],
            "notification_text": render_rule_notification(rule, trigger),
            "confidence": 1,
        }
    else:
        conversation_context = load_conversation_context(trigger)
        prompt = build_prompt(
            trigger,
            rules_result,
            preferences,
            preference_history,
            conversation_context,
        )
        decision, claude_meta = ask_claude(prompt)

    ntfy_result = None
    if decision["notify"]:
        if not decision.get("notification_text"):
            decision["notification_text"] = fallback_notification_text(trigger, decision)
        if send:
            ok, detail = send_ntfy_notification(decision["notification_text"], decision)
            ntfy_result = {"sent": ok, "detail": detail}

    record = {
        "timestamp": utc_now(),
        "trigger": trigger,
        "rules_result": rules_result,
        "preferences_snapshot": preferences,
        "preference_history_snapshot": preference_history,
        "conversation_context": conversation_context,
        "decision": decision,
        "claude": claude_meta,
        "ntfy": ntfy_result,
    }
    append_jsonl(DECISIONS_PATH, record)
    return record


def read_trigger(args) -> dict:
    if args.input_json:
        return json.loads(args.input_json)
    if args.input_file:
        return json.loads(Path(args.input_file).read_text())
    data = sys.stdin.read().strip()
    if not data:
        raise SystemExit("Pass trigger JSON on stdin, --input-json, or --input-file.")
    return json.loads(data)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input-json")
    parser.add_argument("--input-file")
    parser.add_argument("--dry-run", action="store_true", help="Decide and log, but do not send ntfy.")
    args = parser.parse_args()

    trigger = read_trigger(args)
    record = decide(trigger, send=not args.dry_run)
    print(json.dumps(record["decision"], ensure_ascii=False))


if __name__ == "__main__":
    main()
