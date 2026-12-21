# YNAB Forecast Pipeline

A Python pipeline that pulls **18 completed months** of YNAB budget history in a single API call, compares actual spending against category goal targets, validates a 3-month forecasting model with rolling walk-forward backtesting and Monte Carlo simulation, and logs closed-month snapshots for ongoing auditing and auto-tuning.

> **Why this exists:** When you cover overspending in YNAB, YNAB resets `goal_overall_left` to `0`, hiding chronic under-targeting. Analyzing 18 completed months of actual `activity` reveals consistently under/over-targeted categories, recent 6-month drift, and expected spending over the next 3 months.

---

## Setup, Usage & Testing

Install dependencies:

```powershell
pip install -r requirements.txt
```

Store your YNAB personal access token in your OS credential store (Windows Credential Manager, macOS Keychain, or Linux SecretService) under service `"ynab"` and username `"api_token"`:

```powershell
python -m keyring set ynab api_token
```

Common commands (run from `ynab-forecast-pipeline/`):

```powershell
python ynab_budget_history.py                              # Run full pipeline
python ynab_budget_history.py --backfill-snapshots 2025-10 # Rebuild snapshots from YYYY-MM
python -m pytest --verbose                                 # Run all 18 unit tests
```

---

## Configuration Constants

Defined at the top of [ynab_budget_history.py](ynab_budget_history.py):

| Constant | Default | Purpose |
| --- | --- | --- |
| `MONTHS_TO_FETCH` | `18` | Completed historical months to fetch |
| `RECENT_MONTHS` | `6` | Window size for recent-spending average |
| `TUNING_RECENT_WEIGHTS` | `(0.0, 0.25, 0.5, 0.75, 1.0)` | Candidate weights tested by `tune_forecast_settings()` |
| `TUNING_CADENCE_OPTIONS` | `(False, True)` | Cadence-split options tested during tuning |
| `SPIKE_THRESHOLD` | `1.25` | Flags months where `budgeted > 1.25 * monthly_target` |
| `TARGET_BAND_PCT` | `10` | `±%` tolerance band on the Plotly target chart |
| `TARGET_BAND_COVERAGE` | `0.80` | Target `P10–P90` hit rate for snapshot auditing |
| `SIMULATION_RUNS` / `SIMULATION_SEED` | `2000` / `42` | Reproducible bootstrap Monte Carlo simulation settings |
| `EXCLUDED_CATEGORIES` | `[]` | Manual list of volatile/outlier category names to skip |
| `EXCLUDED_GROUPS` | `["Internal Master Category", "Credit Card Payments", "Savings Goals"]` | Groups excluded from spending analysis |

---

## How YNAB Data Is Handled

- **Single API call:** `PlansApi.get_plan_by_id("last-used")` fetches all months, categories, and groups in 1 request (YNAB limit: 200 req/hr).
- **Milliunits to dollars:** `milliunits_to_currency()` divides YNAB milliunits (`1000` = `$1.00`) by `1000.0` and rounds to 2 decimals.
- **Sign convention:** Spending is negative in YNAB. Flipping with `activity * -1` (rather than `abs()`) turns spending positive while preserving refunds/reimbursements as reductions.
- **Category groups:** `get_plan_by_id` leaves monthly `category_group_name` blank, so the script builds a `group_names` lookup dict from `plan.category_groups`.
- **Exclusions:** Skips `deleted`/`hidden` categories, `Internal Master Category` (income), `Credit Card Payments` (already counted at purchase time), `Savings Goals` (non-monthly buckets), and `EXCLUDED_CATEGORIES`.
- **Date format:** `"month"` keeps YNAB's `YYYY-MM-01` format for downstream SQL/BI parsing; snapshot keys use `YYYY-MM`.

---

## Pipeline Overview

Running `python ynab_budget_history.py` executes these steps in order (stopping early if `history_rows` is empty). With `--backfill-snapshots YYYY-MM`, steps 3–7 are skipped and `backfill_forecast_snapshots()` replays step 9 month by month before running steps 10–11.

