from __future__ import annotations

from datetime import datetime
from unittest.mock import patch

from PyQt6.QtCore import Qt
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QMessageBox,
    QPushButton,
    QSpinBox,
)

from financial_hub.services.personal_finance import (
    FinancialStatementInput,
    FinancialStatementItemInput,
    MonthlyFinanceInput,
    create_financial_statement,
    list_financial_statements,
    list_monthly_records,
    upsert_monthly_record,
)
from financial_hub.ui.views.personal_finance import (
    MonthlyChartDialog,
    PersonalFinanceView,
    _current_year,
)


def statement_input(year, cash=500, investment=800, debt=100):
    return FinancialStatementInput(
        year,
        (
            FinancialStatementItemInput("asset", "Cash", cash),
            FinancialStatementItemInput("asset", "Investment", investment),
            FinancialStatementItemInput("debt", "Debt", debt),
        ),
    )


def test_personal_finance_view_has_three_tabs_and_preserves_blank_vs_zero(qtbot, db):
    _engine, factory, _ids = db
    view = PersonalFinanceView(factory)
    qtbot.addWidget(view)

    assert view.tabs.count() == 3
    assert view.tabs.tabText(1) == "Yearly Summary"
    assert view.tabs.tabText(2) == "Financial Statement"
    assert (
        view.yearly_table.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers
    )
    assert all(
        not view.yearly_table.item(row, column).flags() & Qt.ItemFlag.ItemIsEditable
        for row in range(view.yearly_table.rowCount())
        for column in range(7)
    )
    assert view.statement_table.rowCount() == 0
    assert view.statement_add_button.isEnabled()
    assert not view.statement_view_button.isEnabled()
    assert view.monthly_table.rowCount() == 13
    assert view.yearly_table.columnCount() == 7

    view.monthly_table.item(0, 1).setText("0")
    view.monthly_table.item(0, 2).setText("1,250")
    assert view.monthly_table.item(0, 3).text() == "-1,250"
    assert view.monthly_table.item(1, 1).text() == ""
    assert view.monthly_table.item(1, 2).text() == ""


def test_personal_finance_view_saves_monthly_and_refreshes_read_only_summary(qtbot, db):
    _engine, factory, _ids = db
    view = PersonalFinanceView(factory)
    qtbot.addWidget(view)
    view.year_selector.setValue(2024)
    view.monthly_table.item(0, 1).setText("100")
    view.monthly_table.item(0, 2).setText("40")
    with patch.object(QMessageBox, "information") as notification:
        view.monthly_save_button.click()
    notification.assert_called_once_with(
        view, "Monthly records", "Monthly records saved successfully."
    )

    with factory() as session:
        monthly = list_monthly_records(session, 2024)
    assert len(monthly) == 12
    assert monthly[0].income == 100
    assert monthly[0].expenditure == 40
    assert monthly[1].income is None

    row = view._yearly_row_index(2024)
    assert row >= 0
    with factory() as session:
        assert list_financial_statements(session) == []
    assert view.yearly_table.item(row, 1).text() == ""
    assert view.yearly_table.item(row, 5).text() == "100"
    assert view.yearly_table.item(row, 6).text() == "40"


def test_yearly_summary_shows_continuous_years_through_current_year(qtbot, db):
    _engine, factory, _ids = db
    current_year = _current_year()
    with factory.begin() as session:
        upsert_monthly_record(
            session, MonthlyFinanceInput(current_year - 4, 1, 100, 40)
        )
        create_financial_statement(session, statement_input(current_year - 2))
        create_financial_statement(
            session, statement_input(current_year + 1, 600, 900, 100)
        )
    view = PersonalFinanceView(factory)
    qtbot.addWidget(view)

    assert [
        view.yearly_table.item(row, 0).text()
        for row in range(view.yearly_table.rowCount())
    ] == [str(year) for year in range(current_year - 4, current_year + 1)]
    assert view.yearly_table.item(2, 1).text() == "500"
    assert view.yearly_table.item(0, 5).text() == "100"
    yearly_tab = view.tabs.widget(1)
    assert not yearly_tab.findChildren(QSpinBox)
    assert all(
        button.text() != "Add Year" for button in yearly_tab.findChildren(QPushButton)
    )


def test_saving_earlier_monthly_year_extends_summary_without_creating_statements(
    qtbot, db
):
    _engine, factory, _ids = db
    view = PersonalFinanceView(factory)
    qtbot.addWidget(view)
    new_year = _current_year() - 2
    view.year_selector.setValue(new_year)
    with patch.object(QMessageBox, "information"):
        view.save_monthly()
    assert view._yearly_row_index(new_year) >= 0
    assert view._yearly_row_index(new_year + 1) >= 0
    with factory() as session:
        assert list_financial_statements(session) == []


def test_reload_preserves_unsaved_monthly_values_and_refreshes_statement_summary(
    qtbot, db
):
    _engine, factory, _ids = db
    view = PersonalFinanceView(factory)
    qtbot.addWidget(view)
    view.monthly_table.item(0, 1).setText("123")
    with factory.begin() as session:
        create_financial_statement(session, statement_input(_current_year() - 1))
    view.reload()
    assert view.monthly_table.item(0, 1).text() == "123"
    assert view._monthly_dirty
    assert view.statement_table.rowCount() == 1
    assert view.yearly_table.item(0, 1).text() == "500"


