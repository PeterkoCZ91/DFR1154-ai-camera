"""SQLite event logging with persistent connection and indexes."""

import json
import logging
import sqlite3
import threading
import time
from datetime import datetime


# High-volume, low-value event types (hourly health JSON, every zigbee/HA
# sensor message, loud-noise ticks). They get the shorter retention.
NOISE_EVENT_TYPES = ("health", "sensor", "ha_sensor", "audio")


class EventDB:
    def __init__(
        self,
        db_path: str = "events.db",
        events_retention_days: float = 90.0,
        noise_retention_days: float = 14.0,
        prune_interval_seconds: float = 3600.0,
    ):
        self.db_path = db_path
        # 0 = keep forever. The EventDB prunes itself opportunistically from
        # log_event, so retention works even when nobody calls prune_events.
        self.events_retention_days = events_retention_days
        self.noise_retention_days = noise_retention_days
        self.prune_interval_seconds = prune_interval_seconds
        self._last_prune = time.time()  # first sweep one interval after start
        self._prune_thread: threading.Thread | None = None
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(db_path, timeout=10, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self._init_tables()
        logging.info(
            f"Database initialized: {db_path} (WAL Mode, persistent connection)"
        )

    def _init_tables(self) -> None:
        """Create schema and indexes."""
        c = self.conn.cursor()

        c.execute("""CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp REAL,
            datetime TEXT,
            type TEXT,
            label TEXT,
            value REAL,
            media_path TEXT
        )""")

        # This table deliberately does not reference events: a decision is useful
        # for calibration even when it was rejected before an event or alert existed.
        c.execute("""CREATE TABLE IF NOT EXISTS decision_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp REAL NOT NULL,
            datetime TEXT NOT NULL,
            trigger_source TEXT NOT NULL,
            backend TEXT NOT NULL,
            candidate_label TEXT NOT NULL,
            candidate_confidence REAL,
            yolo_confidence_threshold REAL NOT NULL,
            notify_confidence_threshold REAL NOT NULL,
            confirmations_required INTEGER NOT NULL,
            confirmation_streak INTEGER NOT NULL,
            sensor_confirmed INTEGER,
            active_sensors TEXT NOT NULL,
            event_score INTEGER,
            notify_threshold INTEGER NOT NULL,
            local_record_threshold INTEGER NOT NULL,
            decision_outcome TEXT NOT NULL,
            media_path TEXT,
            inference_seconds REAL
        )""")

        # Ground truth for the decisions above. Deliberately denormalised and
        # deliberately NOT pruned: audit rows expire after
        # DECISION_AUDIT_RETENTION_DAYS, but a human-checked label is the only
        # thing here that cannot be recomputed, so it has to outlive its row.
        c.execute("""CREATE TABLE IF NOT EXISTS decision_labels (
            audit_id INTEGER PRIMARY KEY,
            labeled_at REAL NOT NULL,
            datetime TEXT NOT NULL,
            truth TEXT NOT NULL,
            candidate_confidence REAL,
            decision_outcome TEXT,
            trigger_source TEXT,
            image_path TEXT,
            note TEXT
        )""")

        # media_path was added after the first deployments; ALTER is the only
        # way to reach an existing decision_audit, and it must not fail twice.
        existing = {row[1] for row in c.execute("PRAGMA table_info(decision_audit)")}
        if "media_path" not in existing:
            c.execute("ALTER TABLE decision_audit ADD COLUMN media_path TEXT")
            logging.info("decision_audit: added media_path column")
        if "inference_seconds" not in existing:
            c.execute("ALTER TABLE decision_audit ADD COLUMN inference_seconds REAL")
            logging.info("decision_audit: added inference_seconds column")

        # Indexes for common queries
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_timestamp ON events(timestamp)"
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_events_type ON events(type)")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_type_ts ON events(type, timestamp)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_decision_audit_timestamp ON decision_audit(timestamp)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_decision_audit_outcome ON decision_audit(decision_outcome)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_decision_labels_truth ON decision_labels(truth)"
        )

        self.conn.commit()

    def log_event(
        self, event_type: str, label: str, value: float = 0.0, media_path: str = None
    ) -> None:
        """Log an event (thread-safe)."""
        with self.lock:
            try:
                timestamp = time.time()
                dt = datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
                self.conn.execute(
                    "INSERT INTO events (timestamp, datetime, type, label, value, media_path) VALUES (?, ?, ?, ?, ?, ?)",
                    (timestamp, dt, event_type, label, value, media_path),
                )
                self.conn.commit()
                logging.debug(f"Event logged: {event_type} - {label}")
            except Exception as e:
                logging.error(f"Failed to log event: {e}")
        self._maybe_prune()

    def _maybe_prune(self) -> None:
        """Start a background prune at most once per prune_interval_seconds."""
        now = time.time()
        if now - self._last_prune < self.prune_interval_seconds:
            return
        if self.events_retention_days <= 0 and self.noise_retention_days <= 0:
            return
        thread = self._prune_thread
        if thread is not None and thread.is_alive():
            return
        self._last_prune = now
        self._prune_thread = threading.Thread(
            target=self.prune_events,
            args=(self.events_retention_days, self.noise_retention_days),
            name="events-prune",
            daemon=True,
        )
        self._prune_thread.start()

    def prune_events(
        self,
        max_age_days: float,
        noise_max_age_days: float | None = None,
        batch_size: int = 1000,
    ) -> int:
        """Delete expired rows from events; 0 for either limit means keep forever.

        Noise types (NOISE_EVENT_TYPES) expire after noise_max_age_days, every
        other type after max_age_days. Deletes in small batches, taking the lock
        per batch so writers are never starved, then checkpoints the WAL.
        """
        if noise_max_age_days is None:
            noise_max_age_days = max_age_days
        now = time.time()
        marks = ",".join("?" * len(NOISE_EVENT_TYPES))
        clauses: list[tuple[str, tuple]] = []
        if noise_max_age_days > 0:
            clauses.append(
                (
                    f"type IN ({marks}) AND timestamp < ?",
                    (*NOISE_EVENT_TYPES, now - noise_max_age_days * 86400),
                )
            )
        if max_age_days > 0:
            clauses.append(
                (
                    f"(type IS NULL OR type NOT IN ({marks})) AND timestamp < ?",
                    (*NOISE_EVENT_TYPES, now - max_age_days * 86400),
                )
            )
        total = 0
        batch = max(1, batch_size)
        for where, params in clauses:
            while True:
                with self.lock:
                    try:
                        cursor = self.conn.execute(
                            f"DELETE FROM events WHERE id IN "
                            f"(SELECT id FROM events WHERE {where} ORDER BY id LIMIT ?)",
                            (*params, batch),
                        )
                        removed = cursor.rowcount
                        self.conn.commit()
                    except Exception as e:
                        logging.error(f"Events cleanup failed: {e}")
                        return total
                total += removed
                if removed < batch:
                    break
        if total:
            with self.lock:
                try:
                    self.conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                except Exception as e:
                    logging.debug(f"Events WAL checkpoint skipped: {e}")
            logging.info(
                "Events cleanup: removed %d rows (events > %.0f d, noise > %.0f d)",
                total,
                max_age_days,
                noise_max_age_days,
            )
        return total

    def log_decision_audit(self, **audit: object) -> int | None:
        """Persist one YOLO/policy decision without changing event logging.

        Returns the audit row id so callers can tie side evidence (candidate
        snapshots) back to the exact decision, or None when the insert failed.
        """
        with self.lock:
            try:
                timestamp = time.time()
                dt = datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")
                cursor = self.conn.execute(
                    """
                    INSERT INTO decision_audit (
                        timestamp, datetime, trigger_source, backend, candidate_label,
                        candidate_confidence, yolo_confidence_threshold,
                        notify_confidence_threshold, confirmations_required,
                        confirmation_streak, sensor_confirmed, active_sensors,
                        event_score, notify_threshold, local_record_threshold,
                        decision_outcome, inference_seconds
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        timestamp,
                        dt,
                        audit["trigger_source"],
                        audit["backend"],
                        audit["candidate_label"],
                        audit["candidate_confidence"],
                        audit["yolo_confidence_threshold"],
                        audit["notify_confidence_threshold"],
                        audit["confirmations_required"],
                        audit["confirmation_streak"],
                        None
                        if audit["sensor_confirmed"] is None
                        else int(bool(audit["sensor_confirmed"])),
                        json.dumps(audit["active_sensors"] or []),
                        audit["event_score"],
                        audit["notify_threshold"],
                        audit["local_record_threshold"],
                        audit["decision_outcome"],
                        # Optional: several audit paths never run an inference.
                        audit.get("inference_seconds"),
                    ),
                )
                self.conn.commit()
                return cursor.lastrowid
            except Exception as e:
                logging.error(f"Failed to log decision audit: {e}")
                return None

    def set_decision_audit_media(self, audit_id: int | None, media_path: str) -> None:
        """Attach the saved clip to the decision that produced it.

        Without this the only link between a decision and its media is a
        timestamp across two tables, which is guesswork the moment two events
        land in the same second.
        """
        if audit_id is None or not media_path:
            return
        with self.lock:
            try:
                self.conn.execute(
                    "UPDATE decision_audit SET media_path = ? WHERE id = ?",
                    (media_path, audit_id),
                )
                self.conn.commit()
            except Exception as e:
                logging.error(f"Failed to attach media to decision audit: {e}")

    def save_decision_label(
        self,
        audit_id: int,
        truth: str,
        candidate_confidence: float | None = None,
        decision_outcome: str | None = None,
        trigger_source: str | None = None,
        image_path: str | None = None,
        note: str | None = None,
    ) -> bool:
        """Record one human verdict about a decision, replacing any earlier one."""
        with self.lock:
            try:
                now = time.time()
                self.conn.execute(
                    """
                    INSERT INTO decision_labels (
                        audit_id, labeled_at, datetime, truth, candidate_confidence,
                        decision_outcome, trigger_source, image_path, note
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(audit_id) DO UPDATE SET
                        labeled_at=excluded.labeled_at, datetime=excluded.datetime,
                        truth=excluded.truth, note=excluded.note
                    """,
                    (
                        audit_id,
                        now,
                        datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S"),
                        truth,
                        candidate_confidence,
                        decision_outcome,
                        trigger_source,
                        image_path,
                        note,
                    ),
                )
                self.conn.commit()
                return True
            except Exception as e:
                logging.error(f"Failed to save decision label: {e}")
                return False

    def labeled_audit_ids(self) -> set[int]:
        """Audit ids that already carry a verdict, so review can skip them."""
        with self.lock:
            try:
                return {
                    row[0]
                    for row in self.conn.execute("SELECT audit_id FROM decision_labels")
                }
            except Exception as e:
                logging.error(f"Failed to read decision labels: {e}")
                return set()

    def decision_audit_rows(self, audit_ids) -> dict:
        """Fetch the audit context for the given ids, keyed by id."""
        ids = [int(i) for i in audit_ids]
        if not ids:
            return {}
        out = {}
        with self.lock:
            try:
                for start in range(0, len(ids), 500):
                    chunk = ids[start : start + 500]
                    marks = ",".join("?" * len(chunk))
                    for row in self.conn.execute(
                        f"""SELECT id, candidate_confidence, decision_outcome,
                                   trigger_source, candidate_label
                            FROM decision_audit WHERE id IN ({marks})""",
                        chunk,
                    ):
                        out[row[0]] = {
                            "candidate_confidence": row[1],
                            "decision_outcome": row[2],
                            "trigger_source": row[3],
                            "candidate_label": row[4],
                        }
            except Exception as e:
                logging.error(f"Failed to read decision audit rows: {e}")
        return out

    def prune_decision_audit(self, max_age_days: float, batch_size: int = 1000) -> int:
        """Delete expired audit rows and checkpoint WAL without blocking inference."""
        if max_age_days <= 0:
            return 0
        cutoff = time.time() - max_age_days * 86400
        with self.lock:
            try:
                cursor = self.conn.execute(
                    """
                    DELETE FROM decision_audit
                    WHERE id IN (
                        SELECT id FROM decision_audit WHERE timestamp < ?
                        ORDER BY timestamp LIMIT ?
                    )
                    """,
                    (cutoff, max(1, batch_size)),
                )
                removed = cursor.rowcount
                self.conn.commit()
                if removed:
                    self.conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                    logging.info(
                        "Decision audit cleanup: removed %d rows older than %.1f days",
                        removed,
                        max_age_days,
                    )
                return removed
            except Exception as e:
                logging.error(f"Decision audit cleanup failed: {e}")
                return 0

    def get_recent_events(self, limit: int = 10) -> list[dict]:
        """Get recent events (thread-safe)."""
        with self.lock:
            try:
                self.conn.row_factory = sqlite3.Row
                c = self.conn.cursor()
                c.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
                rows = [dict(row) for row in c.fetchall()]
                self.conn.row_factory = None
                return rows
            except Exception as e:
                logging.error(f"Failed to get events: {e}")
                return []

    def get_event_counts_since(
        self, since_timestamp: float
    ) -> dict[tuple[str, str], int]:
        """Return event counts grouped by type and label since a Unix timestamp."""
        with self.lock:
            try:
                c = self.conn.cursor()
                c.execute(
                    """
                    SELECT type, label, COUNT(*)
                    FROM events
                    WHERE timestamp >= ?
                    GROUP BY type, label
                    """,
                    (since_timestamp,),
                )
                return {
                    (str(event_type), str(label)): int(count)
                    for event_type, label, count in c.fetchall()
                }
            except Exception as e:
                logging.error(f"Failed to get event counts: {e}")
                return {}

    def get_event_values_since(
        self, event_type: str, since_timestamp: float
    ) -> list[float]:
        """Return the `value` of every event of one type since a Unix timestamp."""
        with self.lock:
            try:
                c = self.conn.cursor()
                c.execute(
                    "SELECT value FROM events WHERE type = ? AND timestamp >= ? ORDER BY timestamp",
                    (event_type, since_timestamp),
                )
                return [float(v) for (v,) in c.fetchall() if v is not None]
            except Exception as e:
                logging.error(f"Failed to get event values: {e}")
                return []

    def close(self) -> None:
        """Close the database connection."""
        with self.lock:
            if self.conn:
                self.conn.close()
                logging.info("Database connection closed")
