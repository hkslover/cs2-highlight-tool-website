CREATE TABLE IF NOT EXISTS matches (
  match_id INTEGER PRIMARY KEY CHECK (match_id > 0),
  sort_time INTEGER,
  payload TEXT NOT NULL CHECK (json_valid(payload)),
  ingested_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_matches_time ON matches (sort_time DESC, match_id DESC);

CREATE TABLE IF NOT EXISTS match_stats (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  total INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT
);

INSERT OR IGNORE INTO match_stats (id, total, updated_at)
SELECT 1, COUNT(*), MAX(ingested_at) FROM matches;

CREATE TRIGGER IF NOT EXISTS matches_after_insert AFTER INSERT ON matches
BEGIN
  UPDATE match_stats SET total = total + 1, updated_at = NEW.ingested_at WHERE id = 1;
END;

CREATE TRIGGER IF NOT EXISTS matches_after_delete AFTER DELETE ON matches
BEGIN
  UPDATE match_stats SET total = total - 1 WHERE id = 1;
END;

PRAGMA optimize;
