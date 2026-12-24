"""Answer NetLab-Model requests using NetGraph."""

from ngraph.frontend._bridge import run
from ngraph.frontend._tunnels import place_tunnels

__all__ = ("place_tunnels", "run")
