# Hub feed (CRM_Pipeline and CRM_Tasks)

The sheet-worker writes two tabs in the client's own Google Sheet, "the Hub" (Kevin's request, December 2026).
Code: `src/rpt_agent/services/hub_feed.py`. Off by default, no migration, works in both `SHEET_SYNC_MODE`s and
with `SHEET_SYNC_ENABLED=false`.

## Connect the client's sheet

1. The client shares the Hub spreadsheet with our service account as **Editor**: the `client_email` in the key
   file the lead Sheet already uses (`GOOGLE_SHEET_CREDENTIALS_FILE`).
2. In `.env`: `HUB_FEED_ENABLED=true` and `HUB_SHEET_ID=` the part of its URL between `/d/` and `/edit`. Links use
   `DASHBOARD_PUBLIC_URL`. Optional: `HUB_FEED_MINUTES` (30), `HUB_NO_ANSWER_DAYS` (30).
3. Recreate the sheet-worker. A bad or missing setting only keeps the feed off; everything else runs.
4. The log shows `hub_feed_run` with both tabs `written`. The tabs need not exist: missing ones are created.

| Log event | Meaning |
| --- | --- |
| `hub_feed_not_configured` | Names each setting to fix. Logged once; looked at again every 5 minutes (a changed `.env` needs a recreate, a new key file does not). |
| `hub_feed_failed`, `http_status` 403 / 404 | Not shared with the service account / wrong `HUB_SHEET_ID`. Retried every 5 minutes. |
| `hub_feed_failed`, other | Google or the database failed. Rows stay as they were; retried every 5 minutes. |
| `hub_feed_refused` | That tab's header is not ours (the log names the first wrong cell). Nothing is written to it; the other tab goes on. Checked again each run. |

## What the numbers mean

- **CRM_Pipeline**: one row per Date + Office, clinic time, round the clock. Same numbers as the Analytics page:
  the pipeline **as it is now** and **running totals**. Only "Leads Created Today" is that day's. So a day's
  texts are that day's total minus the day before's; never add the rows of several days.
- Today's rows are updated in place. Of earlier days only one cell ever changes: yesterday's "Leads Created
  Today", for leads created after that day's last run. A blank median means nothing to measure.
- Office is the clinic's own name, matched like the rest of the system ("dana point office" is Dana Point).
  A blank Location is "No location", anything else "Other office" (the typed words never go out). When several
  spellings land in one row the counts are added and the medians left blank. The rows add up to All.
- **CRM_Tasks**: rewritten whole each run, oldest first. Stage "Needs Attention", or "Closed" with "No answer
  after all calls and texts" ("No booking after ..." when the patient did answer, text or ask for a call) for
  `HUB_NO_ANSWER_DAYS` after the last step. These closed leads are left out: do not contact or call opt-out on
  any lead with that phone, blocked numbers, wrong numbers, declined, handled by the front desk, and a lead
  whose phone has a newer or live lead or was booked since.
- "(do not call)" after a reason: staff must settle the card, but the patient asked not to be called.
- Due: the first day the office's front desk is open after the lead was flagged / ended. Attempts: calls placed
  plus texts sent (Elliot's and staff texts too). Best Time to Reach: the callback asked for, else the hour (8 AM
  to 8 PM) the patient last answered, texted or asked for, else blank.
- Referring Provider: the one on the lead's Stride case (`stride_cases.referring_provider_name`, only with a
  provider id). Blank until Stride links the lead, so usually blank. "Referred by" is free text and never sent.
- Test leads are included, as on the Analytics page.

## Known limits

- Notes typed beside CRM_Tasks do not move with the rows. Don't insert columns inside ours.
- A Date cell retyped as plain text is not recognised: that day and office gets a second row.
- Sorting or deleting rows in the moment between our read and our write can put a row's numbers on another row.
- Each Google request has a time limit (5 s to connect, 20 s without data), but a reply that trickles in
  slowly has no overall limit and would hold up the lead Sheet sync meanwhile.
- Referring Provider is Stride's own provider name. Text somebody typed into that name in Stride goes out as it is.
- One misspelt Location ("dana point") counts for the right clinic but leaves that clinic's two medians blank
  until it is corrected: a median of two groups cannot be worked out from their medians.
- "Leads Created Today" misses a lead created after the day's last run when it is the day's first with no
  location or an unknown one. Renaming or deactivating a clinic can count its leads twice in yesterday's cell.
- Do not contact counts per phone: relatives who share one are treated as one person.
- A booked lead with an open review card is not in CRM_Tasks. A review from before review codes shows "Needs review".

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