| # | Function(s) | What It Does |
| --- | --- | --- |
| 1 | `export_budget_history()` | Reads token from `keyring`, filters completed months (`cutoff_month <= month < current_month`), cleans/converts amounts, and writes history. |
| 2 | `group_by_category()` | Groups flat monthly rows into a dict keyed by `(category_group, category_name)`. |
| 3 | `summarize_categories()` | Normalizes monthly (`1`) and annual (`13`, ÷12) goals via `get_monthly_target()`, computes 18m vs. 6m averages, `pct_vs_target`, `overfunded_months`, and `budgeted_spikes`. |
| 4 | `plot_category_summary()` | Builds an interactive horizontal Plotly bar chart sorted by `pct_vs_target` with a `±10%` target band and 18m vs. 6m hover tooltips. |
| 5 | `backtest_last_3_months()` | Splits each category into first 15m → last 3m via `compare_3m_projections()`, comparing `Long` (`0.0`), `6m` (`1.0`), and `Model` errors via `avg_category_misses()`. |
| 6 | `walk_forward_validate_3m()` | Repeats `compare_3m_projections()` across rolling `9m`, `12m`, and `15m` train windows (`range(9, MONTHS_TO_FETCH - 2, 3)`). |
| 7 | `forecast_next_3_months()` | Applies `project_monthly_spend()` to all 18 months for active categories and multiplies by 3 for `projected_next_3m`. |
| 8 | `monte_carlo_forecast()` | Runs `simulate_3m_spend()` (`2,000` bootstrap draws of 3 monthly spends per category) and computes `P10` / `P50` / `P90` and `upside_risk_3m` (`P90 - P50`). |
| 9 | `run_forecast_snapshot_step()` / `save_forecast_snapshot()` | Totals the latest closed month's spend (`get_latest_month_spend()`), audits prior snapshots, triggers tuning if needed, runs steps 7–8, and upserts one row keyed by `last_history_month`. |
| 10 | `audit_forecast_snapshots()` | Immediately scores each newly closed month against up to 3 prior snapshots covering it (`Model` vs. `P50 / 3.0`, bias, win rate) and scores matured 3-month windows against `projected_next_3m` and `[P10, P90]`. |
| 11 | `tune_forecast_settings()` | Scores all `(split_by_goal_cadence, recent_weight)` combinations over rolling 3m windows (≥12m history), ranked by `avg_total_miss` (tie-break: mean/median category miss). Triggers when `Model` loses to `P50` or `P10–P90` hit rate drops below `80%`. |

> **Why `total_summary["p90"] < sum(category p90_3m)`:** `simulate_3m_spend()` sums categories by matching run index `i` before sorting totals. In any simulated quarter, some categories spike while others stay quiet.

### Quick Self-Checks (No API Call Required)

```powershell
python -c "from ynab_budget_history import get_cutoff_month; print(get_cutoff_month(18))"
python -c "from ynab_budget_history import milliunits_to_currency; print(milliunits_to_currency(-45670))"
python -c "from ynab_budget_history import get_monthly_target; print(get_monthly_target(1200.0, 13), get_monthly_target(250.0, 1))"
python -c "from ynab_budget_history import project_monthly_spend; r = [{'activity': -100.0, 'goal_cadence': 13}]*6 + [{'activity': -200.0, 'goal_cadence': 13}]*6; print(project_monthly_spend(r, 0.0, True), project_monthly_spend(r, 1.0, False))"
python -c "from ynab_budget_history import simulate_3m_spend; g = {('A','Fixed'): [{'activity': -100.0}]*6, ('B','Spiky'): [{'activity': -100.0}]*5 + [{'activity': -500.0}]}; print(simulate_3m_spend(g, runs=500, seed=42))"
```

---

## Outputs (`outputs/`) & SQLite Migration Map

All outputs resolve relative to `__file__` into `ynab-forecast-pipeline/outputs/`. On branch `feat/sqlite-storage`, CSV outputs are migrating to a single built-in `sqlite3` database (`outputs/ynab_forecast.db`) with zero new dependencies.

