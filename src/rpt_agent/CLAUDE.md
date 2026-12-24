# src/rpt_agent — application package

Top-level modules. HTTP lives in `routes/`, business workflows in `services/`, the staff assistant in `agent/`.

| Module | Purpose |
| --- | --- |
| `api.py` | FastAPI app: trace middleware, registers every router. Add new routers here. |
| `config.py` | `Settings` (pydantic-settings, reads `.env`) and `get_settings()`. Per-provider `*_MODE` real/mock, readiness validation. New env vars go here and in `.env.example`. |
| `db.py` | Psycopg connection pool and `transaction()` context manager (dict rows). Use it for all SQL. |
| `worker.py` | Cadence worker. `materialize_cadence()` builds a lead's schedule; `CLAIM_SQL` decides what is due (business hours, daily caps, opt-outs, suppression, TEST_MODE; its rules are `ELIGIBLE_SQL`, also used by `next_due_soon()`, which makes a restart wait while a step is due, 2026-10-26); `skip_steps_held_by_texting()` runs first in the claim's transaction: while Elliot answers a lead, steps due within `CADENCE_HOLD_AFTER_TEXT_HOURS` (TEST_MODE test leads: `_TEST_MINUTES`) of the patient's last text are skipped, never sent later (Emma, 2026-11-13); `dispatch_job()` calls Vapi/Twilio (call variables include `front_desk_open` yes/no, `services/front_desk.py`, and `clinic_directory` / `clinic_services` / `clinic_therapists` from `services/clinic_directory.py`, read once per practice per tick); `run_tick()` runs claim → dispatch → sweepers; advisory lock keeps a single dispatcher, checked before every tick via `locked_loop.run_locked_loop` (database outage: waits 5-60 s and re-takes the lock in-process, no crash loop; another worker holding it still exits; also used by keap-worker and sms-agent-worker, 2026-12-01). |
| `stride_import_worker.py` | Stride SFTP importer: picks finished CSVs from the inbox (oldest first), one transaction per file via `services/stride_import.py`, moves files to archive/error, then `reconcile_leads`. Only `<type>_<stamp>.csv` plain files (no symlinks / hard links); database outages and stops never count as attempts (2026-12-01). Breaker fixes (2026-12-01): a loaded file stays in the inbox until unchanged for `LOADED_SETTLE_SECONDS` (in memory, `_loaded`) and loads again if it changed; one file at fault (`is_file_fault`) is parked in error and the tick goes on (`_park_crashed`) only after crashing on 2 ticks (`_crashes`), at most one per tick; setup or database faults stop the tick; names saved via `_safe_name`; age from max(mtime, ctime). |
| `booking_worker.py` | `rpt-booking-worker` loop: expire slot holds, refresh the slot cache from Stride every `BOOKING_SYNC_SECONDS`, heartbeat; every 30 s the unclear-booking check (`services/booking_check.py`). |
| `sms_agent_worker.py` | `rpt-sms-agent-worker` loop (demo, 2026-11-02, `docs/SMS_AGENT.md`): heartbeat, advisory lock (one instance), claims due `sms_agent_jobs`, locks the lead, `sms_inbound.should_reply`, runs `services/sms_agent.reply_live`, sends each text (sender `ai`), checks opt-out / staff again just before sending (Elliot's own opt-out reply still goes out), Needs Review on an agent failure or the daily cap. |
| `sheet_sync_worker.py` | Claims `integration_outbox` Sheet events. n8n mode: signs and POSTs snapshots to the n8n webhook. Direct mode (`run_direct_tick`): one Sheet read per poll, commands/recovery/profile sync via `services/sheet_direct.py`, snapshots written into the lead's row, heartbeat in `service_heartbeats`. Both modes then tick `services/hub_feed.py`, on its own, so neither can stop the other. |
| `access_rules.py` | Access rule of every dashboard route (service / signed in / offices / everything / admin). A route without one is refused. |
| `security.py` | Auth for every inbound caller: dashboard token + staff id, loaded from the database per request (`DashboardActor`), n8n HMAC, Vapi secret/HMAC, Twilio signature; signed slot tokens and Keap handoff signing. |
| `vapi_contract.py` | Parses Vapi tool-call payloads and end-of-call reports; maps Vapi ended reasons to call outcomes; builds tool responses. |
| `providers.py` | `ProviderClients` facade bundling the Vapi/Twilio/Stride/Keap services. |
| `observability.py` | JSON logging, PHI/secret redaction, `WorkflowTrace` (trace IDs across API, worker, providers). |
| `locked_loop.py` | Shared single-instance loop: hold a session advisory lock, check it before each tick, wait with backoff and re-lock after a database outage. |
| `cli.py` | `rpt` command: migrate, verify, seed, demo, test-lead, staff-add, staff-list, agent. |
| `usage_report.py` | Test-provider cost ledger refresh and client usage report. |
| `mock_server.py` | Deterministic Stride/Twilio/Keap/Vapi mocks (Compose `mock` profile, tests only). |
| `parsing.py`, `retry.py`, `sftp_fixtures.py`, `api_schemas.py` | Small helpers: flexible dates, retry delays, CSV fixtures, OpenAPI-only request models. |

## Notes

- `worker.py` and `CLAIM_SQL` are safety-critical: a wrong condition calls real patients. Change with tests
  in `tests/test_worker.py` and read the surrounding comments first.
- Exactly one cadence worker may run (rate governors are per process; migration 025 enforces the claim
  protocol).
- `get_settings()` is cached (`@cache`); restart processes after `.env` changes.
- The practice DB row (`practice_settings`) overrides some `.env` values, e.g. `vapi_phone_number_id`.
