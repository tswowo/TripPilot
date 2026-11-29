"""用户长期记忆的 PostgreSQL Repository。"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from trippilot.db.models import UserMemory
from trippilot.db.session import session_scope
from trippilot.memory.contracts import MemoryItem, MemoryOperation

ACTIVE = "active"
DELETED = "deleted"


async def list_active_user_memories(*, user_id: int) -> list[MemoryItem]:
    stmt = (
        select(UserMemory.memory_key, UserMemory.memory_value)
        .where(UserMemory.user_id == user_id, UserMemory.status == ACTIVE)
        .order_by(UserMemory.memory_key)
    )
    async with session_scope() as db:
        rows = (await db.execute(stmt)).all()

    return [
        MemoryItem(
            key=row.memory_key,
            value=row.memory_value if isinstance(row.memory_value, list) else str(row.memory_value),
        )
        for row in rows
    ]


async def apply_memory_operations(
    *,
    user_id: int,
    operations: Sequence[MemoryOperation],
    turn_id: uuid.UUID,
    conversation_id: uuid.UUID,
) -> None:
    if not operations:
        return

    async with session_scope() as db:
        for operation in operations:
            if operation.action == "delete":
                stmt = (
                    update(UserMemory)
                    .where(
                        UserMemory.user_id == user_id,
                        UserMemory.memory_key == operation.key,
                        UserMemory.status == ACTIVE,
                    )
                    .values(
                        status=DELETED,
                        version=UserMemory.version + 1,
                        source_turn_id=turn_id,
                        source_conversation_id=conversation_id,
                        update_time=func.now(),
                    )
                )
            else:
                stmt = pg_insert(UserMemory).values(
                    user_id=user_id,
                    memory_key=operation.key,
                    memory_value=operation.value,
                    source_turn_id=turn_id,
                    source_conversation_id=conversation_id,
                    version=1,
                    status=ACTIVE,
                )
                stmt = stmt.on_conflict_do_update(
                    index_elements=[UserMemory.user_id, UserMemory.memory_key],
                    set_={
                        "memory_value": operation.value,
                        "source_turn_id": turn_id,
                        "source_conversation_id": conversation_id,
                        "version": UserMemory.version + 1,
                        "status": ACTIVE,
                        "update_time": func.now(),
                    },
                    where=or_(
                        UserMemory.status != ACTIVE,
                        UserMemory.memory_value.is_distinct_from(operation.value),
                    ),
                )
            await db.execute(stmt)
