import asyncio

from database import engine
from migration_state import validate_schema
from sqlalchemy import text


async def check() -> None:
    await validate_schema()
    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1"))
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(check())
