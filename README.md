# NetGraph

NetGraph calculates how much traffic a network can carry and how much reaches its
destination under a chosen routing policy. Describe the network, traffic and
failures in a NetLab-Model file, then run questions from the command line or Python.

## Install

Use Python 3.11 or later. In a virtual environment, run
`python -m pip install ngraph`. To install from a checkout, run
`python -m pip install .` from the repository root.

## How much can two links carry?

Save this network as `quickstart.yaml`:

```yaml
units: {resolution: 1}
network:
  nodes: {A: {}, B: {}}
  links:
    small: {ends: [A, B], capacity: 2}
    large: {ends: [A, B], capacity: 10}
questions:
  flow: {type: max_flow, source: A, destination: B}
```

Check the network, then calculate the maximum flow from A to B.

```bash
ngraph inspect quickstart.yaml
ngraph run quickstart.yaml --results quickstart.answers.json
```

Both links can carry traffic at once. The single pair in
`quickstart.answers.json` has `delivered_units` equal to **12**.
Each unit is 1 Gb/s here, so the maximum flow is 2 + 10 = **12 Gb/s**.

The [tutorial](https://github.com/networmix/NetGraph/blob/v0.28.0/docs/getting-started/tutorial.md) shows why equal splitting
delivers only 4 Gb/s on these links. You can also
[ask questions in Python](https://github.com/networmix/NetGraph/blob/v0.28.0/docs/reference/questions.md),
[run selected questions](https://github.com/networmix/NetGraph/blob/v0.28.0/docs/reference/cli.md) or
[read the answers file](https://github.com/networmix/NetGraph/blob/v0.28.0/docs/reference/answers.md).

See [development](https://github.com/networmix/NetGraph/blob/v0.28.0/dev/dev.md) for setup and checks.
