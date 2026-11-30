"""Stride importer rules that need no database (review 2026-12-01, items 3, 4 and 7)."""

import logging
import os
import time
from types import SimpleNamespace

import psycopg
import pytest

import rpt_agent.stride_import_worker as worker

GOOD = "patients_20261001100000.csv"
REAL_CHANGED_AT = worker._changed_at


@pytest.fixture
def inbox(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "_logged_skips", worker.OrderedDict())
    monkeypatch.setattr(worker, "_loaded", {})
    monkeypatch.setattr(worker, "_crashes", worker.Counter())
    # Tests age a file with os.utime (mtime); ctime cannot be set, so most tests go by mtime. The
    # real rule (max of mtime and ctime) has its own tests below.
    monkeypatch.setattr(worker, "_changed_at", lambda info, now: min(info.st_mtime, now))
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


# --- breaker 2026-12-01 -------------------------------------------------------


def _settings(inbox):
    return SimpleNamespace(**vars(inbox.settings), stride_max_file_mb=10, stride_import_max_attempts=3,
                           stride_archive_dir=inbox.root / "archive", stride_error_dir=inbox.root / "error",
                           stride_practice_slug="test")


def _fake_load(monkeypatch, status="pending"):
    """process_file up to a successful load, with the database faked."""
    loads = []

    class Conn:
        def execute(self, sql, *args):
            return SimpleNamespace(fetchone=lambda: {"locked": True, "t": None})

    class Tx:
        def __enter__(self):
            return Conn()

        def __exit__(self, *exc):
            return False

    def fake_import(conn, path, *args):
        loads.append(path.read_bytes())
        return None, SimpleNamespace(row_count=1, applied=1, unchanged=0, issues=[]), {}

    monkeypatch.setattr(worker, "transaction", Tx)
    monkeypatch.setattr(worker, "_start_attempt",
                        lambda *a: {"id": 1, "status": status, "attempts": 1})
    monkeypatch.setattr(worker, "_import", fake_import)
    monkeypatch.setattr(worker, "replan_keap_since", lambda started_at: None)
    return loads


TRACE = SimpleNamespace(log=lambda *a, **k: None)


@pytest.mark.parametrize("status", ["pending", "processed"])  # a new load, or the same file again
def test_loaded_file_stays_in_the_inbox_until_it_settles(inbox, monkeypatch, status):
    """Item 3: an upload paused 70 s was loaded half way and moved; the rest was lost."""
    _fake_load(monkeypatch, status)
    settings = _settings(inbox)
    path = inbox.drop(GOOD)
    assert worker.process_file(path, settings, TRACE) in {"processed", "duplicate"}
    assert path.exists() and not settings.stride_archive_dir.exists()
    # Not waiting: not loaded again, not in the waiting count, does not hold back newer files.
    assert _ready(inbox) == []
    assert worker.scan_inbox(inbox.settings).settling == 1
    assert worker.scan_inbox(inbox.settings).exports == []
    worker._archive_settled(settings, time.time() + worker.LOADED_SETTLE_SECONDS - 5)
    assert path.exists()
    worker._archive_settled(settings, time.time() + worker.LOADED_SETTLE_SECONDS + 5)
    assert not path.exists()
    assert [p.name for p in settings.stride_archive_dir.rglob("*.csv")] == [GOOD]
    assert worker._loaded == {}


def test_file_that_changes_after_loading_loads_again(inbox, monkeypatch):
    loads = _fake_load(monkeypatch)
    settings = _settings(inbox)
    path = inbox.drop(GOOD, b"Id\n1\n")
    worker.process_file(path, settings, TRACE)
    with path.open("ab") as stream:  # the upload resumes
        stream.write(b"2\n")
    old = time.time() - 120
    os.utime(path, (old, old + 1))
    worker._archive_settled(settings, time.time() + worker.LOADED_SETTLE_SECONDS + 5)
    assert path.exists()  # changed: never archived before it loads again
    assert _ready(inbox) == [GOOD]
    worker.process_file(path, settings, TRACE)
    assert loads == [b"Id\n1\n", b"Id\n1\n2\n"]
    assert worker.scan_inbox(inbox.settings).settling == 1


