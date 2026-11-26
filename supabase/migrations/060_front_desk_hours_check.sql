-- Front desk hours must be readable (breaker, 2026-11-26). 059 only checked that
-- booking_locations.front_desk_hours is a JSON object; staff edit it by hand, and one value like
-- "7:00", "24:00" or a day without "close" made the worker's claim raise for every lead of the
-- practice (no call, no text) until someone fixed the row. The code now reads such a day as closed
-- (services/clinic_directory.clean_hours); this refuses new bad values at the source.
--
-- Shape: keys "1".."7" (ISO weekday, 1 = Monday); each value null (closed) or
-- {"open":"HH:MM","close":"HH:MM"} in 24-hour time with open before close.
-- Safe to re-run. A row that is already bad does not block the migration: the constraint is then
-- left NOT VALID (new writes are still checked) and a notice says so.

create or replace function public.front_desk_hours_valid(hours jsonb)
returns boolean
language sql
immutable
as $$
  select hours is null or (
    jsonb_typeof(hours) = 'object'
    and not exists (
      select 1 from jsonb_each(hours) as day(key, value)
      where day.key !~ '^[1-7]$'
         or (jsonb_typeof(day.value) <> 'null' and not (
              jsonb_typeof(day.value) = 'object'
              and coalesce(day.value->>'open', '') ~ '^([01][0-9]|2[0-3]):[0-5][0-9]$'
              and coalesce(day.value->>'close', '') ~ '^([01][0-9]|2[0-3]):[0-5][0-9]$'
              and day.value->>'open' < day.value->>'close'))
    )
  )
$$;

comment on function public.front_desk_hours_valid(jsonb) is
  'booking_locations.front_desk_hours shape: keys 1-7, each null or {"open","close"} HH:MM, open < close';

do $$
begin
  if not exists (select 1 from pg_constraint where conname = 'booking_locations_hours_shape_check') then
    alter table public.booking_locations add constraint booking_locations_hours_shape_check
      check (public.front_desk_hours_valid(front_desk_hours)) not valid;
  end if;
  begin
    alter table public.booking_locations validate constraint booking_locations_hours_shape_check;
  exception when check_violation then
    raise notice 'booking_locations: some front_desk_hours are not readable; fix them, then run '
                 'alter table public.booking_locations validate constraint booking_locations_hours_shape_check';
  end;
end $$;
