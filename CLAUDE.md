# CLAUDE.md: Coding Agent Eval Harness

## Who I am and how to work with me

I'm a CS student building this project to learn, put it on my resume, and explain every
part of it in interviews (an engineer will ask me about my code line by line and about
system design). I'm newer to backend, Docker, and system design. I learn fast when things
are explained plainly.

**The goal is not just working code. The goal is that I understand and can explain all of it.**

## Teaching rules (follow these every session)

1. **Plan before code.** Before each phase, explain in plain English what we'll build, why,
   and which new concepts it uses. Wait for my "go" before writing code.
2. **Small steps.** Implement one small piece at a time. After each piece, show me how to run
   it and what output to expect. Let me run the commands myself.
3. **Define every new term** the first time it appears (e.g. "a worker pool is...").
4. **Explain the why.** For each design choice, say what the alternative was and why we
   didn't pick it.
5. **No magic.** Prefer simple, readable code over clever code. No extra libraries without
   asking me first and saying what each one does.
6. **Commit after each working step** with a clear message, so I have an undo button.
7. **Never edit or delete a test to make it pass.** If a test fails, find the real cause.
8. **End of every phase:** update `KNOWLEDGE.md` (format below), then ask me 3 quiz
   questions about what we just built. Wait for my answers, correct me, and only then move on.

## KNOWLEDGE.md format (add one section per phase)

Keep `KNOWLEDGE.md` in the repo root. It is my study guide for interviews. For each phase add:

- **What we built:** 2–3 sentences.
- **How it works:** a step-by-step walkthrough of the code path, naming the files and functions.
- **Key concepts:** each new concept defined in 1–3 plain sentences.
- **Decisions and trade-offs:** what we chose, the alternative, and why.
- **Likely interview questions:** 3–5 questions with short model answers in my voice.
- **Explain it yourself:** 2 prompts I should be able to answer out loud without notes.

Also keep a top section in KNOWLEDGE.md called **"60-second pitch"** that summarizes the whole
project, and update it as the project grows.

## Project summary

A harness that measures how well AI coding agents solve programming tasks:

- **Tasks:** small repos with a bug or missing feature, a prompt, and hidden tests.
- **Sandbox:** each attempt runs in an isolated Docker container with CPU, memory, and time limits.
- **Runner:** a job queue and worker pool run many attempts in parallel, with retries and timeouts.
- **Grader:** hidden tests are copied in only after the agent finishes; pass/fail becomes the score.
- **Reward-hacking checks:** detect if the agent edited visible tests or tried to game the grader.
- **Results:** stored in PostgreSQL, served by a FastAPI REST API, shown in a React dashboard.

## Tech stack (keep it this simple)

- Python 3.11+, Typer (CLI), pytest
- Docker (sandboxes), Docker Compose (Postgres + API locally)
- PostgreSQL with SQLAlchemy
- FastAPI (REST API)
- React + TypeScript + Vite (dashboard)
- GitHub Actions (CI)
- Agents: a free "dummy" agent for testing, plus Claude Code in headless mode as the real agent

## Commands (update this list as we add things)

- Set up (once): `python3 -m venv .venv && .venv/bin/python -m pip install -e ".[dev]"`
- Run harness tests: `.venv/bin/python -m pytest`
- List tasks: `.venv/bin/python -m harness list`
- Run a single task: `.venv/bin/python -m harness run --task tasks/fix-off-by-one --agent dummy`
- Agents available: `dummy` (does nothing), `dummy-solve` (applies the reference fix), `claude-code` (Phase 4), `codex` (OpenAI)
- Results land in `runs/<run_id>/` as `result.json`, `agent.log`, `test_output.txt`
- Build the sandbox image: `.venv/bin/python -m harness build-image`
- Run inside Docker: add `--sandbox docker` (plus `--memory-mb`, `--cpus`, `--network`)
- Docker CLI lives at `~/.docker/bin/docker`; the harness finds it even if it is not on PATH
- Build the agent image: `.venv/bin/python -m harness build-image --image harness-sandbox-agent:0.1`
- Real agent (costs money, needs `.env`): `--agent claude-code --sandbox docker-agent --max-cost 0.50`
- Pin a model: `--agent claude-code:claude-sonnet-5-5`
- Codex agent (costs money, needs `OPENAI_API_KEY` in `.env`): `--agent codex --sandbox docker-codex --max-cost 0.50`; other model: `--agent codex:gpt-6.3-astra`
- Build the Codex image: `.venv/bin/python -m harness build-image --image harness-sandbox-codex:0.1`
- Parallel batch: `.venv/bin/python -m harness batch --agent dummy-solve --attempts 3 --workers 4 --sandbox docker`
- Resume an interrupted batch: `.venv/bin/python -m harness batch --resume <batch_id>`
- Remove containers left by a hard kill: `.venv/bin/python -m harness cleanup`
- Batch exit codes: 0 all passed, 1 some failed, 3 stopped by budget, 130 interrupted
- Cheating agents (prove the checks work): `--agent cheat:<strategy>` or `cheat:<strategy>+solve`; strategies listed in `harness/agents.py` STRATEGIES
- Start Postgres + API: `docker compose up -d` (API and docs at http://localhost:8000/docs)
- Import results: `.venv/bin/python -m harness db import` (idempotent; DB rebuildable from `runs/`)
- Run the API locally: `.venv/bin/python -m harness serve`
- Dashboard (Node runs in Docker, not installed on the Mac): build `docker run --rm -v "$PWD/dashboard":/app -w /app node:22-alpine npm run build`; dev server `docker run --rm -it -p 5173:5173 -e VITE_API_TARGET=http://host.docker.internal:8000 -v "$PWD/dashboard":/app -w /app node:22-alpine npm run dev`
- Everything in one: `docker compose up -d --build`, then http://localhost:8000
- Auto-sync after run/batch: set `HARNESS_DATABASE_URL=postgresql+psycopg://harness:harness@localhost:5432/harness` in `.env`
- Postgres tests: `HARNESS_TEST_POSTGRES_URL=postgresql+psycopg://harness:harness@localhost:5432/harness_test .venv/bin/python -m pytest`
- CI: `.github/workflows/ci.yml` (tests on 3.11 + 3.12 with Docker and Postgres, dashboard build, Compose smoke test; no secrets)
- Task rule: visible/hidden tests must be self-contained (no conftest.py or pytest config); the grader ignores them

## Rules for secrets and cost

- API keys live in `.env`, which is in `.gitignore`. Never print or commit them.
- Real agent runs cost money. Default to the dummy agent; ask me before running the real agent
  on more than 3 tasks.
