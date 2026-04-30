"""
Email agent: reads unread emails via IMAP, routes each through a handler
pipeline, and marks successfully processed messages as read.

Handler pipeline
----------------
Each handler inspects the message and returns True if it handled it (stopping
the pipeline) or False to pass to the next handler.  The final fallback is the
generic LLM action.

Current handlers (in order):
  1. ICS handler        – syncs calendar invites to a CalDAV server
  2. Text event handler – extracts events from plain-text emails via LLM tool calling
  3. LLM fallback       – summarises / classifies via OpenAI
"""

import imaplib
import email
import json
import os
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from email.message import Message
from typing import Callable
from urllib.parse import urlparse

import socks

import caldav
from caldav import error as caldav_error
from icalendar import Calendar, Event
from openai import OpenAI

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@dataclass
class Config:
    imap_host: str
    imap_port: int
    imap_user: str
    imap_pass: str
    imap_mailbox: str
    openai_api_key: str
    openai_model: str
    openai_base_url: str | None
    # CalDAV — required only when ICS attachments are processed
    caldav_url: str | None
    caldav_user: str | None
    caldav_pass: str | None
    caldav_calendar: str | None  # calendar display-name; None → use first one
    home_timezone: str           # IANA tz name used when the email doesn't specify one

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            imap_host=os.environ["IMAP_HOST"],
            imap_port=int(os.environ.get("IMAP_PORT", 993)),
            imap_user=os.environ["IMAP_USER"],
            imap_pass=os.environ["IMAP_PASS"],
            imap_mailbox=os.environ.get("IMAP_MAILBOX", "INBOX"),
            openai_api_key=os.environ["OPENAI_API_KEY"],
            openai_model=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
            openai_base_url=os.environ.get("OPENAI_BASE_URL"),
            caldav_url=os.environ.get("CALDAV_URL"),
            caldav_user=os.environ.get("CALDAV_USER"),
            caldav_pass=os.environ.get("CALDAV_PASS"),
            caldav_calendar=os.environ.get("CALDAV_CALENDAR"),
            home_timezone=os.environ.get("HOME_TIMEZONE", "Europe/Berlin"),
        )


# ---------------------------------------------------------------------------
# IMAP helpers
# ---------------------------------------------------------------------------

class _ProxiedIMAP4SSL(imaplib.IMAP4_SSL):
    """IMAP4_SSL that tunnels through a SOCKS5 proxy."""

    def __init__(self, host, port, proxy_addr, proxy_port, rdns=True, **kwargs):
        self._proxy_addr = proxy_addr
        self._proxy_port = proxy_port
        self._rdns = rdns
        super().__init__(host, port, **kwargs)

    def _create_socket(self, timeout):
        sock = socks.create_connection(
            (self.host, self.port),
            proxy_type=socks.SOCKS5,
            proxy_addr=self._proxy_addr,
            proxy_port=self._proxy_port,
            proxy_rdns=self._rdns,
        )
        if timeout is not None:
            sock.settimeout(timeout)
        return self.ssl_context.wrap_socket(sock, server_hostname=self.host)


def connect(cfg: Config) -> imaplib.IMAP4_SSL:
    log.info("Connecting to %s:%s as %s", cfg.imap_host, cfg.imap_port, cfg.imap_user)

    proxy_url = os.environ.get("ALL_PROXY") or os.environ.get("all_proxy")
    if proxy_url:
        parsed = urlparse(proxy_url)
        if parsed.scheme in ("socks5", "socks5h"):
            rdns = parsed.scheme == "socks5h"
            log.info("Using SOCKS5 proxy %s:%s", parsed.hostname, parsed.port)
            conn = _ProxiedIMAP4SSL(
                cfg.imap_host, cfg.imap_port,
                proxy_addr=parsed.hostname,
                proxy_port=parsed.port or 1080,
                rdns=rdns,
            )
        else:
            conn = imaplib.IMAP4_SSL(cfg.imap_host, cfg.imap_port)
    else:
        conn = imaplib.IMAP4_SSL(cfg.imap_host, cfg.imap_port)

    conn.login(cfg.imap_user, cfg.imap_pass)
    conn.select(cfg.imap_mailbox)
    return conn


