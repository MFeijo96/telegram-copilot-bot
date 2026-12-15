import sqlite3
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PendingTask:
    task_id: str
    project_alias: str
    request_text: str
    branch_name: str
    status: str = "pending"
    validation_status: str = "not_run"
    pr_status: str = "none"
    validation_fingerprint: str | None = None


class ProjectState:
    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS active_projects (
                    telegram_user_id INTEGER PRIMARY KEY,
                    project_alias TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_tasks (
                    task_id TEXT PRIMARY KEY,
                    telegram_user_id INTEGER NOT NULL,
                    project_alias TEXT NOT NULL,
                    request_text TEXT NOT NULL,
                    branch_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    validation_status TEXT NOT NULL DEFAULT 'not_run',
                    validation_fingerprint TEXT,
                    pr_status TEXT NOT NULL DEFAULT 'none',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS model_preferences (
                    telegram_user_id INTEGER PRIMARY KEY,
                    model_id TEXT NOT NULL
                )
                """
            )
            task_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(pending_tasks)")
            }
            migrations = {
                "validation_status": (
                    "ALTER TABLE pending_tasks ADD COLUMN "
                    "validation_status TEXT NOT NULL DEFAULT 'not_run'"
                ),
                "validation_fingerprint": (
                    "ALTER TABLE pending_tasks ADD COLUMN validation_fingerprint TEXT"
                ),
                "pr_status": (
                    "ALTER TABLE pending_tasks ADD COLUMN pr_status TEXT NOT NULL DEFAULT 'none'"
                ),
            }
            for column, statement in migrations.items():
                if column not in task_columns:
                    connection.execute(statement)

    def get_active_alias(self, telegram_user_id: int, default_alias: str) -> str:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT project_alias FROM active_projects WHERE telegram_user_id = ?",
                (telegram_user_id,),
            ).fetchone()
        return row[0] if row else default_alias

    def set_active_alias(self, telegram_user_id: int, alias: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO active_projects (telegram_user_id, project_alias)
                VALUES (?, ?)
                ON CONFLICT(telegram_user_id)
                DO UPDATE SET project_alias = excluded.project_alias
                """,
                (telegram_user_id, alias),
            )

    def add_pending_task(
        self,
        task_id: str,
        telegram_user_id: int,
        project_alias: str,
        request_text: str,
        branch_name: str,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO pending_tasks
                    (task_id, telegram_user_id, project_alias, request_text, branch_name)
                VALUES (?, ?, ?, ?, ?)
                """,
                (task_id, telegram_user_id, project_alias, request_text, branch_name),
            )

    def get_next_pending_task(
        self,
        telegram_user_id: int,
        project_alias: str,
    ) -> PendingTask | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT task_id, project_alias, request_text, branch_name
                FROM pending_tasks
                WHERE telegram_user_id = ? AND project_alias = ? AND status = 'pending'
                ORDER BY created_at, task_id
                LIMIT 1
                """,
                (telegram_user_id, project_alias),
            ).fetchone()
        return PendingTask(*row) if row else None

    def get_latest_task(self, telegram_user_id: int, project_alias: str) -> PendingTask | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT task_id, project_alias, request_text, branch_name, status,
                       validation_status, pr_status, validation_fingerprint
                FROM pending_tasks
                WHERE telegram_user_id = ? AND project_alias = ?
                ORDER BY rowid DESC
                LIMIT 1
                """,
                (telegram_user_id, project_alias),
            ).fetchone()
        return PendingTask(*row) if row else None

    def get_task(
        self,
        task_id: str,
        telegram_user_id: int,
        project_alias: str,
    ) -> PendingTask | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT task_id, project_alias, request_text, branch_name, status,
                       validation_status, pr_status, validation_fingerprint
                FROM pending_tasks
                WHERE task_id = ? AND telegram_user_id = ? AND project_alias = ?
                """,
                (task_id, telegram_user_id, project_alias),
            ).fetchone()
        return PendingTask(*row) if row else None

    def set_task_status(self, task_id: str, status: str) -> None:
        if status not in {"pending", "running", "completed", "failed", "interrupted"}:
            raise ValueError(f"Invalid task status: {status}")
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE pending_tasks SET status = ? WHERE task_id = ?",
                (status, task_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Task not found: {task_id}")

    def set_validation_result(
        self,
        task_id: str,
        status: str,
        fingerprint: str | None,
    ) -> None:
        if status not in {"running", "passed", "failed", "unavailable"}:
            raise ValueError(f"Invalid validation status: {status}")
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE pending_tasks
                SET validation_status = ?, validation_fingerprint = ?
                WHERE task_id = ?
                """,
                (status, fingerprint, task_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Task not found: {task_id}")

    def set_pr_status(self, task_id: str, status: str) -> None:
        if status not in {
            "none",
            "awaiting_approval",
            "approved",
            "cancelled",
            "failed",
            "created",
        }:
            raise ValueError(f"Invalid PR status: {status}")
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE pending_tasks SET pr_status = ? WHERE task_id = ?",
                (status, task_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Task not found: {task_id}")

    def recover_interrupted_tasks(self) -> int:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE pending_tasks
                SET status = 'interrupted',
                    validation_status = 'unavailable',
                    validation_fingerprint = NULL
                WHERE status IN ('pending', 'running')
                """
            )
            interrupted_count = cursor.rowcount
            connection.execute(
                """
                UPDATE pending_tasks
                SET pr_status = 'cancelled'
                WHERE pr_status = 'awaiting_approval'
                """
            )
        return interrupted_count

    def get_task_status(self, task_id: str) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT status FROM pending_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return row[0] if row else None

    def get_model(self, telegram_user_id: int) -> str:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT model_id FROM model_preferences WHERE telegram_user_id = ?",
                (telegram_user_id,),
            ).fetchone()
        return row[0] if row else "auto"

    def set_model(self, telegram_user_id: int, model_id: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO model_preferences (telegram_user_id, model_id)
                VALUES (?, ?)
                ON CONFLICT(telegram_user_id)
                DO UPDATE SET model_id = excluded.model_id
                """,
                (telegram_user_id, model_id),
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.database_path, timeout=5)
