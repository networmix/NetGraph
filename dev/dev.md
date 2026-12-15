# Development

Use a task-local environment. Run `bash .superset/workspace.sh setup` with the project
dependencies available, and `bash .superset/workspace.sh check` for formatting, lint,
type checks, tests and a strict documentation build.

To use the Core and Model source revisions selected by CI for this checkout, put Git
on `PATH` and run these commands from the repository root in a worktree without
`venv/`. Building Core from source requires a compiler and standard library with
C++20 support. In an existing environment, pip may keep a package of the same
version installed from a different source.

```bash
make venv &&
    venv/bin/python -m pip install -r dev/requirements-ci.txt -e '.[dev]' &&
    bash .superset/workspace.sh check
```

After public signature or docstring changes run `make docs`. Run `make validate` to compare
file and stdout output for a maximum-flow question and check the answer
with NetLab-Model. For the bandwidth unit and its checks, see
[Why a static count](../docs/design/static-q/README.md#why-a-static-count).
