# PPE Telegram delivery reliability update

This update replaces the existing `telegram_notifier.py` and appends a single
read-only diagnostic route to `main.py`. It keeps the same bot credentials,
`telegram_alert_outbox` SQLite table, incident triggers, evidence photos,
episode grouping and five-attempt retry limit.

## Install (Windows PowerShell)

1. **Stop the FastAPI backend** with Ctrl+C.
2. Extract the ZIP to a separate folder, such as
   `Downloads\PPE_Telegram_Reliability_Update`. Do not extract directly
   over the files in `backend`.
3. Open VS Code's terminal and `cd` to your PPE project root, or `backend`.
4. Run the installer using the path where you extracted it:

   `py "$env:USERPROFILE\Downloads\PPE_Telegram_Reliability_Update\install_telegram_reliability.py"`

   The installer locates your backend, validates that `main.py` contains
   `TELEGRAM_NOTIFIER`, backs up both Python files, then installs the update.
5. Restart the backend from its folder:

   `py -m uvicorn main:app --port 8000`

6. Open the read-only local status endpoint:

   `http://127.0.0.1:8000/api/telegram/deliveries`

It will show counts and recent incident IDs, attempts, statuses, message IDs,
delivery methods, last errors, and next retry dates (when applicable). No bot
token or chat ID is returned.

## Status meanings

- `pending`: queued or waiting for another retry
- `sending`: being sent now
- `sent`: Telegram API returned `ok: true`; **not proof that someone read it**
- `failed`: Telegram explicitly rejected it, or all five safe retries failed
- `uncertain`: timeout, ambiguous network failure, or interrupted send; **not
  retried automatically** to avoid duplicate alerts; check Telegram manually
- `skipped`: incident was closed before the pending alert was sent

Telegram does not provide an idempotency key for `sendMessage` or `sendPhoto`,
so no implementation can guarantee exactly-once delivery across every crash
and network failure. The update prefers to flag an ambiguous result for review
instead of automatically risking a duplicate.

## Retry logic

- Connection establishment failures are safe to retry.
- HTTP 429 rate limits are retried, observing Telegram's `retry_after`.
- Other explicit 4xx rejections fail and require intervention.
- HTTP 5xx, read/write timeouts and ambiguous failures become `uncertain`.
- Automatic safe retries use exponential delays: 5s, 10s, 20s, 40s, then
  stop after the fifth attempt.

## Validation

Run offline tests from the extracted update folder:

`py -m unittest -v test_telegram_reliability.py`

No real Telegram request is made by these tests.

## Existing database migration

The working notifier ALREADY uses `telegram_alert_outbox`, so this update
adds tracking fields to that existing table. Do not create a second delivery
queue. If you already ran the earlier `telegram_deliveries` table creation,
that unused table can be left in place; no migration of existing incidents is
required and this update will not delete it.

## Security

- Keep `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` in `backend/.env`.
- Do not run multiple Uvicorn workers for this single-process notifier.
- The read-only status endpoint is localhost-only. Protect it with proper
  authentication before enabling administrative access from other devices.
- Keep using human verification for PPE alerts.