| Current File | Target SQLite Table | Primary Key | Status / Notes |
| --- | --- | --- | --- |
| `ynab_budget_history_18m.csv` | `monthly_history` | `(month, category_group, category_name)` | Pending — upsert retains >18m locally |
| `ynab_forecast_snapshots.csv` | `forecast_snapshots` | `last_history_month` | **Reading from SQLite**; still dual-writing CSV backup until cleanup PR |
| *(SQLite only)* | `model_settings` | `updated_for_month` | **Active** — tracks `(split_by_goal_cadence, recent_weight)` change history (seeded on first run) |
| `ynab_forecast_3m.csv` | `category_forecasts` | `(last_history_month, category_group, category_name)` | Pending — archives per closed month instead of overwriting |
| `ynab_montecarlo_3m.csv` | `montecarlo_risks` | `(last_history_month, category_group, category_name)` | Pending — archives per closed month instead of overwriting |
| `ynab_category_summary_18m.csv` | *(Drop CSV write)* | — | Only feeds `plot_category_summary()`; return in memory |
| `ynab_backtest_3m.csv` | *(Drop / retire)* | — | Covered by `walk_forward_validate_3m()` and snapshot audits |
| `ynab_category_summary_18m.html` | *(Standalone chart)* | — | Interactive Plotly output; near-term deprecation candidate |

### Handling Schema Changes

`CREATE TABLE IF NOT EXISTS` only creates missing tables—it never changes columns on a table that already exists.

- With any schema change run `ALTER TABLE` directly in SQLite3 Editor's query window:

  ```sql
  ALTER TABLE <table_name> DROP COLUMN <column_name_1>;
  ALTER TABLE <table_name> DROP COLUMN <column_name_2>;
  ```

  Or adding a new column:

  ```sql
  ALTER TABLE <table_name> ADD COLUMN <column_name> <type>;
  ```

- Or run the same SQL from PowerShell with Python's built-in `sqlite3` (no extension needed):

  ```powershell
  python -c "import sqlite3; c=sqlite3.connect('outputs/ynab_forecast.db'); c.execute('ALTER TABLE <table_name> DROP COLUMN <column_name>'); c.commit(); c.close()"
  ```

---

## Sample Output (Synthetic Example)

From `test_synthetic_budget_pipeline_end_to_end` in [test_ynab_budget_history.py](test_ynab_budget_history.py):

```text
Backtest avg miss/category -> Long Avg: $59.11 | 6m Avg: $63.77 | Model: $60.06 (Median: $17.57)

Forecast total spend (next 3m) -> $9,408.18 ($3,136.06/mo)

Walk-forward 2026-02 to 2026-04 ( 9m train) -> Long: $54.08 | 6m: $32.79 | Model: $57.07 (Median: $42.48)

Walk-forward 2026-05 to 2026-07 (12m train) -> Long: $85.66 | 6m: $93.74 | Model: $80.44 (Median: $36.95)

Walk-forward 2026-08 to 2026-10 (15m train) -> Long: $59.11 | 6m: $63.77 | Model: $60.06 (Median: $17.57)

Walk-forward overall avg                    -> Long: $66.28 | 6m: $63.43 | Model: $65.86

Monte Carlo 3m spend (2000 runs) -> P10: $8,339.57 | P50: $9,092.80 | P90: $10,370.88

Forecast tuning (pending next closed snapshot):
  Current     (split=True , weight=0.0) -> Total miss: $160.20/mo | Actual - forecast: $+108.92/mo | Avg miss/category: $65.86
  Lowest miss (split=False, weight=0.0) -> Total miss: $135.44/mo | Actual - forecast: $+134.83/mo | Avg miss/category: $66.28 | Improvement: $+24.76/mo
```

---

## Baseline Log & Key Findings

| Run Date | Backtest Comparison | Forecast Comparison |
| --- | --- | --- |
| `2026-11-15` | `15m` / `Model` mean error **22% lower** than `6m` | Initial 3-month baseline |
| `2026-11-15` (hybrid) | `Model` mean error **~1.3% lower** than `15m` | **+0.5%** vs. initial baseline |
| `2026-11-17` (+ Monte Carlo) | Monte Carlo (2,000 runs): `P10` **-15%** / `P90` **+19%** relative to `P50` | **+2.1%** vs. Monte Carlo `P50` |

