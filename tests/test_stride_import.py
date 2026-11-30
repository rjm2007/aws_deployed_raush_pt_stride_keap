"""Stride CSV parsing rules that need no database."""

from datetime import UTC, date, datetime

import pytest

from rpt_agent.services.stride_import import (
    StrideFileError,
    file_sort_key,
    is_cancelled,
    normalize_phone,
    parse_file_name,
    read_rows,
)


def test_file_name_gives_entity_and_export_time():
    entity, exported = parse_file_name("patients_20260409153530.csv")
    assert entity == "patients"
    assert exported == datetime(2026, 4, 9, 15, 35, 30, tzinfo=UTC)


def test_upper_case_extension_is_a_real_export():
    assert parse_file_name("patients_20260409153530.CSV")[0] == "patients"


@pytest.mark.parametrize(
    "name",
    [
        "perform_demo_patients (1).csv",  # the old sample export naming
        "patients_2026040915353.csv",  # 13 digits
        "visits_20260409153530.csv",  # unknown entity
        "patients_20261399153530.csv",  # month 13
        "patients_20260409153530.CSV.part",
    ],
)
def test_unusable_file_names_are_rejected(name):
    with pytest.raises(StrideFileError):
        parse_file_name(name)


def test_files_sort_oldest_export_first_then_parents_before_children():
    names = [
        "appointments_20260409160000.csv",
        "notes_20260409153530.csv",
        "patients_20260409160000.csv",
        "appointments_20260409153530.csv",
        "patients_20260409153530.csv",
        "locations_20260409153530.csv",
    ]
    assert sorted(names, key=file_sort_key) == [
        "locations_20260409153530.csv",
        "patients_20260409153530.csv",
        "appointments_20260409153530.csv",
        "notes_20260409153530.csv",
        "patients_20260409160000.csv",
        "appointments_20260409160000.csv",
    ]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("(561) 555-0100", "+15615550100"),
        ("561.555.0100", "+15615550100"),
        ("1-561-555-0100", "+15615550100"),
        ("+44 20 7946 0958", "+442079460958"),
        ("555-0100", None),  # too short to dial
        ("(061) 555-0100", None),  # US area codes never start with 0 or 1
        ("", None),
        (None, None),
    ],
)
def test_phone_numbers_become_e164(raw, expected):
    assert normalize_phone(raw) == expected


def test_missing_required_column_rejects_the_whole_file():
    content = b"Id,First Name,Last Name,Action\n1,A,B,Upsert\n"
    with pytest.raises(StrideFileError, match="Date Of Birth"):
        read_rows(content, "patients")


def test_empty_file_is_rejected():
    with pytest.raises(StrideFileError, match="empty"):
        read_rows(b"", "patients")


def test_byte_order_mark_and_windows_encoding_are_read():
    header = "Id,First Name,Last Name,Date Of Birth,Modified Date Time,Action\n"
    bom = ("﻿" + header + "1,Zoë,B,1990-01-01,2026-01-01 00:00:00,Upsert\n").encode()
    assert read_rows(bom, "patients")[0]["First Name"] == "Zoë"
    cp1252 = (header + "1,Zoë,B,1990-01-01,2026-01-01 00:00:00,Upsert\n").encode("cp1252")
    assert read_rows(cp1252, "patients")[0]["First Name"] == "Zoë"


def test_commas_and_quotes_inside_fields_stay_in_one_column():
    content = (
        b"Id,First Name,Last Name,Date Of Birth,Address 1,Modified Date Time,Action\n"
        b'1,A,"O""Neil, Jr",1990-01-01,"10 Main St, Apt 2",2026-01-01 00:00:00,Upsert\n'
    )
    row = read_rows(content, "patients")[0]
    assert row["Last Name"] == 'O"Neil, Jr'
    assert row["Address 1"] == "10 Main St, Apt 2"
    assert row["Action"] == "Upsert"


def test_cancel_statuses_cover_words_and_api_codes():
    assert all(is_cancelled(value) for value in ("Cancel", "Late Cancel", " cancel ", "A", "L"))
    assert not any(is_cancelled(value) for value in ("Unmarked", "Checked In", "No Show", None))


def test_date_only_values_stay_dates():
    # Guard: DOB must never shift a day through timezone handling.
    from rpt_agent.services.stride_import import _date

    assert _date("1985-04-12") == date(1985, 4, 12)


def test_each_entity_lists_exactly_the_columns_its_parser_returns():
    from zoneinfo import ZoneInfo

    from rpt_agent.services.stride_import import ENTITIES

    row = {"Date": "2026-01-01", "Start Time": "9:00 AM", "End Time": "10:00 AM"}
    for name, spec in ENTITIES.items():
        assert tuple(spec.columns(row, ZoneInfo("America/New_York"))) == spec.fields, name


# --- no patient data in row issues (review 2026-12-01, item 8) ---------------


