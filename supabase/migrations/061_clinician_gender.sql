-- Therapist gender (owner, 2026-11-27). A patient may ask for a female or a male therapist, on a
-- call or by text; the booking engine then offers only that gender's times (slot_booking
-- .match_clinicians). Null = not set: such a therapist is never offered for a gender request.
-- Staff set it per therapist; nothing in code names a therapist.
alter table clinicians add column if not exists gender text;
alter table clinicians drop constraint if exists clinicians_gender_check;
alter table clinicians add constraint clinicians_gender_check
  check (gender is null or gender in ('female', 'male'));
