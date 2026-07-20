# Secretary

Secretary is a small personal notification filter for Telegram. It listens to a
Telegram user account with Telethon, applies deterministic rules, optionally asks
Claude for judgment, and sends phone notifications through ntfy.

It is meant for people who want fewer interruptions without missing messages that
need attention now: calls, direct urgent messages, same-day coordination, and
someone saying they are at the door.

## Why?

Mobile phones keep us connected, but they have become so noisy that many people
cannot keep notifications turned on. Turning them off solves the interruption
problem, but creates a different one: checking the phone every few minutes "just
in case" someone wrote something important.

That loop is bad for focus and makes the phone more addictive, not less.

Secretaries have long helped busy people stay reachable without personally
processing every interruption. They filter irrelevant messages, understand
context, and notify immediately when something actually needs attention. LLMs
make a lightweight personal version of that possible for everyone.

Secretary is an experiment in that direction: keep the phone quiet by default,
but still let important messages break through.

## Features

- Listens to incoming Telegram messages and call events from a user account.
- Drops noisy group messages unless they mention you.
- Sends calls and matching fast rules directly to ntfy.
- Sends private human messages to Claude with recent conversation context.
- Keeps up to 20 messages from the current private conversation segment, where a
  segment is cut when consecutive messages are more than 24 hours apart.
- Treats same-day coordination as notify-worthy, even when it is not an emergency.
- Marks immediate physical-presence messages as candidates for critical alerts.
- Supports temporary fast rules and do-not-disturb state from the CLI.
- Ignores voice/audio messages by default, with optional DND auto-replies.

## Requirements

- Python 3.10+
- A Telegram API ID and hash from <https://my.telegram.org/apps>
- The `claude` CLI installed and authenticated
- An ntfy topic, for example on <https://ntfy.sh>

## Install

```bash
git clone https://github.com/your-user/secretary.git
cd secretary
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` with your Telegram API credentials and ntfy topic.

Run the listener once interactively to create the Telethon session:

```bash
.venv/bin/python3 telegram_notification_listener.py
```

Telegram will ask for your phone login code the first time.

## Run Manually

```bash
.venv/bin/python3 telegram_notification_listener.py
```

In another terminal you can test the decision agent:

```bash
echo '{"sender_name":"Alex","sender_is_bot":false,"is_private":true,"event_type":"message","text":"Are you home? I can stop by today"}' \
  | .venv/bin/python3 notification_agent.py --dry-run
```

## systemd

Copy the template and edit the paths/user:

```bash
sudo cp systemd/secretary-telegram-listener.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now secretary-telegram-listener.service
systemctl status secretary-telegram-listener.service --no-pager
```

The template assumes the app lives at `/opt/secretary`; adjust it if you deploy
elsewhere.

## Fast Rules

Fast rules avoid model calls for obvious cases. They live in
`notification-agent/rules.json` and can be managed with:

```bash
.venv/bin/python3 notification_rules.py list
.venv/bin/python3 notification_rules.py dnd status
.venv/bin/python3 notification_rules.py dnd on --duration 2h --reason "focus time"
.venv/bin/python3 notification_rules.py dnd off
.venv/bin/python3 notification_rules.py add --description "Notify on calls" --action notify --call --duration forever --urgency high --notification-text "{sender}: {event_label}"
.venv/bin/python3 notification_rules.py add --description "Ignore group chatter for 2h" --action discard --condition-json '{"private": false}' --duration 2h
.venv/bin/python3 notification_rules.py remove <rule_id>
```

Durations can be `30m`, `2h`, `1d`, `today`, or `forever`.

## Runtime Files

The app creates a local `notification-agent/` directory containing:

- `rules.json`: deterministic fast rules and DND state.
- `preferences.json`: natural-language notification preferences.
- `preferences.events.jsonl`: append-only preference/rule history.
- `decisions.jsonl`: append-only decisions and model metadata.
- `conversations.jsonl`: lightweight private-message history used for context.
- `audio_auto_replies.json`: DND audio auto-reply cooldowns.

These files may contain private messages, names, Telegram IDs, and ntfy details.
They are ignored by git.

## How Decisions Work

1. The listener receives a Telegram event and builds a trigger.
2. The agent applies fast rules.
3. If the trigger is a private human DM and no fast rule decides it, the agent
   includes recent conversation context in the Claude prompt.
4. Claude returns JSON with `notify`, `urgency`, `reason`, `notification_text`,
   and `confidence`.
5. If `notify=true`, the agent sends the text to ntfy.

Urgency maps to ntfy priority:

- `low` -> `low`
- `normal` -> `default`
- `high` -> `high`
- `critical` -> `urgent`

The actual phone sound is controlled by the ntfy app and your operating system's
notification channel settings.

## Privacy Notes

This app processes private Telegram messages locally and may send selected
message contents to Claude and ntfy. Review the prompt in `notification_agent.py`
and the data files in `notification-agent/` before running it on sensitive
accounts.

## Related Ideas

Secretary sits near a few broader ideas and tools:

- [Secretary](https://en.wikipedia.org/wiki/Secretary), the human role this tool
  is borrowing from.
- [Attention economy](https://en.wikipedia.org/wiki/Attention_economy), the
  economic incentive behind many distracting interfaces.
- [Cognitive warfare](https://en.wikipedia.org/wiki/Cognitive_warfare), a more
  extreme framing of competition over perception and attention.
- [YIHAD CONTRA LAS CORPORACIONES DE LA DISTRACCION](https://yccd.ar/) and its
  [disciplina](https://yccd.ar/disciplina.html) page.
- [Guia cyberciruja para la autodeterminacion digital](https://www.421.news/es/guia-cyberciruja-para-la-autodeterminacion-digital/?ref=421-newsletter).
- [News Feed Eradicator](https://chromewebstore.google.com/detail/news-feed-eradicator/fjcldmjmjhkklehbacihaiopjklihlgg?hl=en&pli=1),
  a browser extension that removes automatic feeds from social networks so they
  behave more like tools you intentionally open and search.

## Next Steps

- Extend beyond Telegram.
- Add email as another input.
- Support multiple LLM providers.
- Add a small web UI for reviewing decisions and tuning rules.
- Improve critical notification channels for phone sounds that feel closer to a
  ringtone than a normal push notification.