def test_row_problem_names_the_column_never_the_value():
    from rpt_agent.services.stride_import import RowError, _date, _int, _timestamp

    with pytest.raises(RowError) as bad_int:
        _int("Jane Doe", "Patient Id")
    assert str(bad_int.value) == "not a whole number: Patient Id"
    with pytest.raises(RowError) as bad_date:
        _date("(555) 201-7777", "Date Of Birth")
    assert str(bad_date.value) == "invalid date: Date Of Birth"
    with pytest.raises(RowError) as bad_stamp:
        _timestamp("Jane", "Modified Date Time")
    assert "Jane" not in str(bad_stamp.value) and "Modified Date Time" in str(bad_stamp.value)


@pytest.mark.parametrize(("cell", "kept"), [
    ("1234", "1234"), (" 77 ", "77"), ("123456789", "123456789"), ("Doe", None), ("(555) 201-7777", None),
    ("1990-01-01", None), ("", None), (None, None), ("١٢٣", None),
    ("5552017777", None), ("15552017777", None),  # digits-only phones
    ("19800101", None), ("01011980", None), ("12311999", None),  # digits-only birthdays
])
def test_issue_keeps_only_a_numeric_record_id(cell, kept):
    from rpt_agent.services.stride_import import ApplyResult

    result = ApplyResult()
    result.issue(5, cell, "not a whole number: Id")
    assert result.issues == [{"row": 5, "stride_id": kept, "reason": "not a whole number: Id"}]


# --- breaker 2026-12-01 ---------------------------------------------------------


@pytest.mark.parametrize(("cell", "birthday"), [
    ("2025550123", ""), ("15552017777", ""), ("-5", ""),  # phones, not an id
    ("19800101", "1980-01-01"), ("01011980", "1980-01-01"),  # the row's own birthday
])
def test_phone_or_the_rows_birthday_in_the_id_column_is_a_row_issue(cell, birthday):
    """Item 5b: a birthday / phone in the patients Id loaded as the patient's Stride id."""
    from zoneinfo import ZoneInfo

    from rpt_agent.services.stride_import import ENTITIES, RowError, _parse_row

    for action in ("Upsert", "Delete"):
        row = {"Action": action, "Modified Date Time": "2026-01-01 10:00:00", "Id": cell,
               "Date Of Birth": birthday}
        with pytest.raises(RowError) as bad:
            _parse_row(ENTITIES["patients"], row, ZoneInfo("America/New_York"))
        assert str(bad.value) == "not a valid id: Id"


def test_birthday_in_a_cases_file_counts_too():
    from rpt_agent.services.stride_import import own_id_ok

    row = {"Id": "19800101", "Patient Date Of Birth": "1980-01-01"}
    assert own_id_ok(row, "Id") is False
    assert own_id_ok({**row, "Patient Date Of Birth": "1975-03-04"}, "Id") is True


@pytest.mark.parametrize(("cell", "row_extra"), [
    ("19800101", {}),  # date-like id, no birthday column (appointments)
    ("19800101", {"Date Of Birth": "1975-03-04"}),  # date-like id, another birthday
    ("12311999", {"Date Of Birth": "not a date"}),
])
def test_real_id_that_looks_like_a_date_still_loads(cell, row_extra):
    """Review of the fixes: a general date test refused real 8-digit ids forever (about 0.15%)."""
    from zoneinfo import ZoneInfo

    from rpt_agent.services.stride_import import ENTITIES, _parse_row

    row = {"Action": "Delete", "Modified Date Time": "2026-01-01 10:00:00", "Id": cell, **row_extra}
    assert _parse_row(ENTITIES["patients"], row, ZoneInfo("America/New_York"))[1]["stride_id"] == int(cell)


def test_real_id_still_loads():
    from zoneinfo import ZoneInfo

    from rpt_agent.services.stride_import import ENTITIES, _parse_row

    row = {"Action": "Delete", "Modified Date Time": "2026-01-01 10:00:00", "Id": "123456"}
    assert _parse_row(ENTITIES["patients"], row, ZoneInfo("America/New_York"))[1]["stride_id"] == 123456


def test_cut_off_row_keeps_no_id_in_its_issue():
    """Item 3b: the cut last row stored "99", a fragment of its id."""
    from rpt_agent.services.stride_import import issue_id

    assert issue_id({"Id": "99", "Name": None}, "Id") is None
    assert issue_id({"Id": "99", None: ["x"]}, "Id") is None
    assert issue_id({"Id": "996000001", "Name": "x"}, "Id") == "996000001"


@pytest.mark.parametrize(("entity", "status", "title"), [
    ("unknown", "rejected", "A file with an unrecognized name was not loaded"),
    ("patients", "rejected", "A patients file from Stride was not loaded"),
    ("appointments", "retrying", "A appointments file is being retried"),
])
def test_dashboard_title_for_a_file(entity, status, title):
    """Item 1b: "A unrecognized file file from Stride was not loaded"."""
    from rpt_agent.services.stride_sync_status import file_alert_title

    assert file_alert_title(entity, status) == title
