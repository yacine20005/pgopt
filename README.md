# pgopt — PostgreSQL Execution Plan Analyzer & Deterministic SQL Optimizer

`pgopt` is a deterministic PostgreSQL query analysis and optimization toolkit built in Python. It combines live `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` inspection, SQL AST rewriting via `sqlglot`, PostgreSQL system catalog awareness (`pg_stats`, `pg_indexes`, `pg_constraint`), hypothetical index validation via `HypoPG`, and automated Before/After benchmarking with semantic result-set equivalence verification.

![pgopt TUI Execution Plan View](docs/media/tui_plan.png)

## Architecture

Every finding, rewrite, and index recommendation is deterministic and reproducible across PostgreSQL execution plans, AST transformations, catalog statistics, and HypoPG validation:

```text
SQL Query ──▶ sqlglot AST ──▶ Deterministic Rewrites (SARGability, HAVING pushdown, NOT IN -> NOT EXISTS)
    │
    ▼
EXPLAIN (ANALYZE, BUFFERS, JSON) inside READ ONLY + ROLLBACK transaction
    │
    ├──▶ Plan Parser (Pydantic v2: self time, Q-Error, buffer accounting)
    ├──▶ Plan Rules (Seq Scan, Disk Sort, Hash Spill, Nested Loop, Stale Stats)
    └──▶ Catalog Inspector (pg_stats MCV/n_distinct, pg_index, pg_constraint)
              │
              ▼
         Index Advisor (E-R-S / E-S-R, Partial, Covering INCLUDE, FK, GIN pg_trgm)
              │
              ▼
         HypoPG Virtual Validation ──▶ Before/After Benchmark + Equivalence Hash
```

## Features

- **Safe Execution Analysis**: Runs `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` inside `SET LOCAL TRANSACTION READ ONLY` with `statement_timeout` and unconditional `ROLLBACK`.
- **AST SQL Rewriting (`sqlglot`)**: Automatically rewrites `EXTRACT(YEAR FROM col)` to date ranges, isolates columns from linear arithmetic, pushes non-aggregated `HAVING` predicates into `WHERE`, converts `NOT IN`/`IN` subqueries to `NOT EXISTS`/`EXISTS`, and flags `SELECT *`, `UNION`, and deep `OFFSET`.
- **Catalog-Aware Index Advisor + `HypoPG`**: Synthesizes composite B-trees ordered by `n_distinct` (Equality → Range → Sort, plus Equality → Sort → Range for `ORDER BY ... LIMIT`), partial indexes for skewed MCV values (`<= 10%`), covering `INCLUDE` indexes for `Index-Only Scan`, foreign-key indexes, and `GIN pg_trgm` indexes. Validates candidates instantaneously with `HypoPG` (graceful fallback when unavailable).
- **Before/After Benchmark & Equivalence Check**: Runs warmup + $N$ timed iterations, verifies identical row counts and MD5 multiset hashes between original and optimized queries, cleans up temporary `pgopt_bench_*` indexes unconditionally, and generates Matplotlib charts.
- **Rich CLI & Interactive Textual TUI**: Scriptable commands (`seed`, `analyze`, `benchmark`, `audit-indexes`, `tui`) plus a keyboard-driven TUI (`Ctrl+R` analyze, `Ctrl+B` benchmark, `Ctrl+A` audit).

![pgopt TUI Before/After Benchmark](docs/media/tui_benchmark.png)

## Quickstart

### 1. Start PostgreSQL 16 + `HypoPG` + `pg_trgm`

```bash
docker compose up -d
```

The container listens on port `5433` by default (see `.env.example`, `PGOPT_DSN=postgresql://pgopt:pgopt@localhost:5433/pgopt`) to avoid colliding with any native PostgreSQL instance on `5432`. Copy `.env.example` to `.env` if needed, or target any external PostgreSQL database with `--dsn`.

### 2. Install `pgopt` in a Python 3.11+ Environment

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### 3. Seed the 3NF/BCNF Automotive Benchmark Dataset

For a quick ~1-minute smoke test (~62k rows), start with `--scale small`:

```bash
pgopt seed --scale small
```

To reproduce the full benchmark suite (~1.03M rows, default preset):

```bash
pgopt seed --scale medium
```

Available presets: `small` (~62k rows), `medium` (~1.03M rows, default), and `large` (~3.1M rows).

### 4. Analyze, Benchmark, Audit, or Open the TUI

```bash
# Interactive TUI
pgopt tui

# Analyze a built-in scenario or custom query
pgopt analyze --scenario S02
pgopt analyze "SELECT id, vin FROM vehicles WHERE mileage_km < 3000;" --format markdown

# Benchmark Before/After across all 12 scenarios and export charts
pgopt benchmark --all-scenarios --runs 5 --out-dir report/figures

# Audit redundant, zero-scan, and unindexed foreign-key indexes
pgopt audit-indexes
```

![pgopt CLI Analyze Output](docs/media/cli_analyze.png)

## Benchmark Results (`medium` Preset — 1,030,255 Rows)

Measured on PostgreSQL 16.16 (5 runs + 1 warmup per phase, 12/12 semantic equivalence checks `OK`):

| ID | Scenario | Before (ms) | After (ms) | Speedup | Buffers (B → A) | Cost Drop |
|---|---|---:|---:|---:|---:|---:|
| **S01** | Selective Seq Scan on `vehicles` | 8.56 | 0.21 | **40.58x** | 3,288 → 25 | 98.73% |
| **S02** | Composite Equality-Range-Sort + `LIMIT` | 9.14 | 0.04 | **222.98x** | 3,360 → 23 | 99.75% |
| **S03** | Partial covering index (`status = 'maintenance'`) | 6.87 | 0.02 | **404.00x** | 3,288 → 3 | 99.96% |
| **S04** | Covering `INCLUDE` (`Index-Only Scan`) | 4.38 | 0.04 | **104.21x** | 1,475 → 7 | 99.64% |
| **S05** | 3-table join (combined multi-index `HypoPG`) | 23.42 | 18.66 | **1.26x** | 11,783 → 60,574 | 50.17% |
| **S06** | `EXTRACT(YEAR)` → range rewrite + index | 3.11 | 0.03 | **107.31x** | 1,475 → 6 | 99.73% |
| **S07** | Arithmetic `price_eur * 1.2 > 84000` rewrite | 16.69 | 0.34 | **49.23x** | 3,288 → 27 | 98.13% |
| **S08** | Leading-wildcard `ILIKE '%brake%'` (`pg_trgm`) | 127.50 | 7.95 | **16.03x** | 8,337 → 6,415 | 45.34% |
| **S09** | `HAVING` → `WHERE` pushdown + partial covering | 13.72 | 1.32 | **10.39x** | 8,337 → 91 | 96.16% |
| **S10** | `NOT IN` → `NOT EXISTS` + indexes | 35.65 | 14.31 | **2.49x** | 4,763 → 809 | 44.86% |
| **S11** | Stale statistics (`ANALYZE` Q-Error fix) | 31.22 | 30.62 | **1.02x** | 209,815 → 209,815 | -22.52% |
| **S12** | Redundant & unused index audit cleanup | 0.17 | 0.13 | **1.24x** | 429 → 429 | 0.00% |

![Before vs After Latency Chart](report/figures/benchmark_latency.png)

## Development & Tests

```bash
ruff check src tests
pytest tests/unit tests/integration -v
```

## Academic Documentation

The [`docs/`](docs/architecture.md) and [`report/`](report/rapport.tex) directories contain the French academic deliverables for this Master 1 Databases project (architecture & BCNF modeling documentation, full LaTeX report, and Beamer defense deck).
