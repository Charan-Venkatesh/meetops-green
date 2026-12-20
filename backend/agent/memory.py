"""Persistent conversation memory (Postgres): messages + a small structured state used to resolve references."""
from __future__ import annotations

import uuid

from ..core.db import Database
from ..core.errors import NotFoundError


class Memory:
    """Persistent conversation memory: messages and structured state per conversation."""
    def __init__(self, db: Database):
        self.db = db

    async def open(self, user_id: int, conversation_id: str | None) -> tuple[str, dict]:
        """Open an existing conversation (ownership checked) or create one; returns its id and saved state."""
        if conversation_id:
            try:
                cid = uuid.UUID(conversation_id)
            except ValueError:
                raise NotFoundError("conversation not found")
            row = await self.db.rw.fetchrow("SELECT state FROM conversations WHERE id=$1 AND user_id=$2", cid, user_id)
            if row is None:
                raise NotFoundError("conversation not found")
            return str(cid), row["state"] or {}
        cid = uuid.uuid4()
        await self.db.rw.execute("INSERT INTO conversations(id, user_id) VALUES($1,$2)", cid, user_id)
        return str(cid), {}

    async def add_message(self, cid: str, role: str, content: str) -> None:
        """Append a message to a conversation."""
        await self.db.rw.execute("INSERT INTO messages(conversation_id, role, content) VALUES($1,$2,$3)",
                                 uuid.UUID(cid), role, content)

    async def history(self, cid: str, limit: int) -> list[dict]:
        """The last `limit` messages, oldest first."""
        rows = await self.db.rw.fetch(
            "SELECT role, content FROM (SELECT id, role, content FROM messages WHERE conversation_id=$1 "
            "ORDER BY id DESC LIMIT $2) t ORDER BY id", uuid.UUID(cid), limit)
        return [{"role": r["role"], "content": r["content"]} for r in rows]

    async def save_state(self, cid: str, state: dict) -> None:
        """Persist the conversation's structured state."""
        await self.db.rw.execute("UPDATE conversations SET state=$2, updated_at=now() WHERE id=$1", uuid.UUID(cid), state)
