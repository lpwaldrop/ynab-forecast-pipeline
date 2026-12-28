import datetime
import json
import random
import sqlite3
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
import numpy as np
import pytest
import forecast
import storage
import ynab_budget_history
import ynab_client
from allocator import (
    can_apply_to_ynab,
    cap_forecasts_with_goals,
    check_affordability,
    is_monthly_goal,
    monthly_goal_target,
    plan_monthly_allocation,
    round_to_nearest_5,
    update_spending_goal,
)
from forecast import (
    SIMULATION_HALF_LIFE_MONTHS,
    audit_forecast_snapshots,
    avg_category_misses,
    backfill_forecast_snapshots,
    compare_3m_projections,
    forecast_next_3_months,
    get_latest_month_spend,
    group_by_category,
    project_monthly_spend,
    run_forecast_snapshot_step,
    simulate_3m_spend,
    tune_forecast_settings,
)
from storage import (
    DB_FILENAME,
    load_model_settings,
    load_spending_goals,
    save_forecast_snapshot,
    save_model_settings,
    save_spending_goals,
)
from hub import make_hub_handler
from ynab_budget_history import build_affordability_context, parse_arguments
from ynab_client import (
    MONTHS_TO_FETCH,
    apply_monthly_allocation,
    currency_to_milliunits,
    fetch_monthly_income_baseline,
    get_cutoff_month,
    milliunits_to_currency,
    shift_month,
)


# Helper
def make_rows(activities, goal_cadence=13, goal_cadence_frequency=1):
    rows = []
    for month_number, activity in enumerate(activities, start=1):
        rows.append(
            {
                "month": f"2026-{month_number:02d}-01",
                "activity": activity,
                "goal_cadence": goal_cadence,
                "goal_cadence_frequency": goal_cadence_frequency,
            }
        )
    return rows

# Tests
def test_milliunits_to_currency():
    assert milliunits_to_currency(12500) == 12.5
    assert milliunits_to_currency(-45670) == -45.67
    assert milliunits_to_currency(None) is None

def test_currency_to_milliunits():
    assert currency_to_milliunits(12.5) == 12500
    assert currency_to_milliunits(-45.67) == -45670
    assert currency_to_milliunits(0.0) == 0

def test_is_monthly_goal():
    assert is_monthly_goal(1, 1) is True
    assert is_monthly_goal(1, 6) is False
    assert is_monthly_goal(13, 1) is False

def test_monthly_goal_target():
    assert monthly_goal_target(None, 1, 1) is None
    assert monthly_goal_target(400.0, 1, 1) == 400.0
    assert monthly_goal_target(1200.0, 1, 6) == 200.0
    assert monthly_goal_target(7200.0, 13, 1) == 600.0

def test_can_apply_to_ynab():
    assert can_apply_to_ynab(False, today=datetime.date(2027, 1, 1)) is False
    assert can_apply_to_ynab(True, today=datetime.date(2026, 12, 21)) is False
    assert can_apply_to_ynab(True, today=datetime.date(2027, 1, 1)) is True

def test_project_monthly_spend_weights_and_hybrid():
    # 6 older months at $100, 6 recent months at $200
    activities = [-100.0] * 6 + [-200.0] * 6
    annual_rows = make_rows(activities, goal_cadence=13)
    monthly_rows = make_rows(activities, goal_cadence=1, goal_cadence_frequency=1)
    semiannual_rows = make_rows(activities, goal_cadence=1, goal_cadence_frequency=6)

    assert project_monthly_spend(annual_rows, recent_weight=0.0, split_by_goal_cadence=False) == 150.0
    assert project_monthly_spend(annual_rows, recent_weight=1.0, split_by_goal_cadence=False) == 200.0
    # Hybrid mode uses 6m average for monthly goals (1/1) and full average for annual (13/1) and semi-annual (1/6)
    assert project_monthly_spend(annual_rows, recent_weight=0.0, split_by_goal_cadence=True) == 150.0
    assert project_monthly_spend(monthly_rows, recent_weight=0.0, split_by_goal_cadence=True) == 200.0
    assert project_monthly_spend(semiannual_rows, recent_weight=0.0, split_by_goal_cadence=True) == 150.0
    # Explicit split_by_goal_cadence overrides allow tuning combinations without mutating globals
    assert project_monthly_spend(annual_rows, recent_weight=0.5, split_by_goal_cadence=True) == 175.0
    assert project_monthly_spend(monthly_rows, recent_weight=0.5, split_by_goal_cadence=True) == 200.0
    assert project_monthly_spend(semiannual_rows, recent_weight=0.5, split_by_goal_cadence=True) == 175.0
    assert project_monthly_spend(monthly_rows, recent_weight=0.5, split_by_goal_cadence=False) == 175.0

def test_compare_3m_projections_and_avg_misses():
    # 6 sample months at $100/mo, 3 actual months at $200/mo
    rows_by_category = {
        ("Bills", "Internet"): make_rows([-100.0] * 6 + [-200.0] * 3, goal_cadence=13)
    }
    results, test_window_dates = compare_3m_projections(rows_by_category, recent_weight=0.0, split_by_goal_cadence=True)

    assert test_window_dates == "2026-07 to 2026-09"
    assert len(results) == 1
    assert results[0]["actual_3m_monthly"] == 200.0
    assert results[0]["proj_long_monthly"] == 100.0
    assert results[0]["miss_model"] == 100.0

    avg_long, avg_recent, avg_model, median_model = avg_category_misses(results)
    assert (avg_long, avg_recent, avg_model, median_model) == (100.0, 100.0, 100.0, 100.0)


def test_avg_category_misses_median_vs_mean():
    # One large outlier ($300) shouldn't pull the median ($20) up like the mean ($110)
    results = [
        {"actual_3m_monthly": 100.0, "proj_long_monthly": 90.0, "proj_6m_monthly": 90.0, "miss_model": 10.0},
        {"actual_3m_monthly": 100.0, "proj_long_monthly": 80.0, "proj_6m_monthly": 80.0, "miss_model": 20.0},
        {"actual_3m_monthly": 400.0, "proj_long_monthly": 100.0, "proj_6m_monthly": 100.0, "miss_model": 300.0},
    ]
    avg_long, avg_recent, avg_model, median_model = avg_category_misses(results)
    assert (avg_long, avg_recent, avg_model, median_model) == (110.0, 110.0, 110.0, 20.0)


