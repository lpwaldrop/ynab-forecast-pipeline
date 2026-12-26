import datetime
import random
from statistics import median
from collections import defaultdict
from allocator import is_monthly_goal
from storage import (
    DEFAULT_RECENT_WEIGHT,
    DEFAULT_SPLIT_BY_GOAL_CADENCE,
    delete_db,
    load_model_settings,
    save_forecast_snapshot,
    save_model_settings,
)
from ynab_client import MONTHS_TO_FETCH, parse_month_arg, shift_month

# Forecasting, simulation & tuning settings
RECENT_MONTHS = 6
TUNING_RECENT_WEIGHTS = (0.0, 0.25, 0.5, 0.75, 1.0)
TUNING_CADENCE_OPTIONS = (False, True)
MIN_TUNING_IMPROVEMENT_PCT = 0.05
SIMULATION_RUNS = 10000
SIMULATION_SEED = 42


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

# Group flat monthly rows by (category_group, category_name); return a plain dict so missing keys raise KeyError
def group_by_category(history_rows):
    rows_by_category = defaultdict(list)
    for row in history_rows:
        category_key = (row["category_group"], row["category_name"])
        rows_by_category[category_key].append(row)
    return dict(rows_by_category)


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


def run_forecast_snapshot_step(rows_by_category, prior_snapshots, split_by_goal_cadence, recent_weight, run_date=None):
    """Audit prior snapshots, adjust weights if triggered, forecast 3m, and save the snapshot."""
    last_history_month, actual_monthly_spend = get_latest_month_spend(rows_by_category)

    snapshots_for_audit = list(prior_snapshots) + [
        {"last_history_month": last_history_month, "actual_monthly_spend": actual_monthly_spend}
    ]
    audit_summary = audit_forecast_snapshots(snapshots_for_audit)
    if audit_summary and "windows_evaluated" in audit_summary:
        tuning = tune_forecast_settings(rows_by_category, audit_summary, current_split=split_by_goal_cadence, current_weight=recent_weight)
        if tuning:
            baseline_miss = tuning["baseline"]["avg_total_miss"]
            improvement_pct = tuning["total_miss_improvement"] / baseline_miss if baseline_miss > 0 else 0.0
            if improvement_pct >= MIN_TUNING_IMPROVEMENT_PCT:
                split_by_goal_cadence = tuning["best"]["split_by_goal_cadence"]
                recent_weight = tuning["best"]["recent_weight"]

    save_model_settings(split_by_goal_cadence, recent_weight, last_history_month, updated_at=run_date)

    forecast_summary = forecast_next_3_months(
        rows_by_category, recent_weight=recent_weight, split_by_goal_cadence=split_by_goal_cadence, run_date=run_date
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

    split_by_goal_cadence, recent_weight = DEFAULT_SPLIT_BY_GOAL_CADENCE, DEFAULT_RECENT_WEIGHT
    save_model_settings(
        split_by_goal_cadence,
        recent_weight,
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
                rows_by_category, ordered_snapshots, split_by_goal_cadence, recent_weight, run_date=as_of_str
            )
            split_by_goal_cadence, recent_weight = load_model_settings(as_of_month.strftime("%Y-%m"))
        target_month = shift_month(target_month, 1)

    return ordered_snapshots


def audit_forecast_snapshots(ordered_snapshots):
    """Score closed months against prior snapshots and evaluate matured 3-month windows."""
    months_evaluated = len(ordered_snapshots) - 1
    if months_evaluated < 1:
        return None

    # Running totals accumulated across every evaluated month in ordered_snapshots
    cumulative_comparisons = 0
    model_wins = 0
    total_model_miss = 0.0
    total_monte_carlo_miss = 0.0
    total_model_bias = 0.0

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
    return summary


def print_audit_summary(audit_summary):
    if audit_summary is None:
        return
    print(
        f"Snapshot audit overall ({audit_summary['total_comparisons']} total comparisons across {audit_summary['months_evaluated']} months) -> "
        f"Avg miss Model: ${audit_summary['avg_model_miss']:,.2f}/mo | Monte Carlo P50: ${audit_summary['avg_monte_carlo_miss']:,.2f}/mo | "
        f"Actual - forecast: ${audit_summary['avg_model_bias']:+,.2f}/mo | Model wins: {audit_summary['model_wins']}/{audit_summary['total_comparisons']}"
    )
    if "windows_evaluated" in audit_summary:
        windows_evaluated = audit_summary["windows_evaluated"]
        print(
            f"Matured 3m audit ({windows_evaluated} rolling 3m windows) -> "
            f"Avg miss Model: ${audit_summary['avg_model_miss_3m']:,.2f}/3m | Monte Carlo P50: ${audit_summary['avg_monte_carlo_miss_3m']:,.2f}/3m | "
            f"Actual - forecast: ${audit_summary['avg_model_bias_3m']:+,.2f}/3m | Model wins: {audit_summary['model_wins_3m']}/{windows_evaluated} | "
            f"P10-P90 hits: {audit_summary['band_hits_3m']}/{windows_evaluated} ({audit_summary['band_hit_rate'] * 100:.0f}%)"
        )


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
        return None

    # Rank primarily by total monthly spend error to match snapshot-level accuracy, breaking ties by category error
    scored_combinations.sort(key=lambda row: (row["avg_total_miss"], row["avg_category_miss"], row["median_category_miss"]))
    lowest_miss_settings = scored_combinations[0]

    total_miss_improvement = round(baseline["avg_total_miss"] - lowest_miss_settings["avg_total_miss"], 2)
    category_miss_improvement = round(baseline["avg_category_miss"] - lowest_miss_settings["avg_category_miss"], 2)

    return {
        "baseline": baseline,
        "best": lowest_miss_settings,
        "total_miss_improvement": total_miss_improvement,
        "category_miss_improvement": category_miss_improvement,
        "candidates": scored_combinations,
    }


def print_tuning_summary(tuning_result):
    if tuning_result is None:
        return
    baseline = tuning_result["baseline"]
    lowest_miss_settings = tuning_result["best"]
    total_miss_improvement = tuning_result["total_miss_improvement"]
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
