import sqlite3

import pytest

from financial_hub.database import create_database_engine, initialize_database
from scripts.migrate_personal_finance import migrate_database


def old_database(path, debt=0, include_2024=True):
    engine = create_database_engine(path)
    initialize_database(engine)
    engine.dispose()
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            DROP TABLE financial_statement_items;
            DROP TABLE financial_statements;
            CREATE TABLE personal_finance_annual (
                id INTEGER PRIMARY KEY, year INTEGER UNIQUE,
                total_asset_excluding_investment INTEGER,
                total_portfolio_value INTEGER, total_debt INTEGER
            );
            PRAGMA user_version = 1;
            INSERT INTO personal_finance_annual VALUES (2, 2025, 999, 999, 999);
            INSERT INTO personal_finance_annual VALUES (3, 2026, NULL, NULL, NULL);
            INSERT INTO personal_finance_monthly (year, month, income, expenditure)
                VALUES (2025, 1, 100, NULL);
            INSERT INTO portfolios (name) VALUES ('Core');
            INSERT INTO securities (symbol, name_zh, exchange, security_type, active)
                VALUES ('2330', '台積電', 'twse', 'stock', 1);
            INSERT INTO transactions (portfolio_id, security_id, kind, trade_date, shares_delta, amount)
                VALUES (1, 1, 'BUY', '2024-01-01', 10, -100);
            INSERT INTO quotes (security_id, market_date, refresh_cycle_date, close)
                VALUES (1, '2024-01-01', '2024-01-01', 10.5);
        """)
        if include_2024:
            connection.execute(
                "INSERT INTO personal_finance_annual VALUES (1, 2024, 145527, 889079, ?)",
                (debt,),
            )


def unrelated_rows(path):
    with sqlite3.connect(path) as connection:
        return {
            name: connection.execute(f"SELECT * FROM {name}").fetchall()
            for name in (
                "portfolios",
                "securities",
                "transactions",
                "quotes",
                "personal_finance_monthly",
            )
        }


@pytest.mark.parametrize("debt", [None, 0, 300])
def test_migration_backs_up_and_converts_only_2024(tmp_path, debt):
    path, backup = tmp_path / "old.sqlite3", tmp_path / "backup.sqlite3"
    old_database(path, debt)
    before = unrelated_rows(path)
    result = migrate_database(path, backup)
    assert result.changed and result.backup == backup
    assert unrelated_rows(path) == before
    with sqlite3.connect(backup) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)
        assert connection.execute(
            "SELECT count(*) FROM personal_finance_annual"
        ).fetchone() == (3,)
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (2,)
        assert connection.execute(
            "SELECT year FROM financial_statements"
        ).fetchall() == [(2024,)]
        assert connection.execute(
            "SELECT category, name, amount FROM financial_statement_items ORDER BY id"
        ).fetchall() == [
            ("asset", "Cash", 145527),
            ("asset", "Investment", 889079),
            ("debt", "Debt", debt),
        ]
        assert (
            connection.execute(
                "SELECT name FROM sqlite_master WHERE name = 'personal_finance_annual'"
            ).fetchall()
            == []
        )
    engine = create_database_engine(path)
    assert initialize_database(engine) is False
    engine.dispose()
    assert migrate_database(path).changed is False


def test_missing_2024_leaves_source_untouched(tmp_path):
    path, backup = tmp_path / "old.sqlite3", tmp_path / "backup.sqlite3"
    old_database(path, include_2024=False)
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="2024 annual record is unavailable"):
        migrate_database(path, backup)
    assert path.read_bytes() == before
    assert not backup.exists()


def test_conversion_failure_rolls_back_tables_and_version(tmp_path):
    path, backup = tmp_path / "old.sqlite3", tmp_path / "backup.sqlite3"
    old_database(path, debt=-1)
    with pytest.raises(Exception, match="ck_statement_amount"):
        migrate_database(path, backup)
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)
        assert connection.execute(
            "SELECT count(*) FROM personal_finance_annual"
        ).fetchone() == (3,)
        assert (
            connection.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'financial_statement%'"
            ).fetchall()
            == []
        )
    assert backup.exists()