def test_simulate_3m_spend_constant_and_spiky():
    constant_rows = {
        ("Bills", "Internet"): make_rows([-100.0] * 6),
        ("Unused", "Zero"): make_rows([0.0] * 6),
    }
    constant_summary = simulate_3m_spend(constant_rows, runs=500, seed=42)
    assert (constant_summary["p10"], constant_summary["p50"], constant_summary["p90"], constant_summary["mean"]) == (300.0, 300.0, 300.0, 300.0)

    spiky_rows = {
        **constant_rows,
        ("Home", "Repairs"): make_rows([-100.0] * 5 + [-500.0]),
    }
    total_summary = simulate_3m_spend(spiky_rows, runs=500, seed=42)
    assert total_summary["p10"] <= total_summary["p50"] < total_summary["p90"]
    assert total_summary["p50"] >= 600.0
    assert simulate_3m_spend(spiky_rows, runs=500, seed=42) == total_summary


def test_simulate_3m_spend_recency_decay():
    # Oldest 12 months at $100, most recent 6 months at $300
    # Unweighted 3m mean = $500.00; 6m half-life weights shift most mass to recent months
    rows_by_category = {
        ("Frequent", "Groceries"): make_rows([-100.0] * 12 + [-300.0] * 6, goal_cadence=1, goal_cadence_frequency=1)
    }
    monthly_spends = [abs(min(0, row["activity"])) for row in rows_by_category[("Frequent", "Groceries")]]
    ages = np.arange(len(monthly_spends) - 1, -1, -1)
    raw_weights = 0.5 ** (ages / SIMULATION_HALF_LIFE_MONTHS)
    expected_3m_mean = 3 * float(np.average(monthly_spends, weights=raw_weights))
    unweighted_3m_mean = 3 * float(np.mean(monthly_spends))

    summary = simulate_3m_spend(rows_by_category, runs=2000, seed=42)
    assert summary["mean"] > unweighted_3m_mean
    assert abs(summary["mean"] - expected_3m_mean) / expected_3m_mean < 0.01
    assert simulate_3m_spend(rows_by_category, runs=2000, seed=42) == summary


def test_synthetic_budget_pipeline_end_to_end():
    # Self-contained synthetic 18-month budget (reproduces the README sample output)
    rng = random.Random(101)
    months = []
    year, month = 2025, 5
    for _ in range(MONTHS_TO_FETCH):
        months.append(f"{year:04d}-{month:02d}-01")
        month += 1
        if month > 12:
            year, month = year + 1, 1

    rows_by_category = {}
    synthetic_categories = [
        ("Bills", "Rent", 1, lambda i: -1650.0),
        ("Bills", "Utilities", 1, lambda i: -rng.uniform(140, 210)),
        ("Frequent", "Groceries", 1, lambda i: -(430 + i * 6 + rng.uniform(-35, 35))),
        ("Frequent", "Dining Out", 1, lambda i: -rng.uniform(170, 270)),
        ("Frequent", "Shopping", 1, lambda i: -rng.uniform(140, 420)),
        ("Non-Monthly", "Car Maintenance", 13, lambda i: -750.0 if i in (4, 11, 16) else -rng.uniform(0, 60)),
        ("Non-Monthly", "Annual Insurance", 13, lambda i: -1200.0 if i in (2, 14) else 0.0),
    ]
    for group_name, category_name, goal_cadence, get_monthly_spend in synthetic_categories:
        rows_by_category[(group_name, category_name)] = [
            {
                "month": month_str,
                "goal_cadence": goal_cadence,
                "goal_cadence_frequency": 1,
                "activity": round(get_monthly_spend(i), 2),
            }
            for i, month_str in enumerate(months)
        ]

    backtest_results, _ = compare_3m_projections(rows_by_category, recent_weight=0.0, split_by_goal_cadence=True)
    avg_long, avg_recent, avg_model, median_model = avg_category_misses(backtest_results)
    assert (avg_long, avg_recent, avg_model, median_model) == (59.11, 63.77, 60.06, 17.57)

    total_3m = sum(round(project_monthly_spend(rows, recent_weight=0.0, split_by_goal_cadence=True) * 3, 2) for rows in rows_by_category.values())
    assert total_3m == 9408.18

    total_summary = simulate_3m_spend(rows_by_category)
    assert (total_summary["p10"], total_summary["p50"], total_summary["p90"]) == (8411.13, 9253.59, 10525.0)
    expected_3m_mean = 0.0
    for rows in rows_by_category.values():
        monthly_spends = [abs(min(0, row["activity"])) for row in rows]
        ages = np.arange(len(monthly_spends) - 1, -1, -1)
        raw_weights = 0.5 ** (ages / SIMULATION_HALF_LIFE_MONTHS)
        expected_3m_mean += 3 * float(np.average(monthly_spends, weights=raw_weights))
    assert abs(total_summary["mean"] - expected_3m_mean) / expected_3m_mean < 0.01


def test_save_forecast_snapshot_creates_appends_and_upserts(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "OUTPUT_FOLDER", tmp_path)

    first_forecast = {"run_date": "2026-10-15", "projected_monthly": 3000.0, "projected_next_3m": 9000.0}
    first_monte_carlo = {"runs": 2000, "p10": 8000.0, "p50": 8900.0, "p90": 10200.0, "mean": 9050.0}
    save_forecast_snapshot(first_forecast, first_monte_carlo, "2026-09", 2950.0)

    second_forecast = {"run_date": "2026-11-10", "projected_monthly": 3100.0, "projected_next_3m": 9300.0}
    second_monte_carlo = {"runs": 2000, "p10": 8200.0, "p50": 9100.0, "p90": 10500.0, "mean": 9250.0}
    save_forecast_snapshot(second_forecast, second_monte_carlo, "2026-10", 3050.0)

    # Re-running later in the same month should update the 2026-10 row rather than duplicating it
    updated_second = {"run_date": "2026-11-19", "projected_monthly": 3150.0, "projected_next_3m": 9450.0}
    ordered = save_forecast_snapshot(updated_second, second_monte_carlo, "2026-10", 3050.0)

    assert [row["last_history_month"] for row in ordered] == ["2026-09", "2026-10"]

    conn = sqlite3.connect(tmp_path / DB_FILENAME)
    conn.row_factory = sqlite3.Row
    db_rows = conn.execute("SELECT * FROM forecast_snapshots ORDER BY last_history_month").fetchall()
    conn.close()

    assert [row["last_history_month"] for row in db_rows] == ["2026-09", "2026-10"]
    assert db_rows[0]["run_date"] == "2026-10-15"
    assert db_rows[0]["actual_monthly_spend"] == 2950.0
    assert db_rows[0]["projected_next_3m"] == 9000.0
    assert db_rows[1]["run_date"] == "2026-11-19"
    assert db_rows[1]["actual_monthly_spend"] == 3050.0
    assert db_rows[1]["projected_monthly"] == 3150.0
    assert db_rows[1]["monte_carlo_p50_3m"] == 9100.0


