import errno
import sys
from importlib import import_module
from types import TracebackType
from typing import BinaryIO
from uuid import UUID

from devpilot.config import PROJECT_ROOT, Settings


class ProcessLock:
    """Hold a local filesystem lock until the execution exits; never unlink a lock file."""

    def __init__(self, settings: Settings, rid: UUID, *, child: bool = False):
        root = settings.execution_lock_root
        self.path = (root if root.is_absolute() else PROJECT_ROOT / root) / (
            str(rid) + (".mcp.lock" if child else ".lock")
        )
        self.file: BinaryIO | None = None
        self.companion = None if child else ProcessLock(settings, rid, child=True)

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        try:
            if sys.platform == "win32":
                import msvcrt

                if self.path.stat().st_size == 0:
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl = import_module("fcntl")
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            handle.close()
            if error.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                return False
            raise
        self.file = handle
        if self.companion:
            if not self.companion.acquire():
                self.close()
                return False
            self.companion.close()
        return True

    def close(self) -> None:
        if self.file:
            self.file.close()
            self.file = None

    def __enter__(self) -> "ProcessLock":
        if not self.acquire():
            raise BlockingIOError("Execution process still holds its lock")
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()
