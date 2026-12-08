from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any


class SQLiteRunStore:
    """SQLite write model and append-only event store for workbench runs."""
    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path

    def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    workflow_id TEXT NOT NULL,
                    workflow_name TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    state_json TEXT NOT NULL
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_runs_created_at ON runs(created_at DESC)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS run_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    engine_event_json TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES runs(run_id) ON DELETE CASCADE,
                    UNIQUE(run_id, revision)
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_run_events_revision ON run_events(run_id, revision)"
            )
            event_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(run_events)").fetchall()
            }
            if "engine_event_json" not in event_columns:
                connection.execute(
                    "ALTER TABLE run_events ADD COLUMN engine_event_json TEXT"
                )
            connection.commit()

    def save(
        self,
        run: dict[str, Any],
        event_type: str = "run.updated",
        engine_event: dict[str, Any] | None = None,
    ) -> None:
        state_json = json.dumps(run, ensure_ascii=False, separators=(",", ":"))
        engine_event_json = (
            json.dumps(engine_event, ensure_ascii=False, separators=(",", ":"), default=str)
            if engine_event is not None
            else None
        )
        updated_at = datetime.now().astimezone().isoformat(timespec="seconds")
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO runs (
                    run_id, workflow_id, workflow_name, phase, revision,
                    created_at, updated_at, state_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    workflow_id = excluded.workflow_id,
                    workflow_name = excluded.workflow_name,
                    phase = excluded.phase,
                    revision = excluded.revision,
                    updated_at = excluded.updated_at,
                    state_json = excluded.state_json
                """,
                (
                    run["run_id"],
                    run["workflow_id"],
                    run["workflow_name"],
                    run["phase"],
                    run["revision"],
                    run["created_at"],
                    updated_at,
                    state_json,
                ),
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO run_events (
                    run_id, revision, event_type, phase, payload_json,
                    engine_event_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run["run_id"],
                    run["revision"],
                    event_type,
                    run["phase"],
                    state_json,
                    engine_event_json,
                    updated_at,
                ),
            )
            connection.commit()

    def get(self, run_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT state_json FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return self._decode(row["state_json"]) if row else None

    def load_all(self) -> dict[str, dict[str, Any]]:
        with closing(self._connect()) as connection:
            rows = connection.execute("SELECT run_id, state_json FROM runs").fetchall()
        return {row["run_id"]: self._decode(row["state_json"]) for row in rows}

    def list_summaries(
        self,
        limit: int = 50,
        *,
        runtime: str | None = None,
        target_type: str | None = None,
        target_id: str | None = None,
    ) -> list[dict[str, Any]]:
        conditions: list[str] = []
        parameters: list[Any] = []
        if runtime is not None:
            conditions.append("json_extract(state_json, '$.runtime') = ?")
            parameters.append(runtime)
        if target_type is not None:
            conditions.append(
                "COALESCE(json_extract(state_json, '$.target_type'), 'workflow') = ?"
            )
            parameters.append(target_type)
        if target_id is not None:
            conditions.append(
                "COALESCE(json_extract(state_json, '$.target_id'), workflow_id) = ?"
            )
            parameters.append(target_id)
        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        parameters.append(limit)
        with closing(self._connect()) as connection:
            rows = connection.execute(
                f"""
                SELECT run_id, workflow_id, workflow_name, phase, revision,
                       created_at, updated_at,
                       COALESCE(json_extract(state_json, '$.target_type'), 'workflow') AS target_type,
                       COALESCE(json_extract(state_json, '$.target_id'), workflow_id) AS target_id,
                       COALESCE(json_extract(state_json, '$.target_name'), workflow_name) AS target_name,
                       COALESCE(json_extract(state_json, '$.definition_version'), 'legacy') AS definition_version
                FROM runs
                {where_clause}
                ORDER BY created_at DESC
                LIMIT ?
                """,
                tuple(parameters),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_events(
        self,
        run_id: str,
        after_revision: int = 0,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT event_id, run_id, revision, event_type, phase,
                       payload_json, engine_event_json, created_at
                FROM run_events
                WHERE run_id = ? AND revision > ?
                ORDER BY revision ASC
                LIMIT ?
                """,
                (run_id, after_revision, limit),
            ).fetchall()
        return [
            {
                "event_id": row["event_id"],
                "run_id": row["run_id"],
                "revision": row["revision"],
                "event_type": row["event_type"],
                "phase": row["phase"],
                "payload": json.loads(row["payload_json"]),
                "engine_event": (
                    json.loads(row["engine_event_json"])
                    if row["engine_event_json"]
                    else None
                ),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def get_event_at_or_before(
        self,
        run_id: str,
        revision: int,
    ) -> dict[str, Any] | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT event_id, run_id, revision, event_type, phase,
                       payload_json, engine_event_json, created_at
                FROM run_events
                WHERE run_id = ? AND revision <= ?
                ORDER BY revision DESC
                LIMIT 1
                """,
                (run_id, revision),
            ).fetchone()
        if row is None:
            return None
        return {
            "event_id": row["event_id"],
            "run_id": row["run_id"],
            "revision": row["revision"],
            "event_type": row["event_type"],
            "phase": row["phase"],
            "payload": json.loads(row["payload_json"]),
            "engine_event": (
                json.loads(row["engine_event_json"])
                if row["engine_event_json"]
                else None
            ),
            "created_at": row["created_at"],
        }

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    @staticmethod
    def _decode(state_json: str) -> dict[str, Any]:
        run = json.loads(state_json)
        run["nodes"] = [tuple(node) for node in run["nodes"]]
        return run
