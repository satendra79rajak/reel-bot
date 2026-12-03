"""Structured logging for reel-bot v10-autopilot.

Replaces all 41 raw print() calls (#142) with Python logging: ISO timestamps,
INFO/WARNING/ERROR levels, and a single module-level logger imported everywhere.
"""
import logging
import os
import sys

LOG_LEVEL = os.environ.get("REELBOT_LOG_LEVEL", "INFO").upper()


def setup_logging(name="reelbot"):
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    level = getattr(logging, LOG_LEVEL, logging.INFO)
    logger.setLevel(level)
    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(level)
    fmt = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    handler.setFormatter(fmt)
    logger.addHandler(handler)
    return logger


logger = setup_logging()
