from PyQt6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QVBoxLayout


class InfoDialog(QDialog):
    def __init__(self, text: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Help")
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(text))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
