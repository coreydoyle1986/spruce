CREATE TABLE apply_batches (
    id TEXT PRIMARY KEY,
    actor TEXT NOT NULL,
    proposal_ids TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    used INTEGER NOT NULL DEFAULT 0
);