def test_newer_file_loads_while_an_older_one_settles(inbox, monkeypatch):
    _fake_load(monkeypatch)
    settings = _settings(inbox)
    worker.process_file(inbox.drop(GOOD), settings, TRACE)
    newer = "patients_20261001110000.csv"
    inbox.drop(newer)
    assert _ready(inbox) == [newer]


def test_settling_file_left_after_a_restart_simply_loads_again(inbox, monkeypatch):
    _fake_load(monkeypatch)
    worker.process_file(inbox.drop(GOOD), _settings(inbox), TRACE)
    monkeypatch.setattr(worker, "_loaded", {})  # restart
    assert _ready(inbox) == [GOOD]


def test_young_file_cut_mid_row_waits_old_one_loads(inbox):
    inbox.drop(GOOD, b"Id,Name\n1,Doe\n2,Sm")
    assert _ready(inbox) == []
    inbox.drop(GOOD, b"Id,Name\n1,Doe\n2,Sm", age_seconds=worker.LOADED_SETTLE_SECONDS + 5)
    assert _ready(inbox) == [GOOD]  # a valid export without the final newline is not stuck


def test_age_is_from_ctime_when_the_uploader_sets_an_old_mtime(inbox, monkeypatch):
    """Item 1a: `put -p` with an old mtime skipped the 1-hour wait for an odd name."""
    monkeypatch.setattr(worker, "_changed_at", REAL_CHANGED_AT)
    inbox.drop("Patients_20261130210114.csv", age_seconds=86_400)
    inbox.drop(GOOD, age_seconds=86_400)
    assert _ready(inbox) == []  # just uploaded: ctime is now


def test_future_mtime_counts_as_now(inbox, monkeypatch):
    """Item 7c: a future mtime never loaded and showed -45203 waiting minutes."""
    monkeypatch.setattr(worker, "_changed_at", REAL_CHANGED_AT)
    path = inbox.drop(GOOD, age_seconds=-365 * 86_400)
    assert worker._oldest_minutes([path.lstat()]) >= 0
    assert [p.name for p in worker.ready_files(inbox.settings, time.time() + 120)] == [GOOD]


def _tick_fakes(monkeypatch, settings, outcomes):
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "write_heartbeat", lambda *a, **k: True)
    monkeypatch.setattr(worker, "_flush_refunds", lambda: None)
    monkeypatch.setattr(worker, "_stop_requested", False)

    class Conn:
        def execute(self, sql, *args):
            return SimpleNamespace(fetchone=lambda: {"locked": False, "id": 1, "timezone": "UTC"}, rowcount=1)

    class Tx:
        def __enter__(self):
            return Conn()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(worker, "transaction", Tx)
    seen = []

    def process(path, *args):
        seen.append(path.name)
        outcome = outcomes[path.name]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(worker, "process_file", process)
    return seen


def test_one_bad_file_does_not_stop_the_others(inbox, monkeypatch):
    """Items 7a/7b: an unexpected error on one file crashed every tick, forever."""
    settings = _settings(inbox)
    settings.stride_import_enabled = True
    bad, good = "patients_20261001100000.csv", "patients_20261001110000.csv"
    inbox.drop(bad)
    inbox.drop(good)
    seen = _tick_fakes(monkeypatch, settings, {bad: UnicodeEncodeError("utf-8", "x", 0, 1, "no"),
                                               good: "processed"})
    counts = worker.run_stride_import_tick()  # first crash: skipped, the next file still loads
    assert seen == [bad, good]
    assert counts["skipped"] == 1 and counts["processed"] == 1
    assert not settings.stride_error_dir.exists()
    counts = worker.run_stride_import_tick()  # same file crashes on a second tick: parked
    assert counts["failed"] == 1 and counts["processed"] == 1
    assert [p.name for p in settings.stride_error_dir.rglob("*.csv")] == [bad]
    assert worker._crashes == {}  # it left the inbox


def test_bad_file_that_cannot_be_moved_is_skipped(inbox, monkeypatch):
    settings = _settings(inbox)
    settings.stride_import_enabled = True
    inbox.drop(GOOD)
    _tick_fakes(monkeypatch, settings, {GOOD: ValueError("boom")})

    def cannot_move(path, folder):
        raise OSError("File name too long")

    monkeypatch.setattr(worker, "_move", cannot_move)
    worker._crashes[GOOD] = 1  # crashed on an earlier tick
    assert worker.run_stride_import_tick()["skipped"] == 1


