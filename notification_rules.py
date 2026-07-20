#!/usr/bin/env python3
"""Manage notification fast rules from Claude or a shell."""
import argparse
import json
import re
import uuid
from datetime import datetime, timedelta, timezone

from notification_state import (
    PREFERENCE_EVENTS_PATH,
    RULES_PATH,
    append_jsonl,
    load_rules,
    utc_now,
    write_json,
)


def parse_duration(value: str | None) -> str | None:
    if not value or value in ("forever", "permanent", "permanente"):
        return None
    if value in ("today", "hoy"):
        now = datetime.now().astimezone()
        tomorrow = (now + timedelta(days=1)).date()
        return datetime.combine(tomorrow, datetime.min.time(), now.tzinfo).isoformat()

    match = re.fullmatch(r"\s*(\d+)\s*(m|min|minutes?|h|hs|hours?|d|days?)\s*", value)
    if not match:
        raise SystemExit(
            "Invalid duration. Use examples like 30m, 2h, 1d, today, or forever."
        )
    amount = int(match.group(1))
    unit = match.group(2)
    if unit.startswith("m"):
        delta = timedelta(minutes=amount)
    elif unit.startswith("h"):
        delta = timedelta(hours=amount)
    else:
        delta = timedelta(days=amount)
    return (datetime.now(timezone.utc) + delta).isoformat()


def load_conditions(args) -> dict:
    conditions = json.loads(args.condition_json) if args.condition_json else {}
    if args.call:
        conditions["call"] = True
    if args.videocall:
        conditions["videocall"] = True
    if args.sender:
        conditions["senders"] = args.sender
    if args.chat:
        conditions["chats"] = args.chat
    if args.text_contains:
        conditions["text_contains"] = args.text_contains
    if args.private is not None:
        conditions["private"] = args.private
    return conditions


def save_rules(rules: dict, event: dict) -> None:
    write_json(RULES_PATH, rules)
    append_jsonl(PREFERENCE_EVENTS_PATH, {"timestamp": utc_now(), **event})


def add_rule(args) -> dict:
    rules = load_rules()
    rule = {
        "id": args.id or uuid.uuid4().hex[:12],
        "enabled": True,
        "created_at": utc_now(),
        "expires_at": args.expires_at or parse_duration(args.duration),
        "description": args.description,
        "action": args.action,
        "conditions": load_conditions(args),
    }
    if args.action == "notify":
        rule["decision"] = {
            "urgency": args.urgency,
            "reason": args.reason or "matched_fast_rule",
            "notification_text": args.notification_text,
        }

    rules.setdefault("custom_rules", []).append(rule)
    save_rules(rules, {"event": "fast_rule_added", "rule": rule})
    return rule


def list_rules(_args) -> dict:
    rules = load_rules()
    return {"custom_rules": rules.get("custom_rules", [])}


def remove_rule(args) -> dict:
    rules = load_rules()
    before = rules.get("custom_rules", [])
    after = [rule for rule in before if rule.get("id") != args.id]
    rules["custom_rules"] = after
    removed = len(before) - len(after)
    save_rules(rules, {"event": "fast_rule_removed", "rule_id": args.id, "removed": removed})
    return {"removed": removed, "rule_id": args.id}


def clear_rules(args) -> dict:
    rules = load_rules()
    before = rules.get("custom_rules", [])
    if args.keep_defaults:
        after = [rule for rule in before if str(rule.get("id", "")).startswith("default-")]
    else:
        after = []
    rules["custom_rules"] = after
    removed = len(before) - len(after)
    save_rules(rules, {"event": "fast_rules_cleared", "removed": removed})
    return {"removed": removed}


def dnd_status(_args) -> dict:
    rules = load_rules()
    return rules.get("dnd", {})


def dnd_on(args) -> dict:
    rules = load_rules()
    dnd = {
        "enabled": True,
        "expires_at": args.expires_at or parse_duration(args.duration),
        "reason": args.reason,
        "updated_at": utc_now(),
    }
    rules["dnd"] = dnd
    save_rules(rules, {"event": "dnd_enabled", "dnd": dnd})
    return dnd


def dnd_off(args) -> dict:
    rules = load_rules()
    dnd = {
        **(rules.get("dnd") or {}),
        "enabled": False,
        "reason": args.reason,
        "updated_at": utc_now(),
    }
    rules["dnd"] = dnd
    save_rules(rules, {"event": "dnd_disabled", "dnd": dnd})
    return dnd


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser("add")
    add.add_argument("--id")
    add.add_argument("--description", required=True)
    add.add_argument("--action", choices=("notify", "discard", "defer_to_claude"), required=True)
    add.add_argument("--condition-json", help="JSON object merged with explicit condition flags.")
    add.add_argument("--call", action="store_true")
    add.add_argument("--videocall", action="store_true")
    add.add_argument("--sender", action="append")
    add.add_argument("--chat", action="append")
    add.add_argument("--text-contains", action="append")
    add.add_argument("--private", action=argparse.BooleanOptionalAction)
    add.add_argument("--duration", default="forever")
    add.add_argument("--expires-at")
    add.add_argument("--urgency", default="normal", choices=("low", "normal", "high", "critical"))
    add.add_argument("--reason")
    add.add_argument("--notification-text", default="{sender}: {text}")
    add.set_defaults(func=add_rule)

    list_cmd = sub.add_parser("list")
    list_cmd.set_defaults(func=list_rules)

    remove = sub.add_parser("remove")
    remove.add_argument("id")
    remove.set_defaults(func=remove_rule)

    clear = sub.add_parser("clear")
    clear.add_argument("--keep-defaults", action="store_true")
    clear.set_defaults(func=clear_rules)

    dnd = sub.add_parser("dnd")
    dnd_sub = dnd.add_subparsers(dest="dnd_command", required=True)

    dnd_status_cmd = dnd_sub.add_parser("status")
    dnd_status_cmd.set_defaults(func=dnd_status)

    dnd_on_cmd = dnd_sub.add_parser("on")
    dnd_on_cmd.add_argument("--duration", default="forever")
    dnd_on_cmd.add_argument("--expires-at")
    dnd_on_cmd.add_argument("--reason", default="manual")
    dnd_on_cmd.set_defaults(func=dnd_on)

    dnd_off_cmd = dnd_sub.add_parser("off")
    dnd_off_cmd.add_argument("--reason", default="manual")
    dnd_off_cmd.set_defaults(func=dnd_off)

    args = parser.parse_args()
    result = args.func(args)
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
