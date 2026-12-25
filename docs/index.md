# NetGraph

NetGraph calculates how much traffic a network can carry and how much of it
the routing delivers, in the healthy network and after failures. The network
and the questions about it are written in a NetLab-Model file.

After [installing NetGraph](getting-started/installation.md), start with the
[tutorial](getting-started/tutorial.md), which compares two questions on a
network of two links. There are three types of question:

| Question | What it finds |
| --- | --- |
| [`max_flow`](reference/api.md#capacity) | The most traffic that fits between two endpoints, for each pair on its own |
| [`placement`](reference/api.md#placement-and-installed-forwarding) | The traffic delivered when demands share the network and follow its routing |
| [`max_scale`](reference/api.md#maximum-scale) | The largest factor by which the demands can grow and still fit |

You can run a model from the [command line](reference/cli.md) or [from
Python](reference/questions.md). The [answers file](reference/answers.md) page
explains the results, and [How NetGraph computes](concepts.md) explains units
and rounding.
