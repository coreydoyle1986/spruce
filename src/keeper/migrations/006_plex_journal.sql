CREATE TABLE plex_journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    action TEXT NOT NULL,
    proposal_id TEXT NOT NULL,
    library_key TEXT NOT NULL,
    from_path TEXT NOT NULL,
    to_path TEXT NOT NULL,
    actor TEXT NOT NULL
);

CREATE TRIGGER plex_journal_no_update
BEFORE UPDATE ON plex_journal
BEGIN
    SELECT RAISE(ABORT, 'plex journal is append-only');
END;

CREATE TRIGGER plex_journal_no_delete
BEFORE DELETE ON plex_journal
BEGIN
    SELECT RAISE(ABORT, 'plex journal is append-only');
END;

CREATE TABLE plex_previews (
    id TEXT PRIMARY KEY,
    proposal_ids TEXT NOT NULL,
    created_at TEXT NOT NULL,
    used_at TEXT
);
