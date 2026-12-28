# YNAB Forecast Pipeline

A Python pipeline for forecasting where money is spent and using that forecast to manage it in YNAB. It pulls **18 completed months** of budget history in a single API call, forecasts 3-month category spending with Monte Carlo risk ranges, logs closed-month snapshots into SQLite for auditing and closed-loop auto-tuning, compares projected spend against the prior year's income baseline, and drives downstream money-management tools (spending goals, rolling 3-month allocation previews with dry-run by default, and purchase affordability checks).

> **Why this exists:** When you cover overspending in YNAB, YNAB resets `goal_overall_left` to `0`, hiding chronic under-targeting. Analyzing 18 completed months of actual `activity` produces realistic 3-month spending projections per category, tracked and tuned over time in SQLite.

---

## Module Layout

| File | Responsibility | Imports |
| --- | --- | --- |
| [storage.py](storage.py) | SQLite connection, schema init, and CRUD for `forecast_snapshots`, `model_settings`, and `spending_goals` | stdlib only |
| [allocator.py](allocator.py) | Goal cadence helpers, live-update date guard, dynamic spending-goal updates, 3-pass rolling 3-month allocation logic, and read-only purchase affordability checks | `ynab_client` |
| [ynab_client.py](ynab_client.py) | Date/currency helpers, YNAB plan fetch, prior-year income baseline fetch, and month category PATCH writes | stdlib, `keyring`, `ynab`, `python-dateutil` |
| [forecast.py](forecast.py) | Category projections, Monte Carlo bootstrap simulation, snapshot auditing, backfill replay, and closed-loop tuning | `storage`, `allocator`, `ynab_client`, `numpy` |
| [hub.py](hub.py) | Stdlib-only local web server (`127.0.0.1`) serving the read-only purchase affordability form (`--hub`) | `allocator`, stdlib |
| [ynab_budget_history.py](ynab_budget_history.py) | Thin CLI entry point (`parse_arguments()`, `build_affordability_context()`, `main()`) wiring the pipeline together | all modules |
| [test_ynab_budget_history.py](test_ynab_budget_history.py) | Unit and synthetic end-to-end tests | all modules |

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
python ynab_budget_history.py --check-purchase Shopping 600 # Read-only affordability check
python ynab_budget_history.py --hub                        # Local browser UI at http://127.0.0.1:4400
python -m pytest --verbose                                 # Run all unit tests
```

`--apply`, `--backfill-snapshots`, `--check-purchase`, and `--hub` are mutually exclusive (pass at most one per run).

---

## Configuration Constants

| Constant | Module | Default | Purpose |
| --- | --- | --- | --- |
| `MONTHS_TO_FETCH` | `ynab_client.py` | `18` | Completed historical months to fetch |
| `INCOME_PAYEES` | `ynab_client.py` | `("Income",)` | Payee names counted toward the prior-year monthly income baseline |
| `EXCLUDED_CATEGORIES` | `ynab_client.py` | `[]` | Manual list of volatile/outlier category names to skip |
| `EXCLUDED_GROUPS` | `ynab_client.py` | `["Internal Master Category", "Credit Card Payments", "Savings Goals"]` | Groups excluded from spending analysis |
| `RECENT_MONTHS` | `forecast.py` | `6` | Window size for recent-spending average |
| `TUNING_RECENT_WEIGHTS` | `forecast.py` | `(0.0, 0.25, 0.5, 0.75, 1.0)` | Candidate weights tested by `tune_forecast_settings()` |
| `TUNING_CADENCE_OPTIONS` | `forecast.py` | `(False, True)` | Cadence-split options tested during tuning |
| `MIN_TUNING_IMPROVEMENT_PCT` | `forecast.py` | `0.05` | Minimum relative `avg_total_miss` improvement (5%) required to switch model settings |
| `SIMULATION_RUNS` / `SIMULATION_SEED` / `SIMULATION_HALF_LIFE_MONTHS` | `forecast.py` | `10000` / `42` / `6.0` | Reproducible bootstrap Monte Carlo simulation settings (fixed `6.0m` exponential decay half-life; not auto-tuned) |
| `LIVE_UPDATE_START_DATE` | `allocator.py` | `2027-01-01` | Earliest date live YNAB write calls are allowed by `can_apply_to_ynab()` |
| `MONTHLY_GOAL_CADENCE` / `ANNUAL_GOAL_CADENCE` | `allocator.py` | `1` / `13` | YNAB cadence codes (`1/1` = monthly, `1/6` = semi-annual, `13/1` = annual) |
| `SPENDING_GOAL_CATEGORIES` | `ynab_budget_history.py` | `["Shopping", "Eating Out", "Groceries"]` | Categories opted into dynamic spending-goal tracking (seeded from YNAB's live `goal_target`), shown in the `--hub` dropdown, and accepted by `/check` |
| `OUTPUT_FOLDER` / `DB_FILENAME` | `storage.py` | `outputs/` / `ynab_forecast.db` | SQLite database location |
| `DEFAULT_SPLIT_BY_GOAL_CADENCE` / `DEFAULT_RECENT_WEIGHT` | `storage.py` | `True` / `0.0` | Initial model settings seeded when `model_settings` is empty (and on backfill) |

---

## How YNAB Data Is Handled

- **Single plan fetch + 1 income fetch:** `PlansApi.get_plan_by_id("last-used")` fetches all months, categories, and groups in 1 request; `TransactionsApi.get_transactions()` adds 1 request on normal runs for the prior-year income baseline (YNAB limit: 200 req/hr).
- **Milliunits to dollars:** `milliunits_to_currency()` divides YNAB milliunits (`1000` = `$1.00`) by `1000.0` and rounds to 2 decimals; `currency_to_milliunits()` reverses it with `round(value * 1000)`.
- **Sign convention:** Spending is negative in YNAB. Flipping with `activity * -1` (rather than `abs()`) turns spending positive while preserving refunds/reimbursements as reductions.
- **Category groups:** `get_plan_by_id` leaves monthly `category_group_name` blank, so `ynab_client.py` builds a `group_names` lookup dict from `plan.category_groups`.
- **Exclusions:** Skips `deleted`/`hidden` categories, `Internal Master Category` (income), `Credit Card Payments` (already counted at purchase time), `Savings Goals` (non-monthly buckets), and `EXCLUDED_CATEGORIES`.
- **Date format:** `"month"` keeps YNAB's `YYYY-MM-01` format for downstream SQL/BI parsing; snapshot keys use `YYYY-MM`.

### YNAB SDK (`ynab==5.0.0`) & Windows Notes

- `goal_target_date` is always `None` on read — use `goal_target_month`.
- `category.id` is a `UUID` — convert with `str(category.id)`.
- `plan.categories` is flat (not nested under `group.categories`).
- `SaveMonthCategory` accepts only `budgeted` (integer milliunits), wrapped in `PatchMonthCategoryWrapper`.
- `keyring.get_password("ynab", "api_token")` fails inside restricted sandboxes on Windows (`CredRead` WinError 5); live API runs need Credential Manager/network access, while `pytest` and pure Python/SQLite checks run offline.

---

## Pipeline Overview

```mermaid
flowchart TD
    S1["1. Parse CLI<br/>args"] --> S2["2. Fetch YNAB<br/>plan data"]
    S2 --> Branch{"CLI Mode"}
    Branch -->|"check-purchase"| S8A["Forecast +<br/>affordability<br/>check"]
    Branch -->|"hub"| S8H["Forecast +<br/>local web hub"]
    Branch -->|"backfill"| S6["Replay monthly<br/>snapshots"]
    Branch -->|"run / --apply"| S3["Group history<br/>& load DB"]
    S3 --> S4["Snapshot step:<br/>audit, tune,<br/>save"]
    S4 --> S5["Print forecast<br/>& snapshot<br/>summary"]
    S5 --> S7["Income, goals,<br/>allocation &<br/>--apply"]
    S6 --> S8B["Final audit<br/>& summary"]
    S7 --> S8B
    S8B --> S8C["Final tuning<br/>& summary"]
