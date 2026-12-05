| ID | Scenario | Before (ms) | After (ms) | Speedup | Buffers Before | Buffers After | Cost Drop | Equiv |
|---|---|---:|---:|---:|---:|---:|---:|:---:|
| S01 | Selective Seq Scan on vehicles | 5.76 | 0.22 | 25.71x | 3,288 | 25 | 98.7% | OK |
| S02 | Composite Equality-Range-Sort index | 9.11 | 0.02 | 433.57x | 3,360 | 23 | 99.8% | OK |
| S03 | Partial index on rare status value | 6.12 | 0.01 | 471.00x | 3,288 | 5 | 100.0% | OK |
| S04 | Covering INCLUDE index for Index-Only Scan | 4.48 | 0.04 | 106.69x | 1,475 | 7 | 99.6% | OK |
| S05 | Three-table join with unindexed foreign keys | 23.00 | 18.12 | 1.27x | 11,783 | 62,652 | 44.6% | OK |
| S06 | Non-SARGable EXTRACT(YEAR) predicate | 3.41 | 0.03 | 113.57x | 1,475 | 6 | 99.7% | OK |
| S07 | Non-SARGable arithmetic expression on column | 16.53 | 0.29 | 56.62x | 3,288 | 27 | 98.6% | OK |
| S08 | Leading-wildcard ILIKE search with pg_trgm | 125.51 | 9.63 | 13.04x | 8,337 | 6,415 | 46.5% | OK |
| S09 | Misplaced HAVING filter on grouping key | 14.11 | 1.43 | 9.85x | 8,337 | 93 | 95.9% | OK |
| S10 | NOT IN subquery rewrite to NOT EXISTS | 41.47 | 15.76 | 2.63x | 4,763 | 810 | 45.4% | OK |
| S11 | Stale planner statistics causing cardinality misestimation | 31.51 | 31.44 | 1.00x | 209,815 | 209,815 | -23.1% | OK |
| S12 | Redundant prefix and unused index audit | 0.15 | 0.13 | 1.15x | 429 | 429 | 0.0% | OK |
