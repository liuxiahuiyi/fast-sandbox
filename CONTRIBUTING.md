# Contributing

```sh
uv sync
uv run ruff check && uv run ruff format --check
uv run mypy && uv run mypy --platform linux
uv run lint-imports
uv run pytest
```

`tests/test_ui.py` and `tests/test_ui_pages.py` drive the web page in Google Chrome and are skipped without it.

Dependencies point inwards: `core` imports nothing else from the project, `services` use
`ports`, and only `app.py` wires `adapters` to them.

Changes to path handling, mounts or authentication need a test that fails without them.
`scripts/verify_sandbox.py` checks the mount layout on a real Linux host or container.
