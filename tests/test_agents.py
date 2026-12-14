"""Tests for the Agent interface and the dummy implementations."""

import pytest

from harness.agents import Agent, AgentResult, ClaudeCodeAgent, DummyAgent, build_agent


def test_agent_cannot_be_instantiated_directly():
    """The base class is an interface, not a default implementation."""
    with pytest.raises(TypeError):
        Agent()


def test_noop_agent_changes_nothing(box, tiny_task):
    box.put_dir(tiny_task.repo_dir)
    before = box.list_files()

    result = DummyAgent(mode="noop").run(box, "fix it", 60)

    assert result.ok is True
    assert result.cost_usd == 0.0
    assert box.list_files() == before
    assert box.read_bytes("calc.py") == (tiny_task.repo_dir / "calc.py").read_bytes()


def test_noop_agent_log_records_the_prompt_it_was_given(box):
    result = DummyAgent(mode="noop").run(box, "fix the off-by-one", 60)

    assert "fix the off-by-one" in result.log
    assert "mode=noop" in result.log


def test_solve_agent_copies_the_reference_fix(box, tiny_task):
    box.put_dir(tiny_task.repo_dir)

    result = DummyAgent(mode="solve", solution_dir=tiny_task.solution_dir).run(box, "fix it", 60)

    assert result.ok is True
    assert box.read_bytes("calc.py") == b"def add(a, b):\n    return a + b\n"
    assert "calc.py" in result.log


def test_solve_agent_only_writes_inside_the_sandbox(box, tiny_task, tmp_path):
    """The sandbox is the agent's only surface; nothing lands beside it."""
    sibling = tmp_path / "calc.py"

    DummyAgent(mode="solve", solution_dir=tiny_task.solution_dir).run(box, "fix it", 60)

    assert box.list_files() == ["calc.py"]
    assert not sibling.exists()


def test_solve_agent_reports_failure_for_an_empty_solution_dir(box, tmp_path):
    empty = tmp_path / "empty-solution"
    empty.mkdir()

    result = DummyAgent(mode="solve", solution_dir=empty).run(box, "fix it", 60)

    # ok=False, not an exception: a broken fixture must look different from a wrong agent.
    assert result.ok is False
    assert "no files" in result.error


def test_unknown_mode_is_rejected_at_construction():
    with pytest.raises(ValueError) as caught:
        DummyAgent(mode="cheat")

    assert "unknown DummyAgent mode" in str(caught.value)


def test_solve_mode_needs_a_solution_dir():
    with pytest.raises(ValueError):
        DummyAgent(mode="solve")


def test_agent_names_distinguish_the_modes():
    assert DummyAgent(mode="noop").name == "dummy-noop"
    assert DummyAgent(mode="solve", solution_dir=".").name == "dummy-solve"


# --- the real agent -------------------------------------------------------------------
# Phase 4 replaced the stub. Its behaviour lives in tests/test_claude_agent.py, which
# drives the whole path against a stub CLI for $0. What belongs here is the one property
# the rest of the harness depends on: it is not trusted outside a container.

def test_dummy_agents_are_trusted_and_real_ones_are_not():
    """`trusted` is what lets the CLI refuse to run an LLM outside a container."""
    assert DummyAgent(mode="noop").trusted is True
    assert ClaudeCodeAgent().trusted is False
    assert Agent.trusted is False   # the safe default for anything new


# --- the factory ----------------------------------------------------------------------

def test_build_agent_defaults_to_the_free_one():
    assert build_agent("dummy").name == "dummy-noop"
    assert build_agent("dummy-noop").name == "dummy-noop"


def test_build_agent_solve_needs_a_task(tiny_task):
    assert build_agent("dummy-solve", task=tiny_task).name == "dummy-solve"

    with pytest.raises(ValueError):
        build_agent("dummy-solve")


def test_build_agent_claude_aliases():
    assert isinstance(build_agent("claude"), ClaudeCodeAgent)
    assert isinstance(build_agent("claude-code"), ClaudeCodeAgent)


def test_build_agent_rejects_unknown_names():
    with pytest.raises(ValueError) as caught:
        build_agent("gpt-9")

    assert "unknown agent" in str(caught.value)
    assert "dummy-solve" in str(caught.value)   # the error tells you the valid options


def test_agent_result_defaults_say_nothing_about_passing():
    """An agent reports what it did; only the grader decides pass or fail."""
    result = AgentResult()

    assert not hasattr(result, "passed")
    assert result.ok is True
    assert result.cost_usd is None
