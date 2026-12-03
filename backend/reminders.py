"""Automatic RSVP reminder emails.

For every upcoming Spiel/Training/Treffen we email every active player with an
email address who has not yet answered (zugesagt/abgesagt). At most four
reminders per event and player: 4 days, 2 days, 1 day and 6 hours before the
start. No emails between 22:00 and 08:00 (Berlin time) — a reminder that falls
into the night is sent at 08:00 instead, as long as the event hasn't started.
Once a player answers, they stop receiving reminders.

A background loop (started in server.py) scans every 10 minutes, so reminders
go out even when nobody has the app open.
"""
import asyncio
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from db import db
from email_service import send_rsvp_reminder
from push import direct_conv_id, notify_new_message

logger = logging.getLogger(__name__)

BERLIN = ZoneInfo("Europe/Berlin")
THRESHOLDS_HOURS = [6, 24, 48, 96]  # ascending
QUIET_START, QUIET_END = 22, 8
SCAN_INTERVAL_SECONDS = 600


def _to_dt(date_s: str, time_s: str) -> datetime | None:
    """Event (YYYY-MM-DD, HH:MM) is stored in Berlin local time."""
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_s or ""):
        return None
    if not re.match(r"^\d{2}:\d{2}$", time_s or ""):
        return None
    try:
        return datetime.fromisoformat(f"{date_s}T{time_s}:00").replace(tzinfo=BERLIN)
    except ValueError:
        return None


def _is_quiet(now_berlin: datetime) -> bool:
    return now_berlin.hour >= QUIET_START or now_berlin.hour < QUIET_END


async def check_and_send_rsvp_reminders() -> int:
    """Idempotent scan; safe to call as often as callers wish.

    Returns the number of reminder emails actually sent in this run.
    """
    now = datetime.now(timezone.utc)
    if _is_quiet(now.astimezone(BERLIN)):
        return 0

    # Debounce: at most one full scan per 10-minute window across all callers.
    slot_key = "reminder_scan:" + now.strftime("%Y-%m-%dT%H:%M")[:15] + "0"
    lock = await db.system_events.update_one(
        {"key": slot_key},
        {"$setOnInsert": {"key": slot_key, "created_at": now.isoformat()}},
        upsert=True,
    )
    if lock.upserted_id is None:
        return 0

    max_ahead = THRESHOLDS_HOURS[-1]
    horizon = now + timedelta(hours=max_ahead + 24)
    events = await db.events.find(
        {
            "$or": [{"cancelled": {"$exists": False}}, {"cancelled": False}],
            "date": {"$gte": (now - timedelta(days=1)).strftime("%Y-%m-%d"),
                     "$lte": horizon.strftime("%Y-%m-%d")},
        },
        {"_id": 0},
    ).to_list(500)

    players = await db.players.find(
        {"email": {"$nin": [None, ""], "$exists": True}, "status": {"$ne": "Inaktiv"}},
        {"_id": 0, "id": 1, "name": 1, "email": 1},
    ).to_list(500)
    if not players:
        return 0
    pids = [p["id"] for p in players]

    sent = 0
    for ev in events:
        dt = _to_dt(ev.get("date"), ev.get("time"))
        if not dt:
            continue
        hours_left = (dt - now).total_seconds() / 3600
        if hours_left <= 0 or hours_left > max_ahead:
            continue
        # The tightest threshold we've already passed, e.g. 30h left -> 48h reminder.
        due = next(t for t in THRESHOLDS_HOURS if hours_left <= t)

        answered = await db.attendance.find(
            {"event_id": ev["id"], "player_id": {"$in": pids}, "status": {"$in": ["zugesagt", "abgesagt"]}},
            {"_id": 0, "player_id": 1},
        ).to_list(500)
        answered_ids = {a["player_id"] for a in answered}

        for p in players:
            if p["id"] in answered_ids:
                continue
            email = (p.get("email") or "").strip()
            if "@" not in email:
                continue
            marker = f"rsvp_reminder:{ev['id']}:{p['id']}:h{due}"
            res = await db.system_events.update_one(
                {"key": marker},
                {"$setOnInsert": {
                    "key": marker,
                    "event_id": ev["id"],
                    "player_id": p["id"],
                    "threshold_h": due,
                    "created_at": now.isoformat(),
                }},
                upsert=True,
            )
            if res.upserted_id is None:
                continue  # this reminder was already sent
            try:
                await asyncio.to_thread(
                    send_rsvp_reminder,
                    email=email,
                    name=p.get("name") or "",
                    event=ev,
                    hours_left=round(hours_left),
                )
                sent += 1
            except Exception as e:  # network failures logged only
                logger.warning("RSVP reminder failed for %s / %s: %s", p["id"], ev["id"], e)
    if sent:
        logger.info("Sent %d RSVP reminder email(s)", sent)
    return sent


