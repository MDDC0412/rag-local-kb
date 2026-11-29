"""异步引擎与会话工厂（SQLite + aiosqlite）。"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.db.models import Base

logger = logging.getLogger(__name__)

_settings = get_settings()

engine = create_async_engine(
    f"sqlite+aiosqlite:///{_settings.db_path}",
    echo=False,
    future=True,
)


@event.listens_for(engine.sync_engine, "connect")
def _enable_sqlite_foreign_keys(dbapi_connection, connection_record) -> None:
    """每条连接都打开外键约束。

    `PRAGMA foreign_keys` 是**连接级**开关，不是库级设置：只在建表那条连接上执行，
    连接池里其它连接仍然是关的，DDL 里写的 `ON DELETE CASCADE` 就等于没写。
    这正是「删文档后标签留了下来」的成因之一，必须按连接打。
    """
    del connection_record  # 事件签名要求，这里用不到
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def init_db() -> None:
    """建表（开发期用 create_all，改表写 scripts/migrate_*.py）并清理历史孤儿数据。"""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

        # 旧版本删文档时漏删了 document_tags（见 delete_document 的注释）。
        # 这些孤儿行不会自己消失，等 SQLite 把同一个 id 复用给新文档时，
        # 新文档就"继承"了被删文档的标签。启动时清一次，老库也能自愈。
        result = await conn.exec_driver_sql(
            "DELETE FROM document_tags WHERE document_id NOT IN (SELECT id FROM documents)"
        )
        if result.rowcount:
            logger.info("已清理 %s 条孤儿标签关联（所属文档已不存在）", result.rowcount)


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI 依赖：每个请求一个 session。"""
    async with SessionLocal() as session:
        yield session
