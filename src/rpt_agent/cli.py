from __future__ import annotations

import argparse
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import psycopg
from psycopg.types.json import Jsonb

from .agent.terminal import run_terminal
from .config import get_settings
from .db import transaction
from .observability import WorkflowTrace, configure_logging
from .providers import ProviderClients
from .services import keap_desired, keap_oauth, staff
from .services.delivery import process_pending_integrations
from .sftp_fixtures import load_stride_fixtures
from .worker import format_phone, materialize_cadence, run_tick

ROOT = Path(__file__).resolve().parents[2]
TEST_LEAD_RESET_SQL = ROOT / "supabase" / "dev" / "reset_test_lead_by_name.sql"


def migrate() -> None:
    trace = WorkflowTrace("database_migration", "cli")
    with transaction() as conn:
        conn.execute(
            "create table if not exists public.schema_migrations(version text primary key,applied_at timestamptz not null default now())"
        )
        applied = {row["version"] for row in conn.execute("select version from public.schema_migrations")}
        for path in sorted((ROOT / "supabase" / "migrations").glob("*.sql")):
            if path.name in applied:
                trace.log("migration_skipped", migration=path.name)
                continue
            trace.log("migration_started", migration=path.name)
            conn.execute(path.read_text(encoding="utf-8"))
            conn.execute("insert into public.schema_migrations(version) values(%s)", (path.name,))
            trace.log("migration_completed", migration=path.name)
    trace.complete()


def verify() -> None:
    with transaction() as conn:
        rows = conn.execute("select version,applied_at from public.schema_migrations order by version").fetchall()
    print(json.dumps(rows, indent=2, default=str))


def seed() -> None:
    trace = WorkflowTrace("database_seed", "cli")
    with transaction() as conn:
        conn.execute((ROOT / "supabase" / "seed.sql").read_text(encoding="utf-8"))
    trace.complete()


def demo() -> None:
    settings = get_settings()
    if any(settings.mode(name) != "mock" for name in ("vapi", "twilio", "stride", "keap")):
        raise RuntimeError("rpt demo requires every provider mode to be mock; use `rpt test-lead` for a real Vapi call")
    trace = WorkflowTrace("local_demo", "cli")
    with transaction() as conn:
        practice = conn.execute("select id from practices where slug='rausch-pt'").fetchone()
        if not practice:
            raise RuntimeError("run `rpt seed` first")
        referral = f"demo-{uuid4().hex[:8]}"
        lead = conn.execute(
            "insert into leads(practice_id,source_system,external_referral_id,first_name,last_name,full_name,"
            "phone_e164,email,date_of_birth,timezone,status,cadence_state,is_test,test_run_id) "
            "values(%s,'demo',%s,'Synthetic','Patient','Synthetic Patient','+15555550123',"
            "'synthetic@example.test','1990-01-01','America/Los_Angeles','in_progress','active',true,%s) returning id",
            (practice["id"], referral, str(uuid4())),
        ).fetchone()
        materialize_cadence(conn, str(lead["id"]), practice["id"], datetime.now(UTC).date())
        call_event = conn.execute(
            "select id from outreach_events where lead_id=%s and channel='call' order by day_offset limit 1",
            (lead["id"],),
        ).fetchone()
    providers = ProviderClients()
    call_id = providers.create_vapi_call(trace, {
        "assistantId": "mock-assistant", "phoneNumberId": "mock-phone",
        "customer": {"number": "+15555550123"}, "assistantOverrides": {"variableValues": {
            "lead_id": str(lead["id"]), "outreach_event_id": str(call_event["id"]),
        }},
    })
    with transaction() as conn:
        conn.execute(
            "update outreach_events set status='attempted',executed_at=now(),provider='vapi',provider_ref=%s,"
            "vapi_call_id=%s where id=%s", (call_id, call_id, call_event["id"]),
        )
    base = get_settings().api_base_url.rstrip("/")
    headers = {"Authorization": f"Bearer {get_settings().vapi_webhook_secret}", "X-Trace-ID": trace.trace_id}
    availability_request = {"message": {"type": "tool-calls", "toolCallList": [{
        "id": "demo-availability", "name": "get_available_slots",
        "arguments": {"lead_id": str(lead["id"])},
    }]}}
    response = httpx.post(base + "/api/v1/vapi/tools", json=availability_request, headers=headers, timeout=20)
    response.raise_for_status()
    availability = json.loads(response.json()["results"][0]["result"])
    if not availability["slots"]:
        raise RuntimeError("mock returned no slots")
    booking_request = {"message": {"type": "tool-calls", "toolCallList": [{
        "id": "demo-book", "name": "book_appointment", "arguments": {
            "lead_id": str(lead["id"]), "outreach_event_id": call_event["id"],
            "slot_token": availability["slots"][0]["slot_token"]
        },
    }]}}
    booked = httpx.post(base + "/api/v1/vapi/tools", json=booking_request, headers=headers, timeout=30)
    booked.raise_for_status()
    process_pending_integrations(trace, providers)
    trace.complete(lead_id=str(lead["id"]))
    print(json.dumps({"lead_id": str(lead["id"]), "availability": availability,
                      "booking": json.loads(booked.json()["results"][0]["result"])}, indent=2))