def test_audit_forecast_snapshots_single_and_multi_month():
    single_snapshot = [
        {"last_history_month": "2026-10", "actual_monthly_spend": "1000.0", "projected_monthly": "1100.0", "monte_carlo_p50_3m": "3000.0"}
    ]
    assert audit_forecast_snapshots(single_snapshot) is None

    ordered_snapshots = [
        {"last_history_month": "2026-10", "actual_monthly_spend": "1000.0", "projected_monthly": "1100.0", "projected_next_3m": "3300.0", "monte_carlo_p10_3m": "2700.0", "monte_carlo_p50_3m": "3000.0", "monte_carlo_p90_3m": "3300.0"},
        {"last_history_month": "2026-11", "actual_monthly_spend": "800.0", "projected_monthly": "1200.0", "projected_next_3m": "3600.0", "monte_carlo_p10_3m": "2900.0", "monte_carlo_p50_3m": "3300.0", "monte_carlo_p90_3m": "3700.0"},
        {"last_history_month": "2026-12", "actual_monthly_spend": "1900.0", "projected_monthly": "1300.0", "projected_next_3m": "3900.0", "monte_carlo_p10_3m": "3100.0", "monte_carlo_p50_3m": "3600.0", "monte_carlo_p90_3m": "4100.0"},
        {"last_history_month": "2027-01", "actual_monthly_spend": 1800.0, "projected_monthly": 1350.0, "projected_next_3m": 4050.0, "monte_carlo_p10_3m": 3400.0, "monte_carlo_p50_3m": 3900.0, "monte_carlo_p90_3m": 4400.0},
    ]

    summary = audit_forecast_snapshots(ordered_snapshots)

    assert summary == {
        "months_evaluated": 3,
        "total_comparisons": 6,
        "avg_model_miss": 600.0,
        "avg_monte_carlo_miss": 666.67,
        "avg_model_bias": 500.0,
        "model_wins": 5,
        "windows_evaluated": 1,
        "avg_model_miss_3m": 1200.0,
        "avg_monte_carlo_miss_3m": 1500.0,
        "avg_model_bias_3m": 1200.0,
        "model_wins_3m": 1,
        "band_hits_3m": 0,
        "band_hit_rate": 0.0,
    }


def test_get_latest_month_spend():
    rows_by_category = {
        ("Bills", "Internet"): make_rows([-100.0, -100.0, -100.0]),
        # Shorter history missing the latest month (2026-03) should not break latest-month totals
        ("Frequent", "Dining Out"): make_rows([-50.0, -75.0]),
        # Positive activity (refunds) reduces net spending in that month
        ("Frequent", "Shopping"): make_rows([0.0, -20.0, 15.0]),
    }

    assert get_latest_month_spend(rows_by_category) == ("2026-03", 85.0)


def test_tune_forecast_settings_insufficient_history():
    short_rows = {("Bills", "Internet"): make_rows([-100.0] * 11)}
    assert tune_forecast_settings(short_rows, current_split=True, current_weight=0.0) is None


def test_tune_forecast_settings_ranks_candidates_and_checks_snapshot_trigger():
    # Monthly goal stepped up from $100 to $200 after month 6; annual goal has irregular $300 spikes.
    # Across rolling windows, split_by_goal_cadence=True with recent_weight=0.0 matches both patterns best.
    months = []
    year, month = 2025, 5
    for _ in range(MONTHS_TO_FETCH):
        months.append(f"{year:04d}-{month:02d}-01")
        month += 1
        if month > 12:
            year, month = year + 1, 1

    monthly_activities = [-100.0] * 6 + [-200.0] * 12
    annual_activities = [-300.0 if i in (0, 3, 10, 13, 16) else 0.0 for i in range(MONTHS_TO_FETCH)]

    rows_by_category = {
        ("Frequent", "Groceries"): [
            {"month": months[i], "activity": monthly_activities[i], "goal_cadence": 1, "goal_cadence_frequency": 1}
            for i in range(MONTHS_TO_FETCH)
        ],
        ("Non-Monthly", "Insurance"): [
            {"month": months[i], "activity": annual_activities[i], "goal_cadence": 13, "goal_cadence_frequency": 1}
            for i in range(MONTHS_TO_FETCH)
        ],
    }

    # Set a suboptimal baseline (split=False, weight=0.5) so tuning finds a clear improvement
    tuning_result = tune_forecast_settings(rows_by_category, current_split=False, current_weight=0.5)

    assert tuning_result is not None
    assert "tuning_triggered" not in tuning_result
    assert tuning_result["baseline"]["split_by_goal_cadence"] is False
    assert tuning_result["baseline"]["recent_weight"] == 0.5
    assert tuning_result["best"]["split_by_goal_cadence"] is True
    assert tuning_result["best"]["recent_weight"] == 0.0
    assert tuning_result["best"]["periods_tested"] == 3
    assert tuning_result["total_miss_improvement"] > 0
    assert tuning_result["candidates"][0] == tuning_result["best"]


def test_shift_month_and_get_cutoff_month():
    assert shift_month(datetime.date(2025, 11, 1), -18) == datetime.date(2024, 5, 1)
    assert shift_month(datetime.date(2026, 1, 1), -1) == datetime.date(2025, 12, 1)
    assert shift_month(datetime.date(2025, 12, 1), 1) == datetime.date(2026, 1, 1)
    assert shift_month(datetime.date(2026, 1, 31), 1) == datetime.date(2026, 2, 1)
    assert shift_month(datetime.date(2026, 1, 31), 1) == datetime.date(2026, 2, 1)
    assert get_cutoff_month(months_back=18, reference_date=datetime.date(2025, 11, 15)) == datetime.date(2024, 5, 1)


