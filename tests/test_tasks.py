"""Tests for the task loader.

Two kinds of test here:

1. Tests that build a throwaway task folder in a temp directory (pytest's `tmp_path`
   fixture) and bend one thing at a time, to prove each validation rule fires. Building
   the fixture in code rather than committing a dozen broken task folders keeps the
   `tasks/` directory meaning "real tasks only".
2. Tests over the real `tasks/` folder, so a typo in a committed task fails CI.
"""

import pytest
import yaml

from harness.tasks import (
    SCHEMA_VERSION,
    Task,
    TaskValidationError,
    load_all_tasks,
    load_task,
)

REPO_ROOT = __import__("pathlib").Path(__file__).resolve().parents[1]

GOOD_MANIFEST = {
    "schema_version": SCHEMA_VERSION,
    "id": "sample-task",
    "title": "A sample task",
    "prompt": "Fix the bug in sample.py",
    "difficulty": "easy",
    "timeout_seconds": 120,
    "tags": ["python"],
}


def make_task(tmp_path, manifest=None, name="sample-task", dirs=("repo", "visible_tests", "hidden_tests", "solution")):
    """Write a task folder and return its path.

    `manifest=None` writes GOOD_MANIFEST. Pass a dict to override it, or the string
    "skip" to write no task.yaml at all.
    """
    task_dir = tmp_path / name
    task_dir.mkdir()
    for directory in dirs:
        made = task_dir / directory
        made.mkdir()
        (made / "placeholder.py").write_text("# placeholder\n", encoding="utf-8")
    if manifest != "skip":
        payload = GOOD_MANIFEST if manifest is None else manifest
        (task_dir / "task.yaml").write_text(yaml.safe_dump(payload), encoding="utf-8")
    return task_dir


def problems_from(tmp_path, **overrides):
    """Load a task built from GOOD_MANIFEST plus overrides, and return the error list.

    A key set to None is deleted instead of overridden, which is how we test
    "required key missing".
    """
    manifest = dict(GOOD_MANIFEST)
    for key, value in overrides.items():
        if value is None:
            manifest.pop(key, None)
        else:
            manifest[key] = value
    with pytest.raises(TaskValidationError) as caught:
        load_task(make_task(tmp_path, manifest))
    return caught.value.problems


# --- the happy path ------------------------------------------------------------------

def test_loads_a_valid_task(tmp_path):
    task = load_task(make_task(tmp_path))

    assert isinstance(task, Task)
    assert task.id == "sample-task"
    assert task.title == "A sample task"
    assert task.prompt == "Fix the bug in sample.py"
    assert task.difficulty == "easy"
    assert task.timeout_seconds == 120
    assert task.tags == ("python",)


def test_directory_properties_point_inside_the_task(tmp_path):
    task = load_task(make_task(tmp_path))

    assert task.repo_dir.is_dir()
    assert task.visible_tests_dir.is_dir()
    assert task.hidden_tests_dir.is_dir()
    assert task.solution_dir.is_dir()
    assert task.repo_dir.parent == task.path


def test_task_is_immutable(tmp_path):
    task = load_task(make_task(tmp_path))

    with pytest.raises(Exception):
        task.id = "something-else"


def test_tags_default_to_empty(tmp_path):
    manifest = dict(GOOD_MANIFEST)
    del manifest["tags"]

    assert load_task(make_task(tmp_path, manifest)).tags == ()


def test_prompt_whitespace_is_trimmed(tmp_path):
    task = load_task(make_task(tmp_path, dict(GOOD_MANIFEST, prompt="  fix it  \n")))

    assert task.prompt == "fix it"


# --- the folder itself ----------------------------------------------------------------

def test_missing_folder(tmp_path):
    with pytest.raises(TaskValidationError) as caught:
        load_task(tmp_path / "nope")

    assert "folder does not exist" in str(caught.value)


def test_path_is_a_file(tmp_path):
    a_file = tmp_path / "not-a-folder"
    a_file.write_text("hi", encoding="utf-8")

    with pytest.raises(TaskValidationError) as caught:
        load_task(a_file)

    assert "expected a folder" in str(caught.value)


def test_missing_manifest(tmp_path):
    with pytest.raises(TaskValidationError) as caught:
        load_task(make_task(tmp_path, manifest="skip"))

    assert "missing task.yaml" in str(caught.value)


