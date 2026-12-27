# **Architecture cible : observatoire de ponctualité du RER D**

Avec tes choix, je partirais sur une solution autonome, hébergée sur un petit VPS Linux, qui collecte les données de toute la ligne et reconstitue progressivement l'historique des circulations.

Je ferais néanmoins un choix technique important : **ne pas interroger chaque gare séparément**. Il vaut mieux récupérer un flux global de trains, puis filtrer les circulations du RER D. Cela réduit les appels API et facilite le suivi d'un train entre plusieurs gares.

## **1. Choix de la source de données**

Après vérification de la documentation actuelle, je privilégierais deux sources complémentaires.

| Source                   | Usage                                             | Fréquence               |
| ------------------------ | ------------------------------------------------- | ----------------------- |
| Train Nomade `sncf.json` | Collecte principale des trains et de leurs arrêts | Relevé toutes les 2 min |
| PRIM / IDFM              | Contrôle et comparaison des prévisions            | Selon quotas            |

L'API Train Nomade est particulièrement adaptée : elle fournit un flux global, sans clé API, avec les horaires, retards, passages constatés et suppressions. Elle indique aussi la date de collecte et la date d'expiration des données.

Lien : [Documentation complète de l'API Train Nomade](https://trainnomade.fr/api/).

PRIM est intéressante comme source indépendante, mais son endpoint global a un quota par défaut de 1 000 requêtes quotidiennes. L'actualisation est d'une minute.

Documentation : [API PRIM – prochains passages](https://prim.iledefrance-mobilites.fr/jeux-de-donnees/idfm-ivtr-requete_globale).

**Mon choix pour le premier prototype : Train Nomade uniquement.** On ajoutera PRIM si les tests montrent des trous dans les données.

Attention à une limite : Train Nomade reprend les données ouvertes SNCF et ne garantit pas que toutes les circulations du RER D soient présentes à chaque relevé. Il faudra mesurer cette couverture.

## **2. Architecture logicielle**

**API Train Nomade**

Flux global SNCF · JSON

**Collecteur Python**

Filtrage RER D · identification · historisation

**PostgreSQL**

Données brutes et normalisées

**Calculs**

Retards définitifs et indicateurs

**Metabase**

Tableaux de bord et statistiques historiques

Je choisirais PostgreSQL plutôt que SQLite dès le départ. Tu as probablement déjà des habitudes avec PostgreSQL, et les requêtes statistiques seront plus agréables à maintenir.

### **Composants**

| Composant       | Technologie          |
| --------------- | -------------------- |
| Collecteur      | Python 3.12+         |
| HTTP            | requests             |
| Base de données | PostgreSQL           |
| Planification   | systemd timer        |
| Visualisation   | Metabase             |
| Hébergement     | VPS Ubuntu ou Debian |

Pas besoin de Docker au départ, ni de Redis, ni de Kubernetes.

## **3. Le principe fondamental : distinguer train et circulation**

C'est probablement le point le plus important du modèle de données.

Un numéro de train seul n'est pas un identifiant suffisant : il peut être réutilisé à une autre date, et il faut éviter de fusionner deux circulations différentes.

Je propose de définir une circulation par :

`date + numéro + origine + destination + heure théorique de départ`

Dans le flux Train Nomade, le collecteur utilise directement la clé du dictionnaire `trains` comme `train_key`. Son format exact (numéro seul, préfixé par la date, etc.) doit être vérifié et documenté lors de la Phase 1 de validation avant d'être stabilisé.

Pour chaque circulation, on conserve plusieurs observations successives.

Exemple :

| Observation | Gare                     | Retard |
| ----------- | ------------------------ | ------ |
| 08:02       | Melun                    | 0 min  |
| 08:04       | Combs-la-Ville           | 2 min  |
| 08:06       | Lieusaint                | 3 min  |
| 08:09       | Brunoy                   | 4 min  |
| 08:13       | Yerres                   | 6 min  |
| 08:18       | Villeneuve-Saint-Georges | 8 min  |

Cela permet de mesurer à la fois le retard au départ et son évolution pendant le trajet.

## **4. Préparer la base PostgreSQL**

Je te propose trois tables de collecte.

- `snapshots` : un enregistrement par interrogation de l'API.
- `train_observations` : une observation par train et par collecte.
- `stop_observations` : une observation par arrêt et par collecte.
- `collector_runs` : une ligne par exécution du collecteur, avec statut et message d'erreur.

Voici le SQL :

```sql
CREATE TABLE snapshots (
    id BIGSERIAL PRIMARY KEY,
    collected_at TIMESTAMPTZ NOT NULL,
    data_timestamp TIMESTAMPTZ,
    expires_at TIMESTAMPTZ,
    service_date DATE,
    train_count INTEGER,
    source TEXT
);

CREATE TABLE train_observations (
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

CREATE INDEX idx_train_service
ON train_observations(service_date, train_key);

CREATE INDEX idx_train_origin
ON train_observations(origin_uic);

CREATE TABLE stop_observations (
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

CREATE INDEX idx_stop_station
ON stop_observations(station_uic);

CREATE INDEX idx_stop_observation
ON stop_observations(train_observation_id);

CREATE TABLE collector_runs (
    id BIGSERIAL PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    status TEXT NOT NULL,
    trains_matched INTEGER,
    trains_total INTEGER,
    error_message TEXT,
    error_traceback TEXT
);
```

**Conventions d'unités :**

- `current_delay`, `arrival_delay`, `departure_delay` : exprimés en **secondes**.
- `arrival_seconds`, `departure_seconds` : nombre de secondes écoulées depuis **minuit du jour de service** (`service_date`).

Les observations successives sont conservées telles quelles : il ne faut surtout pas faire un `UPDATE` qui écrase les anciennes valeurs. C'est l'évolution dans le temps qui nous intéresse.

## **5. Premier collecteur Python**

Le programme suivant est un premier collecteur fonctionnel, conçu pour être lancé périodiquement.

Il :

- Télécharge le flux global.
- Vérifie que les données ne sont pas périmées.
- Identifie les trains passant par les gares du RER D.
- Enregistre les retards et les annulations.
- Conserve les informations de chaque arrêt.
- Enregistre les données successives sans écrasement.

### **Configuration**

Je te propose cette organisation :

```plaintext
rer-d-observatoire/
├── collector.py
├── requirements.txt
├── .env
└── sql/
    └── schema.sql
```

Fichier `requirements.txt` :

```plaintext
requests>=2.32
psycopg[binary]>=3.2
```

Fichier `.env` (chargé par systemd, pas directement par Python) :

```bash
DATABASE_URL=postgresql://rer:motdepasse@localhost/rerd
RER_D_UICS=CODE1,CODE2,CODE3
```

Les codes sont les UIC des gares desservies par le RER D.

Il faudra construire cette liste à partir du référentiel des arrêts et du GTFS, puis faire la correspondance avec les codes UIC utilisés par le flux SNCF. Le jeu de données [GTFS Transilien](https://transport.data.gouv.fr/resources/67595?issue_type=UnusedStop\&locale=en\&utm_source=chatgpt.com) est une bonne base : il comprend les lignes, les arrêts et les parcours du RER. Le jeu [Arrêts et lignes associées d'IDFM](https://data.iledefrance.fr/explore/dataset/arrets-lignes/?utm_source=chatgpt.com) peut également aider.

**Important :** je ne mets volontairement pas de fausse liste UIC dans le programme. Une liste incomplète donnerait des statistiques biaisées.

### Mapping des champs de l'API Train Nomade

**Objet racine du JSON :**

| Champ JSON     | Signification                              | Type Python          |
| -------------- | ------------------------------------------ | -------------------- |
| `collecte_le`  | Horodatage de modification du fichier      | `str` (ISO 8601)     |
| `verifie_le`   | Horodatage du dernier contrôle réussi      | `str` (ISO 8601)     |
| `perime_apres` | Expiration des données temps réel          | `str` (ISO 8601)     |
| `donnee_du`    | Horodatage de la donnée source             | `str` (ISO 8601)     |
| `jour`         | Date de service principale                 | `str` (ISO date)     |
| `source`       | Origine de la donnée                       | `str`                |
| `trains`       | Dictionnaire des trains (clé = `train_key`) | `dict`              |

**Objet train (valeur du dictionnaire `trains`) :**

| Champ JSON | Signification                             | Type Python | Colonne BDD        |
| ---------- | ----------------------------------------- | ----------- | ------------------ |
| `j`        | Date de service du train                  | `str`       | `service_date`     |
| `p`        | Catégorie (`suburbanRailway`, `local`…)   | `str`       | `category`         |
| `o`        | UIC de la gare d'origine                  | `str`       | `origin_uic`       |
| `on`       | Nom de la gare d'origine                  | `str`       | `origin_name`      |
| `de`       | UIC de la gare de destination             | `str`       | `destination_uic`  |
| `dn`       | Nom de la gare de destination             | `str`       | `destination_name` |
| `r`        | Retard courant en secondes                | `int`       | `current_delay`    |
| `an`       | Annulé (0/1)                              | `int`       | `cancelled`        |
| `nm`       | Pas de données temps réel (0/1)           | `int`       | `no_realtime`      |
| `ar`       | Liste des arrêts                          | `list`      | —                  |

**Objet arrêt (éléments de `ar`) :**

| Champ JSON | Signification                               | Type Python | Colonne BDD          |
| ---------- | ------------------------------------------- | ----------- | -------------------- |
| `s`        | UIC de la gare                              | `str`       | `station_uic`        |
| `a`        | Heure d'arrivée théorique (s depuis minuit) | `int`       | `arrival_seconds`    |
| `d`        | Heure de départ théorique (s depuis minuit) | `int`       | `departure_seconds`  |
| `ra`       | Retard à l'arrivée (secondes)               | `int`       | `arrival_delay`      |
| `rd`       | Retard au départ (secondes)                 | `int`       | `departure_delay`    |
| `p`        | Passage confirmé (0/1)                      | `int`       | `passed`             |
| `x`        | Arrêt supprimé (0/1)                        | `int`       | `cancelled_stop`     |

### `collector.py`

```python

import os
import logging
from datetime import datetime, date, timezone
from typing import Any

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

# Deux arrêts RER D minimum pour éviter les faux positifs
MIN_RER_STOPS = 2

if not RER_D_UICS:
    raise RuntimeError("RER_D_UICS est vide")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)


def parse_datetime(value):
    if not value:
        return None
    return datetime.fromisoformat(value)


def as_int(value):
    if value is None:
        return None
    return int(value)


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
    """)
    conn.commit()


def fetch_data():
    response = requests.get(
        API_URL,
        headers={"User-Agent": "RER-D-Observatoire/0.1"},
        timeout=30
    )
    response.raise_for_status()
    return response.json()


def collect():
    data = fetch_data()

    collected_at = parse_datetime(
        data.get("verifie_le") or data.get("collecte_le")
    )

    expires_at = parse_datetime(
        data.get("perime_apres")
    )

    if collected_at is None:
        raise ValueError("collecte_le absent")

    now = datetime.now(timezone.utc)

    if expires_at and now > expires_at:
        raise RuntimeError("Flux temps réel périmé")

    service_date = date.fromisoformat(data["jour"])

    trains = data.get("trains", {})

    with psycopg.connect(DATABASE_URL) as conn:
        create_tables(conn)

        snapshot = conn.execute("""
            INSERT INTO snapshots (
                collected_at,
                data_timestamp,
                expires_at,
                service_date,
                train_count,
                source
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (
            collected_at,
            parse_datetime(data.get("donnee_du")),
            expires_at,
            service_date,
            len(trains),
            data.get("source")
        )).fetchone()

        snapshot_id = snapshot[0]

        matched = 0

        for train_key, train in trains.items():

            if train.get("p") not in (
                "suburbanRailway", "local"
            ):
                continue

            stops = train.get("ar", [])

            # Identification des gares RER D
            matching_stops = [
                stop for stop in stops
                if str(stop.get("s", "")) in RER_D_UICS
            ]

            if len(matching_stops) < MIN_RER_STOPS:
                continue

            matched += 1

            # Jour de service, potentiellement différent
            # du jour du relevé après minuit
            train_date = date.fromisoformat(
                train.get("j", data["jour"])
            )

            obs = conn.execute("""
                INSERT INTO train_observations (
                    snapshot_id,
                    train_key,
                    service_date,
                    category,
                    origin_uic,
                    origin_name,
                    destination_uic,
                    destination_name,
                    current_delay,
                    cancelled,
                    no_realtime,
                    raw
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s
                )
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
                Jsonb(train)
            )).fetchone()

            train_obs_id = obs[0]

            for stop in stops:
                if str(stop.get("s", "")) not in RER_D_UICS:
                    continue

                conn.execute("""
                    INSERT INTO stop_observations (
                        train_observation_id,
                        station_uic,
                        arrival_seconds,
                        departure_seconds,
                        arrival_delay,
                        departure_delay,
                        passed,
                        cancelled_stop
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
                    bool(stop.get("x", 0))
                ))

        conn.commit()

    logging.info(
        "Collecte terminée : %s trains RER D sur %s trains",
        matched,
        len(trains)
    )


if __name__ == "__main__":
    try:
        collect()
    except Exception:
        logging.exception("Erreur de collecte")
        raise

```

Ce code constitue le premier étage de collecte, pas encore le calcul définitif des statistiques. Il faudra notamment enrichir la base avec le référentiel théorique GTFS pour connaître le nombre total de trains qui auraient dû circuler.


## **6. Installation sur le VPS**

Je partirais sur Debian 13 ou Ubuntu Server, avec 2 Go de RAM et 1 vCPU pour commencer.

Installation :

```bash
sudo apt update
sudo apt install -y \
    python3 python3-venv \
    postgresql postgresql-contrib

sudo mkdir -p /opt/rer-d-observatoire
sudo chown $USER:$USER /opt/rer-d-observatoire

cd /opt/rer-d-observatoire

python3 -m venv .venv

source .venv/bin/activate

pip install requests "psycopg[binary]>=3.2"
```

Création de la base :

```bash
sudo -u postgres psql
```

```sql
CREATE USER rer WITH PASSWORD 'motdepasse';
CREATE DATABASE rerd OWNER rer;
\q
```

Déposer ensuite le collecteur et le fichier de configuration dans `/opt/rer-d-observatoire`.

### **Automatisation avec systemd**

Je préfère un timer systemd à une boucle Python infinie : si le programme plante, le prochain lancement repart normalement.

Fichier `/etc/systemd/system/rer-collector.service` :

```ini
[Unit]
Description=Collecteur statistiques RER D
After=network-online.target postgresql.service
Wants=network-online.target

[Service]
Type=oneshot
User=rer
WorkingDirectory=/opt/rer-d-observatoire
EnvironmentFile=/opt/rer-d-observatoire/.env
ExecStart=/opt/rer-d-observatoire/.venv/bin/python collector.py
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

Fichier `/etc/systemd/system/rer-collector.timer` :

```ini
[Unit]
Description=Collecte RER D toutes les 2 minutes

[Timer]
OnBootSec=30s
OnUnitActiveSec=120s
AccuracySec=5s
Persistent=true

[Install]
WantedBy=timers.target
```

Activation :

```bash
sudo systemctl daemon-reload

sudo systemctl enable --now rer-collector.timer
```

Consulter les logs :

```bash
journalctl -u rer-collector.service -f
```

Tu auras ainsi un collecteur indépendant de ton navigateur et de ton poste de travail.

### **Surveiller le collecteur**

Chaque exécution du collecteur inscrit une ligne dans `collector_runs` avec son statut (`success` ou `error`) et, en cas d'erreur, le message et la traceback complète. Cela remplace toute notification par e-mail : les erreurs sont consultables directement depuis Metabase.

Le collecteur encapsule son exécution pour garantir que la ligne est toujours écrite, même en cas d'exception :

```python
def run():
    started_at = datetime.now(timezone.utc)
    error_message = None
    error_traceback = None
    trains_matched = 0
    trains_total = 0
    try:
        trains_matched, trains_total = collect()
        status = "success"
    except Exception:
        import traceback
        status = "error"
        error_message = str(sys.exc_info()[1])
        error_traceback = traceback.format_exc()
        logging.exception("Erreur de collecte")
    finally:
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
                error_traceback,
            ))

if __name__ == "__main__":
    run()
```

Les logs systemd restent disponibles pour les erreurs survenant avant la connexion à la base :

```bash
journalctl -u rer-collector.service --since "1 hour ago" -p err
```

## **7. Le point essentiel : calculer les statistiques correctement**

Il faut distinguer deux notions :

- Le retard observé à un instant donné.
- Le retard définitif constaté à un arrêt.

Par exemple, si un train est annoncé avec 8 minutes de retard à Yerres, puis que son passage est confirmé avec 6 minutes, c'est bien 6 minutes qu'il faut retenir pour la ponctualité à Yerres.

Une table supplémentaire `train_results` consolide chaque circulation une fois terminée. Elle contient une ligne par couple (circulation, gare) et ne retient que l'observation définitive (après passage confirmé).

```sql
CREATE TABLE train_results (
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
    -- 'on_time' | 'delayed' | 'cancelled' | 'unknown'
    status TEXT NOT NULL DEFAULT 'unknown',
    -- Référence vers l'observation ayant servi au calcul (traçabilité)
    source_stop_observation_id BIGINT REFERENCES stop_observations(id),
    consolidated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (service_date, train_key, station_uic, branch_code)
);

CREATE INDEX idx_results_date_station
ON train_results(service_date, station_uic);

CREATE INDEX idx_results_branch
ON train_results(branch_code, service_date);
```

La table `branches` et la table de liaison `train_observation_branches` sont définies en §4.

### **Exemple de requête : retard à Yerres**

Une fois les UIC renseignés, tu peux commencer à exploiter les données :

```sql
SELECT
    s.station_uic,
    COUNT(*) AS nb_observations,
    ROUND(
        AVG(o.departure_delay) / 60.0,
        2
    ) AS retard_moyen_minutes
FROM stop_observations o
JOIN train_observations t
    ON t.id = o.train_observation_id
JOIN snapshots s
    ON s.id = t.snapshot_id
WHERE o.passed = TRUE
  AND o.station_uic = 'UIC_YERRES'
  AND t.cancelled = FALSE
GROUP BY o.station_uic;
```

Cette requête est un exemple d'exploitation, mais elle compte encore plusieurs observations du même train. Pour calculer une vraie ponctualité, il faudra retenir une seule observation définitive par circulation et par gare.

### **Le problème des annulations**

C'est ici que le GTFS statique devient indispensable.

L'API Train Nomade fournit les annulations explicitement signalées (`an = 1`), mais ne constitue pas un inventaire exhaustif de tous les trains théoriquement prévus.

Pour calculer :

`Taux d'annulation = Trains annulés / Trains prévus × 100`

il faut disposer de la liste des trains prévus, y compris ceux qui n'apparaissent jamais dans le flux temps réel.

Je récupérerais donc le GTFS Transilien et utiliserais :

- `routes.txt` pour identifier la ligne D.
- `trips.txt` pour identifier les circulations.
- `stop_times.txt` pour les horaires théoriques.
- `calendar.txt` et `calendar_dates.txt` pour les jours de circulation.

Le flux GTFS est mis à jour régulièrement et comprend les lignes RER.

Il faudra ensuite faire correspondre les circulations GTFS aux trains du flux temps réel, en utilisant plusieurs critères : numéro, horaires, origine, destination et succession des arrêts.

**Je ne considérerais pas une circulation absente du temps réel comme annulée.** Elle devra rester dans une catégorie « statut inconnu » tant que son sort n'est pas confirmé.

## **8. Tableau de bord Metabase**

Le tableau de bord est organisé autour des trois branches géographiques. Chaque chiffre de retard est traçable jusqu'à l'observation source.

**1. Vue générale**

- Ponctualité globale du RER D (toutes branches).
- Retard moyen et médian par branche, comparaison côte à côte.
- Nombre d'annulations.
- Évolution par semaine et par mois.

**2. Branche Corbeil** *(Paris Gare de Lyon ↔ Corbeil-Essonnes)*

- Retard moyen et médian par gare sur le tronçon.
- Distribution des retards par heure de la journée.
- Trains les plus retardés sur la période.
- Évolution mensuelle de la ponctualité.

**3. Branche Combs-la-Ville** *(Paris Gare de Lyon ↔ Combs-la-Ville-Lieusaint)*

- Mêmes indicateurs que la branche Corbeil.
- Comparaison avec la branche Corbeil (même section Paris GDL commune).

**4. Branche Nord** *(Gare du Nord ↔ Stade de France)*

- Mêmes indicateurs sur le segment nord.
- Part des trains classifiés Nord qui transitent aussi sur une branche sud.

**5. Traçabilité**

Permet de remonter des chiffres agrégés jusqu'aux données sources brutes :

- Tableau des `train_results` filtrable par branche, date, gare, seuil de retard.
- Drill-down vers les `stop_observations` de la circulation (`train_observation_id`).
- Drill-down vers le champ `raw` JSONB de `train_observations` (réponse API complète).
- Chaque ligne affiche `snapshot_id` + `collected_at` pour prouver l'horodatage de la collecte.

La colonne `source_stop_observation_id` dans `train_results` pointe directement vers l'observation ayant servi au calcul du retard définitif.

**6. Supervision du collecteur**

- Dernières exécutions : statut, heure, nombre de trains détectés.
- Taux d'erreur sur les 7 derniers jours.
- Tableau des erreurs récentes avec message et traceback.
- Alerte visuelle si aucune collecte réussie dans les 10 dernières minutes.

## **9. Budget prévisionnel**

| Poste              | Budget mensuel |
| ------------------ | -------------- |
| VPS 2 Go RAM       | 4 à 7 €        |
| PostgreSQL         | 0 €            |
| Python             | 0 €            |
| Metabase Community | 0 €            |
| API Train Nomade   | 0 €            |
| **Total**          | **4 à 7 €**    |

### **Estimation de la croissance des données**

| Grandeur                        | Valeur estimée             |
| ------------------------------- | -------------------------- |
| Collectes par jour              | 720 (toutes les 2 min)     |
| Trains RER D actifs en moyenne  | ~30 à tout instant         |
| Lignes `train_observations`/jour | ~21 600                   |
| Lignes `stop_observations`/jour  | ~320 000 (~15 arrêts/train)|
| Volume `train_observations`/mois | ~650 000 lignes, ~600 Mo  |
| Volume `stop_observations`/mois  | ~10 M lignes, ~1 Go       |
| **Croissance totale estimée**    | **~1,5 à 2 Go / mois**    |

La colonne `raw JSONB` dans `train_observations` représente la part la plus volumineuse. Prévoir une politique de rétention (purge ou archivage des snapshots de plus de 6 mois) dès que la base dépasse 10 Go.

Prévois au moins 30 Go d'espace disque pour la première année, plus une sauvegarde quotidienne PostgreSQL (`pg_dump`).

Pense également à respecter la licence ODbL des données SNCF et à citer les sources : SNCF pour les données et Train Nomade pour leur diffusion.



## **10. Mon ordre de développement recommandé**

Je ne développerais pas tout simultanément.

1. **Phase 1 – Validation du flux**

   Lancer le collecteur pendant 48 heures et vérifier les trains détectés, les codes UIC et les retards.
2. **Phase 2 – Référentiel GTFS**

   Importer les circulations théoriques et établir la correspondance avec les trains temps réel.
3. **Phase 3 – Consolidation**

   Calculer les retards définitifs et identifier les annulations.
4. **Phase 4 – Tableau de bord**

   Metabase et premières statistiques mensuelles.

**Mon conseil : ne commence pas par Metabase.** La difficulté principale n'est pas la visualisation, mais la qualité de l'identification des trains et la distinction entre annulation, absence de données et circulation normale.

### **La prochaine étape que je privilégierais**

Construire un deuxième petit programme Python : un importeur GTFS qui identifie automatiquement les parcours de la ligne D, extrait les gares desservies et construit la correspondance avec les codes UIC du flux temps réel.

C'est ce composant qui permettra de passer d'un simple observatoire des retards à un véritable outil de mesure de la ponctualité et des annulations du RER D.