CREATE TABLE IF NOT EXISTS snapshots (
    id BIGSERIAL PRIMARY KEY,
    collected_at TIMESTAMPTZ NOT NULL,
    data_timestamp TIMESTAMPTZ,
    expires_at TIMESTAMPTZ,
    service_date DATE,
    train_count INTEGER,
    source TEXT
);

CREATE TABLE IF NOT EXISTS train_observations (
    id BIGSERIAL PRIMARY KEY,
    snapshot_id BIGINT NOT NULL REFERENCES snapshots(id),
    train_key TEXT NOT NULL,
    service_date DATE NOT NULL,
    category TEXT,
    origin_uic TEXT,
    origin_name TEXT,
    destination_uic TEXT,
    destination_name TEXT,
    current_delay INTEGER,
    cancelled BOOLEAN DEFAULT FALSE,
    no_realtime BOOLEAN DEFAULT FALSE,
    raw JSONB,
    UNIQUE (snapshot_id, train_key)
);

CREATE INDEX IF NOT EXISTS idx_train_service
    ON train_observations(service_date, train_key);

CREATE INDEX IF NOT EXISTS idx_train_origin
    ON train_observations(origin_uic);

CREATE TABLE IF NOT EXISTS stop_observations (
    id BIGSERIAL PRIMARY KEY,
    train_observation_id BIGINT
        REFERENCES train_observations(id),
    station_uic TEXT NOT NULL,
    arrival_seconds INTEGER,
    departure_seconds INTEGER,
    arrival_delay INTEGER,
    departure_delay INTEGER,
    passed BOOLEAN DEFAULT FALSE,
    cancelled_stop BOOLEAN DEFAULT FALSE
);

CREATE INDEX IF NOT EXISTS idx_stop_station
    ON stop_observations(station_uic);

CREATE INDEX IF NOT EXISTS idx_stop_observation
    ON stop_observations(train_observation_id);

-- Référentiel des branches géographiques
CREATE TABLE IF NOT EXISTS branches (
    code TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    description TEXT
);

INSERT INTO branches (code, label, description) VALUES
    ('corbeil', 'Branche Corbeil',        'Paris Gare de Lyon ↔ Corbeil-Essonnes'),
    ('combs',   'Branche Combs-la-Ville', 'Paris Gare de Lyon ↔ Combs-la-Ville-Lieusaint'),
    ('nord',    'Branche Nord',           'Gare du Nord ↔ Stade de France')
ON CONFLICT (code) DO NOTHING;

-- Affectation N:N train_observation ↔ branche
CREATE TABLE IF NOT EXISTS train_observation_branches (
    train_observation_id BIGINT NOT NULL REFERENCES train_observations(id),
    branch_code TEXT NOT NULL REFERENCES branches(code),
    PRIMARY KEY (train_observation_id, branch_code)
);

CREATE INDEX IF NOT EXISTS idx_tob_branch
    ON train_observation_branches(branch_code);

-- Consolidation des retards définitifs (alimentée par un script séparé, phase 3)
-- source_stop_observation_id : observation ayant servi au calcul du retard final (traçabilité)
CREATE TABLE IF NOT EXISTS train_results (
    id BIGSERIAL PRIMARY KEY,
    service_date DATE NOT NULL,
    train_key TEXT NOT NULL,
    branch_code TEXT REFERENCES branches(code),
    category TEXT,
    origin_uic TEXT,
    destination_uic TEXT,
    station_uic TEXT NOT NULL,
    final_arrival_delay INTEGER,
    final_departure_delay INTEGER,
    cancelled BOOLEAN NOT NULL DEFAULT FALSE,
    status TEXT NOT NULL DEFAULT 'unknown',
    source_stop_observation_id BIGINT REFERENCES stop_observations(id),
    consolidated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (service_date, train_key, station_uic, branch_code)
);

CREATE INDEX IF NOT EXISTS idx_results_date_station
    ON train_results(service_date, station_uic);

CREATE INDEX IF NOT EXISTS idx_results_branch
    ON train_results(branch_code, service_date);

CREATE TABLE IF NOT EXISTS collector_runs (
    id BIGSERIAL PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    status TEXT NOT NULL,
    trains_matched INTEGER,
    trains_total INTEGER,
    error_message TEXT,
    error_traceback TEXT
);
