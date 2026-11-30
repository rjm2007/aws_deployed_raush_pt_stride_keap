"""Import Stride CSV exports dropped into the SFTP inbox.

Each tick: take every finished file (untouched for STRIDE_FILE_SETTLE_SECONDS,
temporary upload names ignored), oldest export first, and apply each one in a
single database transaction, so a file lands completely or not at all. Files
are streamed, never loaded whole, so memory stays flat for any size.

A loaded file stays in the inbox until it has not changed for
LOADED_SETTLE_SECONDS, then moves to archive; if it changes first (an upload
that only paused), it loads again (newer-wins makes that safe).

Only names shaped exactly `<type>_<YYYYMMDDHHMMSS>.csv` are picked up; any
other name (an upload still in progress, whatever Stride calls it) is left
alone and logged once. Symlinks, hard links and anything that is not a plain
file are never opened or moved.

Order is strict: if a file fails for a temporary reason, later files wait
behind it. A database outage or a stop (deploy, restart) is not the file's
fault: it is retried with backoff and never counted. A file that can never work
(unknown type, missing column, too many bad rows, too big, or
STRIDE_IMPORT_MAX_ATTEMPTS crashes while reading it) moves to the error folder
and the queue continues. After the files, Stride patients are reconciled with
our leads (link, booked, cancelled).

The worker also writes a heartbeat with what only it can see (files waiting,
disk space, progress on a long file); the dashboard turns that into alerts.

Separate process from the cadence worker so a large import never delays a call.
"""

from __future__ import annotations

import codecs
import hashlib
import logging
import os
import re
import shutil
import signal
import stat
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

from .config import Settings, get_settings
from .db import transaction
from .observability import WorkflowTrace, configure_logging
from .services.stride_import import (
    ENTITY_ORDER,
    StrideFileError,
    apply_file,
    file_sort_key,
    parse_file_name,
)
from .services.stride_leads import flag_unclear_deletes, reconcile_leads

SERVICE = "stride-worker"
# One importer at a time, even if a second container is started by mistake.
LOCK_SQL = "select pg_try_advisory_xact_lock(hashtext('rpt:stride-import')) as locked"
# Daniel (Stride) confirmed the export name: `<type>_<YYYYMMDDHHMMSS>.csv` (`.csv` in any case).
# Those load after STRIDE_FILE_SETTLE_SECONDS. Stride's temporary upload name is unknown, and a
# file moved to error mid-upload breaks Stride's final rename (review 2026-12-01, item 4), so any
# other name waits an hour untouched first, then goes to error as "unrecognized file name" so the
# dashboard shows it: a real file with a wrong name ("Testappointments_...", Stride's sample
# export) must never sit unseen (review of the fixes, 2026-12-01).
EXPORT_NAME = re.compile(r"^(?P<entity>[a-z_]+)_\d{14}\.(?i:csv)$")
UNRECOGNIZED_SETTLE_SECONDS = 3600
# Names that are only ever an upload in progress (WinSCP, FileZilla, scripts) or a hidden file:
# never moved, but counted in the heartbeat so a stuck upload is seen.
TEMPORARY_SUFFIXES = (".part", ".partial", ".tmp", ".filepart", ".uploading")
# An upload paused for 70 s under the final name was loaded half way and moved to archive; the
# rest of the upload went into the moved file and was lost (breaker, 2026-12-01, item 3). So a
# loaded file stays in the inbox until it has not changed (size, mtime, inode) for this long, and
# loads again if it changes. A file younger than this whose last byte is not a newline is still
# uploading; after this long it loads anyway (a valid export may lack the final newline).
LOADED_SETTLE_SECONDS = 600
# Longest file name the file system takes (bytes), for the `.N` copy names.
NAME_MAX_BYTES = 255
# Backoff after a database outage: poll interval doubled per failed tick, up to this. The
# heartbeat is still written every HEARTBEAT_SECONDS while waiting, and the wait ends as soon as
# the database answers.
MAX_BACKOFF_SECONDS = 900
HEARTBEAT_SECONDS = 60
# Postgres error classes that say nothing about the file: connection (08), transaction rollback /
# deadlock (40), operator intervention / shutdown (57), system (58), lock not available (55P03).
# Not here, so they count as an attempt: program limits (54, can be the file's own fault) and
# insufficient resources (53: disk full, out of memory, temp_file_limit). A file that fills the
# disk would otherwise refill it at every retry and starve calls and texts of writes; counted, it
# is parked in error after STRIDE_IMPORT_MAX_ATTEMPTS with a dashboard alert, and staff move it
# back once there is room.
TRANSIENT_SQLSTATE_CLASSES = ("08", "40", "57", "58")
TRANSIENT_SQLSTATES = ("55P03",)
# Names logged once per process; bounded so an uploader creating endless names cannot grow it.
LOGGED_NAMES_MAX = 500

