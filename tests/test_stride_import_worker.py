"""Stride importer rules that need no database (review 2026-12-01, items 3, 4 and 7)."""

import logging
import os
import time
from types import SimpleNamespace

import psycopg
import pytest

import rpt_agent.stride_import_worker as worker

GOOD = "patients_20261001100000.csv"


@pytest.fixture
def inbox(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "_logged_skips", worker.OrderedDict())
    folder = tmp_path / "incoming"
    folder.mkdir()
    settings = SimpleNamespace(stride_inbox_dir=folder, stride_file_settle_seconds=60)

    def drop(name, content=b"Id\n1\n", age_seconds=120):
        path = folder / name
        path.write_bytes(content)
        old = time.time() - age_seconds
        os.utime(path, (old, old))
        return path

    return SimpleNamespace(folder=folder, settings=settings, drop=drop, root=tmp_path)


def _ready(inbox):
    return [path.name for path in worker.ready_files(inbox.settings)]


# --- item 4: export names load; other names wait an hour, then go to error --


@pytest.mark.parametrize("name", [GOOD, "patients_20261001100000.CSV", "appointments_20261001100000.Csv"])
def test_export_name_is_picked_up_in_any_extension_case(inbox, name):
    inbox.drop(name)
    assert _ready(inbox) == [name]


@pytest.mark.parametrize("name", [
    "Testappointments_20261106152511.csv",  # Stride's own sample export (Nov 2026)
    "patients_20261001100000.csv.inprogress",
    "patients_2026100110000.csv",  # 13 digits
    "perform_demo_patients (1).csv",
    "patients_20261001100000.csv~",
    "tmp_patients_20261001100000.csv",
    "visits_20261001100000.csv",  # right shape, unknown type
])
def test_any_other_name_waits_an_hour_untouched_then_is_picked_up_for_error(inbox, name):
    # Never taken mid-upload, but never left unseen either (review of the fixes, 2026-12-01).
    inbox.drop(name, age_seconds=600)
    assert _ready(inbox) == []
    inbox.drop(name, age_seconds=worker.UNRECOGNIZED_SETTLE_SECONDS + 5)
    assert _ready(inbox) == [name]


@pytest.mark.parametrize("name", [
    "patients_20261001100000.csv.part", "patients_20261001100000.csv.filepart", "upload-4f2a.tmp",
    "patients_20261001100000.csv.uploading", ".patients_20261001100000.csv",
])
def test_upload_in_progress_and_hidden_names_are_never_picked_up(inbox, name):
    inbox.drop(name, age_seconds=7 * 86_400)
    assert _ready(inbox) == []


def test_inbox_scan_counts_every_kind_for_the_heartbeat(inbox):
    inbox.drop(GOOD)
    inbox.drop("Testappointments_20261106152511.csv")
    inbox.drop("patients_20261001110000.csv.part", age_seconds=7200)
    (inbox.folder / "notes_20261001100000.csv").symlink_to(inbox.root)
    scan = worker.scan_inbox(inbox.settings)
    assert [p.name for p, _ in scan.exports] == [GOOD]
    assert [p.name for p, _ in scan.unrecognized] == ["Testappointments_20261106152511.csv"]
    assert (len(scan.temporary), scan.unsafe) == (1, 1)


def test_unrecognized_names_are_logged_once_by_name(inbox, caplog):
    inbox.drop("patients_20261001100000.csv.inprogress")
    with caplog.at_level(logging.WARNING, logger=worker.__name__):
        worker.ready_files(inbox.settings)
        worker.ready_files(inbox.settings)
    logged = [r for r in caplog.records if r.getMessage() == "stride_file_name_unrecognized"]
    assert len(logged) == 1
    assert logged[0].details == {"file": "patients_20261001100000.csv.inprogress"}


def test_logged_names_are_bounded(inbox, monkeypatch):
    monkeypatch.setattr(worker, "LOGGED_NAMES_MAX", 3)
    for i in range(10):
        worker._log_skip_once("stride_file_name_unrecognized", f"junk{i}")
    assert list(worker._logged_skips) == [f"stride_file_name_unrecognized:junk{i}" for i in (7, 8, 9)]


# --- item 7: never follow a symlink, hard link or special file --------------


def test_symlink_with_an_export_name_is_skipped(inbox, caplog):
    secret = inbox.root / "secret.txt"
    secret.write_text("outside the inbox")
    (inbox.folder / GOOD).symlink_to(secret)
    with caplog.at_level(logging.WARNING, logger=worker.__name__):
        assert _ready(inbox) == []
    assert [r.getMessage() for r in caplog.records] == ["stride_file_unsafe_skipped"]


def test_hard_link_is_skipped(inbox):
    path = inbox.drop(GOOD)
    os.link(path, inbox.root / "second-name.csv")
    assert _ready(inbox) == []


def test_fifo_and_folder_are_skipped(inbox):
    os.mkfifo(inbox.folder / GOOD)
    (inbox.folder / "appointments_20261001100000.csv").mkdir()
    assert _ready(inbox) == []


def test_file_swapped_for_a_symlink_after_listing_is_not_opened_or_moved(inbox):
    secret = inbox.root / "secret.txt"
    secret.write_text("outside the inbox")
    link = inbox.folder / GOOD
    link.symlink_to(secret)
    with pytest.raises(worker.UnsafeInboxFile):
        worker._open_inbox_file(link)
    with pytest.raises(worker.UnsafeInboxFile):
        worker._scan(link)
    assert worker._move(link, inbox.root / "archive") is None
    assert link.is_symlink() and secret.read_text() == "outside the inbox"
    assert not (inbox.root / "archive").exists()


