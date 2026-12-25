# Two parallel links

A sends 12 Gb/s to B over two links, one with a capacity of 2 Gb/s and one
with 10 Gb/s. The links could carry all of it, but routers that split traffic
equally deliver much less. This tutorial asks for both numbers.

Save the network, its routing policy and two questions as `model.yaml`:

```yaml
units: {resolution: 1}
network:
  nodes: {A: {}, B: {}}
  links:
    a-small: {ends: [A, B], capacity: 2}
    b-large: {ends: [A, B], capacity: 10}
domains:
  net: {nodes: "**", forwarding: {routing: shortest_paths}}
demands:
  traffic: {source: A, destination: B, rate: 12}
questions:
  ecmp: {type: placement, demands: traffic}
  unrestricted: {type: max_flow, source: A, destination: B}
```

Run both questions and save the answers. By default they contain only totals,
so ask for the flow on each link as well:

```bash
ngraph run model.yaml --edge-flows --results model.answers.json
```

The answers in `model.answers.json` contain these flows:

| Question | On `a-small` | On `b-large` | Delivered |
| --- | ---: | ---: | ---: |
| `ecmp` (placement) | 2 | 2 | 4 Gb/s |
| `unrestricted` (maximum flow) | 2 | 10 | 12 Gb/s |

The maximum flow may be split in any proportion, so it fills both links. The
placement follows the routing policy. Both links have the default metric, and
equal-cost multipath routing (ECMP) splits the traffic evenly between them in
whole units, which `resolution: 1` makes worth 1 Gb/s each. The first four
units fit. The fifth would go to `a-small`, which is full by then, and because
admission is controlled by default, NetGraph admits no more than four.

You can now [read the flow on each
link](../reference/answers.md#read-the-tutorial-results) from the answers
file, [run a single question](../reference/cli.md#run), or see how NetGraph
[chooses its units](../concepts.md) without a fixed resolution.
