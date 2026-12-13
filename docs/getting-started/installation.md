# Installation

Use Python 3.11 or later in a virtual environment. Choose the installation
that matches the documentation you are reading.

| Version | Command |
| --- | --- |
| A clone of the repository, from its root | `python -m pip install .` |
| Latest published release | `python -m pip install ngraph` |

Pip also installs NetLab-Model to read the model and NetGraph-Core to compute flows.
In the same environment, check that the command accepts model questions.

```bash
ngraph run --help
```

Look for `--question NAME` to select a question in the [tutorial](tutorial.md).