def create_test_lead(args: argparse.Namespace) -> None:
    settings = get_settings()
    if not settings.test_mode:
        raise RuntimeError("set TEST_MODE=true before creating an accelerated synthetic lead")
    phone = format_phone(args.phone)
    if not phone:
        raise ValueError("phone must be a valid E.164 or 10-digit North American number")
    if not args.consent_reference.strip():
        raise ValueError("--consent-reference is required before any test call")
    dob = date.fromisoformat(args.dob)
    test_run_id = uuid4()
    first_name = args.first_name.strip()
    last_name = args.last_name.strip()
    if not first_name or not last_name:
        raise ValueError("first and last name are required")
    with transaction() as conn:
        practice = conn.execute("select id from practices where slug='rausch-pt'").fetchone()
        if not practice:
            raise RuntimeError("run `rpt seed` first")
        active = conn.execute(
            "select oe.id from outreach_events oe join leads l on l.id=oe.lead_id "
            "where l.practice_id=%s and l.is_test is true and l.source_system='synthetic_test' "
            "and lower(btrim(coalesce(l.first_name,'')))=lower(btrim(%s)) "
            "and lower(btrim(coalesce(l.last_name,'')))=lower(btrim(%s)) "
            "and oe.status in ('in_flight','attempted') for update of oe",
            (practice["id"], first_name, last_name),
        ).fetchall()
        if active:
            raise RuntimeError(
                "cannot replace this synthetic lead while a call is in flight or awaiting settlement"
            )
        reset = conn.execute(
            TEST_LEAD_RESET_SQL.read_text(encoding="utf-8"),
            {
                "practice_slug": "rausch-pt",
                "first_name": first_name,
                "last_name": last_name,
            },
        ).fetchone()
        lead = conn.execute(
            "insert into leads(practice_id,source_system,external_referral_id,is_test,test_run_id,"
            "first_name,last_name,full_name,phone_e164,phone_original,date_of_birth,timezone,line_type,"
            "consent_captured_at,consent_source,consent_reference,consent_text_version,status,cadence_state) "
            "values(%s,'synthetic_test',%s,true,%s,%s,%s,%s,%s,%s,%s,'America/Los_Angeles','mobile',"
            "now(),'verbal_recorded',%s,'synthetic-test-v1','new','pending') returning id",
            (
                practice["id"], f"test-{test_run_id}", test_run_id, first_name,
                last_name, f"{first_name} {last_name}",
                phone, args.phone, dob, args.consent_reference.strip(),
            ),
        ).fetchone()
        event_count = materialize_cadence(
            conn, str(lead["id"]), practice["id"], datetime.now(UTC).date()
        )
        schedule = conn.execute(
            "select day_offset,channel,scheduled_for from outreach_events where lead_id=%s "
            "order by scheduled_for",
            (lead["id"],),
        ).fetchall()
    print(json.dumps({
        "lead_id": str(lead["id"]),
        "test_run_id": str(test_run_id),
        "replaced_test_leads": int(reset["deleted_leads"]),
        "event_count": event_count,
        "test_day_minutes": settings.test_cadence_day_minutes,
        "schedule": schedule,
    }, indent=2, default=str))


def booking_sync() -> None:
    """Refresh the voice-agent slot cache once (the booking-worker does this on a loop)."""
    from .booking_worker import run_once

    print(json.dumps(run_once(), indent=2, default=str))