def fetch_unread_ids(conn: imaplib.IMAP4_SSL) -> list[bytes]:
    status, data = conn.search(None, "UNSEEN")
    if status != "OK":
        raise RuntimeError(f"SEARCH failed: {status}")
    ids = data[0].split()
    log.info("Found %d unread message(s)", len(ids))
    return ids


def fetch_message(conn: imaplib.IMAP4_SSL, msg_id: bytes) -> Message:
    status, data = conn.fetch(msg_id, "(BODY.PEEK[])")
    if status != "OK":
        raise RuntimeError(f"FETCH failed for id {msg_id}: {status}")
    raw = data[0][1]
    return email.message_from_bytes(raw)


def mark_as_read(conn: imaplib.IMAP4_SSL, msg_id: bytes) -> None:
    conn.store(msg_id, "+FLAGS", "\\Seen")
    log.info("Marked message %s as read", msg_id.decode())


# ---------------------------------------------------------------------------
# Email parsing
# ---------------------------------------------------------------------------

def extract_text(msg: Message) -> str:
    """Return the plain-text body of a message (best-effort)."""
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and not part.get("Content-Disposition"):
                payload = part.get_payload(decode=True)
                if payload:
                    return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            return payload.decode(msg.get_content_charset() or "utf-8", errors="replace")
    return ""


def extract_ics_attachment(msg: Message) -> bytes | None:
    """Return the raw ICS data if the message contains a .ics attachment, else None."""
    for part in msg.walk():
        content_type = part.get_content_type()
        filename = part.get_filename() or ""
        if content_type == "text/calendar" or filename.lower().endswith(".ics"):
            payload = part.get_payload(decode=True)
            if payload:
                return payload
    return None


# ---------------------------------------------------------------------------
# CalDAV helpers
# ---------------------------------------------------------------------------

def _caldav_calendar(cfg: Config) -> caldav.Calendar:
    """Connect to CalDAV and return the target calendar."""
    if not cfg.caldav_url or not cfg.caldav_user or not cfg.caldav_pass:
        raise RuntimeError(
            "CALDAV_URL, CALDAV_USER, and CALDAV_PASS must be set to handle ICS attachments"
        )
    client = caldav.DAVClient(
        url=cfg.caldav_url,
        username=cfg.caldav_user,
        password=cfg.caldav_pass,
    )
    principal = client.principal()
    calendars = principal.calendars()
    if not calendars:
        raise RuntimeError("No calendars found on CalDAV server")

    if cfg.caldav_calendar:
        matches = [c for c in calendars if c.name == cfg.caldav_calendar]
        if not matches:
            available = [c.name for c in calendars]
            raise RuntimeError(
                f"Calendar {cfg.caldav_calendar!r} not found; available: {available}"
            )
        return matches[0]

    return calendars[0]


def _vevent_to_ics(vevent, cal: Calendar) -> str:
    """Wrap a single VEVENT component in a VCALENDAR shell, preserving VTIMEZONE."""
    wrapper = Calendar()
    for key, value in cal.items():
        wrapper[key] = value
    for component in cal.walk():
        if component.name == "VTIMEZONE":
            wrapper.add_component(component)
    wrapper.add_component(vevent)
    return wrapper.to_ical().decode()


def _add_caldav_event(cfg: Config, summary: str,
                      start: str, start_timezone: str,
                      end: str, end_timezone: str,
                      location: str = "", description: str = "") -> None:
    """Build a VCALENDAR from structured fields and add it to CalDAV.

    *start* and *end* are naive local-time strings (no offset).
    *start_timezone* / *end_timezone* are IANA names (e.g. 'Europe/Berlin').
    The times are stored as-is in their respective timezones — no conversion.
    """
    cal = Calendar()
    cal.add("prodid", "-//calendar-sync//EN")
    cal.add("version", "2.0")

    vevent = Event()
    vevent.add("uid", str(uuid.uuid4()))
    vevent.add("dtstamp", datetime.now(tz=timezone.utc))
    vevent.add("summary", summary)
    vevent.add("dtstart", datetime.fromisoformat(start).replace(tzinfo=ZoneInfo(start_timezone)))
    vevent.add("dtend", datetime.fromisoformat(end).replace(tzinfo=ZoneInfo(end_timezone)))
    if location:
        vevent.add("location", location)
    if description:
        vevent.add("description", description)

    cal.add_component(vevent)
    calendar = _caldav_calendar(cfg)
    calendar.add_event(cal.to_ical().decode())
    log.info("Created calendar event: summary=%r start=%s [%s]", summary, start, start_timezone)


