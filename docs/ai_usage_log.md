# Journal d'utilisation de l'IA et traçabilité de l'environnement (`pgopt`)

Ce document répond aux consignes obligatoires du sujet (*Projets en bases de données avancées*, Université Paris 8, UFR MITSIC — `Projet.pdf`, page 1) afin de préparer l'annexe du rapport final LaTeX.

---

## 1. Déclaration de l'outil d'IA utilisé
- **Assistant** : Antigravity (modèle Gemini, assistant agentique de développement).
- **Mode de travail** : co-conception interactive (décisions d'architecture validées par l'étudiant via interview structurée, puis implémentation incrémentale vérifiée phase par phase).

## 2. Identification des parties concernées
- **Phase 0 (Infrastructure & squelette)** : préparation du dépôt Git, configuration Docker (`PostgreSQL 16` + `hypopg`), `pyproject.toml`, squelette Python et tests smoke.
- **Phase 1 (Base automobile BCNF, générateur & scénarios)** : modélisation du schéma normalisé (`schema.sql`), générateur déterministe (`seed.py`), suite de 12 scénarios (`scenarios.py`), commande CLI `pgopt seed`, tests unitaires et d'intégration.
- **Phase 2 (Cœur `EXPLAIN` & Inspecteur de catalogue)** : modèles de domaine (`models.py`, refactorisés en Pydantic v2), exécution sécurisée `READ ONLY`/`ROLLBACK` (`db.py`), parseur `EXPLAIN JSON` (`plan/parser.py`), règles heuristiques d'analyse de plan (`plan/rules.py`) et inspecteur/auditeur du catalogue PostgreSQL (`catalog/inspector.py`).
- **Phase 3 (Analyseur AST `sqlglot`, `Index Advisor`, `HypoPG` & orchestrateur)** : extracteur AST (`sql_analysis/extractor.py`), réécritures déterministes (`sql_analysis/rewriter.py`), conseiller d'index (`catalog/index_advisor.py`), validation hypothétique `HypoPG` (`catalog/hypopg.py`) et orchestrateur unifié (`analyzer.py`).
- **Phase 4 (Moteur de benchmark Avant/Après & graphiques)** : runner reproductible (`benchmark/runner.py`) avec vérification d'équivalence sémantique par empreinte MD5 + nettoyage automatique des index temporaires, et génération de graphiques Matplotlib (`benchmark/charts.py`).
- **Phase 5 (CLI `Rich`, TUI `Textual` & documentation `README.md`)** : commandes CLI complètes (`analyze`, `benchmark`, `audit-indexes`, `tui`), interface interactive Textual (`tui/app.py`, `tui/styles.tcss`), captures/vidéo de démonstration et rédaction du `README.md`.

## 3. Nature de l'utilisation
- Audit structuré des supports de cours du semestre (`BDD/`) et analyse des exigences du sujet n°9.
- Proposition et comparaison d'options d'architecture (moteur déterministe `EXPLAIN JSON` + AST `sqlglot` + catalogue PostgreSQL + `HypoPG` ; CLI `Rich` + TUI `Textual` ; schéma automobile BCNF).
- Génération du squelette initial, du schéma BCNF, du générateur `generate_series` et des tests de vérification.
- Diagnostic d'un goulot d'étranglement lors du peuplement initial de `sales` (boucle imbriquée évitée via paramètre scalaire permettant un *Hash Join* : chargement `medium` de 1 030 255 lignes ramené à 6,10 s).
- Implémentation du parseur `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` (calcul du temps exclusif, *Q-Error* par boucle, agrégation correcte des buffers racine), de 7 règles diagnostiques (`SEQ_SCAN_LARGE_TABLE`, `CARDINALITY_MISESTIMATION`, `EXTERNAL_DISK_SORT`, etc.) et de l'audit d'index (`REDUNDANT_INDEX`, `UNUSED_INDEX`, `UNINDEXED_FOREIGN_KEY`).
- Correction du scénario S11 sur la table feuille `maintenance_records` : le `DELETE` de nettoyage sur la table parent `vehicles` déclenchait des scans séquentiels répétés sur les clés étrangères non indexées de `sales` et `maintenance_records` (illustration concrète de la règle `UNINDEXED_FOREIGN_KEY`).
- Refactoring du parseur `EXPLAIN JSON` avec Pydantic v2 (`PlanNode(BaseModel)`), réduisant `plan/parser.py` de 136 à 60 lignes.
- Conception de l'extracteur/réécrivain AST (`sqlglot`), du conseiller d'index (ordonnancement E-R-S / E-S-R, index partiels sur MCV rares à faible cardinalité `n_distinct <= 20`, index couvrants `INCLUDE`, FK/jointures, GIN `pg_trgm`) et de la validation instantanée via `HypoPG` avec repli propre.
- Revue qualité (`/ponytail-review`) sur le cœur Phases 0–3 : suppression du parseur manuel de tableaux `pg_stats` au profit de `::text::text[]`, remplacement du lexer SQL maison par `sqlglot.parse`, correction de faux positifs sur `optimized_sql` et les prédicats partiels.
- Implémentation du moteur de benchmark (`warmup` + 5 exécutions, médiane/p95, contrôle d'équivalence MD5) ; diagnostic et correction de deux cas réels détectés sur le benchmark `medium` (S05 : placement de la clé de jointure avant les colonnes de plage dans l'ordre E-R-S ; S12 : flush des stats PostgreSQL + protection des index actifs du plan avant suppression).