def booking_demo_seed() -> None:
    """DEMO ONLY: load the Stride demo locations, case types and clinicians."""
    with transaction() as conn:
        if not conn.execute("select 1 from practices where slug='rausch-pt'").fetchone():
            raise SystemExit("practice rausch-pt not found; run `rpt seed` first")
        conn.execute((ROOT / "supabase" / "dev" / "booking_demo_seed.sql").read_text(encoding="utf-8"))
        counts = conn.execute(
            "with p as (select id from practices where slug='rausch-pt') select "
            "(select count(*) from booking_locations bl, p where bl.practice_id=p.id) as locations,"
            "(select count(*) from case_types ct, p where ct.practice_id=p.id) as case_types,"
            "(select count(*) from clinicians c, p where c.practice_id=p.id) as clinicians,"
            "(select count(*) from clinician_assignments ca join clinicians c on c.id=ca.clinician_id,"
            " p where c.practice_id=p.id and ca.is_active) as assignments"
        ).fetchone()
    print(json.dumps(counts, indent=2))


class _DryRun(Exception):
    """Raised to roll a dry run back."""


def keap_plan(args) -> None:
    """Compute (and queue) what each person's Keap contact should look like. No Keap calls."""
    slug = get_settings().stride_practice_slug
    printed: list[dict] = []
    counts: dict = {}
    try:
        with transaction() as conn:
            practice = conn.execute("select id from practices where slug=%s", (slug,)).fetchone()
            if practice is None:
                raise SystemExit(f"practice {slug!r} not found")
            counts = keap_desired.plan_changes(
                conn, practice["id"], full=args.full, limit=args.limit
            )
            for row in conn.execute(
                "select desired from keap_sync where practice_id=%s and desired is not null "
                "order by desired_at desc limit 5",
                (practice["id"],),
            ):
                printed.append(keap_desired.mask_desired(row["desired"]))
            if args.dry_run:
                raise _DryRun
    except _DryRun:
        counts["dry_run"] = True
    print(json.dumps({"counts": counts, "sample_masked": printed}, indent=2, default=str))


def _keap_client(practice_id: int):
    from .services.keap_client import KeapClient

    return KeapClient(practice_id, get_settings())


def _practice_id() -> int:
    slug = get_settings().stride_practice_slug
    with transaction() as conn:
        practice = conn.execute("select id from practices where slug=%s", (slug,)).fetchone()
    if practice is None:
        raise SystemExit(f"practice {slug!r} not found")
    return practice["id"]


def keap_discover() -> None:
    """Read-only: list the Keap tags and custom fields so the mapping can be filled in."""
    practice_id = _practice_id()
    client, trace = _keap_client(practice_id), WorkflowTrace("keap_discover", "cli")
    categories = {c["id"]: c.get("name") for c in client.list_tag_categories(trace)}
    tags = client.list_tags(trace)
    fields = client.contact_model(trace).get("custom_fields", [])
    print(json.dumps({
        "account": (keap_oauth.connection_status(practice_id) or {}).get("keap_account"),
        "tags": [
            {"id": t["id"], "name": t["name"],
             "category": categories.get((t.get("category") or {}).get("id"))}
            for t in sorted(tags, key=lambda t: int(t["id"]))
        ],
        "custom_fields": [
            {"id": f["id"], "label": f.get("label"), "type": f.get("field_type")} for f in fields
        ],
    }, indent=2))


def keap_sync_once(args) -> None:
    """Plan and sync one person now (for testing against the sandbox)."""
    from .services.keap_sync import sync_row

    practice_id = _practice_id()
    with transaction() as conn:
        keap_desired.plan_changes(conn, practice_id)
        if args.lead:
            row = conn.execute("select id from keap_sync where lead_id=%s", (args.lead,)).fetchone()
        else:
            row = conn.execute(
                "select id from keap_sync where practice_id=%s and stride_patient_id=%s",
                (practice_id, args.patient),
            ).fetchone()
        if row is None:
            raise SystemExit("no keap_sync row for that person")
        claimed = conn.execute(
            "update keap_sync set status='syncing',attempts=attempts+1 where id=%s and desired is "
            "not null returning *", (row["id"],),
        ).fetchone()
    if claimed is None:
        raise SystemExit("that person has nothing to send (skipped or no details)")
    outcome = sync_row(_keap_client(practice_id), claimed, WorkflowTrace("keap_sync_once", "cli"))
    print(json.dumps({"outcome": outcome}))


