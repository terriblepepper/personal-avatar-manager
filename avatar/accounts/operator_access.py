"""Bind service access to a validated administrator."""
from contextlib import contextmanager

from avatar.accounts.auth import require_admin
from avatar.core.database_access import service_database_access


@contextmanager
def administrator(user):
    require_admin(user)
    with service_database_access():
        yield user
