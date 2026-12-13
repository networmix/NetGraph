"""Execute the same model client checked by Pyright."""

from tests.frontend.test_model_api_boundary import _model
from tests.typing.valid_client import read_placement


def test_typed_model_client():
    model = _model()
    answer = read_placement(model, "base")
    assert answer.studies[0].value("delivered", 0) == [2]