_log = logging.getLogger(__name__)
# Unknown / unsafe names already logged by this process (log each once, not every minute).
_logged_skips: OrderedDict[str, None] = OrderedDict()
# Files loaded but still in the inbox: name -> (size, mtime_ns, inode) and when it loaded. In
# memory only: after a restart a file still in the inbox loads again, which is harmless.
_loaded: dict[str, tuple[tuple[int, int, int], float]] = {}
# Crashes per file name, one per tick at most (see run_stride_import_tick). In memory only.
_crashes: Counter[str] = Counter()
# A file is parked in error only after crashing on this many ticks: a server-wide problem (too
# many open files, a permission) must not empty the inbox into error (review, 2026-12-01).
CRASH_TICKS_BEFORE_PARKING = 2
# Attempts to give back (per import file id) that could not be saved while the database was down.
_pending_refunds: Counter[int] = Counter()
# Set by SIGTERM (docker stop, deploy). Inside an import it raises WorkerStopping so the
# transaction rolls back and the attempt is given back; elsewhere the loop stops at the next safe
# point.
_stop_requested = False
_in_import = False


class WorkerStopping(SystemExit):
    """The container is stopping (deploy, restart): not the file's fault.

    A SystemExit, so `except Exception` never swallows it and psycopg cancels the running query
    before the transaction rolls back.
    """


class UnsafeInboxFile(Exception):
    """A symlink, hard link or non-regular file: never opened, never moved."""


def _practice(conn, settings: Settings) -> dict[str, Any]:
    practice = conn.execute(
        "select p.id,coalesce(s.stride_location_timezone,p.timezone) as timezone "
        "from practices p left join practice_settings s on s.practice_id=p.id where p.slug=%s",
        (settings.stride_practice_slug,),
    ).fetchone()
    if not practice:
        raise RuntimeError(f"practice {settings.stride_practice_slug!r} not found")
    return practice


def _safe_name(name: str) -> str:
    """A file name that can always be logged and saved in Postgres.

    SFTP allows any bytes; an invalid UTF-8 name crashed every tick with UnicodeEncodeError
    (breaker, 2026-12-01, item 7a). Bad bytes become `\\xff`.
    """
    return os.fsencode(name).decode("utf-8", "backslashreplace")


def _signature(info: os.stat_result) -> tuple[int, int, int]:
    return (info.st_size, info.st_mtime_ns, info.st_ino)


def _changed_at(info: os.stat_result, now: float) -> float:
    """When the file last changed, by a clock the uploader cannot set.

    The uploader sets mtime (`put -p`): an old one skipped the 1-hour wait, a future one hid the
    file from the waiting alert (breaker, 2026-12-01, items 1a and 7c). ctime moves on every
    upload, rename and setstat. A future mtime is ignored (else the file would stay "just
    changed" until that date); a future ctime counts as now.
    """
    mtime = info.st_mtime if info.st_mtime <= now else info.st_ctime
    return min(max(mtime, info.st_ctime), now)


def _settling(name: str, info: os.stat_result) -> bool:
    loaded = _loaded.get(name)
    return loaded is not None and loaded[0] == _signature(info)


def _ends_with_newline(path: Path, size: int) -> bool:
    if size <= 0:
        return False
    try:
        with _open_inbox_file(path) as stream:
            stream.seek(size - 1)
            return stream.read(1) == b"\n"
    except (OSError, UnsafeInboxFile):
        return False


def _log_skip_once(event: str, name: str) -> None:
    name = _safe_name(name)
    key = f"{event}:{name}"
    if key in _logged_skips:
        _logged_skips.move_to_end(key)
        return
    _logged_skips[key] = None
    while len(_logged_skips) > LOGGED_NAMES_MAX:
        _logged_skips.popitem(last=False)
    # Name only: the content of a skipped file is never read.
    _log.warning(event, extra={"event": event, "details": {"file": name[:200]}})


def _is_plain_file(info: os.stat_result) -> bool:
    # A symlink (lstat sees the link), a FIFO / device / folder, or a file with a second hard
    # link could point the importer (root in its container) at a file outside the inbox
    # (review 2026-12-01, item 7).
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _is_known_type(name: str) -> bool:
    match = EXPORT_NAME.match(name)
    return bool(match and match["entity"] in ENTITY_ORDER)


