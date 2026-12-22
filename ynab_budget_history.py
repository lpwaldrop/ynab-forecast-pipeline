import argparse
import sqlite3
import datetime
import random
import keyring
import ynab
from pathlib import Path
from statistics import median

# Settings
MONTHS_TO_FETCH = 18
RECENT_MONTHS = 6
TUNING_RECENT_WEIGHTS = (0.0, 0.25, 0.5, 0.75, 1.0)
TUNING_CADENCE_OPTIONS = (False, True)
MIN_TUNING_IMPROVEMENT_PCT = 0.05
SIMULATION_RUNS = 10000
SIMULATION_SEED = 42
LIVE_UPDATE_START_DATE = datetime.date(2027, 1, 1)
INCOME_PAYEES = ("Income",)
EXCLUDED_CATEGORIES = []
EXCLUDED_GROUPS = ["Internal Master Category", "Credit Card Payments", "Savings Goals"]
SPENDING_GOAL_CATEGORIES = ["Shopping"]

# YNAB goal cadence codes
MONTHLY_GOAL_CADENCE = 1
ANNUAL_GOAL_CADENCE = 13

# Output database
SCRIPT_FOLDER = Path(__file__).resolve().parent
OUTPUT_FOLDER = SCRIPT_FOLDER.joinpath("outputs")
DB_FILENAME = "ynab_forecast.db"

# Helpers
def shift_month(month_date, months_delta):
    """Return the 1st of the month shifted by months_delta months."""
    # Shift months using a 0-based month index so year boundaries wrap cleanly
    month_index = month_date.year * 12 + (month_date.month - 1) + months_delta
    year, month_zero_based = divmod(month_index, 12)
    # YNAB identifies every budget month by the 1st of that month (YYYY-MM-01)
    return datetime.date(year, month_zero_based + 1, 1)

def get_cutoff_month(months_back=MONTHS_TO_FETCH, reference_date=None):
    today = reference_date or datetime.date.today()
    return shift_month(today.replace(day=1), -months_back)

def parse_month_arg(month_str):
    """Parse a YYYY-MM string into the 1st day of that month."""
    return datetime.datetime.strptime(month_str, "%Y-%m").date().replace(day=1)

def milliunits_to_currency(value):
    # YNAB stores money in milliunits (1000 = $1.00)
    if value is None:
        return None
    return round(value / 1000.0, 2)

def currency_to_milliunits(value):
    return round(value * 1000)

def is_monthly_goal(goal_cadence, goal_cadence_frequency):
    return goal_cadence == MONTHLY_GOAL_CADENCE and goal_cadence_frequency == 1

def monthly_goal_target(goal_target, goal_cadence, goal_cadence_frequency):
    if goal_target is None:
        return None
    if is_monthly_goal(goal_cadence, goal_cadence_frequency):
        return goal_target
    if goal_cadence == MONTHLY_GOAL_CADENCE and goal_cadence_frequency == 6:
        return round(goal_target / 6.0, 2)
    if goal_cadence == ANNUAL_GOAL_CADENCE:
        return round(goal_target / 12.0, 2)
    return goal_target

def can_apply_to_ynab(apply_flag, today=None):
    if not apply_flag:
        return False
    today = today or datetime.date.today()
    if today < LIVE_UPDATE_START_DATE:
        print(f"Dry run: live YNAB updates are blocked before {LIVE_UPDATE_START_DATE.isoformat()}.")
        return False
    return True

def round_to_nearest_5(amount):
    return float(round(amount / 5.0) * 5)

def update_spending_goal(current_goal, window_avg_spend, monthly_income, projected_monthly, floor, ceiling):
    if monthly_income >= projected_monthly:
        return current_goal, "hold (within income)"
    if window_avg_spend <= current_goal:
        step = max(5.0, round_to_nearest_5(current_goal * 0.025))
        return max(floor, round(current_goal - step, 2)), "reduce"
    step = max(5.0, round_to_nearest_5(current_goal * 0.05))
    return min(ceiling, round(current_goal + step, 2)), "ease_up"

def cap_forecasts_with_goals(forecast_categories, goals_by_key):
    capped = []
    for row in forecast_categories:
        goal = goals_by_key.get((row["category_group"], row["category_name"]))
        if goal is not None:
            capped_3m = min(row["projected_next_3m"], round(goal["current_goal"] * 3, 2))
            capped.append({**row, "projected_next_3m": capped_3m})
        else:
            capped.append(dict(row))
    return capped

def get_db_connection():
    OUTPUT_FOLDER.mkdir(exist_ok=True)
    path = OUTPUT_FOLDER.joinpath(DB_FILENAME)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn

