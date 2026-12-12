# Contributing

Bug fixes, tests, documentation and ideas are welcome. For a larger change, open an issue first so we can agree on the scope.

## Get started

1. Fork the repo and create a branch from `main`.
2. Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then run:

```sh
uv sync --frozen
uv run --frozen playwright install chromium
```

On Linux, use `uv run --frozen playwright install --with-deps chromium` to install the browser's system dependencies too.

## Before opening a PR

```sh
uv lock --check
PYTHONPATH=scripts uv run --frozen python -B -m unittest discover -s tests -v
```

Keep the change focused. Explain the problem, what changed and how you tested it. Add a regression test for bug fixes and update the docs when behavior changes. GitHub runs the test suite on pull requests to `main`.

Use synthetic examples. Keep resumes, personal workspaces, credentials and private employer data out of commits, issues and test output. Tests must not send real applications.

When reporting a bug, include the command, expected result and a redacted error or minimal example.
