# Development

`bash .superset/workspace.sh setup` prepares a worktree. Each worktree gets its
own `venv/`, and setup does not replace the Git hooks that worktrees share.
`bash .superset/workspace.sh check` checks formatting, lint and types, makes a
round trip of answers through the command line, runs all tests, compares the
generated API reference with the source and builds the documentation in strict
mode. Local tests do not replace CI.

After a change to a docstring, run `make docs` and review the difference in the
generated page. Check what the documentation says about the API against the
implementation and the bindings.

Setup installs the published NetGraph-Core. For a change that involves Core, run
`bash dev/check_core_integration.sh /absolute/path/to/NetGraph-Core-worktree`,
which builds a wheel from that worktree and tests NetGraph with it in a separate
environment. The results stay under `build/core-integration/`.

Confirm a suspected defect in the source and with a reproducer. A claim about
performance needs checks that the results are still correct and repeated A/B/A
measurements on the same quiet machine. Release notes describe the changes that
users see, and briefly.

Planned and deferred work is listed in `docs/roadmap.md`. A change that delivers
or alters an item updates its row in the same commit.
