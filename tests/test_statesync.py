import sqlite3

import pytest

from anchorline import statesync


class MemStore(statesync.Store):
    def __init__(self, fail_times=0):
        self.blobs, self.fail_times, self.puts = {}, fail_times, 0

    def get(self, name):
        if self.fail_times:
            self.fail_times -= 1
            raise ConnectionError("db not ready")
        return self.blobs.get(name)

    def put(self, name, data, sha):
        self.blobs[name] = data
        self.puts += 1


def make_db(path, rows):
    c = sqlite3.connect(path)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE IF NOT EXISTS t(x)")
    c.executemany("INSERT INTO t VALUES (?)", [(r,) for r in rows])
    c.commit()
    return c


def test_roundtrip_restores_db_and_rules(tmp_path):
    store = MemStore()
    a = tmp_path / "a"
    assert "starting fresh" in statesync.restore(store, a, a / "rules.yaml")
    conn = make_db(a / "anchorline.db", [1, 2, 3])          # open writer connection, WAL mode
    (a / "rules.yaml").write_text("versions: [1]\n")
    sha = {}
    assert sorted(statesync.snapshot(store, a, a / "rules.yaml", sha)) == ["db", "rules"]
    assert statesync.snapshot(store, a, a / "rules.yaml", sha) == []   # unchanged -> no upload
    conn.execute("INSERT INTO t VALUES (4)"); conn.commit()
    assert statesync.snapshot(store, a, a / "rules.yaml", sha) == ["db"]

    b = tmp_path / "b"                                      # a fresh container
    assert "restored" in statesync.restore(store, b, b / "rules.yaml")
    assert sqlite3.connect(b / "anchorline.db").execute("SELECT COUNT(*) FROM t").fetchone()[0] == 4
    assert (b / "rules.yaml").read_text() == "versions: [1]\n"


def test_snapshot_refused_before_restore(tmp_path):
    store = MemStore()
    make_db(tmp_path / "anchorline.db", [1])
    with pytest.raises(RuntimeError, match="never restored"):
        statesync.snapshot(store, tmp_path, tmp_path / "rules.yaml")
    assert store.puts == 0


def test_unreachable_store_fails_boot_instead_of_starting_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(statesync.time, "sleep", lambda s: None)
    store = MemStore(fail_times=10)
    store.blobs["db"] = b"x"
    with pytest.raises(RuntimeError, match="cannot reach"):
        statesync.restore(store, tmp_path, tmp_path / "rules.yaml", attempts=3)
    assert not (tmp_path / statesync.MARKER).exists()
    ok = MemStore(fail_times=2)
    assert "starting fresh" in statesync.restore(ok, tmp_path, tmp_path / "rules.yaml", attempts=3)
