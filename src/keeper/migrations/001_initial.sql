CREATE TABLE households (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE libraries (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL REFERENCES households(id),
    name TEXT NOT NULL,
    root_path TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE files (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL REFERENCES households(id),
    library_id TEXT NOT NULL REFERENCES libraries(id),
    relative_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    mtime TEXT NOT NULL,
    media_type TEXT NOT NULL,
    extension TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    phash TEXT,
    width INTEGER,
    height INTEGER,
    exif_datetime TEXT,
    exif_make TEXT,
    exif_model TEXT,
    description TEXT,
    suggested_name TEXT,
    caption_model TEXT,
    captioned_at TEXT,
    missing INTEGER NOT NULL DEFAULT 0,
    indexed_at TEXT NOT NULL,
    UNIQUE (library_id, relative_path)
);

CREATE TABLE duplicate_groups (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL REFERENCES households(id),
    library_id TEXT NOT NULL REFERENCES libraries(id),
    kind TEXT NOT NULL,
    confidence TEXT NOT NULL,
    detail TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE duplicate_members (
    id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL REFERENCES duplicate_groups(id) ON DELETE CASCADE,
    household_id TEXT NOT NULL REFERENCES households(id),
    library_id TEXT NOT NULL REFERENCES libraries(id),
    file_id TEXT NOT NULL REFERENCES files(id),
    hamming INTEGER,
    UNIQUE (group_id, file_id)
);

CREATE TABLE proposals (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL REFERENCES households(id),
    library_id TEXT NOT NULL REFERENCES libraries(id),
    file_id TEXT NOT NULL REFERENCES files(id),
    status TEXT NOT NULL,
    dest_relative_path TEXT NOT NULL,
    reason TEXT NOT NULL,
    confidence TEXT NOT NULL,
    source_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    applied_at TEXT
);

CREATE UNIQUE INDEX proposals_one_open
    ON proposals(file_id)
    WHERE status IN ('pending', 'approved', 'applied');

CREATE TABLE applied_copies (
    id TEXT PRIMARY KEY,
    proposal_id TEXT NOT NULL REFERENCES proposals(id),
    household_id TEXT NOT NULL REFERENCES households(id),
    library_id TEXT NOT NULL REFERENCES libraries(id),
    file_id TEXT NOT NULL REFERENCES files(id),
    dest_relative_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    applied_at TEXT NOT NULL,
    undone_at TEXT
);

CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL REFERENCES households(id),
    library_id TEXT NOT NULL REFERENCES libraries(id),
    file_id TEXT NOT NULL REFERENCES files(id),
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    claimed_by TEXT,
    claimed_at TEXT,
    finished_at TEXT,
    result_json TEXT,
    error TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE scans (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL REFERENCES households(id),
    library_id TEXT NOT NULL REFERENCES libraries(id),
    status TEXT NOT NULL,
    files_seen INTEGER NOT NULL DEFAULT 0,
    proposals_created INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT
);

CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id TEXT NOT NULL REFERENCES households(id),
    library_id TEXT REFERENCES libraries(id),
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    subject_type TEXT,
    subject_id TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX idx_files_library ON files(library_id, relative_path);
CREATE INDEX idx_files_sha ON files(library_id, sha256);
CREATE INDEX idx_files_type ON files(library_id, media_type);
CREATE INDEX idx_proposals_library ON proposals(library_id, status);
CREATE INDEX idx_jobs_status ON jobs(status, created_at);
CREATE INDEX idx_audit_household ON audit_log(household_id, id);
CREATE INDEX idx_scans_library ON scans(library_id, started_at);

CREATE TRIGGER audit_log_no_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only');
END;

CREATE TRIGGER audit_log_no_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log is append-only');
END;