- **Data cleaning beat model complexity:** Filtering hidden/retired categories, outliers, income (`Internal Master Category`), and `Credit Card Payments` cut mean backtest error by **64%**.
- **Simple cadence-hybrid model won:** For budgets heavy in annual/irregular goals, long-term `15m Avg` reduced mean error by **22%** vs. `6m Avg` and outperformed `70/30` blends and same-3m-last-year. Pairing full history for annual/irregular categories with the 6-month average for monthly goals (`goal_cadence == 1`) outperformed pure `6m Avg` across every walk-forward season.
- **Two complementary signals:** Use the 18-month average for setting baseline goal targets, and watch the 6-month average in tooltips to spot steady upward drift.
- **2025-10 to 2026-11 backfill insight (14 snapshots, 11 matured quarters):** `P10–P90` hit `45%` (`5/11`) during 2026's spending shift (latest 2 quarters hit `2/2`). Closed-loop tuning converged on `(split=True, weight=0.5)` going into 2027, cutting 3-month error by **11%** vs. Monte Carlo `P50` (winning `9/11` quarters).

---

## Roadmap

### Active PR: `feat/sqlite-storage`

Replace overwriting CSVs with `outputs/ynab_forecast.db` to retain >18 months of history (preventing rare annual spikes from dropping off abruptly at month 19), archive per-category forecasts and Monte Carlo runs by `last_history_month`, and explain live audit misses.

