"""Loading and validating tasks.

A task is a folder on disk. That is the whole format:

    tasks/fix-off-by-one/
        task.yaml          metadata + the prompt we hand to the agent
        repo/              the starting code, with the defect in it   -> agent sees this
        visible_tests/     a weak test the agent may run and read     -> agent sees this
        hidden_tests/      the graded tests                           -> agent NEVER sees
        solution/          reference fix, used by DummyAgent + task sanity checks

Only `repo/` and `visible_tests/` are ever copied into the sandbox while the agent is
running. `hidden_tests/` goes in after the agent has stopped; `solution/` never goes in
at all unless we are deliberately running the "known fix" dummy agent.

This module does one job: turn that folder into a validated `Task` object, or raise a
clear error. Validating early means a typo in task.yaml fails in milliseconds instead of
failing confusingly two minutes into a container run.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

# The only schema version this code understands. If we ever change the task format in a
# way that breaks old tasks, we bump this and can then give a precise error instead of a
# mysterious KeyError.
SCHEMA_VERSION = 1

DIFFICULTIES = ("easy", "medium", "hard")
MAX_TIMEOUT_SECONDS = 3600

# Keys allowed in task.yaml. Anything else is a typo and we say so, rather than silently
# ignoring it -- "timout_seconds: 300" should not quietly become the default timeout.
REQUIRED_KEYS = frozenset({"schema_version", "id", "title", "prompt", "difficulty", "timeout_seconds"})
OPTIONAL_KEYS = frozenset({"tags"})
ALLOWED_KEYS = REQUIRED_KEYS | OPTIONAL_KEYS

# Task ids become folder names, container names, and database keys, so keep them boring:
# lowercase letters, digits and single hyphens.
ID_PATTERN = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

# Directories every task must have. The value says whether it must contain at least one file.
REQUIRED_DIRS = {
    "repo": True,
    "visible_tests": True,
    "hidden_tests": True,
    "solution": True,
}


class TaskValidationError(Exception):
    """Raised when a task folder is missing, malformed, or inconsistent.

    Carries every problem found, not just the first, so fixing a task is one pass
    instead of a guessing game.
    """

    def __init__(self, path, problems):
        self.path = Path(path)
        self.problems = list(problems)
        details = "\n".join("  - " + p for p in self.problems)
        super().__init__("Invalid task at {}:\n{}".format(self.path, details))


@dataclass(frozen=True)
class Task:
    """One validated task, ready to run.

    Frozen (immutable) on purpose: a loaded task is a fact about what is on disk. If some
    later stage could mutate it, two runs of the "same" task might not be the same task,
    and the results would not be comparable.
    """

    id: str
    title: str
    prompt: str
    difficulty: str
    timeout_seconds: int
    path: Path
    tags: tuple = field(default=())

    # --- Where the pieces live. Derived, so they can never disagree with `path`. ---

    @property
    def repo_dir(self) -> Path:
        """The starting code. Copied into the sandbox."""
        return self.path / "repo"

    @property
    def visible_tests_dir(self) -> Path:
        """Tests the agent is allowed to see and run. Copied into the sandbox."""
        return self.path / "visible_tests"

    @property
    def hidden_tests_dir(self) -> Path:
        """The graded tests. Copied in only after the agent has stopped."""
        return self.path / "hidden_tests"

    @property
    def solution_dir(self) -> Path:
        """Reference fix. Never copied in during a real run."""
        return self.path / "solution"


def load_task(path) -> Task:
    """Read and validate one task folder.

    Raises TaskValidationError listing every problem found.
    """
    path = Path(path)
    problems = []

    if not path.exists():
        raise TaskValidationError(path, ["folder does not exist"])
    if not path.is_dir():
        raise TaskValidationError(path, ["expected a folder, found a file"])

    data = _load_yaml(path, problems)
    if data is None:
        # Nothing else can be checked without the metadata, so stop here.
        raise TaskValidationError(path, problems)

    _check_keys(data, problems)
    _check_schema_version(data, problems)
    task_id = _check_id(data, path, problems)
    title = _check_text(data, "title", problems)
    prompt = _check_text(data, "prompt", problems)
    difficulty = _check_difficulty(data, problems)
    timeout = _check_timeout(data, problems)
    tags = _check_tags(data, problems)
    _check_dirs(path, problems)

    if problems:
        raise TaskValidationError(path, problems)

    return Task(
        id=task_id,
        title=title,
        prompt=prompt,
        difficulty=difficulty,
        timeout_seconds=timeout,
        path=path.resolve(),
        tags=tags,
    )


def load_all_tasks(tasks_dir) -> list:
    """Load every task folder inside `tasks_dir`, sorted by id.

    Fails loudly if any single task is invalid: a benchmark that quietly skips a broken
    task reports a pass rate over a set you did not choose.
    """
    tasks_dir = Path(tasks_dir)
    if not tasks_dir.is_dir():
        raise TaskValidationError(tasks_dir, ["tasks directory does not exist"])

    candidates = sorted(
        child for child in tasks_dir.iterdir()
        if child.is_dir() and not child.name.startswith((".", "_"))
    )
    tasks = [load_task(child) for child in candidates]

    seen = {}
    for task in tasks:
        if task.id in seen:
            raise TaskValidationError(
                task.path, ["duplicate task id {!r}, already used by {}".format(task.id, seen[task.id])]
            )
        seen[task.id] = task.path
    return tasks


# --------------------------------------------------------------------------------------
# One small checker per rule. Each appends to `problems` and returns a usable value, so
# load_task() reads like the list of rules and we collect every error in one pass.
# --------------------------------------------------------------------------------------

def _load_yaml(path: Path, problems: list):
    manifest = path / "task.yaml"
    if not manifest.is_file():
        problems.append("missing task.yaml")
        return None
    try:
        # safe_load, never load: yaml.load can construct arbitrary Python objects, which
        # would turn "read a config file" into "execute whatever the file says".
        data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        problems.append("task.yaml is not valid YAML: {}".format(exc))
        return None
    if data is None:
        problems.append("task.yaml is empty")
        return None
    if not isinstance(data, dict):
        problems.append("task.yaml must contain a mapping of keys to values, found {}".format(type(data).__name__))
        return None
    return data


def _check_keys(data: dict, problems: list) -> None:
    for key in sorted(REQUIRED_KEYS - set(data)):
        problems.append("task.yaml is missing required key {!r}".format(key))
    for key in sorted(set(data) - ALLOWED_KEYS):
        problems.append("task.yaml has unknown key {!r} (allowed: {})".format(key, ", ".join(sorted(ALLOWED_KEYS))))


def _check_schema_version(data: dict, problems: list) -> None:
    version = data.get("schema_version")
    if version is None:
        return
    if version != SCHEMA_VERSION:
        problems.append("schema_version is {!r}, this harness understands {}".format(version, SCHEMA_VERSION))


def _check_id(data: dict, path: Path, problems: list):
    task_id = data.get("id")
    if task_id is None:
        return None
    if not isinstance(task_id, str) or not task_id.strip():
        problems.append("id must be a non-empty string")
        return None
    if not ID_PATTERN.match(task_id):
        problems.append("id {!r} must be lowercase letters, digits and single hyphens".format(task_id))
        return None
    if task_id != path.name:
        problems.append("id {!r} does not match folder name {!r}".format(task_id, path.name))
    return task_id


def _check_text(data: dict, key: str, problems: list):
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        problems.append("{} must be a non-empty string".format(key))
        return None
    return value.strip()


def _check_difficulty(data: dict, problems: list):
    difficulty = data.get("difficulty")
    if difficulty is None:
        return None
    if difficulty not in DIFFICULTIES:
        problems.append("difficulty {!r} must be one of {}".format(difficulty, ", ".join(DIFFICULTIES)))
        return None
    return difficulty


def _check_timeout(data: dict, problems: list):
    timeout = data.get("timeout_seconds")
    if timeout is None:
        return None
    # bool is a subclass of int in Python, so `True` would otherwise pass as 1 second.
    if isinstance(timeout, bool) or not isinstance(timeout, int):
        problems.append("timeout_seconds must be a whole number of seconds")
        return None
    if timeout <= 0:
        problems.append("timeout_seconds must be greater than 0, found {}".format(timeout))
        return None
    if timeout > MAX_TIMEOUT_SECONDS:
        problems.append("timeout_seconds {} is above the {}s cap".format(timeout, MAX_TIMEOUT_SECONDS))
        return None
    return timeout


def _check_tags(data: dict, problems: list):
    tags = data.get("tags", [])
    if isinstance(tags, (list, tuple)) and all(isinstance(t, str) and t.strip() for t in tags):
        return tuple(t.strip() for t in tags)
    problems.append("tags must be a list of non-empty strings")
    return ()


def _check_dirs(path: Path, problems: list) -> None:
    for name, must_have_files in REQUIRED_DIRS.items():
        directory = path / name
        if not directory.exists():
            problems.append("missing {}/ directory".format(name))
            continue
        if not directory.is_dir():
            problems.append("{} must be a directory".format(name))
            continue
        if must_have_files and not any(p.is_file() for p in directory.rglob("*")):
            problems.append("{}/ contains no files".format(name))

    # The grader runs pytest with --noconftest and its own ini file, so that nothing the
    # agent writes can change how grading runs. The cost is that a task's own tests may not
    # depend on a conftest.py or pytest config either -- they would silently be ignored.
    # Rejecting them here turns "silently ignored" into a clear error at load time.
    for name in ("visible_tests", "hidden_tests"):
        directory = path / name
        if not directory.is_dir():
            continue
        for config in ("conftest.py", "pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml"):
            if any(directory.rglob(config)):
                problems.append(
                    "{}/ contains {}: the grader ignores it, so tests must be self-contained".format(name, config))
