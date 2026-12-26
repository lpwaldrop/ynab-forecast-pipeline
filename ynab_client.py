import datetime
import keyring
import ynab
from dateutil.relativedelta import relativedelta

# Fetch & filtering settings
MONTHS_TO_FETCH = 18
INCOME_PAYEES = ("Income",)
EXCLUDED_CATEGORIES = []
EXCLUDED_GROUPS = ["Internal Master Category", "Credit Card Payments", "Savings Goals"]


# Date & currency helpers
def shift_month(month_date, months_delta):
    """Return the 1st of the month shifted by months_delta months."""
    return month_date.replace(day=1) + relativedelta(months=months_delta)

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

# YNAB API calls
def fetch_budget_data(cutoff_month):
    # Read the YNAB API token from Windows Credential Manager and configure the client
    token = keyring.get_password("ynab", "api_token")
    if not token:
        raise ValueError("No YNAB token found in Credential Manager (service='ynab', username='api_token').")
    plan_id = "last-used"

    current_month = datetime.date.today().replace(day=1)
    configuration = ynab.Configuration(access_token=token)

    history_rows = []
    current_month_context = None
    with ynab.ApiClient(configuration) as api_client:
        # Fetch the full plan in 1 API call
        plan_response = ynab.PlansApi(api_client).get_plan_by_id(plan_id)

        # YNAB leaves category_group_name blank on monthly categories; map group IDs to names and UI display order (used for allocation priority)
        group_names = {}
        group_order = {}
        for group_position, group in enumerate(plan_response.data.plan.category_groups):
            group_names[group.id] = group.name
            group_order[group.id] = group_position

        # Keep completed months from cutoff_month up to (excluding) the current month, oldest first
        target_months = [
            month_detail for month_detail in plan_response.data.plan.months
            if cutoff_month <= month_detail.month < current_month
        ]
        target_months.sort(key=lambda month_detail: month_detail.month)

        # Flatten completed months into one row per active category
        for month_detail in target_months:
            for category in month_detail.categories:
                group_name = group_names.get(category.category_group_id, "")
                if category.deleted or category.hidden or category.name in EXCLUDED_CATEGORIES:
                    continue
                if group_name in EXCLUDED_GROUPS:
                    continue

                history_rows.append(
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

        # Build the current month's categories for affordability checks and allocation
        current_detail = next(
            (month_detail for month_detail in plan_response.data.plan.months if month_detail.month == current_month),
            None,
        )
        if current_detail is not None:
            ordered_categories = []
            for category_position, category in enumerate(current_detail.categories):
                group_name = group_names.get(category.category_group_id, "")
                if category.deleted or category.hidden or category.name in EXCLUDED_CATEGORIES:
                    continue
                if group_name in EXCLUDED_GROUPS:
                    continue
                # Store each active category as (group_position, category_position, data_dict) so it can be sorted below
                ordered_categories.append(
                    (
                        group_order.get(category.category_group_id, len(group_order)),
                        category_position,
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
            # Sort by (group_order, category_position) to match YNAB's top-to-bottom order, then unwrap each dict
            ordered_categories.sort(key=lambda item: (item[0], item[1]))
            current_month_context = {
                "month": current_detail.month,
                "to_be_budgeted": milliunits_to_currency(current_detail.to_be_budgeted),
                "categories": [item[2] for item in ordered_categories],
            }

    return history_rows, current_month_context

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