def test_backfill_forecast_snapshots_rebuilds_from_start_month(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "OUTPUT_FOLDER", tmp_path)

    # Build 14 months (2024-11 through 2025-12) so 2025-10 has 12m history and 2025-12 has 14m
    history_rows = []
    current = datetime.date(2024, 11, 1)
    for idx in range(14):
        history_rows.append(
            {
                "month": current.isoformat(),
                "category_group": "Bills",
                "category_name": "Internet",
                "goal_cadence": 1,
                "goal_cadence_frequency": 1,
                "activity": -100.0 if idx < 6 else -200.0,
            }
        )
        history_rows.append(
            {
                "month": current.isoformat(),
                "category_group": "Non-Monthly",
                "category_name": "Insurance",
                "goal_cadence": 13,
                "goal_cadence_frequency": 1,
                "activity": -120.0 if idx % 3 == 0 else 0.0,
            }
        )
        current = shift_month(current, 1)

    # Any existing snapshot file should be overwritten cleanly as of start_month
    stale_forecast = {"run_date": "2026-01-14", "projected_monthly": 999.0, "projected_next_3m": 2997.0}
    stale_mc = {"runs": 2000, "p10": 2500.0, "p50": 2900.0, "p90": 3300.0, "mean": 2910.0}
    save_forecast_snapshot(stale_forecast, stale_mc, "2025-12", 200.0)
    save_forecast_snapshot(stale_forecast, stale_mc, "2026-10", 200.0)

    ordered = backfill_forecast_snapshots(history_rows, start_month=datetime.date(2025, 10, 1))

    assert [row["last_history_month"] for row in ordered] == ["2025-10", "2025-11", "2025-12"]
    assert [row["run_date"] for row in ordered] == ["2025-11-01", "2025-12-01", "2026-01-01"]

    # Check 2025-10 snapshot math: idx=11 has Internet=$200, Insurance=$0; Insurance 12m avg = 4 * 120 / 12 = $40
    assert float(ordered[0]["actual_monthly_spend"]) == 200.0
    assert float(ordered[0]["projected_monthly"]) == 240.0
    assert float(ordered[0]["projected_next_3m"]) == 720.0
    # 2025-11 (idx=12) adds Insurance=$120 -> actual $320, 13m Insurance avg = 5 * 120 / 13 = $46.15
    assert float(ordered[1]["actual_monthly_spend"]) == 320.0
    assert float(ordered[1]["projected_monthly"]) == 246.15

    conn = sqlite3.connect(tmp_path / DB_FILENAME)
    conn.row_factory = sqlite3.Row
    db_rows = conn.execute("SELECT * FROM forecast_snapshots ORDER BY last_history_month").fetchall()
    settings_rows = conn.execute("SELECT * FROM model_settings ORDER BY updated_for_month").fetchall()
    conn.close()

    assert [row["last_history_month"] for row in db_rows] == ["2025-10", "2025-11", "2025-12"]
    assert [row["run_date"] for row in db_rows] == ["2025-11-01", "2025-12-01", "2026-01-01"]
    assert db_rows[0]["actual_monthly_spend"] == 200.0
    assert db_rows[0]["projected_monthly"] == 240.0
    assert db_rows[0]["projected_next_3m"] == 720.0
    assert db_rows[1]["actual_monthly_spend"] == 320.0
    assert db_rows[1]["projected_monthly"] == 246.15
    assert settings_rows[0]["updated_for_month"] == "2025-10"
    assert settings_rows[0]["split_by_goal_cadence"] == 1
    assert settings_rows[0]["recent_weight"] == 0.0
    assert settings_rows[0]["updated_at"] == "2025-11-01"


def test_audit_matured_3m_snapshots():
    too_few = [
        {"last_history_month": "2026-01", "actual_monthly_spend": "1000.0", "projected_monthly": "1000.0", "projected_next_3m": "3000.0", "monte_carlo_p10_3m": "2700.0", "monte_carlo_p50_3m": "3000.0", "monte_carlo_p90_3m": "3300.0"},
        {"last_history_month": "2026-02", "actual_monthly_spend": "1000.0", "projected_monthly": "1000.0", "projected_next_3m": "3000.0", "monte_carlo_p10_3m": "2700.0", "monte_carlo_p50_3m": "3000.0", "monte_carlo_p90_3m": "3300.0"},
        {"last_history_month": "2026-03", "actual_monthly_spend": "1000.0", "projected_monthly": "1000.0", "projected_next_3m": "3000.0", "monte_carlo_p10_3m": "2700.0", "monte_carlo_p50_3m": "3000.0", "monte_carlo_p90_3m": "3300.0"},
    ]
    assert "windows_evaluated" not in audit_forecast_snapshots(too_few)

    snapshots = too_few + [
        # Completes 2026-01 window: actual 3m = 1000 + 1000 + 1500 = 3500 (miss 500 vs mod 3000 & mc 3000, outside P90 3300)
        {"last_history_month": "2026-04", "actual_monthly_spend": "1500.0", "projected_monthly": "1066.67", "projected_next_3m": "3200.0", "monte_carlo_p10_3m": "2900.0", "monte_carlo_p50_3m": "3200.0", "monte_carlo_p90_3m": "3500.0"},
        # Completes 2026-02 window: actual 3m = 1000 + 1500 + 800 = 3300 (miss 300 vs mod 3000 & mc 3000, inside P90 3300)
        {"last_history_month": "2026-05", "actual_monthly_spend": "800.0", "projected_monthly": "1066.67", "projected_next_3m": "3200.0", "monte_carlo_p10_3m": "2900.0", "monte_carlo_p50_3m": "3200.0", "monte_carlo_p90_3m": "3500.0"},
    ]
    summary = audit_forecast_snapshots(snapshots)
    assert summary["windows_evaluated"] == 2
    assert summary["avg_model_miss_3m"] == 400.0
    assert summary["avg_monte_carlo_miss_3m"] == 400.0
    assert summary["avg_model_bias_3m"] == 400.0
    assert summary["model_wins_3m"] == 0
    assert summary["band_hits_3m"] == 1
    assert summary["band_hit_rate"] == 0.5


