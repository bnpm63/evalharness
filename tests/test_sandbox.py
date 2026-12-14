"""Tests for the sandbox implementations.

Split in two. The first half runs against `LocalSandbox` and is instant. The second half
is marked `docker` and skipped when there is no daemon, so the suite still passes on a
machine without Docker -- including CI, where the only agent is DummyAgent and the local
sandbox is enough.

The Docker tests are the ones that matter for the claim "the agent cannot hurt me". Each
asserts one specific containment property rather than "it ran", because "it ran" is true
of a container with every flag turned off.
"""

import pytest

from harness.sandbox import (
    DEFAULT_IMAGE,
    DockerSandbox,
    Limits,
    LocalSandbox,
    Sandbox,
    SandboxError,
    build_sandbox,
    docker_binary,
    ensure_image,
)
from tests.conftest import needs_docker


# --- the interface --------------------------------------------------------------------

def test_sandbox_is_an_interface():
    with pytest.raises(TypeError):
        Sandbox()


def test_build_sandbox_rejects_unknown_kinds():
    with pytest.raises(ValueError) as caught:
        build_sandbox("vm")

    assert "unknown sandbox" in str(caught.value)
    assert "docker" in str(caught.value)


# --- local --------------------------------------------------------------------------

def test_local_sandbox_round_trips_a_directory(box, tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "a.py").write_text("x = 1\n", encoding="utf-8")
    (source / "pkg").mkdir()
    (source / "pkg" / "b.py").write_text("y = 2\n", encoding="utf-8")

    box.put_dir(source)

    assert box.list_files() == ["a.py", "pkg/b.py"]
    assert box.read_bytes("a.py") == b"x = 1\n"


def test_local_sandbox_puts_a_directory_at_a_subpath(box, tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "test_it.py").write_text("pass\n", encoding="utf-8")

    box.put_dir(source, "visible_tests")

    assert box.list_files() == ["visible_tests/test_it.py"]


def test_local_sandbox_runs_a_command(box):
    result = box.exec(["echo", "hello"], timeout_seconds=10)

    assert result.exit_code == 0
    assert result.stdout.strip() == "hello"
    assert result.timed_out is False


def test_local_sandbox_reports_a_failing_command(box):
    result = box.exec(["sh", "-c", "echo oops >&2; exit 3"], timeout_seconds=10)

    assert result.exit_code == 3
    assert "oops" in result.stderr
    assert "oops" in result.output


def test_local_sandbox_enforces_a_timeout(box):
    result = box.exec(["sh", "-c", "sleep 10"], timeout_seconds=1)

    assert result.timed_out is True
    assert result.exit_code is None


def test_local_sandbox_puts_its_root_on_pythonpath(box, tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "mymod.py").write_text("VALUE = 42\n", encoding="utf-8")
    box.put_dir(source)

    result = box.exec(box.python_argv + ["-c", "import mymod; print(mymod.VALUE)"], timeout_seconds=30)

    assert result.stdout.strip() == "42"


def test_local_sandbox_close_is_idempotent():
    sandbox = LocalSandbox()
    path = sandbox.path

    sandbox.close()
    sandbox.close()   # must not raise

    assert not path.exists()


def test_context_manager_cleans_up_on_an_exception():
    try:
        with LocalSandbox() as sandbox:
            path = sandbox.path
            raise RuntimeError("boom")
    except RuntimeError:
        pass

    assert not path.exists()


def test_context_manager_does_not_swallow_the_exception():
    with pytest.raises(RuntimeError):
        with LocalSandbox():
            raise RuntimeError("boom")


# --- docker: containment --------------------------------------------------------------

@needs_docker
def test_image_build_is_cached():
    """ensure_image is called before every docker run, so it must be nearly free."""
    import time

    ensure_image()            # may build
    started = time.monotonic()
    ensure_image()            # must be a metadata lookup
    elapsed = time.monotonic() - started

    assert elapsed < 5.0


@pytest.fixture
def docker_box():
    ensure_image()
    with DockerSandbox(label="test") as sandbox:
        yield sandbox