def ensure_caldav_event(cfg: Config, ics_data: bytes) -> None:
    """Ensure every VEVENT in *ics_data* exists on the CalDAV server as its own object."""
    cal = Calendar.from_ical(ics_data)
    vevents = [c for c in cal.walk() if c.name == "VEVENT"]

    if not vevents:
        raise ValueError("ICS data contains no VEVENT")

    calendar = _caldav_calendar(cfg)

    for vevent in vevents:
        uid = str(vevent.get("UID", ""))
        summary = str(vevent.get("SUMMARY", ""))
        if not uid:
            log.warning("Skipping VEVENT with no UID (summary=%r)", summary)
            continue
        try:
            calendar.event_by_uid(uid)
            log.info("Event already present on CalDAV server: uid=%s summary=%r", uid, summary)
        except caldav_error.NotFoundError:
            calendar.add_event(_vevent_to_ics(vevent, cal))
            log.info("Added event to CalDAV server: uid=%s summary=%r", uid, summary)


# ---------------------------------------------------------------------------
# Mode handlers
# Each handler receives (cfg, openai_client, msg) and returns True if it
# handled the message (stopping the pipeline) or False to pass it on.
# ---------------------------------------------------------------------------

Handler = Callable[[Config, OpenAI, Message], bool]


def handle_ics(cfg: Config, _client: OpenAI, msg: Message) -> bool:
    """Sync a .ics attachment to the CalDAV server."""
    ics_data = extract_ics_attachment(msg)
    if ics_data is None:
        return False
    ensure_caldav_event(cfg, ics_data)
    return True


_CREATE_EVENT_TOOL = {
    "type": "function",
    "function": {
        "name": "create_calendar_event",
        "description": (
            "Create a calendar event from information found in the email. "
            "Call this when the email describes a specific schedulable event such as "
            "a flight, hotel booking, appointment, meeting, or reservation."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string",
                    "description": "Short title for the event (e.g. 'Flight LH123 FRA→JFK')",
                },
                "start": {
                    "type": "string",
                    "description": (
                        "Start date/time exactly as written in the email, "
                        "in ISO 8601 local time with NO timezone offset "
                        "(e.g. '2026-05-01T14:30:00'). Never convert the time."
                    ),
                },
                "start_timezone": {
                    "type": "string",
                    "description": (
                        "IANA timezone name for the start time "
                        "(e.g. 'Europe/Berlin', 'Asia/Yerevan'). "
                        "For flights use the departure city's timezone. "
                        "Use the home timezone when the email gives no location."
                    ),
                },
                "end": {
                    "type": "string",
                    "description": (
                        "End date/time exactly as written in the email, "
                        "in ISO 8601 local time with NO timezone offset. "
                        "Never convert the time."
                    ),
                },
                "end_timezone": {
                    "type": "string",
                    "description": (
                        "IANA timezone name for the end time. "
                        "For flights use the arrival city's timezone, "
                        "which will differ from start_timezone. "
                        "For non-travel events use the same value as start_timezone."
                    ),
                },
                "location": {
                    "type": "string",
                    "description": "Location of the event (address, airport, venue, etc.)",
                },
                "description": {
                    "type": "string",
                    "description": "Additional details from the email (confirmation number, notes, etc.)",
                },
            },
            "required": ["summary", "start", "start_timezone", "end", "end_timezone"],
        },
    },
}


