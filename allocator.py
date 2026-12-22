import datetime
import math

from ynab_client import shift_month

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


def check_affordability(category, limit_3m, amount, income_gap, today=None):
    today = today or datetime.date.today()
    amount = round(float(amount), 2)
    limit_3m = round(float(limit_3m), 2)
    normal_remaining_2m = round(limit_3m * (2.0 / 3.0), 2)
    category_remaining_after = round(category["balance"] - amount, 2)
    shortfall = round(max(0.0, normal_remaining_2m - category_remaining_after), 2)
    income_gap = round(float(income_gap), 2)
    monthly_available = round(max(0.0, income_gap), 2)

    income_ok = income_gap > 0
    category_ok = category_remaining_after >= normal_remaining_2m
    can_afford = income_ok and category_ok

    reasons = []
    if not income_ok:
        reasons.append(f"income gap is ${income_gap:+,.2f}/mo (projected spend meets or exceeds income)")
    if not category_ok:
        reasons.append(
            f"remaining balance ${category_remaining_after:,.2f} is below 2-month normal spend "
            f"${normal_remaining_2m:,.2f} (short ${shortfall:,.2f})"
        )

    months_needed = None
    target_date = None
    if not can_afford and monthly_available > 0:
        months_needed = math.ceil(amount / monthly_available)
        target_date = shift_month(today.replace(day=1), months_needed).isoformat()

    return {
        "category_group": category["category_group"],
        "category_name": category["category_name"],
        "amount": amount,
        "limit_3m": limit_3m,
        "balance": round(float(category["balance"]), 2),
        "normal_remaining_2m": normal_remaining_2m,
        "category_remaining_after": category_remaining_after,
        "shortfall": shortfall,
        "income_gap": income_gap,
        "monthly_available": monthly_available,
        "can_afford": can_afford,
        "reasons": reasons,
        "target_amount": None if can_afford else amount,
        "months_needed": months_needed,
        "target_date": target_date,
    }


def print_affordability_result(result):
    verdict = "YES" if result["can_afford"] else "NO"
    print(f"\nPurchase check: {result['category_group']} / {result['category_name']} — ${result['amount']:,.2f} -> {verdict}")
    print(
        f"  Balance: ${result['balance']:,.2f} -> ${result['category_remaining_after']:,.2f} after purchase "
        f"(2m normal spend: ${result['normal_remaining_2m']:,.2f}, 3m limit: ${result['limit_3m']:,.2f})"
    )
    print(f"  Income gap: ${result['income_gap']:+,.2f}/mo")
    if result["can_afford"]:
        return
    for reason in result["reasons"]:
        print(f"  Reason: {reason}")
    if result["months_needed"] is not None:
        print(
            f"  Suggested savings goal: ${result['target_amount']:,.2f} "
            f"(save ${result['monthly_available']:,.2f}/mo -> ready in {result['months_needed']} month(s), target {result['target_date']})"
        )
    else:
        print(
            f"  Suggested savings goal: ${result['target_amount']:,.2f} "
            f"(no target date until monthly income exceeds projected spend)"
        )
