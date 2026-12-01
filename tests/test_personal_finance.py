from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import httpx
import pytest
from openpyxl import Workbook
from sqlalchemy import select

from financial_hub.exceptions import ProviderError
from financial_hub.models import (
    FinancialStatementItem,
    MonthlyFinanceRecord,
    Quote,
    Security,
    Transaction,
)
from financial_hub.providers.finmind import FinMindProvider
from financial_hub.services.personal_finance import (
    FinancialStatementInput,
    FinancialStatementItemInput,
    MonthlyFinanceInput,
    YearlyFinanceRow,
    YearlyFinanceSummary,
    calculate_financial_statement,
    calculate_yearly_summary,
    create_financial_statement,
    get_financial_statement,
    list_yearly_finance_rows,
    refresh_statement_investment_value,
    update_financial_statement,
    upsert_monthly_record,
)
from scripts.import_personal_finance import (
    import_personal_finance_workbook,
    read_personal_finance_workbook,
)


def statement_input(year, cash=1000, investment=2000, debt=300):
    return FinancialStatementInput(
        year,
        (
            FinancialStatementItemInput("asset", "Cash", cash),
            FinancialStatementItemInput("asset", "Investment", investment),
            FinancialStatementItemInput("debt", "Debt", debt),
        ),
    )


def test_monthly_and_statement_service_preserves_blanks_and_reports_coverage(db):
    _engine, factory, _ids = db
    with factory.begin() as session:
        upsert_monthly_record(session, MonthlyFinanceInput(2026, 1, 100, 40))
        upsert_monthly_record(session, MonthlyFinanceInput(2026, 2, 200, None))
        upsert_monthly_record(session, MonthlyFinanceInput(2026, 3, 0, 0))
        snapshot = create_financial_statement(session, statement_input(2026))
        summary = calculate_yearly_summary(session, 2026)
        rows = list_yearly_finance_rows(session)
        calculate_report = calculate_financial_statement(session, 2026)

    assert snapshot.items[0].amount == 1_000
    assert summary.income == 300
    assert summary.expenditure == 40
    assert summary.surplus is None
    assert calculate_report.net_worth == 2_700
    current_year = datetime.now().astimezone().year
    current = next(row for row in rows if row.year == current_year)
    assert current.investment == 0  # Empty live portfolio overrides saved Investment.

    with factory() as session:
        blank = session.scalar(
            select(MonthlyFinanceRecord).where(
                MonthlyFinanceRecord.year == 2026,
                MonthlyFinanceRecord.month == 2,
            )
        )
        assert blank is not None and blank.expenditure is None


def _write_reference_workbook(path):  # type: ignore[no-untyped-def]
    workbook = Workbook()
    monthly = workbook.active
    monthly.title = "Income & Expenditure"
    for year, start in ((2024, 5), (2025, 21), (2026, 37)):
        for index in range(12):
            row = start + index
            monthly.cell(row, 2).value = 100 + year - 2024
            monthly.cell(row, 6).value = -50
        # Leave the final three 2026 rows blank, as in the source workbook.
        if year == 2026:
            for row in range(46, 49):
                monthly.cell(row, 2).value = None
                monthly.cell(row, 6).value = None
            monthly.cell(45, 6).value = None
    annual = workbook.create_sheet("Balance Sheet")
    annual.cell(7, 2).value = "2024"
    annual.cell(8, 2).value = 95_527
    annual.cell(11, 2).value = 889_079
    annual.cell(15, 2).value = 50_000
    annual.cell(20, 2).value = 0
    workbook.save(path)


