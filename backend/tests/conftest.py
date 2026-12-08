import os

os.environ.setdefault("CTS_ROLE", "api")
os.environ.setdefault(
    "CTS_SECRET_KEY",
    "test-secret-key-that-is-longer-than-thirty-two-chars",
)
os.environ.setdefault(
    "CTS_DATABASE_URL",
    os.environ.get(
        "CTS_TEST_DATABASE_URL",
        "postgresql+psycopg://cts:cts@localhost:5432/cts_test",
    ),
)

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import (
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

import app.models
from app.db.base import Base
from app.main import app


@pytest.fixture(scope="session", autouse=True)
def reset_test_schema():
    sync_engine = create_engine(os.environ["CTS_DATABASE_URL"], pool_pre_ping=True)
    Base.metadata.drop_all(sync_engine)
    Base.metadata.create_all(sync_engine)
    yield
    Base.metadata.drop_all(sync_engine)
    sync_engine.dispose()


@pytest_asyncio.fixture
async def test_engine():
    engine = create_async_engine(
        os.environ["CTS_DATABASE_URL"],
        poolclass=NullPool,
    )
    async with engine.begin() as connection:
        for table in reversed(Base.metadata.sorted_tables):
            await connection.execute(table.delete())
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def db(test_engine):
    factory = async_sessionmaker(
        test_engine,
        expire_on_commit=False,
    )
    async with factory() as session:
        yield session
        await session.rollback()


@pytest_asyncio.fixture
async def client(test_engine):
    factory = async_sessionmaker(
        test_engine,
        expire_on_commit=False,
    )

    async def override_session():
        async with factory() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise

    from app.db.session import get_session

    app.dependency_overrides[get_session] = override_session
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as http:
        yield http
    app.dependency_overrides.clear()


@pytest.fixture
def session_factory(test_engine):
    return async_sessionmaker(
        test_engine,
        expire_on_commit=False,
    )
