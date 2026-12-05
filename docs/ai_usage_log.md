# Journal d'utilisation de l'IA et traçabilité de l'environnement (`pgopt`)

Ce document répond aux consignes obligatoires du sujet (*Projets en bases de données avancées*, Université Paris 8, UFR MITSIC — `Projet.pdf`, page 1) afin de préparer l'annexe du rapport final LaTeX.

---

## 1. Déclaration de l'outil d'IA utilisé
- **Assistant** : Antigravity (modèle Gemini, assistant agentique de développement).
- **Mode de travail** : co-conception interactive (décisions d'architecture validées par l'étudiant via interview structurée, puis implémentation incrémentale vérifiée phase par phase).

## 2. Identification des parties concernées
- **Phase 0 (Infrastructure & squelette)** : préparation du dépôt Git, configuration Docker (`PostgreSQL 16` + `hypopg`), `pyproject.toml`, squelette Python et tests smoke.

## 3. Nature de l'utilisation
- Audit structuré des supports de cours du semestre (`BDD/`) et analyse des exigences du sujet n°9.
- Proposition et comparaison d'options d'architecture (moteur déterministe `EXPLAIN JSON` + AST `sqlglot` + catalogue PostgreSQL + `HypoPG` ; CLI `Rich` + TUI `Textual` ; schéma automobile BCNF).
- Génération du squelette initial et écriture des tests de vérification.

## 4. Principaux prompts et décisions validées
1. *Exploration & cadrage* : analyse du sujet n°9 dans `Projet.pdf` et des cours du semestre (SQL, Normalisation, Transactions, Distribuées/Embarquées, PL/SQL, JDBC, Floues) pour identifier les ponts théoriques à valoriser.
2. *Interview d'architecture* : choix validés par l'étudiant :
   - Outil 100 % Python (`pgopt`) : cœur pur découplé + CLI `Typer`/`Rich` + TUI `Textual`.
   - Moteur 100 % déterministe (sans appel LLM) combinant `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`, `sqlglot` et introspection du catalogue PostgreSQL.
   - Double validation : `HypoPG` (index hypothétiques en mode `analyze`) + benchmark réel Avant/Après avec vérification d'équivalence sémantique.
   - Jeu de données automobile normalisé en 3NF/BCNF (7 tables, ~1,03M lignes en preset `medium`).
3. *Exécution Phase 0* : initialisation du dépôt, de Docker Compose et de l'environnement Python 3.11.

## 5. Références documentaires
- Boubaker Daachi, *Projets en bases de données avancées — Sujet n°9*, Université Paris 8, UFR MITSIC, Master 1 Informatique (2026/2027).
- Supports de cours Master 1 BDD (Université Paris 8) : *Le langage SQL*, *Normalisation (TD11 / TD Normalisation)*, *Cours & TP Transactions*, *Bases de données distribuées et embarquées*.
- Documentation officielle PostgreSQL 16 (`EXPLAIN`, *System Catalogs*: `pg_class`, `pg_indexes`, `pg_stats`, `pg_constraint`, `pg_stat_user_indexes`, `pg_trgm`, `pg_stat_statements`).
- Documentation `HypoPG` (Hypothetical Indexes for PostgreSQL) et `sqlglot` (SQL parser/transpiler).

## 6. Vérification et responsabilité
Chaque fichier, commande et résultat est vérifié localement (tests `pytest`, linter `ruff`, exécution PostgreSQL réelle) afin que l'étudiant maîtrise et puisse justifier l'intégralité du système lors de la démonstration et de la soutenance orale.

---

## Journal des installations locales (machine hôte)

> Aucun logiciel système global n'a été installé lors de la Phase 0.  
> Toutes les dépendances Python sont isolées dans l'environnement virtuel `/Users/yacine/Perso/S7/BDD/Projet/pgopt/.venv` (Python 3.11.18 via `/opt/homebrew/bin/python3.11`).

| Date | Composant / Paquet | Version | Emplacement |
|---|---|---|---|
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
