PPE Safety Dashboard — Telegram alerts (December 2026)
=======================================================

WHAT THIS ADDS
- Opt-in Telegram messages for NEW CLEAR PPE violation incidents.
- Handles INSERT of a flagged incident and the first transition from
  an unclear incident into a clearly flagged incident.
- The shared SQLite trigger also observes live-camera incidents IF live_frames.py
  saves them to the same 'incidents' table (not separately verified here).
- One message per incident, even if subsequent frames are grouped into it.
- Built-in SQLite delivery outbox, retry up to 5 attempts, and nonblocking worker.
- Text only by default; evidence photo upload is opt-in.
- Existing in-app notifications, incident history, PDF reports, and front-end
  components remain unchanged.

FILES IN THIS PACKAGE
  main.py               Your uploaded main.py + 8 lines for the new notifier.
  telegram_notifier.py  New file for Telegram delivery and database trigger.
  .env.telegram.example Add its settings to your EXISTING backend/.env.

INSTALLATION
1. Stop your running FastAPI backend.
2. Locate the folder containing the existing main.py and storage.py.
3. Back up your original main.py as main_before_telegram.py.
4. Copy this package's main.py and telegram_notifier.py to that SAME folder.
   Do NOT replace storage.py; there are no changes to it.
5. Open the EXISTING backend/.env, and add the four TELEGRAM_* settings from
   .env.telegram.example. Replace token and chat ID placeholders.
6. Ensure .env is in .gitignore and DO NOT upload/share the token.
7. Restart FastAPI using your previous backend start command.
8. Analyse an image that clearly triggers helmet/vest/boots='yes'.
   A Telegram message should arrive for the new incident within seconds.
   The alert is an AI observation awaiting human verification.
9. Check your backend terminal logs for "Telegram incident notifications enabled".
   Failure/retry information is also logged, without exposing the bot token.

OPTIONAL PHOTO ALERTS
Set TELEGRAM_INCLUDE_EVIDENCE=true and restart the backend. The saved original
evidence photo is then uploaded to your Telegram chat, where accessible.
Only enable this when permitted to share workplace photos externally.

DISABLING
Set TELEGRAM_ENABLED=false and restart the backend. The database trigger
is removed and no new alerts are queued.

IMPORTANT NOTES
- The bot token visible in your earlier screenshot should be revoked using
  BotFather and replaced with a new token.
- Existing incidents do not trigger messages on first installation.
- Only clear violation flags ('yes') produce Telegram alerts; 'unclear'
  results alone do not.
- Separate manually uploaded images each create new incidents in your
  existing storage.py and can each produce one Telegram alert.
- Video/live grouping rules remain in your original backend code.
- When a clear violation first appears within an 'unclear' incident,
  Telegram sends the first alert then, and not again for that incident.
- Failed Telegram requests do NOT fail the PPE analysis. The outbox retries.
- Very rarely, a crash during the Telegram send itself could cause a
  duplicate alert after restart; Telegram has no atomic deduplication
  guarantee with SQLite.
- This project is a local prototype with no public API authentication:
  keep FastAPI inaccessible from the public Internet.
- live_frames.py wasn't provided. To confirm the exact live-camera path
  and session/episode behavior, provide it for a separate code audit.

TECHNICAL DETAILS
- Requires httpx (already used by original main.py).
- Stores delivery status in sqlite 'telegram_alert_outbox'; does not change
  incident or human review tables.
- Uses a background daemon thread (FastAPI startup/shutdown hooks) and
  SQLite triggers to queue new incidents transactionally.