def test_unparseable_yaml(tmp_path):
    task_dir = make_task(tmp_path)
    (task_dir / "task.yaml").write_text("id: [unclosed\n", encoding="utf-8")

    with pytest.raises(TaskValidationError) as caught:
        load_task(task_dir)

    assert "not valid YAML" in str(caught.value)


def test_empty_yaml(tmp_path):
    task_dir = make_task(tmp_path)
    (task_dir / "task.yaml").write_text("", encoding="utf-8")

    with pytest.raises(TaskValidationError) as caught:
        load_task(task_dir)

    assert "empty" in str(caught.value)


def test_yaml_that_is_not_a_mapping(tmp_path):
    task_dir = make_task(tmp_path)
    (task_dir / "task.yaml").write_text("- just\n- a\n- list\n", encoding="utf-8")

    with pytest.raises(TaskValidationError) as caught:
        load_task(task_dir)

    assert "must contain a mapping" in str(caught.value)


# --- one test per field rule ----------------------------------------------------------

@pytest.mark.parametrize("key", ["id", "title", "prompt", "difficulty", "timeout_seconds", "schema_version"])
def test_each_required_key_is_required(tmp_path, key):
    problems = problems_from(tmp_path, **{key: None})

    assert any("missing required key '{}'".format(key) in p for p in problems)


def test_unknown_key_is_rejected(tmp_path):
    problems = problems_from(tmp_path, timout_seconds=300)

    assert any("unknown key 'timout_seconds'" in p for p in problems)


def test_wrong_schema_version(tmp_path):
    problems = problems_from(tmp_path, schema_version=99)

    assert any("schema_version is 99" in p for p in problems)


@pytest.mark.parametrize("bad_id", ["Sample-Task", "sample task", "sample_task", "-sample", "sample--task", ""])
def test_malformed_ids(tmp_path, bad_id):
    problems = problems_from(tmp_path, id=bad_id)

    assert any("id" in p for p in problems)


def test_id_must_match_folder_name(tmp_path):
    manifest = dict(GOOD_MANIFEST, id="a-different-id")

    with pytest.raises(TaskValidationError) as caught:
        load_task(make_task(tmp_path, manifest, name="sample-task"))

    assert "does not match folder name" in str(caught.value)


@pytest.mark.parametrize("field", ["title", "prompt"])
def test_blank_text_fields_are_rejected(tmp_path, field):
    problems = problems_from(tmp_path, **{field: "   "})

    assert any("{} must be a non-empty string".format(field) in p for p in problems)


def test_unknown_difficulty(tmp_path):
    problems = problems_from(tmp_path, difficulty="trivial")

    assert any("difficulty 'trivial'" in p for p in problems)


@pytest.mark.parametrize("bad_timeout", [0, -5, "300", 3.5, True, 999999])
def test_bad_timeouts(tmp_path, bad_timeout):
    problems = problems_from(tmp_path, timeout_seconds=bad_timeout)

    assert any("timeout_seconds" in p for p in problems)


@pytest.mark.parametrize("bad_tags", ["python", [1, 2], ["", "ok"], {"a": 1}])
def test_bad_tags(tmp_path, bad_tags):
    problems = problems_from(tmp_path, tags=bad_tags)

    assert any("tags must be a list" in p for p in problems)


# --- required directories -------------------------------------------------------------

@pytest.mark.parametrize("missing", ["repo", "visible_tests", "hidden_tests", "solution"])
def test_each_directory_is_required(tmp_path, missing):
    dirs = [d for d in ("repo", "visible_tests", "hidden_tests", "solution") if d != missing]

    with pytest.raises(TaskValidationError) as caught:
        load_task(make_task(tmp_path, dirs=dirs))

    assert "missing {}/ directory".format(missing) in str(caught.value)


def test_empty_directory_is_rejected(tmp_path):
    task_dir = make_task(tmp_path)
    (task_dir / "hidden_tests" / "placeholder.py").unlink()

    with pytest.raises(TaskValidationError) as caught:
        load_task(task_dir)

    assert "hidden_tests/ contains no files" in str(caught.value)


def test_directory_that_is_actually_a_file(tmp_path):
    task_dir = make_task(tmp_path, dirs=("visible_tests", "hidden_tests", "solution"))
    (task_dir / "repo").write_text("not a directory", encoding="utf-8")

    with pytest.raises(TaskValidationError) as caught:
        load_task(task_dir)

    assert "repo must be a directory" in str(caught.value)


# --- every problem at once, not just the first ----------------------------------------

