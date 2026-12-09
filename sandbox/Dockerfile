# The sandbox image: the filesystem every attempt starts from.
#
# An image is a read-only template. A container is a running instance of one. We build
# this image once and start a throwaway container from it for every attempt, which is why
# everything slow (installing Python, installing pytest) happens here, at build time,
# and not during a run.

FROM python:3.11-slim

# Pinned on purpose. An unpinned `pip install pytest` means a run in March and a run in
# June could be graded by different test runners, and the scores would not be comparable.
# A benchmark whose environment drifts is not measuring the agent any more.
RUN pip install --no-cache-dir pytest==8.4.2

# A named non-root user. If the agent finds a way out of the container it should land as
# an unprivileged user, not as root. uid 1000 is fixed so the harness can set the same
# ownership on the files it copies in.
RUN useradd --create-home --uid 1000 --shell /bin/bash agent

# /work is where the task is staged. The harness mounts a tmpfs over it at run time, so
# this just guarantees the mount point exists.
RUN mkdir -p /work && chown agent:agent /work

ENV PYTHONPATH=/work \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /work
USER agent

# The container is a place to exec commands in, not a program. `sleep infinity` keeps it
# alive so the harness can copy files in, run the agent, copy the hidden tests in, and
# grade -- all in the same container, in the right order.
CMD ["sleep", "infinity"]