def test_database_outage_on_a_file_still_stops_the_tick(inbox, monkeypatch):
    settings = _settings(inbox)
    settings.stride_import_enabled = True
    inbox.drop(GOOD)
    _tick_fakes(monkeypatch, settings, {GOOD: psycopg.OperationalError("connection refused")})
    with pytest.raises(psycopg.OperationalError):
        worker.run_stride_import_tick()
    assert (inbox.folder / GOOD).exists()


def test_invalid_utf8_name_is_saved_and_logged_safely(inbox, monkeypatch, caplog):
    """Item 7a: `patients_\\xff\\xfe_...csv` raised UnicodeEncodeError when saved."""
    name = os.fsdecode(b"patients_\xff\xfe_x.csv")
    assert worker._safe_name(name) == "patients_\\xff\\xfe_x.csv"
    saved = []

    class Conn:
        def execute(self, sql, params=None):
            saved.append(params)
            return SimpleNamespace(fetchone=lambda: {"id": 1, "timezone": "UTC"})

    class Tx:
        def __enter__(self):
            return Conn()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(worker, "transaction", Tx)
    settings = SimpleNamespace(stride_practice_slug="x")
    worker._reject_unregistered(settings, inbox.folder / name, "abc", 1, "unrecognized file name")
    assert saved[-1][1].encode("utf-8") == b"patients_\\xff\\xfe_x.csv"
    with caplog.at_level(logging.WARNING, logger=worker.__name__):
        worker._log_skip_once("stride_file_name_unrecognized", name)
    caplog.records[-1].details["file"].encode("utf-8")


def test_copy_name_of_a_255_byte_file_stays_within_255_bytes(inbox):
    """Item 7b: the second move needed `<stem>.1.csv`, too long, and every tick crashed."""
    name = "p" * 251 + ".csv"
    archive = inbox.root / "archive"
    for _ in range(3):
        worker._move(inbox.drop(name), archive)
    names = sorted(p.name for p in archive.rglob("*.csv"))
    assert len(names) == 3
    assert all(len(os.fsencode(n)) <= 255 and n.endswith(".csv") for n in names)
    assert worker._numbered("patients_1.csv", 2) == "patients_1.2.csv"


# --- review of the breaker fixes (2026-12-01) ----------------------------------


@pytest.mark.parametrize("exc", [
    RuntimeError("practice 'rpt' not found"),
    psycopg.errors.UndefinedTable(),
    psycopg.errors.UndefinedColumn(),
    psycopg.errors.DiskFull(),
    KeyError("id"),  # a bug, not the file
])
def test_setup_or_database_fault_stops_the_tick_and_parks_nothing(inbox, monkeypatch, exc):
    """b1b7a0a parked every inbox file in one tick when the fault was the setup, not the file."""
    settings = _settings(inbox)
    settings.stride_import_enabled = True
    names = ["patients_20261001100000.csv", "patients_20261001110000.csv"]
    for name in names:
        inbox.drop(name)
    seen = _tick_fakes(monkeypatch, settings, dict.fromkeys(names, exc))
    with pytest.raises(type(exc)):
        worker.run_stride_import_tick()
    assert seen == names[:1]
    assert sorted(p.name for p in inbox.folder.iterdir()) == names
    assert not settings.stride_error_dir.exists()


def test_at_most_one_file_is_parked_per_tick(inbox, monkeypatch):
    settings = _settings(inbox)
    settings.stride_import_enabled = True
    first, second, third = (f"patients_202610011{h}0000.csv" for h in (0, 1, 2))
    for name in (first, second, third):
        inbox.drop(name)
    seen = _tick_fakes(monkeypatch, settings, {first: ValueError("a"), second: OSError("b"), third: "processed"})
    worker._crashes.update({first: 1, second: 1})  # both crashed on an earlier tick
    with pytest.raises(OSError):
        worker.run_stride_import_tick()
    assert seen == [first, second]
    assert [p.name for p in settings.stride_error_dir.rglob("*.csv")] == [first]
    assert sorted(p.name for p in inbox.folder.iterdir()) == [second, third]