```

Running `python ynab_budget_history.py` executes these steps in order (stopping early if `history_rows` is empty). With `--backfill-snapshots YYYY-MM`, `backfill_forecast_snapshots()` replays step 5 month by month before running steps 6–7 (steps 8–9 are skipped during backfill). All calculation, storage, and API functions are print-free; output is printed only from `main()` and dedicated `print_*` helpers.

| # | Module & Function(s) | What It Does |
| --- | --- | --- |
| 1 | `ynab_client`: `fetch_budget_data()` | Reads token from `keyring`, fetches the full plan in one call, and returns `(history_rows, current_month_context)` (including `goal_cadence_frequency`, `goal_target_month`, and `goal_target`). |
| 2 | `forecast`: `group_by_category()` | Groups flat monthly rows into a dict keyed by `(category_group, category_name)`. |
| 3 | `forecast`: `forecast_next_3_months()` | Applies `project_monthly_spend()` (using `is_monthly_goal()` to distinguish `1/1` from `1/6`) to all 18 months for active categories, multiplies by 3 for `projected_next_3m`, and returns totals plus per-category `categories` rows. |
| 4 | `forecast`: `simulate_3m_spend()` | Runs `10,000` independent per-category bootstrap draws of 3 monthly spends with fixed `6.0`-month exponential recency decay (`SIMULATION_HALF_LIFE_MONTHS`) and computes `P10` / `P50` / `P90` totals. |
| 5 | `forecast` / `storage`: `run_forecast_snapshot_step()` / `save_forecast_snapshot()` | Totals the latest closed month's spend (`get_latest_month_spend()`), audits prior snapshots, switches model settings if tuning beats baseline `avg_total_miss` by >= 5%, runs steps 3–4, and upserts one row keyed by `last_history_month` in SQLite. |
| 6 | `forecast`: `audit_forecast_snapshots()` / `print_audit_summary()` | Scores each newly closed month against up to 3 prior snapshots covering it (`Model` vs. `P50 / 3.0`, `Actual - forecast`, win rate) and scores matured rolling 3m windows against `projected_next_3m` and `[P10, P90]`. Printed once from `main()`. |
| 7 | `forecast`: `tune_forecast_settings()` / `print_tuning_summary()` | Scores all `(split_by_goal_cadence, recent_weight)` combinations over rolling 3m windows (>= 12m history) using `compare_3m_projections()` and `avg_category_misses()`, ranked by `avg_total_miss`. `run_forecast_snapshot_step()` switches settings when relative improvement reaches `MIN_TUNING_IMPROVEMENT_PCT` (`5%`). Printed once from `main()`. |
| 8 | `ynab_client` / `allocator`: `fetch_monthly_income_baseline()` / `monthly_goal_target()` / `update_spending_goal()` / `cap_forecasts_with_goals()` | Compares prior-year monthly income against projected spend, seeds missing `SPENDING_GOAL_CATEGORIES` from YNAB's live `goal_target` (normalized to monthly), updates goals not yet updated for the latest closed month, and passes a goal-capped copy of forecasts downstream without mutating forecasts or snapshots. |
| 9 | `allocator` / `ynab_client`: `plan_monthly_allocation()` / `print_allocation_preview()` / `apply_monthly_allocation()` | Computes a 3-pass rolling 3-month allocation from goal-capped forecasts, prints the dry-run preview, and PATCHes YNAB only when `--apply` is passed on/after `LIVE_UPDATE_START_DATE`. |

> **Why simulated total `P90` is lower than summing each category's `P90`:** `simulate_3m_spend()` sums categories by matching run index across all `10,000` simulated 3-month rows before computing grand-total percentiles. In any simulated 3-month window, some categories spike while others stay quiet.

### Income Baseline & Spending-Goal Rules

- **Income baseline:** Fetches the previous completed calendar year (`YYYY-01-01`–`YYYY-12-31`) via `TransactionsApi.get_transactions()`, keeps inflows categorized to `"Inflow: Ready to Assign"` whose payee (or parent payee for split subtransactions) is in `INCOME_PAYEES`, skips deleted entries and transfers, and divides by `12`.
- **Opt-in scope:** Only opt in discretionary categories via `SPENDING_GOAL_CATEGORIES` — never auto-squeeze fixed bills, `DEBT` categories, medical expenses, or irregular repairs.
- **Hub dropdown labels:** `--hub` shows `SPENDING_GOAL_CATEGORIES` by category name only (without the group prefix), while `/check` still keys lookups by `(category_group, category_name)` — avoid reusing the same category name across groups if you want distinct labels.
- **Adaptive goal rule** (`floor = $0.00`, `ceiling = projected_monthly`, `1m` average window for `1/1`, `3m` for `1/6` and `13/1`):

| Situation | Example (goal: `$400/mo`) | Next Month's Goal |
| --- | --- | --- |
| **Income < Projected Spend** | `window_avg_spend <= $400` (e.g., `$380`) | **Reduce** -> `$390` (`-2.5%`, nearest `$5`, min `-$5`, down to `floor`) |
| **Income < Projected Spend** | `window_avg_spend > $400` (e.g., `$450`) | **Ease up** -> `$420` (`+5%`, min `+$5`, up to `ceiling`) |
| **Income >= Projected Spend** | Any spend | **Hold** *(already within income)* |

- **Edge cases:**
  - `spending_goals` recomputes same-month reruns (`updated_for_month == last_history_month`) from `previous_goal` (skipping only when `previous_goal` is `NULL`, e.g. during the seed month) so late-clearing transactions update cleanly without double-stepping; new months shift `current_goal` into `previous_goal`.
  - An empty `spending_goals` table is valid; the income gap still prints.
  - Categories with fewer than `window_months` closed rows average whichever rows exist.
  - `cap_forecasts_with_goals()` returns a capped copy (`min(projected_next_3m, 3 * current_goal)`) so `forecast_summary["categories"]` and `forecast_snapshots` stay truthful and saved cash stays in *Ready to Assign*.

### Rolling 3-Month Allocation Rules

- `rollover = round(balance - budgeted - activity, 2)`
- `desired_budgeted = round(projected_next_3m - rollover, 2)`
- `min_budgeted = round(-(rollover + activity), 2)` *(keeps resulting `balance >= $0.00`)*
- **Pass 1 (Trim Monthly `1/1` only):** Negative `budgeted` is allowed down to `min_budgeted` (`balance >= $0.00`). Annual (`13/1`) and Semi-annual (`1/6`) are never auto-trimmed.
- **Pass 2a (Cover negative balances first):** Funds any `balance < 0` from `pool` until `balance == 0`, tracking `added_in_2a`.
- **Pass 2b (Top up in YNAB display order until `pool == 0`):** Non-Dec Annual (`13/1`, `month != 12`) and Semi-annual (`1/6`) use `max(0.0, goal_under_funded - added_in_2a)`; Monthly (`1/1`) and Dec Annual (`13/1`, `month == 12`) use `max(0.0, desired_budgeted - new_budgeted)`. Any surplus stays in *Ready to Assign*.
- **YNAB write:** `CategoriesApi.update_month_category()` PATCHes only rows where `new_budgeted != old_budgeted`.

| Case | `rollover` | `old_bud` | `activity` | `old_bal` | `proj_3m` | `desired_bud` | `min_bud` | `new_bud` | `new_bal` | Freed |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **A** (no spend) | `$900` | `$200` | `$0` | `$1,100` | `$600` | `-$300` | `-$900` | **`-$300`** | `$600` | `+$500` |
| **B** (small spend) | `$900` | `$200` | `-$50` | `$1,050` | `$600` | `-$300` | `-$850` | **`-$300`** | `$550` | `+$500` |
| **C** (hits floor) | `$400` | `$300` | `-$500` | `$200` | `$100` | `-$300` | **`+$100`** | **`+$100`** | **`$0.00`** | `+$200` |

### Quick Self-Checks (No API Call Required)

```powershell
python -c "from ynab_client import get_cutoff_month; print(get_cutoff_month(18))"
python -c "from ynab_client import milliunits_to_currency; print(milliunits_to_currency(-45670))"
python -c "from forecast import project_monthly_spend; r = [{'activity': -100.0, 'goal_cadence': 13, 'goal_cadence_frequency': 1}]*6 + [{'activity': -200.0, 'goal_cadence': 13, 'goal_cadence_frequency': 1}]*6; print(project_monthly_spend(r, 0.0, True), project_monthly_spend(r, 1.0, False))"
python -c "from forecast import simulate_3m_spend; g = {('A','Fixed'): [{'activity': -100.0}]*6, ('B','Spiky'): [{'activity': -100.0}]*5 + [{'activity': -500.0}]}; print(simulate_3m_spend(g, runs=500, seed=42))"
```

---

## SQLite Storage (`outputs/ynab_forecast.db`)

All persistent state lives in a single built-in `sqlite3` database (`outputs/ynab_forecast.db`) with zero extra dependencies. Legacy CSV and Plotly HTML exports have been retired.

| Table | Primary Key | Purpose |
| --- | --- | --- |
| `forecast_snapshots` | `last_history_month` | One closed-month summary row (`actual_monthly_spend`, 3-month forecast, and Monte Carlo `P10`/`P50`/`P90`/`mean`) for snapshot auditing |
| `model_settings` | `updated_for_month` | Tracks `(split_by_goal_cadence, recent_weight)` change history over time (seeded on first run) |
| `spending_goals` | `(category_group, category_name)` | Persisted dynamic spending goals (`previous_goal`, `current_goal`, `updated_for_month`) seeded from YNAB's live `goal_target` for opted-in categories |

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
Forecast total spend (next 3m) -> $9,408.18 ($3,136.06/mo)
Monte Carlo 3m spend (10000 runs) -> P10: $8,411.13 | P50: $9,253.59 | P90: $10,525.00

Forecast tuning:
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
- **Simple cadence-hybrid model won:** For budgets heavy in annual/irregular goals, long-term `15m Avg` reduced mean error by **22%** vs. `6m Avg` and outperformed `70/30` blends and same-3m-last-year. Pairing full history for annual/irregular categories with the 6-month average for monthly goals (`1/1`) outperformed pure `6m Avg` across every walk-forward season.
- **Two complementary signals:** Use the 18-month average for setting baseline goal targets, and watch the 6-month average in tooltips to spot steady upward drift.
- **2025-10 to 2026-11 backfill insight (14 snapshots, 11 rolling 3m windows):** `P10–P90` hit `45%` (`5/11`) during 2026's spending shift. After adding the 5% tuning improvement gate and `10,000` Monte Carlo runs, closed-loop tuning settled on `(split=False, weight=0.5)` going into 2027, cutting 3-month error by **14.0%** vs. Monte Carlo `P50` (winning `9/11` rolling 3m windows).

---

## Roadmap

### Completed: SQLite Storage & Legacy Output Decommission

- [x] Migrated `forecast_snapshots` and `model_settings` to `outputs/ynab_forecast.db` with `get_db_connection()`, `init_db()`, `write_db()`, `delete_db()`, `load_model_settings()`, and `save_model_settings()`.
- [x] Retired `plotly`, `plot_category_summary()`, `summarize_categories()`, `get_monthly_target()`, `backtest_last_3_months()`, `walk_forward_validate_3m()`, `write_csv()`, and all legacy CSV/HTML exports.
- [x] Returned per-category 3-month projections (`categories`) from `forecast_next_3_months()` in memory for downstream allocation.

### Completed: Rolling 3-Month Budget Allocator

Use the per-category 3-month projection to fund a rolling 3-month balance target inside the current YNAB budget month:

- [x] Carry current-month `category_id`, `goal_target`, `goal_target_month`, `goal_cadence`, `goal_cadence_frequency`, `goal_type`, `goal_under_funded`, `balance`, `budgeted`, `activity`, `to_be_budgeted`, and YNAB display order from `get_plan_by_id("last-used")`.
- [x] Build a pure 3-pass allocation planner (`plan_monthly_allocation()`): trim Monthly (`1/1`) only down to `$0.00` balance floor, cover negative balances first, then top up in YNAB display order (non-Dec `13/1` and `1/6` follow `goal_under_funded`; surplus stays in *Ready to Assign*).
- [x] Add an opt-in YNAB apply step using `CategoriesApi.update_month_category()` (`PATCH /v1/plans/{plan_id}/months/{month}/categories/{category_id}`) with a dry-run preview by default and `LIVE_UPDATE_START_DATE` guard (`2027-01-01`).

### Completed: Module Split Refactor

- [x] Split `ynab_budget_history.py` into plain-function modules (`storage.py`, `allocator.py`, `ynab_client.py`, `forecast.py`, thin CLI `ynab_budget_history.py`) with zero behavior change.

### Deferred: Annual Target Reset (`--reset-targets`) *(Target: Nov–Dec 2027)*

Automate the start-of-year target reset ahead of the January 2028 cycle (independent of monthly rolling assignments; annual Dec 1 targets support year-end sweeps):

- [ ] Build a read-only cadence audit for the completed calendar year showing current cadence, `goal_target_month`, active months (out of 12), min/avg/max monthly spend, peak ratio (`max / avg`), and old vs. proposed target (flagging `$0`-spend and loan-paired `DEBT` categories).
- [ ] Add an opt-in `--reset-targets` YNAB apply step using `CategoriesApi.update_category()` (`PATCH /v1/plans/{plan_id}/categories/{category_id}`) with a dry-run preview by default.
- Design notes (TBD — may combine historical spending with forecasts): round up to nearest `$10`; Dec Annual (`13/1`) uses full 12m spend; Semi-annual (`1/6`) uses `12m / 2`; skip non-Dec Annual, Monthly (`1/1`), `DEBT`, and goal-less categories; omit `goal_frequency` and `goal_target_date` in `SaveCategory`.

### Forecast Accuracy & Optional Extensions

- [x] **Monthly snapshot archive, auditing, and closed-loop auto-tuning:** One row per closed `last_history_month`, immediate + 3-month grading, and automatic `(split_by_goal_cadence, recent_weight)` tuning with a 5% improvement gate.
- [ ] **Dynamic predictions for irregular annual/semi-annual goals** *(Target: late 2027 / 2028)*: Replace static manual review once 24–36+ months of clean spending history accumulate.
- [ ] **Historical Monte Carlo check** *(Target: Jul–Oct 2027)*: Evaluate `simulate_3m_spend()` (`P10` / `P50` / `P90`) inside rolling walk-forward windows so calibration doesn't wait 3 months per snapshot (aligns with reviewing the fixed `6.0m` half-life once 4–7 rolling 3m windows mature in 2027).
- [x] **Recency decay:** Pass exponential recency probabilities `p=weights` (`SIMULATION_HALF_LIFE_MONTHS = 6.0`, independent per-category draws; fixed hypothesis monitored on 2027's closed months, not auto-tuned) into `rng.choice(monthly_spends, size=(runs, 3), p=...)` inside `simulate_3m_spend()` so older spending regimes fade smoothly.
- [ ] **Stressed 3-month reserve check** *(Target: Jan–Feb 2027)*: Use a stressed spend check (e.g., `1.25x projected_next_3m`, scaled for desired months of coverage) to decide how much to keep in *Ready to Assign* or a separate emergency fund category ahead of scheduled spring annual/semi-annual bills (note: `Savings Goals` is currently in `EXCLUDED_GROUPS`, so a category placed there won't be counted in spending forecasts or allocations).
- [x] **Print cleanup & library simplification:** Isolated all `print()` calls in `main()` and `print_*` helpers, formatted audit currency with `,.2f`, replaced `"Bias"`/`"quarters"` with `"Actual - forecast"`/`"rolling 3m windows"`, adopted `python-dateutil`, `numpy`, `collections.defaultdict`, `statistics.mean`, and `itertools.product`.
- [ ] **Rolling 18m SQLite retention cutoff** *(Target: before May 2027)*: Prune `forecast_snapshots` and `model_settings` using the same `MONTHS_TO_FETCH` (`18`-month) cutoff (leaving `15` matured rolling 3m windows, always keeping at least the newest `model_settings` row if runs pause for 18+ months, and leaving `spending_goals` unpruned).
- [ ] **Dead-field cleanup** *(Target: post-Jan 1 / anytime)*: Remove unused keys from `history_rows` in `ynab_client.py` (keep `month`, `category_group`, `category_name`, `activity`, `goal_cadence`, `goal_cadence_frequency`), and remove truly dead `"closest_method"` (`candidates` / `best_method`) and `"category_miss_improvement"` from `forecast.py` (keep `goal_type` in `current_month_context` for late-2027 `--reset-targets`, and keep `long_avg_projected` / `recent_avg_projected` used by the zero-category skip).
- [ ] **Minor cleanup** *(Target: anytime)*: Optionally fold `pytest.ini` into `pyproject.toml`.
- [ ] **Installable CLI & auto-updates (`pipx` from GitHub)** *(Target: post-Jan 1)*: Add `pyproject.toml` (folding in `pytest.ini`), move modules under `src/ynab_forecast/`, and move `ynab_forecast.db` to `%LOCALAPPDATA%\ynab-forecast\` so `pipx install` / `pipx upgrade` from GitHub (optionally tagged releases) replaces only code while leaving the DB and Credential Manager token untouched. Also work out the `--hub` run/update order so `forecast_snapshots`, `model_settings`, and `spending_goals` stay in sync across runs without enabling `--apply`.

---

## Math Study Checklist

Plain-English topics to review end-to-end later:

1. **Simple averages + cadence split (`recent_weight`, `split_by_goal_cadence`):** Why monthly bills use 6m while annual/irregular categories use 18m.
2. **Multiple walk-forward windows (`9m` / `12m` / `15m`):** Avoiding overfitting to one lucky or unlucky rolling 3m window.
3. **Error metrics:** `avg_total_miss` (overall budget accuracy), `avg_category_miss` (catches canceling errors), `median_category_miss` (typical category, outlier-resistant), and `bias` (printed as `Actual - forecast`; systematic over/under-forecasting).
4. **Monte Carlo (`simulate_3m_spend`, `P10 / P50 / P90`):** Why 10,000 random 3-month draws capture realistic ranges without assuming a bell curve.
5. **Audit vs. tuning gate:** Why a 5% improvement margin (`MIN_TUNING_IMPROVEMENT_PCT`) prevents noisy setting switches while `audit_forecast_snapshots()` tracks `P50` and `P10–P90` health.