## 4. Principaux prompts et décisions validées
1. *Exploration & cadrage* : analyse du sujet n°9 dans `Projet.pdf` et des cours du semestre (SQL, Normalisation, Transactions, Distribuées/Embarquées, PL/SQL, JDBC, Floues) pour identifier les ponts théoriques à valoriser.
2. *Interview d'architecture* : choix validés par l'étudiant :
   - Outil 100 % Python (`pgopt`) : cœur pur découplé + CLI `Typer`/`Rich` + TUI `Textual`.
   - Moteur 100 % déterministe (sans appel LLM) combinant `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`, `sqlglot` et introspection du catalogue PostgreSQL.
   - Double validation : `HypoPG` (index hypothétiques en mode `analyze`) + benchmark réel Avant/Après avec vérification d'équivalence sémantique.
   - Jeu de données automobile normalisé en 3NF/BCNF (7 tables, ~1,03M lignes en preset `medium`).
3. *Exécution Phase 0* : initialisation du dépôt, de Docker Compose et de l'environnement Python 3.11.
4. *Exécution Phase 1* :
   - Convention linguistique demandée par l'étudiant : code, commentaires, docstrings, CLI et README en anglais ; livrables académiques (rapport LaTeX, Beamer, documentation d'architecture, journal IA) en français.
   - Démarrage autonome de Docker Desktop déjà présent sur le poste (`open -g -a Docker`) et choix du port hôte `5433` pour cohabiter sans conflit avec le serveur PostgreSQL 18 natif sur `5432`.
   - Migration vers un runtime Docker 100 % CLI (`colima 0.10.3` + `lima 2.3.0` via Homebrew) pour piloter PostgreSQL 16.16 (`hypopg 1.4.5`, `pg_trgm 1.6`, `pg_stat_statements 1.10`) sans lancer l'interface graphique Docker Desktop, puis validation du peuplement `medium` (1 030 255 lignes en 5,89 s).
5. *Exécution Phase 2* :
   - Encapsulation d'`EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)` sous `SET LOCAL TRANSACTION READ ONLY` + `statement_timeout` + `ROLLBACK` systématique.
   - Validation de l'ensemble de la Phase 2 via 18 tests (`pytest tests/unit tests/integration/test_phase2_live.py` : 18 passed en 0,73 s sur la base `medium`) et `ruff check`.
   - Simplification du parseur via Pydantic v2 (`3abbc4a`, 18 tests au vert en 1,48 s).
6. *Exécution Phase 3 & revue `/ponytail-review`* :
   - Validation de la chaîne complète `analyze_query` sur les scénarios S01 à S10 (base `medium`, 1 030 255 lignes) : réductions de coût `HypoPG` mesurées de `-38.26%` (S10) à `-99.96%` (S03), avec conservation des recommandations `GIN pg_trgm` (S08) et test du mode sans `HypoPG`.
   - Simplification `/ponytail` (`5e792c8`, 39 tests au vert en 1,47 s, -84 lignes net).
7. *Exécution Phase 4 (Benchmark complet `medium`)* :
   - Exécution réelle des 12 scénarios (`S01`–`S12`, 5 runs + 1 warmup) sur 1 030 255 lignes : équivalence sémantique `OK` sur 12/12, jusqu'à **471x** d'accélération (S03), **434x** (S02), **114x** (S06), **107x** (S04), **57x** (S07), **26x** (S01), **13x** (S08 `pg_trgm`), **9,9x** (S09), **2,6x** (S10), **1,27x** (S05), et zéro index temporaire résiduel.
   - Génération des figures dans `report/figures/` et validation de 47 tests (`pytest`) en 7,47 s.