def test_run_forecast_snapshot_step_waits_for_3m_window_then_adapts(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "OUTPUT_FOLDER", tmp_path)

    # Step up non-monthly category from $100 to $300 in the recent 6m so recent_weight=1.0 beats 0.0
    rows_by_category = {
        ("Non-Monthly", "Projects"): make_rows([-100.0] * 12 + [-300.0] * 6, goal_cadence=13)
    }

    # Fewer than 3 prior snapshots -> no matured 3m window yet, keep defaults (True, 0.0)
    two_prior = [
        {"last_history_month": "2026-01", "actual_monthly_spend": "100.0", "projected_monthly": "100.0", "projected_next_3m": "300.0", "monte_carlo_p10_3m": "250.0", "monte_carlo_p50_3m": "300.0", "monte_carlo_p90_3m": "350.0", "split_by_goal_cadence": "True", "recent_weight": "0.0"},
        {"last_history_month": "2026-02", "actual_monthly_spend": "100.0", "projected_monthly": "100.0", "projected_next_3m": "300.0", "monte_carlo_p10_3m": "250.0", "monte_carlo_p50_3m": "300.0", "monte_carlo_p90_3m": "350.0", "split_by_goal_cadence": "True", "recent_weight": "0.0"},
    ]
    ordered_early, early_forecast = run_forecast_snapshot_step(rows_by_category, two_prior, split_by_goal_cadence=True, recent_weight=0.0, run_date="2026-07-01")
    assert load_model_settings("2027-01") == (True, 0.0)
    assert early_forecast["projected_monthly"] == float(ordered_early[-1]["projected_monthly"])

    # With 3 prior snapshots and actuals way above P90, 2026-01 matures, triggers tuning, and adapts weight
    three_prior = two_prior + [
        {"last_history_month": "2026-03", "actual_monthly_spend": "300.0", "projected_monthly": "100.0", "projected_next_3m": "300.0", "monte_carlo_p10_3m": "250.0", "monte_carlo_p50_3m": "300.0", "monte_carlo_p90_3m": "350.0"},
    ]
    ordered_adapted, adapted_forecast = run_forecast_snapshot_step(rows_by_category, three_prior, split_by_goal_cadence=True, recent_weight=0.0, run_date="2026-07-01")
    assert load_model_settings("2027-01")[1] > 0.0
    assert float(ordered_adapted[-1]["projected_monthly"]) == 300.0
    assert adapted_forecast["projected_monthly"] == 300.0


def test_run_forecast_snapshot_step_tuning_improvement_gate(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "OUTPUT_FOLDER", tmp_path)
    rows_by_category = {("Non-Monthly", "Projects"): make_rows([-100.0] * 18, goal_cadence=13)}
    three_prior = [
        {"last_history_month": f"2026-0{m}", "actual_monthly_spend": "100.0", "projected_monthly": "100.0", "projected_next_3m": "300.0", "monte_carlo_p10_3m": "250.0", "monte_carlo_p50_3m": "300.0", "monte_carlo_p90_3m": "350.0"}
        for m in (1, 2, 3)
    ]

    def fake_tuning(baseline_miss, improvement):
        return lambda *args, **kwargs: {
            "baseline": {"avg_total_miss": baseline_miss, "split_by_goal_cadence": True, "recent_weight": 0.0},
            "best": {"avg_total_miss": baseline_miss - improvement, "split_by_goal_cadence": False, "recent_weight": 0.75},
            "total_miss_improvement": improvement,
        }

    # Zero baseline miss -> stays on active settings (no division by zero)
    monkeypatch.setattr(forecast, "tune_forecast_settings", fake_tuning(0.0, 10.0))
    run_forecast_snapshot_step(rows_by_category, three_prior, split_by_goal_cadence=True, recent_weight=0.0, run_date="2026-07-01")
    assert load_model_settings("2027-01") == (True, 0.0)

    # Below 5% improvement (4.9%) -> stays on active settings
    monkeypatch.setattr(forecast, "tune_forecast_settings", fake_tuning(100.0, 4.9))
    run_forecast_snapshot_step(rows_by_category, three_prior, split_by_goal_cadence=True, recent_weight=0.0, run_date="2026-07-01")
    assert load_model_settings("2027-01") == (True, 0.0)

    # At exactly 5% improvement -> switches to best settings
    monkeypatch.setattr(forecast, "tune_forecast_settings", fake_tuning(100.0, 5.0))
    run_forecast_snapshot_step(rows_by_category, three_prior, split_by_goal_cadence=True, recent_weight=0.0, run_date="2026-07-01")
    assert load_model_settings("2027-01") == (False, 0.75)


def test_parse_arguments_backfill_validation():
    default_args = parse_arguments([])
    assert default_args.backfill_snapshots is None
    assert default_args.apply is False
    assert default_args.check_purchase is None
    assert default_args.hub is False
    assert parse_arguments(["--apply"]).apply is True
    assert parse_arguments(["--check-purchase", "Eating Out", "600"]).check_purchase == ["Eating Out", "600"]
    assert parse_arguments(["--backfill-snapshots", "2025-10"]).backfill_snapshots == datetime.date(2025, 10, 1)
    assert parse_arguments(["--hub"]).hub is True

    with pytest.raises(SystemExit):
        parse_arguments(["--backfill-snapshots", "2025-13"])

    for conflicting_args in (
        ["--backfill-snapshots", "2025-10", "--check-purchase", "Eating Out", "600"],
        ["--backfill-snapshots", "2025-10", "--apply"],
        ["--check-purchase", "Eating Out", "600", "--apply"],
        ["--hub", "--backfill-snapshots", "2025-10"],
        ["--hub", "--apply"],
        ["--hub", "--check-purchase", "Eating Out", "600"],
    ):
        with pytest.raises(SystemExit):
            parse_arguments(conflicting_args)


def test_model_settings_keeps_month_history(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "OUTPUT_FOLDER", tmp_path)
    assert load_model_settings("2025-10") == (True, 0.0)

    save_model_settings(False, 0.5, "2026-04", updated_at="2026-05-01")
    assert load_model_settings("2026-12") == (False, 0.5)

    conn = sqlite3.connect(tmp_path / DB_FILENAME)
    rows = conn.execute(
        "SELECT updated_for_month, split_by_goal_cadence, recent_weight FROM model_settings ORDER BY updated_for_month"
    ).fetchall()
    conn.close()
    assert rows == [("2025-10", 1, 0.0), ("2026-04", 0, 0.5)]


