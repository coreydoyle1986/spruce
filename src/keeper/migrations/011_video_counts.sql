CREATE TABLE video_counts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id TEXT NOT NULL,
    library_key TEXT NOT NULL,
    video_files INTEGER NOT NULL,
    counted_at TEXT NOT NULL
);
