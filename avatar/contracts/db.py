"""Transaction scopes and the PostgreSQL repository session contract."""
from dataclasses import dataclass
from typing import Any, ContextManager, Protocol, Sequence


@dataclass(frozen=True, slots=True)
class AccountScope:
    user_id: str

    def __post_init__(self):
        if not isinstance(self.user_id, str) or not self.user_id.strip():
            raise ValueError('Account scope requires a user ID')


@dataclass(frozen=True, slots=True)
class PairAccountScope:
    first_user_id: str
    second_user_id: str

    def __post_init__(self):
        first, second = AccountScope(self.first_user_id), AccountScope(self.second_user_id)
        first_id, second_id = sorted((first.user_id, second.user_id))
        object.__setattr__(self, 'first_user_id', first_id)
        object.__setattr__(self, 'second_user_id', second_id)


@dataclass(frozen=True, slots=True)
class ServiceScope:
    reason: str

    def __post_init__(self):
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError('Service scope requires an audit reason')


@dataclass(frozen=True, slots=True)
class PublicReadScope:
    """A read-only transaction without an account principal."""


DbScope = AccountScope | PairAccountScope | ServiceScope | PublicReadScope


@dataclass(frozen=True, slots=True)
class StatementSpec:
    name: str
    sql: str
    prepare: bool = True


class DbSession(Protocol):
    def query_one(self, spec: StatementSpec, params: Sequence[Any] = ()) -> dict[str, Any] | None: ...
    def query_all(self, spec: StatementSpec, params: Sequence[Any] = ()) -> list[dict[str, Any]]: ...
    def execute(self, spec: StatementSpec, params: Sequence[Any] = ()) -> int: ...
    def executemany(self, spec: StatementSpec, rows: Sequence[Sequence[Any]]) -> int: ...


class UnitOfWork(Protocol):
    def read(self, scope: DbScope, *, repeatable_read: bool = False) -> ContextManager[DbSession]: ...
    def write(self, scope: DbScope, *, advisory_lock_key: str | None = None) -> ContextManager[DbSession]: ...