CHAT_DAYS_BEFORE = 3
CHAT_HOUR = 12


async def check_and_send_chat_reminders() -> int:
    """Daily 12:00 (Berlin) direct-chat reminder from the coach to every active
    player who hasn't answered, on each of the 3 days before an event."""
    now = datetime.now(timezone.utc)
    now_b = now.astimezone(BERLIN)
    if now_b.hour != CHAT_HOUR:
        return 0
    coach = await db.players.find_one({"position": "Coach"}, {"_id": 0, "id": 1, "name": 1})
    if not coach:
        return 0
    today = now_b.date()
    days = [(today + timedelta(days=d)).isoformat() for d in range(1, CHAT_DAYS_BEFORE + 1)]
    events = await db.events.find(
        {"$or": [{"cancelled": {"$exists": False}}, {"cancelled": False}], "date": {"$in": days}},
        {"_id": 0},
    ).to_list(200)
    if not events:
        return 0
    players = await db.players.find(
        {"status": {"$ne": "Inaktiv"}, "id": {"$ne": coach["id"]}},
        {"_id": 0, "id": 1, "name": 1},
    ).to_list(500)

    sent = 0
    for ev in sorted(events, key=lambda e: (e.get("date"), e.get("time") or "")):
        answered = await db.attendance.find(
            {"event_id": ev["id"], "status": {"$in": ["zugesagt", "abgesagt"]}},
            {"_id": 0, "player_id": 1},
        ).to_list(500)
        answered_ids = {a["player_id"] for a in answered}
        kind = ev.get("type") or "Termin"
        opp = (ev.get("opponent") or "").strip()
        title = f"Spiel vs. {opp}" if kind == "Spiel" and opp else kind
        y, m, d = ev["date"].split("-")
        days_left = (datetime.fromisoformat(ev["date"]).date() - today).days
        when = "morgen" if days_left == 1 else f"in {days_left} Tagen"
        time_s = f" um {ev['time']} Uhr" if ev.get("time") else ""
        for p in players:
            if p["id"] in answered_ids:
                continue
            marker = f"rsvp_chat:{ev['id']}:{p['id']}:{today.isoformat()}"
            res = await db.system_events.update_one(
                {"key": marker},
                {"$setOnInsert": {"key": marker, "created_at": now.isoformat()}},
                upsert=True,
            )
            if res.upserted_id is None:
                continue
            first = ((p.get("name") or "").split() or ["Sportsfreund"])[0]
            text = (
                f"⏰ Hallo {first}, du hast für {title} {when} ({d}.{m}.{y}{time_s}) "
                f"noch nicht abgestimmt. Bitte sag kurz in den Terminen zu oder ab – danke! 🙌"
            )
            cid = direct_conv_id(coach["id"], p["id"])
            iso = datetime.now(timezone.utc).isoformat()
            await db.messages.insert_one({
                "id": "MSG" + uuid.uuid4().hex[:10],
                "conversation_id": cid,
                "scope": "direct",
                "sender_id": coach["id"],
                "sender_name": coach.get("name") or "Trainer",
                "text": text,
                "created_at": iso,
                "reminder": True,
            })
            # Don't make the automatic message show up as unread for the coach.
            await db.reads.update_one(
                {"player_id": coach["id"], "conversation_id": cid},
                {"$set": {"last_read": iso}},
                upsert=True,
            )
            try:
                await notify_new_message("direct", cid, coach["id"], coach.get("name") or "Trainer", text)
            except Exception as e:
                logger.warning("Chat reminder push failed: %s", e)
            sent += 1
    if sent:
        logger.info("Sent %d RSVP chat reminder(s)", sent)
    return sent


async def reminder_loop() -> None:
    while True:
        try:
            await check_and_send_rsvp_reminders()
            await check_and_send_chat_reminders()
        except Exception as e:
            logger.warning("Reminder scan failed: %s", e)
        await asyncio.sleep(SCAN_INTERVAL_SECONDS)
