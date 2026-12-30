# Development

Work in an environment of its own for each worktree.
`bash .superset/workspace.sh setup` creates `venv/` if there is none and
installs the package with its development dependencies.
`bash .superset/workspace.sh check` then runs the checks that do not change
files: formatting, lint, types, tests and a strict build of the documentation.

CI pins the releases of NetGraph-Core, NetLab-Model and NetLab-Sim that it
tests with. All three are released before NetGraph. To
use the same ones from PyPI, run these commands from the repository root in a
worktree that has no `venv/` yet. In an existing environment, pip may keep a
package that has the same version but was installed from another source.

```bash
make venv &&
    venv/bin/python -m pip install -r dev/requirements-ci.txt -e '.[dev]' &&
    bash .superset/workspace.sh check
```

The [API reference](../docs/reference/api-full.md) is generated from the
source, so run `make docs` after you change a public signature or a docstring.
`make validate` answers a maximum-flow question on the command line, compares
the answers written to a file with those written to stdout and checks them with
NetLab-Model. The [documentation tests](../tests/integration/test_documented_clients.py)
run the examples from the pages through the Python API and CLI and compare them
with the documented results. The bandwidth unit and its checks are described in
[Choosing the bandwidth quantum from a static count](../docs/design/static-q/README.md).

## Publishing

Pushing the tag and publishing its GitHub release are separate steps. Only
publishing the GitHub release triggers the [PyPI upload](../.github/workflows/publish.yml).
To run the build and checks, start the workflow manually with `test_pypi` unset.
Set `test_pypi` to upload the result to Test PyPI.
