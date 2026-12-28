import argparse
import datetime
from allocator import (
    LIVE_UPDATE_START_DATE,
    can_apply_to_ynab,
    cap_forecasts_with_goals,
    check_affordability,
    is_monthly_goal,
    monthly_goal_target,
    plan_monthly_allocation,
    print_affordability_result,
    print_allocation_preview,
    update_spending_goal,
)
from forecast import (
    audit_forecast_snapshots,
    backfill_forecast_snapshots,
    forecast_next_3_months,
    get_latest_month_spend,
    group_by_category,
    print_audit_summary,
    print_tuning_summary,
    run_forecast_snapshot_step,
    tune_forecast_settings,
)
from hub import run_hub
from storage import (
    DB_FILENAME,
    load_forecast_snapshots,
    load_model_settings,
    load_spending_goals,
    save_spending_goals,
)
from ynab_client import (
    MONTHS_TO_FETCH,
    apply_monthly_allocation,
    fetch_budget_data,
    fetch_monthly_income_baseline,
    get_cutoff_month,
    parse_month_arg,
    shift_month,
)

# Opt-in categories for dynamic spending-goal tracking
SPENDING_GOAL_CATEGORIES = ["Shopping", "Eating Out", "Groceries"]


def parse_arguments(argv=None):
    parser = argparse.ArgumentParser()
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--backfill-snapshots", type=parse_month_arg, metavar="YYYY-MM",
    )
    mode_group.add_argument(
        "--apply", action="store_true",
    )
    mode_group.add_argument(
        "--check-purchase", nargs=2, metavar=("CATEGORY", "AMOUNT"),
    )
    mode_group.add_argument(
        "--hub", action="store_true",
    )
    return parser.parse_args(argv)


def build_affordability_context(rows_by_category, current_month_context, split_by_goal_cadence, recent_weight):
    forecast_summary = forecast_next_3_months(
        rows_by_category,
        recent_weight=recent_weight,
        split_by_goal_cadence=split_by_goal_cadence,
    )
    target_year = datetime.date.today().year - 1
    baseline_income = fetch_monthly_income_baseline(target_year)
    income_gap = round(baseline_income - forecast_summary["projected_monthly"], 2)
    goals_by_key = {(goal["category_group"], goal["category_name"]): goal for goal in load_spending_goals()}
    active_goals_by_key = {key: goal for key, goal in goals_by_key.items() if key[1] in SPENDING_GOAL_CATEGORIES}
    capped_forecasts = cap_forecasts_with_goals(forecast_summary["categories"], active_goals_by_key)
    limit_by_key = {(row["category_group"], row["category_name"]): row["projected_next_3m"] for row in capped_forecasts}
    current_categories = current_month_context["categories"] if current_month_context else []
    return current_categories, limit_by_key, income_gap


