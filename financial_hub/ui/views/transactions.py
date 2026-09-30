from __future__ import annotations

from datetime import date

from PyQt6.QtCore import QDate, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractSpinBox,
    QComboBox,
    QDateEdit,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from sqlalchemy import select

from ...models import Portfolio, Security, TransactionKind
from ...services.transactions import TransactionInput, create_transaction
from ..dialogs.info import InfoDialog


class TransactionsView(QScrollArea):
    saved = pyqtSignal()

    def __init__(self, session_factory, parent=None) -> None:
        super().__init__(parent)
        self.factory = session_factory
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.content = QWidget()
        self.setWidget(self.content)
        layout = QVBoxLayout(self.content)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        layout.setContentsMargins(4, 4, 12, 24)
        layout.setSpacing(18)

        context = QGroupBox("Transaction context")
        context_form = QFormLayout(context)
        self.portfolio = QComboBox()
        self.security = QLineEdit()
        self.security.setPlaceholderText("Enter an exact symbol, for example 00692")
        self.kind = QComboBox()
        for kind in TransactionKind:
            if kind is not TransactionKind.LEGACY_CASH_FLOW:
                self.kind.addItem(kind.value.replace("_", " ").title(), kind)
        self.trade_date = QDateEdit(QDate.currentDate())
        self.trade_date.setCalendarPopup(True)
        self.trade_date.setMaximumDate(QDate.currentDate())
        context_form.addRow("Portfolio", self.portfolio)
        context_form.addRow("Security", self.security)
        context_form.addRow("Activity", self.kind)
        context_form.addRow("Trade date", self.trade_date)
        layout.addWidget(context)

        values = QGroupBox("Accounting details")
        form = QFormLayout(values)
        form.setContentsMargins(18, 30, 18, 22)
        form.setHorizontalSpacing(24)
        form.setVerticalSpacing(14)
        self.shares = self._number()
        self.amount = self._number()
        form.addRow("Shares", self.shares)
        form.addRow("Amount", self.amount)
        self.help = QLabel()
        self.help.setWordWrap(True)
        self.help.setObjectName("muted")
        self.help.setMinimumHeight(48)
        form.addRow(self.help)
        self.kind.currentIndexChanged.connect(self._kind_changed)
        layout.addWidget(values)

        actions = QHBoxLayout()
        actions.addStretch()
        info_button = QPushButton("Help")
        info_button.clicked.connect(self.show_info)
        actions.addWidget(info_button)
        save = QPushButton("Save Transaction")
        save.setObjectName("primary")
        save.clicked.connect(self.save)
        actions.addWidget(save)
        layout.addLayout(actions)
        layout.addStretch()
        self.reload_context()
        self._kind_changed()

    def show_info(self) -> None:
        InfoDialog(
            "Select a portfolio, enter an exact security symbol, and choose an activity and trade date.\n\n"
            "Buy / Sell: enter shares and amount as non-negative whole numbers.\n"
            "Dividend: enter the paid amount; shares do not apply.\n"
            "Reinvested Dividend: enter added shares; cash flow is zero and dividend income is unchanged.\n"
            "Opening Position: enter existing shares and their initial investment amount.\n"
            "Position Reconciliation: enter legacy shares; this is for legacy logs without shares info.\n\n"
            "Click Save Transaction to save the entry.",
            self,
        ).exec()

    @staticmethod
    def _number() -> QDoubleSpinBox:
        widget = QDoubleSpinBox()
        widget.setDecimals(0)
        widget.setMaximum(999_999_999_999)
        widget.setMinimum(0)
        widget.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        widget.setMinimumHeight(42)
        return widget

    def reload_context(self) -> None:
        selected_portfolio = self.portfolio.currentData()
        with self.factory() as session:
            portfolios = list(
                session.scalars(
                    select(Portfolio)
                    .where(Portfolio.archived_at.is_(None))
                    .order_by(Portfolio.name)
                )
            )
        self.portfolio.clear()
        for item in portfolios:
            self.portfolio.addItem(item.name, item.id)
        self.portfolio.setCurrentIndex(
            max(self.portfolio.findData(selected_portfolio), 0)
        )

    def _kind_changed(self) -> None:
        kind = self.kind.currentData()
        reinvested = kind is TransactionKind.REINVESTED_DIVIDEND
        reconciliation = kind is TransactionKind.POSITION_RECONCILIATION
        dividend = kind is TransactionKind.DIVIDEND
        opening = kind is TransactionKind.OPENING_POSITION
        self.help.setText(
            "A reinvested dividend adds shares with zero owner cash flow and does not count as dividend income."
            if reinvested
            else "A position reconciliation adds legacy shares with zero owner cash flow and does not establish a cost basis."
            if reconciliation
            else "Enter the paid dividend amount; it is included in total dividend income."
            if dividend
            else "Enter the existing shares and their initial or deemed investment amount."
            if opening
            else "Enter shares and amount."
        )
        self._set_applicable(self.shares, not dividend)
        self._set_applicable(self.amount, not (reinvested or reconciliation))

    @staticmethod
    def _set_applicable(widget: QDoubleSpinBox, applicable: bool) -> None:
        """Disable and clear values that cannot apply to the selected activity."""
        widget.setEnabled(applicable)
        if not applicable:
            widget.setValue(0)

    def save(self) -> None:
        portfolio_id = self.portfolio.currentData()
        symbol = self.security.text().strip()
        if portfolio_id is None or not symbol:
            QMessageBox.warning(
                self, "Transaction", "Choose a portfolio and enter a security symbol."
            )
            return
        with self.factory() as session:
            security_id = session.scalar(
                select(Security.id)
                .where(Security.symbol == symbol, Security.active.is_(True))
                .order_by(Security.id)
                .limit(1)
            )
        if security_id is None:
            QMessageBox.warning(
                self,
                "Transaction",
                f'No active security has the exact symbol "{symbol}". Sync the security master first if needed.',
            )
            return
        qdate = self.trade_date.date()
        kind = self.kind.currentData()
        shares, amount = self._signed_values(
            kind, int(self.shares.value()), int(self.amount.value())
        )
        data = TransactionInput(
            portfolio_id=portfolio_id,
            security_id=security_id,
            kind=kind,
            trade_date=date(qdate.year(), qdate.month(), qdate.day()),
            shares_delta=shares,
            amount=amount,
        )
        try:
            with self.factory.begin() as session:
                create_transaction(session, data)
        except Exception as error:  # noqa: BLE001 - report database and validation failures in the UI
            QMessageBox.warning(self, "Transaction not saved", str(error))
            return
        QMessageBox.information(self, "Transaction", "Transaction saved.")
        self.saved.emit()

    @staticmethod
    def _signed_values(
        kind: TransactionKind, shares: int, amount: int
    ) -> tuple[int, int]:
        """Convert the nonnegative form values into the signed ledger values."""
        if kind is TransactionKind.BUY:
            return shares, -amount
        if kind is TransactionKind.SELL:
            return -shares, amount
        if kind is TransactionKind.DIVIDEND:
            return 0, amount
        if kind is TransactionKind.REINVESTED_DIVIDEND:
            return shares, 0
        if kind is TransactionKind.POSITION_RECONCILIATION:
            return shares, 0
        if kind is TransactionKind.OPENING_POSITION:
            return shares, -amount
        # The create form does not offer legacy cash flow, but preserving this
        # branch keeps the helper safe if the activity list changes later.
        return shares, amount