def keap_retry_failed() -> None:
    """Retry this practice's failed Keap rows (never another practice's)."""
    with transaction() as conn:
        n = conn.execute(
            "update keap_sync set status='pending',attempts=0,next_attempt_at=now(),last_error=null "
            "where status='failed' and practice_id=(select id from practices where slug=%s)",
            (get_settings().stride_practice_slug,),
        ).rowcount
    print(json.dumps({"reset": n}))


def sheet_check() -> None:
    """Read the Google Sheet and show what the next direct-mode poll would do. Changes nothing."""
    from .services.google_sheet import GoogleSheetBackend, parse_grid
    from .services.sheet_direct import preview

    settings = get_settings()
    backend = GoogleSheetBackend(settings)
    grid = parse_grid(backend.read_values(), settings.google_sheet_header_row)
    print(json.dumps({"tab": settings.google_sheet_tab, **preview(grid, settings.sheet_stuck_seconds)},
                     indent=2))


def sheet_archive(args) -> None:
    """Show (or with --apply, move) the rows the nightly archive would move now."""
    from .services import sheet_direct
    from .services.google_sheet import GoogleSheetBackend, parse_grid

    settings = get_settings()
    backend = GoogleSheetBackend(settings)
    grid = parse_grid(backend.read_values(), settings.google_sheet_header_row)
    days = settings.sheet_archive_days if args.days is None else args.days
    rows = sheet_direct.archive_candidates(grid, days)
    out: dict[str, object] = {"days": days, "rows": [r.number for r in rows]}
    if args.apply:
        out["archived"] = sheet_direct.archive(
            backend, grid, days, settings.google_sheet_archive_tab,
            WorkflowTrace("sheet_archive", "cli"))
    print(json.dumps(out, indent=2))


def sheet_lists(args) -> None:
    """Write the DB-driven Location/Case drop-downs into the Sheet (--dry-run: plan only)."""
    from .services import sheet_lists as lists

    print(json.dumps(lists.run(get_settings(), dry_run=args.dry_run, force=args.force), indent=2))


def _named_ids(names: list[str], rows: list[dict], what: str) -> list[int]:
    known = {row["name"].strip().lower(): row["id"] for row in rows}
    if any(name.strip().lower() not in known for name in names):
        raise SystemExit(f"unknown {what}; the {what}s are: {', '.join(sorted(known))}")
    return [known[name.strip().lower()] for name in names]


def staff_add(args: argparse.Namespace) -> None:
    """Add a team member from the server, or change an existing one: only what an option names, so
    a forgotten option never widens anyone's access. This is how the first admin gets in, and the
    way back when no admin can sign in."""
    if args.all_offices and args.office:
        raise SystemExit("give --all-offices or --office, not both")
    if args.all_services and args.service:
        raise SystemExit("give --all-services or --service, not both")
    try:
        with transaction() as conn:
            message = _staff_add(conn, args)
    except staff.StaffError as error:
        raise SystemExit(error.detail) from None
    except psycopg.Error as error:
        # Postgres repeats the row in its message; this output ends up in terminals and chats.
        raise SystemExit(f"not saved: the database refused it ({type(error).__name__})") from None
    print(message)


