# Development

Use a task-local environment. Run `bash .superset/workspace.sh setup` with the project
dependencies available, and `bash .superset/workspace.sh check` for formatting, types, schema
validation, tests and a strict documentation build.

After public signature or docstring changes run `make docs`. Run `make validate` to check the
answers schema and a CLI result. For the bandwidth unit and its checks, see
[Why a static count](../docs/design/static-q/README.md#why-a-static-count).