def main():
    arguments = parse_arguments()
    cutoff_month = (
        shift_month(arguments.backfill_snapshots, -(MONTHS_TO_FETCH - 1)) 
        if arguments.backfill_snapshots 
        else get_cutoff_month()
    )
    history_rows, current_month_context = fetch_budget_data(cutoff_month=cutoff_month)
    if not history_rows:
        print("No completed budget history rows found.")
        raise SystemExit

    if arguments.backfill_snapshots:
        ordered_snapshots = backfill_forecast_snapshots(history_rows, arguments.backfill_snapshots)
        print(f"\nBackfilled {len(ordered_snapshots)} forecast snapshots -> {DB_FILENAME}")
        latest_cutoff = get_cutoff_month().isoformat()
        tune_rows = group_by_category([row for row in history_rows if row["month"] >= latest_cutoff])
    else:
        rows_by_category = group_by_category(history_rows)
        last_history_month, _ = get_latest_month_spend(rows_by_category)
        split_by_goal_cadence, recent_weight = load_model_settings(last_history_month)

        if arguments.check_purchase:
            category_name, amount_str = arguments.check_purchase
            amount = float(amount_str)
            current_categories, limit_by_key, income_gap = build_affordability_context(
                rows_by_category, current_month_context, split_by_goal_cadence, recent_weight
            )
            match = next((cat for cat in current_categories if cat["category_name"].lower() == category_name.lower()), None)
            if match is None:
                print(f"Category not found: {category_name}")
                raise SystemExit(1)
            limit_3m = limit_by_key.get((match["category_group"], match["category_name"]), 0.0)
            result = check_affordability(match, limit_3m, amount, income_gap)
            print_affordability_result(result)
            return

        if arguments.hub:
            current_categories, limit_by_key, income_gap = build_affordability_context(
                rows_by_category, current_month_context, split_by_goal_cadence, recent_weight
            )
            run_hub(current_categories, limit_by_key, income_gap, SPENDING_GOAL_CATEGORIES)
            return

        existing_snapshots = load_forecast_snapshots()
        prior_snapshots = [existing_snapshots[m] for m in sorted(existing_snapshots) if m < last_history_month]
        ordered_snapshots, forecast_summary = run_forecast_snapshot_step(rows_by_category, prior_snapshots, split_by_goal_cadence, recent_weight)
        latest_snapshot = ordered_snapshots[-1]
        print(
            f"\nForecast total spend (next 3m) -> "
            f"${latest_snapshot['projected_next_3m']:,.2f} (${latest_snapshot['projected_monthly']:,.2f}/mo)\n"
            f"Monte Carlo 3m spend ({latest_snapshot['monte_carlo_runs']} runs) -> "
            f"P10: ${latest_snapshot['monte_carlo_p10_3m']:,.2f} | "
            f"P50: ${latest_snapshot['monte_carlo_p50_3m']:,.2f} | "
            f"P90: ${latest_snapshot['monte_carlo_p90_3m']:,.2f}\n"
            f"Saved forecast snapshot ({latest_snapshot['last_history_month']}) -> {DB_FILENAME} ({len(ordered_snapshots)} total)"
        )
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
        current_categories = current_month_context["categories"] if current_month_context else []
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
                    "previous_goal": None,
                    "current_goal": seed_goal,
                    "updated_for_month": last_history_month,
                }
                updated_goals.append(new_row)
                goals_by_key[key] = new_row
                continue
            goal = goals_by_key[key]
            if goal["updated_for_month"] == last_history_month:
                starting_goal = goal["previous_goal"]
                if starting_goal is None:
                    continue
            else:
                starting_goal = goal["current_goal"]
            category_rows = rows_by_category.get(key)
            if not category_rows:
                continue
            window_months = 1 if is_monthly_goal(cat["goal_cadence"], cat["goal_cadence_frequency"]) else 3
            window_rows = category_rows[-window_months:]
            window_avg_spend = round(sum(row["activity"] * -1 for row in window_rows) / len(window_rows), 2)
            ceiling = projected_by_key.get(key, starting_goal)
            new_goal, action = update_spending_goal(
                starting_goal,
                window_avg_spend,
                baseline_income,
                forecast_summary["projected_monthly"],
                0.0,
                ceiling,
            )
            print(
                f"  Goal ({cat['category_group']} / {cat['category_name']}): "
                f"${starting_goal:,.2f} -> ${new_goal:,.2f} [{action}, {len(window_rows)}m avg ${window_avg_spend:,.2f}/mo]"
            )
            new_row = {
                **goal,
                "previous_goal": starting_goal,
                "current_goal": new_goal,
                "updated_for_month": last_history_month,
            }
            updated_goals.append(new_row)
            goals_by_key[key] = new_row
        if updated_goals:
            save_spending_goals(updated_goals)

        if current_month_context is not None:
            active_goals_by_key = {k: v for k, v in goals_by_key.items() if k[1] in SPENDING_GOAL_CATEGORIES}
            alloc_forecasts = cap_forecasts_with_goals(forecast_summary["categories"], active_goals_by_key)
            alloc_plan, starting_ready_to_assign, ending_ready_to_assign = plan_monthly_allocation(
                current_month_context["categories"], alloc_forecasts, current_month_context["to_be_budgeted"]
            )
            print_allocation_preview(alloc_plan, starting_ready_to_assign, ending_ready_to_assign)
            if can_apply_to_ynab(arguments.apply):
                applied_count = apply_monthly_allocation(alloc_plan, current_month_context["month"])
                if applied_count == 0:
                    print("No allocation changes to apply to YNAB.")
                else:
                    print(f"Applied {applied_count} allocation update(s) to YNAB for {current_month_context['month'].isoformat()}.")
            elif arguments.apply:
                print(f"Dry run: live YNAB updates are blocked before {LIVE_UPDATE_START_DATE.isoformat()}.")

    audit_summary = audit_forecast_snapshots(ordered_snapshots)
    print_audit_summary(audit_summary)
    next_month = shift_month(parse_month_arg(ordered_snapshots[-1]["last_history_month"]), 1).strftime("%Y-%m")
    split_by_goal_cadence, recent_weight = load_model_settings(next_month)
    tuning_result = tune_forecast_settings(tune_rows, current_split=split_by_goal_cadence, current_weight=recent_weight)
    print_tuning_summary(tuning_result)


if __name__ == "__main__":
    main()
