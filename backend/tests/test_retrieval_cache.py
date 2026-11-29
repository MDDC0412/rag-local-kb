"""BM25 内存索引的失效与自愈测试。

这一组测试对应服务器上真实出现过的 bug：
容器启动时库里还没有任何已确认分块，空索引被缓存下来；之后文档入库，
但没有任何调用点去失效缓存，于是 BM25 永远召回 0 条 —— 而本机因为
uvicorn --reload 频繁重启，缓存一直被重建，看起来一切正常。

所以这里测的不是"分词对不对"，而是"语料变了，索引会不会自己跟上"。
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base, Chunk, Document, KnowledgeBase
from app.services import retrieval


@pytest_asyncio.fixture
async def session() -> AsyncSession:
    """空内存库：一开始没有任何已确认分块。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async with maker() as s:
        s.add(KnowledgeBase(id=1, name="测试库", description=""))
        await s.commit()
        yield s
    await engine.dispose()


@pytest_asyncio.fixture(autouse=True)
async def _clear_bm25_cache() -> None:
    """每个用例都从"没有缓存"开始，避免用例之间互相污染。"""
    retrieval._bm25_cache.clear()
    retrieval._bm25_signature.clear()
    retrieval._bm25_dirty.clear()


async def _add_confirmed_chunk(session: AsyncSession, chunk_id: int, text: str) -> None:
    """造一篇已入库文档 + 一个已确认分块。"""
    session.add(
        Document(
            id=1,
            kb_id=1,
            filename="制度.md",
            stored_path="data/uploads/fake.md",
            file_hash="hash",
            size=10,
            status="indexed",
        )
    )
    await session.flush()
    session.add(
        Chunk(
            id=chunk_id,
            document_id=1,
            kb_id=1,
            seq=0,
            content=text,
            is_confirmed=1,
        )
    )
    await session.commit()


@pytest.mark.asyncio
async def test_empty_index_is_not_cached_forever(session: AsyncSession) -> None:
    """空库建过索引后，文档入库了也能召回 —— 不需要重启进程。"""
    empty = await retrieval.get_bm25(session, 1)
    assert empty.search("报销", top_n=5) == []

    await _add_confirmed_chunk(session, 1, "差旅报销需要提交增值税发票和行程单")

    # 关键：故意**不调用** invalidate_bm25，模拟"某个调用点忘了失效"。
    # 指纹比对必须让缓存自己发现语料变了。
    index = await retrieval.get_bm25(session, 1)
    hits = index.search("报销", top_n=5)

    assert hits, "语料变了索引就必须重建，否则服务器上 BM25 永远 0 条"
    assert hits[0][0] == 1


@pytest.mark.asyncio
async def test_deleted_chunks_drop_out_of_index(session: AsyncSession) -> None:
    """删掉分块后，旧索引不能继续召回已不存在的 chunk。"""
    await _add_confirmed_chunk(session, 7, "差旅报销需要提交增值税发票和行程单")
    before = await retrieval.get_bm25(session, 1)
    assert before.search("报销", top_n=5)

    chunk = await session.get(Chunk, 7)
    await session.delete(chunk)
    await session.commit()

    after = await retrieval.get_bm25(session, 1)
    assert after.search("报销", top_n=5) == []


@pytest.mark.asyncio
async def test_unconfirmed_chunks_are_not_indexed(session: AsyncSession) -> None:
    """预览态（未确认）的分块不参与检索。"""
    await _add_confirmed_chunk(session, 1, "差旅报销需要提交增值税发票和行程单")
    session.add(
        Chunk(
            id=2,
            document_id=1,
            kb_id=1,
            seq=1,
            content="尚未确认的预览块，里面也有报销两个字",
            is_confirmed=0,
        )
    )
    await session.commit()

    index = await retrieval.get_bm25(session, 1)
    assert all(chunk_id != 2 for chunk_id, _ in index.search("报销", top_n=10))
