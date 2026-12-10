# scripts — developer and ops utilities

| File | Purpose |
| --- | --- |
| `dev.sh` | Local stack: `setup`, `migrate`, `verify`, `seed`, `start` (Docker Compose + mocks), `test`, `demo`. |
| `wait_for_services.py` | Polls local API/mock health after `dev.sh start`. |
| `sync_vapi.py` | Idempotently pushes `config/vapi_tools.json` and the assistant prompt to the configured Vapi assistant. Changes the live assistant; confirm before running against production. |
| `fake_stride.py` | Local stand-in for Stride: `server` (SFTP on 127.0.0.1:2222, user `stride`, files to `local/stride/incoming`), `feed` (full load then a delta every `--every` seconds, synthetic data with every edge case), `seed-leads` (synthetic Sheet leads, local DB only). Run with `uv run --with asyncssh`. |
| `keap_check.py` | Read-only: what we planned for a person in Keap and what the Keap contact really holds (`--patient`, `--status`). |
| `test_booking_call.py` | One real test call with the booking assistant (creates and deletes a test lead). |
| `voice_tests/` | Booking agent tests: `cases.py` (25 scenarios + checks; 2026-10-21 added callback hours, link + a person, pelvic, next week), `bench_booking.py` (chat benchmark with a simulated patient, compares models, no phone calls; bookings hit the Stride demo), `call_booking.py` (real calls to your phone, same cases + timing). Results in `voice_tests/results/` (git-ignored). 2026-12-10: cases V1-V5 (therapist variety, gender search, bye before booking); `bench_booking.py --assistant <id> --tools-host <host> --repeat N` runs against another assistant's tools (refuses if a tool points elsewhere) and records Vapi cost and tokens per run. Against production: copy `scripts/voice_tests` + `config` into the api container and run there (booking is off, so nothing reaches Stride). |
| `check_hangup_rule.py` | Owner's pre-deploy check of the hang-up booking rule (2026-10-27): starts its own Postgres on 127.0.0.1 (pgserver binaries, re-runs itself with `uv --with pgserver` if needed), applies the migrations to a fresh database, fake Stride, network blocked except 127.0.0.1; plays 20 cases through `process_vapi_end_report` with real-shaped reports and prints PASS / FAIL per case. Exit 0 only if all pass. |
| `sheet_load_test.py` | Direct Sheet sync under load: N pasted Start rows through the real code, an in-memory Sheet and a LOCAL Postgres (refuses any other DB); checks exactly-once and reports timings. No provider is called. |
| `generate_test_usage_report.py` | Builds the client test-usage cost report (`usage_report.py`). |
| `db_backup.sh`, `db_restore.sh`, `db_row_counts.sh` | Demo EC2 own Postgres (`db` container): nightly `pg_dump` → S3 (SSE-KMS), restore a dump or S3 copy into an empty database (one transaction, refuses a non-empty target), exact per-table row counts + sequence positions for diffing (also of a source URL, e.g. Supabase). Steps in `../../DB-Move-Runbook.md`. |
| `make-demo-env.sh` | Runs on the demo EC2: builds `.env` from `~/old-demo.env` (old host → `demo.aibolt.ai`, Keap redirect, Sheet/Stride/Keap sync off for a safe start). Prints names only, never values. |
