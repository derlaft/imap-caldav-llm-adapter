# calendar-sync

Polls an IMAP mailbox, extracts calendar events, and syncs them to CalDAV.

## How it works

Handler pipeline (first match wins):

1. **ICS attachment** — pushes each `VEVENT` to CalDAV, skipping duplicates by UID.
2. **Plain-text event** — LLM tool-calling loop; calls `create_calendar_event` for every event described in the email.
3. **Fallback** — sends the email to the LLM for summarisation, logs the result.

## Config (env vars)

| Var | Required | Default |
|-----|----------|---------|
| `IMAP_HOST` | yes | |
| `IMAP_USER` | yes | |
| `IMAP_PASS` | yes | |
| `IMAP_PORT` | no | `993` |
| `IMAP_MAILBOX` | no | `INBOX` |
| `OPENAI_API_KEY` | yes | |
| `OPENAI_MODEL` | no | `gpt-4o-mini` |
| `OPENAI_BASE_URL` | no | OpenAI default |
| `CALDAV_URL` | yes | |
| `CALDAV_USER` | yes | |
| `CALDAV_PASS` | yes | |
| `CALDAV_CALENDAR` | no | first calendar |
| `HOME_TIMEZONE` | no | `Europe/Berlin` |
| `ALL_PROXY` | no | SOCKS5 proxy (`socks5://...`) |

## Usage

```sh
make install
make run
```
