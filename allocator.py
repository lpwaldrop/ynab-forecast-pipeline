import datetime

# YNAB goal cadence codes
MONTHLY_GOAL_CADENCE = 1
ANNUAL_GOAL_CADENCE = 13

# Earliest date live YNAB write calls are allowed
LIVE_UPDATE_START_DATE = datetime.date(2027, 1, 1)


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
