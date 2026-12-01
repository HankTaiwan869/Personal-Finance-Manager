from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from PyQt6.QtCore import QFile, QIODeviceBase, QMarginsF, Qt, QThreadPool, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QPageLayout,
    QPageSize,
    QPdfWriter,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextFrameFormat,
    QTextLength,
    QTextTableCellFormat,
    QTextTableFormat,
)
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QVBoxLayout,
)

from ...credentials import get_finmind_token
from ...providers import FinMindProvider
from ...services.personal_finance import (
    FinancialStatementInput,
    FinancialStatementItemInput,
    FinancialStatementReport,
    calculate_financial_statement,
    create_financial_statement,
    current_investment_value,
    get_financial_statement,
    refresh_statement_investment_value,
    update_financial_statement,
)
from ..theme import COLORS
from ..workers import FunctionWorker


def _current_year() -> int:
    return datetime.now().astimezone().year


def _amount_text(value: int | None) -> str:
    return "" if value is None else f"{value:,}"


class FinancialStatementEditorDialog(QDialog):
    data_changed = pyqtSignal()

    def __init__(
        self,
        session_factory,
        year: int | None = None,
        parent=None,
        *,
        rollover_year: int | None = None,
        worker_pool: QThreadPool | None = None,
    ) -> None:
        super().__init__(parent)
        self.factory = session_factory
        self.update_mode = year is not None
        self._worker_pool = worker_pool or QThreadPool.globalInstance()
        self.setWindowTitle(
            "Update Financial Statement"
            if self.update_mode
            else "Add Financial Statement"
        )
        self.resize(760, 520)
        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        controls.addWidget(QLabel("Year"))
        self.year_selector = QSpinBox()
        self.year_selector.setRange(1, 9999)
        self.year_selector.setKeyboardTracking(False)
        self.year_selector.setValue(year or rollover_year or _current_year())
        self.year_selector.setEnabled(not self.update_mode and rollover_year is None)
        controls.addWidget(self.year_selector)
        controls.addStretch()
        if self.update_mode or rollover_year is not None:
            self.investment_update_button = QPushButton("Update investment values")
            self.investment_update_button.clicked.connect(self.update_investment_values)
            controls.addWidget(self.investment_update_button)
        layout.addLayout(controls)
        tables = QHBoxLayout()
        self.assets_table = self._build_items_table("Assets", tables)
        self.debts_table = self._build_items_table("Debts", tables)
        layout.addLayout(tables, 1)
        if self.update_mode:
            with self.factory() as session:
                record = get_financial_statement(session, year)
                for item in record.items:
                    table = (
                        self.assets_table
                        if item.category == "asset"
                        else self.debts_table
                    )
                    self._append_item(table, item.name, item.amount)
        else:
            self._append_item(self.assets_table, "Cash", None)
            self._append_item(self.assets_table, "Investment", None)
            self._add_year_changed()
            self.year_selector.valueChanged.connect(self._add_year_changed)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setObjectName(
            "primary"
        )
        for button in self.buttons.buttons():
            button.setIcon(QIcon())
        self.buttons.accepted.connect(self.save)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    def _build_items_table(self, title: str, layout: QHBoxLayout) -> QTableWidget:
        section = QVBoxLayout()
        section.addWidget(QLabel(title))
        table = QTableWidget(0, 2)
        table.setHorizontalHeaderLabels(("Item", "Amount"))
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        section.addWidget(table)
        controls = QHBoxLayout()
        add = QPushButton("Add item")
        add.clicked.connect(lambda: self._append_item(table, "", None))
        controls.addWidget(add)
        remove = QPushButton("Remove item")
        remove.clicked.connect(lambda: self._remove_item(table))
        controls.addWidget(remove)
        section.addLayout(controls)
        layout.addLayout(section)
        return table

    def _append_item(self, table: QTableWidget, name: str, amount: int | None) -> None:
        row = table.rowCount()
        table.insertRow(row)
        name_item = QTableWidgetItem(name)
        if table is self.assets_table and name in ("Cash", "Investment"):
            name_item.setFlags(name_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        table.setItem(row, 0, name_item)
        table.setItem(row, 1, QTableWidgetItem(_amount_text(amount)))

    def _remove_item(self, table: QTableWidget) -> None:
        row = table.currentRow()
        if row < 0 or (table is self.assets_table and row < 2):
            return
        table.removeRow(row)

    def _add_year_changed(self) -> None:
        value = None
        if self.year_selector.value() == _current_year():
            with self.factory() as session:
                value = current_investment_value(session)
        self.assets_table.item(1, 1).setText(_amount_text(value))

    def update_investment_values(self) -> None:
        today = datetime.now().astimezone().date()
        year = self.year_selector.value()
        if year > today.year:
            self._investment_refresh_error("The statement year has not started.")
            return
        as_of = min(today, date(year, 12, 31))
        self.investment_update_button.setEnabled(False)
        self.investment_update_button.setText("Fetching investment value…")
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)
        factory = self.factory
        worker = FunctionWorker(
            lambda: refresh_statement_investment_value(
                factory, FinMindProvider(get_finmind_token()), as_of
            )
        )
        worker.signals.result.connect(self._investment_refreshed)
        worker.signals.error.connect(self._investment_refresh_error)
        worker.signals.finished.connect(self._investment_refresh_finished)
        self._worker_pool.start(worker)

    def _investment_refreshed(self, value: int) -> None:
        self.assets_table.item(1, 1).setText(_amount_text(value))

    def _investment_refresh_error(self, message: str) -> None:
        QMessageBox.warning(self, "Financial statement", message)

    def _investment_refresh_finished(self) -> None:
        self.investment_update_button.setText("Update investment values")
        self.investment_update_button.setEnabled(True)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(True)

    def save(self) -> None:
        items = []
        for category, table in (
            ("asset", self.assets_table),
            ("debt", self.debts_table),
        ):
            for row in range(table.rowCount()):
                items.append(
                    FinancialStatementItemInput(
                        category,
                        table.item(row, 0).text(),
                        table.item(row, 1).text().strip().replace(",", ""),
                    )
                )
        data = FinancialStatementInput(self.year_selector.value(), tuple(items))
        try:
            with self.factory.begin() as session:
                save = (
                    update_financial_statement
                    if self.update_mode
                    else create_financial_statement
                )
                save(session, data)
        except Exception as error:  # noqa: BLE001 - service/database boundary
            QMessageBox.warning(self, "Financial statement", str(error))
            return
        self.data_changed.emit()
        self.accept()


