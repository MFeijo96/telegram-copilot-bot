from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib

from telegram_copilot_bot.process_environment import subprocess_environment


_IGNORED_MANIFEST_DIRECTORIES = {
    ".git",
    ".gradle",
    ".next",
    ".venv",
    "__pycache__",
    "build",
    "coverage",
    "dist",
    "node_modules",
    "target",
    "venv",
}


def _find_manifests(repository_root: Path, filename: str) -> tuple[Path, ...]:
    matches = []
    for directory, subdirectories, files in os.walk(repository_root, followlinks=False):
        current = Path(directory)
        subdirectories[:] = sorted(
            name
            for name in subdirectories
            if name.casefold() not in _IGNORED_MANIFEST_DIRECTORIES
            and not (current / name).is_symlink()
        )
        if filename not in files:
            continue
        manifest = current / filename
        if manifest.is_symlink():
            raise ValidationDiscoveryError(
                f"O manifest {manifest.relative_to(repository_root)} não pode ser link simbólico."
            )
        matches.append(manifest)
    return tuple(sorted(matches, key=lambda path: path.as_posix().casefold()))


def _project_python(project_directory: Path) -> str:
    if os.name == "nt":
        candidates = (
            project_directory / ".venv" / "Scripts" / "python.exe",
            project_directory / "venv" / "Scripts" / "python.exe",
        )
    else:
        candidates = (
            project_directory / ".venv" / "bin" / "python",
            project_directory / "venv" / "bin" / "python",
        )
    return str(next((path for path in candidates if path.is_file()), Path(sys.executable)))


def _node_arguments(manager: str, script: str) -> tuple[str, ...]:
    arguments = (manager, "run", script)
    if os.name == "nt":
        return ("cmd.exe", "/d", "/c", *arguments)
    return arguments


class ValidationDiscoveryError(RuntimeError):
    """Raised when a validation manifest cannot be read safely."""


@dataclass(frozen=True)
class ValidationCommand:
    name: str
    category: str
    arguments: tuple[str, ...]
    working_directory: Path = Path(".")


@dataclass(frozen=True)
class ValidationCheck:
    name: str
    category: str
    command: str
    passed: bool
    detail: str


@dataclass(frozen=True)
class ValidationResult:
    checks: tuple[ValidationCheck, ...]
    tests_detected: bool
    passed: bool
    failure_reason: str | None = None

    @property
    def summary(self) -> str:
        if self.failure_reason:
            return f"Validação reprovada: {self.failure_reason}."
        if not self.tests_detected:
            return "Nenhum comando de teste reconhecido; a validação não pode ser aprovada."
        if not self.passed:
            failed = [check.name for check in self.checks if not check.passed]
            return "Validação reprovada: " + ", ".join(failed) + "."
        checks = [check.name for check in self.checks]
        summary = "Validação aprovada: " + ", ".join(checks) + "."
        if not any(check.category == "lint" for check in self.checks):
            summary += " Nenhum lint configurado foi detectado."
        return summary


