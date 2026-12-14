"""Reading .env, without a dependency.

`python-dotenv` does this in one import. Twenty lines of our own is worth it here: the
file holds an API key, so I would rather be able to say exactly what the parser does than
add a library to read six lines of text.

Rules, deliberately boring:
    - blank lines and lines starting with # are ignored
    - KEY=value, split on the first =
    - surrounding single or double quotes are stripped
    - no variable expansion, no multi-line values, no `export` prefix handling
    - a real environment variable always wins over the file

That last rule is the one that matters: in CI the key comes from a secret in the
environment, and locally it comes from .env. Letting the file override the environment
would mean a stale .env silently shadowing the key CI is trying to use.
"""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_ENV_PATH = Path(".env")


def load_env_file(path=DEFAULT_ENV_PATH) -> dict:
    """Parse a .env file into a dict. Returns {} if it does not exist."""
    path = Path(path)
    if not path.is_file():
        return {}

    values = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def get_secret(name, env_path=DEFAULT_ENV_PATH):
    """Look up a secret in the real environment first, then in .env. None if absent."""
    from_environment = os.environ.get(name)
    if from_environment:
        return from_environment
    return load_env_file(env_path).get(name) or None


def redact(text, secret) -> str:
    """Replace a secret with a marker wherever it appears in text.

    Every agent log and every error message goes through this before being written or
    printed. Belt and braces: the key is passed to the container as an environment
    variable and should never appear in output anyway, but "should never" is not a
    guarantee, and a leaked key in a committed log file is not recoverable by editing the
    file -- it is recoverable only by rotating the key.
    """
    if not text or not secret or len(secret) < 8:
        return text or ""
    return text.replace(secret, "***REDACTED***")