def test_invalid_monthly_save_does_not_show_success(qtbot, db):
    _engine, factory, _ids = db
    view = PersonalFinanceView(factory)
    qtbot.addWidget(view)
    view.monthly_table.item(0, 1).setText("invalid")
    with (
        patch.object(QMessageBox, "warning") as warning,
        patch.object(QMessageBox, "information") as notification,
    ):
        view.save_monthly()
    warning.assert_called_once()
    notification.assert_not_called()


def test_monthly_chart_opens_for_selected_year_and_reuses_window(qtbot, db):
    _engine, factory, _ids = db
    with factory.begin() as session:
        upsert_monthly_record(session, MonthlyFinanceInput(2024, 1, 100, 40))
        upsert_monthly_record(session, MonthlyFinanceInput(2024, 2, 0, None))
    view = PersonalFinanceView(factory)
    qtbot.addWidget(view)
    view.year_selector.setValue(2024)
    assert not view.findChildren(QWebEngineView)
    button = next(
        button
        for button in view.tabs.widget(0).findChildren(QPushButton)
        if button.text() == "View Chart"
    )
    with patch("plotly.io.to_html", return_value="<html></html>") as render:
        button.click()
        dialog = view.monthly_chart_dialog
        assert dialog.isVisible()
        assert not dialog.isModal()
        assert dialog.minimumWidth() < dialog.maximumWidth()
        assert dialog.year.value() == 2024
        figure = render.call_args.args[0]
        assert figure.layout.barmode == "group"
        assert [trace.name for trace in figure.data] == ["Income", "Spending"]
        assert [dialog.horizon.itemText(i) for i in range(2)] == [
            "Choose year",
            "Past three years",
        ]
        assert isinstance(dialog.income_toggle, QCheckBox)
        assert isinstance(dialog.spending_toggle, QCheckBox)
        assert dialog.income_toggle.text() == "Income"
        assert dialog.spending_toggle.text() == "Spending"
        assert dialog.income_toggle.isChecked()
        assert dialog.spending_toggle.isChecked()
        assert all(trace.visible for trace in figure.data)
        dialog.income_toggle.click()
        assert [trace.visible for trace in render.call_args.args[0].data] == [
            False,
            True,
        ]
        dialog.spending_toggle.click()
        assert [trace.visible for trace in render.call_args.args[0].data] == [
            False,
            False,
        ]
        dialog.income_toggle.click()
        assert [trace.visible for trace in render.call_args.args[0].data] == [
            True,
            False,
        ]
        dialog.spending_toggle.click()
        assert list(figure.data[0].x) == [f"2024-{month:02d}" for month in range(1, 13)]
        assert list(figure.data[0].y) == [100, 0] + [None] * 10
        assert list(figure.data[1].y) == [40] + [None] * 11

        dialog.year.setValue(2023)
        assert all(value is None for value in render.call_args.args[0].data[0].y)
        dialog.close()
        with factory.begin() as session:
            upsert_monthly_record(session, MonthlyFinanceInput(2023, 1, 200, 80))
        button.click()
        assert view.monthly_chart_dialog is dialog
        assert dialog.year.value() == 2023
        assert render.call_args.args[0].data[0].y[0] == 200


def test_monthly_chart_limits_past_three_years_to_last_36_months(qtbot, db):
    _engine, factory, _ids = db
    now = datetime.now().astimezone()
    end_month = now.year * 12 + now.month - 1
    # Include records before and after the horizon, and more than three years.
    with factory.begin() as session:
        for index in range(end_month - 60, end_month + 2):
            upsert_monthly_record(
                session,
                MonthlyFinanceInput(index // 12, index % 12 + 1, index, 10),
            )
    view = PersonalFinanceView(factory)
    qtbot.addWidget(view)
    with patch("plotly.io.to_html", return_value="<html></html>") as render:
        view.show_monthly_chart()
        dialog = view.monthly_chart_dialog
        dialog.horizon.setCurrentIndex(1)
        figure = render.call_args.args[0]
        expected = list(range(end_month - 35, end_month + 1))
        assert list(figure.data[0].x) == [
            f"{index // 12}-{index % 12 + 1:02d}" for index in expected
        ]
        assert list(figure.data[0].y) == expected
        assert list(figure.data[1].y) == [10] * 36
        assert not dialog.year.isVisible()
        dialog.horizon.setCurrentIndex(0)
        assert dialog.year.isVisible()
        assert len(render.call_args.args[0].data[0].x) == 12


def test_monthly_chart_renders_plotly_bars(qtbot, db):
    _engine, factory, _ids = db
    with factory.begin() as session:
        upsert_monthly_record(session, MonthlyFinanceInput(2024, 1, 100, 40))
    dialog = MonthlyChartDialog(factory, 2024)
    qtbot.addWidget(dialog)
    dialog.show()
    with qtbot.waitSignal(dialog.chart.loadFinished, timeout=10000) as loaded:
        dialog.reload()
    assert loaded.args == [True]
    result = []
    dialog.chart.page().runJavaScript(
        "(() => { const chart = document.querySelector('.plotly-graph-div'); "
        "return chart && chart.data && chart.layout.barmode === 'group' "
        "&& chart.data[0].type === 'bar' && chart.data[0].y[0] === 100 "
        "&& chart.data[1].y[0] === 40; })()",
        result.append,
    )
    qtbot.waitUntil(lambda: bool(result), timeout=5000)
    assert result == [True]