def _is_temporary(name: str) -> bool:
    return name.startswith(".") or name.lower().endswith(TEMPORARY_SUFFIXES)


@dataclass
class InboxScan:
    exports: list[tuple[Path, os.stat_result]] = field(default_factory=list)  # known export names
    unrecognized: list[tuple[Path, os.stat_result]] = field(default_factory=list)  # error after 1 h
    temporary: list[os.stat_result] = field(default_factory=list)  # never moved
    settling: int = 0  # loaded, unchanged since, waiting for archive: not "waiting"
    unsafe: int = 0  # symlinks, hard links, FIFOs, folders: never opened or moved


def scan_inbox(settings: Settings) -> InboxScan:
    """Sort the inbox by lstat (never following a symlink); log each odd name once."""
    scan = InboxScan()
    inbox = settings.stride_inbox_dir
    try:
        names = sorted(os.listdir(inbox))
    except OSError:
        return scan
    for name in names:
        path = inbox / name
        try:
            info = path.lstat()
        except OSError:  # removed or renamed since the listing
            continue
        if not _is_plain_file(info):
            scan.unsafe += 1
            _log_skip_once("stride_file_unsafe_skipped", name)
        elif _is_known_type(name):
            if _settling(name, info):
                scan.settling += 1
            else:
                scan.exports.append((path, info))
        elif _is_temporary(name):
            scan.temporary.append(info)
        else:
            scan.unrecognized.append((path, info))
            _log_skip_once("stride_file_name_unrecognized", name)
    return scan


def ready_files(settings: Settings, now: float | None = None) -> list[Path]:
    now = time.time() if now is None else now
    scan = scan_inbox(settings)
    unrecognized_settle = max(settings.stride_file_settle_seconds, UNRECOGNIZED_SETTLE_SECONDS)
    files = []
    for path, info in sorted(scan.exports, key=lambda item: file_sort_key(item[0].name)):
        age = now - _changed_at(info, now)
        if age < settings.stride_file_settle_seconds:
            continue
        if age < LOADED_SETTLE_SECONDS and not _ends_with_newline(path, info.st_size):
            # Most likely cut mid-row: an upload that paused. Later exports wait behind it, so
            # oldest-first stays strict (review of the breaker fixes, 2026-12-01).
            break
        files.append(path)
    files += [path for path, info in scan.unrecognized if now - _changed_at(info, now) >= unrecognized_settle]
    return sorted(files, key=lambda path: file_sort_key(path.name))


def _archive_settled(settings: Settings, now: float | None = None) -> None:
    """Move loaded files that have not changed for LOADED_SETTLE_SECONDS to archive.

    Real time (not the tick's start): a file loaded late in a long tick must still settle the
    full period (review, 2026-12-01).
    """
    now = time.time() if now is None else now
    for name, (signature, loaded_at) in list(_loaded.items()):
        path = settings.stride_inbox_dir / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            del _loaded[name]
            continue
        except OSError:
            continue
        if _signature(info) != signature or now - loaded_at < LOADED_SETTLE_SECONDS:
            continue  # changed: it is loaded again first (scan_inbox lists it as waiting)
        del _loaded[name]
        try:
            _move(path, settings.stride_archive_dir)
        except OSError:  # left in the inbox: it loads again (duplicate) and is retried
            _log.warning("stride_file_not_moved", extra={"event": "stride_file_not_moved",
                                                         "details": {"file": _safe_name(name)[:200]}})


