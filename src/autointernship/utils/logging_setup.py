"""Logging setup with per-day rotating log files and secret redaction."""

from __future__ import annotations

import datetime as dt
import logging
import re
import sys
from pathlib import Path


_SECRET_PATTERNS = [
    re.compile(r"(gsk_[A-Za-z0-9_-]{10,})"),
    re.compile(r"(AIza[A-Za-z0-9_-]{15,})"),
    re.compile(r"(sk-or-v1-[A-Za-z0-9_-]{10,})"),
    re.compile(r"(Bearer\s+[A-Za-z0-9._-]{10,})", re.I),
]


class _RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        for pat in _SECRET_PATTERNS:
            msg = pat.sub("[REDACTED]", msg)
        record.msg = msg
        record.args = ()
        return True


def setup_logging(logs_dir: Path, name: str = "autointernship", level: int = logging.INFO) -> logging.Logger:
    logs_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(name)
    logger.setLevel(level)
    if logger.handlers:
        return logger

    day = dt.date.today().isoformat()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    fh = logging.FileHandler(logs_dir / f"autointernship_{day}.log", encoding="utf-8")
    fh.setFormatter(fmt)
    fh.addFilter(_RedactFilter())

    logger.addHandler(fh)
    if sys.stderr is not None:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        sh.addFilter(_RedactFilter())
        logger.addHandler(sh)
    return logger
