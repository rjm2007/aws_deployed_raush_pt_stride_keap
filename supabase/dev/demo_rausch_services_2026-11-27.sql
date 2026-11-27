-- Demo only (2026-11-27, owner): Rausch services on Stride's new demo account and therapist
-- gender. Applied to the demo DB once; ids are the demo's. Never run on production.
begin;
update case_types set name='Physical Therapy Evaluation',
  aliases=array['physical therapy','initial evaluation','pt evaluation','ortho','orthopedic','orthopaedic','ortho pt','pt','general pt'],
  updated_at=now() where id=1;
update case_types set name='Pelvic Health Evaluation - Male',
  aliases=array['physical therapy - pelvic','male pelvic','pelvic male','male pelvic health','mens pelvic health','men''s pelvic health','male pelvic floor','pelvic health male','pelvic health evaluation male'],
  updated_at=now() where id=2;
insert into case_types(practice_id,name,stride_appointment_type_id,duration_minutes,is_default,is_active,aliases)
values (1,'Pelvic Health Evaluation - Female',1572,45,false,true,
  array['female pelvic','pelvic female','female pelvic health','womens pelvic health','women''s pelvic health','female pelvic floor','womens health','women''s health','pelvic health female','pelvic health evaluation female']);
insert into clinician_assignments(clinician_id,booking_location_id,case_type_id)
from clinicians c where c.id in (13,14);
update clinicians set gender='female', updated_at=now() where id=13;
update clinicians set gender='male', updated_at=now() where id in (10,11,12,14);
commit;
-- Keap: 1572 is now the female pelvic evaluation, so it uses the pelvic tags (by the patient's sex,
-- like 1570) instead of "PT Premium".
update keap_appointment_types k set label='Pelvic Female (demo: Progress Note)',
  booked_tag_id=p.booked_tag_id, completed_tag_id=p.completed_tag_id,
  male_booked_tag_id=p.male_booked_tag_id, updated_at=now()
from keap_appointment_types p
where k.practice_id=1 and k.stride_appointment_type_id=1572
  and p.practice_id=1 and p.stride_appointment_type_id=1570;
update keap_appointment_types set label='Pelvic Male (demo: Follow-up)', updated_at=now()
where practice_id=1 and stride_appointment_type_id=1570;