def test_process_file_skips_a_symlink_without_touching_the_database(inbox, monkeypatch):
    secret = inbox.root / "secret.txt"
    secret.write_text("Id\n1\n")
    link = inbox.folder / GOOD
    link.symlink_to(secret)

    def no_db(*args, **kwargs):
        raise AssertionError("the database must not be touched")

    monkeypatch.setattr(worker, "transaction", no_db)
    trace = SimpleNamespace(log=lambda *a, **k: None)
    settings = SimpleNamespace(**vars(inbox.settings), stride_max_file_mb=10)
    assert worker.process_file(link, settings, trace) == "skipped"
    assert link.is_symlink()


def test_plain_file_opens_normally(inbox):
    path = inbox.drop(GOOD, b"Id\n1\n")
    with worker._open_inbox_file(path, encoding="utf-8", newline="") as stream:
        assert stream.read() == "Id\n1\n"


# --- item 3: only a problem with the file counts as an attempt --------------


@pytest.mark.parametrize(("exc", "transient"), [
    (psycopg.OperationalError("server closed the connection"), True),  # no SQLSTATE: connection
    (psycopg.InterfaceError("connection already closed"), True),
    (psycopg.errors.AdminShutdown(), True),  # 57P01, database restarting
    (psycopg.errors.DeadlockDetected(), True),  # 40P01
    (psycopg.errors.LockNotAvailable(), True),  # 55P03
    (worker.WorkerStopping(), True),
    (psycopg.errors.ProgramLimitExceeded(), False),  # 54000 can be the file's own fault
    # Class 53 counts: a file that fills the disk must not refill it at every retry.
    (psycopg.errors.DiskFull(), False),  # 53100
    (psycopg.errors.OutOfMemory(), False),  # 53200
    (psycopg.errors.ConfigurationLimitExceeded(), False),  # 53400, temp_file_limit
    (psycopg.errors.InvalidTextRepresentation(), False),
    (psycopg.errors.UniqueViolation(), False),
    (ValueError("parser crashed"), False),
    (MemoryError(), False),
])
def test_only_database_outages_and_stops_are_transient(exc, transient):
    assert worker.is_transient(exc) is transient


def test_stop_signal_raises_only_inside_an_import(monkeypatch):
    monkeypatch.setattr(worker, "_stop_requested", False)
    monkeypatch.setattr(worker, "_in_import", False)
    worker._on_stop_signal(15, None)  # between files: just stop at the next safe point
    assert worker._stop_requested is True
    monkeypatch.setattr(worker, "_in_import", True)
    with pytest.raises(worker.WorkerStopping):
        worker._on_stop_signal(15, None)


def test_worker_stopping_is_never_swallowed_by_except_exception():
    assert not issubclass(worker.WorkerStopping, Exception)


def test_backoff_doubles_after_database_failures_and_is_capped():
    assert [worker.backoff_seconds(60, n) for n in (0, 1, 2, 3, 4, 5, 9)] == [60, 60, 120, 240, 480, 900, 900]


def test_two_give_backs_while_the_database_is_down_give_back_two(monkeypatch):
    monkeypatch.setattr(worker, "_pending_refunds", worker.Counter())
    saved = []
    down = {"now": True}

    class Conn:
        def execute(self, sql, params):
            saved.append(params)

    class Tx:
        def __enter__(self):
            if down["now"]:
                raise psycopg.OperationalError("connection refused")
            return Conn()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(worker, "transaction", Tx)
    worker._refund_attempt(7, "interrupted")
    worker._refund_attempt(7, "interrupted")
    assert worker._pending_refunds == {7: 2}
    down["now"] = False
    worker._flush_refunds()
    assert saved[0][0] == 2 and saved[0][2] == 7
    assert not worker._pending_refunds


def test_backoff_keeps_the_heartbeat_and_ends_when_the_database_answers(monkeypatch):
    monkeypatch.setattr(worker, "_stop_requested", False)
    monkeypatch.setattr(worker, "_sleep", lambda seconds: None)
    beats = []
    answers = iter([False, False, True])

    def heartbeat(settings, **details):
        beats.append(details["state"])
        return next(answers)

    monkeypatch.setattr(worker, "write_heartbeat", heartbeat)
    clock = iter(range(0, 10_000, 60))
    monkeypatch.setattr(worker.time, "monotonic", lambda: next(clock))
    assert worker.wait_for_database(SimpleNamespace(), 900) is True
    assert beats == ["waiting_for_database"] * 3


def test_backoff_runs_out_when_the_database_stays_down(monkeypatch):
    monkeypatch.setattr(worker, "_stop_requested", False)
    monkeypatch.setattr(worker, "_sleep", lambda seconds: None)
    monkeypatch.setattr(worker, "write_heartbeat", lambda settings, **details: False)
    clock = iter(range(0, 10_000, 60))
    monkeypatch.setattr(worker.time, "monotonic", lambda: next(clock))
    assert worker.wait_for_database(SimpleNamespace(), 300) is False


def test_loaded_at_is_when_the_load_finished_not_when_it_started():
    """SFTP test 2026-12-01: processed_at=now() stored the transaction's start time."""
    import inspect

    source = inspect.getsource(worker)
    assert "processed_at=clock_timestamp() where id=%s" in source
    assert "error=null,processed_at=now()" not in source