def init_db(conn):
    """Create database tables if they do not exist."""
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS forecast_snapshots (
                last_history_month TEXT PRIMARY KEY,
                run_date TEXT NOT NULL,
                actual_monthly_spend REAL NOT NULL,
                projected_monthly REAL NOT NULL,
                projected_next_3m REAL NOT NULL,
                monte_carlo_runs INTEGER NOT NULL,
                monte_carlo_p10_3m REAL NOT NULL,
                monte_carlo_p50_3m REAL NOT NULL,
                monte_carlo_p90_3m REAL NOT NULL,
                monte_carlo_mean_3m REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS model_settings (
                updated_for_month TEXT PRIMARY KEY,
                split_by_goal_cadence INTEGER NOT NULL,
                recent_weight REAL NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS spending_goals (
                category_group TEXT NOT NULL,
                category_name TEXT NOT NULL,
                current_goal REAL NOT NULL,
                updated_for_month TEXT NOT NULL,
                PRIMARY KEY (category_group, category_name)
            )
            """
        )

def write_db(table_name, rows, conflict_column):
    if not rows:
        return
    columns = list(rows[0].keys())
    col_list = ", ".join(columns)
    placeholders = ", ".join(f":{col}" for col in columns)
    conflict_cols = [col.strip() for col in conflict_column.split(",")]
    updates = ", ".join(f"{col} = excluded.{col}" for col in columns if col not in conflict_cols)
    sql = f"""
        INSERT INTO {table_name} ({col_list})
        VALUES ({placeholders})
        ON CONFLICT({conflict_column}) DO UPDATE SET {updates}
    """
    conn = get_db_connection()
    with conn:
        conn.executemany(sql, rows)
    conn.close()

def delete_db(table_name):
    conn = get_db_connection()
    with conn:
        conn.execute(f"DELETE FROM {table_name}")
    conn.close()

def save_model_settings(split_by_goal_cadence, recent_weight, updated_for_month, updated_at=None):
    """Save a model_settings row keyed by updated_for_month."""
    updated_at = updated_at or datetime.date.today().isoformat()
    write_db(
        "model_settings",
        [{
            "updated_for_month": updated_for_month,
            "split_by_goal_cadence": int(bool(split_by_goal_cadence)),
            "recent_weight": float(recent_weight),
            "updated_at": updated_at,
        }],
        "updated_for_month",
    )

def load_model_settings(updated_for_month, updated_at=None):
    """Return the latest (split_by_goal_cadence, recent_weight) from model_settings."""
    conn = get_db_connection()
    row = conn.execute(
        """
        SELECT split_by_goal_cadence, recent_weight
        FROM model_settings
        WHERE updated_for_month < :updated_for_month
        ORDER BY updated_for_month DESC
        LIMIT 1
        """,
        {"updated_for_month": updated_for_month},
    ).fetchone()
    conn.close()
    if row is None:
        split_by_goal_cadence = True
        recent_weight = 0.0
        save_model_settings(
            split_by_goal_cadence,
            recent_weight,
            updated_for_month,
            updated_at=updated_at,
        )
        return split_by_goal_cadence, recent_weight
    return bool(row["split_by_goal_cadence"]), float(row["recent_weight"])

def load_spending_goals():
    conn = get_db_connection()
    rows = conn.execute("SELECT * FROM spending_goals ORDER BY category_group, category_name").fetchall()
    conn.close()
    return [dict(row) for row in rows]

def save_spending_goals(rows):
    write_db("spending_goals", rows, "category_group, category_name")

def project_monthly_spend(category_rows, recent_weight, split_by_goal_cadence):
    # Use recent average for monthly goals (1/1) when cadence splitting is enabled
    latest = category_rows[-1]
    if split_by_goal_cadence and is_monthly_goal(latest["goal_cadence"], latest["goal_cadence_frequency"]):
        recent_weight = 1.0

    # Blend the full-window average with the most recent N months
    # Flip activity sign so spending is positive and refunds reduce total spent
    long_avg = sum((row["activity"] * -1) for row in category_rows) / len(category_rows)
    recent_month_rows = category_rows[-RECENT_MONTHS:]
    recent_avg = sum((row["activity"] * -1) for row in recent_month_rows) / len(recent_month_rows)
    return round((1 - recent_weight) * long_avg + recent_weight * recent_avg, 2)

def compare_3m_projections(rows_by_category, recent_weight, split_by_goal_cadence, train_months=None):
    # Score 3-month predictions for each category on one (sample -> actual) window
    results = []
    test_window_dates = ""

    for (category_group, category_name), category_rows in rows_by_category.items():
        if train_months is None:
            if len(category_rows) < 6:
                continue
            train_month_rows = category_rows[:-3]
            test_month_rows = category_rows[-3:]
        else:
            if len(category_rows) < train_months + 3:
                continue
            train_month_rows = category_rows[:train_months]
            test_month_rows = category_rows[train_months:train_months + 3]

        if not test_window_dates:
            test_window_dates = f"{test_month_rows[0]['month'][:7]} to {test_month_rows[-1]['month'][:7]}"

        # recent_weight=0.0 averages the full test_month_rows slice without weighting
        actual_monthly_spend = project_monthly_spend(test_month_rows, recent_weight=0.0, split_by_goal_cadence=False)
        long_avg_projected = project_monthly_spend(train_month_rows, recent_weight=0.0, split_by_goal_cadence=False)
        recent_avg_projected = project_monthly_spend(train_month_rows, recent_weight=1.0, split_by_goal_cadence=False)
        model_projected = project_monthly_spend(
            train_month_rows,
            recent_weight=recent_weight,
            split_by_goal_cadence=split_by_goal_cadence,
        )

        if actual_monthly_spend == 0 and long_avg_projected == 0 and recent_avg_projected == 0:
            continue

        candidates = {
            "Long": abs(actual_monthly_spend - long_avg_projected),
            "6m": abs(actual_monthly_spend - recent_avg_projected),
            "Model": abs(actual_monthly_spend - model_projected),
        }
        best_method = min(candidates, key=candidates.get)

        results.append(
            {
                "category_group": category_group,
                "category_name": category_name,
                "actual_3m_monthly": actual_monthly_spend,
                "proj_long_monthly": long_avg_projected,
                "proj_6m_monthly": recent_avg_projected,
                "proj_model_monthly": model_projected,
                "miss_model": round(actual_monthly_spend - model_projected, 2),
                "closest_method": best_method,
            }
        )

    return results, test_window_dates

def avg_category_misses(results):
    avg_miss_long = round(sum(abs(row["actual_3m_monthly"] - row["proj_long_monthly"]) for row in results) / len(results), 2)
    avg_miss_recent = round(sum(abs(row["actual_3m_monthly"] - row["proj_6m_monthly"]) for row in results) / len(results), 2)
    avg_miss_model = round(sum(abs(row["miss_model"]) for row in results) / len(results), 2)
    median_miss_model = round(median(abs(row["miss_model"]) for row in results), 2)
    return avg_miss_long, avg_miss_recent, avg_miss_model, median_miss_model

def percentile(sorted_values, pct):
    index = int((len(sorted_values) - 1) * pct)
    return round(sorted_values[index], 2)

def simulate_3m_spend(rows_by_category, runs=SIMULATION_RUNS, seed=SIMULATION_SEED):
    # Bootstrap-sample 3 months per category from its 18-month history to estimate total spend risk
    rng = random.Random(seed)
    total_runs = [0.0] * runs
    category_risks = []

    for (category_group, category_name), category_rows in rows_by_category.items():
        # Clamp net-refund months to $0 so bootstrap draws represent non-negative spend
        monthly_spends = [abs(min(0, row["activity"])) for row in category_rows]
        if sum(monthly_spends) == 0:
            continue

        category_runs = []
        for i in range(runs):
            spend_3m = sum(rng.choices(monthly_spends, k=3))
            category_runs.append(spend_3m)
            total_runs[i] += spend_3m

        category_runs.sort()
        p10 = percentile(category_runs, 0.10)
        p50 = percentile(category_runs, 0.50)
        p90 = percentile(category_runs, 0.90)
        category_risks.append(
            {
                "category_group": category_group,
                "category_name": category_name,
                "p10_3m": p10,
                "p50_3m": p50,
                "p90_3m": p90,
                "upside_risk_3m": round(p90 - p50, 2),
            }
        )

    category_risks.sort(key=lambda row: row["upside_risk_3m"], reverse=True)

    total_runs.sort()
    total_summary = {
        "runs": runs,
        "p10": percentile(total_runs, 0.10),
        "p50": percentile(total_runs, 0.50),
        "p90": percentile(total_runs, 0.90),
        "mean": round(sum(total_runs) / runs, 2),
    }
    return total_summary, category_risks

# Pipeline
def fetch_budget_data(cutoff_month=None):
    token = keyring.get_password("ynab", "api_token")
    if not token:
        raise ValueError("No YNAB token found in Credential Manager (service='ynab', username='api_token').")
    plan_id = "last-used"

    cutoff_month = cutoff_month or get_cutoff_month()
    current_month = datetime.date.today().replace(day=1)
    configuration = ynab.Configuration(access_token=token)

    rows = []
    current_month_context = None
    with ynab.ApiClient(configuration) as api_client:
        # Fetch the full plan in 1 API call instead of 19 separate month calls
        plan_response = ynab.PlansApi(api_client).get_plan_by_id(plan_id)

        # YNAB leaves category_group_name blank on monthly categories, so look it up by group ID
        group_names = {}
        group_order = {}
        for idx, group in enumerate(plan_response.data.plan.category_groups):
            group_names[group.id] = group.name
            group_order[group.id] = idx

        target_months = [
            month_detail for month_detail in plan_response.data.plan.months
            if cutoff_month <= month_detail.month < current_month
        ]
        target_months.sort(key=lambda month_detail: month_detail.month)

        for month_detail in target_months:
            for category in month_detail.categories:
                group_name = group_names.get(category.category_group_id, "")
                if category.deleted or category.hidden or category.name in EXCLUDED_CATEGORIES:
                    continue
                if group_name in EXCLUDED_GROUPS:
                    continue

                rows.append(
                    {
                        # YNAB represents each full-month rollup by the 1st of that month (YYYY-MM-01)
                        "month": month_detail.month.isoformat(),
                        "month_income": milliunits_to_currency(month_detail.income),
                        "month_budgeted": milliunits_to_currency(month_detail.budgeted),
                        "month_activity": milliunits_to_currency(month_detail.activity),
                        "month_to_be_budgeted": milliunits_to_currency(month_detail.to_be_budgeted),
                        "category_group": group_name,
                        "category_name": category.name,
                        "hidden": category.hidden,
                        "budgeted": milliunits_to_currency(category.budgeted),
                        "activity": milliunits_to_currency(category.activity),
                        "balance": milliunits_to_currency(category.balance),
                        "goal_type": category.goal_type or "",
                        "goal_cadence": category.goal_cadence,
                        "goal_cadence_frequency": category.goal_cadence_frequency,
                        "goal_target_month": category.goal_target_month.isoformat() if category.goal_target_month else None,
                        "goal_target": milliunits_to_currency(category.goal_target),
                        "goal_under_funded": milliunits_to_currency(category.goal_under_funded),
                        "goal_overall_funded": milliunits_to_currency(category.goal_overall_funded),
                        "goal_overall_left": milliunits_to_currency(category.goal_overall_left),
                    }
                )

        current_detail = next(
            (month_detail for month_detail in plan_response.data.plan.months if month_detail.month == current_month),
            None,
        )
        if current_detail is not None:
            ordered_categories = []
            for idx, category in enumerate(current_detail.categories):
                group_name = group_names.get(category.category_group_id, "")
                if category.deleted or category.hidden or category.name in EXCLUDED_CATEGORIES:
                    continue
                if group_name in EXCLUDED_GROUPS:
                    continue
                ordered_categories.append(
                    (
                        group_order.get(category.category_group_id, len(group_order)),
                        idx,
                        {
                            "category_id": str(category.id),
                            "category_group": group_name,
                            "category_name": category.name,
                            "goal_type": category.goal_type or "",
                            "goal_cadence": category.goal_cadence,
                            "goal_cadence_frequency": category.goal_cadence_frequency,
                            "goal_target_month": category.goal_target_month.isoformat() if category.goal_target_month else None,
                            "goal_target": milliunits_to_currency(category.goal_target),
                            "goal_under_funded": milliunits_to_currency(category.goal_under_funded),
                            "budgeted": milliunits_to_currency(category.budgeted),
                            "activity": milliunits_to_currency(category.activity),
                            "balance": milliunits_to_currency(category.balance),
                        },
                    )
                )
            ordered_categories.sort(key=lambda item: (item[0], item[1]))
            current_month_context = {
                "month": current_detail.month,
                "to_be_budgeted": milliunits_to_currency(current_detail.to_be_budgeted),
                "categories": [item[2] for item in ordered_categories],
            }

    return rows, current_month_context

def export_budget_history(cutoff_month=None):
    history_rows, _ = fetch_budget_data(cutoff_month=cutoff_month)
    return history_rows

def fetch_monthly_income_baseline(target_year, income_payees=INCOME_PAYEES, plan_id="last-used"):
    token = keyring.get_password("ynab", "api_token")
    if not token:
        raise ValueError("No YNAB token found in Credential Manager (service='ynab', username='api_token').")
    with ynab.ApiClient(ynab.Configuration(access_token=token)) as api_client:
        txns = ynab.TransactionsApi(api_client).get_transactions(
            plan_id,
            since_date=datetime.date(target_year, 1, 1),
            until_date=datetime.date(target_year, 12, 31),
        ).data.transactions

    total = 0.0
    for txn in txns:
        if txn.deleted or txn.transfer_account_id:
            continue
        if txn.subtransactions:
            for st in txn.subtransactions:
                if st.deleted or st.transfer_account_id:
                    continue
                if st.category_name == "Inflow: Ready to Assign" and (st.payee_name or txn.payee_name) in income_payees:
                    total += milliunits_to_currency(st.amount)
        elif txn.category_name == "Inflow: Ready to Assign" and txn.payee_name in income_payees:
            total += milliunits_to_currency(txn.amount)

    return round(total / 12.0, 2)

def group_by_category(history_rows):
    rows_by_category = {}
    for row in history_rows:
        category_key = (row["category_group"], row["category_name"])
        if category_key not in rows_by_category:
            rows_by_category[category_key] = []
        rows_by_category[category_key].append(row)
    return rows_by_category

def forecast_next_3_months(rows_by_category, recent_weight, split_by_goal_cadence, run_date=None):
    # Apply the same projection formula to all 18 months to forecast the next 3 months
    run_date = run_date or datetime.date.today().isoformat()

    total_monthly = 0.0
    total_3m = 0.0
    forecasts = []
    for (category_group, category_name), category_rows in rows_by_category.items():
        monthly_spend = project_monthly_spend(category_rows, recent_weight=recent_weight, split_by_goal_cadence=split_by_goal_cadence)
        if monthly_spend == 0:
            continue
        total_monthly += monthly_spend
        projected_3m = round((monthly_spend * 3), 2)
        total_3m += projected_3m
        forecasts.append(
            {
                "run_date": run_date,
                "category_group": category_group,
                "category_name": category_name,
                "projected_monthly": monthly_spend,
                "projected_next_3m": projected_3m,
            }
        )

    forecasts.sort(key=lambda row: row["projected_next_3m"], reverse=True)

    print(f"\nForecast total spend (next 3m) -> ${total_3m:,.2f} (${total_monthly:,.2f}/mo)")
    return {
        "run_date": run_date,
        "projected_monthly": round(total_monthly, 2),
        "projected_next_3m": round(total_3m, 2),
        "categories": forecasts,
    }

def monte_carlo_forecast(rows_by_category):
    total_summary, _ = simulate_3m_spend(rows_by_category)

    print(
        f"\nMonte Carlo 3m spend ({total_summary['runs']} runs) -> "
        f"P10: ${total_summary['p10']:,.2f} | P50: ${total_summary['p50']:,.2f} | P90: ${total_summary['p90']:,.2f}"
    )
    return total_summary

def get_latest_month_spend(rows_by_category):
    """Return the latest closed month (YYYY-MM) and its total spending from rows_by_category."""
    monthly_totals = {}
    for category_rows in rows_by_category.values():
        for row in category_rows:
            month_key = row["month"][:7]
            monthly_totals[month_key] = monthly_totals.get(month_key, 0.0) + (row["activity"] * -1)
    # YYYY-MM strings sort chronologically, so max() returns the latest closed month
    last_history_month = max(monthly_totals.keys())
    actual_monthly_spend = round(monthly_totals[last_history_month], 2)
    return last_history_month, actual_monthly_spend

def load_forecast_snapshots():
    """Load existing forecast snapshot rows keyed by last_history_month."""
    conn = get_db_connection()
    rows = conn.execute("SELECT * FROM forecast_snapshots ORDER BY last_history_month").fetchall()
    conn.close()
    return {row["last_history_month"]: dict(row) for row in rows}

def save_forecast_snapshot(
    forecast_summary, monte_carlo_summary, last_history_month, actual_monthly_spend,
):
    """Upsert one summary snapshot row per completed history month for future forecast audits."""
    snapshot = {
        "last_history_month": last_history_month,
        "run_date": forecast_summary["run_date"],
        "actual_monthly_spend": actual_monthly_spend,
        "projected_monthly": forecast_summary["projected_monthly"],
        "projected_next_3m": forecast_summary["projected_next_3m"],
        "monte_carlo_runs": monte_carlo_summary["runs"],
        "monte_carlo_p10_3m": monte_carlo_summary["p10"],
        "monte_carlo_p50_3m": monte_carlo_summary["p50"],
        "monte_carlo_p90_3m": monte_carlo_summary["p90"],
        "monte_carlo_mean_3m": monte_carlo_summary["mean"],
    }

    write_db("forecast_snapshots", [snapshot], "last_history_month")
    ordered_snapshots = list(load_forecast_snapshots().values())
    print(f"\nSaved forecast snapshot ({last_history_month}) -> {DB_FILENAME} ({len(ordered_snapshots)} total)")
    return ordered_snapshots

def run_forecast_snapshot_step(rows_by_category, prior_snapshots, active_split, active_weight, run_date=None):
    """Audit prior snapshots, adjust weights if triggered, forecast 3m, and save the snapshot."""
    last_history_month, actual_monthly_spend = get_latest_month_spend(rows_by_category)

    snapshots_for_audit = list(prior_snapshots) + [
        {"last_history_month": last_history_month, "actual_monthly_spend": actual_monthly_spend}
    ]
    audit_summary = audit_forecast_snapshots(snapshots_for_audit)
    if audit_summary and "windows_evaluated" in audit_summary:
        tuning = tune_forecast_settings(rows_by_category, audit_summary, current_split=active_split, current_weight=active_weight)
        if tuning:
            baseline_miss = tuning["baseline"]["avg_total_miss"]
            improvement_pct = tuning["total_miss_improvement"] / baseline_miss if baseline_miss > 0 else 0.0
            if improvement_pct >= MIN_TUNING_IMPROVEMENT_PCT:
                active_split = tuning["best"]["split_by_goal_cadence"]
                active_weight = tuning["best"]["recent_weight"]

    save_model_settings(active_split, active_weight, last_history_month, updated_at=run_date)

    forecast_summary = forecast_next_3_months(
        rows_by_category, recent_weight=active_weight, split_by_goal_cadence=active_split, run_date=run_date
    )
    monte_carlo_summary = monte_carlo_forecast(rows_by_category)
    ordered_snapshots = save_forecast_snapshot(
        forecast_summary, monte_carlo_summary, last_history_month, actual_monthly_spend,
    )
    return ordered_snapshots, forecast_summary

def backfill_forecast_snapshots(history_rows, start_month):
    """Rebuild monthly forecast snapshots from start_month through the latest closed month."""
    delete_db("forecast_snapshots")
    delete_db("model_settings")

    active_split, active_weight = load_model_settings(
        start_month.strftime("%Y-%m"),
        updated_at=shift_month(start_month, 1).isoformat(),
    )
    end_month = parse_month_arg(max(row["month"][:7] for row in history_rows))
    ordered_snapshots = []
    target_month = start_month

    while target_month <= end_month:
        target_month_key = target_month.strftime("%Y-%m")
        as_of_month = shift_month(target_month, 1)
        window_start_str = shift_month(as_of_month, -MONTHS_TO_FETCH).isoformat()
        as_of_str = as_of_month.isoformat()
        window_rows = [row for row in history_rows if window_start_str <= row["month"] < as_of_str]
        rows_by_category = group_by_category(window_rows)
        if window_rows and get_latest_month_spend(rows_by_category)[0] == target_month_key:
            ordered_snapshots, _ = run_forecast_snapshot_step(
                rows_by_category, ordered_snapshots, active_split, active_weight, run_date=as_of_str
            )
            active_split, active_weight = load_model_settings(as_of_month.strftime("%Y-%m"))
        target_month = shift_month(target_month, 1)

    return ordered_snapshots

def audit_forecast_snapshots(ordered_snapshots):
    """Score closed months against prior snapshots and evaluate matured 3-month windows."""
    months_evaluated = len(ordered_snapshots) - 1
    if months_evaluated < 1:
        print("\nSnapshot audit -> waiting for next closed month to compare (1 snapshot saved)")
        return None

    # Running totals accumulated across every evaluated month in ordered_snapshots
    cumulative_comparisons = 0
    model_wins = 0
    total_model_miss = 0.0
    total_monte_carlo_miss = 0.0
    total_model_bias = 0.0
    latest_month_comparisons = []

    for month_index in range(1, len(ordered_snapshots)):
        actual_monthly_spend = float(ordered_snapshots[month_index]["actual_monthly_spend"])

        # Each snapshot forecasts the next 3 months, so only up to 3 prior rows cover this month
        for prior_snapshot in ordered_snapshots[:month_index][-3:]:
            model_miss = round(actual_monthly_spend - float(prior_snapshot["projected_monthly"]), 2)
            # Divide 3-month Monte Carlo median by 3 to compare on a monthly scale
            monte_carlo_miss = round(actual_monthly_spend - (float(prior_snapshot["monte_carlo_p50_3m"]) / 3.0), 2)
            cumulative_comparisons += 1
            total_model_miss += abs(model_miss)
            total_monte_carlo_miss += abs(monte_carlo_miss)
            total_model_bias += model_miss
            if abs(model_miss) < abs(monte_carlo_miss):
                model_wins += 1
            if month_index == months_evaluated:
                latest_month_comparisons.append(
                    f"{prior_snapshot['last_history_month']} (${model_miss:+.2f} vs Monte Carlo ${monte_carlo_miss:+.2f})"
                )

    avg_model_miss = round(total_model_miss / cumulative_comparisons, 2)
    avg_monte_carlo_miss = round(total_monte_carlo_miss / cumulative_comparisons, 2)
    avg_model_bias = round(total_model_bias / cumulative_comparisons, 2)
    summary = {
        "months_evaluated": months_evaluated,
        "total_comparisons": cumulative_comparisons,
        "avg_model_miss": avg_model_miss,
        "avg_monte_carlo_miss": avg_monte_carlo_miss,
        "avg_model_bias": avg_model_bias,
        "model_wins": model_wins,
    }

    latest_snapshot = ordered_snapshots[-1]
    print(
        f"Snapshot audit ({latest_snapshot['last_history_month']} actual ${float(latest_snapshot['actual_monthly_spend']):.2f}) -> "
        f"vs prior: {', '.join(latest_month_comparisons)}\n"
        f"Snapshot audit overall ({cumulative_comparisons} total comparisons across {months_evaluated} months) -> "
        f"Avg miss Model: ${avg_model_miss:.2f}/mo | Monte Carlo P50: ${avg_monte_carlo_miss:.2f}/mo | "
        f"Bias: ${avg_model_bias:+.2f}/mo | Model wins: {model_wins}/{cumulative_comparisons}"
    )

    windows_evaluated = len(ordered_snapshots) - 3
    if windows_evaluated < 1:
        return summary

    miss_3m_model = miss_3m_mc = bias_3m_model = 0.0
    wins_3m = band_hits = 0
    for idx in range(windows_evaluated):
        snap = ordered_snapshots[idx]
        actual_3m = sum(float(row["actual_monthly_spend"]) for row in ordered_snapshots[idx + 1 : idx + 4])
        mod_3m = float(snap["projected_next_3m"])
        mc_p50 = float(snap["monte_carlo_p50_3m"])
        miss_3m_model += abs(actual_3m - mod_3m)
        miss_3m_mc += abs(actual_3m - mc_p50)
        bias_3m_model += actual_3m - mod_3m
        if abs(actual_3m - mod_3m) < abs(actual_3m - mc_p50):
            wins_3m += 1
        if float(snap["monte_carlo_p10_3m"]) <= actual_3m <= float(snap["monte_carlo_p90_3m"]):
            band_hits += 1

    summary.update({
        "windows_evaluated": windows_evaluated,
        "avg_model_miss_3m": round(miss_3m_model / windows_evaluated, 2),
        "avg_monte_carlo_miss_3m": round(miss_3m_mc / windows_evaluated, 2),
        "avg_model_bias_3m": round(bias_3m_model / windows_evaluated, 2),
        "model_wins_3m": wins_3m,
        "band_hits_3m": band_hits,
        "band_hit_rate": round(band_hits / windows_evaluated, 4),
    })
    print(
        f"Matured 3m audit ({windows_evaluated} quarters) -> "
        f"Avg miss Model: ${summary['avg_model_miss_3m']:,.2f}/3m | Monte Carlo P50: ${summary['avg_monte_carlo_miss_3m']:,.2f}/3m | "
        f"Bias: ${summary['avg_model_bias_3m']:+,.2f}/3m | Model wins: {wins_3m}/{windows_evaluated} | "
        f"P10-P90 hits: {band_hits}/{windows_evaluated} ({summary['band_hit_rate'] * 100:.0f}%)"
    )
    return summary

def score_tuning_combination(rows_by_category, train_windows, split_by_goal_cadence, recent_weight):
    """Score one (split_by_goal_cadence, recent_weight) setting across rolling 3-month windows."""
    periods_tested = 0
    total_miss_sum = 0.0
    total_bias_sum = 0.0
    avg_category_miss_sum = 0.0
    median_category_miss_sum = 0.0

    for train_months in train_windows:
        results, _ = compare_3m_projections(
            rows_by_category,
            train_months=train_months,
            recent_weight=recent_weight,
            split_by_goal_cadence=split_by_goal_cadence,
        )
        if not results:
            continue

        actual_total = sum(row["actual_3m_monthly"] for row in results)
        projected_total = sum(row["proj_model_monthly"] for row in results)
        _, _, avg_cat_miss, median_cat_miss = avg_category_misses(results)

        periods_tested += 1
        total_miss_sum += abs(actual_total - projected_total)
        total_bias_sum += actual_total - projected_total
        avg_category_miss_sum += avg_cat_miss
        median_category_miss_sum += median_cat_miss

    if periods_tested == 0:
        return None

    return {
        "split_by_goal_cadence": split_by_goal_cadence,
        "recent_weight": recent_weight,
        "periods_tested": periods_tested,
        "avg_total_miss": round(total_miss_sum / periods_tested, 2),
        "avg_total_bias": round(total_bias_sum / periods_tested, 2),
        "avg_category_miss": round(avg_category_miss_sum / periods_tested, 2),
        "median_category_miss": round(median_category_miss_sum / periods_tested, 2),
    }

def tune_forecast_settings(rows_by_category, audit_summary, current_split, current_weight):
    """Compare parameter candidates across rolling 3m windows against active config and snapshot audit."""
    max_months = max(len(rows) for rows in rows_by_category.values())
    if max_months < 12:
        print("Forecast tuning -> need at least 12 months of history to evaluate parameter candidates")
        return None

    last_valid_train_months = max_months - 3
    train_windows = list(range(9, last_valid_train_months + 1, 3))

    active_split = bool(current_split)
    active_weight = float(current_weight)
    current_settings = (active_split, active_weight)
    setting_combinations = []
    for split_by_cadence in TUNING_CADENCE_OPTIONS:
        for recent_weight in TUNING_RECENT_WEIGHTS:
            combination = (bool(split_by_cadence), float(recent_weight))
            if combination not in setting_combinations:
                setting_combinations.append(combination)
    if current_settings not in setting_combinations:
        setting_combinations.append(current_settings)

    scored_combinations = []
    baseline = None
    for split_by_cadence, recent_weight in setting_combinations:
        scored = score_tuning_combination(rows_by_category, train_windows, split_by_cadence, recent_weight)
        if scored is not None:
            scored_combinations.append(scored)
            if (split_by_cadence, recent_weight) == current_settings:
                baseline = scored

    if not scored_combinations:
        print("Forecast tuning -> no valid category windows to evaluate")
        return None

    # Rank primarily by total monthly spend error to match snapshot-level accuracy, breaking ties by category error
    scored_combinations.sort(key=lambda row: (row["avg_total_miss"], row["avg_category_miss"], row["median_category_miss"]))
    lowest_miss_settings = scored_combinations[0]

    total_miss_improvement = round(baseline["avg_total_miss"] - lowest_miss_settings["avg_total_miss"], 2)
    category_miss_improvement = round(baseline["avg_category_miss"] - lowest_miss_settings["avg_category_miss"], 2)
    baseline_miss = baseline["avg_total_miss"]
    improvement_pct = total_miss_improvement / baseline_miss if baseline_miss > 0 else 0.0

    print(
        f"\nForecast tuning:\n"
        f"  Current     (split={str(baseline['split_by_goal_cadence']):<5}, weight={baseline['recent_weight']}) -> "
        f"Total miss: ${baseline['avg_total_miss']:,.2f}/mo | "
        f"Actual - forecast: ${baseline['avg_total_bias']:+,.2f}/mo | "
        f"Avg miss/category: ${baseline['avg_category_miss']:,.2f}\n"
        f"  Lowest miss (split={str(lowest_miss_settings['split_by_goal_cadence']):<5}, weight={lowest_miss_settings['recent_weight']}) -> "
        f"Total miss: ${lowest_miss_settings['avg_total_miss']:,.2f}/mo | "
        f"Actual - forecast: ${lowest_miss_settings['avg_total_bias']:+,.2f}/mo | "
        f"Avg miss/category: ${lowest_miss_settings['avg_category_miss']:,.2f} | "
        f"Improvement: ${total_miss_improvement:+,.2f}/mo ({improvement_pct * 100:+.1f}%)"
    )

    return {
        "baseline": baseline,
        "best": lowest_miss_settings,
        "total_miss_improvement": total_miss_improvement,
        "category_miss_improvement": category_miss_improvement,
        "candidates": scored_combinations,
    }

def plan_monthly_allocation(current_categories, forecast_categories, ready_to_assign):
    proj_by_key = {(r["category_group"], r["category_name"]): r["projected_next_3m"] for r in forecast_categories}
    pool = round(ready_to_assign, 2)
    rows = []

    for cat in current_categories:
        key = (cat["category_group"], cat["category_name"])
        proj_3m = round(proj_by_key.get(key, 0.0), 2)
        rollover = round(cat["balance"] - cat["budgeted"] - cat["activity"], 2)
        desired_budgeted = round(proj_3m - rollover, 2)
        min_budgeted = round(-(rollover + cat["activity"]), 2)
        is_monthly = is_monthly_goal(cat["goal_cadence"], cat["goal_cadence_frequency"])
        # Non-Dec annual (13/1) and semi-annual (1/6) follow YNAB's goal_under_funded target
        is_scheduled = (
            (cat["goal_cadence"] == ANNUAL_GOAL_CADENCE and cat["goal_target_month"] and cat["goal_target_month"][5:7] != "12")
            or (cat["goal_cadence"] == MONTHLY_GOAL_CADENCE and cat["goal_cadence_frequency"] == 6)
        )
        rows.append({
            **cat,
            "projected_next_3m": proj_3m,
            "rollover": rollover,
            "desired_budgeted": desired_budgeted,
            "min_budgeted": min_budgeted,
            "old_budgeted": cat["budgeted"],
            "new_budgeted": cat["budgeted"],
            "is_monthly": is_monthly,
            "is_scheduled": is_scheduled,
            "added_in_2a": 0.0,
            "pass_action": "no_change",
        })

    # Pass 1: Trim Monthly (1/1) only (negative budgeted allowed, capped at balance >= $0.00)
    for row in rows:
        if row["is_monthly"] and row["desired_budgeted"] < row["new_budgeted"]:
            trimmed_to = max(row["desired_budgeted"], row["min_budgeted"])
            if trimmed_to < row["new_budgeted"]:
                pool = round(pool + (row["new_budgeted"] - trimmed_to), 2)
                row["new_budgeted"] = round(trimmed_to, 2)
                row["pass_action"] = "trim"

    # Pass 2a: Cover negative balances first
    for row in rows:
        if pool <= 0:
            break
        bal = round(row["rollover"] + row["new_budgeted"] + row["activity"], 2)
        if bal < 0:
            added = round(min(-bal, pool), 2)
            row["new_budgeted"] = round(row["new_budgeted"] + added, 2)
            row["added_in_2a"] = added
            pool = round(pool - added, 2)
            row["pass_action"] = "cover_neg"

    # Pass 2b: Top up in YNAB display order until pool hits $0.00
    for row in rows:
        if pool <= 0:
            break
        if row["is_scheduled"]:
            needed = round(max(0.0, (row["goal_under_funded"] or 0.0) - row["added_in_2a"]), 2)
        else:
            needed = round(max(0.0, row["desired_budgeted"] - row["new_budgeted"]), 2)
        if needed > 0:
            added = round(min(needed, pool), 2)
            row["new_budgeted"] = round(row["new_budgeted"] + added, 2)
            pool = round(pool - added, 2)
            row["pass_action"] = "cover_neg+top_up" if row["pass_action"] == "cover_neg" else "top_up"

    for row in rows:
        row["delta"] = round(row["new_budgeted"] - row["old_budgeted"], 2)
        row["new_balance"] = round(row["rollover"] + row["new_budgeted"] + row["activity"], 2)

    return rows, round(ready_to_assign, 2), pool

def print_allocation_preview(allocation_plan, starting_ready_to_assign, ending_ready_to_assign):
    changed = [row for row in allocation_plan if row["delta"] != 0]
    print(
        f"\nRolling 3m allocation preview "
        f"(Ready to Assign: ${starting_ready_to_assign:,.2f} -> ${ending_ready_to_assign:,.2f}, "
        f"{len(changed)} changes):"
    )
    if not changed:
        print("  No allocation changes.")
        return
    for row in changed:
        print(
            f"  [{row['pass_action']:<16}] {row['category_group']} / {row['category_name']}: "
            f"${row['old_budgeted']:,.2f} -> ${row['new_budgeted']:,.2f} "
            f"(delta ${row['delta']:+,.2f}, new balance ${row['new_balance']:,.2f})"
        )

def apply_monthly_allocation(allocation_plan, month, plan_id="last-used"):
    changes = [row for row in allocation_plan if row["new_budgeted"] != row["old_budgeted"]]
    if not changes:
        print("No allocation changes to apply to YNAB.")
        return 0
    token = keyring.get_password("ynab", "api_token")
    if not token:
        raise ValueError("No YNAB token found in Credential Manager (service='ynab', username='api_token').")
    with ynab.ApiClient(ynab.Configuration(access_token=token)) as api_client:
        categories_api = ynab.CategoriesApi(api_client)
        for row in changes:
            body = ynab.PatchMonthCategoryWrapper(
                category=ynab.SaveMonthCategory(budgeted=currency_to_milliunits(row["new_budgeted"]))
            )
            categories_api.update_month_category(plan_id, month, row["category_id"], body)
    print(f"Applied {len(changes)} allocation update(s) to YNAB for {month.isoformat()}.")
    return len(changes)

def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="YNAB budget history, forecasting, and snapshot auditing pipeline.")
    parser.add_argument(
        "--backfill-snapshots", type=parse_month_arg, metavar="YYYY-MM",
        help="Rebuild forecast snapshots starting from YYYY-MM through the latest closed month.",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="Allow live YNAB allocation updates (blocked before 2027-01-01).",
    )
    return parser.parse_args(argv)

def main(argv=None):
    args = parse_args(argv)
    cutoff_month = shift_month(args.backfill_snapshots, -(MONTHS_TO_FETCH - 1)) if args.backfill_snapshots else None
    history_rows, current_ctx = fetch_budget_data(cutoff_month=cutoff_month)
    if not history_rows:
        print("No completed budget history rows found.")
        raise SystemExit

    if args.backfill_snapshots:
        ordered_snapshots = backfill_forecast_snapshots(history_rows, args.backfill_snapshots)
        latest_cutoff = get_cutoff_month().isoformat()
        tune_rows = group_by_category([row for row in history_rows if row["month"] >= latest_cutoff])
    else:
        rows_by_category = group_by_category(history_rows)
        last_history_month, _ = get_latest_month_spend(rows_by_category)
        active_split, active_weight = load_model_settings(last_history_month)
        existing_snapshots = load_forecast_snapshots()
        prior_snapshots = [existing_snapshots[m] for m in sorted(existing_snapshots) if m < last_history_month]
        ordered_snapshots, forecast_summary = run_forecast_snapshot_step(rows_by_category, prior_snapshots, active_split, active_weight)
        tune_rows = rows_by_category

        target_year = datetime.date.today().year - 1
        baseline_income = fetch_monthly_income_baseline(target_year)
        print(
            f"\nIncome baseline ({target_year}): ${baseline_income:,.2f}/mo | "
            f"Projected spend: ${forecast_summary['projected_monthly']:,.2f}/mo | "
            f"Gap: ${baseline_income - forecast_summary['projected_monthly']:+,.2f}/mo"
        )
        goals_by_key = {(g["category_group"], g["category_name"]): g for g in load_spending_goals()}
        projected_by_key = {
            (c["category_group"], c["category_name"]): c["projected_monthly"]
            for c in forecast_summary["categories"]
        }
        updated_goals = []
        current_categories = current_ctx["categories"] if current_ctx else []
        for cat in current_categories:
            if cat["category_name"] not in SPENDING_GOAL_CATEGORIES:
                continue
            key = (cat["category_group"], cat["category_name"])
            if key not in goals_by_key:
                seed_goal = monthly_goal_target(cat["goal_target"], cat["goal_cadence"], cat["goal_cadence_frequency"])
                if not seed_goal or seed_goal <= 0:
                    continue
                print(
                    f"  Goal ({cat['category_group']} / {cat['category_name']}): "
                    f"seeded at ${seed_goal:,.2f}/mo from YNAB target ({last_history_month})"
                )
                new_row = {
                    "category_group": cat["category_group"],
                    "category_name": cat["category_name"],
                    "current_goal": seed_goal,
                    "updated_for_month": last_history_month,
                }
                updated_goals.append(new_row)
                goals_by_key[key] = new_row
                continue
            goal = goals_by_key[key]
            if goal["updated_for_month"] == last_history_month:
                continue
            category_rows = rows_by_category.get(key)
            if not category_rows:
                continue
            window_months = 1 if is_monthly_goal(cat["goal_cadence"], cat["goal_cadence_frequency"]) else 3
            window_rows = category_rows[-window_months:]
            window_avg_spend = round(sum(row["activity"] * -1 for row in window_rows) / len(window_rows), 2)
            ceiling = projected_by_key.get(key, goal["current_goal"])
            new_goal, action = update_spending_goal(
                goal["current_goal"],
                window_avg_spend,
                baseline_income,
                forecast_summary["projected_monthly"],
                0.0,
                ceiling,
            )
            print(
                f"  Goal ({cat['category_group']} / {cat['category_name']}): "
                f"${goal['current_goal']:,.2f} -> ${new_goal:,.2f} [{action}, {len(window_rows)}m avg ${window_avg_spend:,.2f}/mo]"
            )
            new_row = {**goal, "current_goal": new_goal, "updated_for_month": last_history_month}
            updated_goals.append(new_row)
            goals_by_key[key] = new_row
        if updated_goals:
            save_spending_goals(updated_goals)

        if current_ctx is not None:
            active_goals_by_key = {k: v for k, v in goals_by_key.items() if k[1] in SPENDING_GOAL_CATEGORIES}
            alloc_forecasts = cap_forecasts_with_goals(forecast_summary["categories"], active_goals_by_key)
            alloc_plan, starting_ready_to_assign, ending_ready_to_assign = plan_monthly_allocation(
                current_ctx["categories"], alloc_forecasts, current_ctx["to_be_budgeted"]
            )
            print_allocation_preview(alloc_plan, starting_ready_to_assign, ending_ready_to_assign)
            if can_apply_to_ynab(args.apply):
                apply_monthly_allocation(alloc_plan, current_ctx["month"])

    audit_summary = audit_forecast_snapshots(ordered_snapshots)
    next_month = shift_month(parse_month_arg(ordered_snapshots[-1]["last_history_month"]), 1).strftime("%Y-%m")
    active_split, active_weight = load_model_settings(next_month)
    tune_forecast_settings(tune_rows, audit_summary, current_split=active_split, current_weight=active_weight)

if __name__ == "__main__":
    main()