-- Clinic directory (owner, 2026-11-26): every fact about a clinic that staff may change lives here,
-- never in code or a prompt. Address, phone, front desk hours, the default clinic and the display
-- order join booking_locations; which services a clinic offers is not stored separately: a clinic
-- offers a service when at least one active therapist is assigned to it there
-- (clinician_assignments), so "Laguna Niguel only does pelvic" is one assignment change away.
--
-- Backfill = the values code held until now (services/front_desk.py, services/sms_agent_texts.py,
-- config BOOKING_DEFAULT_*). Only empty fields are filled, so a re-run never undoes a staff edit.
-- Safe to re-run.

alter table public.booking_locations
  add column if not exists address_1 text,
  add column if not exists city text,
  add column if not exists state text,
  add column if not exists zip text,
  add column if not exists phone text,
  -- Same shape as practice_settings.business_hours: ISO weekday ("1" = Monday) -> {"open","close"}
  -- or null (closed). practice_settings.holidays close the front desk too.
  add column if not exists front_desk_hours jsonb,
  -- The front desk counts as closed this many minutes before closing (a transfer may ring an
  -- empty desk).
  add column if not exists front_desk_last_call_minutes integer not null default 10,
  -- The clinic a lead with no (or an unknown) clinic gets: front desk hours, demo form leads.
  add column if not exists is_default boolean not null default false,
  add column if not exists sort_order integer not null default 0;

do $$
begin
  if not exists (select 1 from pg_constraint where conname = 'booking_locations_last_call_check') then
    alter table public.booking_locations add constraint booking_locations_last_call_check
      check (front_desk_last_call_minutes between 0 and 240);
  end if;
  if not exists (select 1 from pg_constraint where conname = 'booking_locations_hours_check') then
    alter table public.booking_locations add constraint booking_locations_hours_check
      check (front_desk_hours is null or jsonb_typeof(front_desk_hours) = 'object');
  end if;
end $$;

with known(name, address_1, city, state, zip, phone, hours, is_default, sort_order) as (values
  ('laguna niguel', '30100 Town Center Drive, Suite YZ', 'Laguna Niguel', 'CA', '92677',
   '(949) 276-5401',
   '{"1":{"open":"07:00","close":"19:00"},"2":{"open":"07:00","close":"19:00"},"3":{"open":"07:00","close":"19:00"},"4":{"open":"07:00","close":"19:00"},"5":{"open":"07:00","close":"19:00"},"6":{"open":"07:00","close":"13:30"},"7":null}'::jsonb,
   true, 1),
  ('dana point', '24582 Del Prado Avenue, Suite C', 'Dana Point', 'CA', '92629',
   '(949) 276-5401',
   '{"1":{"open":"07:00","close":"19:00"},"2":{"open":"07:00","close":"19:00"},"3":{"open":"07:00","close":"19:00"},"4":{"open":"07:00","close":"19:00"},"5":{"open":"07:00","close":"19:00"},"6":{"open":"07:00","close":"13:30"},"7":null}'::jsonb,
   false, 2),
  ('mission viejo', '24000 Alicia Parkway, Suite 27', 'Mission Viejo', 'CA', '92691',
   '(949) 276-5401',
   '{"1":{"open":"07:00","close":"17:00"},"2":{"open":"07:00","close":"17:00"},"3":{"open":"07:00","close":"17:00"},"4":{"open":"07:00","close":"17:00"},"5":{"open":"07:00","close":"17:00"},"6":null,"7":null}'::jsonb,
   false, 3)
)
update public.booking_locations bl set
  address_1 = coalesce(bl.address_1, k.address_1),
  city = coalesce(bl.city, k.city),
  state = coalesce(bl.state, k.state),
  zip = coalesce(bl.zip, k.zip),
  phone = coalesce(bl.phone, k.phone),
  front_desk_hours = coalesce(bl.front_desk_hours, k.hours),
  sort_order = case when bl.sort_order = 0 then k.sort_order else bl.sort_order end,
  updated_at = now()
from known k
where lower(trim(bl.name)) = k.name
  and (bl.address_1 is null or bl.city is null or bl.state is null or bl.zip is null
       or bl.phone is null or bl.front_desk_hours is null or bl.sort_order = 0);

-- One default per practice: Laguna Niguel, only where the practice has none yet.
update public.booking_locations bl set is_default = true, updated_at = now()
where lower(trim(bl.name)) = 'laguna niguel' and bl.is_active
  and not exists (select 1 from public.booking_locations other
                  where other.practice_id = bl.practice_id and other.is_default);

create unique index if not exists idx_booking_locations_one_default
  on public.booking_locations(practice_id) where is_default;

-- What each clinic offers: one row per active clinic x active service with at least one active
-- therapist assigned (the single rule; services/clinic_directory.py reads the same joins).
create or replace view public.v_location_services as
select distinct bl.practice_id, bl.id as booking_location_id, bl.name as location_name,
       ct.id as case_type_id, ct.name as case_type_name, ct.stride_appointment_type_id,
       ct.duration_minutes
from public.booking_locations bl
join public.clinician_assignments ca on ca.booking_location_id = bl.id and ca.is_active
join public.clinicians c on c.id = ca.clinician_id and c.is_active and c.practice_id = bl.practice_id
join public.case_types ct on ct.id = ca.case_type_id and ct.is_active and ct.practice_id = bl.practice_id
where bl.is_active;

alter view public.v_location_services set (security_invoker = true);
