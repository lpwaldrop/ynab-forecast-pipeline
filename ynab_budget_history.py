import argparse
import csv
import sqlite3
import datetime
import random
import keyring
import plotly.graph_objects as go
import ynab
from pathlib import Path
from statistics import median

# Settings
MONTHS_TO_FETCH = 18
RECENT_MONTHS = 6
TUNING_RECENT_WEIGHTS = (0.0, 0.25, 0.5, 0.75, 1.0)
TUNING_CADENCE_OPTIONS = (False, True)
SPIKE_THRESHOLD = 1.25
TARGET_BAND_PCT = 10
TARGET_BAND_COVERAGE = 0.80
SIMULATION_RUNS = 2000
SIMULATION_SEED = 42
EXCLUDED_CATEGORIES = []
EXCLUDED_GROUPS = ["Internal Master Category", "Credit Card Payments", "Savings Goals"]

# YNAB goal cadence codes
MONTHLY_GOAL_CADENCE = 1
ANNUAL_GOAL_CADENCE = 13

# Output files
SCRIPT_FOLDER = Path(__file__).resolve().parent
OUTPUT_FOLDER = SCRIPT_FOLDER.joinpath("outputs")

# Remove these constants
HISTORY_FILENAME = f"ynab_budget_history_{MONTHS_TO_FETCH}m.csv"
SUMMARY_FILENAME = f"ynab_category_summary_{MONTHS_TO_FETCH}m.csv"
CHART_FILENAME = f"ynab_category_summary_{MONTHS_TO_FETCH}m.html"
BACKTEST_FILENAME = "ynab_backtest_3m.csv"
FORECAST_FILENAME = "ynab_forecast_3m.csv"
SIMULATION_FILENAME = "ynab_montecarlo_3m.csv"
SNAPSHOTS_FILENAME = "ynab_forecast_snapshots.csv"

# Replace output file constants with a database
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

# Replace write_csv with write_db later 
def write_csv(filename, rows):
    if not rows:
        return
    OUTPUT_FOLDER.mkdir(exist_ok=True)
    path = OUTPUT_FOLDER.joinpath(filename)
    with path.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)

def write_db(table_name, rows, conflict_column):
    if not rows:
        return
    columns = list(rows[0].keys())
    col_list = ", ".join(columns)
    placeholders = ", ".join(f":{col}" for col in columns)
    updates = ", ".join(f"{col} = excluded.{col}" for col in columns if col != conflict_column)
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

def get_monthly_target(goal_target, goal_cadence):
    if goal_target:
        if goal_cadence == MONTHLY_GOAL_CADENCE:
            return round(goal_target, 2)
        if goal_cadence == ANNUAL_GOAL_CADENCE:
            return round(goal_target / 12.0, 2)
    return None

def project_monthly_spend(category_rows, recent_weight, split_by_goal_cadence):
    # Use recent average for monthly goals when cadence splitting is enabled
    if split_by_goal_cadence and category_rows[-1]["goal_cadence"] == MONTHLY_GOAL_CADENCE:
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
def export_budget_history(cutoff_month=None):
    token = keyring.get_password("ynab", "api_token")
    if not token:
        raise ValueError("No YNAB token found in Credential Manager (service='ynab', username='api_token').")
    plan_id = "last-used"

    cutoff_month = cutoff_month or get_cutoff_month()
    current_month = datetime.date.today().replace(day=1)
    configuration = ynab.Configuration(access_token=token)

    rows = []
    with ynab.ApiClient(configuration) as api_client:
        # Fetch the full plan in 1 API call instead of 19 separate month calls
        plan_response = ynab.PlansApi(api_client).get_plan_by_id(plan_id)

        # YNAB leaves category_group_name blank on monthly categories, so look it up by group ID
        group_names = {}
        for group in plan_response.data.plan.category_groups:
            group_names[group.id] = group.name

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
                        "goal_target": milliunits_to_currency(category.goal_target),
                        "goal_under_funded": milliunits_to_currency(category.goal_under_funded),
                        "goal_overall_funded": milliunits_to_currency(category.goal_overall_funded),
                        "goal_overall_left": milliunits_to_currency(category.goal_overall_left),
                    }
                )

    write_csv(HISTORY_FILENAME, rows)
    return rows

def group_by_category(history_rows):
    rows_by_category = {}
    for row in history_rows:
        category_key = (row["category_group"], row["category_name"])
        if category_key not in rows_by_category:
            rows_by_category[category_key] = []
        rows_by_category[category_key].append(row)
    return rows_by_category

