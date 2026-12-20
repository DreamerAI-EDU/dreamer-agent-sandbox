-- GO-22 (chat scope separation) — per-(student, scope) engine session map.
--
-- Replaces the one-session-per-student assumption of ws_chat_session_map
-- (migrations/phase8g_ws_chat_session_map.sql): a child has a homework
-- conversation and one conversation per curriculum week, and the two must
-- never share an engine session or a resume pointer.
--
-- scope vocabulary (closed set, enforced in auth/ws_chat.py):
--   'homework'                — everything that is not curriculum mode
--   'curriculum:wkNN'         — curriculum mode with a resolved week
--   'curriculum:unresolved'   — curriculum mode whose week could not be read
--
-- The FK clause is copied verbatim from the existing table (verified against
-- production on 2026-12-18: FOREIGN KEY (student_id) REFERENCES students(id)).
-- Additive and brand-new: no ALTER, safe to re-run, and ensure_schema() carries
-- the same DDL in auth/db.py so a fresh DB needs no separate step.
CREATE TABLE IF NOT EXISTS student_chat_scope_map (
    student_id     TEXT NOT NULL,
    scope          TEXT NOT NULL,   -- 'homework' | 'curriculum:wkNN' | 'curriculum:unresolved'
    engine_session TEXT NOT NULL,   -- DeepTutor unified_xxx
    created_at     TEXT NOT NULL,   -- ISO-8601 UTC, when this scope was first seen
    updated_at     TEXT NOT NULL,   -- last engine-session change
    last_turn_at   TEXT NOT NULL,   -- last turn end for this scope (idle rotation input)
    PRIMARY KEY (student_id, scope),
    FOREIGN KEY (student_id) REFERENCES students(id)
);

CREATE INDEX IF NOT EXISTS idx_chat_scope_map_updated
    ON student_chat_scope_map(updated_at);

CREATE INDEX IF NOT EXISTS idx_chat_scope_map_last_turn
    ON student_chat_scope_map(last_turn_at);
