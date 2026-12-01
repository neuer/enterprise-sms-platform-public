"""PostgreSQL 仓储与服务基类：统一收拢运行时配置与进程共享连接池获取。"""

from __future__ import annotations

from typing import ClassVar

from app.core.runtime_resources import ManagedAsyncEngine, database_engine
from app.settings import DatabaseRole, Settings, get_settings


class SqlRepositoryBase:
    """共享 PostgreSQL 仓储基类，按声明职责与组件获取进程共享连接池。"""

    _db_role: ClassVar[DatabaseRole | None] = None
    _db_component: ClassVar[str | None] = None
    _lazy_settings: ClassVar[bool] = False
    _deferred_settings: Settings | None
    settings: Settings

    def __init__(self, settings: Settings | None = None) -> None:
        self._deferred_settings = settings
        if not self._lazy_settings or settings is not None:
            self.settings = settings or get_settings()

    def _engine(self) -> ManagedAsyncEngine:
        if not hasattr(self, "settings"):
            self.settings = self._deferred_settings or get_settings()
        role = self._db_role
        url = (
            self.settings.database_url_for(role)
            if role is not None
            else self.settings.database_url
        )
        if self._db_component is not None:
            return database_engine(url, component=self._db_component)
        return database_engine(url)