8. *Exécution Phase 5 (CLI, TUI & médias de démonstration)* :
   - Implémentation des commandes `analyze`, `benchmark`, `audit-indexes` et `tui`, plus `PgOptApp` (Textual) avec éditeur SQL coloré, arbre de plan, recommandations, onglet Avant/Après et audit d'index.
   - Raffinement de `CARDINALITY_MISESTIMATION` pour ignorer les nœuds plafonnés (`Limit`, `Gather Merge`, `Sort`) après inspection visuelle des captures d'écran.
   - Refonte visuelle de l'interface TUI (*Obsidian Studio*) suite aux retours de l'étudiant : suppression du header générique, barre supérieure personnalisée (`PG 16 · HypoPG ON · :5433`), thème éditeur SQL dédié, boutons plats compacts, cartes KPI multi-vues, barres Unicode de points chauds, inspecteur dynamique de nœud (`Node Inspector`), comparaison graphique Avant/Après et captures/vidéo actualisées.
   - Passe de revue qualité (`/ponytail-review`) sur les phases 4–5 : correction du calcul de rang P95, support des commentaires `--` en fin de requête lors de l'empreinte MD5, échappement des identifiants PostgreSQL et du balisage Rich dans le TUI, verrou d'exécution concurrente des workers DB, gestion d'erreurs CLI propre et factorisation des graphiques/blocs SQL.
   - Polissage final TUI (*Pitch-Black OLED*, guide `textual-tui`) : thème natif `oled-black` (`#000000`), état réactif `busy` verrouillant les boutons pendant les opérations DB, raccourcis `F1`–`F4` par onglet, `Ctrl+L` pour charger la requête réécrite dans l'éditeur, sous-titre dynamique (`N lignes · scénario/custom`) et nouvelles captures/vidéo vérifiées.
   - Validation complète via tests CLI/TUI asynchrones, `ruff check` et génération des captures (`docs/media/`) et vidéo de démonstration.
9. *Exécution Phase 6 (Livrables académiques en français)* :
   - Rédaction de `docs/architecture.md` (architecture en couches Mermaid, MCD/MLD BCNF 7 tables, preuve de normalisation et ponts avec les cours de Master 1 BDD).
   - Rédaction et compilation locale via `tectonic` de `report/rapport.tex` (13 pages couvrant les 8 livrables exigés + annexe IA obligatoire) et `report/presentation.tex` (14 diapositives Beamer 16:9 orientées soutenance).
   - Contrôle visuel page par page des PDF générés (`report/rapport.pdf`, `report/presentation.pdf`) afin d'éliminer tout chevauchement ou débordement avant rendu final.

## 5. Références documentaires
- Boubaker Daachi, *Projets en bases de données avancées — Sujet n°9*, Université Paris 8, UFR MITSIC, Master 1 Informatique (2026/2027).
- Supports de cours Master 1 BDD (Université Paris 8) : *Le langage SQL*, *Normalisation (TD11 / TD Normalisation)*, *Cours & TP Transactions*, *Bases de données distribuées et embarquées*.
- Documentation officielle PostgreSQL 16 (`EXPLAIN`, *System Catalogs*: `pg_class`, `pg_indexes`, `pg_stats`, `pg_constraint`, `pg_stat_user_indexes`, `pg_trgm`, `pg_stat_statements`).
- Documentation `HypoPG` (Hypothetical Indexes for PostgreSQL) et `sqlglot` (SQL parser/transpiler).

## 6. Vérification et responsabilité
Chaque fichier, commande et résultat est vérifié localement (tests `pytest`, linter `ruff`, exécution PostgreSQL réelle) afin que l'étudiant maîtrise et puisse justifier l'intégralité du système lors de la démonstration et de la soutenance orale.

---

## Journal des installations locales (machine hôte)

> **Outils système installés (via Homebrew)** : `colima` (`0.10.3`) et sa dépendance `lima` (`2.3.0`) pour exécuter un démon Docker 100 % CLI sans interface graphique Docker Desktop (`colima start --vm-type vz --cpu 2 --memory 4`, port hôte `5433` pour éviter tout conflit avec PostgreSQL 18 natif sur `5432`).  
> **Dépendances Python** : toutes isolées dans l'environnement virtuel `/Users/yacine/Perso/S7/BDD/Projet/pgopt/.venv` (Python 3.11.18 via `/opt/homebrew/bin/python3.11`).

| Date | Composant / Paquet | Version | Emplacement |
|---|---|---|---|
| 2026-12-05 | `colima` (Homebrew) | `0.10.3` | `/opt/homebrew/Cellar/colima/0.10.3` |
| 2026-12-05 | `lima` (dépendance Homebrew) | `2.3.0` | `/opt/homebrew/Cellar/lima/2.3.0` |
| 2026-12-05 | `pip` | `26.3` | `.venv` |
| 2026-12-05 | `psycopg` / `psycopg-binary` | `3.3.9` | `.venv` |
| 2026-12-05 | `sqlglot` | `30.38.0` | `.venv` |
| 2026-12-05 | `typer` | `0.29.3` | `.venv` |
| 2026-12-05 | `rich` | `15.0.0` | `.venv` |
| 2026-12-05 | `textual` | `8.2.8` | `.venv` |
| 2026-12-05 | `matplotlib` | `3.11.2` | `.venv` |
| 2026-12-05 | `pytest` | `9.2.0` | `.venv` |
| 2026-12-05 | `ruff` | `0.17.6` | `.venv` |
| 2026-12-05 | `pgopt` (editable) | `0.1.0` | `.venv` -> `src/pgopt` |
