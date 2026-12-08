"""Trusted application identity for each database transaction."""
from contextlib import contextmanager
from contextvars import ContextVar

_identity = ContextVar('database_identity', default=None)
_service = ContextVar('database_service', default=False)


@contextmanager
def account_database_access(user_id):
    identity = _identity.set(user_id)
    service = _service.set(False)
    try:
        yield
    finally:
        _service.reset(service)
        _identity.reset(identity)


@contextmanager
def service_database_access():
    """Mark an internal operation for domain-level scope selection."""
    service = _service.set(True)
    try:
        yield
    finally:
        _service.reset(service)


def database_access():
    return _identity.get(), _service.get()
