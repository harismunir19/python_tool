import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMenu, QScrollArea
from PySide6.QtCore import QPoint, QSettings
from PySide6.QtGui import QPalette
import serial

from models.hardware_identity import HardwareIdentity
from ui.main_window import MainWindow


class TestMainWindowNavigation(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = MainWindow()

    def tearDown(self):
        self.window.close()
        self.application.processEvents()

    def test_connection_selection_is_initial_and_workflows_are_separate(self):
        self.assertEqual(self.window.workflow_stack.count(), 9)
        self.assertEqual(
            self.window.workflow_stack.currentIndex(),
            self.window.PAGE_CONNECTIONS,
        )
        self.assertTrue(self.window.nav_device_button.isChecked())
        self.assertEqual(self.window.choose_uart_button.text(), "Set up UART")
        self.assertEqual(
            self.window.choose_stlink_button.text(),
            "Set up ST-LINK",
        )
        self.assertEqual(len(self.window._navigation_buttons), 7)
        self.assertTrue(self.window.nav_device_button.isChecked())

        self.window.choose_uart_button.click()
        self.assertEqual(
            self.window.workflow_stack.currentIndex(),
            self.window.PAGE_UART,
        )
        self.assertTrue(self.window.serial_advanced_options.isHidden())
        self.window.serial_advanced_toggle.click()
        self.assertFalse(self.window.serial_advanced_options.isHidden())
        self.window.serial_advanced_toggle.click()
        self.assertTrue(self.window.serial_advanced_options.isHidden())
        self.assertTrue(
            self.window.uart_page.isAncestorOf(self.window.port_combo)
        )
        self.assertTrue(self.window.nav_device_button.isChecked())
        self.assertFalse(
            self.window.uart_page.isAncestorOf(self.window.stlink_combo)
        )

        self.window.nav_device_button.click()
        self.window.choose_stlink_button.click()
        self.assertEqual(
            self.window.workflow_stack.currentIndex(),
            self.window.PAGE_STLINK,
        )
        self.assertTrue(
            self.window.stlink_page.isAncestorOf(self.window.stlink_combo)
        )
        self.assertFalse(
            self.window.stlink_page.isAncestorOf(self.window.port_combo)
        )

        self.window.nav_repository_button.click()
        self.assertEqual(
            self.window.workflow_stack.currentIndex(),
            self.window.PAGE_REPOSITORY,
        )

        self.window.nav_build_button.click()
        self.assertEqual(
            self.window.workflow_stack.currentIndex(),
            self.window.PAGE_BUILD,
        )

        self.window.nav_activity_button.click()
        self.assertEqual(
            self.window.workflow_stack.currentIndex(),
            self.window.PAGE_ACTIVITY,
        )

        self.window.nav_device_button.click()
        self.assertEqual(
            self.window.workflow_stack.currentIndex(),
            self.window.PAGE_CONNECTIONS,
        )

    def test_uart_connection_uses_selected_serial_settings(self):
        serial_manager = MagicMock()
        serial_manager.is_connected = True
        self.window.serial_manager = serial_manager
        self.window.port_combo.addItem("COM7 - Test device", "COM7")
        self.window.port_combo.setCurrentIndex(
            self.window.port_combo.findData("COM7")
        )
        self.window.baud_combo.setCurrentText("57600")
        self.window.data_bits_combo.setCurrentText("7")
        self.window.parity_combo.setCurrentText("Even")
        self.window.stop_bits_combo.setCurrentText("1.5")
        self.window.flow_control_combo.setCurrentText("RTS/CTS")

        self.window.connect_device()

        serial_manager.connect.assert_called_once_with(
            "COM7",
            baudrate=57600,
            bytesize=serial.SEVENBITS,
            parity=serial.PARITY_EVEN,
            stopbits=serial.STOPBITS_ONE_POINT_FIVE,
            rtscts=True,
            xonxoff=False,
        )
        self.assertEqual(
            self.window.workflow_stack.currentIndex(),
            self.window.PAGE_REPOSITORY,
        )

    def test_unmapped_branch_can_be_inspected_without_being_flashable(self):
        branch = {
            "name": "fixed-led",
            "commit_sha": "b" * 40,
            "flashable": False,
            "inspectable": True,
        }
        self.window._branches = [branch]
        self.window.branch_combo.clear()
        self.window.branch_combo.addItem("fixed-led", branch)
        self.window._update_action_states()

        self.assertTrue(self.window.load_branch_button.isEnabled())
        self.assertEqual(
            self.window.load_branch_button.text(),
            "Inspect branch",
        )
        self.assertFalse(branch["flashable"])

    def test_repository_rate_limit_is_not_presented_as_empty_branch_list(self):
        self.window._on_repository_inspection_success({
            "branches": [],
            "releases": [],
            "errors": {
                "branches": (
                    "GitHub API error 403: API rate limit exceeded"
                ),
            },
        })

        self.assertEqual(
            self.window.branch_combo.currentText(),
            "Branch list unavailable",
        )
        self.assertEqual(
            self.window.release_combo.currentText(),
            "No published releases",
        )
        self.assertIn(
            "branch list unavailable",
            self.window.release_label.text(),
        )
        self.assertNotIn("0 branch(es)", self.window.release_label.text())
        self.assertIn("GITHUB_TOKEN", self.window.workflow_instruction.text())

    def test_uart_flash_requires_bootloader_compatible_settings(self):
        serial_manager = MagicMock()
        serial_manager.is_connected = True
        self.window.serial_manager = serial_manager
        directory = "release-fw"
        self.window._available_packages[directory] = {
            "source_type": "release",
            "firmware_name": "Release Firmware",
            "firmware_directory": directory,
            "asset_size": 1024,
            "manifest": {
                "version": "1.0.0",
                "target": {"mcu": "STM32F103RBT6"},
                "flash": {"slot": "fw1"},
            },
        }
        self.window._downloaded_packages[directory] = {
            "firmware_path": "release-fw.bin",
            "firmware_size": 1024,
            "flash_slot": "fw1",
            "firmware_name": "Release Firmware",
            "version": "1.0.0",
        }
        self.window.firmware_combo.addItem("Release firmware", directory)
        self.window.firmware_combo.setCurrentIndex(
            self.window.firmware_combo.findData(directory)
        )
        self.window.flow_control_combo.setCurrentText("RTS/CTS")

        self.window._update_action_states()

        self.assertFalse(self.window.deploy_button.isEnabled())
        self.assertIn(
            "default advanced serial settings",
            self.window.deploy_button.toolTip(),
        )

    def test_stlink_identification_updates_connection_and_disconnect_state(self):
        identity = {
            "device_name": "STM32F101/F102/F103 Medium-density",
            "device_id": "0x410",
            "flash_size_bytes": 131072,
            "profile_message": "Validated family profile.",
            "profile_supported": True,
            "profile_path": "stm32f103rbt6.json",
            "policy_path": "stm32_firmware_platform.json",
            "profile_part_number": "STM32F103RBT6",
            "profile_identification_level": "family",
        }

        self.window._on_stlink_identification_success(identity)

        self.assertEqual(
            self.window.stlink_connection_status.text(),
            "TARGET IDENTIFIED",
        )
        self.assertTrue(self.window.stlink_continue_button.isEnabled())
        self.assertTrue(self.window.stlink_disconnect_button.isEnabled())

        self.window.disconnect_stlink_target()

        self.assertEqual(
            self.window.stlink_connection_status.text(),
            "DISCONNECTED",
        )
        self.assertIsNone(self.window._identified_stm32_target)
        self.assertFalse(self.window.stlink_continue_button.isEnabled())

    def test_hardware_identity_actions_require_supported_stlink_target(self):
        self.window.stlink_combo.addItem("Probe", "STLINK123")
        self.window.stlink_combo.setCurrentIndex(
            self.window.stlink_combo.findData("STLINK123")
        )
        self.window._programmer_cli = "STM32_Programmer_CLI.exe"
        self.window._update_swd_action_states()
        self.assertFalse(
            self.window.hardware_identity_read_button.isEnabled()
        )
        self.assertFalse(self.window.hardware_monitor_button.isEnabled())
        self.assertFalse(
            self.window.hardware_monitor_stop_button.isEnabled()
        )

        self.window._on_stlink_identification_success(
            {
                "device_name": "STM32F101/F102/F103 Medium-density",
                "device_id": "0x410",
                "flash_size_bytes": 131072,
                "profile_message": "Validated family profile.",
                "profile_supported": True,
                "profile_path": "stm32f103rbt6.json",
                "policy_path": "stm32_firmware_platform.json",
                "profile_part_number": "STM32F103RBT6",
                "profile_identification_level": "family",
            }
        )
        self.assertTrue(self.window.hardware_identity_read_button.isEnabled())
        self.assertTrue(self.window.hardware_monitor_button.isEnabled())
        self.assertFalse(
            self.window.hardware_monitor_stop_button.isEnabled()
        )

    def test_stop_monitoring_button_requests_active_worker_stop(self):
        monitor = MagicMock()
        monitor.isRunning.return_value = True
        self.window._hardware_monitor_worker = monitor
        self.window._update_swd_action_states()

        self.assertEqual(
            self.window.hardware_monitor_stop_button.text(),
            "Stop monitoring",
        )
        self.assertTrue(
            self.window.hardware_monitor_stop_button.isEnabled()
        )
        self.window.hardware_monitor_stop_button.click()

        monitor.request_stop.assert_called_once_with()
        self.assertTrue(self.window._hardware_monitor_stopping)
        self.assertFalse(
            self.window.hardware_monitor_stop_button.isEnabled()
        )
        self.assertEqual(
            self.window.hardware_identity_status.text(),
            "Stopping after the current ST-LINK read...",
        )
        self.window._hardware_monitor_worker = None
        self.window._hardware_monitor_stopping = False

    def test_hardware_identity_is_displayed_without_logging_the_uid(self):
        self.window.stlink_combo.addItem("Probe", "STLINK123")
        self.window._programmer_cli = "STM32_Programmer_CLI.exe"
        self.window._on_stlink_identification_success(
            {
                "device_name": "STM32F101/F102/F103 Medium-density",
                "device_id": "0x410",
                "flash_size_bytes": 131072,
                "profile_message": "Validated family profile.",
                "profile_supported": True,
                "profile_path": "stm32f103rbt6.json",
                "policy_path": "stm32_firmware_platform.json",
                "profile_part_number": "STM32F103RBT6",
                "profile_identification_level": "family",
            }
        )
        uid = "00112233445566778899AABB"
        identity = HardwareIdentity(
            mcu_name="STM32F103RBT6",
            hardware_id=5,
            pc0=1,
            pc1=0,
            pc2=1,
            pc3=0,
            uid=uid,
            device_id=0x410,
            revision_id=0x2000,
            read_at=datetime(2026, 12, 1, 12, 0, 0),
        )

        self.window._on_hardware_identity_success(identity)

        self.assertEqual(self.window.hardware_identity_value.text(), "0x05")
        self.assertEqual(
            self.window.hardware_identity_uid.text(),
            "00112233 44556677 8899AABB",
        )
        self.assertNotIn(uid, self.window.global_log_view.toPlainText())

    def test_hardware_identity_failure_requires_target_reidentification(self):
        self.window._identified_stm32_target = {"profile_supported": True}
        self.window._selected_device_profile_path = "device-profile.json"
        self.window._selected_memory_policy_path = "memory-policy.json"

        with patch("ui.swd_integration.QMessageBox.critical"):
            self.window._on_hardware_identity_error("mock read failure")

        self.assertIsNone(self.window._identified_stm32_target)
        self.assertIsNone(self.window._selected_device_profile_path)
        self.assertFalse(self.window.stlink_continue_button.isEnabled())
        self.assertEqual(
            self.window.stlink_connection_status.text(),
            "IDENTIFICATION ERROR",
        )

    def test_disconnect_stops_an_active_hardware_monitor(self):
        monitor = MagicMock()
        monitor.isRunning.return_value = True
        self.window._hardware_monitor_worker = monitor
        self.window._identified_stm32_target = {"profile_supported": True}
        self.window._selected_device_profile_path = "device-profile.json"
        self.window._selected_memory_policy_path = "memory-policy.json"

        self.window.disconnect_stlink_target()

        monitor.request_stop.assert_called_once_with()
        self.assertIsNone(self.window._identified_stm32_target)
        self.assertTrue(self.window._hardware_monitor_stopping)
        self.assertEqual(
            self.window.stlink_connection_status.text(),
            "DISCONNECTED",
        )
        self.window._hardware_monitor_worker = None
        self.window._hardware_monitor_stopping = False

    def test_application_close_requests_monitor_stop(self):
        monitor = MagicMock()
        monitor.isRunning.return_value = True
        self.window._hardware_monitor_worker = monitor
        event = MagicMock()

        with patch("ui.main_window.QMessageBox.warning"):
            self.window.closeEvent(event)

        monitor.request_stop.assert_called_once_with()
        event.ignore.assert_called_once_with()
        event.accept.assert_not_called()
        self.window._hardware_monitor_worker = None
        self.window._hardware_monitor_stopping = False

    def test_theme_styles_interactive_popup_and_menu_states(self):
        self.window.show()
        self.window._show_uart_page()
        self.application.processEvents()

        self.assertTrue(self.window.global_log_view.isHidden())
        self.window.activity_toggle_button.click()
        self.assertFalse(self.window.global_log_view.isHidden())
        self.window.activity_toggle_button.click()
        self.assertTrue(self.window.global_log_view.isHidden())

        self.assertEqual(
            QApplication.instance().style().objectName().lower(),
            "fusion",
        )
        stylesheet = self.window.styleSheet()
        for rule in (
            "QMenu::item:selected",
            "QAbstractItemView::item:selected",
            "QAbstractItemView::item:hover",
            "QPushButton:pressed",
            "QToolButton:focus",
            "QPushButton#navigationButton:focus",
            "QTabBar::tab:selected",
            "QHeaderView::section",
        ):
            self.assertIn(rule, stylesheet)
        self.assertIn("background-color: #F4F7FA", stylesheet)
        self.assertIn("QFrame#navigationSidebar", stylesheet)

        self.window.port_combo.showPopup()
        self.application.processEvents()
        popup_palette = self.window.port_combo.view().palette()
        self.assertEqual(
            popup_palette.color(QPalette.ColorRole.Base).name(),
            "#ffffff",
        )
        self.assertEqual(
            popup_palette.color(QPalette.ColorRole.Text).name(),
            "#1f2937",
        )

        menu = QMenu(self.window)
        menu.ensurePolished()
        self.assertEqual(
            menu.palette().color(QPalette.ColorRole.Window).name(),
            "#ffffff",
        )

    def test_minimum_window_size_has_no_horizontal_page_overflow(self):
        self.window.resize(1240, 820)
        self.window.show()
        self.application.processEvents()
        self.assertEqual(self.window._connection_columns, 2)

        self.window.resize(820, 620)
        self.application.processEvents()
        page_scroll = self.window.workflow_stack.parentWidget().parentWidget()
        self.assertIsInstance(page_scroll, QScrollArea)
        self.assertEqual(self.window._connection_columns, 1)
        self.assertEqual(page_scroll.horizontalScrollBar().maximum(), 0)
        for page_index in range(self.window.workflow_stack.count()):
            self.window.workflow_stack.setCurrentIndex(page_index)
            self.application.processEvents()
            self.assertEqual(
                page_scroll.horizontalScrollBar().maximum(),
                0,
                f"Page {page_index} overflows at the minimum window size",
            )
        self.assertLessEqual(
            max(
                button.mapTo(self.window.sidebar, QPoint(0, 0)).y()
                + button.height()
                for button in self.window._navigation_buttons
            ),
            self.window.sidebar.height(),
        )

    def test_flash_page_becomes_available_for_a_loaded_package(self):
        directory = "application-a"
        self.window._available_packages[directory] = {
            "source_type": "branch",
            "firmware_name": "Application A",
            "firmware_directory": directory,
            "asset_size": 1024,
            "manifest": {
                "version": "1.0.0",
                "target": {"mcu": "STM32F103RBT6"},
                "flash": {"slot": directory},
            },
        }
        self.window.firmware_combo.addItem(
            "Application A",
            directory,
        )
        self.window.firmware_combo.setCurrentIndex(
            self.window.firmware_combo.count() - 1
        )
        self.window._update_action_states()

        self.assertTrue(self.window.nav_programming_button.isEnabled())
        self.window.nav_programming_button.click()
        self.assertEqual(
            self.window.workflow_stack.currentIndex(),
            self.window.PAGE_PROGRAMMING,
        )

    def test_activity_page_remains_available_during_long_operations(self):
        self.window._operation_busy = True
        self.window._update_action_states()

        self.assertTrue(self.window.nav_activity_button.isEnabled())
        self.window.nav_activity_button.click()
        self.assertEqual(
            self.window.workflow_stack.currentIndex(),
            self.window.PAGE_ACTIVITY,
        )

    def test_workspace_defaults_are_persisted(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            settings_path = os.path.join(temp_dir, "settings.ini")
            self.window.settings = QSettings(
                settings_path,
                QSettings.Format.IniFormat,
            )
            self.window.settings_repository_input.setText(
                "https://github.com/owner/project"
            )
            self.window.settings_baud_combo.setCurrentText("57600")
            self.window.settings_data_bits_combo.setCurrentText("7")
            self.window.settings_parity_combo.setCurrentText("Even")

            self.window.save_settings()

            self.assertEqual(
                self.window.settings.value("github/repository"),
                "https://github.com/owner/project",
            )
            self.assertEqual(
                self.window.settings.value("uart/baud_rate"),
                "57600",
            )
            self.assertEqual(
                self.window.settings.value("uart/data_bits"),
                "7",
            )
            self.assertEqual(
                self.window.settings.value("uart/parity"),
                "Even",
            )
            self.assertEqual(
                self.window.repository_input.text(),
                "https://github.com/owner/project",
            )
            self.assertEqual(self.window.baud_combo.currentText(), "57600")

    def test_swd_flash_requires_a_supported_identified_profile(self):
        directory = "application-a"
        self.window._available_packages[directory] = {
            "source_type": "branch",
            "firmware_name": "Application A",
            "firmware_directory": directory,
            "manifest": {
                "version": "1.0.0",
                "target": {"mcu": "STM32F103RBT6"},
                "flash": {"slot": directory},
            },
        }
        self.window._downloaded_packages[directory] = {
            "firmware_path": "application-a.elf",
            "firmware_size": 1024,
        }
        self.window.firmware_combo.addItem("Application A", directory)
        self.window.firmware_combo.setCurrentIndex(
            self.window.firmware_combo.count() - 1
        )
        self.window.stlink_combo.addItem("Probe", "STLINK123")
        self.window.stlink_combo.setCurrentIndex(
            self.window.stlink_combo.count() - 1
        )
        self.window._programmer_cli = "STM32_Programmer_CLI.exe"

        self.window._identified_stm32_target = {
            "profile_supported": False,
        }
        self.window._update_action_states()
        self.assertFalse(self.window.swd_flash_button.isEnabled())

        self.window._identified_stm32_target = {
            "profile_supported": True,
            "profile_part_number": "STM32F103RBT6",
        }
        self.window._selected_device_profile_path = "device.json"
        self.window._selected_memory_policy_path = "memory-policy.json"
        self.window._update_action_states()
        self.assertTrue(self.window.swd_flash_button.isEnabled())


if __name__ == "__main__":
    unittest.main(verbosity=2)