def summarize_categories(rows_by_category):
    category_summaries = []
    for category_key in sorted(rows_by_category.keys()):
        category_group, category_name = category_key
        category_rows = rows_by_category[category_key]
        months_count = len(category_rows)

        # Use the most recent month in the export for the category's current goal settings
        latest = category_rows[-1]
        goal_cadence = latest["goal_cadence"]
        goal_target = latest["goal_target"]
        monthly_target = get_monthly_target(goal_target, goal_cadence)

        total_spent = 0.0
        total_budgeted = 0.0
        overfunded_months = 0
        max_overfunded = 0.0
        budgeted_spikes = 0
        for row in category_rows:
            # YNAB stores spending as negative activity (and refunds as positive), so flip the sign
            total_spent += (row["activity"] * -1)
            total_budgeted += row["budgeted"]

            if row["goal_overall_funded"] is not None and row["goal_target"] is not None:
                overfunded = round((row["goal_overall_funded"] - row["goal_target"]), 2)
                if overfunded > 0:
                    overfunded_months += 1
                    if overfunded > max_overfunded:
                        max_overfunded = overfunded

            if monthly_target and row["budgeted"] > (SPIKE_THRESHOLD * monthly_target):
                budgeted_spikes += 1

        avg_monthly_spent = round((total_spent / months_count), 2)
        avg_monthly_budgeted = round((total_budgeted / months_count), 2)

        recent_month_rows = category_rows[-RECENT_MONTHS:]
        recent_months_spent = sum((row["activity"] * -1) for row in recent_month_rows)
        avg_recent_months_spent = round((recent_months_spent / len(recent_month_rows)), 2)

        trend_vs_long_pct = None
        if avg_monthly_spent > 0:
            trend_vs_long_pct = round(((avg_recent_months_spent - avg_monthly_spent) / avg_monthly_spent) * 100, 1)

        pct_vs_target = None
        if monthly_target:
            pct_vs_target = round(((avg_monthly_spent - monthly_target) / monthly_target) * 100, 1)

        category_summaries.append(
            {
                "category_group": category_group,
                "category_name": category_name,
                "hidden": latest["hidden"],
                "months_count": months_count,
                "goal_type": latest["goal_type"],
                "goal_cadence": goal_cadence,
                "goal_target": goal_target,
                "monthly_target": monthly_target,
                "avg_monthly_budgeted": avg_monthly_budgeted,
                "avg_monthly_spent": avg_monthly_spent,
                f"avg_recent_{RECENT_MONTHS}m_spent": avg_recent_months_spent,
                f"trend_vs_{MONTHS_TO_FETCH}m_pct": trend_vs_long_pct,
                "pct_vs_target": pct_vs_target,
                "overfunded_months": overfunded_months,
                "max_overfunded": max_overfunded,
                "budgeted_spikes": budgeted_spikes,
            }
        )

    write_csv(SUMMARY_FILENAME, category_summaries)
    return category_summaries

def plot_category_summary(category_summaries):
    # Keep only categories with a monthly or annual target
    targeted_categories = [row for row in category_summaries if row["pct_vs_target"] is not None]

    # Sort ascending so the biggest overspenders appear at the top of the horizontal bar chart
    targeted_categories.sort(key=lambda row: row["pct_vs_target"])

    category_names = []
    pct_values = []
    bar_colors = []
    hover_texts = []
    for row in targeted_categories:
        pct = row["pct_vs_target"]
        category_names.append(row["category_name"])
        pct_values.append(pct)
        if pct > TARGET_BAND_PCT:
            bar_colors.append("indianred")
        elif pct < -TARGET_BAND_PCT:
            bar_colors.append("skyblue")
        else:
            bar_colors.append("mediumseagreen")

        hover_texts.append(
            f"<b>{row['category_name']}</b> ({row['category_group']})<br>"
            f"Monthly Target: ${row['monthly_target']:.2f}<br>"
            f"Avg Monthly Spent ({MONTHS_TO_FETCH}m): ${row['avg_monthly_spent']:.2f}<br>"
            f"Last {RECENT_MONTHS}m Avg Spent: ${row[f'avg_recent_{RECENT_MONTHS}m_spent']:.2f}<br>"
            f"% vs. Overall {MONTHS_TO_FETCH}m Target: {pct:+.1f}%<br>"
            f"Budgeted Spikes: {row['budgeted_spikes']}<br>"
            f"Overfunded Months: {row['overfunded_months']}"
        )

    fig = go.Figure(
        go.Bar(
            x=pct_values,
            y=category_names,
            orientation="h",
            marker_color=bar_colors,
            hovertext=hover_texts,
            hoverinfo="text",
        )
    )

    for x in (-TARGET_BAND_PCT, TARGET_BAND_PCT):
        fig.add_vline(x, line_color="green", line_dash="dash", line_width=1, annotation_text=f"{x}%", annotation_position="bottom", annotation_font_color="green")
    fig.add_vline(x=0, line_color="black", line_width=1)

    fig.update_layout(
        title={
            "text": f"{MONTHS_TO_FETCH}-Month Average Spend vs. Goal Target (%)",
            "x": 0.5,
            "xref": "paper",
            "xanchor": "center",
        },
        xaxis_title="% Difference vs. Monthly Target",
        height=max(600, (len(targeted_categories) * 24)),
        template="plotly_white",
        showlegend=False,
    )

    OUTPUT_FOLDER.mkdir(exist_ok=True)
    chart_path = OUTPUT_FOLDER.joinpath(CHART_FILENAME)
    fig.write_html(chart_path)

