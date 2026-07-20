#!/usr/bin/env python3
"""Listen to the user's Telegram account and send triggers to notification_agent."""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv
from telethon import TelegramClient, events, types

from notification_state import (
    CONVERSATIONS_PATH,
    NOTIFICATION_DIR,
    append_jsonl,
    load_rules,
    utc_now,
)

APP_DIR = Path(__file__).resolve().parent
SESSION_DIR = APP_DIR / "telegram-sessions"
NOTIFICATION_AGENT = APP_DIR / "notification_agent.py"
AUDIO_AUTO_REPLY_STATE = NOTIFICATION_DIR / "audio_auto_replies.json"
AUDIO_AUTO_REPLY_EVENTS = NOTIFICATION_DIR / "audio_auto_replies.events.jsonl"
DEFAULT_AUDIO_AUTO_REPLY_TEXT = (
    "Hi, I cannot listen to voice messages right now. If this is urgent, "
    "please write a short text message or call."
)
AUDIO_AUTO_REPLY_COOLDOWN = timedelta(hours=24)

load_dotenv(APP_DIR / ".env")

AUDIO_AUTO_REPLY_TEXT = os.environ.get(
    "AUDIO_AUTO_REPLY_TEXT",
    DEFAULT_AUDIO_AUTO_REPLY_TEXT,
)
SESSION_NAME = os.environ.get("TELEGRAM_USER_SESSION", str(SESSION_DIR / "secretary"))
api_id = int(os.environ.get("TELEGRAM_API_ID") or os.environ.get("API_ID"))
api_hash = os.environ.get("TELEGRAM_API_HASH") or os.environ.get("API_HASH")

SESSION_DIR.mkdir(exist_ok=True)
client = TelegramClient(SESSION_NAME, api_id, api_hash)

_me = None
_calls = {}


async def me():
    global _me
    if _me is None:
        _me = await client.get_me()
    return _me


async def entity_name(entity_or_id):
    if entity_or_id is None:
        return "desconocido"
    try:
        entity = (
            await client.get_entity(entity_or_id)
            if isinstance(entity_or_id, int)
            else entity_or_id
        )
    except Exception:
        return str(entity_or_id)
    return (
        getattr(entity, "first_name", None)
        or getattr(entity, "title", None)
        or getattr(entity, "username", None)
        or str(getattr(entity, "id", "desconocido"))
    )


def media_label(msg):
    if isinstance(getattr(msg, "action", None), types.MessageActionPhoneCall):
        return call_action_label(msg.action)
    if msg.sticker:
        emoji = next((a.alt for a in msg.sticker.attributes if hasattr(a, "alt")), "")
        return f"sticker {emoji}".strip()
    if msg.voice:
        return "nota de voz"
    if msg.video_note:
        return "videomensaje"
    if msg.gif:
        return "gif"
    if msg.video:
        return "video"
    if msg.audio:
        return "audio"
    if msg.photo:
        return "foto"
    if msg.contact:
        return "contacto"
    if msg.geo:
        return "ubicacion"
    if msg.poll:
        return "encuesta"
    if msg.dice:
        return "emoji animado"
    if msg.document:
        name = next((a.file_name for a in msg.document.attributes if hasattr(a, "file_name")), "")
        return f"archivo {name}".strip()
    return None


def is_audio_message(msg):
    return bool(msg.voice or msg.audio)


def is_dnd_active():
    return bool((load_rules().get("dnd") or {}).get("enabled"))


def load_audio_auto_reply_state():
    try:
        return json.loads(AUDIO_AUTO_REPLY_STATE.read_text())
    except Exception:
        return {}


def save_audio_auto_reply_state(state):
    NOTIFICATION_DIR.mkdir(exist_ok=True)
    AUDIO_AUTO_REPLY_STATE.write_text(json.dumps(state, indent=2, ensure_ascii=False))


