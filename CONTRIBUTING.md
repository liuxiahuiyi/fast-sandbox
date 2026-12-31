# Contributing

```sh
uv sync
uv run ruff check && uv run ruff format --check
uv run mypy && uv run mypy --platform linux
uv run lint-imports
uv run pytest --cov
```

`tests/test_ui.py` and `tests/test_ui_pages.py` drive the web page in Google Chrome and are skipped without it.

Dependencies point inwards: `core` imports nothing else from the project, `services` use
`ports`, and only the `app` package wires `adapters` to them. The layout and the order in which
locks are taken are in section 16 of [the design](docs/DESIGN.md).

Changes to path handling, mounts or authentication need a test that fails without them.
`scripts/verify_sandbox.py` checks the mount layout on a real Linux host or container, with the
command line the server itself builds. CI sets `REQUIRE_SANDBOX=1`, so that the real-sandbox test
fails there instead of being skipped.

CI fails when line and branch coverage together drop below 95.5 percent.

**Every new or changed line of code needs tests.** Cover the normal path and the boundaries: limits
(the exact limit, one above and one below), empty and malformed input, and the failure a caller
sees. Configuration options need tests for their defaults, for invalid values and for their effect.
Check that a test fails when the behaviour is broken (for example by mutating the code), and
include the browser tests for any change to `app.js`, `index.html` or `app.css`.

Documentation follows the code in the same change: `docs/DESIGN.md` (Chinese), `docs/API.md`,
`docs/MCP.md`, `docs/DEPLOYMENT.md`, `README.md` and `deploy/config.example.toml` for every option.
