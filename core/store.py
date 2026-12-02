"""File-based JSON store for runs and cases (shared by the web app and the MCP server)."""
import json
import os
import re
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from core import config
from core.errors import AppError

_ID_RE = re.compile(r"^[0-9a-f]{10}$")
_LIMITS = {"cases": lambda: config.MAX_CASES, "runs": lambda: config.MAX_RUNS}
_LOCK_STALE_S = 30


def _dir(kind: str):
    path = config.DATA_DIR / kind
    path.mkdir(parents=True, exist_ok=True)
    return path


def new_id() -> str:
    return uuid.uuid4().hex[:10]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def save(kind: str, obj: dict) -> None:
    path = _dir(kind) / f"{obj['id']}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    for attempt in range(100):
        try:
            tmp.replace(path)
            break
        except PermissionError:            # Windows: a concurrent reader still has the target open
            if attempt == 99:
                raise
            time.sleep(0.01)
    _prune(kind)


def load(kind: str, obj_id: str) -> dict:
    if not _ID_RE.match(obj_id or ""):
        raise AppError(f"Invalid {kind[:-1]} id.")
    path = _dir(kind) / f"{obj_id}.json"
    if not path.exists():
        raise AppError(f"{kind[:-1].capitalize()} {obj_id} not found.")
    return json.loads(path.read_text(encoding="utf-8"))


def _by_mtime(kind: str) -> list:
    """Stored files, newest first. A file pruned by a concurrent request/process is skipped."""
    stamped = []
    for p in _dir(kind).glob("*.json"):
        try:
            stamped.append((p.stat().st_mtime, p))
        except FileNotFoundError:
            continue
    return [p for _, p in sorted(stamped, key=lambda t: t[0], reverse=True)]


def list_all(kind: str) -> list[dict]:
    """All stored objects, newest first."""
    out = []
    for p in _by_mtime(kind):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except FileNotFoundError:
            continue
    return out


@contextmanager
def locked(kind: str, obj_id: str):
    """Exclusive access to one object across threads *and* processes (gunicorn workers, MCP server),
    using an O_EXCL lock file. A lock file older than _LOCK_STALE_S (crashed holder) is removed."""
    lock_path = _dir(kind) / f"{obj_id}.lock"
    deadline = time.time() + 2 * _LOCK_STALE_S
    while True:
        try:
            os.close(os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            break
        except (FileExistsError, PermissionError):     # PermissionError: Windows, delete still pending
            if time.time() > deadline:
                raise
            try:
                if time.time() - lock_path.stat().st_mtime > _LOCK_STALE_S:
                    lock_path.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                continue
            time.sleep(0.02)
    try:
        yield
    finally:
        lock_path.unlink(missing_ok=True)


def update(kind: str, obj_id: str, change) -> dict:
    """Load the object fresh, apply `change(obj)`, save it, all under `locked`. Avoids lost updates."""
    with locked(kind, obj_id):
        obj = load(kind, obj_id)
        change(obj)
        save(kind, obj)
        return obj


def _prune(kind: str) -> None:
    for old in _by_mtime(kind)[_LIMITS[kind]():]:
        old.unlink(missing_ok=True)
