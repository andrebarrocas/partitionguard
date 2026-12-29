"""Inspect a private ledger copy without migrating or journaling the source."""

import fcntl
import os
import sqlite3
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from .ledger import Ledger, LedgerError, private_file

MAX_SNAPSHOT_BYTES = 256 * 1024**2


class InspectionUnavailable(LedgerError):
    """The source cannot be copied safely without interfering with its controller."""


def _regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stream = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        stream.close()
        raise InspectionUnavailable("Inspection requires regular local files")
    return stream


@contextmanager
def inspect_ledger(path, *, secure=False):
    """Hold a cooperative shared lock and read a snapshot, including pending WAL.

    SQLite may create shared-memory files even for a mode=ro WAL connection.
    Open only the private copy so that inspecting a v0 ledger cannot migrate it
    or create source sidecars. Never initialize a missing source or lock file.
    """
    raw = Path(path).expanduser()
    if raw.is_symlink():
        raise InspectionUnavailable("Inspection does not follow ledger symlinks")
    source = raw.resolve()
    lock_path = source.with_suffix(source.suffix + ".lock")
    with ExitStack() as stack:
        if secure:
            directory = source.parent.stat()
            if directory.st_uid != os.geteuid() or directory.st_mode & 0o077:
                raise InspectionUnavailable("Controlled ledger directory must be private")
            for candidate in (
                source,
                lock_path,
                Path(str(source) + "-wal"),
                Path(str(source) + "-shm"),
            ):
                private_file(candidate)
        try:
            lock = stack.enter_context(_regular(lock_path))
        except FileNotFoundError:
            raise InspectionUnavailable("The existing controller lock file is required") from None
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise InspectionUnavailable("A controller holds the ledger lock") from None
        stack.callback(fcntl.flock, lock.fileno(), fcntl.LOCK_UN)
        directory = Path(stack.enter_context(TemporaryDirectory(prefix="partitionguard-inspect-")))
        copy = directory / "ledger.sqlite"
        remaining = MAX_SNAPSHOT_BYTES
        for suffix in ("", "-wal", "-journal"):
            try:
                stream = _regular(Path(str(source) + suffix))
            except FileNotFoundError:
                if suffix:
                    continue
                raise
            with stream:
                if os.fstat(stream.fileno()).st_size > remaining:
                    raise InspectionUnavailable("Ledger snapshot exceeds the inspection byte limit")
                destination = Path(str(copy) + suffix)
                fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as output:
                    while chunk := stream.read(min(1024**2, remaining + 1)):
                        remaining -= len(chunk)
                        if remaining < 0:
                            raise InspectionUnavailable(
                                "Ledger snapshot exceeds the inspection byte limit"
                            )
                        output.write(chunk)
        connection = sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True)
        stack.callback(connection.close)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        if connection.execute("PRAGMA user_version").fetchone()[0] not in {0, 1}:
            raise InspectionUnavailable("Unsupported ledger schema version")
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise sqlite3.DatabaseError("Ledger integrity check failed")
        journal = Ledger.__new__(Ledger)
        journal.path = source
        journal.connection = connection
        yield journal