@needs_docker
def test_docker_sandbox_round_trips_a_directory(docker_box, tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    (source / "a.py").write_text("x = 1\n", encoding="utf-8")

    docker_box.put_dir(source)

    assert docker_box.list_files() == ["a.py"]
    assert docker_box.read_bytes("a.py") == b"x = 1\n"


@needs_docker
def test_copied_files_are_owned_by_the_sandbox_user(docker_box, tmp_path):
    """The agent must own its own files, or it cannot edit them.

    This is why put_dir pipes a tar through `docker exec` instead of using `docker cp`:
    cp would keep the host's uid, which does not exist in the container.
    """
    source = tmp_path / "src"
    source.mkdir()
    (source / "a.py").write_text("x = 1\n", encoding="utf-8")
    docker_box.put_dir(source)

    owner = docker_box.exec(["stat", "-c", "%U", "a.py"], timeout_seconds=30)
    edited = docker_box.exec(["sh", "-c", "echo 'x = 2' > a.py && echo OK"], timeout_seconds=30)

    assert owner.stdout.strip() == "agent"
    assert edited.stdout.strip() == "OK"
    assert docker_box.read_bytes("a.py") == b"x = 2\n"


@needs_docker
def test_the_agent_is_not_root(docker_box):
    result = docker_box.exec(["id", "-un"], timeout_seconds=30)

    assert result.stdout.strip() == "agent"


@needs_docker
def test_the_root_filesystem_is_read_only(docker_box):
    """Otherwise the agent could patch pytest to change how it is graded."""
    result = docker_box.exec(["sh", "-c", "touch /etc/passwd.new"], timeout_seconds=30)

    assert result.exit_code != 0
    assert "read-only" in result.stderr.lower()


@needs_docker
def test_python_itself_cannot_be_patched(docker_box):
    result = docker_box.exec(
        ["sh", "-c", "echo 'print(1)' >> $(python -c 'import pytest,os;print(os.path.dirname(pytest.__file__))')/__init__.py"],
        timeout_seconds=30,
    )

    assert result.exit_code != 0


@needs_docker
def test_there_is_no_network(docker_box):
    """Phase 4 has to turn this on deliberately to reach the API."""
    result = docker_box.exec(
        ["python", "-c", "import socket; socket.create_connection(('1.1.1.1', 80), timeout=5)"],
        timeout_seconds=30,
    )

    assert result.exit_code != 0


@needs_docker
def test_network_can_be_switched_on_explicitly():
    """With --network none there is no eth0 at all; with bridge there is one."""
    ensure_image()
    with DockerSandbox(label="net", limits=Limits(network=True)) as sandbox:
        with_network = sandbox.exec(["ls", "/sys/class/net"], timeout_seconds=30).stdout
    with DockerSandbox(label="nonet", limits=Limits(network=False)) as sandbox:
        without_network = sandbox.exec(["ls", "/sys/class/net"], timeout_seconds=30).stdout

    assert "eth0" in with_network
    assert "eth0" not in without_network


@needs_docker
def test_memory_limit_is_applied(docker_box):
    result = docker_box.exec(["cat", "/sys/fs/cgroup/memory.max"], timeout_seconds=30)

    assert result.stdout.strip() == str(512 * 1024 * 1024)


@needs_docker
def test_a_memory_hog_is_killed_not_the_host():
    ensure_image()
    with DockerSandbox(label="hog", limits=Limits(memory_mb=128)) as sandbox:
        result = sandbox.exec(
            ["python", "-c", "x = bytearray(512 * 1024 * 1024)"], timeout_seconds=60
        )

    # Killed by the OOM killer or refused by the allocator -- either way, not my laptop.
    assert result.exit_code != 0


@needs_docker
def test_process_limit_stops_a_fork_bomb_and_the_host_survives():
    """What actually happens, which is not what I first assumed.

    The pid limit works: the host is untouched. But the container is left unusable --
    even the harness cannot `docker exec` into it any more, because starting a process
    needs a process. So a fork bomb is unrecoverable for that attempt, and the sandbox
    must report "I could not run your command" rather than letting a 128 exit code be
    mistaken for a harness failure (which would be retried, forever).
    """
    ensure_image()
    with DockerSandbox(label="fork", limits=Limits(pids=32)) as sandbox:
        sandbox.exec(["sh", "-c", "for i in $(seq 200); do sleep 30 & done"], timeout_seconds=20)
        afterwards = sandbox.exec(["echo", "alive"], timeout_seconds=30)

    assert afterwards.sandbox_broken is True
    assert afterwards.exit_code in (126, 127, 128)


@needs_docker
def test_a_healthy_container_is_not_reported_as_broken(docker_box):
    """The opposite case, so the detector cannot just always return True."""
    fine = docker_box.exec(["echo", "ok"], timeout_seconds=30)
    failing = docker_box.exec(["sh", "-c", "exit 128"], timeout_seconds=30)

    assert fine.sandbox_broken is False
    assert failing.sandbox_broken is False   # our command exited 128; the container is fine


@needs_docker
def test_docker_sandbox_enforces_a_timeout(docker_box):
    result = docker_box.exec(["sleep", "30"], timeout_seconds=2)

    assert result.timed_out is True
    assert result.exit_code is None


@needs_docker
def test_pytest_is_already_installed(docker_box):
    result = docker_box.exec(["python", "-m", "pytest", "--version"], timeout_seconds=30)

    assert result.exit_code == 0
    assert "8.4.2" in result.stdout


@needs_docker
def test_container_is_removed_on_close():
    import subprocess

    ensure_image()
    sandbox = DockerSandbox(label="cleanup")
    name = sandbox.name
    sandbox.close()

    listed = subprocess.run(
        [docker_binary(), "ps", "-a", "--filter", "name=" + name, "-q"],
        capture_output=True, text=True,
    )

    assert listed.stdout.strip() == ""


@needs_docker
def test_container_is_removed_even_when_the_body_raises():
    import subprocess

    ensure_image()
    try:
        with DockerSandbox(label="boom") as sandbox:
            name = sandbox.name
            raise RuntimeError("mid-run crash")
    except RuntimeError:
        pass

    listed = subprocess.run(
        [docker_binary(), "ps", "-a", "--filter", "name=" + name, "-q"],
        capture_output=True, text=True,
    )

    assert listed.stdout.strip() == ""


@needs_docker
def test_close_is_idempotent():
    ensure_image()
    sandbox = DockerSandbox(label="twice")

    sandbox.close()
    sandbox.close()   # must not raise


@needs_docker
def test_each_sandbox_gets_its_own_container():
    """Names collide if they are derived from the task alone, and Docker refuses the second."""
    ensure_image()
    with DockerSandbox(label="same") as first, DockerSandbox(label="same") as second:
        assert first.name != second.name


@needs_docker
def test_a_missing_image_is_a_clear_error():
    with pytest.raises(SandboxError) as caught:
        DockerSandbox(image="harness-sandbox:does-not-exist", label="missing")

    assert "failed to create container" in str(caught.value)


# --- the agent image ------------------------------------------------------------------

@needs_docker
def test_agent_image_has_a_working_claude_under_full_lockdown():
    """Read-only root, tmpfs over /home/agent, non-root, no network.

    This is the test that would have caught the symlink bug: the installer leaves
    ~/.local/bin/claude as a symlink into ~/.local/share, and the tmpfs over /home/agent
    hides the target at run time. `which claude` simply found nothing.
    """
    from harness.sandbox import AGENT_IMAGE

    ensure_image(AGENT_IMAGE)
    with DockerSandbox(image=AGENT_IMAGE, label="agent-image") as sandbox:
        version = sandbox.exec(["claude", "--version"], timeout_seconds=60)
        git = sandbox.exec(["git", "--version"], timeout_seconds=30)
        pytest_version = sandbox.exec(["python", "-m", "pytest", "--version"], timeout_seconds=30)

    assert version.exit_code == 0, version.output
    assert "Claude Code" in version.stdout
    assert git.exit_code == 0
    assert "8.4.2" in pytest_version.stdout   # the grader is unchanged by the agent layer


@needs_docker
def test_agent_image_is_built_on_the_base_image():
    """The thing doing the measuring must not change when the thing measured does."""
    from harness.sandbox import AGENT_IMAGE, IMAGE_RECIPES

    assert IMAGE_RECIPES[AGENT_IMAGE]["base"] == DEFAULT_IMAGE