class ValidationService:
    def __init__(self, timeout_seconds: int = 300) -> None:
        self.timeout_seconds = timeout_seconds

    def discover(self, repository_path: Path) -> tuple[ValidationCommand, ...]:
        commands: list[ValidationCommand] = []
        root = repository_path.resolve()
        for package_file in _find_manifests(root, "package.json"):
            commands.extend(self._node_commands(root, package_file))
        for pyproject in _find_manifests(root, "pyproject.toml"):
            commands.extend(self._python_commands(root, pyproject))

        for go_manifest in _find_manifests(root, "go.mod"):
            working_directory = go_manifest.parent.relative_to(root)
            commands.append(
                ValidationCommand(
                    "go test ./...",
                    "test",
                    ("go", "test", "./..."),
                    working_directory,
                )
            )
            if any(
                (go_manifest.parent / name).is_file()
                for name in (".golangci.yml", ".golangci.yaml", ".golangci.toml")
            ):
                commands.append(
                    ValidationCommand(
                        "golangci-lint run",
                        "lint",
                        ("golangci-lint", "run"),
                        working_directory,
                    )
                )

        for cargo_manifest in _find_manifests(root, "Cargo.toml"):
            working_directory = cargo_manifest.parent.relative_to(root)
            commands.extend(
                [
                    ValidationCommand(
                        "cargo test",
                        "test",
                        ("cargo", "test"),
                        working_directory,
                    ),
                    ValidationCommand(
                        "cargo clippy",
                        "lint",
                        ("cargo", "clippy", "--all-targets", "--", "-D", "warnings"),
                        working_directory,
                    ),
                ]
            )

        wrapper_name = "gradlew.bat" if os.name == "nt" else "gradlew"
        for wrapper in _find_manifests(root, wrapper_name):
            commands.extend(self._gradle_commands(root, wrapper))
        commands.extend(self._dotnet_commands(repository_path))
        for pubspec in _find_manifests(root, "pubspec.yaml"):
            commands.extend(self._dart_commands(root, pubspec))
        return tuple(commands)

    def run(self, repository_path: Path) -> ValidationResult:
        commands = self.discover(repository_path)
        tests_detected = any(command.category == "test" for command in commands)
        checks = tuple(
            self._run_check(repository_path, command)
            for command in commands
        )
        passed = tests_detected and all(check.passed for check in checks)
        return ValidationResult(checks, tests_detected, passed)

    @staticmethod
    def _node_commands(
        repository_root: Path,
        package_file: Path,
    ) -> list[ValidationCommand]:
        working_directory = package_file.parent
        try:
            package_data = json.loads(package_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValidationDiscoveryError("Não foi possível ler o package.json.") from exc
        if not isinstance(package_data, dict):
            raise ValidationDiscoveryError("O package.json não contém um objeto JSON.")
        scripts = package_data.get("scripts", {})
        if not isinstance(scripts, dict):
            raise ValidationDiscoveryError("A seção scripts do package.json é inválida.")

        manager = "npm"
        if (working_directory / "pnpm-lock.yaml").is_file():
            manager = "pnpm"
        elif (working_directory / "yarn.lock").is_file():
            manager = "yarn"
        relative_directory = working_directory.relative_to(repository_root)

        commands = []
        for script, category in (("test", "test"), ("lint", "lint")):
            value = scripts.get(script)
            if not isinstance(value, str) or not value.strip():
                continue
            if script == "test" and "no test specified" in value.casefold():
                continue
            arguments = _node_arguments(manager, script)
            commands.append(
                ValidationCommand(
                    f"{manager} run {script}",
                    category,
                    arguments,
                    relative_directory,
                )
            )
        return commands

    @staticmethod
    def _python_commands(
        repository_root: Path,
        pyproject: Path,
    ) -> list[ValidationCommand]:
        working_directory = pyproject.parent
        try:
            config = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
            raise ValidationDiscoveryError("Não foi possível ler o pyproject.toml.") from exc

        tool_config = config.get("tool", {})
        pytest_configured = (
            isinstance(tool_config, dict)
            and isinstance(tool_config.get("pytest"), dict)
        ) or (
            (working_directory / "tests").is_dir()
            or any(working_directory.glob("test_*.py"))
        )
        relative_directory = working_directory.relative_to(repository_root)
        python = _project_python(working_directory)
        commands = []
        if pytest_configured:
            commands.append(
                ValidationCommand(
                    "python -m pytest -q",
                    "test",
                    (python, "-m", "pytest", "-q"),
                    relative_directory,
                )
            )
        if (
            isinstance(tool_config, dict)
            and isinstance(tool_config.get("ruff"), dict)
        ) or any(
            (working_directory / filename).is_file()
            for filename in ("ruff.toml", ".ruff.toml")
        ):
            commands.append(
                ValidationCommand(
                    "python -m ruff check .",
                    "lint",
                    (python, "-m", "ruff", "check", "."),
                    relative_directory,
                )
            )
        return commands

    @staticmethod
    def _gradle_commands(repository_root: Path, wrapper_path: Path) -> list[ValidationCommand]:
        wrapper_name = wrapper_path.name
        working_directory = wrapper_path.parent.relative_to(repository_root)
        if os.name == "nt":
            wrapper = ("cmd.exe", "/d", "/c", wrapper_name)
        else:
            wrapper = (f"./{wrapper_name}",)
        commands = [
            ValidationCommand(
                f"{wrapper_name} test",
                "test",
                (*wrapper, "test"),
                working_directory,
            )
        ]
        android_build_files = (
            wrapper_path.parent / "app" / "build.gradle",
            wrapper_path.parent / "app" / "build.gradle.kts",
        )
        if any(path.is_file() for path in android_build_files):
            commands.append(
                ValidationCommand(
                    f"{wrapper_name} lint",
                    "lint",
                    (*wrapper, "lint"),
                    working_directory,
                )
            )
        return commands

    @staticmethod
    def _dotnet_commands(repository_path: Path) -> list[ValidationCommand]:
        project_files = tuple(repository_path.glob("*.csproj"))
        solution_files = tuple(repository_path.glob("*.sln"))
        test_projects = tuple(
            path
            for path in project_files
            if path.stem.casefold().endswith((".tests", ".test"))
        )
        if not test_projects and not (repository_path / "tests").is_dir():
            return []
        if solution_files:
            target = str(solution_files[0].name)
            arguments = ("dotnet", "test", target)
            name = f"dotnet test {target}"
        elif test_projects:
            target = str(test_projects[0].name)
            arguments = ("dotnet", "test", target)
            name = f"dotnet test {target}"
        else:
            arguments = ("dotnet", "test")
            name = "dotnet test"
        return [ValidationCommand(name, "test", arguments)]

    @staticmethod
    def _dart_commands(
        repository_root: Path,
        pubspec: Path,
    ) -> list[ValidationCommand]:
        working_directory = pubspec.parent
        try:
            contents = pubspec.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ValidationDiscoveryError("Não foi possível ler o pubspec.yaml.") from exc
        is_flutter = "\n  flutter:" in contents or contents.startswith("flutter:")
        relative_directory = working_directory.relative_to(repository_root)
        commands = []
        if (working_directory / "test").is_dir():
            runner = "flutter" if is_flutter else "dart"
            commands.append(
                ValidationCommand(
                    f"{runner} test",
                    "test",
                    (runner, "test"),
                    relative_directory,
                )
            )
        if (working_directory / "analysis_options.yaml").is_file():
            runner = "flutter" if is_flutter else "dart"
            commands.append(
                ValidationCommand(
                    f"{runner} analyze",
                    "lint",
                    (runner, "analyze"),
                    relative_directory,
                )
            )
        return commands

    def _run_check(
        self,
        repository_path: Path,
        validation_command: ValidationCommand,
    ) -> ValidationCheck:
        command = " ".join(validation_command.arguments)
        environment = subprocess_environment()
        repository_root = repository_path.resolve()
        working_directory = (repository_root / validation_command.working_directory).resolve()
        if not working_directory.is_relative_to(repository_root):
            return ValidationCheck(
                validation_command.name,
                validation_command.category,
                command,
                False,
                "diretório da validação fora do workspace",
            )
        try:
            result = subprocess.run(
                validation_command.arguments,
                cwd=working_directory,
                env=environment,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=self.timeout_seconds,
                check=False,
                shell=False,
            )
        except FileNotFoundError:
            return ValidationCheck(
                validation_command.name,
                validation_command.category,
                command,
                False,
                "comando indisponível",
            )
        except PermissionError:
            return ValidationCheck(
                validation_command.name,
                validation_command.category,
                command,
                False,
                "sem permissão para executar",
            )
        except subprocess.TimeoutExpired:
            return ValidationCheck(
                validation_command.name,
                validation_command.category,
                command,
                False,
                f"excedeu {self.timeout_seconds} segundos",
            )
        if result.returncode:
            return ValidationCheck(
                validation_command.name,
                validation_command.category,
                command,
                False,
                f"falhou com código {result.returncode}",
            )
        return ValidationCheck(
            validation_command.name,
            validation_command.category,
            command,
            True,
            "aprovado",
        )
