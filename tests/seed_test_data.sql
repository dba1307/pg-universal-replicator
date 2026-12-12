-- 1. Standard table with Auto-Increment & PK
CREATE TABLE users (
    id SERIAL PRIMARY KEY,
    username TEXT NOT NULL
);
INSERT INTO users (username) SELECT 'user_' || g FROM generate_series(1, 100) g;

-- 2. Partitioned table with PK
CREATE TABLE events (
    id BIGINT GENERATED ALWAYS AS IDENTITY,
    created_at DATE NOT NULL,
    payload TEXT,
    PRIMARY KEY (id, created_at)
) PARTITION BY RANGE (created_at);

CREATE TABLE events_2025 PARTITION OF events FOR VALUES FROM ('2025-01-01') TO ('2026-01-01');
CREATE TABLE events_2026 PARTITION OF events FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');

INSERT INTO events (created_at, payload)
SELECT '2026-06-01', repeat('x', 500) FROM generate_series(1, 5000);