def _staff_add(conn, args: argparse.Namespace) -> str:
    email, login_id = staff.clean_email(args.email), staff.clean_login_id(args.login_id)
    if not email and not login_id:
        raise SystemExit("give --login-id (password sign-in), --email (Google sign-in) or both")
    practice = conn.execute("select id from practices where slug='rausch-pt'").fetchone()
    if not practice:
        raise SystemExit("run `rpt seed` first")
    practice_id = practice["id"]
    changes: dict[str, Any] = {}
    if args.name is not None:
        changes["name"] = args.name
    if args.role:
        changes["role"] = {"admin": staff.ADMIN_ROLE, "staff": staff.STAFF_ROLE}[args.role]
    if args.all_offices or args.role == "admin":
        changes |= {"all_offices": True, "office_ids": []}
    if args.office:
        changes |= {"all_offices": False,
                    "office_ids": _named_ids(args.office, staff.offices(conn, practice_id), "office")}
    if args.all_services or args.role == "admin":
        changes |= {"all_services": True, "service_ids": []}
    if args.service:
        changes |= {"all_services": False,
                    "service_ids": _named_ids(args.service, staff.services(conn, practice_id), "service")}
    found = [row for row in staff.people(conn, practice_id)
             if (email and row["email"] == email) or (login_id and row["login_id"] == login_id)]
    if len(found) > 1:
        raise SystemExit("this email and this login ID belong to two different people")
    if found:
        changes |= {key: value for key, value in (("email", email), ("login_id", login_id)) if value}
        if args.activate:
            changes["is_active"] = True
        before, person = staff.change_person(conn, practice_id, found[0]["id"], changes,
                                             actor_staff_id=None, from_server=True)
        changed = _staff_changes(conn, practice_id, before, person)
        if not changed:
            return f"Team member {person['id']} is already like this: nothing changed."
    else:
        if args.name is None or not args.role:
            raise SystemExit("this is a new person: give --name and --role too")
        person = staff.add_person(
            conn, practice_id, actor_staff_id=None, email=email, login_id=login_id, from_server=True,
            **{"all_offices": False, "office_ids": [], "all_services": True, "service_ids": [], **changes})
        before, changed = None, []
    keys = ("role", "all_offices", "office_ids", "all_services", "service_ids", "is_active")
    after = {key: person[key] for key in keys}
    conn.execute(
        "insert into dashboard_audit_log(practice_id,actor_id,actor_email,actor_name,action,"
        "entity_type,entity_id,metadata) values(%s,'server','server','Server command',%s,'staff',%s,%s)",
        (practice_id, "staff.updated" if before else "staff.added", str(person["id"]),
         Jsonb({"from": {key: before[key] for key in keys}, "to": after} if before else after)),
    )
    if before:
        return f"Updated team member {person['id']}: {'; '.join(changed)}."
    access = ", ".join(_staff_words(conn, practice_id, person).values())
    return (f"Added team member {person['id']}: {access}. Signs in with "
            + " and ".join(way for way, on in (("Google", email), ("the password login", login_id)) if on) + ".")


def _staff_words(conn, practice_id: int, row: dict) -> dict[str, str]:
    """A person's access in words. Never the name or email: this ends up in terminals and chats."""
    def names(all_of: bool, held: list[int], known: list[dict], what: str) -> str:
        if all_of:
            return f"all {what}s"
        chosen = [k["name"] + ("" if k["is_active"] else " (closed)") for k in known if k["id"] in held]
        return " + ".join(chosen) or f"no {what} (removed)"
    return {
        "role": "admin" if row["role"] == staff.ADMIN_ROLE else "staff",
        "offices": names(row["all_offices"], row["office_ids"],
                         staff.offices(conn, practice_id, also=tuple(row["office_ids"])), "office"),
        "services": names(row["all_services"], row["service_ids"],
                          staff.services(conn, practice_id, also=tuple(row["service_ids"])), "service"),
    }


def _staff_changes(conn, practice_id: int, before: dict, after: dict) -> list[str]:
    old, new = _staff_words(conn, practice_id, before), _staff_words(conn, practice_id, after)
    changed = [f"{key} {old[key]} -> {new[key]}" for key in old if old[key] != new[key]]
    changed += [f"{word} changed" for key, word in (
        ("display_name", "name"), ("email", "email"), ("login_id", "login ID")) if before[key] != after[key]]
    if before["is_active"] != after["is_active"]:
        changed.append("access switched on")
    return changed


def staff_list() -> None:
    """The team, without names or full addresses (this output ends up in terminals and chats)."""
    with transaction() as conn:
        practice = conn.execute("select id from practices where slug='rausch-pt'").fetchone()
        rows = staff.people(conn, practice["id"]) if practice else []
        words = {row["id"]: _staff_words(conn, practice["id"], row) for row in rows}
    for row in rows:
        email = f"{row['email'][:2]}…@{row['email'].split('@')[1]}" if row["email"] else "no email"
        print("  ".join([
            str(row["id"]), words[row["id"]]["role"], "active" if row["is_active"] else "off", email,
            f"login-id={row['login_id'] or '-'}", words[row["id"]]["offices"], words[row["id"]]["services"],
            "google linked" if row["google_linked"] else "google not linked",
        ]))


