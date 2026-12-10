"""JSON logging tests."""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator

import pytest

from triage_hitl.observability.logging import JsonFormatter, configure_logging, get_logger


@pytest.fixture
def _restore_root() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers = handlers
    root.setLevel(level)


def _record_line(logger: logging.Logger, stream: io.StringIO) -> dict[str, object]:
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    try:
        logger.info("triaged %s", "T-1", extra={"ticket_id": "T-1", "trace_id": "tr-9"})
    finally:
        logger.removeHandler(handler)
    lines = stream.getvalue().splitlines()
    assert len(lines) == 1
    parsed: dict[str, object] = json.loads(lines[0])
    return parsed


def test_json_line_has_core_and_extra_fields() -> None:
    logger = get_logger("triage_hitl.test")
    logger.setLevel(logging.INFO)
    data = _record_line(logger, io.StringIO())

    assert data["level"] == "INFO"
    assert data["logger"] == "triage_hitl.test"
    assert data["message"] == "triaged T-1"
    assert data["ticket_id"] == "T-1"
    assert data["trace_id"] == "tr-9"
    assert isinstance(data["timestamp"], str)
    assert str(data["timestamp"]).endswith("+00:00")


def test_json_line_includes_exception_and_survives_unserializable_extra() -> None:
    stream = io.StringIO()
    logger = get_logger("triage_hitl.test.exc")
    logger.setLevel(logging.INFO)
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    try:
        try:
            raise ValueError("bad thing")
        except ValueError:
            logger.exception("failed", extra={"obj": object()})
    finally:
        logger.removeHandler(handler)

    data = json.loads(stream.getvalue())
    assert data["level"] == "ERROR"
    assert "ValueError: bad thing" in data["exc_info"]
    assert isinstance(data["obj"], str)


@pytest.mark.usefixtures("_restore_root")
def test_configure_logging_is_idempotent_and_sets_level() -> None:
    configure_logging(level="DEBUG")
    configure_logging(level="WARNING")
    root = logging.getLogger()
    ours = [h for h in root.handlers if getattr(h, "_triage_hitl", False)]
    assert len(ours) == 1
    assert isinstance(ours[0].formatter, JsonFormatter)
    assert root.level == logging.WARNING


@pytest.mark.usefixtures("_restore_root")
def test_configure_logging_plain_text_mode() -> None:
    configure_logging(json=False)
    ours = [h for h in logging.getLogger().handlers if getattr(h, "_triage_hitl", False)]
    assert len(ours) == 1
    assert not isinstance(ours[0].formatter, JsonFormatter)
