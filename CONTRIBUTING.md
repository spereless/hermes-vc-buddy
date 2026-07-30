# Contributing

Thanks for helping improve Hermes VC Buddy.

## Development setup

1. Fork and clone the repository.
2. Create a Python 3.11+ virtual environment.
3. Install development dependencies with `.venv/bin/python -m pip install -e '.[dev]'`.
4. Copy `.env.example` to `.env` only if a live integration test is needed. Never commit `.env` or real credentials.

## Pull requests

- Keep changes focused and include tests for behavior changes.
- Run `.venv/bin/python -m pytest -q` and `.venv/bin/python -m compileall -q src tests`.
- Do not include Discord IDs, transcripts, raw audio, logs, SQLite databases, API keys, or other user data.
- Preserve wake-phrase gating, allowlist checks, text approval boundaries, and privacy indicators.
- Describe any live Discord or OpenAI testing performed without including secrets or private channel data.

## Reporting bugs

Open a GitHub issue with reproduction steps, expected behavior, Python version, and sanitized logs. Remove tokens, Discord snowflakes, usernames, message content, and local paths before posting.
