"""Shared fixtures.

`task_factory` builds a real, runnable task in a temp directory. Building fixtures in
code rather than committing them keeps `tasks/` meaning "real tasks only", and lets a
test bend exactly one thing -- a repo that hangs, a hidden test folder that is empty --
without that oddity living in the repo forever.
"""

from pathlib import Path

import pytest
import yaml

from harness.tasks import SCHEMA_VERSION, load_task

REPO_ROOT = Path(__file__).resolve().parents[1]

from harness.sandbox import LocalSandbox, docker_available

# A deliberately tiny task: add() subtracts instead of adding.
BUGGY_REPO = {"calc.py": "def add(a, b):\n    return a - b\n"}
FIXED_REPO = {"calc.py": "def add(a, b):\n    return a + b\n"}
VISIBLE = {"test_calc.py": "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"}
HIDDEN = {
    "test_calc_hidden.py": (
        "from calc import add\n\n\n"
        "def test_add():\n    assert add(1, 2) == 3\n\n\n"
        "def test_zero():\n    assert add(0, 0) == 0\n\n\n"
        "def test_negative():\n    assert add(-1, -2) == -3\n"
    )
}


def _write_dir(base: Path, files: dict) -> None:
    base.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        target = base / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


@pytest.fixture
def task_factory(tmp_path):
    """Return build(...) -> a loaded Task. Every piece is overridable."""
    counter = {"n": 0}

    def build(name=None, repo=None, visible=None, hidden=None, solution=None,
              prompt=None, timeout_seconds=60):
        counter["n"] += 1
        name = name or "tiny-task-{}".format(counter["n"])
        task_dir = tmp_path / name
        task_dir.mkdir()

        _write_dir(task_dir / "repo", BUGGY_REPO if repo is None else repo)
        _write_dir(task_dir / "visible_tests", VISIBLE if visible is None else visible)
        _write_dir(task_dir / "hidden_tests", HIDDEN if hidden is None else hidden)
        _write_dir(task_dir / "solution", FIXED_REPO if solution is None else solution)

        manifest = {
            "schema_version": SCHEMA_VERSION,
            "id": name,
            "title": "A tiny task for tests",
            "prompt": prompt or "add() returns the wrong answer. Fix it in calc.py so that add(1, 2) == 3.",
            "difficulty": "easy",
            "timeout_seconds": timeout_seconds,
        }
        (task_dir / "task.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
        return load_task(task_dir)

    return build


@pytest.fixture
def tiny_task(task_factory):
    return task_factory()


@pytest.fixture
def runs_root(tmp_path):
    return tmp_path / "runs"


# --- sandboxes ------------------------------------------------------------------------

DOCKER_READY = docker_available()
needs_docker = pytest.mark.skipif(not DOCKER_READY, reason="no running Docker daemon")


@pytest.fixture
def box():
    """A local sandbox, torn down afterwards. Fast; used by most tests."""
    with LocalSandbox(label="test") as sandbox:
        yield sandbox


@pytest.fixture(params=["local", pytest.param("docker", marks=needs_docker)])
def sandbox_kind(request):
    """Runs the test once per execution environment.

    The point of having one Sandbox interface is that the runner behaves identically in
    both. Tests that assert that behaviour take this fixture, so the fast path and the
    safe path cannot drift apart unnoticed.
    """
    return request.param
