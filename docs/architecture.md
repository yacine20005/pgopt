# Architecture logicielle et modélisation des données (`pgopt`)

Ce document présente la conception architecturale de **`pgopt`** (projet n°9 — *Optimisation automatique des requêtes SQL à partir de l'analyse des plans d'exécution*, Master 1 Informatique, Université Paris 8), le modèle conceptuel et logique de la base automobile normalisée en **3NF/BCNF**, ainsi que les passerelles explicites avec les enseignements du semestre.

---

## 1. Vue d'ensemble et philosophie déterministe

`pgopt` repose sur un **moteur 100 % déterministe** assurant une traçabilité complète de chaque diagnostic, réécriture SQL et recommandation d'index :
1. une mesure réelle extraite du planificateur PostgreSQL (`EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`) ;
2. une transformation syntaxique et sémantique sur l'arbre syntaxique abstrait (`sqlglot`) ;
3. les statistiques et contraintes du catalogue système PostgreSQL (`pg_stats`, `pg_class`, `pg_index`, `pg_constraint`, `pg_stat_user_indexes`) ;
4. une double validation empirique : estimation instantanée par index hypothétiques (**`HypoPG`**) puis exécution réelle Avant/Après avec vérification d'équivalence sémantique par empreinte **MD5**.

---

## 2. Architecture logicielle en couches

Le cœur métier (`pgopt.plan`, `pgopt.sql_analysis`, `pgopt.catalog`, `pgopt.benchmark`, `pgopt.analyzer`) est strictement découplé des interfaces de présentation (`pgopt.cli` et `pgopt.tui`).

```mermaid
flowchart TD
    U["Requête SQL utilisateur / Scénario S01-S12"] --> AST["Analyse & réécritures AST (sqlglot)"]
    AST --> RW["sql_analysis/rewriter.py<br/>SARGabilité, HAVING, NOT IN -> NOT EXISTS"]
    AST --> EX["sql_analysis/extractor.py<br/>Prédicats Eq/Range/Like, Jointures, ORDER/LIMIT"]

    U --> EXP["EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)<br/>Transaction READ ONLY + timeout + ROLLBACK"]
    EXP --> PARSE["plan/parser.py (Pydantic v2 PlanNode)<br/>Temps exclusif, Q-Error par boucle, Buffers"]
    PARSE --> RULES["plan/rules.py<br/>7 règles de diagnostic physique"]

    EXP --> CAT["catalog/inspector.py<br/>pg_stats (n_distinct, MCV), pg_index, pg_constraint"]
    EX --> ADV["catalog/index_advisor.py<br/>E-R-S / E-S-R, partiel, INCLUDE, FK, GIN pg_trgm"]
    CAT --> ADV

    RW --> HYP["catalog/hypopg.py<br/>Validation virtuelle HypoPG (repli propre si absent)"]
    ADV --> HYP

    HYP --> BENCH["benchmark/runner.py<br/>Warmup + N runs, médiane/P95, hash MD5, nettoyage finally"]
    RULES --> UI["CLI Typer/Rich (main.py) & TUI Textual OLED (tui/app.py)"]
    HYP --> UI
    BENCH --> UI
```

### Organisation modulaire (`src/pgopt/`)

