"""The Leads page, paged and filtered in the database (2026-10-28).

The snapshot only carries the newest 250 leads, so lead 251 and older could not be listed, searched
or seen on the board. The list and the board now ask for one page at a time, with search and filters
applied here across every lead, and real totals.

Source is where a row started: a Google Sheet lead stays "sheet" after it is booked. "stride" rows
are Stride patients with no linked lead (front desk bookings, `services/stride_leads.py`); they are
view only and never on the board.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from .appointment_views import BOOKED_STATUSES, optional_tables, stride_status
from .lead_stage import STAGE_SQL
from .staff_access import FULL_ACCESS, AccessScope

STAGES = ("new", "cadence", "attention", "booked", "closed")
SHEET_SOURCE = "google_sheets"
LIST_LIMIT = 500
BOARD_LIMIT = 25
MAX_OFFSET = 10_000_000
# A Stride visit still on the books (blank status is Stride's default, like appointment_views).
_ON_BOOKS = ",".join(f"'{s}'" for s in sorted(BOOKED_STATUSES | {""}))


def _stride_visit(scope: AccessScope, condition: str = "") -> str:
    """The patient has a visit the viewer may see (that also meets `condition`)."""
    return (
        "exists(select 1 from stride_appointments sa where sa.practice_id=sp.practice_id "
        "and sa.patient_stride_id=sp.stride_id and sa.deleted_at is null "
        f"and {scope.stride_visits('sa')}{condition})"
    )


def _stride_booked(scope: AccessScope) -> str:
    return _stride_visit(scope, " and sa.start_utc>=now() "
                         f"and lower(trim(coalesce(sa.status,''))) in ({_ON_BOOKS})")


def _stride_in(scope: AccessScope) -> str:
    """A Stride patient belongs to every office and service they have a visit at; with no visit they
    belong to no office, so only people with every office see them."""
    if not scope.limited:
        return "true"
    any_visit = _stride_visit(FULL_ACCESS)
    return f"({_stride_visit(scope)} or not {any_visit})" if scope.all_offices else _stride_visit(scope)


_STRIDE_BASE = "sp.practice_id=%s and sp.lead_id is null and sp.deleted_at is null"


def _like(text: str) -> str:
    return "%" + re.sub(r"([\\%_])", r"\\\1", text) + "%"


def _digits(q: str) -> str | None:
    # Only digits and phone punctuation are a phone search; "Ann 2" or "lead0007" is a name.
    if re.search(r"[^\d\s()+.-]", q):
        return None
    digits = re.sub(r"\D", "", q)
    return digits if len(digits) >= 3 else None


def lead_where(practice_id: int, *, scope: AccessScope, q: str = "", owner: str | None = None, location: str | None = None,
               stages: list[str] | None = None, sheet_only: bool = False,
               with_stage: bool = True) -> tuple[str, list]:
    """WHERE clause over `leads l` for the list and the board."""
    sql, params = ["l.practice_id=%s", scope.leads("l")], [practice_id]
    if sheet_only:
        sql.append("l.source_system=%s")
        params.append(SHEET_SOURCE)
    if q.strip():
        like, digits = _like(q.strip()), _digits(q)
        sql.append("(l.full_name ilike %s or l.email ilike %s"
                   + (" or regexp_replace(coalesce(l.phone_e164,''),'\\D','','g') like %s" if digits else "")
                   + ")")
        params += [like, like] + ([f"%{digits}%"] if digits else [])
    if owner:
        sql.append("coalesce(nullif(l.owner,''),'Unassigned')=%s")
        params.append(owner)
    if location:
        sql.append("l.location=%s")
        params.append(location)
    if stages and with_stage:
        sql.append(STAGE_SQL + "=any(%s)")
        params.append(list(stages))
    return " and ".join(sql), params


def stride_where(practice_id: int, *, scope: AccessScope, q: str = "", owner: str | None = None, location: str | None = None,
                 stages: list[str] | None = None) -> tuple[str, list] | None:
    """WHERE clause over `stride_patients sp` (unlinked patients), or None when the filters rule
    every Stride row out: they have no owner, and their only stage is Booked."""
    if owner or (stages and "booked" not in stages):
        return None
    # A visit they may see at `location` (below) already makes the patient one they may see.
    sql, params = [_STRIDE_BASE] + ([] if location else [_stride_in(scope)]), [practice_id]
    if q.strip():
        like, digits = _like(q.strip()), _digits(q)
        sql.append("(concat_ws(' ',sp.first_name,sp.last_name) ilike %s or sp.personal_email ilike %s "
                   "or sp.work_email ilike %s"
                   + (" or exists(select 1 from unnest(array[sp.mobile_phone,sp.home_phone,sp.work_phone,"
                      "sp.preferred_phone]) p where regexp_replace(coalesce(p,''),'\\D','','g') like %s)"
                      if digits else "")
                   + ")")
        params += [like, like, like] + ([f"%{digits}%"] if digits else [])
    if location:
        sql.append("exists(select 1 from stride_appointments sa where sa.practice_id=sp.practice_id "
                   "and sa.patient_stride_id=sp.stride_id and sa.deleted_at is null and sa.location_name ilike %s "
                   # A visit they may see: the filter must not tell them of one somewhere else.
                   f"and {scope.stride_visits('sa')})")
        params.append(_like(location))
    if stages:
        sql.append(_stride_booked(scope))
    return " and ".join(sql), params


def list_page(conn, practice_id: int, *, scope: AccessScope, source: str = "all", q: str = "", owner: str | None = None,
              location: str | None = None, stages: list[str] | None = None, offset: int = 0,
              limit: int = LIST_LIMIT) -> dict:
    """One page of keys, newest first: [("lead", uuid) | ("stride", stride_id)], plus totals."""
    leads_sql, leads_params = lead_where(practice_id, scope=scope, q=q, owner=owner, location=location,
                                         stages=stages)
    stride = stride_where(practice_id, scope=scope, q=q, owner=owner, location=location, stages=stages)
    if not optional_tables(conn)["imports"]:
        stride = None
    # The office and service conditions cost the most here (every visit of every Stride patient), so
    # each table is filtered once and the totals and the page are read from the result.
    ctes = ["found_leads as materialized (select l.id::text as key,l.created_at as added,"
            "l.source_system=%s as sheet from leads l where " + leads_sql + ")"]
    params = [SHEET_SOURCE, *leads_params]
    if stride:
        ctes.append("found_stride as materialized (select sp.stride_id::text as key,"
                    "coalesce(sp.stride_created_at,sp.created_at) as added "
                    "from stride_patients sp where " + stride[0] + ")")
        params += stride[1]
    parts = []
    if source in ("all", "sheet"):
        parts.append("select 'lead' as kind,key,added from found_leads"
                     + (" where sheet" if source == "sheet" else ""))
    if source in ("all", "stride") and stride:
        parts.append("select 'stride' as kind,key,added from found_stride")
    page = ("select kind,key,row_number() over (order by added desc nulls last,key desc) as n from (select * from ("
            + " union all ".join(parts) + ") found order by added desc nulls last,key desc offset %s limit %s) page"
            if parts and limit else "select null::text as kind,null::text as key,0 as n where false")
    if parts and limit:
        params += [offset, limit]
    rows = conn.execute(
        "with " + ",".join(ctes) + ",page as (" + page + ") "
        "select 'total' as kind,null as key,null::bigint as n,(select count(*) from found_leads) as all_leads,"
        "(select count(*) from found_leads where sheet) as sheet,"
        + ("(select count(*) from found_stride)" if stride else "0") + " as stride "
        "union all select kind,key,n,null,null,null from page order by n nulls first",
        params,
    ).fetchall()
    totals = rows[0]
    sources = {"all": int(totals["all_leads"]) + int(totals["stride"]), "sheet": int(totals["sheet"]),
               "stride": int(totals["stride"])}
    # Every row with no filter or search, for "N leads · M in total".
    overall = sources["all"]
    if q.strip() or owner or location or stages:
        overall = list_page(conn, practice_id, scope=scope, limit=0)["sources"]["all"]
    return {"keys": [(r["kind"], r["key"]) for r in rows[1:]], "total": sources[source], "sources": sources,
            "overall": overall}


def stride_rows(conn, practice_id: int, stride_ids: list[int], *, scope: AccessScope) -> dict[int, dict]:
    """List rows for unlinked Stride patients, keyed by Stride id. View only: no next step, no owner."""
    if not stride_ids:
        return {}
    rows = conn.execute(
        "select sp.stride_id,sp.first_name,sp.last_name,sp.date_of_birth,"
        "coalesce(sp.preferred_phone,sp.mobile_phone,sp.home_phone,sp.work_phone) as phone,"
        "coalesce(nullif(sp.personal_email,''),nullif(sp.work_email,'')) as email,"
        "coalesce(sp.stride_created_at,sp.created_at) as created_at,"
        + _stride_booked(scope) + " as booked,"
        + _stride_visit(scope) + " as has_visits "
        "from stride_patients sp where " + _STRIDE_BASE + " and " + _stride_in(scope)
        + " and sp.stride_id=any(%s)",
        (practice_id, stride_ids),
    ).fetchall()
    return {r["stride_id"]: _stride_row(r) for r in rows}


def _stride_row(r) -> dict:
    name = " ".join(part for part in (r.get("first_name"), r.get("last_name")) if part) or "Name unavailable"
    return {
        "kind": "stride", "id": f"stride-{r['stride_id']}", "stride_id": r["stride_id"], "full_name": name,
        "phone": r.get("phone"), "email": r.get("email"), "source": "stride",
        "date_of_birth": r.get("date_of_birth"), "created_at": r.get("created_at"),
        # Booked when a visit is still on the books; otherwise a plain label, never a lead stage.
        "stage": "booked" if r["booked"] else None,
        "stage_label": "Booked" if r["booked"] else "No upcoming visit" if r["has_visits"] else "No visits",
        "next_step": "View only", "owner": None,
    }


def stride_patient(conn, practice_id: int, stride_id: int, *, scope: AccessScope) -> dict | None:
    """The read-only Stride patient view: who they are and their visits, newest first."""
    if not optional_tables(conn)["imports"]:
        return None
    row = conn.execute(
        "select sp.stride_id,sp.first_name,sp.last_name,sp.date_of_birth,"
        "coalesce(sp.preferred_phone,sp.mobile_phone,sp.home_phone,sp.work_phone) as phone,"
        "coalesce(nullif(sp.personal_email,''),nullif(sp.work_email,'')) as email,"
        "coalesce(sp.stride_created_at,sp.created_at) as created_at,"
        + _stride_booked(scope) + " as booked,true as has_visits "
        "from stride_patients sp where " + _STRIDE_BASE + " and " + _stride_in(scope)
        + " and sp.stride_id=%s",
        (practice_id, stride_id),
    ).fetchone()
    if not row:
        return None
    # timezone: the clinic's own on Stride's location id, else the practice's, as on the calendar.
    visits = conn.execute(
        "select sa.stride_id,sa.start_utc,sa.appointment_type,sa.status,sa.clinician_name,sa.location_name,"
        "coalesce((select bl.timezone from booking_locations bl where bl.practice_id=sa.practice_id "
        "and bl.stride_location_id=sa.location_id order by bl.is_active desc,bl.id limit 1),"
        "(select p.timezone from practices p where p.id=sa.practice_id)) as timezone "
        "from stride_appointments sa where sa.practice_id=%s and sa.patient_stride_id=%s "
        "and sa.deleted_at is null and " + scope.stride_visits("sa")
        + " order by sa.start_utc desc nulls last limit 200",
        (practice_id, stride_id),
    ).fetchall()
    patient = _stride_row(row)
    if not visits:
        patient["stage_label"] = "No visits"
    # The clinic: of the next visit on the books, else of the latest one.
    now = datetime.now(UTC)
    upcoming = [v for v in visits if v["start_utc"] and v["start_utc"] >= now]
    patient["clinic"] = (upcoming[-1] if upcoming else visits[0])["location_name"] if visits else None
    return {
        "patient": patient,
        "visits": [{
            "id": v["stride_id"], "start_utc": v["start_utc"], "type": v["appointment_type"],
            "status": stride_status(v["status"]), "clinician": v["clinician_name"],
            "location": v["location_name"], "timezone": v.get("timezone"),
        } for v in visits],
    }


def board_page(conn, practice_id: int, *, scope: AccessScope, q: str = "", owner: str | None = None, location: str | None = None,
               stages: list[str] | None = None, offset: int = 0, limit: int = BOARD_LIMIT) -> dict:
    """Per board column: the next `limit` lead ids (newest first) and the column's real total."""
    where, params = lead_where(practice_id, scope=scope, q=q, owner=owner, location=location,
                               with_stage=False)
    wanted = list(stages or STAGES)
    rows = conn.execute(
        "with f as (select l.id,l.created_at," + STAGE_SQL + " as stage from leads l where " + where + "), "
        "r as (select id,stage,row_number() over (partition by stage order by created_at desc,id desc) as n "
        "from f where stage=any(%s)) "
        "select 'row' as kind,id::text as id,stage,n from r where n>%s and n<=%s "
        "union all select 'total',null,stage,count(*) from f group by stage order by kind,stage,n",
        [*params, wanted, offset, offset + limit],
    ).fetchall()
    totals = {r["stage"]: int(r["n"]) for r in rows if r["kind"] == "total"}
    return {stage: {"ids": [r["id"] for r in rows if r["kind"] == "row" and r["stage"] == stage],
                    "total": totals.get(stage, 0)} for stage in wanted}
