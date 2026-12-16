"""A query's result is cut to a size the server and the AI model can
take: by rows, by bytes in all, and by bytes per text value. Each cut
says so (truncated, with a note). sample_rows is cut the same way. Runs
real queries on the test Postgres."""

from collections.abc import AsyncGenerator, Awaitable, Callable

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import Workspace
from app.config import settings
from app.query import schema_cache
from app.query.service import run_query

pytestmark = pytest.mark.asyncio


async def test_a_result_over_the_byte_cap_is_cut_off_and_says_so(
    db_session: AsyncSession,
    seeded_workspace: tuple[Workspace, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, _ = seeded_workspace
    monkeypatch.setattr(settings, "max_result_bytes", 5_000)

    # 100 rows of 1,000 bytes: under the row cap, 20 times over the byte cap.
    result = await run_query(
        db_session, workspace, "select repeat('x', 1000) as v from generate_series(1, 100)"
    )

    assert result["status"] == "succeeded", result["error"]
    assert len(result["rows"]) == 5
    assert result["truncated"] is True
    assert "5,000 bytes" in result["note"]


async def test_a_text_value_over_the_value_cap_is_shortened_and_says_so(
    db_session: AsyncSession,
    seeded_workspace: tuple[Workspace, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, _ = seeded_workspace
    monkeypatch.setattr(settings, "max_value_bytes", 101)

    result = await run_query(db_session, workspace, "select repeat('é', 1000) as v")

    assert result["status"] == "succeeded", result["error"]
    # 101 bytes hold 50 two-byte letters and half of one: the half is dropped.
    assert result["rows"] == [{"v": "é" * 50}]
    assert result["truncated"] is True


async def test_a_result_within_every_cap_is_whole(
    db_session: AsyncSession, seeded_workspace: tuple[Workspace, str]
) -> None:
    workspace, _ = seeded_workspace

    result = await run_query(db_session, workspace, "select repeat('x', 1000) as v")

    assert result["rows"] == [{"v": "x" * 1000}]
    assert "truncated" not in result


@pytest_asyncio.fixture
async def big_notes(
    db_session: AsyncSession,
) -> AsyncGenerator[Callable[[int, int], Awaitable[None]]]:
    """Fills a table "big_notes" with `rows` text values of `value_bytes`
    each. The suite only drops its own model tables, so this drops it."""

    async def fill(rows: int, value_bytes: int) -> None:
        await db_session.execute(text("create table big_notes (note text)"))
        await db_session.execute(
            text("insert into big_notes select repeat('x', :size) from generate_series(1, :rows)"),
            {"size": value_bytes, "rows": rows},
        )
        await db_session.commit()

    yield fill
    await db_session.rollback()
    await db_session.execute(text("drop table if exists big_notes"))
    await db_session.commit()


async def test_sampled_rows_stop_at_the_byte_cap(
    db_session: AsyncSession,
    seeded_workspace: tuple[Workspace, str],
    monkeypatch: pytest.MonkeyPatch,
    big_notes: Callable[[int, int], Awaitable[None]],
) -> None:
    workspace, _ = seeded_workspace
    monkeypatch.setattr(settings, "max_result_bytes", 5_000)
    await big_notes(20, 1_000)

    rows = await schema_cache.sample_rows(db_session, workspace, "big_notes", 20)

    assert len(rows) == 5


async def test_a_sampled_text_value_over_the_value_cap_is_shortened(
    db_session: AsyncSession,
    seeded_workspace: tuple[Workspace, str],
    monkeypatch: pytest.MonkeyPatch,
    big_notes: Callable[[int, int], Awaitable[None]],
) -> None:
    workspace, _ = seeded_workspace
    monkeypatch.setattr(settings, "max_value_bytes", 100)
    await big_notes(1, 50_000)

    rows = await schema_cache.sample_rows(db_session, workspace, "big_notes", 1)

    assert len(rows[0]["note"]) == 100
