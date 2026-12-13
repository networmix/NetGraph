# NetGraph

How much traffic can a network carry? How much does a routing policy deliver
when a link fails? NetGraph answers these questions for a network described
in NetLab-Model.

[Install NetGraph](getting-started/installation.md) and try the
[two-link tutorial](getting-started/tutorial.md). It compares two questions
on the same network.

| What do you want to find? | Question |
| --- | --- |
| The capacity between endpoints, testing each pair independently | [`max_flow`](reference/api.md#capacity) |
| The traffic delivered when demands share the network | [`placement`](reference/api.md#placement-and-installed-forwarding) |
| How far you can scale the demands on a grid of factors | [`max_scale`](reference/api.md#maximum-scale) |

Run a model from the [command line](reference/cli.md) or
[Python](reference/questions.md). To interpret the results, see
[units and rounding](concepts.md) and the [answers file](reference/answers.md).
