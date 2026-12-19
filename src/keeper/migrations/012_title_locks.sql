CREATE TABLE title_locks (
    file_id TEXT PRIMARY KEY,
    tmdb_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    year INTEGER,
    locked_at TEXT NOT NULL
);

CREATE TABLE subtitle_folder_reports (
    id INTEGER PRIMARY KEY,
    library_key TEXT NOT NULL,
    folder TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    found_at TEXT NOT NULL
);