def test_workbook_import_is_fixed_layout_and_idempotent(db, tmp_path):
    _engine, factory, _ids = db
    source = tmp_path / "Personal Finance.xlsx"
    _write_reference_workbook(source)

    data = read_personal_finance_workbook(source)
    assert len(data.monthly) == 33
    assert len(data.annual) == 1
    assert data.annual[0].total_asset_excluding_investment == 145_527
    assert data.annual[0].total_portfolio_value == 889_079
    assert data.annual[0].total_debt == 0

    with factory.begin() as session:
        result = import_personal_finance_workbook(session, source)
    assert (result.imported_monthly, result.imported_annual) == (33, 1)

    with factory.begin() as session:
        result = import_personal_finance_workbook(session, source)
    assert (result.imported_monthly, result.imported_annual) == (0, 0)
    assert (result.skipped_monthly, result.skipped_annual) == (33, 1)

    with factory() as session:
        summary = calculate_yearly_summary(session, 2024)
        assert summary.income == 12 * 100
        assert summary.expenditure == 12 * 50
        assert (
            session.scalar(
                select(FinancialStatementItem.amount).where(
                    FinancialStatementItem.category == "debt"
                )
            )
            == 0
        )


def test_statement_crud_custom_items_and_unknown_totals(db):
    import pytest

    from financial_hub.exceptions import ValidationError

    _engine, factory, _ids = db
    with factory.begin() as session:
        create_financial_statement(session, statement_input(2024, investment=None))
    with factory.begin() as session:
        with pytest.raises(ValidationError, match="Use Update"):
            create_financial_statement(session, statement_input(2024))
        with pytest.raises(ValidationError, match="Cash and Investment"):
            create_financial_statement(session, FinancialStatementInput(2025, ()))
        report = calculate_financial_statement(session, 2024)
        assert report.total_assets is None and report.net_worth is None
        assert report.total_debts == 300
        data = FinancialStatementInput(
            2024,
            statement_input(2024).items
            + (
                FinancialStatementItemInput("asset", "Time Deposit", 50_000),
                FinancialStatementItemInput("debt", "Loan", 700),
            ),
        )
        update_financial_statement(session, data)
        report = calculate_financial_statement(session, 2024)
        assert report.total_assets == 53_000
        assert report.total_debts == 1000
        assert report.net_worth == 52_000
        rows = list_yearly_finance_rows(session, [2024, 2025])
        assert rows[0].assets == 51_000
        assert rows[0].investment == 2000
        assert rows[1].assets is None and rows[1].debt is None
    with factory() as session:
        loaded = get_financial_statement(session, 2024)
    assert [item.name for item in loaded.items] == [
        "Cash",
        "Investment",
        "Debt",
        "Time Deposit",
        "Loan",
    ]


def test_no_debts_is_zero_but_unknown_debt_stays_unknown(db):
    _engine, factory, _ids = db
    with factory.begin() as session:
        create_financial_statement(
            session, FinancialStatementInput(2024, statement_input(2024).items[:2])
        )
        assert calculate_financial_statement(session, 2024).total_debts == 0
        update_financial_statement(session, statement_input(2024, debt=None))
        assert calculate_financial_statement(session, 2024).total_debts is None


def test_yoy_uses_adjacent_saved_statements_and_matching_month_cash_flow(db):
    from decimal import Decimal

    _engine, factory, _ids = db
    with factory.begin() as session:
        create_financial_statement(session, statement_input(2023))
        create_financial_statement(
            session, statement_input(2025, cash=0, investment=100, debt=200)
        )
        assert calculate_financial_statement(session, 2025).yoy is None
        create_financial_statement(
            session, statement_input(2026, cash=0, investment=200, debt=0)
        )
        for year, income in ((2025, 100), (2026, 200)):
            upsert_monthly_record(session, MonthlyFinanceInput(year, 1, income, 50))
        report = calculate_financial_statement(session, 2026)
        assert report.yoy["total_assets"] == Decimal(100)
        assert report.yoy["total_debts"] == Decimal(-100)
        assert report.yoy["net_worth"] == Decimal(
            300
        )  # Previous net worth was negative.
        assert report.yoy["net_cash_flow"] == Decimal(200)
        upsert_monthly_record(session, MonthlyFinanceInput(2026, 2, 0, None))
        report = calculate_financial_statement(session, 2026)
        assert report.net_cash_flow is None and report.yoy["net_cash_flow"] is None
        update_financial_statement(session, statement_input(2025, cash=None, debt=0))
        report = calculate_financial_statement(session, 2026)
        assert report.yoy["total_assets"] == Decimal(-90)
        assert report.yoy["total_debts"] is None


