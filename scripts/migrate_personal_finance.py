"""Back up schema 1 and convert only the saved 2024 annual record to schema 2.

Close Financial Hub before running this one-off migration. It never derives
amounts from portfolios or monthly records and is not run at application startup.
"""

from __future__ import annotations

import argparse
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from financial_hub.database import (
    SCHEMA_VERSION,
    backup_database,
    create_database_engine,
    default_database_path,
)
from financial_hub.models import Base

STATEMENT_TABLES = ("financial_statements", "financial_statement_items")
OLD_TABLES = {
    "portfolios",
    "securities",
    "transactions",
    "quotes",
    "personal_finance_monthly",
    "personal_finance_annual",
}


@dataclass(frozen=True, slots=True)
class MigrationResult:
    database: Path
    changed: bool
    backup: Path | None
    added_tables: tuple[str, ...]


def _default_backup_path(database: Path) -> Path:
    timestamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    return database.with_name(f"{database.stem}.pre-statements-{timestamp}.sqlite3")


def migrate_database(
    database: Path | str | None = None, backup: Path | str | None = None
) -> MigrationResult:
    database_path = Path(database) if database is not None else default_database_path()
    database_path = database_path.resolve()
    if not database_path.is_file():
        raise FileNotFoundError(f"Database does not exist: {database_path}")

    # Inspect the source without obtaining any writable connection.
    with closing(
        sqlite3.connect(f"{database_path.as_uri()}?mode=ro", uri=True)
    ) as source:
        version = source.execute("PRAGMA user_version").fetchone()[0]
        tables = {
            row[0]
            for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if version == SCHEMA_VERSION and tables == set(Base.metadata.tables):
            return MigrationResult(database_path, False, None, ())
        if version != 1 or tables != OLD_TABLES:
            raise RuntimeError(
                "Expected schema 1 with the existing annual and monthly tables."
            )
        values = source.execute(
            "SELECT total_asset_excluding_investment, total_portfolio_value, total_debt "
            "FROM personal_finance_annual WHERE year = 2024"
        ).fetchone()
        if values is None:
            raise RuntimeError(
                "The saved 2024 annual record is unavailable; no changes made."
            )

    backup_path = (
        Path(backup).resolve()
        if backup is not None
        else _default_backup_path(database_path)
    )
    if backup_path == database_path:
        raise ValueError("The backup path must differ from the active database.")
    if backup_path.exists():
        raise FileExistsError(f"Backup already exists: {backup_path}")
    engine = create_database_engine(database_path)
    try:
        backup_database(engine, backup_path)
        with engine.begin() as connection:
            # Explicit BEGIN ensures SQLite DDL and the version change roll back together.
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            for name in STATEMENT_TABLES:
                Base.metadata.tables[name].create(connection)
            statement = Base.metadata.tables["financial_statements"]
            items = Base.metadata.tables["financial_statement_items"]
            statement_id = connection.execute(
                statement.insert().values(year=2024)
            ).inserted_primary_key[0]
            connection.execute(
                items.insert(),
                [
                    {
                        "statement_id": statement_id,
                        "category": category,
                        "name": name,
                        "amount": amount,
                    }
                    for category, name, amount in (
                        ("asset", "Cash", values[0]),
                        ("asset", "Investment", values[1]),
                        ("debt", "Debt", values[2]),
                    )
                ],
            )
            actual = tuple(
                connection.exec_driver_sql(
                    "SELECT amount FROM financial_statement_items ORDER BY id"
                ).scalars()
            )
            years = list(
                connection.exec_driver_sql(
                    "SELECT year FROM financial_statements"
                ).scalars()
            )
            if actual != values or years != [2024]:
                raise RuntimeError(
                    "Migrated statement does not match the source; conversion rolled back."
                )
            if all(value is not None for value in values):
                source_total = values[0] + values[1] - values[2]
                migrated_total = actual[0] + actual[1] - actual[2]
                if source_total != migrated_total:
                    raise RuntimeError("Migrated net worth does not match the source.")
            connection.exec_driver_sql("DROP TABLE personal_finance_annual")
            connection.exec_driver_sql(f"PRAGMA user_version = {SCHEMA_VERSION}")
        return MigrationResult(database_path, True, backup_path, STATEMENT_TABLES)
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database",
        type=Path,
        default=default_database_path(),
        help="SQLite database to convert (defaults to the app database).",
    )
    parser.add_argument(
        "--backup",
        type=Path,
        help="Optional backup path; otherwise a timestamped sibling is used.",
    )
    args = parser.parse_args(argv)
    try:
        result = migrate_database(args.database, args.backup)
    except Exception as error:  # noqa: BLE001 - CLI boundary
        parser.error(str(error))
        return 2
    if result.changed:
        print("Migrated only the 2024 statement; schema is now 2.")
        print(f"Backup: {result.backup}")
    else:
        print("Database already uses schema 2; no changes made.")
    print(f"Database: {result.database}")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised by the CLI
    raise SystemExit(main())
