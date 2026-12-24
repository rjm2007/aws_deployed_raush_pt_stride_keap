# Hub feed (CRM_Pipeline and CRM_Tasks)

The sheet-worker writes two tabs in the client's own Google Sheet, "the Hub" (Kevin's request, December 2026).
Code: `src/rpt_agent/services/hub_feed.py`. Off by default, no migration, works in both `SHEET_SYNC_MODE`s and
with `SHEET_SYNC_ENABLED=false`.

## Connect the client's sheet

1. The client shares the Hub spreadsheet with our service account as **Editor**: the `client_email` in the key
   file the lead Sheet already uses (`GOOGLE_SHEET_CREDENTIALS_FILE`).
2. In `.env`: `HUB_FEED_ENABLED=true` and `HUB_SHEET_ID=` the part of its URL between `/d/` and `/edit`. Links use
   `DASHBOARD_PUBLIC_URL`. Optional: `HUB_FEED_MINUTES` (30), `HUB_NO_ANSWER_DAYS` (30).
3. Recreate the sheet-worker. A bad setting stops it at start with the reason, like its other settings.
4. The log shows `hub_feed_run` with both tabs `written`. The tabs need not exist: missing ones are created.

| Log event | Meaning |
| --- | --- |
| `hub_feed_failed`, `http_status` 403 / 404 | Not shared with the service account / wrong `HUB_SHEET_ID`. Retried every 5 minutes. |
| `hub_feed_failed`, other | Google or the database failed. Rows stay as they were; retried every 5 minutes. |
| `hub_feed_refused` | That tab's header is not ours (the log names the first wrong cell). Nothing is written to it; the other tab goes on. Checked again each run. |

## What the numbers mean

- **CRM_Pipeline**: one row per Date + Office, clinic time, round the clock. Same numbers as the Analytics page:
  the pipeline **as it is now** and **running totals**. Only "Leads Created Today" is that day's. So a day's
  texts are that day's total minus the day before's; never add the rows of several days.
- Today's rows are updated in place; earlier days are never touched. A blank median means nothing to measure.
  Leads with no office are under "No location".
- **CRM_Tasks**: rewritten whole each run, oldest first. Stage "Needs Attention", or "Closed" with "No answer
  after all calls and texts" for `HUB_NO_ANSWER_DAYS` after the last step. Not listed as no answer: do not
  contact, blocked or call-opted-out numbers, wrong numbers, declined, handled by the front desk, and a lead
  whose phone has a newer or live lead or was booked since.
- "(do not call)" after a reason: staff must settle the card, but the patient asked not to be called.
- Due: the first day the office's front desk is open after the lead was flagged / ended. Attempts: calls placed
  plus texts sent (Elliot's and staff texts too). Best Time to Reach: the callback asked for, else the hour (8 AM
  to 8 PM) the patient last answered, texted or asked for, else blank.
- Referring Provider: Stride's, for the lead's case, else the name part of "Referred by". Leads from the Sheet
  have neither until Stride links them, so it is often blank.
- Notes typed beside CRM_Tasks do not move with the rows. Don't sort or insert columns inside ours.

## Check it locally

Real worker and real gspread, a local fake Sheets server, a throwaway Postgres; nothing leaves the machine.

```bash
docker run -d --name hub-check -e POSTGRES_PASSWORD=local -p 127.0.0.1:55999:5432 postgres:17
export SUPABASE_DB_URL=postgresql://postgres:local@127.0.0.1:55999/postgres PROVIDER_MODE=mock APP_ENV=development
~/.local/bin/uv run --frozen rpt migrate
docker exec -i hub-check psql -U postgres < supabase/dev/hub_feed_seed.sql
~/.local/bin/uv run --frozen python tests/fake_hub_sheet.py     # prints both tabs
TEST_DATABASE_URL=$SUPABASE_DB_URL ~/.local/bin/uv run --frozen python -m pytest -q tests/test_hub_feed.py tests/test_hub_feed_integration.py
docker rm -f hub-check
```