def test_live_investment_uses_today_and_dashboard_rounding_without_saving(
    db, monkeypatch
):
    from datetime import datetime
    from decimal import Decimal
    from types import SimpleNamespace

    from financial_hub.services import personal_finance

    _engine, factory, _ids = db
    calls = []

    def portfolio(session, valuation_date, portfolio_id=None):
        calls.append((valuation_date, portfolio_id))
        return SimpleNamespace(total_assets=Decimal("1234.50"))

    monkeypatch.setattr(personal_finance, "portfolio_summary", portfolio)
    today = datetime.now().astimezone().date()
    with factory.begin() as session:
        create_financial_statement(session, statement_input(today.year, investment=100))
        rows = list_yearly_finance_rows(session, [today.year - 1, today.year])
        assert rows[-1].investment == 1235
        assert rows[0].investment is None
        assert get_financial_statement(session, today.year).items[1].amount == 100
        assert get_financial_statement(session, today.year - 1) is None
    assert calls == [(today, None)]
    monkeypatch.setattr(
        personal_finance,
        "portfolio_summary",
        lambda *args: SimpleNamespace(total_assets=None),
    )
    with factory() as session:
        assert personal_finance.current_investment_value(session) is None


def test_statement_refresh_prices_only_holdings_at_the_cutoff_and_saves_quotes(db):
    _engine, factory, (portfolio_id, security_id) = db
    cutoff = date(2025, 12, 31)
    with factory.begin() as session:
        january_security = Security(symbol="0050")
        session.add(january_security)
        session.flush()
        for held_security, day in (
            (security_id, cutoff),
            (security_id, date(2026, 1, 5)),
            (january_security.id, date(2026, 1, 5)),
        ):
            session.add(
                Transaction(
                    portfolio_id=portfolio_id,
                    security_id=held_security,
                    kind="BUY",
                    trade_date=day,
                    shares_delta=10,
                    amount=-15_500,
                )
            )
        create_financial_statement(session, statement_input(2025))

    def quotes(request):
        assert request.url.params["data_id"] == "2330"
        assert request.url.params["end_date"] == "2025-12-31"
        return httpx.Response(
            200,
            json={"status": 200, "data": [{"date": "2025-12-31", "close": 1550}]},
        )

    provider = FinMindProvider("", transport=httpx.MockTransport(quotes))
    assert refresh_statement_investment_value(factory, provider, cutoff) == 15_500
    with factory() as session:
        quote = session.scalars(select(Quote)).one()
        assert (quote.market_date, quote.close) == (cutoff, Decimal(1550))
        assert get_financial_statement(session, 2025).items[1].amount == 2000

    unavailable = FinMindProvider(
        "",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"status": 200, "data": []})
        ),
    )
    with pytest.raises(ProviderError, match="2330"):
        refresh_statement_investment_value(factory, unavailable, cutoff)


@pytest.mark.parametrize(
    "assets, investment, debt, expected",
    [
        (None, None, None, None),
        (100, None, None, 100),
        (None, 200, None, 200),
        (None, None, 30, -30),
        (100, 200, None, 300),
        (100, None, 30, 70),
        (None, 200, 30, 170),
        (100, 200, 30, 270),
        (0, None, None, 0),
    ],
)
def test_yearly_net_worth_uses_available_values(assets, investment, debt, expected):
    row = YearlyFinanceRow(
        2024, assets, investment, debt, YearlyFinanceSummary(2024, None, None, None)
    )
    assert row.net_worth == expected
