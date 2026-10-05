import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QMessageBox

from financial_hub.services.quotes import RefreshResult
from financial_hub.ui.main_window import MainWindow


class DeferredPool:
    def __init__(self):
        self.workers = []

    def start(self, worker):
        self.workers.append(worker)


@pytest.mark.parametrize("outcome", ["success", "partial_failure", "error"])
def test_refresh_blocks_overlap_and_allows_another_attempt(
    qtbot, db, monkeypatch, outcome
):
    _engine, factory, _ids = db
    window = MainWindow(factory)
    qtbot.addWidget(window)
    pool = DeferredPool()
    window.pool = pool
    monkeypatch.setattr(
        "financial_hub.ui.main_window.get_finmind_token", lambda: "test-token"
    )
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    finance_refreshes = []
    monkeypatch.setattr(
        window.personal_finance, "reload", lambda: finance_refreshes.append(True)
    )
    calls = []

    def refresh(*args):
        calls.append(args)
        if outcome == "error":
            raise RuntimeError("Request failed")
        failures = (
            (("0050", "Provider unavailable"),) if outcome == "partial_failure" else ()
        )
        return RefreshResult(("2330",), failures)

    monkeypatch.setattr("financial_hub.ui.main_window.refresh_prices", refresh)

    qtbot.mouseClick(window.dashboard.refresh_button, Qt.MouseButton.LeftButton)
    assert len(pool.workers) == 1
    assert not window.dashboard.refresh_button.isEnabled()

    # Cover button and direct signal entry points while busy.
    qtbot.mouseClick(window.dashboard.refresh_button, Qt.MouseButton.LeftButton)
    window.refresh_prices(None)
    assert len(pool.workers) == 1

    pool.workers[0].run()
    assert len(calls) == 1
    assert len(finance_refreshes) == (0 if outcome == "error" else 1)
    assert window.dashboard.refresh_button.isEnabled()
    assert bool(warnings) == (outcome != "success")
    assert "Refreshing daily prices" not in window.statusBar().currentMessage()
    assert "cached" not in window.statusBar().currentMessage()

    qtbot.mouseClick(window.dashboard.refresh_button, Qt.MouseButton.LeftButton)
    assert len(pool.workers) == 2
    pool.workers[1].run()
    assert len(calls) == 2
    assert window.dashboard.refresh_button.isEnabled()


def test_price_refresh_updates_live_finance_summary_without_changing_statement(
    qtbot, db
):
    from datetime import datetime
    from decimal import Decimal

    from sqlalchemy import select

    from financial_hub.models import Quote, Transaction
    from financial_hub.services.personal_finance import (
        FinancialStatementInput,
        FinancialStatementItemInput,
        create_financial_statement,
        get_financial_statement,
    )

    _engine, factory, (portfolio_id, security_id) = db
    today = datetime.now().astimezone().date()
    with factory.begin() as session:
        create_financial_statement(
            session,
            FinancialStatementInput(
                today.year,
                (
                    FinancialStatementItemInput("asset", "Cash", 1000),
                    FinancialStatementItemInput("asset", "Investment", 888),
                ),
            ),
        )
        session.add(
            Transaction(
                portfolio_id=portfolio_id,
                security_id=security_id,
                kind="BUY",
                trade_date=today,
                shares_delta=10,
                amount=-100,
            )
        )
        session.add(
            Quote(
                security_id=security_id,
                market_date=today,
                refresh_cycle_date=today,
                close=Decimal("12.5"),
            )
        )
    window = MainWindow(factory)
    qtbot.addWidget(window)
    row = window.personal_finance._yearly_row_index(today.year)
    assert window.personal_finance.yearly_table.item(row, 2).text() == "125"
    with factory.begin() as session:
        quote = session.scalar(select(Quote))
        quote.close = Decimal(20)
    window._refresh_complete(RefreshResult(("2330",), ()))
    assert window.personal_finance.yearly_table.item(row, 2).text() == "200"
    with factory() as session:
        assert get_financial_statement(session, today.year).items[1].amount == 888
