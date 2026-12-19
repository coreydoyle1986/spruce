CREATE TABLE bulk_nonces (
    id TEXT PRIMARY KEY,
    household_id TEXT NOT NULL REFERENCES households(id),
    library_id TEXT NOT NULL REFERENCES libraries(id),
    action TEXT NOT NULL,
    ids_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    used_at TEXT
);

CREATE TABLE tmdb_cache (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    household_id TEXT NOT NULL REFERENCES households(id),
    library_id TEXT NOT NULL REFERENCES libraries(id),
    kind TEXT NOT NULL,
    query_key TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    UNIQUE (library_id, kind, query_key)
);

CREATE INDEX idx_bulk_nonces_library ON bulk_nonces(library_id, created_at);
CREATE INDEX idx_tmdb_cache_lookup ON tmdb_cache(library_id, kind, query_key);
