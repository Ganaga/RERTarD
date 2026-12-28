import os
import sys
import logging
import time
import traceback
from datetime import datetime, date, timezone

import requests
import psycopg
from psycopg.types.json import Jsonb


API_URL = "https://api.trainnomade.fr/sncf.json"
DATABASE_URL = os.environ["DATABASE_URL"]
RER_D_UICS = {
    x.strip()
    for x in os.environ["RER_D_UICS"].split(",")
    if x.strip()
}
MIN_RER_STOPS = 2
COLLECT_INTERVAL = int(os.environ.get("COLLECT_INTERVAL", "120"))

# Gares terminales définissant chaque branche.
# Un train appartient à une branche si ses arrêts (liste complète API)
# incluent ces UICs.
BRANCH_CORBEIL_UIC = os.environ.get("BRANCH_CORBEIL_UIC", "")
BRANCH_COMBS_UIC   = os.environ.get("BRANCH_COMBS_UIC", "")
BRANCH_NORD_UICS   = {
    x.strip()
    for x in os.environ.get("BRANCH_NORD_UICS", "").split(",")
    if x.strip()
}

if not RER_D_UICS:
    raise RuntimeError("RER_D_UICS est vide")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)


def parse_datetime(value):
    if not value:
        return None
    return datetime.fromisoformat(value)


def as_int(value):
    if value is None:
        return None
    return int(value)


def classify_branches(all_stops):
    """Retourne les codes de branche du train selon ses arrêts complets."""
    uics = {str(s.get("s", "")) for s in all_stops}
    branches = []
    if BRANCH_CORBEIL_UIC and BRANCH_CORBEIL_UIC in uics:
        branches.append("corbeil")
    if BRANCH_COMBS_UIC and BRANCH_COMBS_UIC in uics:
        branches.append("combs")
    if BRANCH_NORD_UICS and BRANCH_NORD_UICS.issubset(uics):
        branches.append("nord")
    return branches


def create_tables(conn):
    conn.execute("""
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

        CREATE TABLE IF NOT EXISTS train_observation_branches (
            train_observation_id BIGINT NOT NULL REFERENCES train_observations(id),
            branch_code TEXT NOT NULL REFERENCES branches(code),
            PRIMARY KEY (train_observation_id, branch_code)
        );

        CREATE INDEX IF NOT EXISTS idx_tob_branch
            ON train_observation_branches(branch_code);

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
    """)
    conn.commit()


def fetch_data():
    response = requests.get(
        API_URL,
        headers={"User-Agent": "RER-D-Observatoire/0.1"},
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def collect():
    data = fetch_data()

    collected_at = parse_datetime(
        data.get("verifie_le") or data.get("collecte_le")
    )
    expires_at = parse_datetime(data.get("perime_apres"))

    if collected_at is None:
        raise ValueError("collecte_le / verifie_le absent")

    now = datetime.now(timezone.utc)
    if expires_at and now > expires_at:
        raise RuntimeError("Flux temps réel périmé")

    service_date = date.fromisoformat(data["jour"])
    trains = data.get("trains", {})

    with psycopg.connect(DATABASE_URL) as conn:
        if conn.execute(
            "SELECT 1 FROM snapshots WHERE collected_at = %s LIMIT 1",
            (collected_at,),
        ).fetchone():
            logging.debug("Flux inchangé (collected_at=%s), ignoré", collected_at)
            return None, None

        snapshot = conn.execute("""
            INSERT INTO snapshots (
                collected_at, data_timestamp, expires_at,
                service_date, train_count, source
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (
            collected_at,
            parse_datetime(data.get("donnee_du")),
            expires_at,
            service_date,
            len(trains),
            data.get("source"),
        )).fetchone()

        snapshot_id = snapshot[0]
        matched = 0

        for train_key, train in trains.items():
            if train.get("p") not in ("suburbanRailway", "local"):
                continue

            stops = train.get("ar", [])

            matching_stops = [
                stop for stop in stops
                if str(stop.get("s", "")) in RER_D_UICS
            ]

            if len(matching_stops) < MIN_RER_STOPS:
                continue

            matched += 1

            train_date = date.fromisoformat(
                train.get("j", data["jour"])
            )

            obs = conn.execute("""
                INSERT INTO train_observations (
                    snapshot_id, train_key, service_date,
                    category, origin_uic, origin_name,
                    destination_uic, destination_name,
                    current_delay, cancelled, no_realtime, raw
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
            """, (
                snapshot_id,
                train_key,
                train_date,
                train.get("p"),
                train.get("o"),
                train.get("on"),
                train.get("de"),
                train.get("dn"),
                as_int(train.get("r")),
                bool(train.get("an", 0)),
                bool(train.get("nm", 0)),
                Jsonb(train),
            )).fetchone()

            train_obs_id = obs[0]

            # Classification par branche (sur la liste complète des arrêts API)
            for branch_code in classify_branches(stops):
                conn.execute("""
                    INSERT INTO train_observation_branches
                        (train_observation_id, branch_code)
                    VALUES (%s, %s)
                    ON CONFLICT DO NOTHING
                """, (train_obs_id, branch_code))

            # Stockage des arrêts RER D uniquement
            for stop in stops:
                if str(stop.get("s", "")) not in RER_D_UICS:
                    continue

                conn.execute("""
                    INSERT INTO stop_observations (
                        train_observation_id, station_uic,
                        arrival_seconds, departure_seconds,
                        arrival_delay, departure_delay,
                        passed, cancelled_stop
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """, (
                    train_obs_id,
                    str(stop.get("s", "")),
                    as_int(stop.get("a")),
                    as_int(stop.get("d")),
                    as_int(stop.get("ra", 0)),
                    as_int(stop.get("rd", 0)),
                    bool(stop.get("p", 0)),
                    bool(stop.get("x", 0)),
                ))

        conn.commit()

    logging.info(
        "Collecte terminée : %s trains RER D sur %s trains",
        matched,
        len(trains),
    )
    return matched, len(trains)


def run():
    started_at = datetime.now(timezone.utc)
    trains_matched = None
    trains_total = None
    error_message = None
    error_tb = None
    status = "error"

    try:
        trains_matched, trains_total = collect()
        if trains_matched is None:
            return  # flux identique au précédent, rien à enregistrer
        status = "success"
    except Exception:
        error_message = str(sys.exc_info()[1])
        error_tb = traceback.format_exc()
        logging.exception("Erreur de collecte")

    try:
        with psycopg.connect(DATABASE_URL) as conn:
            conn.execute("""
                INSERT INTO collector_runs (
                    started_at, finished_at, status,
                    trains_matched, trains_total,
                    error_message, error_traceback
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (
                started_at,
                datetime.now(timezone.utc),
                status,
                trains_matched,
                trains_total,
                error_message,
                error_tb,
            ))
    except Exception:
        logging.exception("Impossible d'enregistrer le résultat de la collecte")


def wait_for_db(retries=10, delay=3):
    for i in range(retries):
        try:
            with psycopg.connect(DATABASE_URL) as conn:
                create_tables(conn)
            return
        except psycopg.OperationalError as e:
            if i < retries - 1:
                logging.warning(
                    "DB non disponible, nouvelle tentative dans %ss : %s",
                    delay, e,
                )
                time.sleep(delay)
            else:
                raise


if __name__ == "__main__":
    wait_for_db()
    logging.info(
        "Tables initialisées, collecte toutes les %ss",
        COLLECT_INTERVAL,
    )
    while True:
        run()
        time.sleep(COLLECT_INTERVAL)
