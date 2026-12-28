import os
import sys
import logging
import time
import traceback
from datetime import datetime, timezone

import requests
import psycopg
from psycopg.types.json import Jsonb


API_URL = "https://prim.iledefrance-mobilites.fr/marketplace/estimated-timetable"
IDFM_API_KEY = os.environ["IDFM_API_KEY"]
DATABASE_URL = os.environ["DATABASE_URL"]
LINE_REF = os.environ.get("IDFM_LINE_REF", "STIF:Line::C01728:")
COLLECT_INTERVAL = int(os.environ.get("COLLECT_INTERVAL", "120"))

# SP codes des gares terminales de branche (identifiants IDFM StopArea).
# Un train appartient à une branche si ses arrêts incluent ces SP codes.
BRANCH_CORBEIL_SP = os.environ.get("BRANCH_CORBEIL_SP", "")
BRANCH_COMBS_SP   = os.environ.get("BRANCH_COMBS_SP", "")
BRANCH_NORD_SPS   = {
    x.strip()
    for x in os.environ.get("BRANCH_NORD_SPS", "").split(",")
    if x.strip()
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)


def parse_dt(value):
    if not value:
        return None
    return datetime.fromisoformat(value)


def delay_seconds(aimed, expected):
    if aimed is None or expected is None:
        return None
    return int((expected - aimed).total_seconds())


def classify_branches(stop_refs):
    branches = []
    if BRANCH_CORBEIL_SP and BRANCH_CORBEIL_SP in stop_refs:
        branches.append("corbeil")
    if BRANCH_COMBS_SP and BRANCH_COMBS_SP in stop_refs:
        branches.append("combs")
    if BRANCH_NORD_SPS and BRANCH_NORD_SPS.issubset(stop_refs):
        branches.append("nord")
    return branches