class FinancialStatementViewDialog(QDialog):
    def __init__(self, session_factory, year: int, parent=None) -> None:
        super().__init__(parent)
        self.factory, self.year = session_factory, year
        self.setWindowTitle(f"Financial Statement — {year}")
        self.setModal(False)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.resize(850, 650)
        layout = QVBoxLayout(self)
        self.browser = QTextBrowser()
        layout.addWidget(self.browser)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        for button in buttons.buttons():
            button.setIcon(QIcon())
        buttons.rejected.connect(self.close)
        layout.addWidget(buttons)
        self.document = None
        self.reload()

    def reload(self) -> None:
        with self.factory() as session:
            report = calculate_financial_statement(session, self.year)
        document = build_statement_document(report, font_size=12)
        document.setParent(self.browser)
        old = self.document
        self.document = document
        self.browser.setDocument(document)
        if old is not None:
            old.deleteLater()


def build_statement_document(
    report: FinancialStatementReport, *, font_size: int = 10
) -> QTextDocument:
    document = QTextDocument()
    document.setDefaultFont(QFont("Arial", font_size))
    document.setDocumentMargin(24)
    cursor = QTextCursor(document)
    centered = QTextBlockFormat()
    centered.setAlignment(Qt.AlignmentFlag.AlignCenter)
    centered.setBottomMargin(8)
    cursor.setBlockFormat(centered)
    title = QTextCharFormat()
    title.setFontPointSize(font_size + 8)
    title.setFontWeight(QFont.Weight.Bold)
    cursor.insertText(f"Financial Statement — {report.year}", title)
    cursor.insertBlock()
    normal = QTextCharFormat()
    normal.setFontPointSize(font_size)
    normal.setFontWeight(QFont.Weight.Normal)
    cursor.setBlockFormat(QTextBlockFormat())
    assets = [item for item in report.items if item.category == "asset"]
    debts = [item for item in report.items if item.category == "debt"]
    item_count = max(len(assets), len(debts))
    rows = item_count + 6
    table_format = QTextTableFormat()
    table_format.setWidth(QTextLength(QTextLength.Type.PercentageLength, 100))
    table_format.setColumnWidthConstraints(
        [
            QTextLength(QTextLength.Type.PercentageLength, width)
            for width in (27, 23, 27, 23)
        ]
    )
    table_format.setBorder(0)
    table_format.setBorderCollapse(True)
    table_format.setCellPadding(6)
    table_format.setCellSpacing(0)
    table_format.setHeaderRowCount(1)
    table = cursor.insertTable(rows, 4, table_format)

    def put(row: int, column: int, text: str, *, bold: bool = False) -> None:
        cell_cursor = table.cellAt(row, column).firstCursorPosition()
        block = QTextBlockFormat()
        block.setAlignment(
            Qt.AlignmentFlag.AlignRight if column % 2 else Qt.AlignmentFlag.AlignLeft
        )
        cell_cursor.setBlockFormat(block)
        char = QTextCharFormat(normal)
        char.setFontWeight(QFont.Weight.Bold if bold else QFont.Weight.Normal)
        cell_cursor.insertText(text, char)

    def total(row: int, column: int, label: str, field: str) -> None:
        put(row, column, label, bold=True)
        value = _amount_text(getattr(report, field))
        if report.yoy is not None:
            change = report.yoy[field]
            value += "\nYoY " + ("—" if change is None else f"{change:+.1f}%")
        put(row, column + 1, value, bold=True)

    put(0, 0, "Assets", bold=True)
    put(0, 2, "Debts", bold=True)
    for column, items in ((0, assets), (2, debts)):
        for row, item in enumerate(items, start=1):
            put(row, column, item.name)
            put(row, column + 1, _amount_text(item.amount))
    total(item_count + 1, 0, "Total Assets", "total_assets")
    total(item_count + 1, 2, "Total Debts", "total_debts")
    table.mergeCells(item_count + 2, 0, 1, 3)
    put(item_count + 2, 0, "Net Worth", bold=True)
    value = _amount_text(report.net_worth)
    if report.yoy is not None:
        change = report.yoy["net_worth"]
        value += "\nYoY " + ("—" if change is None else f"{change:+.1f}%")
    put(item_count + 2, 3, value, bold=True)
    total(item_count + 4, 0, "Income", "income")
    total(item_count + 4, 2, "Spending", "spending")
    total(item_count + 5, 2, "Net Cash Flow", "net_cash_flow")
    cell_format = QTextTableCellFormat()
    cell_format.setBorder(1)
    cell_format.setBorderStyle(QTextFrameFormat.BorderStyle.BorderStyle_Solid)
    cell_format.setBorderBrush(QColor(COLORS["muted"]))
    for row in range(rows):
        for column in range(4):
            table.cellAt(row, column).setFormat(cell_format)
    return document


def export_statement_pdf(report: FinancialStatementReport, destination: Path) -> None:
    output = QFile(str(destination))
    if not output.open(QIODeviceBase.OpenModeFlag.WriteOnly):
        raise OSError(f"Could not write PDF {destination}: {output.errorString()}")
    try:
        writer = QPdfWriter(output)
        writer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
        writer.setPageMargins(QMarginsF(15, 15, 15, 15), QPageLayout.Unit.Millimeter)
        writer.setResolution(96)
        writer.setTitle(f"Financial Statement — {report.year}")
        document = build_statement_document(report)
        document.print(writer)
        del writer
        if output.error() != QFile.FileError.NoError:
            raise OSError(f"Could not write PDF {destination}: {output.errorString()}")
    finally:
        output.close()
    if not destination.is_file() or destination.stat().st_size == 0:
        raise OSError(f"Could not write PDF: {destination}")
