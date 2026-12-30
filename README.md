# NetGraph

NetGraph calculates how much traffic a network can carry and how much of it
the routing actually delivers, both in the healthy network and after
failures. It reads a network described in the format of
[NetLab-Model](https://github.com/networmix/NetLab-Model/blob/v0.5.0/README.md)
and answers the questions written in that file, from the command line or from
Python.

It answers three types of question. `max_flow` finds the most traffic that
fits between two endpoints if it may be split freely. `placement` sends given
demands along the paths that the routing policy chooses and reports what is
delivered and what is lost. `max_scale` finds the largest factor by which the
demands can be multiplied and still fit.

## Install

NetGraph needs Python 3.11 or later. In a virtual environment, run

    python -m pip install ngraph

The [installation guide](https://github.com/networmix/NetGraph/blob/v0.30.0/docs/getting-started/installation.md)
describes the roles of NetGraph-Core, NetLab-Model and NetLab-Sim.

## Run the two-path model

Data centre DC1 sends 80 Gb/s to DC2 through two points of presence (PoPs).
All four links have a capacity of 100 Gb/s and the same routing metric.

         PoP1
        /    \
     DC1      DC2
        \    /
         PoP2

Suppose DC1 loses its link to PoP1. To find out whether the traffic still
arrives and how much capacity is left, describe the network, the demand, the
failure and the two questions in a file called `quickstart.yaml`:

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

`ngraph inspect` prints a summary of the model, and `ngraph run` answers its
questions. With `--edge-flows` the answers include the traffic on each link.

```bash
ngraph inspect quickstart.yaml
ngraph run quickstart.yaml --edge-flows
```

The answers are in `quickstart.answers.json`. For each question, case 0 is
the healthy network and case 1 is the network after the failure. The file
counts traffic in units, and `resolution: 1` makes one unit equal to 1 Gb/s.

| Case | Maximum flow | Sync traffic delivered | Via PoP1 | Via PoP2 |
| --- | ---: | ---: | ---: | ---: |
| 0: both paths up | 200 | 80 | 40 | 40 |
| 1: link DC1–PoP1 down | 100 | 80 | 0 | 80 |

The maximum flow drops from 200 to 100 Gb/s because only the path through
PoP2 remains. The demand still fits: equal-cost multipath routing (ECMP)
splits its 80 Gb/s evenly over the two paths while both are up, and once
routing has converged after the failure, all of it takes the remaining path
and leaves 20 Gb/s free.

In the file, the maximum flow of a case is under
`pairs[].result.delivered_units`. Placement stores its readings in columns.
Use `netlab_model.unfold_case` to read the delivered demand under
`demands[].delivered_units` and the traffic in each link direction under
`rows[].edge_flows.links`. The
[answers file guide](https://github.com/networmix/NetGraph/blob/v0.30.0/docs/reference/answers.md)
shows how to read both kinds of result.

Placement delivers less than the maximum flow when the routing policy cannot
use all the capacity. The
[tutorial](https://github.com/networmix/NetGraph/blob/v0.30.0/docs/getting-started/tutorial.md)
shows this on two parallel links of different capacity, where an equal split
fills the small link and leaves most of the large one empty.

A failure can also be physical. A duct failure removes every circuit that
runs through it. A link goes down if it loses all its circuits. When some
circuits survive, NetGraph computes delivery with the capacity that remains.
The NetLab-Model README shows how to describe a duct.

## Documentation

- [Command line](https://github.com/networmix/NetGraph/blob/v0.30.0/docs/reference/cli.md):
  selecting questions and reporting link loads, path costs or delays.
- [Model questions in Python](https://github.com/networmix/NetGraph/blob/v0.30.0/docs/reference/questions.md):
  examples that include demand growth, uncertain demand and the replay of a
  recorded forwarding table.
- [How NetGraph computes](https://github.com/networmix/NetGraph/blob/v0.30.0/docs/concepts.md):
  units, rounding and precision.
- [Installation](https://github.com/networmix/NetGraph/blob/v0.30.0/docs/getting-started/installation.md)
  from a clone, and [development](https://github.com/networmix/NetGraph/blob/v0.30.0/dev/dev.md)
  setup and checks.

[NetLab](https://github.com/networmix/NetLab/blob/v0.12.0/README.md) uses
NetGraph to run sets of models and compare their results. NetGraph calculates
the network after routing settles in each case, and can replay forwarding
that was already installed.
[NetLab-Sim](https://github.com/networmix/NetLab-Sim/blob/v0.4.0/README.md)
shows how traffic delivery changes over time, including while routing converges.