def _open_inbox_file(path: Path, **text_options: Any):
    """Open without following a symlink and re-check what was opened (it may have been swapped)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if path.is_symlink():
            raise UnsafeInboxFile(path.name) from exc
        raise
    try:
        if not _is_plain_file(os.fstat(fd)):
            raise UnsafeInboxFile(path.name)
        os.set_blocking(fd, True)
        return os.fdopen(fd, "r", **text_options) if text_options else os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _oldest_minutes(infos: list[os.stat_result]) -> float:
    now = time.time()
    oldest = min((_changed_at(info, now) for info in infos), default=None)
    return round((now - oldest) / 60, 1) if oldest else 0


def write_heartbeat(settings: Settings, **details: Any) -> bool:
    """Best effort: a heartbeat failure must never stop an import. True when it was saved."""
    scan = scan_inbox(settings)
    try:
        disk = shutil.disk_usage(settings.stride_inbox_dir)
        disk_free_percent = round(disk.free * 100 / disk.total, 1)
        disk_free_gb = round(disk.free / 1024**3, 2)
    except OSError:
        disk_free_percent = disk_free_gb = None
    payload = {
        "enabled": settings.stride_import_enabled,
        "inbox_waiting": len(scan.exports),
        "oldest_waiting_minutes": _oldest_minutes([info for _, info in scan.exports]),
        "inbox_settling": scan.settling,
        # Odd names and links, so the dashboard can show them (they never load silently).
        "inbox_unrecognized": len(scan.unrecognized),
        "oldest_unrecognized_minutes": _oldest_minutes([info for _, info in scan.unrecognized]),
        "inbox_temporary": len(scan.temporary),
        "oldest_temporary_minutes": _oldest_minutes(scan.temporary),
        "inbox_unsafe": scan.unsafe,
        "disk_free_percent": disk_free_percent,
        "disk_free_gb": disk_free_gb,
        "state": "idle",
        **details,
    }
    try:
        with transaction() as conn:
            conn.execute(
                "insert into service_heartbeats(service,last_seen_at,details) values(%s,now(),%s) "
                "on conflict(service) do update set last_seen_at=now(),details=excluded.details",
                (SERVICE, Jsonb(payload)),
            )
    except Exception:  # noqa: BLE001 - monitoring only
        logging.getLogger(__name__).warning("stride_heartbeat_failed", extra={"event": "stride_heartbeat_failed"})
        return False
    return True


def _scan(path: Path) -> tuple[str, str]:
    """Checksum and encoding in one streaming pass (never the whole file in memory)."""
    digest = hashlib.sha256()
    decoder = codecs.getincrementaldecoder("utf-8")()
    utf8 = True
    with _open_inbox_file(path) as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
            if utf8:
                try:
                    decoder.decode(chunk)
                except UnicodeDecodeError:
                    utf8 = False
    if utf8:
        try:
            decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            utf8 = False
    # Spreadsheet tools sometimes save Windows-1252; better than rejecting the file.
    return digest.hexdigest(), "utf-8-sig" if utf8 else "cp1252"


def _move(path: Path, folder: Path) -> Path | None:
    try:
        if not _is_plain_file(path.lstat()):
            # Swapped for a link since it was read: leave it (and whatever it points at) alone.
            _log_skip_once("stride_file_unsafe_skipped", path.name)
            return None
    except FileNotFoundError:
        return None
    target_dir = folder / datetime.now(UTC).strftime("%Y-%m-%d")
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / path.name
    counter = 1
    while target.exists():
        target = target_dir / _numbered(path.name, counter)
        counter += 1
    # A rename when inbox and archive share a disk; otherwise copy then delete.
    shutil.move(str(path), str(target))
    return target


def _numbered(name: str, counter: int) -> str:
    """`<stem>.<counter><suffix>`, the stem shortened so the name fits NAME_MAX_BYTES.

    A 255-byte name uploaded twice could not be moved (`OSError`) and stopped every tick
    (breaker, 2026-12-01, item 7b).
    """
    raw = os.fsencode(name)
    stem, dot, ext = raw.rpartition(b".")
    if not dot or not stem or len(ext) > 16:
        stem, ext = raw, b""
    else:
        ext = b"." + ext
    tag = f".{counter}".encode()
    return os.fsdecode(stem[: NAME_MAX_BYTES - len(tag) - len(ext)] + tag + ext)


def _start_attempt(
    settings: Settings, name: str, entity: str, exported_at, sha256: str, size: int
) -> dict[str, Any]:
    """Record the attempt before any work, in its own transaction.

    If the import then dies (out of memory, container killed), the attempt is
    already counted, so a poison file cannot block the queue forever.
    """
    with transaction() as conn:
        practice = _practice(conn, settings)
        return conn.execute(
            "insert into stride_import_files(practice_id,file_name,entity,exported_at,sha256,size_bytes,"
            "status,attempts,started_at) values(%s,%s,%s,%s,%s,%s,'pending',1,now()) "
            "on conflict(file_name,sha256) do update set "
            "attempts=stride_import_files.attempts+case when stride_import_files.status='processed' "
            " then 0 else 1 end,"
            "status=case when stride_import_files.status='processed' then 'processed' else 'pending' end,"
            "started_at=now() returning id,status,attempts",
            (practice["id"], _safe_name(name), entity, exported_at, sha256, size),
        ).fetchone()


def _refund_attempt(file_id: int, error: str) -> None:
    """Give back an attempt a temporary failure used (database outage, stop, another importer).

    Only crashes while reading the file may count towards STRIDE_IMPORT_MAX_ATTEMPTS: three
    database restarts during a long first load parked a good file and left a hole (review
    2026-12-01, item 3). If the database is still down, the refund waits in memory for the next
    tick.
    """
    _pending_refunds[file_id] += 1
    _save_refunds(file_id, error)


def _save_refunds(file_id: int, error: str) -> None:
    # A counter, not a flag: two failures while the database is down give back two attempts.
    count = _pending_refunds[file_id]
    try:
        with transaction() as conn:
            conn.execute(
                "update stride_import_files set attempts=greatest(attempts-%s,0),status='retrying',"
                "error=%s where id=%s and status<>'processed'",
                (count, error[:500], file_id),
            )
        del _pending_refunds[file_id]
    except Exception:  # noqa: BLE001 - database still down
        _log.warning("stride_attempt_refund_waiting", extra={"event": "stride_attempt_refund_waiting"})


def _flush_refunds() -> None:
    for file_id in sorted(_pending_refunds):
        _save_refunds(file_id, "import interrupted: database unavailable (not counted)")


def is_transient(exc: BaseException) -> bool:
    """True when the failure says nothing about the file (retry forever, never count it)."""
    if isinstance(exc, WorkerStopping):
        return True
    if isinstance(exc, psycopg.InterfaceError):
        return True  # connection closed / broken
    if isinstance(exc, psycopg.OperationalError):
        sqlstate = getattr(exc, "sqlstate", None)
        # No SQLSTATE: the connection itself failed (server gone, pool timeout).
        return sqlstate is None or sqlstate.startswith(TRANSIENT_SQLSTATE_CLASSES) or (
            sqlstate in TRANSIENT_SQLSTATES)
    return False


def _finish(file_id: int, status: str, error: str | None) -> None:
    with transaction() as conn:
        conn.execute(
            "update stride_import_files set status=%s,error=%s,processed_at=case when %s='rejected' "
            "then now() else processed_at end where id=%s",
            (status, error[:500] if error else None, status, file_id),
        )


def _reject_unregistered(
    settings: Settings, path: Path, sha256: str, size: int, reason: str, entity: str = "unknown"
) -> None:
    """A file we cannot even name gets a record so the dashboard can show it."""
    with transaction() as conn:
        practice = _practice(conn, settings)
        conn.execute(
            "insert into stride_import_files(practice_id,file_name,entity,sha256,size_bytes,status,attempts,"
            "error,started_at,processed_at) values(%s,%s,%s,%s,%s,'rejected',1,%s,now(),now()) "
            "on conflict(file_name,sha256) do update set status='rejected',error=excluded.error,"
            "attempts=stride_import_files.attempts+1,processed_at=now()",
            (practice["id"], _safe_name(path.name), entity, sha256, size, reason[:500]),
        )


def replan_keap_since(started_at) -> None:
    """After an import commits: re-plan every Keap row planned while it was running.

    Rows written by the import carry its START time; a Keap plan made before the commit missed
    them and would never look again (keap_desired._SELECT_ROWS). Clearing desired_at forces a
    fresh plan from the committed data.
    """
    if started_at is None:
        return
    try:
        with transaction() as conn:
            conn.execute(
                "update keap_sync set desired_at=null where desired_at>=%s and status<>'syncing'",
                (started_at,),
            )
    except Exception:  # noqa: BLE001 - the planner's grace period still catches most of these
        logging.getLogger(__name__).warning("keap_replan_failed", extra={"event": "keap_replan_failed"})


def _add_lead_counts(counts: dict[str, int], reconciled: dict[str, int]) -> None:
    # Reconcile runs after every file and once more at the end of the tick. Links, bookings and
    # flags happen once, so they add up; 'ambiguous' is how many are unresolved right now.
    for key, value in reconciled.items():
        name = f"leads_{key}"
        counts[name] = value if key == "ambiguous" else counts.get(name, 0) + value


def _import(conn, path: Path, settings: Settings, attempt, entity: str, encoding: str, progress):
    started_at = conn.execute("select now() as t").fetchone()["t"]
    # A very large file may take minutes; never cut it off half way.
    conn.execute("set local statement_timeout = 0")
    practice = _practice(conn, settings)
    with _open_inbox_file(path, encoding=encoding, errors="replace", newline="") as stream:
        result = apply_file(
            conn,
            entity,
            stream,
            practice_id=practice["id"],
            import_file_id=attempt["id"],
            timezone=practice["timezone"],
            max_bad_row_percent=settings.stride_max_bad_row_percent,
            min_bad_rows_to_reject=settings.stride_min_bad_rows_to_reject,
            progress=progress,
        )
    if result.unclear_delete_patients:
        flag_unclear_deletes(conn, practice["id"], result.unclear_delete_patients)
    # Link new patients to their leads in the same commit: an unlinked patient seen by
    # the Keap planner got its own Keap contact, a duplicate of the lead's, and both
    # rows froze in needs_review with no tags (demo, 2026-10-14).
    linked = reconcile_leads(conn, practice["id"])
    # clock_timestamp(): when the load finished; now() is the transaction's start, which showed a
    # 185k-row visits file as loaded 51 s before it was (SFTP test, 2026-12-01).
    conn.execute(
        "update stride_import_files set status='processed',row_count=%s,applied_count=%s,"
        "unchanged_count=%s,issue_count=%s,issues=%s,error=null,"
        "processed_at=clock_timestamp() where id=%s",
        (result.row_count, result.applied, result.unchanged, len(result.issues),
         Jsonb(result.issues[:500]), attempt["id"]),
    )
    return started_at, result, linked


def _count_failure(path: Path, settings: Settings, trace: WorkflowTrace, attempt, exc: Exception) -> str:
    """A crash while reading this file (not the database): counts towards the attempts limit."""
    # Type only: a database error message can quote patient values.
    error = f"import failed: {type(exc).__name__}"
    final = attempt["attempts"] >= settings.stride_import_max_attempts
    try:
        _finish(attempt["id"], "rejected" if final else "retrying", error)
    except Exception:  # noqa: BLE001 - database down after all; the attempt is already counted
        _log.warning("stride_file_status_not_saved", extra={"event": "stride_file_status_not_saved"})
    trace.log("stride_file_failed", logging.ERROR, file=_safe_name(path.name), attempts=attempt["attempts"],
              error_category=type(exc).__name__)
    if final:
        _move(path, settings.stride_error_dir)
        return "failed"
    return "retry"


def process_file(
    path: Path, settings: Settings, trace: WorkflowTrace, counts: dict[str, int] | None = None
) -> str:
    global _in_import
    name = _safe_name(path.name)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "gone"
    if not _is_plain_file(info):
        _log_skip_once("stride_file_unsafe_skipped", path.name)
        return "skipped"
    size = info.st_size
    if size > settings.stride_max_file_mb * 1024 * 1024:
        reason = f"file is larger than {settings.stride_max_file_mb} MB"
        _reject_unregistered(settings, path, f"size:{size}", size, reason)
        _move(path, settings.stride_error_dir)
        trace.log("stride_file_rejected", logging.WARNING, file=name, reason=reason)
        return "rejected"
    try:
        sha256, encoding = _scan(path)
    except UnsafeInboxFile:
        _log_skip_once("stride_file_unsafe_skipped", path.name)
        return "skipped"
    except FileNotFoundError:
        return "gone"
    try:
        entity, exported_at = parse_file_name(path.name)
    except StrideFileError as exc:
        _reject_unregistered(settings, path, sha256, size, str(exc))
        _move(path, settings.stride_error_dir)
        trace.log("stride_file_rejected", logging.WARNING, file=name, reason=str(exc))
        return "rejected"

    attempt = _start_attempt(settings, path.name, entity, exported_at, sha256, size)
    if attempt["status"] == "processed":
        _remember_loaded(path, info)
        return "duplicate"
    if attempt["attempts"] > settings.stride_import_max_attempts:
        _finish(attempt["id"], "rejected", "gave up after repeated failures")
        _move(path, settings.stride_error_dir)
        return "failed"

    def progress(rows: int) -> None:
        write_heartbeat(settings, state="importing", current_file=name, rows_read=rows)

    started_at = None
    locked = False
    try:
        try:
            _in_import = True
            if _stop_requested:
                raise WorkerStopping
            with transaction() as conn:
                if not conn.execute(LOCK_SQL).fetchone()["locked"]:
                    locked = True
                else:
                    started_at, result, linked = _import(
                        conn, path, settings, attempt, entity, encoding, progress
                    )
        finally:
            _in_import = False
    except UnsafeInboxFile:
        _refund_attempt(attempt["id"], "file is not a plain file (skipped)")
        _log_skip_once("stride_file_unsafe_skipped", path.name)
        return "skipped"
    except StrideFileError as exc:
        # Retrying cannot fix a missing column or a file full of bad rows: park it.
        _finish(attempt["id"], "rejected", str(exc))
        _move(path, settings.stride_error_dir)
        trace.log("stride_file_rejected", logging.WARNING, file=name, reason=str(exc))
        return "rejected"
    except BaseException as exc:
        if not is_transient(exc):
            if not isinstance(exc, Exception):
                raise  # KeyboardInterrupt and friends: nothing to save
            return _count_failure(path, settings, trace, attempt, exc)
        # Database outage or a stop: the transaction rolled back, nothing is saved, the file
        # stays first in line and the attempt is given back.
        stopping = isinstance(exc, WorkerStopping)
        reason = "import interrupted: worker stopping" if stopping else (
            f"import interrupted: {type(exc).__name__} (database unavailable, not counted)")
        _refund_attempt(attempt["id"], reason)
        trace.log("stride_file_interrupted", logging.ERROR, file=name,
                  error_category=type(exc).__name__)
        if stopping:
            raise
        return "waiting"
    if locked:
        _refund_attempt(attempt["id"], "another importer is running")
        return "locked"
    if counts is not None:
        _add_lead_counts(counts, linked)
    replan_keap_since(started_at)
    trace.log(
        "stride_file_processed",
        file=name,
        entity=entity,
        rows=result.row_count,
        applied=result.applied,
        unchanged=result.unchanged,
        issues=len(result.issues),
    )
    _remember_loaded(path, info)
    return "processed"


def _remember_loaded(path: Path, info: os.stat_result) -> None:
    """Keep a loaded file in the inbox until it settles (_archive_settled), by its state before
    the load: a file still growing during the load counts as changed and loads again.

    Loaded-at is the real time the load finished, not the tick's start: an earlier 8-minute file
    in the same tick would otherwise cut the settle period to 2 minutes (review, 2026-12-01)."""
    _loaded[path.name] = (_signature(info), time.time())


def is_file_fault(exc: BaseException) -> bool:
    """True only for an error that comes from this one file (its bytes, its name, moving it).

    Anything else (practice missing, a missing table or column, disk full, a bug) would park
    every file in the inbox in one tick, with no record the dashboard could show: the tick stops
    instead and the files wait (review of the breaker fixes, 2026-12-01).
    """
    if isinstance(exc, psycopg.Error):
        # Plain data errors only (a value Postgres refuses); not setup, not class 53.
        return isinstance(exc, (psycopg.DataError, psycopg.IntegrityError))
    return isinstance(exc, (OSError, ValueError))  # ValueError covers UnicodeError


def _park_crashed(path: Path, settings: Settings, trace: WorkflowTrace, exc: Exception) -> str:
    """An unexpected error on one file: log it, park it in error, let the tick go on.

    Without this, one odd file (invalid UTF-8 name, name too long to move) crashed every tick
    and every later file waited forever (breaker, 2026-12-01, items 7a and 7b).
    """
    name = _safe_name(path.name)
    # Type only: an error message can quote patient values.
    trace.log("stride_file_crashed", logging.ERROR, file=name, error_category=type(exc).__name__)
    match = EXPORT_NAME.match(path.name)
    entity = match["entity"] if match and match["entity"] in ENTITY_ORDER else "unknown"
    try:
        _record_crash(settings, path, f"unexpected error: {type(exc).__name__}", entity)
    except Exception:  # noqa: BLE001 - no record: never move a file the dashboard cannot show
        _log.warning("stride_file_status_not_saved", extra={"event": "stride_file_status_not_saved"})
        return "skipped"
    try:
        if _move(path, settings.stride_error_dir) is None:
            return "skipped"
    except OSError:
        _log.warning("stride_file_not_moved", extra={"event": "stride_file_not_moved",
                                                     "details": {"file": name[:200]}})
        return "skipped"
    return "failed"


def _record_crash(settings: Settings, path: Path, reason: str, entity: str) -> None:
    """Mark the file rejected: its record left 'pending' ("Loading") by _start_attempt, or a new one."""
    size = path.lstat().st_size
    with transaction() as conn:
        practice = _practice(conn, settings)
        updated = conn.execute(
            "update stride_import_files set status='rejected',error=%s,processed_at=now() "
            "where practice_id=%s and file_name=%s and status in ('pending','retrying')",
            (reason[:500], practice["id"], _safe_name(path.name)),
        ).rowcount
    if not updated:
        _reject_unregistered(settings, path, f"error:{size}", size, reason, entity)


def run_stride_import_tick(now: float | None = None) -> dict[str, int]:
    settings = get_settings()
    counts: dict[str, int] = {}
    if not settings.stride_import_enabled:
        write_heartbeat(settings)
        return counts
    trace = WorkflowTrace("stride_import_tick", SERVICE, uuid4().hex)
    write_heartbeat(settings)
    _flush_refunds()
    parked = False
    for path in ready_files(settings, now):
        if _stop_requested:
            break
        try:
            outcome = process_file(path, settings, trace, counts)
        except Exception as exc:
            # Not this file's fault (database down, setup, disk full, a bug): stop the tick, the
            # files wait (normal failure / backoff path).
            if not is_file_fault(exc):
                raise
            _crashes[path.name] += 1
            if _crashes[path.name] < CRASH_TICKS_BEFORE_PARKING:
                # First time: skip it this tick, the next files still load.
                trace.log("stride_file_crashed", logging.WARNING, file=_safe_name(path.name),
                          error_category=type(exc).__name__)
                outcome = "skipped"
            elif parked:
                raise  # a second file to park in one tick: stop the tick
            else:
                parked = True
                outcome = _park_crashed(path, settings, trace, exc)
        if outcome in {"processed", "duplicate"}:
            _crashes.pop(path.name, None)
        counts[outcome] = counts.get(outcome, 0) + 1
        if outcome in {"retry", "locked", "waiting"}:
            # Strict order: later exports wait until this one lands or is parked.
            break
    _archive_settled(settings)
    for name in list(_crashes):  # forget files that left the inbox
        if not (settings.stride_inbox_dir / name).exists():
            del _crashes[name]
    reconciled_at = None
    with transaction() as conn:
        if conn.execute(LOCK_SQL).fetchone()["locked"]:
            reconciled_at = conn.execute("select now() as t").fetchone()["t"]
            _add_lead_counts(counts, reconcile_leads(conn, _practice(conn, settings)["id"]))
    replan_keap_since(reconciled_at)
    write_heartbeat(settings, last_tick=counts)
    trace.complete(**counts)
    return counts


def main() -> None:
    configure_logging(SERVICE)
    settings = get_settings()
    errors = settings.runtime_errors(SERVICE)
    if errors:
        raise RuntimeError("; ".join(errors))
    logging.getLogger(__name__).info(
        "stride_worker_started",
        extra={"event": "stride_worker_started", "details": {"enabled": settings.stride_import_enabled}},
    )
    signal.signal(signal.SIGTERM, _on_stop_signal)
    failures = 0
    while not _stop_requested:
        started = time.monotonic()
        try:
            counts = run_stride_import_tick()
            failures = failures + 1 if counts.get("waiting") else 0
        except WorkerStopping:
            break
        except Exception as exc:  # noqa: BLE001 - log and keep the loop running
            failures = failures + 1 if is_transient(exc) else 0
            _log.exception("stride_worker_tick_failed", extra={"event": "stride_worker_tick_failed"})
        poll = settings.stride_import_poll_seconds
        wait = backoff_seconds(poll, failures) - (time.monotonic() - started)
        if failures > 1:
            if wait_for_database(settings, wait):
                failures = 0  # the database answers again: back to the normal poll
        else:
            _sleep(wait)
    _log.info("stride_worker_stopped", extra={"event": "stride_worker_stopped"})


def wait_for_database(settings: Settings, seconds: float) -> bool:
    """Back off after database failures, but keep the dashboard told and stop early.

    Writes a heartbeat (state `waiting_for_database`) every HEARTBEAT_SECONDS, so the dashboard
    never says "import stopped" while the worker is only waiting, and returns True as soon as one
    is saved (the database answers): the next tick runs right away.
    """
    deadline = time.monotonic() + max(0.0, seconds)
    retry_at = datetime.now(UTC).timestamp() + max(0.0, seconds)
    while not _stop_requested and time.monotonic() < deadline:
        _sleep(min(HEARTBEAT_SECONDS, deadline - time.monotonic()))
        if _stop_requested:
            break
        if write_heartbeat(settings, state="waiting_for_database",
                           retry_at=datetime.fromtimestamp(retry_at, UTC).isoformat()):
            return True
    return False


def backoff_seconds(poll_seconds: int, failures: int) -> float:
    """Normal poll; after database failures in a row, wait longer (doubling, capped)."""
    if failures <= 1:
        return poll_seconds
    return min(poll_seconds * 2 ** (failures - 1), max(poll_seconds, MAX_BACKOFF_SECONDS))


def _sleep(seconds: float) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    while not _stop_requested and time.monotonic() < deadline:
        time.sleep(min(1.0, deadline - time.monotonic()))


def _on_stop_signal(signum, frame) -> None:
    global _stop_requested
    _stop_requested = True
    if _in_import:
        raise WorkerStopping


if __name__ == "__main__":
    main()
