## What and why

<!-- The problem, and why this shape solves it. Link the issue if there is one. -->

## How it was verified

<!-- Commands run and their results. Say plainly if something is unverified against a live system. -->

- [ ] `uv run pytest -q`
- [ ] `uv run ruff check . && uv run ruff format --check . && uv run mypy`
- [ ] `forge test`
- [ ] `forge build && forge lint`

## Risk

<!-- What could this break, and what would tell us it broke? Note any fail-closed default that changed. -->

## Checklist

- [ ] One logical change; tests in the same commit
- [ ] No credentials, keys or `.env` content included
- [ ] Documentation updated where a reader would look for it
- [ ] `CHANGELOG.md` updated under Unreleased, with anything an operator must act on under Upgrading
- [ ] Any new limitation stated in the description rather than implied