def test_spending_goals_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "OUTPUT_FOLDER", tmp_path)
    assert load_spending_goals() == []

    first_batch = [
        {
            "category_group": "Frequent",
            "category_name": "Category A",
            "previous_goal": None,
            "current_goal": 400.0,
            "updated_for_month": "2026-12",
        },
        {
            "category_group": "Non-Monthly",
            "category_name": "Category B",
            "previous_goal": None,
            "current_goal": 200.0,
            "updated_for_month": "2026-12",
        },
    ]
    save_spending_goals(first_batch)
    assert load_spending_goals() == first_batch

    # Updating one existing goal upserts on composite primary key (category_group, category_name)
    updated_row = [{**first_batch[0], "previous_goal": 400.0, "current_goal": 390.0, "updated_for_month": "2027-01"}]
    save_spending_goals(updated_row)
    assert load_spending_goals() == [updated_row[0], first_batch[1]]


def test_fetch_monthly_income_baseline(monkeypatch):
    def make_txn(amount, category_name="Inflow: Ready to Assign", payee_name="Income", deleted=False, transfer_account_id=None, subtransactions=None):
        return SimpleNamespace(
            amount=amount,
            category_name=category_name,
            payee_name=payee_name,
            deleted=deleted,
            transfer_account_id=transfer_account_id,
            subtransactions=subtransactions or [],
        )

    fake_txns = [
        make_txn(6000000),  # included: $6,000
        make_txn(1000000, payee_name="Other Payee"),  # excluded payee
        make_txn(500000, category_name="Groceries"),  # excluded category
        make_txn(200000, deleted=True),  # excluded deleted
        make_txn(300000, transfer_account_id="acct-1"),  # excluded transfer
        make_txn(
            0,
            category_name="Split",
            payee_name="Income",
            subtransactions=[
                make_txn(6000000, payee_name=None),  # inherits parent payee -> included: $6,000
                make_txn(400000, payee_name="Other Payee"),  # excluded payee
                make_txn(100000, deleted=True),  # excluded deleted
                make_txn(100000, transfer_account_id="acct-2"),  # excluded transfer
            ],
        ),
    ]

    captured = {}

    class FakeApiClient:
        def __init__(self, config):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    class FakeTransactionsApi:
        def __init__(self, client):
            pass

        def get_transactions(self, plan_id, since_date, until_date):
            captured["args"] = (plan_id, since_date, until_date)
            return SimpleNamespace(data=SimpleNamespace(transactions=fake_txns))

    monkeypatch.setattr(ynab_client.keyring, "get_password", lambda service, user: "fake-token")
    monkeypatch.setattr(ynab_client.ynab, "ApiClient", FakeApiClient)
    monkeypatch.setattr(ynab_client.ynab, "TransactionsApi", FakeTransactionsApi)

    monthly_income = fetch_monthly_income_baseline(2025)
    assert monthly_income == 1000.0
    assert captured["args"] == ("last-used", datetime.date(2025, 1, 1), datetime.date(2025, 12, 31))


def test_update_spending_goal():
    assert round_to_nearest_5(10.0) == 10.0
    assert round_to_nearest_5(2.5) == 0.0

    # Income >= projected spend -> hold
    assert update_spending_goal(400.0, 380.0, 8000.0, 8000.0, 300.0, 500.0) == (400.0, "hold (within income)")
    # Within goal -> reduce by max($5, 2.5% rounded to $5)
    assert update_spending_goal(400.0, 380.0, 7000.0, 8000.0, 300.0, 500.0) == (390.0, "reduce")
    assert update_spending_goal(100.0, 90.0, 7000.0, 8000.0, 50.0, 200.0) == (95.0, "reduce")
    assert update_spending_goal(302.0, 250.0, 7000.0, 8000.0, 300.0, 500.0) == (300.0, "reduce")
    # Over goal -> ease up by max($5, 5% rounded to $5)
    assert update_spending_goal(400.0, 450.0, 7000.0, 8000.0, 300.0, 500.0) == (420.0, "ease_up")
    assert update_spending_goal(498.0, 520.0, 7000.0, 8000.0, 300.0, 500.0) == (500.0, "ease_up")


def test_cap_forecasts_with_goals():
    forecast_categories = [
        {"category_group": "Frequent", "category_name": "Category A", "projected_next_3m": 1500.0},
        {"category_group": "Frequent", "category_name": "Category B", "projected_next_3m": 900.0},
        {"category_group": "Bills", "category_name": "Fixed", "projected_next_3m": 2000.0},
    ]
    goals_by_key = {
        ("Frequent", "Category A"): {"current_goal": 400.0},
        ("Frequent", "Category B"): {"current_goal": 350.0},
    }

    capped = cap_forecasts_with_goals(forecast_categories, goals_by_key)

    assert capped[0]["projected_next_3m"] == 1200.0  # capped to 3 * $400
    assert capped[1]["projected_next_3m"] == 900.0   # already below 3 * $350
    assert capped[2]["projected_next_3m"] == 2000.0  # not opted in
    assert forecast_categories[0]["projected_next_3m"] == 1500.0  # original unmutated


