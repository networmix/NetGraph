# Architecture

A model question passes through three packages.

1. **NetLab-Model** reads the document. `ask` resolves addresses, demand
   endpoints, failure cases and dependencies into a request.
2. **NetGraph** translates that request into indexed nodes and directed
   links. It chooses the [bandwidth unit](../concepts.md), prepares the
   network and schedules the cases.
3. **NetGraph-Core** computes routes and flows. NetGraph maps the results
   back to model addresses, and NetLab-Model attaches them to the question.

The [Python examples](questions.md) show each call. The [CLI](cli.md)
also runs prerequisites and uses NetLab-Model to produce the
[answers file](answers.md).
