"""A clinic directory like the demo's (2026-11-26) for tests without a database.

Laguna Niguel offers only Physical Therapy - Pelvic (Priya Desai, Marcus Hill); Dana Point and Mission
Viejo only Physical Therapy (Daniel Blank, Thao Nguyen, Alan Rome). Addresses and hours are the values
migration 059 backfills. `row()` is DIRECTORY_SQL's row, so fake connections can return it.
"""

from __future__ import annotations

from rpt_agent.services.clinic_directory import Directory, build_directory

LONG = {**{str(d): {"open": "07:00", "close": "19:00"} for d in range(1, 6)},
        "6": {"open": "07:00", "close": "13:30"}, "7": None}
SHORT = {**{str(d): {"open": "07:00", "close": "17:00"} for d in range(1, 6)}, "6": None, "7": None}
PT, PELVIC = 1, 2
PRIYA, MARCUS, DANIEL, THAO, ALAN = 11, 12, 13, 14, 15


def row(tz: str = "America/New_York") -> dict:
    def clinic(cid, name, address, city, zip_code, hours, default, order):
        return {"id": cid, "name": name, "address_1": address, "city": city, "state": "CA",
                "zip": zip_code, "phone": "(949) 276-5401", "timezone": tz,
                "front_desk_hours": hours, "front_desk_last_call_minutes": 10,
                "is_default": default, "sort_order": order}

    def pair(clinic_id, service_id, therapist_id, name):
        return {"clinic_id": clinic_id, "service_id": service_id, "therapist_id": therapist_id,
                "display_name": name, "credentials": "PT"}

    return {
        "clinics": [
            clinic(101, "Laguna Niguel", "30100 Town Center Drive, Suite YZ", "Laguna Niguel",
                   "92677", LONG, True, 1),
            clinic(102, "Dana Point", "24582 Del Prado Avenue, Suite C", "Dana Point", "92629",
                   LONG, False, 2),
            clinic(103, "Mission Viejo", "24000 Alicia Parkway, Suite 27", "Mission Viejo", "92691",
                   SHORT, False, 3),
        ],
        "services": [
            {"id": PT, "name": "Physical Therapy", "aliases": ["ortho", "orthopedic", "pt"],
             "is_default": True, "stride_appointment_type_id": 1571, "duration_minutes": 60},
            {"id": PELVIC, "name": "Physical Therapy - Pelvic", "aliases": ["pelvic", "pelvic floor"],
             "is_default": False, "stride_appointment_type_id": 1570, "duration_minutes": 30},
        ],
        "pairs": [
            pair(101, PELVIC, PRIYA, "Priya Desai"), pair(101, PELVIC, MARCUS, "Marcus Hill"),
            *(pair(clinic_id, PT, tid, name) for clinic_id in (102, 103)
              for tid, name in ((DANIEL, "Daniel Blank"), (THAO, "Thao Nguyen"), (ALAN, "Alan Rome"))),
        ],
    }


def directory(tz: str = "America/New_York") -> Directory:
    return build_directory(1, row(tz))
