
import sys
import logging

from pathlib import Path

from PySide6.QtWidgets import QApplication

from ui.main_window import MainWindow


def configure_logging():

    log_directory = Path("logs")
    log_directory.mkdir(exist_ok=True)

    logging.basicConfig(
        filename=log_directory / "firmware_manager.log",
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        encoding="utf-8",
    )


def main():

    configure_logging()

    app = QApplication(sys.argv)
    app.setApplicationName("STM32 Firmware Manager")

    window = MainWindow()
    window.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
