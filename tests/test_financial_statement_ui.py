from datetime import date, datetime
from unittest.mock import patch

import pytest
from PyQt6.QtCore import QItemSelectionModel, QSettings, Qt
from PyQt6.QtWidgets import QMessageBox

from financial_hub.services.personal_finance import (
    FinancialStatementInput,
    FinancialStatementItemInput,
    MonthlyFinanceInput,
    calculate_financial_statement,
    create_financial_statement,
    get_financial_statement,
    list_financial_statements,
    update_financial_statement,
    upsert_monthly_record,
)
from financial_hub.ui.dialogs.financial_statement import (
    FinancialStatementEditorDialog,
    FinancialStatementViewDialog,
    build_statement_document,
    export_statement_pdf,
)
from financial_hub.ui.main_window import MainWindow
from financial_hub.ui.views.personal_finance import PersonalFinanceView


def statement_input(year, investment=800):
    return FinancialStatementInput(
        year,
        (
            FinancialStatementItemInput("asset", "Cash", 500),
            FinancialStatementItemInput("asset", "Investment", investment),
            FinancialStatementItemInput("debt", "Loan", 100),
        ),
    )


def select_years(view, years):
    for row in range(view.statement_table.rowCount()):
        if int(view.statement_table.item(row, 0).text()) in years:
            view.statement_table.selectionModel().select(
                view.statement_table.model().index(row, 0),
                QItemSelectionModel.SelectionFlag.Select
                | QItemSelectionModel.SelectionFlag.Rows,
            )


def test_add_prefill_follows_year_and_protects_required_rows(qtbot, db):
    _engine, factory, _ids = db
    year = datetime.now().astimezone().year
    with patch(
        "financial_hub.ui.dialogs.financial_statement.current_investment_value",
        return_value=1234,
    ) as live:
        dialog = FinancialStatementEditorDialog(factory)
        qtbot.addWidget(dialog)
        assert dialog.assets_table.item(0, 1).text() == ""
        assert dialog.assets_table.item(1, 1).text() == "1,234"
        assert not dialog.assets_table.item(0, 0).flags() & Qt.ItemFlag.ItemIsEditable
        dialog.assets_table.selectRow(0)
        dialog._remove_item(dialog.assets_table)
        assert dialog.assets_table.rowCount() == 2
        dialog.year_selector.setValue(year - 1)
        assert dialog.assets_table.item(1, 1).text() == ""
        live.assert_called_once()
        dialog.year_selector.setValue(year)
        assert live.call_count == 2
        dialog.reject()
    with factory() as session:
        assert list_financial_statements(session) == []


def test_add_custom_items_save_and_duplicate_year_rejected(qtbot, db):
    _engine, factory, _ids = db
    dialog = FinancialStatementEditorDialog(factory)
    qtbot.addWidget(dialog)
    dialog.year_selector.setValue(2024)
    dialog.assets_table.item(0, 1).setText("500")
    dialog._append_item(dialog.assets_table, "Time Deposit", 50_000)
    dialog._append_item(dialog.debts_table, "Loan", 100)
    dialog._append_item(dialog.debts_table, "Remove me", 200)
    dialog.debts_table.selectRow(1)
    dialog._remove_item(dialog.debts_table)
    with qtbot.waitSignal(dialog.data_changed):
        dialog.save()
    with factory() as session:
        report = calculate_financial_statement(session, 2024)
        assert report.total_assets is None  # Historical Investment is unknown.
        assert report.total_debts == 100
        assert [item.name for item in report.items] == [
            "Cash",
            "Investment",
            "Time Deposit",
            "Loan",
        ]
    duplicate = FinancialStatementEditorDialog(factory)
    qtbot.addWidget(duplicate)
    duplicate.year_selector.setValue(2024)
    with patch.object(QMessageBox, "warning") as warning:
        duplicate.save()
    assert "Use Update" in warning.call_args.args[2]
    assert duplicate.result() == 0


@pytest.mark.parametrize("historical", [True, False])
def test_update_preserves_saved_investment_until_explicit_action_and_save(
    qtbot, db, monkeypatch, historical
):
    _engine, factory, _ids = db
    today = datetime.now().astimezone().date()
    year = today.year - 1 if historical else today.year
    cutoff = date(year, 12, 31) if historical else today
    with factory.begin() as session:
        create_financial_statement(session, statement_input(year))
    monkeypatch.setattr(
        "financial_hub.ui.dialogs.financial_statement.get_finmind_token", lambda: ""
    )
    with patch(
        "financial_hub.ui.dialogs.financial_statement.refresh_statement_investment_value",
        return_value=9999,
    ) as refresh:
        dialog = FinancialStatementEditorDialog(factory, year)
        qtbot.addWidget(dialog)
        assert not dialog.year_selector.isEnabled()
        assert dialog.assets_table.item(1, 1).text() == "800"
        refresh.assert_not_called()
        dialog.investment_update_button.click()
        qtbot.waitUntil(dialog.investment_update_button.isEnabled)
        assert dialog.assets_table.item(1, 1).text() == "9,999"
        assert refresh.call_args.args[-1] == cutoff
        dialog.reject()
        with factory() as session:
            assert get_financial_statement(session, year).items[1].amount == 800
        saved = FinancialStatementEditorDialog(factory, year)
        qtbot.addWidget(saved)
        saved.investment_update_button.click()
        qtbot.waitUntil(saved.investment_update_button.isEnabled)
        saved.assets_table.item(0, 1).setText("600")
        saved.debts_table.item(0, 0).setText("Renamed loan")
        saved.save()
    with factory() as session:
        report = calculate_financial_statement(session, year)
        assert report.total_assets == 10599
        assert report.items[-1].name == "Renamed loan"


