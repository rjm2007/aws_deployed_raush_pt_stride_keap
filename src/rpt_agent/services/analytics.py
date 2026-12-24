"""Read-only outreach analytics for the dashboard and reporting consumers."""

from .lead_review import FRONT_DESK_REASON
from .lead_stage import STAGE_SQL
from .lead_status import ALREADY_BOOKED_REASON
from .review import REPLACED_REASONS
from .staff_access import AccessScope

# Aggregate each one-to-many table before joining. A lead with two calls and three
# texts contributes two calls, three texts and just one sample to each median.
# ROLLUP computes All from the same rows, including when there are no leads.
# {{scope}} limits it to one viewer's offices, {{known}} drops texts and handoffs of no visible lead.
ANALYTICS_SQL = f"""
with messages as (
    select lead_id, count(*) as sent,
           count(*) filter (where delivery_status='delivered') as delivered,
           count(*) filter (where delivery_status in ('failed','undelivered')) as failed,
           min(occurred_at) filter (where delivery_status in ('sent','delivered')) as first_text
    from sms_messages where direction='outbound' group by lead_id
), calls as (
    select lead_id, count(executed_at) as attempted,
           count(*) filter (where status='delivered') as completed,
           count(*) filter (where outcome in ('booked','not_interested','callback','transferred')) as reached,
           -- The worker records executed_at even when dispatch fails.
           min(executed_at) filter (where status in ('attempted','delivered')) as first_call
    from outreach_events where channel='call' group by lead_id
), voice as (
    select lead_id, count(*) as logged, sum(duration_seconds) as seconds, sum(cost) as cost
    from call_logs group by lead_id
), bookings as (
    -- A later edit can overwrite status_changed_at, including on a booked lead.
    select lead_id, min(changed_at) as first_booked
    from lead_status_history where to_status='booked' group by lead_id
), visits as (
    select lead_id, count(*) as visits,
           min(coalesce(confirmed_at, booked_at)) filter (
               where state in ('scheduled','completed','no_show','rescheduled')
           ) as first_confirmed
    from appointments group by lead_id
), handoffs as (
    select a.lead_id, count(*) as handoffs
    from integration_outbox o left join appointments a on a.id::text=o.aggregate_id
    where o.destination='keap' and o.status='delivered' group by a.lead_id
), pipeline as materialized (
    select l.id as lead_id, l.location, {STAGE_SQL} as stage, l.needs_review,
           l.created_at, l.status, l.status_changed_at, l.status_reason,
           (l.created_at at time zone p.timezone)::date = (now() at time zone p.timezone)::date as today
    from leads l join practices p on p.id=l.practice_id where {{scope}}
), facts as (
    select coalesce(nullif(trim(location),''),'No location') as office, stage, needs_review, today,
           sent, delivered, failed, attempted, completed, reached, logged, seconds, cost, visits, handoffs,
           least(first_text, first_call) - created_at as contact_delay,
           coalesce(first_booked, first_confirmed,
                    case when status='booked' then status_changed_at end) - created_at as booking_delay,
           case when stage='closed' then
               case when status_reason = any(%(administrative)s) then 'other'
                    when status_reason ~* 'insurance|out[ _-]+of[ _-]+network|coverage' then 'insurance'
                    when status_reason ~* 'elsewhere|somewhere[ _-]+else'
                      or status_reason ~* 'another[ _-]+(clinic|provider|practice|therapist)'
                      then 'went_elsewhere'
                    when status='closed_no_response' then 'no_response'
                    when status='declined' then 'declined'
                    else 'other' end
           end as closed_reason
    from pipeline
    left join calls using (lead_id)
    left join voice using (lead_id)
    left join bookings using (lead_id)
    left join visits using (lead_id)
    -- Keep historical outbound texts and handoffs whose lead can no longer be identified.
    full join messages using (lead_id)
    full join handoffs using (lead_id)
    where {{known}}
)
select office,
       count(*) filter (where stage='new') as new,
       count(*) filter (where stage='cadence') as cadence,
       count(*) filter (where stage='attention') as attention,
       count(*) filter (where stage='booked') as booked,
       count(*) filter (where stage='closed') as closed,
       count(*) filter (where needs_review) as review_queue,
       count(*) filter (where today) as leads_created_today,
       sum(sent) as messages_sent, sum(delivered) as messages_delivered, sum(failed) as messages_failed,
       sum(attempted) as calls_attempted, sum(completed) as calls_completed, sum(reached) as calls_reached,
       sum(logged) as calls_logged, sum(seconds) as voice_seconds, sum(cost) as voice_cost,
       sum(visits) as stride_appointments, sum(handoffs) as keap_handoffs,
       percentile_cont(0.5) within group (order by extract(epoch from contact_delay) / 60)
           filter (where contact_delay >= interval '0') as median_minutes_to_first_contact,
       percentile_cont(0.5) within group (order by extract(epoch from booking_delay) / 86400)
           filter (where booking_delay >= interval '0') as median_days_to_booked,
       jsonb_build_object(
           'no_response', count(*) filter (where closed_reason='no_response'),
           'declined', count(*) filter (where closed_reason='declined'),
           'insurance', count(*) filter (where closed_reason='insurance'),
           'went_elsewhere', count(*) filter (where closed_reason='went_elsewhere'),
           'other', count(*) filter (where closed_reason='other')
       ) as closed_by_reason
from facts group by rollup(office)
"""

