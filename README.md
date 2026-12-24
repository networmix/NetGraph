# NetGraph

Can DC1 still send 80 Gb/s to DC2 after losing one of its two paths? Yes,
once routing has converged. The maximum flow drops from 200 to 100 Gb/s,
leaving 20 Gb/s of spare capacity on the surviving path.

NetGraph uses a NetLab-Model file to calculate how much a network can carry
and how much a routing policy delivers in each modeled state.

         PoP1
        /    \
     DC1      DC2
        \    /
         PoP2

Each path crosses a different point of presence (PoP). All four links have
100 Gb/s of capacity and the same routing metric.

## Run the two-path model

In an empty directory with a Python 3.11 or later virtual environment active,
run `python -m pip install ngraph`.

Save this model as `quickstart.yaml`.

```yaml
units: {resolution: 1}
network:
  nodes: {DC1: {}, PoP1: {}, PoP2: {}, DC2: {}}
  links:
    dc1-pop1: {ends: [DC1, PoP1], capacity: 100, metric: 1}
    pop1-dc2: {ends: [PoP1, DC2], capacity: 100, metric: 1}
    dc1-pop2: {ends: [DC1, PoP2], capacity: 100, metric: 1}
    pop2-dc2: {ends: [PoP2, DC2], capacity: 100, metric: 1}
domains:
  net: {nodes: "**", forwarding: {routing: shortest_paths}}
demands:
  sync: {source: DC1, destination: DC2, rate: 80}
failures:
  cut-pop1: {links: dc1-pop1}
questions:
  capacity: {type: max_flow, source: DC1, destination: DC2, failures: [cut-pop1]}
  delivery: {type: placement, demands: sync, failures: [cut-pop1]}
```

Inspect the model, then run both questions with per-link traffic in the answers.

```bash
ngraph inspect quickstart.yaml
ngraph run quickstart.yaml --edge-flows
```

Open `quickstart.answers.json`. Both questions report the healthy network
as case 0 and the cut as case 1. Each unit is 1 Gb/s in this model.

| Case | Maximum flow | Sync traffic delivered | Via PoP1 | Via PoP2 |
| --- | ---: | ---: | ---: | ---: |
| 0 · Both paths up | 200 | 80 | 40 | 40 |
| 1 · DC1–PoP1 link down | 100 | 80 | 0 | 80 |

For `capacity`, read `pairs[].result.delivered_units` in each case.
For `delivery`, read `demands[].delivered_units` and the DC1 directions
in `rows[].edge_flows.links`. See the [answers file guide](https://github.com/networmix/NetGraph/blob/v0.30.0/docs/reference/answers.md).

Maximum flow finds the most traffic the links can carry between the endpoints
by splitting it in whatever proportions fit. Placement follows the routing
policy for the offered traffic. Here equal-cost multipath routing (ECMP)
splits the 80 Gb/s evenly before the cut and uses the surviving path after
convergence.

The [two-link tutorial](https://github.com/networmix/NetGraph/blob/v0.30.0/docs/getting-started/tutorial.md)
shows why equal splitting can leave capacity unused when links have different
capacities.

## Check what the paths share

If both fibres share a duct for the first 3 km out of DC1, one excavation
can cut both paths. Delivery falls to 0 Gb/s even if every link is upgraded
to 200 Gb/s. With the PoP2 fibre in a separate duct, the same excavation
leaves a path that can carry the full 80 Gb/s after convergence.
Use [NetLab-Model](https://github.com/networmix/NetLab-Model/blob/v0.5.0/README.md)
to describe the physical routes and their shared failure.

## Go further

- [Select questions and report link loads or delay](https://github.com/networmix/NetGraph/blob/v0.30.0/docs/reference/cli.md) from the command line.
- [Run questions in Python](https://github.com/networmix/NetGraph/blob/v0.30.0/docs/reference/questions.md) to test demand growth or replay a recorded forwarding table.
- Use [NetLab](https://github.com/networmix/NetLab/blob/v0.12.0/README.md) to run sets of models or add [NetLab-Sim](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/README.md) to study traffic loss during convergence.
- See [installation options](https://github.com/networmix/NetGraph/blob/v0.30.0/docs/getting-started/installation.md) for a checkout and [development](https://github.com/networmix/NetGraph/blob/v0.30.0/dev/dev.md) for setup and checks.