def backtest_last_3_months(rows_by_category, recent_weight, split_by_goal_cadence):
    # Test the projection formula using earlier months to predict the last 3 completed months
    results, _ = compare_3m_projections(
        rows_by_category, recent_weight=recent_weight, split_by_goal_cadence=split_by_goal_cadence
    )

    results.sort(key=lambda row: abs(row["miss_model"]), reverse=True)
    write_csv(BACKTEST_FILENAME, results)

    if results:
        avg_miss_long, avg_miss_recent, avg_miss_model, median_miss_model = avg_category_misses(results)
        print(
            f"\nBacktest avg miss/category -> Long Avg: ${avg_miss_long:.2f} | "
            f"{RECENT_MONTHS}m Avg: ${avg_miss_recent:.2f} | Model: ${avg_miss_model:.2f} (Median: ${median_miss_model:.2f})"
        )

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
    write_csv(FORECAST_FILENAME, forecasts)

    print(f"\nForecast total spend (next 3m) -> ${total_3m:,.2f} (${total_monthly:,.2f}/mo)")
    return {
        "run_date": run_date,
        "projected_monthly": round(total_monthly, 2),
        "projected_next_3m": round(total_3m, 2),
    }

def walk_forward_validate_3m(rows_by_category, recent_weight, split_by_goal_cadence):
    # Test the projection formula across multiple 3-month periods (9m, 12m, and 15m training)
    periods_tested = 0
    total_long = 0.0
    total_recent = 0.0
    total_model = 0.0

    for train_months in range(9, (MONTHS_TO_FETCH - 2), 3):
        results, test_window_dates = compare_3m_projections(
            rows_by_category,
            train_months=train_months,
            recent_weight=recent_weight,
            split_by_goal_cadence=split_by_goal_cadence,
        )
        if not results:
            continue

        avg_miss_long, avg_miss_recent, avg_miss_model, median_miss_model = avg_category_misses(results)
        periods_tested += 1
        total_long += avg_miss_long
        total_recent += avg_miss_recent
        total_model += avg_miss_model
        print(
            f"\nWalk-forward {test_window_dates} ({train_months:>2}m train) -> "
            f"Long: ${avg_miss_long:.2f} | {RECENT_MONTHS}m: ${avg_miss_recent:.2f} | Model: ${avg_miss_model:.2f} (Median: ${median_miss_model:.2f})"
        )

    if periods_tested:
        overall_long = total_long / periods_tested
        overall_recent = total_recent / periods_tested
        overall_model = total_model / periods_tested
        print(
            f"{'\nWalk-forward overall avg':<44} -> "
            f"Long: ${overall_long:.2f} | {RECENT_MONTHS}m: ${overall_recent:.2f} | Model: ${overall_model:.2f}"
        )

def monte_carlo_forecast(rows_by_category):
    total_summary, category_risks = simulate_3m_spend(rows_by_category)

    write_csv(SIMULATION_FILENAME, category_risks)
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

    snapshots_by_month = load_forecast_snapshots()
    snapshots_by_month[last_history_month] = snapshot
    ordered_snapshots = [snapshots_by_month[month] for month in sorted(snapshots_by_month)]
    write_csv(SNAPSHOTS_FILENAME, ordered_snapshots)
    write_db("forecast_snapshots", [snapshot], "last_history_month")
    print(f"\nSaved forecast snapshot ({last_history_month}) -> {SNAPSHOTS_FILENAME} ({len(ordered_snapshots)} total)")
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
        if tuning and tuning["tuning_triggered"] and tuning["total_miss_improvement"] > 0:
            active_split = tuning["best"]["split_by_goal_cadence"]
            active_weight = tuning["best"]["recent_weight"]

    save_model_settings(active_split, active_weight, last_history_month, updated_at=run_date)

    forecast_summary = forecast_next_3_months(
        rows_by_category, recent_weight=active_weight, split_by_goal_cadence=active_split, run_date=run_date
    )
    monte_carlo_summary = monte_carlo_forecast(rows_by_category)
    return save_forecast_snapshot(
        forecast_summary, monte_carlo_summary, last_history_month, actual_monthly_spend,
    )