def test_plan_monthly_allocation_trim_cases():
    def make_cat(name, cadence, freq, budgeted, activity, balance, target_month=None, under_funded=0.0):
        return {
            "category_id": f"id-{name}",
            "category_group": "Group",
            "category_name": name,
            "goal_type": "NEED",
            "goal_cadence": cadence,
            "goal_cadence_frequency": freq,
            "goal_target_month": target_month,
            "goal_under_funded": under_funded,
            "budgeted": budgeted,
            "activity": activity,
            "balance": balance,
        }

    current_categories = [
        # Case A (no spend): rollover=900, proj=600 -> desired=-300, min=-900 -> new=-300, freed=+500
        make_cat("Case A", 1, 1, budgeted=200.0, activity=0.0, balance=1100.0),
        # Case B (small spend): rollover=900, proj=600 -> desired=-300, min=-850 -> new=-300, freed=+500
        make_cat("Case B", 1, 1, budgeted=200.0, activity=-50.0, balance=1050.0),
        # Case C (hits floor): rollover=400, proj=100 -> desired=-300, min=+100 -> new=+100, bal=0, freed=+200
        make_cat("Case C", 1, 1, budgeted=300.0, activity=-500.0, balance=200.0),
        # Annual (13/1) and semi-annual (1/6) are never trimmed
        make_cat("Annual", 13, 1, budgeted=500.0, activity=0.0, balance=2000.0, target_month="2027-12-01"),
        make_cat("Semiannual", 1, 6, budgeted=500.0, activity=0.0, balance=2000.0, target_month="2027-03-01"),
    ]
    forecasts = [
        {"category_group": "Group", "category_name": "Case A", "projected_next_3m": 600.0},
        {"category_group": "Group", "category_name": "Case B", "projected_next_3m": 600.0},
        {"category_group": "Group", "category_name": "Case C", "projected_next_3m": 100.0},
        {"category_group": "Group", "category_name": "Annual", "projected_next_3m": 100.0},
        {"category_group": "Group", "category_name": "Semiannual", "projected_next_3m": 100.0},
    ]

    plan, starting_ready_to_assign, ending_ready_to_assign = plan_monthly_allocation(current_categories, forecasts, 0.0)
    by_name = {row["category_name"]: row for row in plan}

    assert starting_ready_to_assign == 0.0
    assert ending_ready_to_assign == 1200.0
    assert (by_name["Case A"]["new_budgeted"], by_name["Case A"]["new_balance"]) == (-300.0, 600.0)
    assert (by_name["Case B"]["new_budgeted"], by_name["Case B"]["new_balance"]) == (-300.0, 550.0)
    assert (by_name["Case C"]["new_budgeted"], by_name["Case C"]["new_balance"]) == (100.0, 0.0)
    assert by_name["Annual"]["new_budgeted"] == 500.0
    assert by_name["Annual"]["pass_action"] == "no_change"
    assert by_name["Semiannual"]["new_budgeted"] == 500.0
    assert by_name["Semiannual"]["pass_action"] == "no_change"


def test_plan_monthly_allocation_pass2_priority_and_surplus():
    current_categories = [
        # Display order 1: Monthly needing $100 top-up (proj 300, rollover 200)
        {
            "category_id": "id-m1", "category_group": "Group", "category_name": "Monthly 1",
            "goal_type": "NEED", "goal_cadence": 1, "goal_cadence_frequency": 1,
            "goal_target_month": None, "goal_under_funded": 0.0,
            "budgeted": 0.0, "activity": 0.0, "balance": 200.0,
        },
        # Display order 2: Scheduled non-Dec annual with -$40 balance and $100 goal_under_funded
        # Pass 2a adds $40 -> balance $0; Pass 2b needs only $100 - $40 = $60
        {
            "category_id": "id-s1", "category_group": "Group", "category_name": "Scheduled Tax",
            "goal_type": "NEED", "goal_cadence": 13, "goal_cadence_frequency": 1,
            "goal_target_month": "2027-04-01", "goal_under_funded": 100.0,
            "budgeted": 0.0, "activity": -40.0, "balance": -40.0,
        },
        # Display order 3: Dec annual needing $50 top-up (uses desired_budgeted, not goal_under_funded)
        {
            "category_id": "id-d1", "category_group": "Group", "category_name": "Dec Annual",
            "goal_type": "NEED", "goal_cadence": 13, "goal_cadence_frequency": 1,
            "goal_target_month": "2027-12-01", "goal_under_funded": 999.0,
            "budgeted": 0.0, "activity": 0.0, "balance": 50.0,
        },
    ]
    forecasts = [
        {"category_group": "Group", "category_name": "Monthly 1", "projected_next_3m": 300.0},
        {"category_group": "Group", "category_name": "Scheduled Tax", "projected_next_3m": 500.0},
        {"category_group": "Group", "category_name": "Dec Annual", "projected_next_3m": 100.0},
    ]

    # Surplus case: pool $300 -> 2a spends $40, 2b spends $100 + $60 + $50 = $210 -> $50 left in RTA
    plan, starting_ready_to_assign, ending_ready_to_assign = plan_monthly_allocation(current_categories, forecasts, 300.0)
    by_name = {row["category_name"]: row for row in plan}
    assert (starting_ready_to_assign, ending_ready_to_assign) == (300.0, 50.0)
    assert by_name["Scheduled Tax"]["added_in_2a"] == 40.0
    assert by_name["Scheduled Tax"]["new_budgeted"] == 100.0
    assert by_name["Scheduled Tax"]["pass_action"] == "cover_neg+top_up"
    assert by_name["Monthly 1"]["new_budgeted"] == 100.0
    assert by_name["Dec Annual"]["new_budgeted"] == 50.0

    # Scarce pool case: pool $70 -> 2a covers -$40 FIRST, leaving $30 for Monthly 1 (display order 1)
    tight_plan, _, tight_ending = plan_monthly_allocation(current_categories, forecasts, 70.0)
    tight_by_name = {row["category_name"]: row for row in tight_plan}
    assert tight_ending == 0.0
    assert tight_by_name["Scheduled Tax"]["new_budgeted"] == 40.0
    assert tight_by_name["Monthly 1"]["new_budgeted"] == 30.0
    assert tight_by_name["Dec Annual"]["new_budgeted"] == 0.0


def test_apply_monthly_allocation(monkeypatch):
    calls = []

    class FakeApiClient:
        def __init__(self, config):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    class FakeCategoriesApi:
        def __init__(self, client):
            pass

        def update_month_category(self, plan_id, month, category_id, data):
            calls.append((plan_id, month, category_id, data.category.budgeted))

    monkeypatch.setattr(ynab_client.keyring, "get_password", lambda service, user: "fake-token")
    monkeypatch.setattr(ynab_client.ynab, "ApiClient", FakeApiClient)
    monkeypatch.setattr(ynab_client.ynab, "CategoriesApi", FakeCategoriesApi)

    allocation_plan = [
        {"category_id": "cat-1", "old_budgeted": 200.0, "new_budgeted": -300.0},
        {"category_id": "cat-2", "old_budgeted": 100.0, "new_budgeted": 100.0},  # unchanged -> skipped
    ]
    count = apply_monthly_allocation(allocation_plan, datetime.date(2027, 1, 1))
    assert count == 1
    assert calls == [("last-used", datetime.date(2027, 1, 1), "cat-1", -300000)]


