"""A model client checked against the public Python signatures."""

from netlab_model import Answer, Model, Request, Result, ResultStudy, Study, ask, attach

from ngraph import Outputs
from ngraph.frontend import run


def answer(request: Request) -> Result[ResultStudy]:
    return run(request, outputs=Outputs(edge_flows=True))


def read_placement(model: Model, name: str) -> Answer[Study]:
    request = ask(model, name)
    return attach(model, request, answer(request))
