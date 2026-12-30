# Architecture

Four packages take part in answering a question.

1. **NetLab-Model** reads the document. Its `ask` resolves the addresses, the
   endpoints of demands, the failure cases and the required answers of other
   questions into a request.
2. **NetGraph** turns the request into nodes and directed links with numbers.
   It chooses the [bandwidth unit](../concepts.md), prepares the network and
   distributes the cases over the worker threads.
3. **NetLab-Sim** supplies the path selection, announcement and traffic-sharing
   rules for [BGP domains](questions.md#settled-bgp). NetGraph applies these
   rules to the converged state of each case.
4. **NetGraph-Core** computes routes and flows. NetGraph then converts them
   back to the rows of the model, and NetLab-Model's `attach` combines them
   with the question.

The [Python examples](questions.md) show each of these calls. The [command
line](cli.md) makes them for you, evaluates prerequisites and writes the
[answers file](answers.md) through NetLab-Model.
