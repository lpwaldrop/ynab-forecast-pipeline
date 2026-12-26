import datetime
import sqlite3
from pathlib import Path

# Output database
SCRIPT_FOLDER = Path(__file__).resolve().parent
OUTPUT_FOLDER = SCRIPT_FOLDER.joinpath("outputs")
DB_FILENAME = "ynab_forecast.db"

# Default initial model settings (used when model_settings is empty)
DEFAULT_SPLIT_BY_GOAL_CADENCE = True
DEFAULT_RECENT_WEIGHT = 0.0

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


def load_model_settings(updated_for_month):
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
        split_by_goal_cadence, recent_weight = DEFAULT_SPLIT_BY_GOAL_CADENCE, DEFAULT_RECENT_WEIGHT
        save_model_settings(
            split_by_goal_cadence,
            recent_weight,
            updated_for_month,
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
