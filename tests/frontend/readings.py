"""Read paired end columns from the module's sender-keyed answers."""

from netlab_model import DirectedEdge


def loads_by_end(study, case, rows, **selection):
    network = study._request.network
    positions = {row: i for i, row in enumerate(network.link_rows)}
    selected = tuple(rows)
    loads = study.loads(case, selected, **selection)
    return (
        [
            values[network.a[positions[row]]]
            for row, values in zip(selected, loads, strict=True)
        ],
        [
            values[network.b[positions[row]]]
            for row, values in zip(selected, loads, strict=True)
        ],
    )


def from_a(model, link):
    return DirectedEdge(link, int(model.links.column("end_a").targets[link]))
