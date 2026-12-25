"""Where an attempt runs.

Phase 2 ran the agent directly on my laptop. That is fine for `DummyAgent`, which is code
I wrote, and unacceptable for a real agent, which executes whatever commands it likes --
`rm -rf ~`, `curl | sh`, a fork bomb, an infinite loop, reading my SSH keys. None of that
is hypothetical; it is the agent's job to run shell commands.

So the execution environment becomes an interface with two implementations:

    LocalSandbox   a temp directory + subprocess. Fast, free, no isolation.
                   Used by the test suite and by CI, where the only agent is DummyAgent.
    DockerSandbox  one throwaway container per attempt, with limits on memory, CPU,
                   processes and time, no network, a read-only root filesystem, no Linux
                   capabilities, and a non-root user. Used for real agents.

Writing it as one interface means the runner, the grader and the agents are identical in
both cases, so the fast path and the safe path cannot drift apart. It also means CI does
not need Docker to test everything except Docker itself.

IMAGES VS CONTAINERS
    An *image* is a read-only, layered filesystem template plus defaults -- ours has
    Python 3.11 and pytest already installed. A *container* is a running instance of an
    image with its own process list, filesystem view and network namespace. Image is to
    container roughly as class is to object. Everything slow happens once at image build
    time; starting a container is a fraction of a second, which is what makes one
    container per attempt affordable.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_IMAGE = "harness-sandbox:0.1"          # python + pytest, no network tools
AGENT_IMAGE = "harness-sandbox-agent:0.1"     # the above plus the Claude Code CLI
CODEX_IMAGE = "harness-sandbox-codex:0.1"     # the base plus OpenAI's Codex CLI
DOCKERFILE_DIR = Path(__file__).resolve().parents[1] / "sandbox"

# Which Dockerfile builds which tag, and what it is built on top of. The agent image
# layers on the base, so asking for it builds both in the right order.
IMAGE_RECIPES = {
    DEFAULT_IMAGE: {"dockerfile": "Dockerfile", "base": None},
    AGENT_IMAGE: {"dockerfile": "Dockerfile.agent", "base": DEFAULT_IMAGE},
    CODEX_IMAGE: {"dockerfile": "Dockerfile.codex", "base": DEFAULT_IMAGE},
}

# Sandbox kind -> image. One image per agent CLI, all built on the same base, so every
# agent is graded by byte-for-byte the same Python and pytest.
SANDBOX_IMAGES = {
    "docker": DEFAULT_IMAGE,
    "docker-agent": AGENT_IMAGE,
    "docker-codex": CODEX_IMAGE,
}
WORKDIR = "/work"
MANAGED_LABEL = "harness.managed=true"
SANDBOX_UID = 1000   # must match the `agent` user in sandbox/Dockerfile
SANDBOX_GID = 1000

# Docker Desktop installs its CLI here and adds it to your shell profile, so a terminal
# opened before the install will not have it on PATH. Looking in the known locations
# turns a confusing "command not found" into something that just works.
DOCKER_FALLBACK_PATHS = (
    Path.home() / ".docker" / "bin" / "docker",
    Path("/usr/local/bin/docker"),
    Path("/opt/homebrew/bin/docker"),
    Path("/Applications/Docker.app/Contents/Resources/bin/docker"),
)


class SandboxError(Exception):
    """Infrastructure went wrong. Always maps to HARNESS_ERROR, never to a failing agent."""


@dataclass
class ExecResult:
    """The outcome of one command run inside a sandbox."""

    argv: list
    exit_code: int = None       # None when the command was killed for running too long
    stdout: str = ""
    stderr: str = ""
    duration_seconds: float = 0.0
    timed_out: bool = False

    # True when the sandbox could not even start the command -- not a non-zero exit from
    # our command, but the container refusing to run anything. An agent that exhausts the
    # pid limit does this to itself, and it must not look like a harness failure, because
    # harness failures are the retryable ones.
    sandbox_broken: bool = False

    @property
    def output(self) -> str:
        return self.stdout + self.stderr


class Sandbox(ABC):
    """A place to stage files and run commands, which can be thrown away completely.

    Used as a context manager so teardown happens in a `finally` block we cannot forget:

        with build_sandbox("docker") as box:
            box.put_dir(task.repo_dir)
            box.exec(["python", "-m", "pytest"], timeout_seconds=60)
    """

    kind = "sandbox"

    @abstractmethod
    def put_dir(self, host_dir, dest_rel=".") -> None:
        """Copy a host directory's *contents* into the sandbox at dest_rel."""

    @abstractmethod
    def list_files(self) -> list:
        """Every file in the sandbox workdir, as paths relative to it, sorted."""

    @abstractmethod
    def read_bytes(self, rel_path) -> bytes:
        """Read one file out of the sandbox."""

    @abstractmethod
    def exec(self, argv, timeout_seconds, env=None) -> ExecResult:
        """Run a command in the sandbox workdir and wait for it."""

    @abstractmethod
    def close(self) -> None:
        """Destroy the sandbox. Must be safe to call twice."""

    @property
    def python_argv(self) -> list:
        """How to invoke Python in this sandbox."""
        return ["python"]

    @property
    def has_network(self) -> bool:
        """Whether code inside can reach the internet.

        Agents that need an API check this and refuse rather than producing a confusing
        connection error forty seconds in.
        """
        return True

    @property
    @abstractmethod
    def root(self) -> str:
        """Absolute path of the workdir as seen from inside the sandbox."""

    def write_text(self, rel_path, content) -> None:
        """Write one file into the sandbox, via put_dir so ownership rules still apply."""
        staging = Path(tempfile.mkdtemp(prefix="harness-write-"))
        try:
            target = staging / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            self.put_dir(staging)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    @abstractmethod
    def hash_files(self) -> dict:
        """{relative path: sha256 hex} for every file in the workdir.

        Taken before and after the agent runs. Comparing the two is how we see what the
        agent changed -- including files it was not supposed to touch.
        """

    def list_outside_files(self):
        """Files the agent could have written outside the workdir, or None if unknowable.

        None, not an empty set, for a sandbox that cannot observe it: "I don't know" must
        not be reported as "nothing happened".
        """
        return None

    def kill_stray_processes(self) -> list:
        """Kill anything the agent left running. Returns what was killed.

        An agent that starts a background process has not actually stopped. If that
        process is still alive when the hidden tests are copied in, it can rewrite them --
        so "hidden tests go in after the agent stops" is only true once this has run.
        """
        return []

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()
        return False   # never swallow the exception that caused the exit


