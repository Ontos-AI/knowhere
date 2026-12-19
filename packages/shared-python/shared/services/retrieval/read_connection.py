"""Give a read session's connection back to the pool while a search does other work.

A session keeps its connection until its transaction ends, so one that has
finished reading would hold it through a search request, a model call or a
download. Only a session opened for one retrieval read may be released: ending
the transaction of any other session would commit its caller's work.
"""

from sqlalchemy.ext.asyncio import AsyncSession

_OWNED_READ: str = "lexical_read_owned"


def own_read_session(db: AsyncSession) -> None:
    """Mark a session that only this retrieval reads through."""
    db.info[_OWNED_READ] = True


async def release_read_connection(db: AsyncSession | None) -> None:
    """End an owned session's read; its next query borrows a connection again."""
    if db is not None and db.info.get(_OWNED_READ) is True and db.in_transaction():
        await db.commit()
