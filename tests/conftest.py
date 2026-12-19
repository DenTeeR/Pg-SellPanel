"""Tests run against a real PostgreSQL (row locks and ON CONFLICT matter). Set TEST_DATABASE_URL to point
elsewhere; the database is wiped before each test."""

from __future__ import annotations

import os

import pytest
from sqlalchemy import text

from bot.db import make_engine, make_sessionmaker
from bot.db.models import Base, User
from bot.services.provisioning import Provisioner
from tests.fakes import FakePanel, RecordingNotifier

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://postgres@127.0.0.1:55432/bot_test")


@pytest.fixture(scope="session")
async def engine():
    engine = make_engine(TEST_DATABASE_URL)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
async def sm(engine):
    tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    return make_sessionmaker(engine)


@pytest.fixture
def panel_api() -> FakePanel:
    return FakePanel()


@pytest.fixture
def notifier() -> RecordingNotifier:
    return RecordingNotifier()


@pytest.fixture
def provisioner(sm, panel_api, notifier) -> Provisioner:
    return Provisioner(sm, panel_api, notifier, role_id=7, username_prefix="rs", max_attempts=3)


async def make_user(sm, user_id: int = 1001, balance: int = 0) -> User:
    async with sm.begin() as session:
        user = User(id=user_id, username=f"u{user_id}", full_name="Test User", balance=balance)
        session.add(user)
    return user
