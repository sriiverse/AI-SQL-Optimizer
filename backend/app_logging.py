"""Make provider diagnostic INFO lines visible without changing Uvicorn access logs.

Uvicorn's dictConfig gives handlers to uvicorn and uvicorn.access with
propagate=False. Application loggers inherit WARNING from the root logger and
have no handlers, so logger.info diagnostics never appear on Render.
"""

import logging

APP_LOGGER_NAMES = ("provider_complete", "generator", "analyze")
_HANDLER_NAME = "queryforge_app_info"


def configure_app_logging() -> None:
    """Emit INFO on diagnostic loggers. Idempotent. Does not touch uvicorn.access."""
    handler = _shared_handler()
    for name in APP_LOGGER_NAMES:
        log = logging.getLogger(name)
        log.setLevel(logging.INFO)
        if not any(getattr(item, "name", None) == _HANDLER_NAME for item in log.handlers):
            log.addHandler(handler)
        # Keep propagate so pytest caplog on the root logger still records these.


def _shared_handler() -> logging.Handler:
    for name in APP_LOGGER_NAMES:
        for item in logging.getLogger(name).handlers:
            if getattr(item, "name", None) == _HANDLER_NAME:
                return item
    handler = logging.StreamHandler()
    handler.setLevel(logging.INFO)
    handler.name = _HANDLER_NAME
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    return handler