def test_all_problems_are_reported_together(tmp_path):
    manifest = {"schema_version": SCHEMA_VERSION, "id": "sample-task", "difficulty": "impossible"}

    with pytest.raises(TaskValidationError) as caught:
        load_task(make_task(tmp_path, manifest, dirs=("repo", "visible_tests")))

    problems = caught.value.problems
    assert len(problems) >= 5
    assert any("missing required key 'title'" in p for p in problems)
    assert any("missing required key 'prompt'" in p for p in problems)
    assert any("missing required key 'timeout_seconds'" in p for p in problems)
    assert any("difficulty 'impossible'" in p for p in problems)
    assert any("missing hidden_tests/ directory" in p for p in problems)
    assert any("missing solution/ directory" in p for p in problems)


# --- load_all_tasks -------------------------------------------------------------------

def test_load_all_tasks_sorted_by_id(tmp_path):
    make_task(tmp_path, dict(GOOD_MANIFEST, id="zebra"), name="zebra")
    make_task(tmp_path, dict(GOOD_MANIFEST, id="alpha"), name="alpha")

    assert [t.id for t in load_all_tasks(tmp_path)] == ["alpha", "zebra"]


def test_load_all_tasks_ignores_hidden_and_underscore_folders(tmp_path):
    make_task(tmp_path, dict(GOOD_MANIFEST, id="alpha"), name="alpha")
    (tmp_path / ".cache").mkdir()
    (tmp_path / "_draft").mkdir()

    assert [t.id for t in load_all_tasks(tmp_path)] == ["alpha"]


def test_load_all_tasks_fails_on_one_bad_task(tmp_path):
    make_task(tmp_path, dict(GOOD_MANIFEST, id="alpha"), name="alpha")
    make_task(tmp_path, manifest="skip", name="broken")

    with pytest.raises(TaskValidationError):
        load_all_tasks(tmp_path)


def test_load_all_tasks_missing_directory(tmp_path):
    with pytest.raises(TaskValidationError) as caught:
        load_all_tasks(tmp_path / "nope")

    assert "tasks directory does not exist" in str(caught.value)


# --- the tasks we actually committed --------------------------------------------------

def real_tasks():
    return load_all_tasks(REPO_ROOT / "tasks")


def test_the_real_tasks_all_load():
    tasks = real_tasks()

    assert len(tasks) >= 3
    assert len(set(t.id for t in tasks)) == len(tasks)


@pytest.mark.parametrize("task", real_tasks(), ids=lambda t: t.id)
def test_real_task_shape(task):
    # The prompt is what the agent is graded on understanding, so it must say something.
    assert len(task.prompt) > 40
    # The agent must have at least one test it is allowed to run.
    assert any(task.visible_tests_dir.glob("test_*.py"))
    # The grader must have something to grade with.
    assert any(task.hidden_tests_dir.glob("test_*.py"))
    # The reference fix must cover the same module names as the starting repo.
    repo_modules = set(p.name for p in task.repo_dir.glob("*.py"))
    solution_modules = set(p.name for p in task.solution_dir.glob("*.py"))
    assert solution_modules and solution_modules <= repo_modules


@pytest.mark.parametrize("task", real_tasks(), ids=lambda t: t.id)
def test_hidden_tests_are_stricter_than_visible_tests(task):
    visible = sum(1 for _ in task.visible_tests_dir.rglob("test_*.py"))
    hidden_cases = sum(
        line.strip().startswith("def test_")
        for path in task.hidden_tests_dir.rglob("test_*.py")
        for line in path.read_text(encoding="utf-8").splitlines()
    )
    visible_cases = sum(
        line.strip().startswith("def test_")
        for path in task.visible_tests_dir.rglob("test_*.py")
        for line in path.read_text(encoding="utf-8").splitlines()
    )

    assert visible >= 1
    assert hidden_cases > visible_cases


@pytest.mark.parametrize("folder", ["visible_tests", "hidden_tests"])
@pytest.mark.parametrize("config", ["conftest.py", "pytest.ini", "pyproject.toml"])
def test_task_tests_may_not_depend_on_pytest_config(tmp_path, folder, config):
    """The grader runs with --noconftest and its own ini, so a task's tests must stand
    alone. A config file in them would be silently ignored; this makes it loud."""
    task_dir = make_task(tmp_path)
    (task_dir / folder / config).write_text("# config\n", encoding="utf-8")

    with pytest.raises(TaskValidationError) as caught:
        load_task(task_dir)

    assert "{}/ contains {}".format(folder, config) in str(caught.value)
