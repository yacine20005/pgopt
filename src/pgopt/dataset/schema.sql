-- Normalized 3NF/BCNF Automotive Platform Schema for pgopt Benchmarks
-- Secondary indexes on foreign keys and filter columns are intentionally omitted
-- so the analyzer and benchmark runner can demonstrate baseline Seq Scans vs indexes.

DROP TABLE IF EXISTS
    maintenance_records,
    sales,
    vehicles,
    customers,
    dealerships,
    models,
    manufacturers
CASCADE;

CREATE TABLE manufacturers (
    id SERIAL PRIMARY KEY,
    name VARCHAR(60) NOT NULL UNIQUE,
    country VARCHAR(50) NOT NULL
);

CREATE TABLE models (
    id SERIAL PRIMARY KEY,
    manufacturer_id INTEGER NOT NULL REFERENCES manufacturers(id) ON DELETE RESTRICT,
    name VARCHAR(80) NOT NULL,
    segment VARCHAR(30) NOT NULL,
    fuel_type VARCHAR(20) NOT NULL CHECK (fuel_type IN ('petrol', 'diesel', 'hybrid', 'electric')),
    launch_year SMALLINT NOT NULL CHECK (launch_year BETWEEN 1980 AND 2030),
    CONSTRAINT uq_models_manufacturer_name UNIQUE (manufacturer_id, name)
);

CREATE TABLE dealerships (
    id SERIAL PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    city VARCHAR(60) NOT NULL,
    region VARCHAR(60) NOT NULL,
    postal_code VARCHAR(10) NOT NULL
);

CREATE TABLE customers (
    id SERIAL PRIMARY KEY,
    full_name VARCHAR(100) NOT NULL,
    email VARCHAR(120) NOT NULL UNIQUE,
    city VARCHAR(60) NOT NULL,
    customer_segment VARCHAR(20) NOT NULL CHECK (
        customer_segment IN ('individual', 'business', 'fleet', 'vip')
    ),
    created_at DATE NOT NULL
);

CREATE TABLE vehicles (
    id SERIAL PRIMARY KEY,
    vin VARCHAR(17) NOT NULL UNIQUE,
    model_id INTEGER NOT NULL REFERENCES models(id) ON DELETE RESTRICT,
    dealership_id INTEGER NOT NULL REFERENCES dealerships(id) ON DELETE RESTRICT,
    model_year SMALLINT NOT NULL CHECK (model_year BETWEEN 1995 AND 2026),
    mileage_km INTEGER NOT NULL CHECK (mileage_km >= 0),
    price_eur NUMERIC(10, 2) NOT NULL CHECK (price_eur > 0),
    status VARCHAR(20) NOT NULL CHECK (
        status IN ('sold', 'available', 'reserved', 'maintenance')
    ),
    listed_at TIMESTAMP NOT NULL,
    description TEXT NOT NULL
);

CREATE TABLE sales (
    id SERIAL PRIMARY KEY,
    vehicle_id INTEGER NOT NULL REFERENCES vehicles(id) ON DELETE RESTRICT,
    customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE RESTRICT,
    dealership_id INTEGER NOT NULL REFERENCES dealerships(id) ON DELETE RESTRICT,
    sale_date TIMESTAMP NOT NULL,
    final_price_eur NUMERIC(10, 2) NOT NULL CHECK (final_price_eur > 0),
    payment_method VARCHAR(20) NOT NULL CHECK (
        payment_method IN ('cash', 'loan', 'leasing', 'transfer')
    ),
    status VARCHAR(20) NOT NULL CHECK (
        status IN ('completed', 'pending', 'cancelled')
    )
);

CREATE TABLE maintenance_records (
    id SERIAL PRIMARY KEY,
    vehicle_id INTEGER NOT NULL REFERENCES vehicles(id) ON DELETE RESTRICT,
    service_date DATE NOT NULL,
    service_type VARCHAR(30) NOT NULL,
    cost_eur NUMERIC(8, 2) NOT NULL CHECK (cost_eur >= 0),
    mileage_at_service INTEGER NOT NULL CHECK (mileage_at_service >= 0),
    notes TEXT NOT NULL
);
