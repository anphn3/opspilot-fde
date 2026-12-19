"""Embedding-space bookkeeping: which embedder produced the vectors in the index.

Switching EMBEDDER_PROVIDER changes the vector space. Cosine similarity between a hashing vector and a neural
vector is meaningless, so a corpus must never be served with a mix of them:

* every chunk records `Chunk.embedder` (the producing `Embedder.name`);
* the indexer re-embeds a document whose chunks came from another embedder, even if the file is unchanged, so
  re-running the seed after a switch migrates the whole corpus;
* dense retrieval only scores chunks of the active embedder (defense in depth: BM25 still sees every chunk);
* the API refuses to start while chunks from another embedder remain (`assert_single_space`).
"""

from __future__ import annotations

from sqlalchemy import func, select

from opspilot.core.db import Database
from opspilot.core.errors import ConfigError
from opspilot.core.models import Chunk


class EmbedderMismatchError(ConfigError):
    code = "embedder_mismatch"


async def embedding_spaces(db: Database) -> dict[str, int]:
    """Chunk count per embedder name, across all tenants."""
    async with db.read_session() as session:
        rows = (await session.execute(select(Chunk.embedder, func.count()).group_by(Chunk.embedder))).all()
    return {str(name): int(count) for name, count in rows}


async def assert_single_space(db: Database, embedder_name: str) -> dict[str, int]:
    """Raise if any indexed chunk was embedded by another embedder than `embedder_name`."""
    spaces = await embedding_spaces(db)
    foreign = {name: count for name, count in spaces.items() if name != embedder_name}
    if foreign:
        found = ", ".join(f"{count} chunks by {name!r}" for name, count in sorted(foreign.items()))
        raise EmbedderMismatchError(
            f"the index holds vectors from another embedder ({found}) but the active embedder is "
            f"{embedder_name!r}. Re-run the seed (`python -m scripts.seed`) to re-embed the corpus with the "
            "active embedder, or switch EMBEDDER_PROVIDER back.",
            details={"active": embedder_name, "foreign": foreign},
        )
    return spaces