def create_tables(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS snapshots (
            id BIGSERIAL PRIMARY KEY,
            collected_at TIMESTAMPTZ NOT NULL,
            response_timestamp TIMESTAMPTZ,
            line_ref TEXT,
            journey_count INTEGER
        );

        CREATE TABLE IF NOT EXISTS train_observations (
            id BIGSERIAL PRIMARY KEY,
            snapshot_id BIGINT NOT NULL REFERENCES snapshots(id),
            journey_ref TEXT NOT NULL,
            train_numbers TEXT,
            service_date DATE NOT NULL,
            origin_ref TEXT,
            origin_name TEXT,
            destination_ref TEXT,
            destination_name TEXT,
            current_delay INTEGER,
            cancelled BOOLEAN DEFAULT FALSE,
            raw JSONB,
            UNIQUE (snapshot_id, journey_ref)
        );

        CREATE INDEX IF NOT EXISTS idx_train_service
            ON train_observations(service_date, journey_ref);

        CREATE TABLE IF NOT EXISTS stop_observations (
            id BIGSERIAL PRIMARY KEY,
            train_observation_id BIGINT REFERENCES train_observations(id),
            station_ref TEXT NOT NULL,
            station_name TEXT,
            stop_order INTEGER,
            aimed_arrival TIMESTAMPTZ,
            aimed_departure TIMESTAMPTZ,
            expected_arrival TIMESTAMPTZ,
            expected_departure TIMESTAMPTZ,
            arrival_delay INTEGER,
            departure_delay INTEGER,
            arrival_status TEXT,
            departure_status TEXT,
            cancelled_stop BOOLEAN DEFAULT FALSE
        );

        CREATE INDEX IF NOT EXISTS idx_stop_station
            ON stop_observations(station_ref);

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

        CREATE TABLE IF NOT EXISTS collector_runs (
            id BIGSERIAL PRIMARY KEY,
            started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            finished_at TIMESTAMPTZ,
            status TEXT NOT NULL,
            journeys_collected INTEGER,
            error_message TEXT,
            error_traceback TEXT
        );
    """)
    conn.commit()


def fetch_data():
    response = requests.get(
        API_URL,
        headers={
            "apikey": IDFM_API_KEY,
            "User-Agent": "RER-D-Observatoire/0.1",
        },
        params={"LineRef": LINE_REF},
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def collect():
    data = fetch_data()

    collected_at = datetime.now(timezone.utc)

    delivery = (
        data["Siri"]["ServiceDelivery"]
        ["EstimatedTimetableDelivery"][0]
        ["EstimatedJourneyVersionFrame"][0]
    )
    response_ts = parse_dt(
        data["Siri"]["ServiceDelivery"].get("ResponseTimestamp")
    )
    journeys = delivery.get("EstimatedVehicleJourney", [])

    with psycopg.connect(DATABASE_URL) as conn:
        snap = conn.execute("""
            INSERT INTO snapshots (collected_at, response_timestamp, line_ref, journey_count)
            VALUES (%s, %s, %s, %s)
            RETURNING id
        """, (collected_at, response_ts, LINE_REF, len(journeys))).fetchone()
        snapshot_id = snap[0]

        for journey in journeys:
            journey_ref = journey["DatedVehicleJourneyRef"]["value"]

            # TrainNumbers contient des strings directement (pas des dicts)
            train_numbers = ",".join(
                journey.get("TrainNumbers", {}).get("TrainNumberRef", [])
            )

            calls = journey.get("EstimatedCalls", {}).get("EstimatedCall", [])
            if not calls:
                continue

            # Origine/destination au niveau journey (plus fiables que first/last call
            # car les arrêts déjà passés sont dans RecordedCalls, pas EstimatedCalls)
            origin_ref  = (journey.get("OriginRef") or {}).get("value")
            origin_name = next(
                (n["value"] for n in journey.get("OriginName", [])), None
            )
            dest_ref  = (journey.get("DestinationRef") or {}).get("value")
            dest_name = next(
                (n["value"] for n in journey.get("DestinationName", [])), None
            )

            # Date de service = date de la réponse API (robuste pour 99% des cas)
            service_date = collected_at.date()

            # Annulation : tous les arrêts sont CANCELLED
            cancelled = bool(calls) and all(
                c.get("ArrivalStatus") == "CANCELLED" or c.get("DepartureStatus") == "CANCELLED"
                for c in calls
            )

            # Retard courant = retard à destination (dernier arrêt estimé)
            last = calls[-1]
            last_aimed_arr = parse_dt(last.get("AimedArrivalTime"))
            last_exp_arr   = parse_dt(last.get("ExpectedArrivalTime"))
            current_delay  = delay_seconds(last_aimed_arr, last_exp_arr)

            obs = conn.execute("""
                INSERT INTO train_observations (
                    snapshot_id, journey_ref, train_numbers, service_date,
                    origin_ref, origin_name, destination_ref, destination_name,
                    current_delay, cancelled, raw
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (snapshot_id, journey_ref) DO NOTHING
                RETURNING id
            """, (
                snapshot_id, journey_ref, train_numbers or None, service_date,
                origin_ref, origin_name, dest_ref, dest_name,
                current_delay, cancelled, Jsonb(journey),
            )).fetchone()

            if obs is None:
                continue
            train_obs_id = obs[0]

            # Classification par branche
            stop_refs = {c["StopPointRef"]["value"] for c in calls}
            for branch_code in classify_branches(stop_refs):
                conn.execute("""
                    INSERT INTO train_observation_branches (train_observation_id, branch_code)
                    VALUES (%s, %s) ON CONFLICT DO NOTHING
                """, (train_obs_id, branch_code))

            # Arrêts
            for call in calls:
                aimed_arr = parse_dt(call.get("AimedArrivalTime"))
                exp_arr   = parse_dt(call.get("ExpectedArrivalTime"))
                aimed_dep = parse_dt(call.get("AimedDepartureTime"))
                exp_dep   = parse_dt(call.get("ExpectedDepartureTime"))
                arr_status = call.get("ArrivalStatus", "")
                dep_status = call.get("DepartureStatus", "")

                conn.execute("""
                    INSERT INTO stop_observations (
                        train_observation_id, station_ref, station_name, stop_order,
                        aimed_arrival, aimed_departure,
                        expected_arrival, expected_departure,
                        arrival_delay, departure_delay,
                        arrival_status, departure_status,
                        cancelled_stop
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (
                    train_obs_id,
                    call["StopPointRef"]["value"],
                    call["StopPointName"][0]["value"] if call.get("StopPointName") else None,
                    call.get("Order"),
                    aimed_arr, aimed_dep,
                    exp_arr, exp_dep,
                    delay_seconds(aimed_arr, exp_arr),
                    delay_seconds(aimed_dep, exp_dep),
                    arr_status or None,
                    dep_status or None,
                    arr_status == "CANCELLED" or dep_status == "CANCELLED",
                ))

        conn.commit()

    logging.info("Collecte terminée : %s trajets RER D", len(journeys))
    return len(journeys)


def run():
    started_at = datetime.now(timezone.utc)
    journeys_collected = None
    error_message = None
    error_tb = None
    status = "error"

    try:
        journeys_collected = collect()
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
                    journeys_collected, error_message, error_traceback
                ) VALUES (%s, %s, %s, %s, %s, %s)
            """, (
                started_at,
                datetime.now(timezone.utc),
                status,
                journeys_collected,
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
                    "DB non disponible, nouvelle tentative dans %ss : %s", delay, e,
                )
                time.sleep(delay)
            else:
                raise


if __name__ == "__main__":
    wait_for_db()
    logging.info("Tables initialisées, collecte toutes les %ss", COLLECT_INTERVAL)
    while True:
        run()
        time.sleep(COLLECT_INTERVAL)
