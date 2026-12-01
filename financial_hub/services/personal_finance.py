"""CRUD and reporting helpers for the small Personal Finance page."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload, sessionmaker

from ..exceptions import ProviderError, ValidationError
from ..models import FinancialStatement, FinancialStatementItem, MonthlyFinanceRecord
from ..providers.base import SecuritiesProvider
from .analytics import portfolio_summary
from .quotes import refresh_security_quotes


@dataclass(frozen=True, slots=True)
class MonthlyFinanceInput:
    year: int
    month: int
    income: int | None = None
    expenditure: int | None = None


@dataclass(frozen=True, slots=True)
class FinancialStatementItemInput:
    category: str
    name: str
    amount: int | None = None


@dataclass(frozen=True, slots=True)
class FinancialStatementInput:
    year: int
    items: tuple[FinancialStatementItemInput, ...]


@dataclass(frozen=True, slots=True)
class YearlyFinanceSummary:
    """Independent income/expenditure totals and their reporting coverage."""

    year: int
    income: int | None
    expenditure: int | None
    surplus: int | None


@dataclass(frozen=True, slots=True)
class YearlyFinanceRow:
    year: int
    assets: int | None
    investment: int | None
    debt: int | None
    summary: YearlyFinanceSummary

    @property
    def net_worth(self) -> int | None:
        if self.assets is None and self.investment is None and self.debt is None:
            return None
        return (self.assets or 0) + (self.investment or 0) - (self.debt or 0)


@dataclass(frozen=True, slots=True)
class FinancialStatementReport:
    year: int
    items: tuple[FinancialStatementItemInput, ...]
    total_assets: int | None
    total_debts: int | None
    net_worth: int | None
    income: int | None
    spending: int | None
    net_cash_flow: int | None
    yoy: dict[str, Decimal | None] | None


def _integer(value: object, field: str, *, allow_none: bool = False) -> int | None:
    if value is None or (allow_none and isinstance(value, str) and not value.strip()):
        if allow_none:
            return None
        raise ValidationError(f"{field} is required.")
    if isinstance(value, bool):
        raise ValidationError(f"{field} must be a whole number.")
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError) as error:
        raise ValidationError(f"{field} must be a whole number.") from error
    if not number.is_finite() or number != number.to_integral_value():
        raise ValidationError(f"{field} must be a whole number.")
    return int(number)


def _nonnegative(value: object, field: str) -> int | None:
    result = _integer(value, field, allow_none=True)
    if result is not None and result < 0:
        raise ValidationError(f"{field} cannot be negative.")
    return result


def _year(value: object) -> int:
    result = _integer(value, "Year")
    assert result is not None
    if not 1 <= result <= 9999:
        raise ValidationError("Year must be between 1 and 9999.")
    return result


def _month(value: object) -> int:
    result = _integer(value, "Month")
    assert result is not None
    if not 1 <= result <= 12:
        raise ValidationError("Month must be between 1 and 12.")
    return result


def normalize_monthly_input(data: MonthlyFinanceInput) -> MonthlyFinanceInput:
    if not isinstance(data, MonthlyFinanceInput):
        raise ValidationError("Monthly finance data is invalid.")
    return MonthlyFinanceInput(
        year=_year(data.year),
        month=_month(data.month),
        income=_nonnegative(data.income, "Income"),
        expenditure=_nonnegative(data.expenditure, "Expenditure"),
    )


def normalize_statement_input(data: FinancialStatementInput) -> FinancialStatementInput:
    items = []
    names = set()
    for item in data.items:
        name = item.name.strip()
        if item.category not in ("asset", "debt"):
            raise ValidationError("Items must belong to Assets or Debts.")
        if not name or len(name) > 120:
            raise ValidationError("Item names must contain 1 to 120 characters.")
        key = (item.category, name)
        if key in names:
            raise ValidationError("Item names must be unique within their category.")
        names.add(key)
        items.append(
            FinancialStatementItemInput(
                item.category, name, _nonnegative(item.amount, name)
            )
        )
    if not {("asset", "Cash"), ("asset", "Investment")}.issubset(names):
        raise ValidationError("Assets must include Cash and Investment.")
    # Required assets first; custom items retain their input order.
    items.sort(
        key=lambda item: (
            0
            if (item.category, item.name) == ("asset", "Cash")
            else 1
            if (item.category, item.name) == ("asset", "Investment")
            else 2
        )
    )
    return FinancialStatementInput(_year(data.year), tuple(items))


def upsert_monthly_record(
    session: Session, data: MonthlyFinanceInput
) -> MonthlyFinanceRecord:
    """Insert or replace the row identified by ``(year, month)``."""

    data = normalize_monthly_input(data)
    record = session.scalar(
        select(MonthlyFinanceRecord).where(
            MonthlyFinanceRecord.year == data.year,
            MonthlyFinanceRecord.month == data.month,
        )
    )
    if record is None:
        record = MonthlyFinanceRecord(year=data.year, month=data.month)
        session.add(record)
    record.income = data.income
    record.expenditure = data.expenditure
    session.flush()
    return record


def get_monthly_record(
    session: Session, year: int, month: int
) -> MonthlyFinanceRecord | None:
    return session.scalar(
        select(MonthlyFinanceRecord).where(
            MonthlyFinanceRecord.year == _year(year),
            MonthlyFinanceRecord.month == _month(month),
        )
    )


def list_monthly_records(
    session: Session, year: int | None = None
) -> list[MonthlyFinanceRecord]:
    statement = select(MonthlyFinanceRecord)
    if year is not None:
        statement = statement.where(MonthlyFinanceRecord.year == _year(year))
    statement = statement.order_by(
        MonthlyFinanceRecord.year, MonthlyFinanceRecord.month
    )
    return list(session.scalars(statement))


def delete_monthly_record(session: Session, year: int, month: int) -> bool:
    record = get_monthly_record(session, year, month)
    if record is None:
        return False
    session.delete(record)
    session.flush()
    return True


def create_financial_statement(
    session: Session, data: FinancialStatementInput
) -> FinancialStatement:
    data = normalize_statement_input(data)
    if get_financial_statement(session, data.year) is not None:
        raise ValidationError("A statement already exists for this year. Use Update.")
    record = FinancialStatement(year=data.year)
    record.items = [
        FinancialStatementItem(
            category=item.category, name=item.name, amount=item.amount
        )
        for item in data.items
    ]
    session.add(record)
    session.flush()
    return record


def update_financial_statement(
    session: Session, data: FinancialStatementInput
) -> FinancialStatement:
    data = normalize_statement_input(data)
    record = get_financial_statement(session, data.year)
    if record is None:
        raise ValidationError("The financial statement does not exist.")
    record.items.clear()
    session.flush()
    record.items = [
        FinancialStatementItem(
            category=item.category, name=item.name, amount=item.amount
        )
        for item in data.items
    ]
    record.updated_at = func.now()
    session.flush()
    return record


def get_financial_statement(session: Session, year: int) -> FinancialStatement | None:
    return session.scalar(
        select(FinancialStatement)
        .options(selectinload(FinancialStatement.items))
        .where(FinancialStatement.year == _year(year))
    )


def list_financial_statements(session: Session) -> list[FinancialStatement]:
    return list(
        session.scalars(
            select(FinancialStatement)
            .options(selectinload(FinancialStatement.items))
            .order_by(FinancialStatement.year)
        )
    )


def current_investment_value(session: Session) -> int | None:
    return _investment_value(session, datetime.now().astimezone().date())


def _investment_value(session: Session, as_of: date) -> int | None:
    value = portfolio_summary(session, as_of).total_assets
    return (
        None
        if value is None
        else int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))
    )


def refresh_statement_investment_value(
    factory: sessionmaker[Session],
    provider: SecuritiesProvider,
    as_of: date,
) -> int:
    with factory() as session:
        securities = [
            (position.security_id, position.symbol)
            for position in portfolio_summary(session, as_of).positions
            if position.shares
        ]
    result = refresh_security_quotes(
        factory,
        provider,
        datetime.now().astimezone().date(),
        securities,
        end_date=as_of,
    )
    if result.failed:
        failures = "\n".join(f"{symbol}: {reason}" for symbol, reason in result.failed)
        raise ProviderError(
            f"Could not price holdings as of {as_of.isoformat()}.\n{failures}"
        )
    with factory() as session:
        value = _investment_value(session, as_of)
    if value is None:
        raise ProviderError(
            f"Some holdings could not be priced as of {as_of.isoformat()}."
        )
    return value


def _known_total(items: Iterable[FinancialStatementItemInput]) -> int | None:
    items = list(items)
    if any(
        item.amount is None and (item.category == "debt" or item.name == "Investment")
        for item in items
    ):
        return None
    # Blank optional assets do not hide amounts that have been entered.
    values = [item.amount for item in items if item.amount is not None]
    return sum(values) if values or not items else None


def _statement_items(
    record: FinancialStatement,
) -> tuple[FinancialStatementItemInput, ...]:
    return tuple(
        FinancialStatementItemInput(item.category, item.name, item.amount)
        for item in record.items
    )


def _statement_report(
    session: Session, record: FinancialStatement
) -> FinancialStatementReport:
    items = _statement_items(record)
    assets = _known_total(item for item in items if item.category == "asset")
    debts = _known_total(item for item in items if item.category == "debt")
    summary = calculate_yearly_summary(session, record.year)
    return FinancialStatementReport(
        record.year,
        items,
        assets,
        debts,
        None if assets is None or debts is None else assets - debts,
        summary.income,
        summary.expenditure,
        summary.surplus,
        None,
    )


def calculate_financial_statement(
    session: Session, year: int
) -> FinancialStatementReport:
    record = get_financial_statement(session, year)
    if record is None:
        raise ValidationError("The financial statement does not exist.")
    report = _statement_report(session, record)
    previous = get_financial_statement(session, year - 1) if year > 1 else None
    if previous is None:
        return report
    prior = _statement_report(session, previous)
    yoy = {}
    for field in (
        "total_assets",
        "total_debts",
        "net_worth",
        "income",
        "spending",
        "net_cash_flow",
    ):
        current, old = getattr(report, field), getattr(prior, field)
        yoy[field] = (
            None
            if current is None or old is None or old == 0
            else Decimal(current - old) / abs(Decimal(old)) * 100
        )
    return FinancialStatementReport(
        report.year,
        report.items,
        report.total_assets,
        report.total_debts,
        report.net_worth,
        report.income,
        report.spending,
        report.net_cash_flow,
        yoy,
    )


def calculate_yearly_summary(session: Session, year: int) -> YearlyFinanceSummary:
    """Calculate totals from non-null monthly values for ``year``."""

    year_value = _year(year)
    rows = list_monthly_records(session, year_value)
    income_rows = {row.month: row.income for row in rows if row.income is not None}
    expenditure_rows = {
        row.month: row.expenditure for row in rows if row.expenditure is not None
    }
    income_values = list(income_rows.values())
    expenditure_values = list(expenditure_rows.values())
    income = sum(income_values) if income_values else None
    expenditure = sum(expenditure_values) if expenditure_values else None
    # A surplus is meaningful only when both values cover the same months.
    surplus = (
        income - expenditure
        if income is not None
        and expenditure is not None
        and income_rows.keys() == expenditure_rows.keys()
        else None
    )
    return YearlyFinanceSummary(
        year=year_value,
        income=income,
        expenditure=expenditure,
        surplus=surplus,
    )


def list_yearly_finance_rows(
    session: Session, years: Iterable[int] | None = None
) -> list[YearlyFinanceRow]:
    current_year = datetime.now().astimezone().year
    statements = {row.year: row for row in list_financial_statements(session)}
    if years is None:
        saved_years = set(statements) | {
            row.year for row in list_monthly_records(session)
        }
        wanted = range(min(saved_years | {current_year}), current_year + 1)
    else:
        wanted = sorted({_year(year) for year in years})
    live = current_investment_value(session) if current_year in wanted else None
    result = []
    for year in wanted:
        record = statements.get(year)
        items = () if record is None else _statement_items(record)
        assets = (
            None
            if record is None
            else _known_total(
                item
                for item in items
                if item.category == "asset" and item.name != "Investment"
            )
        )
        investment = next(
            (
                item.amount
                for item in items
                if item.category == "asset" and item.name == "Investment"
            ),
            None,
        )
        debt = (
            None
            if record is None
            else _known_total(item for item in items if item.category == "debt")
        )
        result.append(
            YearlyFinanceRow(
                year,
                assets,
                live if year == current_year else investment,
                debt,
                calculate_yearly_summary(session, year),
            )
        )
    return result
