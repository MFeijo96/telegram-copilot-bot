import json
import sqlite3

import pytest

from telegram_copilot_bot.config import ConfigurationError, ProjectCatalog, load_settings
from telegram_copilot_bot.state import Clarification, ProjectState


def test_project_catalog_loads_backend_and_mobile(tmp_path):
    config_path = tmp_path / "projects.json"
    config_path.write_text(
        json.dumps(
            {
                "projects": [
                    {
                        "alias": "backend",
                        "name": "Carmelo",
                        "repository": "https://github.com/MFeijo96/Carmelo",
                        "base_branch": "main",
                    },
                    {
                        "alias": "mobile",
                        "name": "Mobile",
                        "repository": None,
                        "base_branch": "main",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    catalog = ProjectCatalog.load(config_path)

    assert catalog.get("backend").name == "Carmelo"
    assert catalog.get("backend").base_branch == "main"
    assert catalog.get("mobile").repository is None


def test_project_catalog_rejects_duplicate_aliases():
    from telegram_copilot_bot.config import Project

    project = Project("backend", "Carmelo", None)
    with pytest.raises(ConfigurationError, match="únicos"):
        ProjectCatalog([project, project])


@pytest.mark.parametrize(
    "repository",
    [
        "http://github.com/example/repo",
        "https://github.com.evil.example/example/repo",
        "https://user:token@github.com/example/repo",
        "https://github.com/example/repo?token=secret",
    ],
)
def test_project_catalog_rejects_noncanonical_github_urls(repository, tmp_path):
    config_path = tmp_path / "projects.json"
    config_path.write_text(
        json.dumps(
            {
                "projects": [
                    {"alias": "backend", "name": "Carmelo", "repository": repository}
                ]
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ConfigurationError, match="URL HTTPS do GitHub"):
        ProjectCatalog.load(config_path)


def test_active_project_is_saved_between_state_store_instances(tmp_path):
    database_path = tmp_path / "state.sqlite3"
    first_store = ProjectState(database_path)
    first_store.set_active_alias(1234, "mobile")

    restarted_store = ProjectState(database_path)

    assert restarted_store.get_active_alias(1234, "backend") == "mobile"
    assert restarted_store.get_active_alias(9999, "backend") == "backend"


def test_model_preference_is_persisted_between_state_store_instances(tmp_path):
    database_path = tmp_path / "state.sqlite3"
    first_store = ProjectState(database_path)
    first_store.set_model(1234, "claude-sonnet")

    restarted_store = ProjectState(database_path)

    assert restarted_store.get_model(1234) == "claude-sonnet"
    assert restarted_store.get_model(9999) == "auto"


def test_state_migrates_existing_task_table_and_recovers_interrupted_work(tmp_path):
    database_path = tmp_path / "state.sqlite3"
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            """
            CREATE TABLE pending_tasks (
                task_id TEXT PRIMARY KEY,
                telegram_user_id INTEGER NOT NULL,
                project_alias TEXT NOT NULL,
                request_text TEXT NOT NULL,
                branch_name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            """
            INSERT INTO pending_tasks
                (task_id, telegram_user_id, project_alias, request_text, branch_name, status)
            VALUES ('task1234', 123, 'backend', 'Alterar código', 'copilot/task', 'running')
            """
        )

    state = ProjectState(database_path)
    state.set_pr_status("task1234", "awaiting_approval")

    assert state.recover_interrupted_tasks() == 1
    recovered = state.get_task("task1234", 123, "backend")
    assert recovered is not None
    assert recovered.status == "interrupted"
    assert recovered.validation_status == "unavailable"
    assert recovered.validation_fingerprint is None
    assert recovered.pr_status == "cancelled"


def test_awaiting_question_survives_restart_and_accepts_a_single_answer(tmp_path):
    database_path = tmp_path / "state.sqlite3"
    state = ProjectState(database_path)
    state.add_pending_task("task1234", 123, "backend", "Alterar código", "copilot/task", "sid")
    state.set_task_status("task1234", "running")
    state.set_awaiting_input("task1234", "Qual formato?", "fingerprint")

    restarted = ProjectState(database_path)
    assert restarted.recover_interrupted_tasks() == 0
    assert [task.task_id for task in restarted.list_undelivered_questions()] == ["task1234"]
    restarted.set_question_message("task1234", 77)
    assert restarted.list_undelivered_questions() == []

    assert restarted.claim_answer("task1234", 123, 76, "JSON") is None
    claimed = restarted.claim_answer("task1234", 123, 77, "JSON")
    assert claimed is not None
    assert claimed.status == "running"
    assert claimed.copilot_session_id == "sid"
    assert claimed.pending_question is None
    assert claimed.clarifications == (Clarification("Qual formato?", "JSON"),)
    assert restarted.claim_answer("task1234", 123, 77, "XML") is None
    assert restarted.get_task_by_question_message(123, 77).status == "running"


def test_settings_load_telegram_credentials_from_env_file(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text(
        "TELEGRAM_BOT_TOKEN=test-token\nTELEGRAM_ALLOWED_USER_ID=123456\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_ID", raising=False)

    settings = load_settings()

    assert settings.telegram_bot_token == "test-token"
    assert settings.allowed_telegram_user_id == 123456
def test_latest_branch_task_skips_cancelled_tasks(tmp_path):
    state = ProjectState(tmp_path / "state.sqlite3")
    state.add_pending_task("aaaaaaaa", 123, "backend", "Primeira", "feature/a")
    state.set_task_status("aaaaaaaa", "completed")
    state.add_pending_task("bbbbbbbb", 123, "backend", "Outra branch", "feature/b")
    state.add_pending_task("cccccccc", 123, "backend", "Segunda", "feature/a")
    state.set_task_status("cccccccc", "cancelled")
    assert state.get_latest_branch_task(123, "backend", "feature/a").task_id == "aaaaaaaa"
    assert state.get_latest_branch_task(123, "backend", "feature/b").task_id == "bbbbbbbb"