_STAGES = ("new", "cadence", "attention", "booked", "closed")
_COUNTERS = (
    "review_queue", "messages_sent", "messages_delivered", "messages_failed",
    "calls_attempted", "calls_completed", "calls_reached", "voice_seconds", "calls_logged",
    "stride_appointments", "keap_handoffs",
)


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole * 100, 1) if whole else None


def _metrics(row: dict, counts: dict[str, int]) -> dict:
    total = sum(counts.values())
    values = {key: int(row[key] or 0) for key in _COUNTERS}
    sent, delivered = values["messages_sent"], values["messages_delivered"]
    attempts = values["calls_attempted"]
    return {
        **values,
        "total_leads": total,
        "messages_pending": sent - delivered - values["messages_failed"],
        "messages_delivery_rate": _rate(delivered, sent),
        "calls_completion_rate": _rate(values["calls_completed"], attempts),
        "calls_reached_rate": _rate(values["calls_reached"], attempts),
        "voice_minutes": round(values["voice_seconds"] / 60, 1),
        "voice_cost": float(row["voice_cost"] or 0),
        "review_rate": _rate(values["review_queue"], total),
        "booked_rate": _rate(counts["booked"], total),
        "leads_created_today": row["leads_created_today"],
        "median_minutes_to_first_contact": row["median_minutes_to_first_contact"],
        "median_days_to_booked": row["median_days_to_booked"],
        "closed_by_reason": row["closed_by_reason"],
    }


def load_analytics(conn, *, scope: AccessScope) -> dict:
    """Return the same counts and metrics for each lead location and for All (= the viewer's
    offices together)."""
    # After the full joins a text whose lead is in another office looks like one with no lead.
    sql = ANALYTICS_SQL.format(scope=scope.leads("l"),
                               known="stage is not null" if scope.limited else "true")
    administrative = [*REPLACED_REASONS, FRONT_DESK_REASON, ALREADY_BOOKED_REASON, "closed from the board"]
    rows = conn.execute(sql, {"administrative": administrative}).fetchall()
    by_location = {}
    metrics_by_location = {}
    for row in rows:
        office = row["office"]
        counts = {stage: row[stage] for stage in _STAGES}
        by_location[office] = counts
        metrics_by_location[office] = _metrics(row, counts)
    return {
        "counts": by_location.pop(None),
        "metrics": metrics_by_location.pop(None),
        "counts_by_location": by_location,
        "metrics_by_location": metrics_by_location,
    }


def system_counters(metrics: dict) -> dict:
    """Keep the original dashboard system counters without a second scan."""
    return {key: metrics[key] for key in (*_COUNTERS, "voice_cost")}
