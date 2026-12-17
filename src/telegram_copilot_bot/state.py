import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Clarification:
    question: str
    answer: str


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
    copilot_session_id: str | None = None
    pending_question: str | None = None
    question_message_id: int | None = None
    awaiting_fingerprint: str | None = None
    clarifications: tuple[Clarification, ...] = ()
    telegram_user_id: int | None = None
    cancellation_fingerprint: str | None = None
    agent: str | None = None


TASK_STATUSES = {
    "pending",
    "running",
    "awaiting_input",
    "completed",
    "failed",
    "interrupted",
    "cancelled",
}
_TASK_COLUMNS = """
    task_id, project_alias, request_text, branch_name, status,
    validation_status, pr_status, validation_fingerprint, copilot_session_id,
    pending_question, question_message_id, awaiting_fingerprint, clarifications,
    telegram_user_id, cancellation_fingerprint, agent
"""


def _task_from_row(row) -> PendingTask:
    (*leading, raw_clarifications, telegram_user_id, cancellation_fingerprint, agent) = row
    clarifications = tuple(
        Clarification(str(item["question"]), str(item["answer"]))
        for item in json.loads(raw_clarifications or "[]")
    )
    return PendingTask(
        *leading, clarifications, telegram_user_id, cancellation_fingerprint, agent
    )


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
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_preferences (
                    telegram_user_id INTEGER PRIMARY KEY,
                    agent TEXT NOT NULL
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
                "copilot_session_id": (
                    "ALTER TABLE pending_tasks ADD COLUMN copilot_session_id TEXT"
                ),
                "pending_question": (
                    "ALTER TABLE pending_tasks ADD COLUMN pending_question TEXT"
                ),
                "question_message_id": (
                    "ALTER TABLE pending_tasks ADD COLUMN question_message_id INTEGER"
                ),
                "awaiting_fingerprint": (
                    "ALTER TABLE pending_tasks ADD COLUMN awaiting_fingerprint TEXT"
                ),
                "clarifications": (
                    "ALTER TABLE pending_tasks ADD COLUMN "
                    "clarifications TEXT NOT NULL DEFAULT '[]'"
                ),
                "cancellation_fingerprint": (
                    "ALTER TABLE pending_tasks ADD COLUMN cancellation_fingerprint TEXT"
                ),
                "agent": "ALTER TABLE pending_tasks ADD COLUMN agent TEXT",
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
        copilot_session_id: str | None = None,
        agent: str | None = None,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO pending_tasks
                    (task_id, telegram_user_id, project_alias, request_text, branch_name,
                     copilot_session_id, agent)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    telegram_user_id,
                    project_alias,
                    request_text,
                    branch_name,
                    copilot_session_id,
                    agent,
                ),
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
                f"""
                SELECT {_TASK_COLUMNS}
                FROM pending_tasks
                WHERE telegram_user_id = ? AND project_alias = ?
                ORDER BY rowid DESC
                LIMIT 1
                """,
                (telegram_user_id, project_alias),
            ).fetchone()
        return _task_from_row(row) if row else None

    def get_latest_branch_task(
        self, telegram_user_id: int, project_alias: str, branch_name: str
    ) -> PendingTask | None:
        with self._connect() as connection:
            row = connection.execute(
                f"""
                SELECT {_TASK_COLUMNS} FROM pending_tasks
                WHERE telegram_user_id = ? AND project_alias = ? AND branch_name = ?
                  AND status != 'cancelled'
                ORDER BY rowid DESC LIMIT 1
                """,
                (telegram_user_id, project_alias, branch_name),
            ).fetchone()
        return _task_from_row(row) if row else None

    def set_cancellation_fingerprint(self, task_id: str, fingerprint: str | None) -> None:
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE pending_tasks SET cancellation_fingerprint = ? WHERE task_id = ?",
                (fingerprint, task_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Task not found: {task_id}")

    def get_task(
        self,
        task_id: str,
        telegram_user_id: int,
        project_alias: str,
    ) -> PendingTask | None:
        with self._connect() as connection:
            row = connection.execute(
                f"""
                SELECT {_TASK_COLUMNS}
                FROM pending_tasks
                WHERE task_id = ? AND telegram_user_id = ? AND project_alias = ?
                """,
                (task_id, telegram_user_id, project_alias),
            ).fetchone()
        return _task_from_row(row) if row else None

    def get_task_by_question_message(
        self,
        telegram_user_id: int,
        message_id: int,
    ) -> PendingTask | None:
        with self._connect() as connection:
            row = connection.execute(
                f"""
                SELECT {_TASK_COLUMNS}
                FROM pending_tasks
                WHERE telegram_user_id = ? AND question_message_id = ?
                ORDER BY rowid DESC
                LIMIT 1
                """,
                (telegram_user_id, message_id),
            ).fetchone()
        return _task_from_row(row) if row else None

    def list_undelivered_questions(self) -> list[PendingTask]:
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT {_TASK_COLUMNS}
                FROM pending_tasks
                WHERE status = 'awaiting_input' AND question_message_id IS NULL
                ORDER BY rowid
                """
            ).fetchall()
        return [_task_from_row(row) for row in rows]

    def set_task_status(self, task_id: str, status: str) -> None:
        if status not in TASK_STATUSES:
            raise ValueError(f"Invalid task status: {status}")
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE pending_tasks SET status = ? WHERE task_id = ?",
                (status, task_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Task not found: {task_id}")

    def set_awaiting_input(self, task_id: str, question: str, fingerprint: str) -> None:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE pending_tasks
                SET status = 'awaiting_input',
                    pending_question = ?,
                    awaiting_fingerprint = ?,
                    question_message_id = NULL
                WHERE task_id = ? AND status = 'running'
                """,
                (question, fingerprint, task_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Running task not found: {task_id}")

    def set_question_message(self, task_id: str, message_id: int) -> None:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE pending_tasks
                SET question_message_id = ?
                WHERE task_id = ? AND status = 'awaiting_input'
                """,
                (message_id, task_id),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Task awaiting input not found: {task_id}")

    def claim_answer(
        self,
        task_id: str,
        telegram_user_id: int,
        message_id: int,
        answer: str,
    ) -> PendingTask | None:
        """Atomically records the answer and moves the task back to running.

        Returns None when the question was already answered, cancelled or replaced.
        """
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT pending_question, clarifications
                FROM pending_tasks
                WHERE task_id = ? AND telegram_user_id = ?
                  AND status = 'awaiting_input' AND question_message_id = ?
                """,
                (task_id, telegram_user_id, message_id),
            ).fetchone()
            if row is None or not row[0]:
                connection.rollback()
                return None
            history = json.loads(row[1] or "[]")
            history.append({"question": row[0], "answer": answer})
            connection.execute(
                """
                UPDATE pending_tasks
                SET status = 'running',
                    pending_question = NULL,
                    awaiting_fingerprint = NULL,
                    clarifications = ?
                WHERE task_id = ?
                """,
                (json.dumps(history, ensure_ascii=False), task_id),
            )
            task_row = connection.execute(
                f"SELECT {_TASK_COLUMNS} FROM pending_tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
        return _task_from_row(task_row)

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

    def get_agent(self, telegram_user_id: int) -> str | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT agent FROM agent_preferences WHERE telegram_user_id = ?",
                (telegram_user_id,),
            ).fetchone()
        return row[0] if row else None

    def set_agent(self, telegram_user_id: int, agent: str | None) -> None:
        with self._connect() as connection:
            if agent is None:
                connection.execute(
                    "DELETE FROM agent_preferences WHERE telegram_user_id = ?",
                    (telegram_user_id,),
                )
                return
            connection.execute(
                """
                INSERT INTO agent_preferences (telegram_user_id, agent)
                VALUES (?, ?)
                ON CONFLICT(telegram_user_id)
                DO UPDATE SET agent = excluded.agent
                """,
                (telegram_user_id, agent),
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.database_path, timeout=5)