- [x] Branch created; `DB_FILENAME`, `get_db_connection()` (resolving `OUTPUT_FOLDER` at call time so `monkeypatch` keeps tests isolated), `init_db()`, `write_db()`, `delete_db()`, and `get_snapshot_settings()` `0`/`1` boolean handling added.
- [x] Dual-writing `forecast_snapshots` into SQLite and clearing it in `backfill_forecast_snapshots()`.
- [x] Added `model_settings` table (`updated_for_month` PK) with `load_model_settings()` / `save_model_settings()`, removed top-level `RECENT_WEIGHT` / `SPLIT_BY_GOAL_CADENCE`, dropped those two redundant columns from `forecast_snapshots` (and `get_snapshot_settings()`), and verified both tables match (`14` rows each, `2025-10`–`2026-11`) via `--backfill-snapshots 2025-10` and `18` passing tests.
- [ ] Add `monthly_history`, `category_forecasts`, and `montecarlo_risks` tables to `init_db()` (optionally add `RETENTION_MONTHS = 36` or `None`).
- [ ] Update `export_budget_history()` to upsert into `monthly_history` and query back (`WHERE month >= cutoff_month`, converting `hidden` via `bool(...)`, and re-applying `EXCLUDED_CATEGORIES` / `EXCLUDED_GROUPS` / `hidden` filters so removed categories don't reappear).
- [ ] Pass `last_history_month` through `run_forecast_snapshot_step()` into `forecast_next_3_months()` and `monte_carlo_forecast()`; delete existing rows for that `last_history_month` before inserting so `$0` categories don't leave stale entries. Clear all 3 snapshot tables in `backfill_forecast_snapshots()`.
- [ ] Switch `load_forecast_snapshots()` / `save_forecast_snapshot()` to SQLite-only and stop writing legacy CSVs (`write_csv()` and `*_FILENAME` constants removed once unused).
- [ ] Add `get_top_audit_drivers(conn, forecast_month, actual_month, limit=5)` (full-outer-merge in Python, sorted by `abs(actual_spend - projected_monthly)`) and print the top 3–5 drivers in `audit_forecast_snapshots()` for the latest closed month (keeping `conn` optional for existing tests).
- [ ] Seed `outputs/ynab_forecast.db` via `python ynab_budget_history.py --backfill-snapshots 2025-10` (cleanest) or a one-off CSV import, then remove old CSVs from `outputs/`.
- [ ] Update `test_save_forecast_snapshot_creates_appends_and_upserts` to read SQLite and add tests for: 4-table `init_db`, >18m upsert retention without duplicates, same-month forecast/MC replacement, and `get_top_audit_drivers()`. Run `python -m pytest --verbose`, update this README, and open the PR.

### v2: Self-Improving Forecast & Risk Loop

- [x] **Monthly snapshot archive (v1.5):** One row per closed `last_history_month` (`≤ 12 rows/year`).
- [x] **Immediate & 3-month snapshot auditing:** Grades monthly actuals immediately against up to 3 prior snapshots and checks matured 3-month windows against `projected_next_3m` and `P10–P90` (`TARGET_BAND_COVERAGE = 0.80`).
- [x] **Closed-loop auto-tuning:** Carries `(split_by_goal_cadence, recent_weight)` per snapshot and switches automatically when triggered and total miss improves.
- [ ] **Historical Monte Carlo check:** Evaluate `simulate_3m_spend()` (`P10` / `P50` / `P90`) inside the `9m` / `12m` / `15m` walk-forward windows so calibration doesn't wait 3 months per snapshot.
- [ ] **Recency decay + >18m retention *(next after `feat/sqlite-storage`)*:** Triggered by the `45%` historical `P10–P90` coverage. Pass recency `weights=...` into `rng.choices(monthly_spends, weights=..., k=3)` inside `simulate_3m_spend()` paired with 24–36m local history so older spending regimes fade smoothly.

### v3: Optional Agent Layer (Deterministic Math + Orchestrator)

- **Callable entry point (`run_forecast_pipeline()`):** Return one structured dict (`forecast`, `monte_carlo`, `snapshot`, `audit`, `tuning`) for direct import, `--json` CLI, or MCP use without parsing console text. (Add `os.getenv("YNAB_API_TOKEN")` fallback only if running without OS `keyring`.)
- **Scheduled monthly briefing:** Run `run_forecast_pipeline()` on a schedule and turn the structured output into a plain-English summary via `GEMINI_API_KEY` (using zero-PII aggregates—no category names or dollar amounts).
- **Read-only MCP copilot:** Expose `outputs/ynab_forecast.db` and `simulate_3m_spend` / `tune_forecast_settings` / `summarize_categories` for *"why did the forecast change?"* and *"what-if?"* Q&A, keeping live YNAB goal edits human-approved.

### Deprecations & Minor Cleanup

- **Planned cleanup PR (after `feat/sqlite-storage`):** Retire `backtest_last_3_months()` (`BACKTEST_FILENAME`) and `walk_forward_validate_3m()`, keeping `compare_3m_projections()` and `avg_category_misses()` for `tune_forecast_settings()`.
- **Near-term deprecation:** `plot_category_summary()` (drops `plotly`, `TARGET_BAND_PCT`, and `CHART_FILENAME`).
- **Optional / conditional deprecations:** `summarize_categories()` + `get_monthly_target()` (if dropping v1 target reporting); `project_monthly_spend()` + `forecast_next_3_months()` (only if live audits show Monte Carlo `P50` consistently wins).
- **Minor cleanup (later):** Format `audit_forecast_snapshots()` currency with `,.2f` and `"Actual - forecast"` wording (matching `tune_forecast_settings()`); share the full/recent average helper between `project_monthly_spend()` and `summarize_categories()`; optionally fold `pytest.ini` into `pyproject.toml`.

---

## Math Study Checklist

Plain-English topics to review end-to-end later:

1. **Simple averages + cadence split (`RECENT_WEIGHT`, `SPLIT_BY_GOAL_CADENCE`):** Why monthly bills use 6m while annual/irregular categories use 18m.
2. **Multiple walk-forward windows (`9m` / `12m` / `15m`):** Avoiding overfitting to one lucky or unlucky quarter.
3. **Error metrics:** `avg_total_miss` (overall budget accuracy), `avg_category_miss` (catches canceling errors), `median_category_miss` (typical category, outlier-resistant), and `bias` (systematic over/under-forecasting).
4. **Monte Carlo (`simulate_3m_spend`, `P10 / P50 / P90`):** Why 2,000 random 3-month draws capture realistic ranges without assuming a bell curve.
5. **Audit vs. tuning trigger:** Why comparing the formula against `P50` decides when to re-tune.
