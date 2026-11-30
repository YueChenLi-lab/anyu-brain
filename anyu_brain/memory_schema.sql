CREATE TABLE memory_fact (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('place', 'location', 'preference')),
    subject TEXT NOT NULL,
    value TEXT,
    zone TEXT,
    surface TEXT,
    source TEXT NOT NULL CHECK (source IN ('map_config', 'user_statement', 'sensor_observation', 'verified_task')),
    source_ref TEXT,
    evidence_at TEXT,
    observed_at TEXT NOT NULL,
    confidence REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    valid_until TEXT NOT NULL CHECK (valid_until > observed_at),
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    visibility TEXT NOT NULL CHECK (visibility IN ('local', 'planner')),
    invalidated_at TEXT,
    dedupe_key TEXT NOT NULL UNIQUE,
    CHECK (
        (kind = 'place' AND value IS NOT NULL AND zone IS NOT NULL AND surface IS NULL AND source = 'map_config')
        OR (kind = 'location' AND value IS NULL AND zone IS NOT NULL AND source <> 'map_config')
        OR (kind = 'preference' AND value IS NOT NULL AND zone IS NULL AND surface IS NULL
            AND source = 'user_statement' AND visibility = 'local')
    ),
    CHECK (source <> 'verified_task' OR (source_ref IS NOT NULL AND evidence_at IS NOT NULL))
);

CREATE INDEX memory_lookup ON memory_fact (kind, subject, observed_at DESC);

CREATE TABLE memory_revision (
    fact_id INTEGER NOT NULL REFERENCES memory_fact(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN ('created', 'updated', 'corrected', 'invalidated')),
    source TEXT NOT NULL,
    source_ref TEXT,
    changed_at TEXT NOT NULL,
    PRIMARY KEY (fact_id, version)
);

PRAGMA user_version = 1;