def handle_text_event(cfg: Config, client: OpenAI, msg: Message) -> bool:
    """Extract calendar events from a plain-text email using LLM tool calling.

    Runs a multi-turn tool-call loop so the model can create every event
    mentioned in the email (not just the first one).  Returns False only when
    the model makes no tool calls at all, so the fallback handler can run.
    """
    subject = msg.get("Subject", "(no subject)")
    sender = msg.get("From", "(unknown sender)")
    body = extract_text(msg)

    messages = [
        {
            "role": "system",
            "content": (
                "You are an assistant that creates calendar events from emails. "
                "If the email describes one or more specific schedulable events (flights, hotel "
                "bookings, appointments, meetings, reservations, etc.) call "
                "create_calendar_event for EACH one. "
                f"The user's home timezone is {cfg.home_timezone!r} — use it whenever "
                "the email gives no location or timezone hint. "
                "IMPORTANT: copy times EXACTLY as they appear in the email. "
                "NEVER convert or adjust times between timezones — that is handled "
                "separately. Always use IANA timezone names (e.g. 'Europe/Berlin'), "
                "never numeric offsets. "
                "For flights: start_timezone is the departure city's timezone, "
                "end_timezone is the arrival city's timezone. "
                "For hotel bookings: if check-in or check-out is given as a time range "
                "(e.g. 'check-in from 14:00', 'check-out by 12:00', 'check-in 14:00–20:00'), "
                "use the EARLIEST possible check-in time and the LATEST possible check-out time. "
                "If the email does not describe any specific schedulable event, do not call the tool."
            ),
        },
        {
            "role": "user",
            "content": f"From: {sender}\nSubject: {subject}\n\n{body.strip()}",
        },
    ]

    any_created = False

    while True:
        response = client.chat.completions.create(
            model=cfg.openai_model,
            messages=messages,
            tools=[_CREATE_EVENT_TOOL],
            tool_choice="auto",
        )

        choice = response.choices[0]
        if choice.finish_reason != "tool_calls" or not choice.message.tool_calls:
            break

        # Append assistant message with tool calls so the conversation stays valid.
        messages.append(choice.message)

        for tool_call in choice.message.tool_calls:
            if tool_call.function.name == "create_calendar_event":
                args = json.loads(tool_call.function.arguments)
                _add_caldav_event(
                    cfg,
                    summary=args["summary"],
                    start=args["start"],
                    start_timezone=args.get("start_timezone") or cfg.home_timezone,
                    end=args["end"],
                    end_timezone=args.get("end_timezone") or cfg.home_timezone,
                    location=args.get("location", ""),
                    description=args.get("description", ""),
                )
                any_created = True

            # Return a tool result so the model can continue.
            messages.append({
                "role": "tool",
                "tool_call_id": tool_call.id,
                "content": "ok",
            })

    return any_created


def handle_llm_fallback(cfg: Config, client: OpenAI, msg: Message) -> bool:
    """Generic fallback: send the email to the LLM for summarisation/classification."""
    subject = msg.get("Subject", "(no subject)")
    sender = msg.get("From", "(unknown sender)")
    body = extract_text(msg)

    prompt = (
        f"You are an email assistant.\n\n"
        f"From: {sender}\n"
        f"Subject: {subject}\n\n"
        f"{body.strip()}"
    )

    response = client.chat.completions.create(
        model=cfg.openai_model,
        messages=[
            {"role": "system", "content": "Process the following email and summarise what action, if any, is required."},
            {"role": "user", "content": prompt},
        ],
    )

    result = response.choices[0].message.content
    log.info("LLM response: %s", result[:120])
    return True


HANDLERS: list[Handler] = [
    handle_ics,
    handle_text_event,
    handle_llm_fallback,
]


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def run(cfg: Config | None = None) -> None:
    if cfg is None:
        cfg = Config.from_env()

    client = OpenAI(api_key=cfg.openai_api_key, base_url=cfg.openai_base_url)
    conn = connect(cfg)

    try:
        msg_ids = fetch_unread_ids(conn)

        for msg_id in msg_ids:
            msg = fetch_message(conn, msg_id)
            subject = msg.get("Subject", "(no subject)")
            sender = msg.get("From", "(unknown sender)")
            log.info("Processing: [%s] from %s", subject, sender)

            handled = False
            for handler in HANDLERS:
                try:
                    if handler(cfg, client, msg):
                        handled = True
                        break
                except Exception:
                    log.exception(
                        "Handler %s failed for message %s — skipping, will stay unread",
                        handler.__name__,
                        msg_id.decode(),
                    )
                    break

            if handled:
                mark_as_read(conn, msg_id)

    finally:
        conn.close()
        conn.logout()
        log.info("Disconnected")


if __name__ == "__main__":
    run()
