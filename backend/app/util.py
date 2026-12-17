import json
from datetime import datetime, timezone


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def dumps(x) -> str:
    return json.dumps(x, sort_keys=True, separators=(",", ":"))


class AppError(Exception):
    status = 400


class NotFound(AppError):
    status = 404


class Stale(AppError):
    """The recommendation was generated from facts that have since changed."""
    status = 409


class RuleViolation(AppError):
    """A hard rule would be broken. Never overridable."""
    status = 422


class Occupied(AppError):
    """The position already has someone in it. Actions never overwrite an occupied position."""
    status = 409


class AIUnavailable(AppError):
    status = 503


class AIRankingError(AppError):
    """The model's answer failed validation. Nothing was changed."""
    status = 502
