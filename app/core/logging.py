import json
import logging
from datetime import UTC, datetime

from app.core.config import Settings


class RequestFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        fields = getattr(record, "request_fields", {})
        return json.dumps(
            {
                "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
                "level": record.levelname,
                "event": record.getMessage(),
                **fields,
            },
            ensure_ascii=False,
        )


def create_request_logger(settings: Settings) -> logging.Logger:
    logger = logging.Logger("helpdesk.requests", settings.log_level)
    handler = logging.StreamHandler()
    handler.setFormatter(RequestFormatter())
    logger.addHandler(handler)
    return logger