def should_send_audio_auto_reply(sender_id):
    if sender_id is None:
        return False
    state = load_audio_auto_reply_state()
    last = state.get(str(sender_id))
    if last:
        try:
            last_dt = datetime.fromisoformat(last)
            if datetime.now(timezone.utc) - last_dt < AUDIO_AUTO_REPLY_COOLDOWN:
                return False
        except ValueError:
            pass
    state[str(sender_id)] = datetime.now(timezone.utc).isoformat()
    cutoff = datetime.now(timezone.utc) - AUDIO_AUTO_REPLY_COOLDOWN
    clean = {}
    for key, value in state.items():
        try:
            if datetime.fromisoformat(value) >= cutoff:
                clean[key] = value
        except ValueError:
            continue
    save_audio_auto_reply_state(clean)
    return True


async def maybe_handle_audio(event, sender, sender_name):
    if not is_audio_message(event.message):
        return False

    sender_id = getattr(sender, "id", None)
    dnd_active = is_dnd_active()
    should_reply = (
        dnd_active
        and event.is_private
        and not getattr(sender, "bot", False)
        and should_send_audio_auto_reply(sender_id)
    )
    if should_reply:
        await event.reply(AUDIO_AUTO_REPLY_TEXT)

    append_jsonl(
        AUDIO_AUTO_REPLY_EVENTS,
        {
            "timestamp": utc_now(),
            "event": "audio_ignored",
            "sender_id": sender_id,
            "sender_name": sender_name,
            "is_private": event.is_private,
            "dnd_active": dnd_active,
            "auto_reply_sent": should_reply,
            "telegram_message_id": event.message.id,
        },
    )
    print(
        f"[{event.date.astimezone():%H:%M:%S}] {sender_name}: audio ignored "
        f"dnd={dnd_active} auto_reply={should_reply}",
        flush=True,
    )
    return True


def call_kind(obj) -> str:
    return "videollamada" if getattr(obj, "video", False) else "llamada"


def call_reason(reason):
    if isinstance(reason, types.PhoneCallDiscardReasonMissed):
        return "perdida"
    if isinstance(reason, types.PhoneCallDiscardReasonBusy):
        return "rechazada/ocupado"
    if isinstance(reason, types.PhoneCallDiscardReasonDisconnect):
        return "desconectada"
    if isinstance(reason, types.PhoneCallDiscardReasonHangup):
        return "finalizada"
    return None


def duration_label(seconds):
    if not seconds:
        return ""
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def call_action_label(action):
    kind = call_kind(action)
    reason = call_reason(getattr(action, "reason", None))
    duration = duration_label(getattr(action, "duration", None))
    parts = [kind]
    if reason:
        parts.append(reason)
    if duration:
        parts.append(duration)
    return " ".join(parts)


def run_notification_agent(trigger):
    cmd = [sys.executable, str(NOTIFICATION_AGENT)]
    result = subprocess.run(
        cmd,
        input=json.dumps(trigger, ensure_ascii=False),
        capture_output=True,
        text=True,
        timeout=int(os.environ.get("TELEGRAM_NOTIFICATION_AGENT_TIMEOUT", "120")),
        cwd=str(APP_DIR),
    )
    if result.returncode != 0:
        print(
            f"notification_agent failed rc={result.returncode} stderr={result.stderr.strip()}",
            flush=True,
        )
        return
    print(f"notification_agent decision: {result.stdout.strip()}", flush=True)


def base_trigger(**data):
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "source": "telegram_user_listener",
        **data,
    }


def conversation_entry(event, peer, peer_name, direction, media, text):
    return {
        "timestamp": event.date.astimezone(timezone.utc).isoformat(),
        "peer_id": getattr(peer, "id", None) or event.chat_id,
        "peer_name": peer_name,
        "peer_username": getattr(peer, "username", None),
        "peer_is_bot": bool(getattr(peer, "bot", False)),
        "direction": direction,
        "text": text,
        "media": media,
        "label": media or text,
        "telegram_message_id": event.message.id,
        "telegram_date": event.date.astimezone().isoformat(),
    }


