from __future__ import annotations

from sqlalchemy import event, inspect, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bot.config import settings
from bot.db.base import Base

_IS_SQLITE = settings.db_url.startswith("sqlite")

engine = create_async_engine(
    settings.db_url,
    echo=False,
    pool_pre_ping=True,
    connect_args={"timeout": 30} if _IS_SQLITE else {},
)

if _IS_SQLITE:

    @event.listens_for(engine.sync_engine, "connect")
    def _sqlite_pragmas(dbapi_connection, connection_record) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=30000")
        finally:
            cursor.close()


SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


def _ensure_payment_columns(sync_conn) -> None:
    inspector = inspect(sync_conn)
    columns = {column["name"] for column in inspector.get_columns("payments")}
    additions = {
        "pay_url": "TEXT",
        "payment_method": "VARCHAR(32)",
        "provider_status": "VARCHAR(32)",
    }
    for name, ddl in additions.items():
        if name not in columns:
            sync_conn.execute(
                text(f"ALTER TABLE payments ADD COLUMN {name} {ddl}")
            )


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_payment_columns)