def test_bad_file_is_not_moved_when_its_record_cannot_be_saved(inbox, monkeypatch):
    settings = _settings(inbox)
    settings.stride_import_enabled = True
    inbox.drop(GOOD)
    _tick_fakes(monkeypatch, settings, {GOOD: ValueError("boom")})

    def record_fails(*args):
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(worker, "_record_crash", record_fails)
    worker._crashes[GOOD] = 1
    assert worker.run_stride_import_tick()["skipped"] == 1
    assert (inbox.folder / GOOD).exists() and not settings.stride_error_dir.exists()


@pytest.mark.parametrize(("pending_rows", "inserted"), [(1, False), (0, True)])
def test_crash_marks_the_pending_record_rejected(inbox, monkeypatch, pending_rows, inserted):
    """A crash after _start_attempt left the record 'pending' ("Loading") forever."""
    sql = []

    class Conn:
        def execute(self, text, params=None):
            sql.append(text)
            return SimpleNamespace(fetchone=lambda: {"id": 1, "timezone": "UTC"}, rowcount=pending_rows)

    class Tx:
        def __enter__(self):
            return Conn()

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(worker, "transaction", Tx)
    worker._record_crash(SimpleNamespace(stride_practice_slug="x"), inbox.drop(GOOD), "unexpected error: X",
                         "patients")
    assert any(t.startswith("update stride_import_files set status='rejected'") for t in sql)
    assert any(t.startswith("insert into stride_import_files") for t in sql) is inserted


def test_newer_export_waits_behind_an_older_one_cut_mid_row(inbox):
    """The no-newline guard skipped the older file and let a newer one load first."""
    inbox.drop("patients_20261001100000.csv", b"Id,Name\n1,Doe\n2,Sm")
    inbox.drop("appointments_20261001110000.csv")
    assert _ready(inbox) == []


def test_loaded_time_is_when_the_load_finished_not_the_ticks_start(inbox, monkeypatch):
    """An earlier 8-minute file in the same tick cut the settle period to 2 minutes."""
    _fake_load(monkeypatch)
    settings = _settings(inbox)
    settings.stride_import_enabled = True
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "write_heartbeat", lambda *a, **k: True)
    monkeypatch.setattr(worker, "_flush_refunds", lambda: None)
    monkeypatch.setattr(worker, "_stop_requested", False)
    monkeypatch.setattr(worker, "reconcile_leads", lambda *a: {})
    monkeypatch.setattr(worker, "_practice", lambda *a: {"id": 1, "timezone": "UTC"})
    path = inbox.drop(GOOD)
    start = time.time()
    clock = {"now": start + 480}  # the load finished 8 minutes after the tick started
    monkeypatch.setattr(worker.time, "time", lambda: clock["now"])
    worker.run_stride_import_tick(now=start)
    assert worker._loaded[GOOD][1] == start + 480
    clock["now"] = start + worker.LOADED_SETTLE_SECONDS + 5  # only 2 minutes after the load
    worker._archive_settled(settings)
    assert path.exists()
    clock["now"] = start + 480 + worker.LOADED_SETTLE_SECONDS + 5
    worker._archive_settled(settings)
    assert not path.exists()


def test_server_wide_error_never_empties_the_inbox_into_error(inbox, monkeypatch):
    """Too many open files / a permission problem hits every file: skip them, park none."""
    settings = _settings(inbox)
    settings.stride_import_enabled = True
    names = [f"patients_202610011{h}0000.csv" for h in (0, 1, 2)]
    for name in names:
        inbox.drop(name)
    seen = _tick_fakes(monkeypatch, settings, dict.fromkeys(names, OSError(24, "Too many open files")))
    assert worker.run_stride_import_tick()["skipped"] == 3
    assert seen == names and not settings.stride_error_dir.exists()


def test_a_file_that_loads_is_forgiven_its_earlier_crash(inbox, monkeypatch):
    settings = _settings(inbox)
    settings.stride_import_enabled = True
    inbox.drop(GOOD)
    outcomes = {GOOD: ValueError("once")}
    _tick_fakes(monkeypatch, settings, outcomes)
    worker.run_stride_import_tick()
    outcomes[GOOD] = "processed"
    worker.run_stride_import_tick()
    outcomes[GOOD] = ValueError("again")
    assert worker.run_stride_import_tick()["skipped"] == 1  # counted from one again, not parked
    assert not settings.stride_error_dir.exists()
