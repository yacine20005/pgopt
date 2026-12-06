| ID | Scenario | Before (ms) | After (ms) | Speedup | Buffers Before | Buffers After | Cost Drop | Equiv |
|---|---|---:|---:|---:|---:|---:|---:|:---:|
| S01 | Selective Seq Scan on vehicles | 8.56 | 0.21 | 40.58x | 3,288 | 25 | 98.7% | OK |
| S02 | Composite Equality-Range-Sort index | 9.14 | 0.04 | 222.98x | 3,360 | 23 | 99.8% | OK |
| S03 | Partial index on rare status value | 6.87 | 0.02 | 404.00x | 3,288 | 3 | 100.0% | OK |
| S04 | Covering INCLUDE index for Index-Only Scan | 4.38 | 0.04 | 104.21x | 1,475 | 7 | 99.6% | OK |
| S05 | Three-table join with unindexed foreign keys | 23.42 | 18.66 | 1.26x | 11,783 | 60,574 | 50.2% | OK |
| S06 | Non-SARGable EXTRACT(YEAR) predicate | 3.11 | 0.03 | 107.31x | 1,475 | 6 | 99.7% | OK |
| S07 | Non-SARGable arithmetic expression on column | 16.69 | 0.34 | 49.23x | 3,288 | 27 | 98.1% | OK |
| S08 | Leading-wildcard ILIKE search with pg_trgm | 127.50 | 7.95 | 16.03x | 8,337 | 6,415 | 45.3% | OK |
| S09 | Misplaced HAVING filter on grouping key | 13.72 | 1.32 | 10.39x | 8,337 | 91 | 96.2% | OK |
| S10 | NOT IN subquery rewrite to NOT EXISTS | 35.65 | 14.30 | 2.49x | 4,763 | 809 | 44.9% | OK |
| S11 | Stale planner statistics causing cardinality misestimation | 31.22 | 30.62 | 1.02x | 209,815 | 209,815 | -22.5% | OK |
| S12 | Redundant prefix and unused index audit | 0.17 | 0.13 | 1.24x | 429 | 429 | 0.0% | OK |
