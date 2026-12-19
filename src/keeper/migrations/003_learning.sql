ALTER TABLE files ADD COLUMN caption_tags TEXT;
ALTER TABLE files ADD COLUMN detected_text TEXT;
ALTER TABLE files ADD COLUMN caption_confidence REAL;

CREATE TABLE suggestion_feedback (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL REFERENCES households(id),
    library_id TEXT NOT NULL REFERENCES libraries(id),
    file_id TEXT,
    outcome TEXT NOT NULL,
    suggested_name TEXT,
    chosen_name TEXT,
    caption TEXT,
    tags TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE style_rules (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL REFERENCES households(id),
    library_id TEXT NOT NULL REFERENCES libraries(id),
    rule TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX idx_feedback_library ON suggestion_feedback(library_id, created_at);
CREATE INDEX idx_style_rules_library ON style_rules(library_id, created_at);
