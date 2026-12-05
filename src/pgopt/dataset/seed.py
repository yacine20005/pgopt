"""Deterministic automotive dataset seeder for pgopt benchmarks."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pgopt.db import connect

ScalePreset = Literal["small", "medium", "large"]

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

PRESETS: dict[ScalePreset, dict[str, int]] = {
    "small": {
        "dealerships": 40,
        "customers": 5_000,
        "vehicles": 15_000,
        "sales": 12_000,
        "maintenance_records": 30_000,
    },
    "medium": {
        "dealerships": 80,
        "customers": 80_000,
        "vehicles": 200_000,
        "sales": 150_000,
        "maintenance_records": 600_000,
    },
    "large": {
        "dealerships": 120,
        "customers": 250_000,
        "vehicles": 600_000,
        "sales": 450_000,
        "maintenance_records": 1_800_000,
    },
}

MANUFACTURERS: list[tuple[str, str]] = [
    ("Renault", "France"),
    ("Peugeot", "France"),
    ("Citroen", "France"),
    ("DS Automobiles", "France"),
    ("Alpine", "France"),
    ("Volkswagen", "Germany"),
    ("BMW", "Germany"),
    ("Mercedes-Benz", "Germany"),
    ("Audi", "Germany"),
    ("Porsche", "Germany"),
    ("Opel", "Germany"),
    ("Toyota", "Japan"),
    ("Honda", "Japan"),
    ("Nissan", "Japan"),
    ("Mazda", "Japan"),
    ("Fiat", "Italy"),
    ("Alfa Romeo", "Italy"),
    ("Ford", "United States"),
    ("Tesla", "United States"),
    ("Hyundai", "South Korea"),
    ("Kia", "South Korea"),
    ("Volvo", "Sweden"),
    ("Skoda", "Czechia"),
    ("Seat", "Spain"),
    ("Dacia", "Romania"),
]

MODEL_PREFIXES = ("Urban", "Touring", "Grand", "Sport", "Eco", "Cross")
SEGMENTS = ("compact", "sedan", "suv", "coupe", "wagon", "van")

TABLE_ORDER = (
    "manufacturers",
    "models",
    "dealerships",
    "customers",
    "vehicles",
    "sales",
    "maintenance_records",
)


@dataclass(frozen=True, slots=True)
class SeedStats:
    """Summary of a completed database seed run."""

    scale: ScalePreset
    row_counts: dict[str, int]
    total_rows: int
    elapsed_seconds: float


def _build_models_rows() -> list[tuple[int, str, str, str, int]]:
    """Generate 150 deterministic vehicle models (6 per manufacturer)."""
    rows: list[tuple[int, str, str, str, int]] = []
    idx = 0
    for mfg_idx, (mfg_name, _) in enumerate(MANUFACTURERS, start=1):
        for slot in range(6):
            # Target fuel distribution across 150 models:
            # 10% electric (15), 20% hybrid (30), 30% diesel (45), 40% petrol (60)
            bucket = idx % 10
            if bucket == 0:
                fuel = "electric"
            elif bucket in (1, 2):
                fuel = "hybrid"
            elif bucket in (3, 4, 5):
                fuel = "diesel"
            else:
                fuel = "petrol"

            prefix = MODEL_PREFIXES[slot]
            short = mfg_name.split()[0]
            model_name = f"{prefix} {short} {slot + 1}"
            segment = SEGMENTS[(mfg_idx + slot) % len(SEGMENTS)]
            launch_year = 2010 + ((mfg_idx * 3 + slot * 2) % 16)
            rows.append((mfg_idx, model_name, segment, fuel, launch_year))
            idx += 1
    return rows


def seed_database(scale: ScalePreset = "medium", dsn: str | None = None) -> SeedStats:
    """Recreate the 3NF/BCNF automotive schema and populate deterministic benchmark data."""
    if scale not in PRESETS:
        raise ValueError(f"Unknown scale preset '{scale}'. Expected one of: {list(PRESETS)}.")

    preset = PRESETS[scale]
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    start = time.perf_counter()

    with connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(schema_sql)

            cur.executemany(
                "INSERT INTO manufacturers (name, country) VALUES (%s, %s)",
                MANUFACTURERS,
            )

            cur.executemany(
                """
                INSERT INTO models (manufacturer_id, name, segment, fuel_type, launch_year)
                VALUES (%s, %s, %s, %s, %s)
                """,
                _build_models_rows(),
            )

            cur.execute(
                """
                WITH cities(city, region, postal_prefix) AS (
                    VALUES
                        ('Paris', 'Ile-de-France', '75'),
                        ('Lyon', 'Auvergne-Rhone-Alpes', '69'),
                        ('Marseille', 'Provence-Alpes-Cote d Azur', '13'),
                        ('Toulouse', 'Occitanie', '31'),
                        ('Bordeaux', 'Nouvelle-Aquitaine', '33'),
                        ('Lille', 'Hauts-de-France', '59'),
                        ('Nantes', 'Pays de la Loire', '44'),
                        ('Rennes', 'Bretagne', '35'),
                        ('Strasbourg', 'Grand Est', '67'),
                        ('Nice', 'Provence-Alpes-Cote d Azur', '06')
                ),
                numbered_cities AS (
                    SELECT city, region, postal_prefix, row_number() OVER () AS rn
                    FROM cities
                )
                INSERT INTO dealerships (name, city, region, postal_code)
                SELECT
                    'AutoHub ' || nc.city || ' #' || g,
                    nc.city,
                    nc.region,
                    nc.postal_prefix || lpad(((g * 17) %% 900)::text, 3, '0')
                FROM generate_series(1, %s) AS g
                JOIN numbered_cities nc ON ((g - 1) %% 10) + 1 = nc.rn
                """,
                (preset["dealerships"],),
            )

            cur.execute(
                """
                INSERT INTO customers (full_name, email, city, customer_segment, created_at)
                SELECT
                    'Customer ' || g,
                    CASE
                        WHEN g %% 5 = 0 THEN 'Customer.' || g || '@AutoMail.Example'
                        ELSE 'customer.' || g || '@automail.example'
                    END,
                    (ARRAY[
                        'Paris', 'Lyon', 'Marseille', 'Toulouse', 'Bordeaux',
                        'Lille', 'Nantes', 'Rennes', 'Strasbourg', 'Nice'
                    ])[1 + (abs(hashtext('cust_city:' || g)) %% 10)],
                    CASE
                        WHEN abs(hashtext('cust_seg:' || g)) %% 100 < 65 THEN 'individual'
                        WHEN abs(hashtext('cust_seg:' || g)) %% 100 < 85 THEN 'business'
                        WHEN abs(hashtext('cust_seg:' || g)) %% 100 < 95 THEN 'fleet'
                        ELSE 'vip'
                    END,
                    DATE '2020-01-01' + (abs(hashtext('cust_date:' || g)) %% 2400)
                FROM generate_series(1, %s) AS g
                """,
                (preset["customers"],),
            )

            cur.execute(
                """
                INSERT INTO vehicles (
                    vin, model_id, dealership_id, model_year,
                    mileage_km, price_eur, status, listed_at, description
                )
                SELECT
                    'VIN' || lpad(g::text, 14, '0'),
                    1 + (abs(hashtext('veh_model:' || g)) %% 150),
                    1 + (abs(hashtext('veh_dealer:' || g)) %% %s),
                    (2012 + (abs(hashtext('veh_year:' || g)) %% 15))::smallint,
                    CASE
                        WHEN abs(hashtext('veh_mile_b:' || g)) %% 1000 < 15
                            THEN 500 + (abs(hashtext('veh_mile_v:' || g)) %% 2400)
                        ELSE 3000 + (abs(hashtext('veh_mile_v:' || g)) %% 237000)
                    END,
                    ROUND((
                        CASE
                            WHEN abs(hashtext('veh_price_b:' || g)) %% 1000 < 20
                                THEN 70500 + (abs(hashtext('veh_price_v:' || g)) %% 65000)
                            ELSE 6500 + (abs(hashtext('veh_price_v:' || g)) %% 58000)
                        END
                    )::numeric, 2),
                    CASE
                        WHEN abs(hashtext('veh_status:' || g)) %% 100 < 75 THEN 'sold'
                        WHEN abs(hashtext('veh_status:' || g)) %% 100 < 93 THEN 'available'
                        WHEN abs(hashtext('veh_status:' || g)) %% 100 < 98 THEN 'reserved'
                        ELSE 'maintenance'
                    END,
                    TIMESTAMP '2021-01-01 00:00:00'
                        + ((abs(hashtext('veh_list_d:' || g)) %% 2160) * INTERVAL '1 day')
                        + ((abs(hashtext('veh_list_s:' || g)) %% 86400) * INTERVAL '1 second'),
                    'Certified pre-owned inspection batch ' || (1 + (g %% 12))
                FROM generate_series(1, %s) AS g
                """,
                (preset["dealerships"], preset["vehicles"]),
            )

            cur.execute(
                "SELECT count(*) FROM vehicles WHERE status IN ('sold', 'reserved')"
            )
            count_row = cur.fetchone()
            sold_cnt = int(count_row[0]) if count_row else 0

            cur.execute(
                """
                WITH sold_pool AS (
                    SELECT
                        id,
                        price_eur,
                        row_number() OVER (ORDER BY id) AS rn
                    FROM vehicles
                    WHERE status IN ('sold', 'reserved')
                )
                INSERT INTO sales (
                    vehicle_id, customer_id, dealership_id, sale_date,
                    final_price_eur, payment_method, status
                )
                SELECT
                    sp.id,
                    1 + (abs(hashtext('sale_cust:' || g)) %% %s),
                    1 + (abs(hashtext('sale_dealer:' || g)) %% %s),
                    TIMESTAMP '2021-01-01 00:00:00'
                        + ((abs(hashtext('sale_d:' || g)) %% 2160) * INTERVAL '1 day')
                        + ((abs(hashtext('sale_s:' || g)) %% 86400) * INTERVAL '1 second'),
                    ROUND((sp.price_eur * (0.94 + ((abs(hashtext('sale_disc:' || g)) %% 11) / 100.0)))::numeric, 2),
                    (ARRAY['cash', 'loan', 'leasing', 'transfer'])[
                        1 + (abs(hashtext('sale_pay:' || g)) %% 4)
                    ],
                    CASE
                        WHEN abs(hashtext('sale_stat:' || g)) %% 100 < 88 THEN 'completed'
                        WHEN abs(hashtext('sale_stat:' || g)) %% 100 < 96 THEN 'pending'
                        ELSE 'cancelled'
                    END
                FROM generate_series(1, %s) AS g
                JOIN sold_pool sp ON ((g - 1) %% %s) + 1 = sp.rn
                """,
                (preset["customers"], preset["dealerships"], preset["sales"], sold_cnt),
            )

            cur.execute(
                """
                INSERT INTO maintenance_records (
                    vehicle_id, service_date, service_type,
                    cost_eur, mileage_at_service, notes
                )
                SELECT
                    1 + (abs(hashtext('maint_veh:' || g)) %% %s),
                    DATE '2021-01-01' + (abs(hashtext('maint_d:' || g)) %% 2160),
                    CASE
                        WHEN abs(hashtext('maint_type:' || g)) %% 100 < 3 THEN 'timing_belt'
                        WHEN abs(hashtext('maint_type:' || g)) %% 100 < 25 THEN 'oil_change'
                        WHEN abs(hashtext('maint_type:' || g)) %% 100 < 45 THEN 'inspection'
                        WHEN abs(hashtext('maint_type:' || g)) %% 100 < 62 THEN 'tires'
                        WHEN abs(hashtext('maint_type:' || g)) %% 100 < 77 THEN 'diagnostics'
                        WHEN abs(hashtext('maint_type:' || g)) %% 100 < 88 THEN 'battery'
                        WHEN abs(hashtext('maint_type:' || g)) %% 100 < 95 THEN 'suspension'
                        ELSE 'clutch'
                    END,
                    ROUND((60 + (abs(hashtext('maint_cost:' || g)) %% 1400))::numeric, 2),
                    1000 + (abs(hashtext('maint_mile:' || g)) %% 220000),
                    CASE
                        WHEN abs(hashtext('maint_note_b:' || g)) %% 1000 < 20 THEN
                            (ARRAY[
                                'Front brake pad and rotor replacement with caliper inspection',
                                'Rear brake fluid flush and wear sensor replacement',
                                'Emergency brake cable tension adjustment and road test'
                            ])[1 + (g %% 3)]
                        ELSE
                            (ARRAY[
                                'Scheduled engine oil and filter replacement',
                                'Annual safety and emissions control inspection',
                                'Four-wheel alignment and seasonal tire rotation',
                                'OBD-II electronic diagnostic scan and battery health check',
                                'Timing belt kit and water pump preventive service',
                                'Cabin air filter replacement and coolant circuit flush',
                                'Clutch hydraulic bleed and gearbox inspection'
                            ])[1 + (abs(hashtext('maint_note_v:' || g)) %% 7)]
                    END
                FROM generate_series(1, %s) AS g
                """,
                (preset["vehicles"], preset["maintenance_records"]),
            )
        conn.commit()

    # VACUUM ANALYZE must run outside any transaction block to refresh visibility maps and pg_stats
    with connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("VACUUM ANALYZE;")

    row_counts: dict[str, int] = {}
    with connect(dsn) as conn, conn.cursor() as cur:
        for table in TABLE_ORDER:
            cur.execute(f"SELECT count(*) FROM {table};")
            row = cur.fetchone()
            row_counts[table] = int(row[0]) if row else 0

    elapsed = time.perf_counter() - start
    return SeedStats(
        scale=scale,
        row_counts=row_counts,
        total_rows=sum(row_counts.values()),
        elapsed_seconds=elapsed,
    )