| Module | Rôle principal | Choix technique clé |
|---|---|---|
| `models.py` | Modèles de domaine (`PlanNode`, `AnalysisReport`, `BenchmarkResult`, `Finding`) | `PlanNode` en Pydantic v2 (validation directe du JSON `EXPLAIN`) ; structures métier immuables (`dataclass(frozen=True, slots=True)`). |
| `db.py` | Connexions `psycopg3` et exécution sécurisée `EXPLAIN` | `SET LOCAL TRANSACTION READ ONLY`, `statement_timeout`, validation mono-requête par `sqlglot.parse`, `ROLLBACK` inconditionnel. |
| `plan/parser.py` & `rules.py` | Calcul des métriques nœud par nœud et diagnostic physique | Normalisation du temps horloge sous `Gather`/`Gather Merge` (`build_parallel_divisors`, `wall_exclusive_time_ms`, part bornée à `<= 100 %`), *Q-Error* par boucle, 7 règles (`SEQ_SCAN_LARGE_TABLE`, `HIGH_FILTER_DISCARD`, `CARDINALITY_MISESTIMATION`, `EXTERNAL_DISK_SORT`, `HASH_BATCH_SPILL`, `NESTED_LOOP_EXPLOSION`, `INDEX_HEAP_FETCH_HEAVY`). |
| `sql_analysis/extractor.py` & `rewriter.py` | Extraction structurelle et réécritures SARGables | Résolution des alias, arithmétique exacte via `Decimal`, vérification catalogue `attnotnull` (`not_null_columns`) et qualification de table externe pour `NOT IN` → `NOT EXISTS` (avec passage en conseil si la nullabilité n'est pas prouvée), 5 réécritures automatiques + 3 conseils. |
| `catalog/inspector.py` & `index_advisor.py` & `hypopg.py` | Introspection catalogue, synthèse d'index et validation virtuelle | Règles `E-R-S` / `E-S-R` (`LIMIT`), index partiels et partiels couvrants `INCLUDE` (`0 < n_distinct <= 20`, `freq <= 0.10`), couvrants de jointure, `GIN pg_trgm` (avec vérification `has_extension`), validation `HypoPG` pondérée par `hypopg_relation_size()` et passe combinée multi-tables, DDL `CONCURRENTLY`, audit (`INVALID_INDEX`, `REDUNDANT_INDEX`, `UNUSED_INDEX` excluant les tables partitionnées, `UNINDEXED_FOREIGN_KEY` avec contrôle `is_valid`, `indoption` et `opclass_oids`). |
| `benchmark/runner.py` & `charts.py` | Protocole Avant/Après reproductible et graphiques PNG | `warmup` + $N$ runs, rang P95 exact (`math.ceil`), hash MD5 multiset ou ordonné (`row_number`), nettoyage `DROP INDEX` garanti dans `finally`. |
| `dataset/schema.sql`, `seed.py`, `scenarios.py` | Base de test automobile 3NF/BCNF et 12 scénarios `S01`–`S12` | Générateur déterministe SQL `generate_series` + `hashtext()` (~6 s pour 1 030 255 lignes en preset `medium`). |
| `cli/main.py` & `tui/app.py` | Interfaces utilisateur scriptable et interactive | `Typer` + `Rich` pour CI/terminal ; `Textual` thème *Pitch-Black OLED* avec état réactif `busy`, raccourcis `F1`–`F4`, `Ctrl+L` et `Node Inspector`. |

---

## 3. Modèle Conceptuel et Logique des Données (MCD / MLD)

Le jeu de données retenu modélise une plateforme de gestion automobile (constructeurs, modèles, concessions, clients, parc de véhicules, ventes et historique d'entretien), en continuité directe avec le schéma `VEHICULE`/`VEHOCCAS` étudié en cours de SQL.

```mermaid
erDiagram
    MANUFACTURERS {
        serial id PK
        varchar name UK
        varchar country
    }
    MODELS {
        serial id PK
        int manufacturer_id FK
        varchar name
        varchar segment
        varchar fuel_type "CHECK petrol/diesel/hybrid/electric"
        smallint launch_year
    }
    DEALERSHIPS {
        serial id PK
        varchar name
        varchar city
        varchar region
        varchar postal_code
    }
    CUSTOMERS {
        serial id PK
        varchar full_name
        varchar email UK
        varchar city
        varchar customer_segment "CHECK individual/business/fleet/vip"
        date created_at
    }
    VEHICLES {
        serial id PK
        varchar vin UK
        int model_id FK
        int dealership_id FK
        smallint model_year
        int mileage_km
        numeric price_eur
        varchar status "CHECK sold/available/reserved/maintenance"
        timestamp listed_at
        text description
    }
    SALES {
        serial id PK
        int vehicle_id FK
        int customer_id FK
        int dealership_id FK
        timestamp sale_date
        numeric final_price_eur
        varchar payment_method
        varchar status "CHECK completed/pending/cancelled"
    }
    MAINTENANCE_RECORDS {
        serial id PK
        int vehicle_id FK
        date service_date
        varchar service_type
        numeric cost_eur
        int mileage_at_service
        text notes
    }

    MANUFACTURERS ||--o{ MODELS : "produit (RESTRICT)"
    MODELS ||--o{ VEHICLES : "typifie (RESTRICT)"
    DEALERSHIPS ||--o{ VEHICLES : "stocke (RESTRICT)"
    DEALERSHIPS ||--o{ SALES : "réalise (RESTRICT)"
    CUSTOMERS ||--o{ SALES : "achète (RESTRICT)"
    VEHICLES ||--o{ SALES : "est vendu (RESTRICT)"
    VEHICLES ||--o{ MAINTENANCE_RECORDS : "subit (RESTRICT)"
```

### Volumétrie et distributions asymétriques (`seed.py`)

| Table | `small` | `medium` (défaut) | `large` | Particularités statistiques |
|---|---:|---:|---:|---|
| `manufacturers` | 25 | 25 | 25 | Référentiel constructeurs |
| `models` | 150 | 150 | 150 | `uq_models_manufacturer_name (manufacturer_id, name)` |
| `dealerships` | 40 | 80 | 120 | 80 concessions régionales |
| `customers` | 5 000 | 80 000 | 250 000 | Segments déséquilibrés (`individual` majoritaire) |
| `vehicles` | 15 000 | 200 000 | 600 000 | `status`: ~75 % `sold`, ~18 % `available`, ~5 % `reserved`, ~2 % `maintenance` ; `mileage_km < 3000` (~1,5 %) ; `price_eur > 70000` (~2 %) |
| `sales` | 12 000 | 150 000 | 450 000 | Transactions liées aux véhicules vendus |
| `maintenance_records` | 30 000 | 600 000 | 1 800 000 | `notes` contient `'brake'` dans ~2 % des interventions (cible `pg_trgm`) |
| **Total** | **62 215** | **1 030 255** | **3 100 295** | Chargement `medium` déterministe en ~6 s + `VACUUM ANALYZE` |

> **Choix délibéré d'ingénierie de benchmark** : aucun index secondaire n'est créé à l'initialisation sur les clés étrangères (`vehicles.model_id`, `vehicles.dealership_id`, `sales.vehicle_id`, `sales.customer_id`, `sales.dealership_id`, `maintenance_records.vehicle_id`) ni sur les colonnes de filtrage. Cette absence constitue l'état de référence (*Before*) et permet d'illustrer la règle `UNINDEXED_FOREIGN_KEY`.

---

## 4. Justification formelle de la normalisation (1NF → BCNF)

Chaque relation du schéma respecte la **forme normale de Boyce-Codd (BCNF)** : pour toute dépendance fonctionnelle non triviale $X \rightarrow Y$ satisfaite par la relation, $X$ est une super-clé.

1. **1NF (atomicité des attributs & clé primaire)** : chaque colonne stocke une valeur scalaire atomique ; aucune colonne multivaluée ou groupe répétitif n'est présent et chaque table possède une clé artificielle `id` (`SERIAL PRIMARY KEY`).
2. **2NF (aucune dépendance partielle)** : toutes les clés primaires étant simples (mono-attribut `id`) et les clés candidates alternatives (`manufacturers.name`, `customers.email`, `vehicles.vin`) étant soit simples, soit composées uniquement des attributs d'identification (`models(manufacturer_id, name)` avec tous les autres attributs dépendant du modèle complet), aucune dépendance partielle ne peut exister.
3. **3NF et BCNF (absence de dépendances transitives et déterminants super-clés)** :
   - `manufacturers` : $id \rightarrow name, country$ et $name \rightarrow id, country$ ; $id$ et $name$ sont toutes deux clés candidates.
   - `models` : $id \rightarrow manufacturer\_id, name, segment, fuel\_type, launch\_year$ et $(manufacturer\_id, name) \rightarrow id, \dots$ ; aucun déterminant non-clé (le nom du constructeur n'est pas stocké dans `models`, évitant la transitivité $id \rightarrow manufacturer\_id \rightarrow country$).
   - `dealerships` : $id \rightarrow name, city, region, postal\_code$. En France/Europe, un code postal peut couvrir plusieurs communes ou arrondissements ; toutefois, en pratique métier, la dépendance transitive $city \rightarrow region$ est satisfaite dans les données. Maintenir `(city, region, postal_code)` dans `dealerships` (80 lignes) constitue une **dénormalisation pragmatique assumée** pour éviter une micro-table géographique supplémentaire, tout en isolant `dealership_id` hors de `vehicles` et `sales` afin de ne pas dupliquer ces attributs 200\,000 ou 150\,000 fois.
   - `customers` : $id \leftrightarrow email$ déterminent l'ensemble des attributs du client.
   - `vehicles` : $id \leftrightarrow vin$ déterminent `model_id`, `dealership_id`, `model_year`, `mileage_km`, `price_eur`, `status`, `listed_at`, `description`. Les caractéristiques fixes du modèle (`segment`, `fuel_type`) ne sont pas recopiées dans `vehicles` (suppression des anomalies de mise à jour).
   - `sales` : $id \rightarrow vehicle\_id, customer\_id, dealership\_id, sale\_date, final\_price\_eur, payment\_method, status$. `dealership_id` sur `sales` représente la concession ayant conclu la vente (événement historique, distinct de l'emplacement courant du véhicule en stock).
   - `maintenance_records` : $id \rightarrow vehicle\_id, service\_date, service\_type, cost\_eur, mileage\_at\_service, notes$. Aucun attribut dérivé ou redondant du véhicule n'est dupliqué.

---

## 5. Ponts explicites avec les cours de Master 1 BDD

| Enseignement du semestre | Concept théorique du cours | Matérialisation concrète dans `pgopt` |
|---|---|---|
| **Le langage SQL** | Schéma `VEHICULE`/`VEHOCCAS`, jointures, sous-requêtes corrélées vs `EXISTS`, différence `WHERE`/`HAVING` | Domaine automobile inspiré du cours ; détection et réécriture déterministe `HAVING` → `WHERE` (`S09`), `NOT IN` → `NOT EXISTS` (`S10`) et suppression des fonctions sur colonnes indexées (`S06`, `S07`). |
| **Normalisation (TD Normalisation)** | Dépendances fonctionnelles, décomposition sans perte en 3NF/BCNF | Schéma à 7 relations sans redondance ; conséquences physiques de la normalisation (jointures multi-tables dans `S05`, coût des clés étrangères non indexées lors des `DELETE` parents dans `S11`). |
| **Transactions & concurrence** | Propriétés ACID, mode `READ ONLY`, annulation (`ROLLBACK`), verrous DDL | Exécution d'`EXPLAIN (ANALYZE, BUFFERS)` encapsulée dans `SET LOCAL TRANSACTION READ ONLY` + `ROLLBACK` systématique ; génération systématique de `CREATE INDEX CONCURRENTLY` / `DROP INDEX CONCURRENTLY` pour éviter de bloquer les écritures en production. |
| **Bases distribuées & embarquées** | Fragmentation horizontale, partitionnement déclaratif PostgreSQL (`PARTITION BY LIST` / `RANGE`) | Identifié en analyse critique comme étape complémentaire à l'indexation B-tree lorsque le *working set* dépasse la mémoire : élagage de partitions (*partition pruning*) sur `sales(sale_date)` ou `vehicles(status)`. |
