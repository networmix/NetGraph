# Installation

NetGraph needs Python 3.11 or later. Install it in a virtual environment, in
the version that this documentation describes:

| Version | Command |
| --- | --- |
| Latest published release | `python -m pip install ngraph` |
| A clone of the repository, from its root | `python -m pip install .` |

Pip also installs NetLab-Model, which reads the model, NetGraph-Core, which
computes the flows, and NetLab-Sim, whose BGP rules NetGraph uses. To check the installation, run this command in the
same environment:

```bash
ngraph run --help
```

If the help lists `--question NAME`, the command answers the questions of a
model and you can go on to the [tutorial](tutorial.md).
