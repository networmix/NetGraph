# Two parallel links

A sends 12 Gb/s to B. One link can carry 2 Gb/s and the other 10 Gb/s.
What happens if the routers split traffic equally between them?

Save the network, routing policy and two questions as `model.yaml`:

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

Run both questions and save the answers.

```bash
ngraph run model.yaml --results model.answers.json
```

| Question | On `a-small` | On `b-large` | Delivered |
| --- | ---: | ---: | ---: |
| `ecmp` (placement) | 2 | 2 | 4 Gb/s |
| `unrestricted` (maximum flow) | 2 | 10 | 12 Gb/s |

Both links have the same default metric. Equal-cost multipath routing (ECMP)
splits whole units evenly. The first four units fit. The fifth would go to
`a-small`, which is full, so controlled admission stops at four.
Maximum flow fills both links, sending 2 units on `a-small` and 10 on `b-large`.

Here `resolution: 1` makes each [unit](../concepts.md) worth 1 Gb/s.
[Read the two answers](../reference/answers.md) to check the totals, or
[select one question](../reference/cli.md#run) and inspect its flows.
