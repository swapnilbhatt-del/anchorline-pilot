"""Persist local state (SQLite DB + rules.yaml) to Postgres, for hosts without a persistent disk.

Render's free web service has an ephemeral filesystem, so the worker uploads a compressed SQLite
backup and the versioned rules file every couple of minutes (and on shutdown); `restore` runs
before anything starts. Alpaca remains the source of truth for orders and positions, and the
startup reconcile (client_order_id lookups) covers anything newer than the last snapshot.

Safety: a snapshot is only uploaded after this container has either restored the remote copy or
confirmed there is none. A boot that cannot reach Postgres exits instead of starting empty, so an
empty database can never overwrite the real one.

    python -m anchorline.statesync restore
    python -m anchorline.statesync snapshot
"""
from __future__ import annotations

import gzip
import hashlib
import logging
import os
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("anchorline.statesync")
MARKER = ".state-restored"
DDL = ("CREATE TABLE IF NOT EXISTS anchorline_state (name TEXT PRIMARY KEY, ts TIMESTAMPTZ NOT NULL,"
       " sha256 TEXT NOT NULL, data BYTEA NOT NULL)")


class Store:
    """Postgres-backed blob store. `connect` is injectable for tests."""

    def __init__(self, url: str, connect=None):
        self.url = url
        self._connect = connect

    def _conn(self):
        if self._connect:
            return self._connect()
        import psycopg
        return psycopg.connect(self.url, connect_timeout=15, autocommit=True)

    def get(self, name: str) -> bytes | None:
        with self._conn() as c:
            c.execute(DDL)
            row = c.execute("SELECT data FROM anchorline_state WHERE name=%s", (name,)).fetchone()
            return bytes(row[0]) if row else None

    def put(self, name: str, data: bytes, sha: str) -> None:
        with self._conn() as c:
            c.execute(DDL)
            c.execute("INSERT INTO anchorline_state(name, ts, sha256, data) VALUES (%s,%s,%s,%s)"
                      " ON CONFLICT (name) DO UPDATE SET ts=excluded.ts, sha256=excluded.sha256, data=excluded.data",
                      (name, datetime.now(timezone.utc), sha, data))


def _paths(data_dir: Path, rules_path: Path) -> dict[str, Path]:
    return {"db": data_dir / "anchorline.db", "rules": rules_path}


def restore(store: Store, data_dir: Path, rules_path: Path, attempts: int = 5) -> str:
    data_dir.mkdir(parents=True, exist_ok=True)
    marker = data_dir / MARKER
    if marker.exists():
        return "already restored in this container"
    last = None
    for i in range(attempts):
        try:
            blobs = {name: store.get(name) for name in ("db", "rules")}
            break
        except Exception as e:  # network/db not ready yet
            last = e
            time.sleep(min(30, 2 ** i))
    else:
        raise RuntimeError(f"cannot reach state store after {attempts} attempts: {last}")
    restored = []
    for name, path in _paths(data_dir, rules_path).items():
        blob = blobs.get(name)
        if blob is None:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".restore")
        tmp.write_bytes(gzip.decompress(blob))
        for side in ("-wal", "-shm"):
            Path(str(path) + side).unlink(missing_ok=True)
        tmp.replace(path)
        restored.append(name)
    marker.write_text(datetime.now(timezone.utc).isoformat())
    return f"restored {restored}" if restored else "no remote state yet; starting fresh"


def snapshot(store: Store, data_dir: Path, rules_path: Path, last_sha: dict | None = None) -> list[str]:
    """Upload changed files. Returns names uploaded. Refuses to run before a successful restore."""
    if not (data_dir / MARKER).exists():
        raise RuntimeError("refusing to snapshot: state was never restored in this container")
    last_sha = last_sha if last_sha is not None else {}
    uploaded = []
    for name, path in _paths(data_dir, rules_path).items():
        if not path.exists():
            continue
        if name == "db":
            with tempfile.TemporaryDirectory() as td:
                copy = Path(td) / "snap.db"
                src = sqlite3.connect(str(path), timeout=30)
                dst = sqlite3.connect(str(copy))
                try:
                    src.backup(dst)      # consistent copy even while other connections write (WAL)
                finally:
                    dst.close()
                    src.close()
                raw = copy.read_bytes()
        else:
            raw = path.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        if last_sha.get(name) == sha:
            continue
        store.put(name, gzip.compress(raw, 6), sha)
        last_sha[name] = sha
        uploaded.append(name)
    return uploaded


def from_env() -> tuple[Store | None, Path, Path]:
    url = os.environ.get("DATABASE_URL", "")
    data_dir = Path(os.environ.get("DATA_DIR", "./data"))
    rules_path = Path(os.environ.get("RULES_PATH", str(data_dir / "rules.yaml")))
    return (Store(url) if url else None), data_dir, rules_path


def main() -> int:
    logging.basicConfig(level="INFO", stream=sys.stdout, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    store, data_dir, rules_path = from_env()
    if store is None:
        log.info("DATABASE_URL not set; state sync disabled (local disk is persistent)")
        if cmd == "restore":
            data_dir.mkdir(parents=True, exist_ok=True)
        return 0
    if cmd == "restore":
        log.info(restore(store, data_dir, rules_path))
        return 0
    if cmd == "snapshot":
        log.info("uploaded %s", snapshot(store, data_dir, rules_path))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
