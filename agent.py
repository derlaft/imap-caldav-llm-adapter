"""
Email agent: reads unread emails via IMAP, runs an LLM action on each,
and marks them as read on success.
"""

import imaplib
import email
import os
import logging
from dataclasses import dataclass
from email.message import Message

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
        )


# ---------------------------------------------------------------------------
# IMAP helpers
# ---------------------------------------------------------------------------

def connect(cfg: Config) -> imaplib.IMAP4_SSL:
    log.info("Connecting to %s:%s as %s", cfg.imap_host, cfg.imap_port, cfg.imap_user)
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
    status, data = conn.fetch(msg_id, "(RFC822)")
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


# ---------------------------------------------------------------------------
# LLM action — replace the body of this function with your real logic
# ---------------------------------------------------------------------------

def llm_action(client: OpenAI, cfg: Config, subject: str, sender: str, body: str) -> str:
    """
    Stub: send the email to the LLM and return its response.

    Replace or extend this to do whatever the agent should actually do —
    e.g. summarise, classify, draft a reply, trigger a workflow, etc.
    """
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
    return result


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def run(cfg: Config | None = None) -> None:
    if cfg is None:
        cfg = Config.from_env()

    client = OpenAI(api_key=cfg.openai_api_key)
    conn = connect(cfg)

    try:
        msg_ids = fetch_unread_ids(conn)

        for msg_id in msg_ids:
            msg = fetch_message(conn, msg_id)
            subject = msg.get("Subject", "(no subject)")
            sender = msg.get("From", "(unknown sender)")
            body = extract_text(msg)

            log.info("Processing: [%s] from %s", subject, sender)

            try:
                llm_action(client, cfg, subject, sender, body)
            except Exception:
                log.exception("LLM action failed for message %s — skipping, will stay unread", msg_id.decode())
                continue

            mark_as_read(conn, msg_id)

    finally:
        conn.close()
        conn.logout()
        log.info("Disconnected")


if __name__ == "__main__":
    run()