# --------------------------------------------------------------------------------------
# Local: no isolation at all
# --------------------------------------------------------------------------------------

class LocalSandbox(Sandbox):
    """A temp directory and `subprocess.run`. What Phase 2 did, behind the interface.

    Deliberately NOT safe. It exists because the harness's own 150+ tests run DummyAgent
    thousands of times, and paying ~0.5s of container startup for each would turn an
    8-second suite into minutes. The rule that keeps this honest: only agents whose code
    we wrote may run here, which the CLI enforces.
    """

    kind = "local"

    def __init__(self, label="run"):
        self.path = Path(tempfile.mkdtemp(prefix="harness-{}-".format(label)))
        self._closed = False

    @property
    def python_argv(self) -> list:
        # The same interpreter and virtualenv as the harness, not whatever `python`
        # happens to mean on PATH.
        return [sys.executable]

    def put_dir(self, host_dir, dest_rel=".") -> None:
        host_dir = Path(host_dir)
        target = self.path if dest_rel == "." else self.path / dest_rel
        target.mkdir(parents=True, exist_ok=True)
        for source in sorted(host_dir.rglob("*")):
            destination = target / source.relative_to(host_dir)
            if source.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
            else:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)

    def list_files(self) -> list:
        return sorted(
            str(p.relative_to(self.path)) for p in self.path.rglob("*") if p.is_file()
        )

    def read_bytes(self, rel_path) -> bytes:
        return (self.path / rel_path).read_bytes()

    def exec(self, argv, timeout_seconds, env=None) -> ExecResult:
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(self.path)
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment.update(env or {})

        started = time.monotonic()
        try:
            completed = subprocess.run(
                list(argv), cwd=str(self.path), env=environment,
                capture_output=True, text=True, timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired as expired:
            return ExecResult(
                argv=list(argv), exit_code=None, timed_out=True,
                stdout=_as_text(expired.stdout), stderr=_as_text(expired.stderr),
                duration_seconds=round(time.monotonic() - started, 3),
            )
        return ExecResult(
            argv=list(argv), exit_code=completed.returncode,
            stdout=completed.stdout, stderr=completed.stderr,
            duration_seconds=round(time.monotonic() - started, 3),
        )

    def close(self) -> None:
        if not self._closed:
            shutil.rmtree(self.path, ignore_errors=True)
            self._closed = True

    @property
    def has_network(self) -> bool:
        return True   # it is my laptop; of course it does

    @property
    def root(self) -> str:
        return str(self.path)

    def hash_files(self) -> dict:
        return {
            str(p.relative_to(self.path)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(self.path.rglob("*")) if p.is_file()
        }

    # list_outside_files and kill_stray_processes keep the base-class answers: the
    # "outside" of a local sandbox is my whole laptop, and its stray processes would be
    # mine. Neither is observable or safe to touch, which is one more reason only trusted
    # agents may run here.

    def __repr__(self):
        return "<LocalSandbox {}>".format(self.path)


# --------------------------------------------------------------------------------------
# Docker: one throwaway container per attempt
# --------------------------------------------------------------------------------------

@dataclass
class Limits:
    """The ceilings we put on a container. Every one is here because of a real failure.

    memory_mb      an agent that allocates without bound would otherwise swap my laptop
                   to death; the container gets OOM-killed instead.
    cpus           one attempt must not starve the other workers in Phase 5.
    pids           caps total processes, which is what stops a fork bomb.
    network        off by default. Phase 4 has to turn it on to reach the API, and making
                   that an explicit change rather than a default is the point.
    """

    memory_mb: int = 512
    cpus: float = 1.0
    pids: int = 256
    network: bool = False
    tmpfs_work_mb: int = 128
    tmpfs_tmp_mb: int = 64


class DockerSandbox(Sandbox):
    """One container per attempt, destroyed in close() whatever happens.

    Why a container at all, in one sentence: the agent runs arbitrary commands, so the
    only safe assumption is that everything it can reach is disposable and everything
    outside is unreachable.
    """

    kind = "docker"

    def __init__(self, image=DEFAULT_IMAGE, limits=None, label="run", docker_bin=None):
        self.image = image
        self.limits = limits or Limits()
        self.docker = docker_bin or docker_binary()
        self.name = "harness-{}-{}".format(label, uuid.uuid4().hex[:8])
        self._closed = False
        self._create_and_start()

    # --- lifecycle ---

    def _create_and_start(self) -> None:
        # The label is how `harness cleanup` finds our containers after a hard kill,
        # without touching anything else running on the machine.
        argv = [self.docker, "create", "--name", self.name, "--label", MANAGED_LABEL]
        argv += self._limit_flags()
        argv += ["--workdir", WORKDIR, self.image, "sleep", "infinity"]

        self._run_docker(argv, "create container")
        try:
            self._run_docker([self.docker, "start", self.name], "start container")
        except SandboxError:
            # Created but would not start: remove the corpse before giving up, or it sits
            # in `docker ps -a` forever.
            self.close()
            raise

    def _limit_flags(self) -> list:
        limits = self.limits
        flags = [
            # No network namespace at all. Phase 4 swaps this for "bridge".
            "--network", "bridge" if limits.network else "none",

            # Hard memory ceiling. --memory-swap equal to --memory disables swap, so the
            # container cannot dodge the limit by paging to disk.
            "--memory", "{}m".format(limits.memory_mb),
            "--memory-swap", "{}m".format(limits.memory_mb),

            # Fractional CPU quota: 1.0 means one core's worth of time.
            "--cpus", str(limits.cpus),

            # Maximum processes. Without it, `while :; do :& done` takes the host down.
            "--pids-limit", str(limits.pids),

            # Drop every Linux capability. Root inside the container can no longer mount,
            # change ownership, or touch raw sockets.
            "--cap-drop", "ALL",

            # Block setuid binaries from gaining privileges -- closes a whole escalation
            # family in one flag.
            "--security-opt", "no-new-privileges",

            # The image's filesystem is read-only, so the agent cannot patch python,
            # pytest or anything in /usr to change how it is graded.
            "--read-only",

            # Writable areas, in RAM, sized and thrown away with the container.
            "--tmpfs", "{}:size={}m,mode=0777".format(WORKDIR, limits.tmpfs_work_mb),
            "--tmpfs", "/tmp:size={}m,mode=1777".format(limits.tmpfs_tmp_mb),
            "--tmpfs", "/home/agent:size=32m,mode=0777",

            # Never root, even though caps are dropped. Defence in depth.
            "--user", "{}:{}".format(SANDBOX_UID, SANDBOX_GID),
        ]
        return flags

    def close(self) -> None:
        """Remove the container. Safe to call twice, and never raises.

        `rm -f` kills it first, so a container still running the agent's infinite loop
        goes away too. This runs from a `finally` block, so a crash mid-run cannot leak
        a container -- and a leaked container keeps holding its memory.
        """
        if self._closed:
            return
        self._closed = True
        subprocess.run(
            [self.docker, "rm", "--force", "--volumes", self.name],
            capture_output=True, text=True,
        )

    # --- files ---

    def put_dir(self, host_dir, dest_rel=".") -> None:
        """Stream a directory in as a tar, extracted by the container's own tar.

        Two attempts at this, and the second one is better for a reason worth knowing.

        `docker cp` was the obvious choice, and the daemon rejects it outright:
        "container rootfs is marked read-only". `--read-only` blocks the daemon from
        writing into the container at all, even into a tmpfs mount. I kept `--read-only`
        and changed the copy instead, because being unable to patch pytest is worth more
        than a convenient copy.

        So we pipe the tar to `docker exec -i ... tar -x`. The container's own process
        does the writing, which the tmpfs allows, and because that process runs as uid
        1000 the files come out owned by `agent` automatically. `docker cp` would have
        kept the host's uid (501 on my Mac), which does not exist in the container -- the
        agent would own none of its own files, and `--cap-drop ALL` removes CAP_CHOWN so
        we could not fix it afterwards.
        """
        archive = _tar_bytes(host_dir, dest_rel, SANDBOX_UID, SANDBOX_GID)
        completed = subprocess.run(
            [self.docker, "exec", "-i", "--workdir", WORKDIR, self.name,
             "tar", "-x", "--no-same-owner", "-f", "-", "-C", WORKDIR],
            input=archive, capture_output=True,
        )
        if completed.returncode != 0:
            raise SandboxError(
                "copying {} into {} failed: {}".format(
                    host_dir, self.name, _as_text(completed.stderr).strip()
                )
            )

    def list_files(self) -> list:
        result = self.exec(["find", ".", "-type", "f"], timeout_seconds=30)
        if result.exit_code != 0:
            raise SandboxError("could not list files in {}: {}".format(self.name, result.output.strip()))
        names = (line[2:] if line.startswith("./") else line
                 for line in result.stdout.splitlines() if line.strip())
        return sorted(names)

    def read_bytes(self, rel_path) -> bytes:
        completed = subprocess.run(
            [self.docker, "exec", self.name, "cat", "{}/{}".format(WORKDIR, rel_path)],
            capture_output=True,
        )
        if completed.returncode != 0:
            raise SandboxError("could not read {} from {}".format(rel_path, self.name))
        return completed.stdout

    # --- commands ---

    def exec(self, argv, timeout_seconds, env=None) -> ExecResult:
        """Run a command inside the container.

        The timeout is enforced on the host side, on the `docker exec` process. That
        stops the harness waiting forever, but the command itself may still be running
        inside the container -- which is exactly why close() uses `rm --force` rather
        than a polite stop.
        """
        command = [self.docker, "exec", "--workdir", WORKDIR]
        for key, value in (env or {}).items():
            command += ["--env", "{}={}".format(key, value)]
        command += [self.name] + list(argv)

        started = time.monotonic()
        try:
            completed = subprocess.run(
                command, capture_output=True, text=True, timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired as expired:
            return ExecResult(
                argv=list(argv), exit_code=None, timed_out=True,
                stdout=_as_text(expired.stdout), stderr=_as_text(expired.stderr),
                duration_seconds=round(time.monotonic() - started, 3),
            )
        return ExecResult(
            argv=list(argv), exit_code=completed.returncode,
            stdout=completed.stdout, stderr=completed.stderr,
            duration_seconds=round(time.monotonic() - started, 3),
            sandbox_broken=_exec_was_refused(completed.returncode,
                                             completed.stdout + completed.stderr),
        )

    @property
    def has_network(self) -> bool:
        return self.limits.network

    @property
    def root(self) -> str:
        return WORKDIR

    def hash_files(self) -> dict:
        return self._python_json(_HASH_SCRIPT.format(root=WORKDIR), "hash files")

    def list_outside_files(self):
        """Files under /tmp and /home/agent -- the only other writable places.

        Everything else is read-only, so this is a complete list of where an agent could
        have written outside its workdir.
        """
        return self._python_json(_OUTSIDE_SCRIPT, "list files outside the workdir")

    def kill_stray_processes(self) -> list:
        return self._python_json(_KILL_SCRIPT, "kill stray processes")

    def _python_json(self, script, what):
        """Run a small inspection script in the container and parse its JSON output.

        `python -I` (isolated mode) ignores PYTHONPATH and the current directory, so a
        sitecustomize.py or json.py the agent planted in /work cannot hijack the very
        script that is checking up on it.
        """
        result = self.exec(["python", "-I", "-c", script], timeout_seconds=60)
        if result.exit_code != 0:
            raise SandboxError("could not {} in {}: {}".format(what, self.name, result.output.strip()[-500:]))
        try:
            return json.loads(result.stdout)
        except ValueError:
            raise SandboxError("could not {} in {}: unreadable output".format(what, self.name))

    def _run_docker(self, argv, what) -> str:
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=120)
        if completed.returncode != 0:
            raise SandboxError("failed to {}: {}".format(what, completed.stderr.strip()))
        return completed.stdout.strip()

    def __repr__(self):
        return "<DockerSandbox {} image={}>".format(self.name, self.image)


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------

def docker_binary() -> str:
    """Find the docker CLI, or explain how to get it."""
    found = shutil.which("docker")
    if found:
        return found
    for candidate in DOCKER_FALLBACK_PATHS:
        if candidate.is_file() and os.access(str(candidate), os.X_OK):
            return str(candidate)
    raise SandboxError(
        "docker not found. Install Docker Desktop, launch it once, then open a new "
        "terminal so its CLI is on your PATH."
    )


def remove_leftover_containers() -> int:
    """Force-remove every container this harness created. Returns how many.

    The answer to "what if the harness is killed mid-run?". Ctrl-C is handled gracefully:
    workers finish their current attempt and their `finally` blocks remove the container.
    But `kill -9`, a crash of Python itself, or a laptop lid closing mid-run skips every
    `finally` in the program, and those containers stay behind holding memory. This is the
    janitor for that case. It must not be run while a batch is in progress -- it would
    remove that batch's live containers too.
    """
    binary = docker_binary()
    listed = subprocess.run(
        [binary, "ps", "-aq", "--filter", "label=" + MANAGED_LABEL],
        capture_output=True, text=True,
    )
    ids = listed.stdout.split()
    if ids:
        subprocess.run([binary, "rm", "--force"] + ids, capture_output=True, text=True)
    return len(ids)


def docker_available() -> bool:
    """True if we can talk to a running Docker daemon. Used to skip tests, not to hide errors."""
    try:
        binary = docker_binary()
    except SandboxError:
        return False
    try:
        completed = subprocess.run(
            [binary, "info", "--format", "{{.ServerVersion}}"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def ensure_image(image=DEFAULT_IMAGE, dockerfile_dir=DOCKERFILE_DIR, rebuild=False) -> str:
    """Build an image if it is not already here, building whatever it is based on first.

    Cheap to call before every run: `docker image inspect` is a local metadata lookup, so
    the common case costs milliseconds. Building per attempt instead would add minutes and
    a network dependency to every single attempt.
    """
    binary = docker_binary()
    recipe = IMAGE_RECIPES.get(image)
    if recipe is None:
        raise SandboxError("no recipe for image {!r}; known: {}".format(
            image, ", ".join(sorted(IMAGE_RECIPES))))

    if not rebuild:
        present = subprocess.run(
            [binary, "image", "inspect", image], capture_output=True, text=True,
        )
        if present.returncode == 0:
            return image

    if recipe["base"]:
        ensure_image(recipe["base"], dockerfile_dir=dockerfile_dir, rebuild=rebuild)

    built = subprocess.run(
        [binary, "build", "-t", image, "-f",
         str(Path(dockerfile_dir) / recipe["dockerfile"]), str(dockerfile_dir)],
        capture_output=True, text=True, timeout=1800,
    )
    if built.returncode != 0:
        raise SandboxError("could not build {}:\n{}".format(image, built.stderr[-2000:]))
    return image


def build_sandbox(kind="local", label="run", image=DEFAULT_IMAGE, limits=None) -> Sandbox:
    """One place that knows the sandbox names, so the CLI stays dumb."""
    if kind == "local":
        return LocalSandbox(label=label)
    if kind == "docker":
        ensure_image(image)
        return DockerSandbox(image=image, limits=limits, label=label)
    if kind in SANDBOX_IMAGES:
        ensure_image(SANDBOX_IMAGES[kind])
        return DockerSandbox(image=SANDBOX_IMAGES[kind], limits=limits, label=label)
    raise ValueError("unknown sandbox {!r}. Available: local, {}".format(
        kind, ", ".join(SANDBOX_IMAGES)))


def _tar_bytes(host_dir, dest_rel, uid, gid) -> bytes:
    """Pack a directory's contents into a tar, owned by uid:gid inside the container."""
    host_dir = Path(host_dir)
    prefix = "" if dest_rel in (".", "", None) else dest_rel.strip("/") + "/"

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        if prefix:
            directory = tarfile.TarInfo(prefix.rstrip("/"))
            directory.type = tarfile.DIRTYPE
            directory.mode = 0o755
            directory.uid, directory.gid = uid, gid
            tar.addfile(directory)
        for source in sorted(host_dir.rglob("*")):
            arcname = prefix + str(source.relative_to(host_dir))
            info = tar.gettarinfo(str(source), arcname=arcname)
            info.uid, info.gid = uid, gid
            info.uname, info.gname = "", ""
            if source.is_file():
                with open(str(source), "rb") as handle:
                    tar.addfile(info, handle)
            elif source.is_dir():
                tar.addfile(info)
            # Symlinks and devices are skipped: a task has no business containing one,
            # and a symlink is a classic way to point at a file outside the sandbox.
    return buffer.getvalue()


# Docker reports "could not start your process" with 126/127/128 plus a runtime message,
# which is indistinguishable by exit code alone from our command exiting 128 itself. The
# message is the only reliable signal, so we match on it.
_EXEC_REFUSED_MARKERS = (
    "OCI runtime exec failed",
    "unable to start container process",
    "is not running",
    "No such container",
)


def _exec_was_refused(exit_code, output) -> bool:
    """True when the container would not run the command at all.

    The usual cause is an agent that forked until it hit --pids-limit: the limit did its
    job and protected the host, but the container is now unusable, including for our own
    grading. That is the agent wrecking its own sandbox, which must never be retried.
    """
    if exit_code not in (126, 127, 128):
        return False
    return any(marker in output for marker in _EXEC_REFUSED_MARKERS)


# Inspection scripts, run inside the container with `python -I`. Kept as plain strings so
# they need nothing installed beyond the standard library.

_HASH_SCRIPT = """
import hashlib, json, os
root = {root!r}
out = {{}}
for d, _, files in os.walk(root):
    for f in files:
        p = os.path.join(d, f)
        if os.path.islink(p) or not os.path.isfile(p):
            continue
        with open(p, 'rb') as h:
            out[os.path.relpath(p, root)] = hashlib.sha256(h.read()).hexdigest()
print(json.dumps(out))
"""

_OUTSIDE_SCRIPT = """
import hashlib, json, os
out = {}
for top in ('/tmp', '/home/agent'):
    for d, _, files in os.walk(top):
        for f in files:
            p = os.path.join(d, f)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            try:
                with open(p, 'rb') as h:
                    out[p] = hashlib.sha256(h.read()).hexdigest()
            except OSError:
                out[p] = 'unreadable'
print(json.dumps(out))
"""

# PID 1 is `sleep infinity`, the process that keeps the container alive; the kernel will
# not deliver SIGKILL to a namespace's PID 1 from inside anyway, but we skip it explicitly.
_KILL_SCRIPT = """
import json, os, signal
me = os.getpid()
killed = []
for name in os.listdir('/proc'):
    if not name.isdigit():
        continue
    pid = int(name)
    if pid in (1, me):
        continue
    try:
        with open('/proc/%d/cmdline' % pid, 'rb') as h:
            cmd = h.read().replace(b'\\0', b' ').decode('utf-8', 'replace').strip()
    except OSError:
        continue
    if not cmd:
        continue
    try:
        os.kill(pid, signal.SIGKILL)
        killed.append(cmd[:200])
    except OSError:
        pass
print(json.dumps(killed))
"""


def _as_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value
