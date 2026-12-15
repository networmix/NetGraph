"""Logging configuration for NetGraph.

Follows the standard library pattern: importing the package attaches only a
``logging.NullHandler`` to the root ``ngraph`` logger and never installs
stream handlers or sets levels. Applications opt into console output by
calling ``setup_root_logger()`` explicitly, or implicitly via
``set_global_log_level()``. The CLI does both in ``main()``: it calls
``setup_root_logger()`` first, then sets the level from
``--verbose``/``--quiet``.
"""

import logging
import sys
from typing import Optional

__all__ = ["get_logger", "setup_root_logger", "set_global_log_level"]

# Set once by setup_root_logger().
_ROOT_LOGGER_CONFIGURED = False


def setup_root_logger(
    level: int = logging.INFO,
    format_string: Optional[str] = None,
    handler: Optional[logging.Handler] = None,
) -> None:
    """Configure the `ngraph` logger once.

    The first call replaces existing handlers with `handler` (stderr by default),
    sets its formatter and sets the logger level. Later calls do nothing.
    Records also propagate to the application's root logger.
    """
    global _ROOT_LOGGER_CONFIGURED

    if _ROOT_LOGGER_CONFIGURED:
        return

    root_logger = logging.getLogger("ngraph")
    root_logger.setLevel(level)

    # Replace the import-time NullHandler (and any stale handlers)
    root_logger.handlers.clear()

    if format_string is None:
        format_string = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"

    # Default to stderr so machine-readable stdout (e.g. `ngraph run model.yaml -r -`)
    # stays free of log lines.
    if handler is None:
        handler = logging.StreamHandler(sys.stderr)

    formatter = logging.Formatter(format_string)
    handler.setFormatter(formatter)
    root_logger.addHandler(handler)

    # Let logs propagate to the root logger so host applications and pytest
    # can capture them
    root_logger.propagate = True

    _ROOT_LOGGER_CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    """Return the logger named `name` and reset its level to `logging.NOTSET`.

    Use a name under `ngraph` to inherit the package's logging level.
    The name is passed unchanged to `logging.getLogger`.
    """
    logger = logging.getLogger(name)

    # Child loggers get no handlers; they inherit from the ngraph logger.
    logger.setLevel(logging.NOTSET)  # Inherit from parent

    return logger


def set_global_log_level(level: int) -> None:
    """Set the level on the `ngraph` logger and its handlers.

    The first call installs the default stderr handler if `setup_root_logger`
    has not yet run.
    """
    # Install the console handler for applications that only call this
    setup_root_logger(level=level)

    root_logger = logging.getLogger("ngraph")
    root_logger.setLevel(level)

    # Also update handlers to respect the new level
    for handler in root_logger.handlers:
        handler.setLevel(level)


# Library pattern: attach only a NullHandler at import time so unconfigured
# use emits nothing (and avoids the logging.lastResort fallback) while records
# still propagate to handlers configured by the host application.
logging.getLogger("ngraph").addHandler(logging.NullHandler())
