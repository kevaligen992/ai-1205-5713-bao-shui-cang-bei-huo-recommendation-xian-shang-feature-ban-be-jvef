"""SQLite WAL persistence, atomic JSON serialization, and read-only path fallback."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def parse_utc_timestamp(raw_ts: str) -> datetime:
    """Parse an ISO-8601 timestamp with Z or numeric offset into UTC."""
    text = raw_ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted with trailing Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_digest(payload: Any) -> str:
    """Compute deterministic SHA-256 hex digest for JSON-serializable objects."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def load_json_file(path: Path | str) -> Any:
    """Read and decode a UTF-8 JSON file."""
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def write_atomic_json(path: Path | str, payload: Any) -> Path:
    """Atomically write JSON payload to target path via temp file and os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return target


def _probe_writable_dir(candidate: Path) -> bool:
    """Check whether candidate directory can be created and written to."""
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        fd, probe_path = tempfile.mkstemp(prefix=".rw_probe_", dir=str(candidate))
        os.close(fd)
        os.unlink(probe_path)
        return True
    except OSError:
        return False


def resolve_writable_state_dir(preferred: Path | str | None = None) -> Path:
    """Resolve a writable state directory with automatic temp fallback for read-only mounts."""
    candidates: list[Path] = []
    env_dir = os.environ.get("CUSTOMS_BOND_STATE_DIR")
    if preferred is not None:
        candidates.append(Path(preferred))
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.append(Path.cwd() / ".state")
    candidates.append(Path(tempfile.gettempdir()) / "customs_bond_feats_state")

    for candidate in candidates:
        if _probe_writable_dir(candidate):
            return candidate
    raise PermissionError("No writable state directory available")


class BondSQLiteStore:
    """Lightweight SQLite WAL store with automatic writable-dir fallback."""

    def __init__(self, db_path: Path | str | None = None, state_dir: Path | str | None = None) -> None:
        if db_path is not None and str(db_path) == ":memory:":
            self.db_path = Path(":memory:")
            self.state_dir = resolve_writable_state_dir(state_dir)
            self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._memory_conn.row_factory = sqlite3.Row
            return

        self._memory_conn = None
        if db_path is not None:
            requested = Path(db_path)
            if not requested.is_absolute() and requested.parent == Path("."):
                self.state_dir = resolve_writable_state_dir(state_dir)
                self.db_path = self.state_dir / requested.name
            elif _probe_writable_dir(requested.parent):
                self.state_dir = requested.parent
                self.db_path = requested
            else:
                self.state_dir = resolve_writable_state_dir(state_dir)
                self.db_path = self.state_dir / requested.name
        else:
            self.state_dir = resolve_writable_state_dir(state_dir)
            self.db_path = self.state_dir / "customs_bond_state.db"

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Yield a SQLite connection configured with WAL journal mode and foreign keys."""
        if self._memory_conn is not None:
            yield self._memory_conn
            return

        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
        finally:
            conn.close()

    def current_journal_mode(self) -> str:
        """Inspect active SQLite journal mode."""
        with self.connect() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"