def test_check_affordability_cases():
    category = {"category_group": "Frequent", "category_name": "Category A", "balance": 1800.0}
    today = datetime.date(2027, 1, 15)

    # Case A: positive income gap and remaining balance covers 2 months of normal spend
    affordable = check_affordability(category, limit_3m=1800.0, amount=500.0, income_gap=1000.0, today=today)
    assert affordable["can_afford"] is True
    assert affordable["category_remaining_after"] == 1300.0
    assert affordable["normal_remaining_2m"] == 1200.0
    assert affordable["shortfall"] == 0.0
    assert affordable["target_amount"] is None
    assert affordable["months_needed"] is None

    # Case B: positive income gap, but purchase dips into months 2/3 normal spend
    over_limit = check_affordability(category, limit_3m=1800.0, amount=900.0, income_gap=1000.0, today=today)
    assert over_limit["can_afford"] is False
    assert over_limit["category_remaining_after"] == 900.0
    assert over_limit["shortfall"] == 300.0
    assert over_limit["target_amount"] == 900.0
    assert over_limit["months_needed"] == 1
    assert over_limit["target_date"] == "2027-02-01"

    # Case B2: multi-month savings timeline when amount exceeds one month's income gap
    multi_month = check_affordability(category, limit_3m=1800.0, amount=1500.0, income_gap=600.0, today=today)
    assert multi_month["can_afford"] is False
    assert multi_month["months_needed"] == 3
    assert multi_month["target_date"] == "2027-04-01"

    # Case C: remaining balance covers 2 months, but negative income gap still blocks purchase
    deficit = check_affordability(category, limit_3m=1800.0, amount=500.0, income_gap=-500.0, today=today)
    assert deficit["can_afford"] is False
    assert deficit["category_remaining_after"] == 1300.0
    assert deficit["shortfall"] == 0.0
    assert deficit["target_amount"] == 500.0
    assert deficit["months_needed"] is None
    assert deficit["target_date"] is None


def test_group_by_category():
    rows = [
        {"category_group": "Group A", "category_name": "Category A", "month": "2026-01-01"},
        {"category_group": "Group A", "category_name": "Category B", "month": "2026-01-01"},
        {"category_group": "Group A", "category_name": "Category A", "month": "2026-02-01"},
    ]
    grouped = group_by_category(rows)

    assert type(grouped) is dict
    assert grouped == {
        ("Group A", "Category A"): [rows[0], rows[2]],
        ("Group A", "Category B"): [rows[1]],
    }
    with pytest.raises(KeyError):
        _ = grouped[("Group A", "Missing")]
    assert group_by_category([]) == {}


def test_forecast_next_3_months_is_silent(capsys):
    rows_by_category = {("Group A", "Category A"): make_rows([-100.0] * 6)}
    summary = forecast_next_3_months(rows_by_category, recent_weight=0.0, split_by_goal_cadence=True)

    assert summary["projected_monthly"] == 100.0
    assert summary["projected_next_3m"] == 300.0
    assert capsys.readouterr().out == ""


def test_build_affordability_context(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "OUTPUT_FOLDER", tmp_path)
    monkeypatch.setattr(ynab_budget_history, "SPENDING_GOAL_CATEGORIES", ["Category A"])
    monkeypatch.setattr(ynab_budget_history, "fetch_monthly_income_baseline", lambda year: 1000.0)
    save_spending_goals([
        {
            "category_group": "Frequent",
            "category_name": "Category A",
            "previous_goal": None,
            "current_goal": 150.0,
            "updated_for_month": "2026-12",
        }
    ])

    rows_by_category = {
        ("Frequent", "Category A"): make_rows([-200.0] * 6),
        ("Frequent", "Category B"): make_rows([-100.0] * 6),
    }
    current_month_context = {
        "categories": [
            {"category_group": "Frequent", "category_name": "Category A", "balance": 600.0},
            {"category_group": "Frequent", "category_name": "Category B", "balance": 300.0},
        ]
    }

    current_categories, limit_by_key, income_gap = build_affordability_context(
        rows_by_category, current_month_context, split_by_goal_cadence=True, recent_weight=0.0
    )

    assert current_categories == current_month_context["categories"]
    assert limit_by_key == {
        ("Frequent", "Category A"): 450.0,  # capped at 3 * $150.00 spending goal
        ("Frequent", "Category B"): 300.0,  # uncapped 3 * $100.00
    }
    assert income_gap == 700.0  # $1,000.00 income - $300.00 projected monthly spend


def test_hub_routes():
    current_categories = [
        {"category_group": "Group A", "category_name": "Category A", "balance": 1800.0},
        {"category_group": "Group A", "category_name": "Category B", "balance": 500.0},
    ]
    limit_by_key = {
        ("Group A", "Category A"): 1800.0,
        ("Group A", "Category B"): 500.0,
    }
    handler = make_hub_handler(
        current_categories,
        limit_by_key,
        income_gap=1000.0,
        spending_goal_categories=["Category A"],
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as response:
            assert response.status == 200
            assert "text/html" in response.headers["Content-Type"]
            body = response.read().decode("utf-8")
            assert ">Category A</option>" in body
            assert "Group A / Category A" not in body
            assert "Category B" not in body

        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/check?group=Group+A&category=Category+A&amount=500"
        ) as response:
            assert response.status == 200
            data = json.loads(response.read().decode("utf-8"))
            assert data["can_afford"] is True
            assert data["category_remaining_after"] == 1300.0

        for path, expected_status in (
            ("/check?group=Group+A&category=Missing&amount=500", 404),
            ("/check?group=Group+A&category=Category+B&amount=100", 404),
            ("/check?group=Group+A&category=Category+A&amount=abc", 400),
            ("/check?group=Group+A&category=Category+A&amount=-10", 400),
            ("/unknown", 404),
        ):
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(f"http://127.0.0.1:{port}{path}")
            assert exc_info.value.code == expected_status
            error_data = json.loads(exc_info.value.read().decode("utf-8"))
            assert "error" in error_data

        shutdown_request = urllib.request.Request(
            f"http://127.0.0.1:{port}/shutdown", method="POST"
        )
        with urllib.request.urlopen(shutdown_request) as response:
            assert response.status == 200
            assert json.loads(response.read().decode("utf-8")) == {"status": "stopping"}

        thread.join(timeout=2)
        assert not thread.is_alive()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
