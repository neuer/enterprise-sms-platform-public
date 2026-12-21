"""后端单测共享异步数据库替身：提供脚本化结果队列、SQL 记录与事务上下文。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from inspect import isawaitable
from types import TracebackType

from app.notify.source import ORIGIN_HEAD

_UNSET = object()


class FakeMappings:
    """模拟 SQLAlchemy MappingResult，支持迭代与单行/全量提取。"""

    def __init__(self, rows: Sequence[dict[str, object]]) -> None:
        self._rows = list(rows)

    def all(self) -> list[dict[str, object]]:
        return list(self._rows)

    def first(self) -> dict[str, object] | None:
        return self._rows[0] if self._rows else None

    def one(self) -> dict[str, object]:
        assert len(self._rows) == 1
        return self._rows[0]

    def one_or_none(self) -> dict[str, object] | None:
        assert len(self._rows) <= 1
        return self._rows[0] if self._rows else None

    def __iter__(self) -> Iterator[dict[str, object]]:
        return iter(self._rows)

    def __len__(self) -> int:
        return len(self._rows)

    def __getitem__(self, index: int) -> dict[str, object]:
        return self._rows[index]


class FakeScalars:
    """模拟 SQLAlchemy ScalarResult，同时支持 .all() 与直接迭代/下标比较。"""

    def __init__(self, values: Sequence[object]) -> None:
        self._values = list(values)

    def all(self) -> list[object]:
        return list(self._values)

    def first(self) -> object | None:
        return self._values[0] if self._values else None

    def one(self) -> object:
        assert len(self._values) == 1
        return self._values[0]

    def one_or_none(self) -> object | None:
        assert len(self._values) <= 1
        return self._values[0] if self._values else None

    def __iter__(self) -> Iterator[object]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __getitem__(self, index: int) -> object:
        return self._values[index]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, list):
            return self._values == other
        if isinstance(other, FakeScalars):
            return self._values == other._values
        return NotImplemented


def _is_row_sequence(value: object) -> bool:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return False
    return all(isinstance(item, Mapping) for item in value)


class FakeResult:
    """通用异步查询结果替身：兼容行映射、标量提取、标量序列与受影响行数。"""

    def __init__(
        self,
        first: object = _UNSET,
        scalar: object = _UNSET,
        *,
        rows: Sequence[Mapping[str, object]] | None = None,
        row: Mapping[str, object] | None = None,
        scalars: Iterable[object] | None = None,
        scalar_values: Iterable[object] | None = None,
        rowcount: int = 0,
    ) -> None:
        resolved_rows: list[dict[str, object]] = []
        resolved_scalar = scalar
        if first is not _UNSET:
            if isinstance(first, Mapping):
                resolved_rows = [dict(first)]
            elif _is_row_sequence(first):
                assert isinstance(first, Sequence)
                resolved_rows = [dict(item) for item in first if isinstance(item, Mapping)]
            elif resolved_scalar is _UNSET:
                resolved_scalar = first
        if rows is not None:
            resolved_rows = [dict(item) for item in rows]
        elif row is not None and not resolved_rows:
            resolved_rows = [dict(row)]

        self.rows = resolved_rows
        self._has_explicit_scalar = resolved_scalar is not _UNSET
        self.scalar_value: object = None if resolved_scalar is _UNSET else resolved_scalar

        chosen_scalars = scalars if scalars is not None else scalar_values
        if chosen_scalars is not None:
            self.scalar_values: list[object] = list(chosen_scalars)
        elif self._has_explicit_scalar and self.scalar_value is not None:
            self.scalar_values = [self.scalar_value]
        else:
            self.scalar_values = []
        self.rowcount = rowcount

    def mappings(self) -> FakeMappings:
        return FakeMappings(self.rows)

    def scalars(self) -> FakeScalars:
        return FakeScalars(self.scalar_values)

    def scalar(self) -> object:
        if self._has_explicit_scalar:
            return self.scalar_value
        if self.scalar_values:
            assert len(self.scalar_values) <= 1
            return self.scalar_values[0]
        return None

    def scalar_one(self) -> object:
        if self._has_explicit_scalar:
            return self.scalar_value
        if self.scalar_values:
            assert len(self.scalar_values) == 1
            return self.scalar_values[0]
        return None

    def scalar_one_or_none(self) -> object:
        return self.scalar()

    def all(self) -> list[dict[str, object]]:
        return list(self.rows)

    def first(self) -> dict[str, object] | None:
        return self.rows[0] if self.rows else None

    def one(self) -> dict[str, object]:
        assert len(self.rows) == 1
        return self.rows[0]

    def one_or_none(self) -> dict[str, object] | None:
        assert len(self.rows) <= 1
        return self.rows[0] if self.rows else None

    def __iter__(self) -> Iterator[dict[str, object]]:
        return iter(self.rows)


ResultOrError = FakeResult | BaseException
ExecuteHandler = Callable[[str, object], FakeResult | Awaitable[FakeResult]]


class FakeContext:
    """模拟 connect() / begin() / begin_nested() 返回的异步上下文管理器。"""

    def __init__(self, connection: FakeConnection, *, transactional: bool = False) -> None:
        self.connection = connection
        self._transactional = transactional

    async def __aenter__(self) -> FakeConnection:
        if self._transactional:
            self.connection._in_transaction = True
        return self.connection

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        del exc, tb
        if self._transactional:
            if exc_type is not None:
                self.connection.rollbacks += 1
            else:
                self.connection.commits += 1
            self.connection._in_transaction = False


class FakeConnection:
    """记录执行 SQL/参数并按序消费脚本结果或回调处理器的异步连接替身。"""

    def __init__(
        self,
        results: Iterable[ResultOrError] | Mapping[str, object] | None = None,
        *,
        scalar_values: Iterable[object] | None = None,
        handler: ExecuteHandler | None = None,
        failure: BaseException | None = None,
    ) -> None:
        self._scripted = results is not None
        if isinstance(results, Mapping):
            self.results: list[ResultOrError] = [FakeResult(rows=[results])]
        elif results is not None:
            self.results = list(results)
        else:
            self.results = []
        self.scalar_values: list[object] = list(scalar_values) if scalar_values is not None else []
        self.handler = handler
        self.failure = failure
        self.calls: list[tuple[str, object]] = []
        self.executed: list[tuple[str, object]] = self.calls
        self.options: dict[str, object] = {}
        self._in_transaction = False
        self.commits = 0
        self.rollbacks = 0

    def in_transaction(self) -> bool:
        return self._in_transaction

    async def commit(self) -> None:
        self.commits += 1
        self._in_transaction = False

    async def rollback(self) -> None:
        self.rollbacks += 1
        self._in_transaction = False

    async def execution_options(self, **options: object) -> FakeConnection:
        self.options = dict(options)
        return self

    def begin(self) -> FakeContext:
        return FakeContext(self, transactional=True)

    def begin_nested(self) -> FakeContext:
        return FakeContext(self, transactional=False)

    async def origin_head(self, statement: str) -> FakeResult:
        """旧版 SQL 用例固定使用唯一旧头，独立路径不消耗业务行脚本。"""
        from app.notify.release import HEAD_QUERY, OLD

        if statement != HEAD_QUERY:
            raise AssertionError("unexpected driver SQL")
        return FakeResult(row={"cnt": 1, "rev": OLD})

    async def execute(self, statement: object, params: object = None) -> FakeResult:
        if statement is ORIGIN_HEAD:
            return await self.origin_head(str(statement))
        sql = str(statement)
        self.calls.append((sql, params))
        if self.failure is not None:
            raise self.failure
        if self.handler is not None:
            outcome = self.handler(sql, params)
            if isawaitable(outcome):
                return await outcome
            return outcome
        if self.results:
            item = self.results.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        if self._scripted:
            raise AssertionError(f"FakeConnection results exhausted for SQL: {sql}")
        return FakeResult()

    async def scalar(self, statement: object, params: object = None) -> object:
        if self.scalar_values:
            sql = str(statement)
            self.calls.append((sql, params))
            if self.failure is not None:
                raise self.failure
            return self.scalar_values.pop(0)
        result = await self.execute(statement, params)
        return result.scalar()


class FakeEngine:
    """支持 connect() 与 begin() 异步上下文管理器的轻量数据库引擎替身。"""

    def __init__(self, connection: FakeConnection | None = None) -> None:
        self.connection = connection if connection is not None else FakeConnection()
        self.disposed = False
        self.connect_calls = 0
        self.begin_calls = 0

    def connect(self) -> FakeContext:
        self.connect_calls += 1
        return FakeContext(self.connection, transactional=False)

    def begin(self) -> FakeContext:
        self.begin_calls += 1
        return FakeContext(self.connection, transactional=True)

    async def dispose(self) -> None:
        self.disposed = True

    async def close(self) -> None:
        self.disposed = True
