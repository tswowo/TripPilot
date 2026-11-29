CREATE TABLE IF NOT EXISTS user_memories
(
    id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id               bigint NOT NULL,
    memory_key            varchar(64) NOT NULL,
    memory_value          jsonb NOT NULL,
    source_turn_id        uuid NOT NULL,
    source_conversation_id uuid NOT NULL,
    version               integer NOT NULL DEFAULT 1,
    status                varchar(16) NOT NULL DEFAULT 'active',
    create_time           timestamptz NOT NULL DEFAULT now(),
    update_time           timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uk_user_memories_user_key UNIQUE (user_id, memory_key),
    CONSTRAINT ck_user_memories_status CHECK (status IN ('active', 'deleted')),
    CONSTRAINT ck_user_memories_version CHECK (version >= 1)
);

CREATE INDEX IF NOT EXISTS idx_user_memories_active_user
    ON user_memories (user_id, memory_key)
    WHERE status = 'active';
