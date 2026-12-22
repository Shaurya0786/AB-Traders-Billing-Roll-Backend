from contextvars import ContextVar, Token
from typing import AsyncGenerator, Union
from uuid import uuid4

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_scoped_session,
    create_async_engine,
    async_sessionmaker,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import NullPool

import os
import re
from dotenv import load_dotenv

load_dotenv()

# Database URL - using SQLite for local development as fallback
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./test.db")

class Base(DeclarativeBase):
    pass

# Context variable to handle session scope
session_context: ContextVar[str] = ContextVar("session_context")

def get_session_context() -> str:
    return session_context.get()

def set_session_context(session_id: str) -> Token:
    return session_context.set(session_id)

def reset_session_context(context: Token) -> None:
    session_context.reset(context)

def engine_options(url: str) -> tuple[str, dict]:
    """The address and settings to connect with. Supabase's pooler has two doors: 5432 gives each connection to one
    server for as long as it is open, 15 in all, so a few of Vercel's servers, each keeping some open, used them all up
    and every request failed. 6543 lends a connection for one transaction only. So: that door, nothing kept open
    between requests, and no prepared statements remembered (the next transaction may be on another connection)."""
    if "sqlite" in url:
        return url, {"connect_args": {"check_same_thread": False}}
    if "asyncpg" not in url:
        return url, {}
    return re.sub(r"(\.pooler\.supabase\.com):5432(?=/|$)", r"\1:6543", url), {
        "poolclass": NullPool,
        "connect_args": {"statement_cache_size": 0, "prepared_statement_cache_size": 0,
                         "prepared_statement_name_func": lambda: f"__asyncpg_{uuid4()}__"},
    }


_url, _options = engine_options(DATABASE_URL)
engine = create_async_engine(
    _url,
    **_options,
    # SQL logging is off: it printed every enquiry's name, email and phone to the server logs. SQL_ECHO=1 turns it on locally.
    echo=os.getenv("SQL_ECHO") == "1",
)

async_session_factory = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)

session: Union[AsyncSession, async_scoped_session] = async_scoped_session(
    session_factory=async_session_factory,
    scopefunc=get_session_context
)

async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    Dependency to get the database session.
    Since we are using async_scoped_session, this acts as a proxy to the
    session attached to the current scope (request).
    """
    # Create a new session for the current context if one doesn't exist
    # or return the existing one.
    # Note: With scoped_session, calling it returns the session.
    db = session() 
    try:
        yield db
    finally:
        await db.close()
        # await session.remove() # Optional: remove session from registry
