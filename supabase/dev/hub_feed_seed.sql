-- Local only: made-up leads across the three offices for a look at the Hub feed (docs/HUB_FEED.md).
-- Never run it on demo or production.
do $$
declare
  practice bigint;
  version bigint;
  lead uuid;
  hours jsonb := '{"1":{"open":"07:00","close":"19:00"},"2":{"open":"07:00","close":"19:00"},"3":{"open":"07:00","close":"19:00"},"4":{"open":"07:00","close":"19:00"},"5":{"open":"07:00","close":"17:00"},"6":null,"7":null}';
begin
  insert into practices(name,slug,timezone) values('Local Hub','rausch-pt','America/Los_Angeles') returning id into practice;
  insert into practice_settings(practice_id,business_hours,holidays) values(practice,hours,'["2026-12-25","2027-01-01"]');
  insert into booking_locations(practice_id,name,stride_location_id,timezone,front_desk_hours,sort_order)
  values(practice,'Laguna Niguel',1,'America/Los_Angeles',hours,0),(practice,'Dana Point',2,'America/Los_Angeles',hours,1),
        (practice,'Mission Viejo',3,'America/Los_Angeles',hours,2);
  insert into cadence_versions(practice_id,version_number,name,status,activated_at)
  values(practice,1,'Local','active',now()) returning id into version;

  insert into leads(practice_id,full_name,phone_e164,location,status,is_test)
  values(practice,'Made Up One','+15552010001','Laguna Niguel','new',true),
        (practice,'Made Up Two','+15552010002','Mission Viejo','new',true);
  insert into leads(practice_id,full_name,phone_e164,location,status,status_reason,cadence_state,is_test)
  values(practice,'Made Up Three','+15552010003','Laguna Niguel','declined','Out of network insurance','terminated',true),
        (practice,'Made Up Four','+15552010004','Laguna Niguel','do_not_contact','asked us to stop','terminated',true);

  -- Needs a person: asked for another case on an answered call.
  insert into leads(practice_id,full_name,phone_e164,location,status,cadence_state,needs_review,review_reason,
    review_flagged_at,referred_by,created_at,is_test)
  values(practice,'Made Up Five','+15552010005','Dana Point','needs_attention','paused',true,'Made Up Five wants a spine visit',
    now()-interval '1 day','=IMPORTXML("http://example.test","//a")',now()-interval '3 days',true) returning id into lead;
  insert into lead_reviews(lead_id,code,message,flagged_at)
  values(lead,'case_change_asked','Made Up Five wants a spine visit',now()-interval '1 day');
  insert into outreach_events(lead_id,channel,status,executed_at,outcome,vapi_call_id,cadence_version_id)
  values(lead,'call','delivered',date_trunc('day',now(),'America/Los_Angeles')-interval '10 hours','callback','local-1',version);
  insert into sms_messages(lead_id,direction,body,occurred_at,delivery_status)
  values(lead,'outbound','private words',now()-interval '2 days','delivered');

  -- Every step ran, nobody answered.
  insert into leads(practice_id,full_name,phone_e164,location,status,cadence_state,status_changed_at,referred_by,created_at,is_test)
  values(practice,'Made Up Six','+15552010006','Mission Viejo','closed_no_response','completed',now()-interval '2 days',
    'Dr Example - private words',now()-interval '16 days',true) returning id into lead;
  insert into outreach_events(lead_id,channel,status,executed_at,outcome,vapi_call_id,cadence_version_id)
  select lead,'call','delivered',now()-make_interval(days=>d),'no_answer','local-6-'||d,version from unnest(array[15,9,3]) d;
end $$;
