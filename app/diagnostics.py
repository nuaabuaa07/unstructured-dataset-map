"""Stdout diagnostics for task progress and bounded failure details."""

from __future__ import annotations

import logging
import sys
import time
from contextlib import contextmanager
from typing import Iterator


class LineTimestampFormatter(logging.Formatter):
    """Give every line, including exception tracebacks, its own log prefix."""

    def format(self, record: logging.LogRecord) -> str:
        source = 'atlas-debug' if record.name == 'atlas.diagnostics' else record.name
        prefix = f'{self.formatTime(record)} [{record.levelname}] [{source}] '
        message = record.getMessage()
        if record.exc_info:
            message += '\n' + self.formatException(record.exc_info)
        if record.stack_info:
            message += '\n' + self.formatStack(record.stack_info)
        return '\n'.join(prefix + line for line in message.splitlines()) or prefix


logger = logging.getLogger('atlas.diagnostics')
if not logger.handlers:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(LineTimestampFormatter())
    logger.addHandler(handler)
# Propella emits bounded DEBUG diagnostics to stdout for schema/JSON failures.
logger.setLevel(logging.DEBUG)
logger.propagate = False


@contextmanager
def timed_stage(route: str, stage: str, user_id: int) -> Iterator[None]:
    """Log one bounded page-build stage without recording dataset content or paths."""
    started = time.monotonic()
    try:
        yield
    finally:
        logger.info('页面阶段耗时 route=%s stage=%s user=%s elapsed_ms=%d',
                    route, stage, user_id, round((time.monotonic() - started) * 1000))


def configure_framework_logging() -> None:
    """Route NiceGUI exceptions through the same timestamped stdout format."""
    framework_logger = logging.getLogger('nicegui')
    if not any(getattr(handler, '_atlas_timestamped', False)
               for handler in framework_logger.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(LineTimestampFormatter())
        handler._atlas_timestamped = True
        framework_logger.addHandler(handler)
    framework_logger.setLevel(logging.INFO)
    framework_logger.propagate = False


class LoopDelayProbe:
    """Report when the NiceGUI event loop could not run its periodic callback."""

    def __init__(self, interval_seconds: float = 2):
        self.interval_seconds = interval_seconds
        self.last_tick = time.monotonic()

    def tick(self, now: float | None = None) -> float:
        current = time.monotonic() if now is None else now
        lag = max(0.0, current - self.last_tick - self.interval_seconds)
        self.last_tick = current
        if lag >= 2:
            logger.warning('NiceGUI 事件循环延迟 %.1f 秒（预期间隔 %.1f 秒）',
                           lag, self.interval_seconds)
        return lag
