-- Staff logins limited to one or more offices and services (owner, 2026-12-24).
--
-- Who may use the dashboard, their role and the clinics and services they may see live here and nowhere else:
-- the API reads this row on every dashboard request, so a change or a deactivation counts on the
-- person's next click. Google sign-in only proves an email address; it never adds anyone. No person
-- is seeded here: the first admin is added on the server with `rpt staff-add`, the rest on the Team
-- page. Rows are never deleted (deactivate instead), so the audit log's ids keep their person.
-- Safe to re-run.

create table if not exists public.staff_users (
  id bigint generated always as identity primary key,
  practice_id bigint not null references public.practices(id) on delete restrict,
  -- The Google address that may sign in. Null only for a password login (login_id).
  email text unique,
  display_name text not null,
  -- The API's old role words: super_admin = Admin, employee = Staff on the dashboard.
  role text not null default 'employee',
  all_offices boolean not null default false,
  -- False = only the services in staff_user_services, applied in all their offices. A flag of its
  -- own, so a service that is switched off or removed never turns "only pelvic" into "everything".
  all_services boolean not null default true,
  is_active boolean not null default true,
  -- The short ID of a password login in the dashboard server's DASHBOARD_USERS_JSON, for as long as
  -- password sign-in is kept. It also stays the person's ID on leads and in the audit log.
  login_id text unique,
  -- Google's own ID for the account, kept from the first sign-in and required afterwards, so a
  -- re-issued email address does not open someone else's login.
  google_sub text unique,
  google_linked_at timestamptz,
  last_login_at timestamptz,
  -- Part of every session: raising it ends the person's open sessions (deactivate, Google reset).
  session_version integer not null default 1,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  constraint staff_users_email_format check (
    email is null or (email = lower(btrim(email)) and char_length(email) <= 254
                      and email ~ '^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$')),
  constraint staff_users_name_length check (char_length(btrim(display_name)) between 1 and 120),
  constraint staff_users_role check (role in ('super_admin', 'employee')),
  -- An admin adds people and deletes leads, so an admin limited to one office could simply add a
  -- second account that sees everything: admins always have every office and service.
  constraint staff_users_admin_sees_all check (role <> 'super_admin' or (all_offices and all_services)),
  -- Same shape as leads.owner_user_id; staff-<number> is what people without a login_id get.
  constraint staff_users_login_id_format check (
    login_id is null or (login_id ~ '^[a-z0-9][a-z0-9._-]{2,31}$' and login_id !~ '^staff-[0-9]+$')),
  constraint staff_users_can_sign_in check (email is not null or login_id is not null)
);

create table if not exists public.staff_user_offices (
  staff_user_id bigint not null references public.staff_users(id) on delete cascade,
  booking_location_id bigint not null references public.booking_locations(id) on delete cascade,
  created_at timestamptz not null default now(),
  primary key (staff_user_id, booking_location_id)
);

create table if not exists public.staff_user_services (
  staff_user_id bigint not null references public.staff_users(id) on delete cascade,
  case_type_id bigint not null references public.case_types(id) on delete cascade,
  created_at timestamptz not null default now(),
  primary key (staff_user_id, case_type_id)
);

alter table public.staff_users enable row level security;
alter table public.staff_user_offices enable row level security;
alter table public.staff_user_services enable row level security;

drop trigger if exists trg_staff_users_updated on public.staff_users;
create trigger trg_staff_users_updated before update on public.staff_users
  for each row execute function public.set_updated_at();
