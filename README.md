# YNAB Forecast Pipeline

A Python pipeline that pulls **18 completed months** of YNAB budget history in a single API call, forecasts 3-month category spending with Monte Carlo risk ranges, and logs closed-month snapshots into SQLite for ongoing auditing and closed-loop auto-tuning.

> **Why this exists:** When you cover overspending in YNAB, YNAB resets `goal_overall_left` to `0`, hiding chronic under-targeting. Analyzing 18 completed months of actual `activity` produces realistic 3-month spending projections per category, tracked and tuned over time in SQLite.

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
python ynab_budget_history.py                              # Run full pipeline (dry-run allocation preview)
python ynab_budget_history.py --apply                      # Apply allocation updates (blocked before 2027-01-01)
python ynab_budget_history.py --backfill-snapshots 2025-10 # Rebuild snapshots from YYYY-MM
python -m pytest --verbose                                 # Run all unit tests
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
| `MIN_TUNING_IMPROVEMENT_PCT` | `0.05` | Minimum relative `avg_total_miss` improvement (5%) required to switch model settings |
| `SIMULATION_RUNS` / `SIMULATION_SEED` | `10000` / `42` | Reproducible bootstrap Monte Carlo simulation settings |
| `LIVE_UPDATE_START_DATE` | `2027-01-01` | Earliest date live YNAB write calls are allowed by `can_apply_to_ynab()` |
| `INCOME_PAYEES` | `("Income",)` | Payee names counted toward the prior-year monthly income baseline |
| `EXCLUDED_CATEGORIES` | `[]` | Manual list of volatile/outlier category names to skip |
| `SPENDING_GOAL_CATEGORIES` | `["Shopping"]` | Categories opted into dynamic spending-goal tracking (seeded from YNAB's live `goal_target`) |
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

Running `python ynab_budget_history.py` executes these steps in order (stopping early if `history_rows` is empty). With `--backfill-snapshots YYYY-MM`, `backfill_forecast_snapshots()` replays step 5 month by month before running steps 6–7.

| # | Function(s) | What It Does |
| --- | --- | --- |
| 1 | `fetch_budget_data()` / `export_budget_history()` | Reads token from `keyring`, fetches the full plan in one call, returns `(history_rows, current_month_context)` (including `goal_cadence_frequency` and `goal_target_month`); `export_budget_history()` wraps it to return just `history_rows`. |
| 2 | `group_by_category()` | Groups flat monthly rows into a dict keyed by `(category_group, category_name)`. |
| 3 | `forecast_next_3_months()` | Applies `project_monthly_spend()` (using `is_monthly_goal()` to distinguish `1/1` from `1/6`) to all 18 months for active categories, multiplies by 3 for `projected_next_3m`, and returns totals plus per-category `categories` rows. |
| 4 | `monte_carlo_forecast()` | Runs `simulate_3m_spend()` (`10,000` bootstrap draws of 3 monthly spends per category) and computes `P10` / `P50` / `P90` totals. |
| 5 | `run_forecast_snapshot_step()` / `save_forecast_snapshot()` | Totals the latest closed month's spend (`get_latest_month_spend()`), audits prior snapshots, switches model settings if tuning beats baseline `avg_total_miss` by ≥ 5%, runs steps 3–4, and upserts one row keyed by `last_history_month` in SQLite. |
| 6 | `audit_forecast_snapshots()` | Immediately scores each newly closed month against up to 3 prior snapshots covering it (`Model` vs. `P50 / 3.0`, bias, win rate) and scores matured 3-month windows against `projected_next_3m` and `[P10, P90]`. |
| 7 | `tune_forecast_settings()` | Scores all `(split_by_goal_cadence, recent_weight)` combinations over rolling 3m windows (≥12m history) using `compare_3m_projections()` and `avg_category_misses()`, ranked by `avg_total_miss`. `run_forecast_snapshot_step()` switches settings when relative improvement reaches `MIN_TUNING_IMPROVEMENT_PCT` (`5%`). |
| 8 | `fetch_monthly_income_baseline()` / `monthly_goal_target()` / `update_spending_goal()` / `cap_forecasts_with_goals()` | On normal runs (skipped on `--backfill-snapshots`), compares prior-year monthly income against projected spend, seeds missing `SPENDING_GOAL_CATEGORIES` from YNAB's live `goal_target` (normalized to monthly), updates goals not yet updated for the latest closed month (`floor = $0`, `ceiling = projected_monthly`, `1m` window for `1/1`, `3m` for `1/6` & `13/1`), and exposes `cap_forecasts_with_goals()` for downstream allocation without mutating forecasts or snapshots. |
| 9 | `plan_monthly_allocation()` / `print_allocation_preview()` / `apply_monthly_allocation()` | Computes a 3-pass rolling 3-month allocation from goal-capped forecasts (Pass 1 trims Monthly `1/1` only down to `$0` balance; Pass 2a covers negative balances; Pass 2b tops up in display order and leaves surplus in *Ready to Assign*), prints the dry-run preview, and PATCHes YNAB only when `--apply` is passed on/after `LIVE_UPDATE_START_DATE`. |

> **Why `total_summary["p90"] < sum(category p90_3m)`:** `simulate_3m_spend()` sums categories by matching run index `i` before sorting totals. In any simulated quarter, some categories spike while others stay quiet.

### Quick Self-Checks (No API Call Required)

```powershell
python -c "from ynab_budget_history import get_cutoff_month; print(get_cutoff_month(18))"
python -c "from ynab_budget_history import milliunits_to_currency; print(milliunits_to_currency(-45670))"
python -c "from ynab_budget_history import project_monthly_spend; r = [{'activity': -100.0, 'goal_cadence': 13}]*6 + [{'activity': -200.0, 'goal_cadence': 13}]*6; print(project_monthly_spend(r, 0.0, True), project_monthly_spend(r, 1.0, False))"
python -c "from ynab_budget_history import simulate_3m_spend; g = {('A','Fixed'): [{'activity': -100.0}]*6, ('B','Spiky'): [{'activity': -100.0}]*5 + [{'activity': -500.0}]}; print(simulate_3m_spend(g, runs=500, seed=42))"
```

---

## SQLite Storage (`outputs/ynab_forecast.db`)

All persistent state lives in a single built-in `sqlite3` database (`outputs/ynab_forecast.db`) with zero extra dependencies. Legacy CSV and Plotly HTML exports have been retired.

| Table | Primary Key | Purpose |
| --- | --- | --- |
| `forecast_snapshots` | `last_history_month` | One closed-month summary row (`actual_monthly_spend`, 3-month forecast, and Monte Carlo `P10`/`P50`/`P90`/`mean`) for snapshot auditing |
| `model_settings` | `updated_for_month` | Tracks `(split_by_goal_cadence, recent_weight)` change history over time (seeded on first run) |
| `spending_goals` | `(category_group, category_name)` | Persisted dynamic spending goals (`current_goal`, `updated_for_month`) seeded from YNAB's live `goal_target` for opted-in categories |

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

Monte Carlo 3m spend (10000 runs) -> P10: $8,343.79 | P50: $9,154.72 | P90: $10,392.75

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

### Completed: SQLite Storage & Legacy Output Decommission

- [x] Migrated `forecast_snapshots` and `model_settings` to `outputs/ynab_forecast.db` with `get_db_connection()`, `init_db()`, `write_db()`, `delete_db()`, `load_model_settings()`, and `save_model_settings()`.
- [x] Retired `plotly`, `plot_category_summary()`, `summarize_categories()`, `get_monthly_target()`, `backtest_last_3_months()`, `walk_forward_validate_3m()`, `write_csv()`, and all legacy CSV/HTML exports.
- [x] Returned per-category 3-month projections (`categories`) from `forecast_next_3_months()` in memory for downstream allocation.

### Next: Cadence Audit & Annual Target Reset

Audit category spending patterns and automate the start-of-year target reset (independent of monthly rolling assignments; annual Dec 1 targets support the year-end sweep into retirement/HSA):

- [ ] Preserve `category_id` and current-month `goal_target` / `goal_target_date` / `goal_cadence` / `goal_type` from the single `get_plan_by_id("last-used")` response.
- [ ] Build a read-only cadence audit for the completed calendar year showing current cadence, `goal_target_date`, active months (out of 12), min/avg/max monthly spend, peak ratio (`max / avg`), and old vs. proposed target (flagging `$0`-spend categories and loan-paired `DEBT` categories).
- [ ] Review audit results to refine cadence classifications (e.g., seasonal utilities → Annual, steady ongoing expenses → Monthly) and finalize the monthly reset window.
- [ ] Add an opt-in YNAB apply step using `CategoriesApi.update_category()` (`PATCH /v1/plans/{plan_id}/categories/{category_id}`) with a dry-run preview by default.

### Follow-Up: Rolling 3-Month Budget Allocator

Use the per-category 3-month projection to fund a rolling 3-month balance target inside the current YNAB budget month:

- [ ] Carry current-month `balance`, `budgeted`, `activity`, `to_be_budgeted`, and YNAB display order from `get_plan_by_id("last-used")`.
- [ ] Build a pure allocation planner (`rollover = balance - budgeted - activity`, `new_budgeted = projected_next_3m - rollover`) with two passes: trim overfunded monthly categories first (top-up only for annual `goal_cadence == 13`), then cover negative balances and top up in YNAB display order from *Ready to Assign* (leaving surplus in *Ready to Assign*).
- [ ] Add an opt-in YNAB apply step using `CategoriesApi.update_month_category()` (`PATCH /v1/plans/{plan_id}/months/{month}/categories/{category_id}`) with a dry-run preview by default.

### Forecast Accuracy & Optional Extensions

- [x] **Monthly snapshot archive, auditing, and closed-loop auto-tuning:** One row per closed `last_history_month`, immediate + 3-month grading, and automatic `(split_by_goal_cadence, recent_weight)` tuning.
- [ ] **Historical Monte Carlo check:** Evaluate `simulate_3m_spend()` (`P10` / `P50` / `P90`) inside rolling walk-forward windows so calibration doesn't wait 3 months per snapshot.
- [ ] **Recency decay:** Pass recency `weights=...` into `rng.choices(monthly_spends, weights=..., k=3)` inside `simulate_3m_spend()` so older spending regimes fade smoothly.
- [ ] **Minor cleanup (later):** Format `audit_forecast_snapshots()` currency with `,.2f` and `"Actual - forecast"` wording (matching `tune_forecast_settings()`); optionally fold `pytest.ini` into `pyproject.toml`.

---

## Math Study Checklist

Plain-English topics to review end-to-end later:

1. **Simple averages + cadence split (`RECENT_WEIGHT`, `SPLIT_BY_GOAL_CADENCE`):** Why monthly bills use 6m while annual/irregular categories use 18m.
2. **Multiple walk-forward windows (`9m` / `12m` / `15m`):** Avoiding overfitting to one lucky or unlucky quarter.
3. **Error metrics:** `avg_total_miss` (overall budget accuracy), `avg_category_miss` (catches canceling errors), `median_category_miss` (typical category, outlier-resistant), and `bias` (systematic over/under-forecasting).
4. **Monte Carlo (`simulate_3m_spend`, `P10 / P50 / P90`):** Why 10,000 random 3-month draws capture realistic ranges without assuming a bell curve.
5. **Audit vs. tuning gate:** Why a 5% improvement margin (`MIN_TUNING_IMPROVEMENT_PCT`) prevents noisy setting switches while `audit_forecast_snapshots()` tracks `P50` and `P10–P90` health.