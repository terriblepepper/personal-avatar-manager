"""Convert PostgreSQL timestamps at the wire and lease boundaries."""
from datetime import UTC, datetime


def iso_time(value):
    return value.astimezone(UTC).isoformat() if isinstance(value, datetime) else value or ''


def lease_time(value):
    return value.timestamp() if isinstance(value, datetime) else value
