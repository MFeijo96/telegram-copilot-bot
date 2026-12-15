import json
import os
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

from telegram_copilot_bot.validation_service import ValidationService


def test_discovers_node_test_and_lint_scripts(tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest run", "lint": "eslint ."}}),
        encoding="utf-8",
    )
    (tmp_path / "pnpm-lock.yaml").write_text("", encoding="utf-8")

    commands = ValidationService().discover(tmp_path)

    command_prefix = ("cmd.exe", "/d", "/c", "pnpm", "run") if os.name == "nt" else (
        "pnpm",
        "run",
    )
    assert [(item.category, item.arguments) for item in commands] == [
        ("test", (*command_prefix, "test")),
        ("lint", (*command_prefix, "lint")),
    ]


def test_discovers_python_tests_and_ruff_from_manifest(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\ntestpaths = ['tests']\n"
        "[tool.ruff]\nline-length = 88\n",
        encoding="utf-8",
    )

    commands = ValidationService().discover(tmp_path)

    assert [item.category for item in commands] == ["test", "lint"]
    assert commands[0].arguments[-2:] == ("pytest", "-q")
    assert commands[1].arguments[-3:] == ("ruff", "check", ".")


def test_discovers_validation_manifests_in_monorepo_packages(tmp_path):
    backend = tmp_path / "backend"
    frontend = tmp_path / "frontend"
    (backend / "tests").mkdir(parents=True)
    frontend.mkdir()
    (backend / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\ntestpaths=['tests']\n",
        encoding="utf-8",
    )
    (frontend / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest run"}}),
        encoding="utf-8",
    )

    commands = ValidationService().discover(tmp_path)

    assert [(item.name, item.working_directory.as_posix()) for item in commands] == [
        ("npm run test", "frontend"),
        ("python -m pytest -q", "backend"),
    ]


def test_python_validation_prefers_project_virtual_environment(tmp_path):
    project = tmp_path / "backend"
    (project / "tests").mkdir(parents=True)
    (project / "pyproject.toml").write_text(
        "[tool.pytest.ini_options]\ntestpaths=['tests']\n",
        encoding="utf-8",
    )
    interpreter = (
        project / ".venv" / "Scripts" / "python.exe"
        if os.name == "nt"
        else project / ".venv" / "bin" / "python"
    )
    interpreter.parent.mkdir(parents=True)
    interpreter.write_text("test interpreter path\n", encoding="utf-8")

    commands = ValidationService().discover(tmp_path)

    assert commands[0].arguments[0] == str(interpreter)


def test_validation_requires_recognized_tests_even_when_lint_passes(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"lint": "eslint ."}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "telegram_copilot_bot.validation_service.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    result = ValidationService().run(tmp_path)

    assert not result.tests_detected
    assert not result.passed
    assert "Nenhum comando de teste reconhecido" in result.summary


def test_failed_validation_does_not_expose_command_output(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest run"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "telegram_copilot_bot.validation_service.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1,
            stdout="private test output",
            stderr="another private value",
        ),
    )

    result = ValidationService().run(tmp_path)

    assert not result.passed
    assert result.checks[0].detail == "falhou com código 1"
    assert "private test output" not in result.summary


def test_test_process_receives_runtime_environment_without_credentials(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest run"}}),
        encoding="utf-8",
    )
    run = Mock(
        return_value=SimpleNamespace(
            returncode=0,
            stdout="",
            stderr="",
        )
    )
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "telegram-secret")
    monkeypatch.setenv("GH_TOKEN", "github-secret")
    monkeypatch.setattr(
        "telegram_copilot_bot.validation_service.subprocess.run",
        run,
    )

    ValidationService().run(tmp_path)

    environment = run.call_args.kwargs["env"]
    assert "TELEGRAM_BOT_TOKEN" not in environment
    assert "GH_TOKEN" not in environment


def test_validation_timeout_is_reported_as_failure(tmp_path, monkeypatch):
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest run"}}),
        encoding="utf-8",
    )

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr("telegram_copilot_bot.validation_service.subprocess.run", timeout)

    result = ValidationService(timeout_seconds=2).run(tmp_path)

    assert not result.passed
    assert result.checks[0].detail == "excedeu 2 segundos"