@pytest.mark.parametrize(
    ("existing", "save"), [(True, True), (False, True), (True, False)]
)
def test_year_end_prompt_opens_statement_and_remembers_save_or_skip(
    qtbot, db, tmp_path, monkeypatch, existing, save
):
    class JanuaryClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2027, 1, 10, 12).astimezone(tz)

    _engine, factory, _ids = db
    with factory.begin() as session:
        if existing:
            create_financial_statement(session, statement_input(2026))
        else:
            upsert_monthly_record(session, MonthlyFinanceInput(2026, 12, income=100))
    for module in ("main_window", "dialogs.financial_statement"):
        monkeypatch.setattr(f"financial_hub.ui.{module}.datetime", JanuaryClock)
    monkeypatch.setattr(
        "financial_hub.ui.main_window.QSettings",
        lambda: QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat),
    )
    monkeypatch.setattr(
        "financial_hub.ui.dialogs.financial_statement.get_finmind_token", lambda: ""
    )

    def launch():
        window = MainWindow(factory)
        qtbot.addWidget(window)
        window.show()
        return window

    def edit(dialog):
        assert (
            dialog.parent().tabs.tabText(dialog.parent().tabs.currentIndex())
            == "Financial Statement"
        )
        assert dialog.year_selector.value() == 2026
        assert dialog.update_mode == existing
        qtbot.waitUntil(lambda: dialog.assets_table.item(1, 1).text() == "1,550")
        if save:
            dialog.save()
        else:
            dialog.reject()
        return dialog.result()

    with (
        patch.object(
            QMessageBox,
            "exec",
            autospec=True,
            side_effect=[
                int(QMessageBox.StandardButton.Yes),
                int(QMessageBox.StandardButton.No),
                int(QMessageBox.StandardButton.No),
            ],
        ) as prompt,
        patch.object(FinancialStatementEditorDialog, "exec", edit),
        patch(
            "financial_hub.ui.dialogs.financial_statement.refresh_statement_investment_value",
            return_value=1550,
        ) as refresh,
    ):
        window = launch()
        qtbot.waitUntil(lambda: window.title.text() == "Personal Finance")
        assert prompt.call_count == 1
        assert refresh.call_args.args[-1] == date(2026, 12, 31)
        window.close()
        prompt.reset_mock()
        launch()
        qtbot.wait(10)
        assert prompt.call_count == (0 if save else 1)
        prompt.reset_mock()
        launch()
        qtbot.wait(10)
        prompt.assert_not_called()

    with factory() as session:
        record = get_financial_statement(session, 2026)
        assert record.items[1].amount == (1550 if save else 800)


def test_view_is_read_only_reuses_windows_and_refreshes_saved_data(qtbot, db):
    _engine, factory, _ids = db
    with factory.begin() as session:
        for year in (2024, 2025):
            create_financial_statement(session, statement_input(year))
    view = PersonalFinanceView(factory)
    qtbot.addWidget(view)
    select_years(view, {2024, 2025})
    assert view.statement_view_button.isEnabled()
    view.view_financial_statements()
    assert set(view.statement_windows) == {2024, 2025}
    window = view.statement_windows[2024]
    assert isinstance(window, FinancialStatementViewDialog)
    assert window.browser.isReadOnly() and not window.isModal()
    assert "Financial Statement — 2024" in window.document.toPlainText()
    assert "1,300" in window.document.toPlainText()
    editor = FinancialStatementEditorDialog(factory, 2024)
    qtbot.addWidget(editor)
    editor.assets_table.item(0, 1).setText("777")
    with factory.begin() as session:
        update_financial_statement(session, statement_input(2024, investment=999))
    view.reload()
    assert "1,499" in window.document.toPlainText()
    assert editor.assets_table.item(0, 1).text() == "777"
    window.close()
    view.view_financial_statements()
    assert view.statement_windows[2024] is window
    assert window.isVisible()


def test_update_selection_opens_sequentially_in_year_order(qtbot, db):
    _engine, factory, _ids = db
    with factory.begin() as session:
        for year in (2025, 2024):
            create_financial_statement(session, statement_input(year))
    view = PersonalFinanceView(factory)
    qtbot.addWidget(view)
    select_years(view, {2025, 2024})
    opened = []

    def edit(dialog):
        opened.append(dialog.year_selector.value())
        dialog.assets_table.item(0, 1).setText("999")
        if dialog.year_selector.value() == 2024:
            dialog.save()
        else:
            dialog.reject()
        return dialog.result()

    with patch.object(FinancialStatementEditorDialog, "exec", edit):
        view.update_financial_statements()
    assert opened == [2024, 2025]
    with factory() as session:
        assert get_financial_statement(session, 2024).items[0].amount == 999
        assert get_financial_statement(session, 2025).items[0].amount == 500