def main() -> None:
    configure_logging("cli")
    parser = argparse.ArgumentParser(prog="rpt")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in (
        "migrate", "verify", "seed", "demo", "fixtures", "tick", "booking-sync", "booking-demo-seed",
        "staff-list",
    ):
        subparsers.add_parser(command)
    for command in ("keap-discover", "keap-retry-failed", "sheet-check"):
        subparsers.add_parser(command)
    once = subparsers.add_parser("keap-sync-once", help="plan and sync one person to Keap now")
    target = once.add_mutually_exclusive_group(required=True)
    target.add_argument("--lead")
    target.add_argument("--patient", type=int)
    plan = subparsers.add_parser("keap-plan", help="plan what Keap should hold (no Keap calls)")
    plan.add_argument("--full", action="store_true", help="recompute everyone")
    plan.add_argument("--dry-run", action="store_true", help="compute but write nothing")
    plan.add_argument("--limit", type=int, default=None)
    archive = subparsers.add_parser("sheet-archive",
                                    help="list (or --apply: move) finished Sheet rows to the archive")
    archive.add_argument("--apply", action="store_true")
    archive.add_argument("--days", type=int, default=None)
    lists = subparsers.add_parser("sheet-lists",
                                  help="write the Location/Case drop-downs from the database")
    lists.add_argument("--dry-run", action="store_true", help="read and plan, write nothing")
    lists.add_argument("--force", action="store_true",
                       help='allow a Sheet whose title lacks "Copy of" (production guard)')
    test_lead = subparsers.add_parser("test-lead", help="create a consented synthetic lead")
    test_lead.add_argument("--phone", required=True)
    test_lead.add_argument("--first-name", default="Synthetic")
    test_lead.add_argument("--last-name", default="Patient")
    test_lead.add_argument("--dob", default="1990-01-01")
    test_lead.add_argument("--consent-reference", required=True)
    agent = subparsers.add_parser("agent", help="open the lead-scoped terminal assistant")
    agent.add_argument("--api-url")
    agent.add_argument("--lead", action="append", default=[])
    agent.add_argument("--login-id", required=True,
                       help="the team member asking (their password login ID); their offices apply")
    member = subparsers.add_parser("staff-add",
                                   help="add a team member (first admin), or change what the options name")
    member.add_argument("--name", help="needed for a new person")
    member.add_argument("--role", choices=("admin", "staff"), help="needed for a new person")
    member.add_argument("--email", help="Google address that may sign in")
    member.add_argument("--login-id", help="id in the dashboard's DASHBOARD_USERS_JSON")
    member.add_argument("--all-offices", action="store_true")
    member.add_argument("--office", action="append", default=[], help="repeat for several")
    member.add_argument("--service", action="append", default=[],
                        help="only this service (repeat for several); a new person without it has all")
    member.add_argument("--all-services", action="store_true")
    member.add_argument("--activate", action="store_true", help="switch access on again")
    args = parser.parse_args()
    commands = {
        "migrate": migrate,
        "verify": verify,
        "seed": seed,
        "demo": demo,
        "fixtures": lambda: print(json.dumps(
            load_stride_fixtures(WorkflowTrace("sftp_fixture_import", "cli")), indent=2
        )),
        "tick": lambda: print(json.dumps(run_tick(), indent=2)),
        "test-lead": lambda: create_test_lead(args),
        "keap-plan": lambda: keap_plan(args),
        "keap-discover": keap_discover,
        "keap-sync-once": lambda: keap_sync_once(args),
        "keap-retry-failed": keap_retry_failed,
        "booking-sync": booking_sync,
        "booking-demo-seed": booking_demo_seed,
        "sheet-check": sheet_check,
        "sheet-archive": lambda: sheet_archive(args),
        "sheet-lists": lambda: sheet_lists(args),
        "agent": lambda: run_terminal(
            api_url=args.api_url,
            initial_leads=args.lead,
            login_id=args.login_id,
        ),
        "staff-add": lambda: staff_add(args),
        "staff-list": staff_list,
    }
    commands[args.command]()


if __name__ == "__main__":
    main()
