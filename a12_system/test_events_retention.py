"""events table retention: old rows go, recent ones and valuable types stay."""

import threading
import time

from a12_system.database import EventDB

DAY = 86400


def _db(tmp_path):
    return EventDB(str(tmp_path / "events.db"))


def _age(db, event_type, days, label="x"):
    db.log_event(event_type, label, 1.0)
    with db.lock:
        db.conn.execute(
            "UPDATE events SET timestamp = ? WHERE id = (SELECT MAX(id) FROM events)",
            (time.time() - days * DAY,),
        )
        db.conn.commit()


def _types(db):
    return sorted(r[0] for r in db.conn.execute("SELECT type FROM events"))


def test_old_rows_pruned_recent_kept(tmp_path):
    db = _db(tmp_path)
    _age(db, "detection", 120)
    _age(db, "detection", 10)
    _age(db, "unlock", 100)
    db.log_event("detection", "person", 0.9)
    removed = db.prune_events(90, 14)
    assert removed == 2
    assert _types(db) == ["detection", "detection"]


def test_noise_types_use_shorter_retention(tmp_path):
    db = _db(tmp_path)
    for t in ("health", "sensor", "ha_sensor", "audio"):
        _age(db, t, 20)  # noise, older than 14 d -> gone
        _age(db, t, 5)  # noise, recent -> kept
    _age(db, "detection", 20)  # signal, within 90 d -> kept
    db.prune_events(90, 14)
    assert _types(db) == sorted(["health", "sensor", "ha_sensor", "audio", "detection"])


def test_zero_keeps_forever(tmp_path):
    db = _db(tmp_path)
    _age(db, "detection", 400)
    _age(db, "health", 400)
    assert db.prune_events(0, 0) == 0
    assert len(_types(db)) == 2
    # noise 0 but signal limited: noise stays, signal goes
    assert db.prune_events(90, 0) == 1
    assert _types(db) == ["health"]


def test_batching_removes_everything_eventually(tmp_path):
    db = _db(tmp_path)
    for _ in range(25):
        _age(db, "health", 30)
    assert db.prune_events(90, 14, batch_size=10) == 25
    assert _types(db) == []


def test_does_not_touch_other_tables(tmp_path):
    db = _db(tmp_path)
    db.conn.execute(
        "INSERT INTO decision_labels (audit_id, labeled_at, datetime, truth) VALUES (1, 0, 'd', 'person')"
    )
    db.conn.commit()
    _age(db, "detection", 500)
    db.prune_events(90, 14)
    assert db.conn.execute("SELECT COUNT(*) FROM decision_labels").fetchone()[0] == 1


def test_concurrent_writes_during_prune(tmp_path):
    db = _db(tmp_path)
    for _ in range(300):
        _age(db, "health", 30)
    stop = threading.Event()
    written = []

    def writer():
        while not stop.is_set():
            db.log_event("detection", "person", 0.9)
            written.append(1)

    t = threading.Thread(target=writer)
    t.start()
    try:
        db.prune_events(90, 14, batch_size=20)
    finally:
        stop.set()
        t.join()
    rows = db.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    assert rows == len(written)  # no writes lost, all old noise gone


def test_maybe_prune_is_rate_limited_and_driven_by_log_event(tmp_path):
    db = EventDB(
        str(tmp_path / "events.db"),
        events_retention_days=90,
        noise_retention_days=14,
        prune_interval_seconds=3600,
    )
    _age(db, "health", 30)
    db._last_prune = 0.0
    db.log_event("detection", "person", 0.9)  # triggers opportunistic prune
    db._prune_thread.join()
    assert _types(db) == ["detection"]
    _age(db, "health", 30)
    db.log_event("detection", "person", 0.9)  # within interval: no prune
    assert "health" in _types(db)


def test_config_default_present():
    from a12_system.config import DEFAULT_CONFIG

    assert DEFAULT_CONFIG["events_retention_days"] == 90
    assert DEFAULT_CONFIG["events_noise_retention_days"] == 14
