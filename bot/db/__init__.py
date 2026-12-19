from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from .models import Base

SessionMaker = async_sessionmaker[AsyncSession]


def make_engine(url: str, **kwargs) -> AsyncEngine:
    return create_async_engine(url, pool_pre_ping=True, **kwargs)


def make_sessionmaker(engine: AsyncEngine) -> SessionMaker:
    # expire_on_commit=False: objects returned from a service stay readable after its transaction ends.
    return async_sessionmaker(engine, expire_on_commit=False)


__all__ = ["Base", "SessionMaker", "make_engine", "make_sessionmaker"]
