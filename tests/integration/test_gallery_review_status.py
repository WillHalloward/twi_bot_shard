"""Gallery review/migration timestamps must fit the naive-UTC columns."""

import os

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("TEST_DATABASE_URL"),
        reason="TEST_DATABASE_URL not set; real-Postgres integration tests skipped",
    ),
]


async def test_entry_can_be_created_reviewed_and_migrated(clean_db) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from utils.repositories.gallery_migration_repository import (
        GalleryMigrationRepository,
    )

    await clean_db.execute("TRUNCATE gallery_migration")
    url = os.environ["TEST_DATABASE_URL"].replace(
        "postgresql://", "postgresql+asyncpg://"
    )
    engine = create_async_engine(url)

    async def session() -> AsyncSession:
        return AsyncSession(engine)

    repo = GalleryMigrationRepository(session)
    try:
        assert await repo.create_migration_entry(1, 2, "gallery", 3) is not None
        assert await repo.update_review_status(1, reviewed_by=9)
        assert await repo.update_migration_status(1)
    finally:
        await engine.dispose()

    row = await clean_db.fetchrow("SELECT * FROM gallery_migration")
    assert row["reviewed"] and row["reviewed_at"] is not None
    assert row["migrated"] and row["migrated_at"] is not None