def maybe_append_private_conversation(event, peer, peer_name, direction, media, text):
    if not event.is_private or getattr(peer, "bot", False):
        return
    append_jsonl(
        CONVERSATIONS_PATH,
        conversation_entry(event, peer, peer_name, direction, media, text),
    )


@client.on(events.NewMessage(incoming=True))
async def handle_message(event):
    sender = await event.get_sender()
    sender_name = await entity_name(sender)
    if await maybe_handle_audio(event, sender, sender_name):
        return

    chat = await event.get_chat()
    chat_title = None if event.is_private else getattr(chat, "title", None)
    media = media_label(event.message)
    text = event.raw_text or ""
    event_type = "call_history" if isinstance(getattr(event.message, "action", None), types.MessageActionPhoneCall) else "message"

    trigger = base_trigger(
        event_type=event_type,
        sender_id=getattr(sender, "id", None),
        sender_name=sender_name,
        sender_username=getattr(sender, "username", None),
        sender_is_bot=bool(getattr(sender, "bot", False)),
        chat_id=event.chat_id,
        chat_title=chat_title,
        is_private=event.is_private,
        text=text,
        raw_text=text,
        media=media,
        label=media or text,
        telegram_message_id=event.message.id,
        telegram_date=event.date.astimezone().isoformat(),
    )
    print(
        f"[{event.date.astimezone():%H:%M:%S}] {sender_name}: {media or text}",
        flush=True,
    )
    maybe_append_private_conversation(event, sender, sender_name, "incoming", media, text)
    run_notification_agent(trigger)


@client.on(events.NewMessage(outgoing=True))
async def handle_outgoing_message(event):
    if not event.is_private:
        return
    peer = await event.get_chat()
    peer_name = await entity_name(peer)
    media = media_label(event.message)
    text = event.raw_text or ""
    maybe_append_private_conversation(event, peer, peer_name, "outgoing", media, text)


@client.on(events.Raw(types.UpdatePhoneCall))
async def handle_call(update):
    call = update.phone_call
    call_id = getattr(call, "id", None)
    kind = call_kind(call)
    current_user = await me()
    admin_id = getattr(call, "admin_id", None)
    participant_id = getattr(call, "participant_id", None)

    other_id = None
    state = "actualizada"
    if isinstance(call, (types.PhoneCallRequested, types.PhoneCallWaiting)):
        if participant_id == current_user.id:
            other_id = admin_id
            state = "entrante"
        else:
            other_id = participant_id
            state = "saliente"
    elif isinstance(call, (types.PhoneCallAccepted, types.PhoneCall)):
        other_id = participant_id if admin_id == current_user.id else admin_id
        state = "aceptada" if isinstance(call, types.PhoneCallAccepted) else "conectada"
    elif isinstance(call, types.PhoneCallDiscarded):
        cached = _calls.pop(call_id, {})
        other_id = cached.get("other_id")
        state = call_reason(getattr(call, "reason", None)) or "terminada"

    sender_name = await entity_name(other_id)
    if other_id is not None:
        _calls[call_id] = {"other_id": other_id, "sender_name": sender_name}

    trigger = base_trigger(
        event_type="videocall" if getattr(call, "video", False) else "call",
        call_state=state,
        call_id=call_id,
        sender_id=other_id,
        sender_name=sender_name,
        is_private=True,
        text="",
        raw_text="",
        media=kind,
        label=f"{kind} {state}",
        telegram_date=getattr(call, "date", datetime.now(timezone.utc)).astimezone().isoformat()
        if getattr(call, "date", None)
        else datetime.now(timezone.utc).isoformat(),
        duration=getattr(call, "duration", None),
    )
    print(f"[{time.strftime('%H:%M:%S')}] {sender_name}: {kind} {state}", flush=True)
    run_notification_agent(trigger)


def main():
    client.start()
    print("Listening to the Telegram user account for notification events...", flush=True)
    client.run_until_disconnected()


if __name__ == "__main__":
    main()