def backfill_forecast_snapshots(history_rows, start_month):
    """Rebuild monthly forecast snapshots from start_month through the latest closed month."""
    OUTPUT_FOLDER.joinpath(SNAPSHOTS_FILENAME).unlink(missing_ok=True)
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
            ordered_snapshots = run_forecast_snapshot_step(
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

    tuning_triggered = None
    if audit_summary and "windows_evaluated" in audit_summary:
        miss_triggered = audit_summary["avg_model_miss_3m"] > audit_summary["avg_monte_carlo_miss_3m"]
        band_triggered = audit_summary["band_hit_rate"] < TARGET_BAND_COVERAGE
        tuning_triggered = miss_triggered or band_triggered
        trigger_detail = (
            f"3m Model ${audit_summary['avg_model_miss_3m']:,.2f} vs MC ${audit_summary['avg_monte_carlo_miss_3m']:,.2f}, "
            f"P10-P90 {audit_summary['band_hit_rate'] * 100:.0f}%"
        )
        trigger_status = f"triggered ({trigger_detail})" if tuning_triggered else f"not triggered ({trigger_detail})"
    else:
        trigger_status = "pending 3 closed months"

    print(
        f"\nForecast tuning ({trigger_status}):\n"
        f"  Current     (split={str(baseline['split_by_goal_cadence']):<5}, weight={baseline['recent_weight']}) -> "
        f"Total miss: ${baseline['avg_total_miss']:,.2f}/mo | "
        f"Actual - forecast: ${baseline['avg_total_bias']:+,.2f}/mo | "
        f"Avg miss/category: ${baseline['avg_category_miss']:,.2f}\n"
        f"  Lowest miss (split={str(lowest_miss_settings['split_by_goal_cadence']):<5}, weight={lowest_miss_settings['recent_weight']}) -> "
        f"Total miss: ${lowest_miss_settings['avg_total_miss']:,.2f}/mo | "
        f"Actual - forecast: ${lowest_miss_settings['avg_total_bias']:+,.2f}/mo | "
        f"Avg miss/category: ${lowest_miss_settings['avg_category_miss']:,.2f} | "
        f"Improvement: ${total_miss_improvement:+,.2f}/mo"
    )

    return {
        "baseline": baseline,
        "best": lowest_miss_settings,
        "total_miss_improvement": total_miss_improvement,
        "category_miss_improvement": category_miss_improvement,
        "tuning_triggered": tuning_triggered,
        "candidates": scored_combinations,
    }

def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="YNAB budget history, forecasting, and snapshot auditing pipeline.")
    parser.add_argument(
        "--backfill-snapshots", type=parse_month_arg, metavar="YYYY-MM",
        help="Rebuild forecast snapshots starting from YYYY-MM through the latest closed month.",
    )
    return parser.parse_args(argv)

def main(argv=None):
    args = parse_args(argv)
    cutoff_month = shift_month(args.backfill_snapshots, -(MONTHS_TO_FETCH - 1)) if args.backfill_snapshots else None
    history_rows = export_budget_history(cutoff_month=cutoff_month)
    if not history_rows:
        print("No completed budget history rows found.")
        raise SystemExit

    if args.backfill_snapshots:
        ordered_snapshots = backfill_forecast_snapshots(history_rows, args.backfill_snapshots)
        latest_cutoff = get_cutoff_month().isoformat()
        tune_rows = group_by_category([row for row in history_rows if row["month"] >= latest_cutoff])
    else:
        rows_by_category = group_by_category(history_rows)
        category_summaries = summarize_categories(rows_by_category)
        plot_category_summary(category_summaries)
        last_history_month, _ = get_latest_month_spend(rows_by_category)
        active_split, active_weight = load_model_settings(last_history_month)
        backtest_last_3_months(rows_by_category, recent_weight=active_weight, split_by_goal_cadence=active_split)
        walk_forward_validate_3m(rows_by_category, recent_weight=active_weight, split_by_goal_cadence=active_split)
        existing_snapshots = load_forecast_snapshots()
        prior_snapshots = [existing_snapshots[m] for m in sorted(existing_snapshots) if m < last_history_month]
        ordered_snapshots = run_forecast_snapshot_step(rows_by_category, prior_snapshots, active_split, active_weight)
        tune_rows = rows_by_category

    audit_summary = audit_forecast_snapshots(ordered_snapshots)
    next_month = shift_month(parse_month_arg(ordered_snapshots[-1]["last_history_month"]), 1).strftime("%Y-%m")
    active_split, active_weight = load_model_settings(next_month)
    tune_forecast_settings(tune_rows, audit_summary, current_split=active_split, current_weight=active_weight)

if __name__ == "__main__":
    main()