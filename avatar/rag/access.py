"""Bind a retrieval read to the current viewer."""
from avatar.contracts.db import AccountScope, PublicReadScope, ServiceScope
from avatar.core.database_access import database_access


def read_scope():
    owner, service = database_access()
    if service:
        return ServiceScope('Read authorized file retrieval data')
    return AccountScope(owner) if owner is not None else PublicReadScope()