def test_pdf_export_uses_downloads_per_selected_year_and_replaces_only_its_files(
    qtbot, db, tmp_path
):
    _engine, factory, _ids = db
    with factory.begin() as session:
        for year in (2025, 2024):
            create_financial_statement(session, statement_input(year))
    view = PersonalFinanceView(factory)
    qtbot.addWidget(view)
    select_years(view, {2024, 2025})
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    unrelated = downloads / "keep.txt"
    unrelated.write_text("keep")
    existing = downloads / "Financial Statement - 2024.pdf"
    existing.write_text("old")
    with (
        patch(
            "financial_hub.ui.views.personal_finance.user_downloads_path",
            return_value=downloads,
        ),
        patch.object(QMessageBox, "information") as notification,
        patch.object(QMessageBox, "warning") as warning,
    ):
        view.export_financial_statements()
    warning.assert_not_called()
    notification.assert_called_once()
    assert notification.call_args.args[2].index(
        "2024.pdf"
    ) < notification.call_args.args[2].index("2025.pdf")
    for year in (2024, 2025):
        assert (
            (downloads / f"Financial Statement - {year}.pdf")
            .read_bytes()
            .startswith(b"%PDF-")
        )
    assert unrelated.read_text() == "keep"


def test_export_reports_failure(qtbot, db, tmp_path):
    _engine, factory, _ids = db
    with factory.begin() as session:
        create_financial_statement(session, statement_input(2024))
    view = PersonalFinanceView(factory)
    qtbot.addWidget(view)
    select_years(view, {2024})
    with (
        patch(
            "financial_hub.ui.views.personal_finance.user_downloads_path",
            return_value=tmp_path,
        ),
        patch(
            "financial_hub.ui.views.personal_finance.export_statement_pdf",
            side_effect=OSError("Cannot write"),
        ),
        patch.object(QMessageBox, "warning") as warning,
    ):
        view.export_financial_statements()
    assert "2024: Cannot write" in warning.call_args.args[2]


def test_document_and_pdf_support_uneven_items_multiple_pages_and_yoy(
    qtbot, db, tmp_path
):
    _engine, factory, _ids = db
    with factory.begin() as session:
        create_financial_statement(session, statement_input(2023))
        items = statement_input(2024).items + tuple(
            FinancialStatementItemInput("asset", f"Custom asset {index}", 1000)
            for index in range(70)
        )
        create_financial_statement(session, FinancialStatementInput(2024, items))
        upsert_monthly_record(session, MonthlyFinanceInput(2024, 1, 100, 50))
        report = calculate_financial_statement(session, 2024)
    document = build_statement_document(report)
    assert "71,300" in document.toPlainText()
    assert "Net Cash Flow" in document.toPlainText()
    assert "YoY —" in document.toPlainText()
    pdf = tmp_path / "many-items.pdf"
    export_statement_pdf(report, pdf)
    assert pdf.read_bytes().startswith(b"%PDF-")


def test_pdf_writer_reports_unwritable_destination(qtbot, db, tmp_path):
    import pytest

    _engine, factory, _ids = db
    with factory.begin() as session:
        create_financial_statement(session, statement_input(2024))
        report = calculate_financial_statement(session, 2024)
    with pytest.raises(OSError, match="Could not write PDF"):
        export_statement_pdf(report, tmp_path / "missing-directory" / "statement.pdf")


def test_saving_insurance_with_blank_cash_refreshes_assets_and_net_worth(qtbot, db):
    _engine, factory, _ids = db
    year = datetime.now().astimezone().year
    with factory.begin() as session:
        create_financial_statement(
            session,
            FinancialStatementInput(
                year,
                (
                    FinancialStatementItemInput("asset", "Cash", None),
                    FinancialStatementItemInput("asset", "Investment", 2_498_605),
                ),
            ),
        )
    with patch(
        "financial_hub.services.personal_finance.current_investment_value",
        return_value=2_498_605,
    ):
        view = PersonalFinanceView(factory)
        qtbot.addWidget(view)
        select_years(view, {year})
        view.view_financial_statements()

        def edit(dialog):
            dialog._append_item(dialog.assets_table, "Whole Life Insurance", 523_801)
            dialog.save()
            return dialog.result()

        with patch.object(FinancialStatementEditorDialog, "exec", edit):
            view.update_financial_statements()
    row = view._yearly_row_index(year)
    assert view.yearly_table.item(row, 1).text() == "523,801"
    assert view.yearly_table.item(row, 4).text() == "3,022,406"
    assert "3,022,406" in view.statement_windows[year].document.toPlainText()
    with factory() as session:
        report = calculate_financial_statement(session, year)
        assert report.total_assets == report.net_worth == 3_022_406
        assert get_financial_statement(session, year).items[0].amount is None
