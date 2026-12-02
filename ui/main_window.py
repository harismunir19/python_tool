
import html
import logging
import re
import urllib.parse

from pathlib import Path
from ui.swd_integration import SWDIntegrationMixin

from PySide6.QtCore import QSettings, Qt, QThread, Signal
from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QGridLayout,
    QFormLayout,
    QLabel,
    QPushButton,
    QComboBox,
    QGroupBox,
    QLineEdit,
    QTextEdit,
    QProgressBar,
    QMessageBox,
    QSizePolicy,
    QScrollArea,
    QFrame,
    QStackedWidget,
    QFileDialog,
    QToolButton,
)

import serial
from serial.tools import list_ports

from managers.serial_manager import (
    SerialConnectionManager,
    SerialConnectionError,
)

from managers.github_manager import GitHubManager
from managers.firmware_download_manager import FirmwareDownloadManager
from managers.manifest_validator import ManifestValidator
from managers.uart_deployment_manager import UARTDeploymentManager
from services.branch_firmware_service import BranchFirmwareService
from services.repository_project_build_service import (
    RepositoryProjectBuildService,
)


# ==========================================================
# Background worker: inspect all branches and releases
# ==========================================================

class RepositoryInspectionWorker(QThread):

    succeeded = Signal(dict)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, owner, repository):
        super().__init__()
        self.owner = owner
        self.repository = repository

    def run(self):
        manager = GitHubManager()
        errors = {}
        branches = []
        releases = []

        self.progress.emit("Retrieving repository branches...")
        try:
            response = manager.get_branches(
                self.owner,
                self.repository,
            )
            if not isinstance(response, list):
                raise RuntimeError("GitHub returned an invalid branch list.")

            for item in response:
                if not isinstance(item, dict):
                    continue
                name = item.get("name")
                if not isinstance(name, str) or not name:
                    continue
                commit = item.get("commit")
                sha = commit.get("sha") if isinstance(commit, dict) else None
                valid_sha = (
                    sha.lower()
                    if isinstance(sha, str)
                    and re.fullmatch(r"[0-9a-fA-F]{40}", sha)
                    else None
                )
                branches.append({
                    "name": name,
                    "commit_sha": valid_sha,
                    "flashable": (
                        name in BranchFirmwareService.BRANCH_TARGETS
                        and valid_sha is not None
                    ),
                    "inspectable": valid_sha is not None,
                })
            branches.sort(key=lambda item: item["name"].casefold())
        except Exception as error:
            errors["branches"] = str(error)

        self.progress.emit("Retrieving published releases...")
        try:
            response = manager.get_releases(
                self.owner,
                self.repository,
            )
            if not isinstance(response, list):
                raise RuntimeError("GitHub returned an invalid release list.")

            releases = [
                release
                for release in response
                if (
                    isinstance(release, dict)
                    and isinstance(release.get("tag_name"), str)
                    and release["tag_name"]
                )
            ]
            releases.sort(
                key=lambda release: release.get("published_at", "") or "",
                reverse=True,
            )
        except Exception as error:
            errors["releases"] = str(error)

        if len(errors) == 2:
            self.failed.emit(
                "Could not inspect repository sources.\n\n"
                f"Branches: {errors['branches']}\n"
                f"Releases: {errors['releases']}"
            )
            return

        self.succeeded.emit({
            "branches": branches,
            "releases": releases,
            "errors": errors,
        })


# ==========================================================
# Background worker: Clone and validate branch firmware
# ==========================================================

class BranchFirmwareWorker(QThread):

    succeeded = Signal(dict)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(
        self,
        owner,
        repository,
        branch,
        commit_sha,
        destination_root,
    ):
        super().__init__()
        self.owner = owner
        self.repository = repository
        self.branch = branch
        self.commit_sha = commit_sha
        self.destination_root = destination_root

    def run(self):
        try:
            result = BranchFirmwareService().prepare_branch_firmware(
                owner=self.owner,
                repository=self.repository,
                branch=self.branch,
                expected_commit_sha=self.commit_sha,
                destination_root=self.destination_root,
                progress_callback=self.progress.emit,
            )
            self.succeeded.emit(result)

        except Exception as error:
            self.failed.emit(str(error))


# ==========================================================
# Background worker: Load manifests for selected release
# ==========================================================

class FetchFirmwareWorker(QThread):

    succeeded = Signal(dict)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, owner, repository, release):
        super().__init__()

        self.owner = owner
        self.repository = repository
        self.release = dict(release)

    def run(self):
        try:
            manager = GitHubManager()

            release_tag = self.release.get("tag_name")

            if not release_tag:
                raise RuntimeError(
                    "Selected release does not contain a valid tag."
                )

            assets = self.release.get("assets", [])
            firmware_projects = sorted({
                Path(asset["name"]).stem
                for asset in assets
                if (
                    isinstance(asset, dict)
                    and isinstance(asset.get("name"), str)
                    and asset["name"].lower().endswith(".bin")
                    and Path(asset["name"]).name == asset["name"]
                )
            }, key=str.casefold)
            available_packages = []
            errors = []
            warnings = []

            if not firmware_projects:
                errors.append(
                    "This release contains no top-level .bin firmware assets."
                )

            for firmware_directory in firmware_projects:
                firmware_name = firmware_directory
                self.progress.emit(
                    f"Checking {firmware_name} for {release_tag}..."
                )

                try:
                    manifest = manager.get_firmware_manifest(
                        self.owner,
                        self.repository,
                        release_tag,
                        firmware_directory
                    )

                    valid, validation_errors = (
                        ManifestValidator.validate_data(manifest)
                    )

                    if not valid:
                        if RepositoryProjectBuildService.supports_swd_rebuild(
                            manifest,
                            validation_errors,
                        ):
                            requires_swd_build = True
                            warnings.append(
                                f"{firmware_name}: the published BIN uses "
                                "the UART Flash layout and cannot be flashed "
                                "through ST-LINK; a source build is required."
                            )
                        else:
                            raise RuntimeError(
                                "; ".join(validation_errors)
                            )
                    else:
                        requires_swd_build = False

                    firmware_path = manifest["firmware"]["file"]
                    firmware_filename = Path(firmware_path).name

                    asset = FirmwareDownloadManager._find_release_asset(
                        self.release.get("assets", []),
                        firmware_filename
                    )

                    maximum_size = manifest["flash"]["maximum_size"]

                    if asset["size"] > maximum_size:
                        raise RuntimeError(
                            "Firmware exceeds Flash slot capacity."
                        )

                    available_packages.append({
                        "firmware_name": firmware_name,
                        "firmware_directory": firmware_directory,
                        "manifest": manifest,
                        "asset_size": asset["size"],
                        "source_type": "release",
                        "requires_swd_build": requires_swd_build,
                    })

                    self.progress.emit(
                        f"{firmware_name}: validation passed."
                    )

                except Exception as error:
                    errors.append(
                        f"{firmware_name}: {error}"
                    )

            if not available_packages:
                raise RuntimeError(
                    f"No valid firmware packages were found "
                    f"for release {release_tag}.\n\n"
                    + "\n".join(errors)
                )

            self.succeeded.emit({
                "release": self.release,
                "release_tag": release_tag,
                "packages": available_packages,
                "errors": errors,
                "warnings": warnings,
            })

        except Exception as error:
            self.failed.emit(str(error))


# ==========================================================
# Background worker: Download selected firmware
# ==========================================================

class FirmwareDownloadWorker(QThread):

    progress = Signal(int, str)
    succeeded = Signal(str, dict)
    failed = Signal(str)

    def __init__(
        self,
        owner,
        repository,
        release,
        firmware_directory,
        destination_root
    ):
        super().__init__()

        self.owner = owner
        self.repository = repository
        self.release = dict(release)
        self.firmware_directory = firmware_directory
        self.destination_root = destination_root

    def run(self):
        try:
            manager = FirmwareDownloadManager()

            def report_progress(downloaded, expected):

                if expected <= 0:
                    percentage = 0
                else:
                    percentage = int(
                        downloaded * 100 / expected
                    )

                message = (
                    f"Downloading: {downloaded:,} / "
                    f"{expected:,} bytes"
                )

                self.progress.emit(
                    min(percentage, 100),
                    message
                )

            result = manager.download_firmware(
                owner=self.owner,
                repository=self.repository,
                release=self.release,
                firmware_directory=self.firmware_directory,
                destination_root=self.destination_root,
                progress_callback=report_progress
            )

            self.succeeded.emit(
                self.firmware_directory,
                result
            )

        except Exception as error:
            self.failed.emit(str(error))


class ReleaseProjectBuildWorker(QThread):

    succeeded = Signal(dict)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(
        self,
        owner,
        repository,
        release_tag,
        package,
        destination_root,
    ):
        super().__init__()
        self.owner = owner
        self.repository = repository
        self.release_tag = release_tag
        self.package = dict(package)
        self.destination_root = destination_root

    def run(self):
        try:
            result = RepositoryProjectBuildService().build_release_project(
                owner=self.owner,
                repository=self.repository,
                release_tag=self.release_tag,
                firmware_directory=self.package["firmware_directory"],
                manifest=self.package["manifest"],
                destination_root=self.destination_root,
                progress_callback=self.progress.emit,
            )
            result["source_package_key"] = (
                self.package["firmware_directory"]
            )
            self.succeeded.emit(result)
        except Exception as error:
            self.failed.emit(str(error))


# ==========================================================
# Background worker: UART firmware deployment
# ==========================================================

class DeploymentWorker(QThread):

    progress = Signal(int, str)
    succeeded = Signal(dict)
    failed = Signal(str, bool)

    def __init__(self, serial_manager, firmware_package):
        super().__init__()

        self.serial_manager = serial_manager
        self.firmware_package = dict(firmware_package)

    @staticmethod
    def _is_potentially_incomplete(error_message):

        message = error_message.lower()

        risk_stages = (
            "flash erase",
            "second-pass",
            "final flash crc",
        )

        return any(stage in message for stage in risk_stages)

    def run(self):
        try:
            self.progress.emit(
                0,
                "Validating firmware before deployment..."
            )

            def report_progress(stage, completed, total):

                if total <= 0:
                    percentage = 0

                elif stage == "first-pass chunk":
                    percentage = 5 + int(
                        completed * 45 / total
                    )

                elif stage == "second-pass chunk":
                    percentage = 50 + int(
                        completed * 45 / total
                    )

                elif stage == "complete":
                    percentage = 100

                else:
                    percentage = 0

                self.progress.emit(
                    min(percentage, 100),
                    f"{stage}: {completed:,} / {total:,} bytes"
                )

            deployment_manager = UARTDeploymentManager(
                serial_manager=self.serial_manager,
                ack_timeout=10.0,
                command_delay=0.1,
            )

            result = deployment_manager.deploy(
                package=self.firmware_package,
                progress_callback=report_progress,
            )

            self.succeeded.emit(result)

        except Exception as error:

            message = str(error)

            potentially_incomplete = (
                self._is_potentially_incomplete(message)
            )

            self.failed.emit(
                message,
                potentially_incomplete
            )


# ==========================================================
# Main application window
# ==========================================================

class MainWindow(SWDIntegrationMixin, QMainWindow):

    WIDE_BREAKPOINT = 900
    MEDIUM_BREAKPOINT = 640
    PAGE_DASHBOARD = 0
    PAGE_CONNECTIONS = 1
    PAGE_UART = 2
    PAGE_STLINK = 3
    PAGE_REPOSITORY = 4
    PAGE_BUILD = 5
    PAGE_PROGRAMMING = 6
    PAGE_SETTINGS = 7
    PAGE_ACTIVITY = 8

    def __init__(self):
        super().__init__()

        application = QApplication.instance()
        if application is not None:
            application.setStyle("Fusion")

        self.setWindowTitle("STM32 Firmware Manager")
        self.resize(1240, 820)
        self.setMinimumSize(820, 620)

        self.serial_manager = SerialConnectionManager()

        self.logger = logging.getLogger("FirmwareManager")
        self.settings = QSettings(
            "STM32 Firmware Manager",
            "STM32 Firmware Manager",
        )

        self._info_columns = None
        self._connection_columns = None

        self._release = None
        self._releases = []
        self._branches = []

        self._repository_owner = None
        self._repository_name = None

        self._available_packages = {}
        self._downloaded_packages = {}

        self._active_worker = None
        self._operation_busy = False

        self.download_directory = (
            Path(__file__).resolve().parent.parent
            / "downloads"
        )

        self._init_swd_integration()
        self._build_ui()
        self._apply_styles()
        self._load_settings()
        self._update_responsive_layout()
        self.refresh_ports()
        self._update_action_states()

        self.log("Application started.")
        self.log("GitHub release history integration enabled.")
        self.log("UART firmware deployment integration enabled.")

    # ------------------------------------------------------
    # UI construction
    # ------------------------------------------------------

    def _build_ui(self):
        central = QWidget()
        central.setObjectName("content")
        self.setCentralWidget(central)

        root_layout = QHBoxLayout(central)
        root_layout.setContentsMargins(18, 16, 18, 16)
        root_layout.setSpacing(18)

        self.sidebar = QFrame()
        self.sidebar.setObjectName("navigationSidebar")
        self.sidebar.setFixedWidth(184)
        sidebar_layout = QVBoxLayout(self.sidebar)
        sidebar_layout.setContentsMargins(14, 18, 14, 16)
        sidebar_layout.setSpacing(6)

        brand = QLabel("STM32")
        brand.setObjectName("sidebarBrand")
        sidebar_layout.addWidget(brand)

        brand_caption = QLabel("FIRMWARE MANAGER")
        brand_caption.setObjectName("sidebarCaption")
        sidebar_layout.addWidget(brand_caption)
        sidebar_layout.addSpacing(20)

        navigation_label = QLabel("WORKFLOW")
        navigation_label.setObjectName("sidebarSection")
        sidebar_layout.addWidget(navigation_label)

        navigation_items = (
            (
                "nav_dashboard_button",
                "Overview",
                self.PAGE_DASHBOARD,
                self._show_dashboard_page,
            ),
            (
                "nav_device_button",
                "Connect",
                self.PAGE_CONNECTIONS,
                self._show_device_page,
            ),
            (
                "nav_repository_button",
                "Firmware",
                self.PAGE_REPOSITORY,
                self._show_repository_page,
            ),
            (
                "nav_build_button",
                "Build",
                self.PAGE_BUILD,
                self._show_build_page,
            ),
            (
                "nav_programming_button",
                "Flash",
                self.PAGE_PROGRAMMING,
                self._show_firmware_page,
            ),
            (
                "nav_settings_button",
                "Preferences",
                self.PAGE_SETTINGS,
                self._show_settings_page,
            ),
            (
                "nav_activity_button",
                "Activity",
                self.PAGE_ACTIVITY,
                self._show_activity_page,
            ),
        )
        self._navigation_buttons = []
        for attribute, label, page_index, handler in navigation_items:
            button = QPushButton(label)
            button.setObjectName("navigationButton")
            button.setCheckable(True)
            button.setProperty("pageIndex", page_index)
            button.clicked.connect(handler)
            setattr(self, attribute, button)
            self._navigation_buttons.append(button)
            sidebar_layout.addWidget(button)
        sidebar_layout.addStretch(1)

        sidebar_note = QLabel(
            "Review the firmware details before flashing."
        )
        sidebar_note.setObjectName("sidebarNote")
        self._set_wrapped_label(sidebar_note)
        sidebar_layout.addWidget(sidebar_note)
        root_layout.addWidget(self.sidebar)

        workspace = QWidget()
        main_layout = QVBoxLayout(workspace)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(14)
        root_layout.addWidget(workspace, 1)

        # Header

        header_layout = QHBoxLayout()
        header_layout.setSpacing(12)

        title = QLabel("STM32 Firmware Manager")
        title.setObjectName("mainTitle")
        self._set_wrapped_label(title)

        subtitle = QLabel(
            "Connect a board, choose firmware, then upload it."
        )
        subtitle.setObjectName("subtitle")

        title_layout = QVBoxLayout()
        title_layout.setSpacing(2)
        title_layout.addWidget(title)
        title_layout.addWidget(subtitle)

        header_layout.addLayout(title_layout, 1)

        self.connection_status = QLabel("DISCONNECTED")
        self.connection_status.setObjectName("disconnected")
        self.connection_status.setAlignment(
            Qt.AlignmentFlag.AlignCenter
        )

        self.connection_status.setSizePolicy(
            QSizePolicy.Policy.Fixed,
            QSizePolicy.Policy.Fixed
        )

        header_layout.addWidget(
            self.connection_status,
            0,
            Qt.AlignmentFlag.AlignVCenter
        )

        self.operation_status = QLabel("READY")
        self.operation_status.setObjectName("operationReady")
        self.operation_status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header_layout.addWidget(
            self.operation_status,
            0,
            Qt.AlignmentFlag.AlignVCenter,
        )

        main_layout.addLayout(header_layout)

        self.workflow_stack = QStackedWidget()
        self.workflow_stack.setObjectName("workflowStack")

        self.dashboard_page = QWidget()
        self.dashboard_page.setObjectName("dashboardPage")
        self.dashboard_page_layout = QVBoxLayout(self.dashboard_page)
        self.dashboard_page_layout.setContentsMargins(0, 0, 0, 0)
        self.dashboard_page_layout.setSpacing(14)

        self.device_page = QWidget()
        self.device_page.setObjectName("connectionsPage")
        self.device_page_layout = QVBoxLayout(self.device_page)
        self.device_page_layout.setContentsMargins(0, 0, 0, 0)
        self.device_page_layout.setSpacing(14)

        self.uart_page = QWidget()
        self.uart_page.setObjectName("uartPage")
        self.uart_page_layout = QVBoxLayout(self.uart_page)
        self.uart_page_layout.setContentsMargins(0, 0, 0, 0)
        self.uart_page_layout.setSpacing(14)

        self.stlink_page = QWidget()
        self.stlink_page.setObjectName("stlinkPage")
        self.stlink_page_layout = QVBoxLayout(self.stlink_page)
        self.stlink_page_layout.setContentsMargins(0, 0, 0, 0)
        self.stlink_page_layout.setSpacing(14)

        self.repository_page = QWidget()
        self.repository_page.setObjectName("repositoryPage")
        self.repository_page_layout = QVBoxLayout(
            self.repository_page
        )
        self.repository_page_layout.setContentsMargins(0, 0, 0, 0)
        self.repository_page_layout.setSpacing(14)

        self.firmware_page = QWidget()
        self.firmware_page.setObjectName("programmingPage")
        self.firmware_page_layout = QVBoxLayout(
            self.firmware_page
        )
        self.firmware_page_layout.setContentsMargins(0, 0, 0, 0)
        self.firmware_page_layout.setSpacing(14)

        self.build_page = QWidget()
        self.build_page.setObjectName("buildPage")
        self.build_page_layout = QVBoxLayout(self.build_page)
        self.build_page_layout.setContentsMargins(0, 0, 0, 0)
        self.build_page_layout.setSpacing(14)

        self.settings_page = QWidget()
        self.settings_page.setObjectName("settingsPage")
        self.settings_page_layout = QVBoxLayout(self.settings_page)
        self.settings_page_layout.setContentsMargins(0, 0, 0, 0)
        self.settings_page_layout.setSpacing(14)

        self.activity_page = QWidget()
        self.activity_page.setObjectName("activityPage")
        self.activity_page_layout = QVBoxLayout(self.activity_page)
        self.activity_page_layout.setContentsMargins(0, 0, 0, 0)
        self.activity_page_layout.setSpacing(14)

        self.workflow_stack.addWidget(self.dashboard_page)
        self.workflow_stack.addWidget(self.device_page)
        self.workflow_stack.addWidget(self.uart_page)
        self.workflow_stack.addWidget(self.stlink_page)
        self.workflow_stack.addWidget(self.repository_page)
        self.workflow_stack.addWidget(self.build_page)
        self.workflow_stack.addWidget(self.firmware_page)
        self.workflow_stack.addWidget(self.settings_page)
        self.workflow_stack.addWidget(self.activity_page)
        self.workflow_stack.setCurrentIndex(self.PAGE_CONNECTIONS)

        self.page_scroll = QScrollArea()
        self.page_scroll.setObjectName("scroll")
        self.page_scroll.setWidgetResizable(True)
        self.page_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.page_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.page_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.page_scroll.setWidget(self.workflow_stack)
        main_layout.addWidget(self.page_scroll, 1)

        self._add_page_heading(
            self.dashboard_page_layout,
            "Dashboard",
            "A live overview of the selected device, firmware, tools, and "
            "the most recent operation.",
        )
        self._build_dashboard_page()
        self._build_settings_page()

        # Connection method selection
        self._add_page_heading(
            self.device_page_layout,
            "Connect a board",
            "Choose how your board is connected. You can change this later.",
        )
        self.connection_options_layout = QGridLayout()
        self.connection_options_layout.setHorizontalSpacing(14)
        self.connection_options_layout.setVerticalSpacing(14)

        uart_option = QGroupBox("USB-serial (UART)")
        uart_option_layout = QVBoxLayout(uart_option)
        uart_option_layout.setSpacing(10)
        uart_description = QLabel(
            "Use a USB-to-serial adapter and the board's serial bootloader."
        )
        self._set_wrapped_label(uart_description)
        uart_option_layout.addWidget(uart_description)
        self.choose_uart_button = QPushButton("Set up UART")
        self.choose_uart_button.setObjectName("primaryAction")
        self.choose_uart_button.clicked.connect(self._show_uart_page)
        uart_option_layout.addWidget(self.choose_uart_button)

        stlink_option = QGroupBox("ST-LINK")
        stlink_option_layout = QVBoxLayout(stlink_option)
        stlink_option_layout.setSpacing(10)
        stlink_description = QLabel(
            "Use an ST-LINK probe to identify and program a supported board."
        )
        self._set_wrapped_label(stlink_description)
        stlink_option_layout.addWidget(stlink_description)
        self.choose_stlink_button = QPushButton("Set up ST-LINK")
        self.choose_stlink_button.setObjectName("primaryAction")
        self.choose_stlink_button.clicked.connect(self._show_stlink_page)
        stlink_option_layout.addWidget(self.choose_stlink_button)
        self._connection_option_cards = (uart_option, stlink_option)
        self.device_page_layout.addLayout(self.connection_options_layout)
        self.device_page_layout.addStretch(1)

        # UART connection workflow
        self._add_page_heading(
            self.uart_page_layout,
            "UART connection",
            "Choose the port used by your USB-to-serial adapter. The default "
            "settings work with supported firmware uploads.",
        )
        uart_group = QGroupBox("Connection Settings")
        device_layout = QFormLayout(uart_group)
        device_layout.setHorizontalSpacing(12)
        device_layout.setVerticalSpacing(10)
        device_layout.setFormAlignment(Qt.AlignmentFlag.AlignTop)
        device_layout.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow
        )

        self.port_combo = QComboBox()
        self.port_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.port_combo.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed
        )
        port_controls = QHBoxLayout()
        port_controls.addWidget(self.port_combo, 1)
        self.refresh_button = QPushButton("Rescan")
        self.refresh_button.clicked.connect(self.refresh_ports)
        self.refresh_button.setCursor(
            Qt.CursorShape.PointingHandCursor
        )
        port_controls.addWidget(self.refresh_button)
        device_layout.addRow("Port", port_controls)

        self.baud_combo = QComboBox()
        self.baud_combo.addItems(
            ["115200", "57600", "38400", "19200", "9600"]
        )
        self.baud_combo.setCurrentText("115200")
        self.baud_combo.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed
        )
        device_layout.addRow("Speed (baud)", self.baud_combo)

        self.data_bits_combo = QComboBox()
        self.data_bits_combo.addItems(["8", "7", "6", "5"])

        self.parity_combo = QComboBox()
        self.parity_combo.addItems(["None", "Even", "Odd"])

        self.stop_bits_combo = QComboBox()
        self.stop_bits_combo.addItems(["1", "1.5", "2"])

        self.flow_control_combo = QComboBox()
        self.flow_control_combo.addItems(["None", "RTS/CTS", "XON/XOFF"])

        self.serial_advanced_options = QWidget()
        advanced_layout = QFormLayout(self.serial_advanced_options)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_layout.setVerticalSpacing(8)
        advanced_layout.addRow("Data bits", self.data_bits_combo)
        advanced_layout.addRow("Parity", self.parity_combo)
        advanced_layout.addRow("Stop bits", self.stop_bits_combo)
        advanced_layout.addRow("Flow control", self.flow_control_combo)
        self.serial_advanced_options.hide()

        self.serial_advanced_toggle = QToolButton()
        self.serial_advanced_toggle.setText("Advanced serial settings")
        self.serial_advanced_toggle.setCheckable(True)
        self.serial_advanced_toggle.setArrowType(Qt.ArrowType.RightArrow)

        def toggle_advanced_settings(expanded):
            self.serial_advanced_options.setVisible(expanded)
            self.serial_advanced_toggle.setArrowType(
                Qt.ArrowType.DownArrow
                if expanded
                else Qt.ArrowType.RightArrow
            )

        self.serial_advanced_toggle.toggled.connect(
            toggle_advanced_settings
        )
        device_layout.addRow("", self.serial_advanced_toggle)
        device_layout.addRow("", self.serial_advanced_options)

        connection_buttons = QHBoxLayout()
        connection_buttons.addStretch(1)
        self.connect_button = QPushButton("Connect")
        self.connect_button.clicked.connect(self.connect_device)
        self.connect_button.setCursor(
            Qt.CursorShape.PointingHandCursor
        )
        connection_buttons.addWidget(self.connect_button)
        self.disconnect_button = QPushButton("Disconnect")
        self.disconnect_button.clicked.connect(self.disconnect_device)
        self.disconnect_button.setEnabled(False)
        self.disconnect_button.setCursor(
            Qt.CursorShape.PointingHandCursor
        )
        connection_buttons.addWidget(self.disconnect_button)
        device_layout.addRow("", connection_buttons)

        self.uart_connection_status = QLabel("DISCONNECTED")
        self.uart_connection_status.setObjectName("disconnected")
        device_layout.addRow("Status", self.uart_connection_status)

        self.uart_page_layout.addWidget(uart_group)
        uart_navigation = QHBoxLayout()
        self.uart_back_button = QPushButton("Change connection")
        self.uart_back_button.clicked.connect(self._show_device_page)
        self.uart_continue_button = QPushButton("Choose firmware")
        self.uart_continue_button.setObjectName("primaryAction")
        self.uart_continue_button.clicked.connect(
            self._show_repository_page
        )
        uart_navigation.addWidget(self.uart_back_button)
        uart_navigation.addStretch(1)
        uart_navigation.addWidget(self.uart_continue_button)
        self.uart_page_layout.addLayout(uart_navigation)
        self.uart_page_layout.addStretch(1)

        # ST-LINK connection workflow
        self._add_page_heading(
            self.stlink_page_layout,
            "ST-LINK connection",
            "Discover and select a probe, then connect to identify the MCU. "
            "The optional hardware-identity read temporarily configures "
            "PC0-PC3 and restores their original settings and CPU state; it "
            "does not change Flash. Firmware actions require a validated "
            "profile and memory policy.",
        )
        self._build_stlink_device_ui(self.stlink_page_layout)

        self._add_page_heading(
            self.repository_page_layout,
            "Choose firmware",
            "Enter a GitHub repository, then select a release or branch.",
        )

        # GitHub firmware source

        self.github_group = QGroupBox("Firmware Repository")
        github_layout = QVBoxLayout(self.github_group)
        github_layout.setSpacing(9)

        def add_source_row(label_text, combo, action_button):
            github_layout.addWidget(QLabel(label_text))
            row = QHBoxLayout()
            row.addWidget(combo, 1)
            row.addWidget(action_button)
            github_layout.addLayout(row)

        self.workflow_instruction = QLabel(
            "The app checks the available releases and branches, then shows "
            "firmware that can be safely used with the connected board."
        )
        self.workflow_instruction.setObjectName("workflowInstruction")
        self._set_wrapped_label(self.workflow_instruction)
        github_layout.addWidget(self.workflow_instruction)
        github_layout.addWidget(QLabel("Repository address"))

        self.repository_input = QLineEdit()
        self.repository_input.setPlaceholderText(
            "https://github.com/username/repository"
        )

        self.repository_input.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed
        )
        repository_row = QHBoxLayout()
        repository_row.addWidget(self.repository_input, 1)
        self.fetch_button = QPushButton("Load Repository")
        self.fetch_button.clicked.connect(self.fetch_firmware)
        self.fetch_button.setCursor(
            Qt.CursorShape.PointingHandCursor
        )

        repository_row.addWidget(self.fetch_button)
        github_layout.addLayout(repository_row)

        # Release version selector

        self.release_combo = QComboBox()
        self.release_combo.addItem(
            "Load repository first",
            None
        )
        self.release_combo.setMinimumContentsLength(12)
        self.release_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.release_combo.setEnabled(False)

        self.release_combo.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Fixed
        )

        self.release_combo.currentIndexChanged.connect(
            self._on_release_selection_changed
        )

        self.load_release_button = QPushButton("Load release")
        self.load_release_button.setEnabled(False)
        self.load_release_button.clicked.connect(
            self.load_selected_release
        )
        self.load_release_button.setCursor(
            Qt.CursorShape.PointingHandCursor
        )

        add_source_row(
            "Releases",
            self.release_combo,
            self.load_release_button,
        )

        self.branch_combo = QComboBox()
        self.branch_combo.addItem("Load repository first", None)
        self.branch_combo.setMinimumContentsLength(12)
        self.branch_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.branch_combo.setEnabled(False)
        self.branch_combo.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Fixed
        )
        self.branch_combo.currentIndexChanged.connect(
            self._on_branch_selection_changed
        )
        self.load_branch_button = QPushButton("Build & load")
        self.load_branch_button.setToolTip(
            "Mapped branches are clean-built with STM32CubeIDE when project "
            "files are present, then validated. This does not flash the MCU."
        )
        self.load_branch_button.setEnabled(False)
        self.load_branch_button.clicked.connect(
            self.load_selected_branch
        )
        self.load_branch_button.setCursor(
            Qt.CursorShape.PointingHandCursor
        )
        add_source_row("Branches", self.branch_combo, self.load_branch_button)

        # Firmware package selector

        self.firmware_combo = QComboBox()
        self.firmware_combo.addItem(
            "Choose a release or branch",
            None
        )
        self.firmware_combo.setMinimumContentsLength(12)
        self.firmware_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.firmware_combo.setEnabled(False)

        self.firmware_combo.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Fixed
        )

        self.firmware_combo.currentIndexChanged.connect(
            self.update_firmware_information
        )

        self.download_button = QPushButton("Download firmware")
        self.download_button.setEnabled(False)
        self.download_button.clicked.connect(
            self.download_selected_firmware
        )
        self.download_button.setCursor(
            Qt.CursorShape.PointingHandCursor
        )

        add_source_row(
            "Firmware",
            self.firmware_combo,
            self.download_button,
        )

        self.release_label = QLabel("Release: Not selected")
        self._set_wrapped_label(self.release_label)

        github_layout.addWidget(self.release_label)

        self.repository_page_layout.addWidget(self.github_group, 1)

        # Firmware information

        firmware_group = QGroupBox("Firmware Information")

        self.firmware_layout = QGridLayout(firmware_group)
        self.firmware_layout.setHorizontalSpacing(12)
        self.firmware_layout.setVerticalSpacing(10)

        self.firmware_id_label = QLabel("Not loaded")
        self.version_label = QLabel("Not loaded")
        self.mcu_label = QLabel("STM32F103RBT6")
        self.slot_label = QLabel("Not selected")
        self.size_label = QLabel("Not available")
        self.validation_label = QLabel("Not validated")

        information = [
            ("Firmware", self.firmware_id_label),
            ("Version", self.version_label),
            ("Target board", self.mcu_label),
            ("Install location", self.slot_label),
            ("File size", self.size_label),
            ("Check", self.validation_label),
        ]

        self._info_items = []

        for name, value in information:

            name_label = QLabel(name)
            name_label.setObjectName("infoName")

            value.setObjectName("infoValue")
            self._set_wrapped_label(value)

            value.setSizePolicy(
                QSizePolicy.Policy.Expanding,
                QSizePolicy.Policy.Preferred
            )

            self._info_items.append((name_label, value))

        self._add_page_heading(
            self.firmware_page_layout,
            "Review and upload",
            "Confirm the firmware and target before starting an update.",
        )
        self.firmware_page_layout.addWidget(firmware_group)

        self._add_page_heading(
            self.build_page_layout,
            "Build firmware",
            "Build from the selected project when a ready-made firmware file "
            "is not available.",
        )

        build_group = QGroupBox("Build from source")
        build_layout = QVBoxLayout(build_group)
        build_layout.setSpacing(10)
        self.build_status_label = QLabel(
            "Choose a project that includes buildable source code."
        )
        self._set_wrapped_label(self.build_status_label)
        build_layout.addWidget(self.build_status_label)

        self.build_swd_button = QPushButton("Build firmware")
        self.build_swd_button.setObjectName("primaryAction")
        self.build_swd_button.setToolTip(
            "Build and validate the selected source. This does not flash "
            "the board."
        )
        self.build_swd_button.clicked.connect(
            self.build_selected_swd_project
        )
        build_layout.addWidget(self.build_swd_button)
        self.build_page_layout.addWidget(build_group)
        self.build_page_layout.addStretch(1)

        # Programming actions

        progress_group = QGroupBox("UART upload")
        progress_layout = QVBoxLayout(progress_group)
        progress_layout.setSpacing(10)

        self.deploy_button = QPushButton("Upload firmware")
        self.deploy_button.setEnabled(False)
        self.deploy_button.setToolTip(
            "Download and validate firmware, connect to the STM32, "
            "and ensure its bootloader is waiting for an update."
        )
        self.deploy_button.clicked.connect(
            self.deploy_selected_firmware
        )

        uart_deployment_description = QLabel(
            "Available for verified release files that match the connected "
            "board and its bootloader."
        )
        self._set_wrapped_label(uart_deployment_description)
        progress_layout.addWidget(uart_deployment_description)
        progress_layout.addWidget(self.deploy_button)

        self.firmware_page_layout.addWidget(progress_group)
        self._build_swd_ui(self.firmware_page_layout)

        self.back_to_repository_button = QPushButton(
            "Back to firmware"
        )
        self.back_to_repository_button.clicked.connect(
            self._show_repository_page
        )
        self.firmware_page_layout.addWidget(
            self.back_to_repository_button
        )

        repository_navigation = QHBoxLayout()
        repository_navigation.addStretch(1)
        self.review_firmware_button = QPushButton(
            "Review firmware"
        )
        self.review_firmware_button.setObjectName("primaryAction")
        self.review_firmware_button.clicked.connect(
            self._continue_firmware_flow
        )
        repository_navigation.addWidget(self.review_firmware_button)
        self.repository_page_layout.addLayout(repository_navigation)

        # Application logs

        self._add_page_heading(
            self.activity_page_layout,
            "Activity",
            "See recent downloads, checks, builds, and uploads.",
        )

        log_group = QGroupBox("Application Logs")
        log_layout = QVBoxLayout(log_group)

        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMinimumHeight(130)

        self.log_view.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding
        )

        log_layout.addWidget(self.log_view)

        log_group.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding
        )

        self.activity_page_layout.addWidget(log_group, 1)

        activity_controls = QHBoxLayout()
        self.copy_logs_button = QPushButton("Copy log")
        self.copy_logs_button.clicked.connect(self.copy_activity_logs)
        self.export_logs_button = QPushButton("Save log")
        self.export_logs_button.clicked.connect(self.export_activity_logs)
        self.clear_logs_button = QPushButton("Clear")
        self.clear_logs_button.clicked.connect(self.clear_activity_logs)
        activity_controls.addWidget(self.copy_logs_button)
        activity_controls.addWidget(self.export_logs_button)
        activity_controls.addWidget(self.clear_logs_button)
        activity_controls.addStretch(1)
        self.activity_page_layout.insertLayout(1, activity_controls)

        # Footer

        footer = QLabel(
            "Firmware tools for configured STM32 boards"
        )

        footer.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._set_wrapped_label(footer)
        footer.setObjectName("footer")

        self.activity_page_layout.addWidget(footer)

        global_activity = QFrame()
        global_activity.setObjectName("globalActivity")
        global_activity_layout = QVBoxLayout(global_activity)
        global_activity_layout.setContentsMargins(12, 8, 12, 9)
        global_activity_layout.setSpacing(6)

        activity_header = QHBoxLayout()
        self.activity_panel_title = QLabel("CURRENT OPERATION")
        self.activity_panel_title.setObjectName("activityPanelTitle")
        self.activity_status_label = QLabel("Idle")
        self.activity_status_label.setObjectName("activityStatus")
        self.activity_toggle_button = QPushButton("Show log")
        self.activity_toggle_button.setObjectName("activityToggle")
        self.activity_toggle_button.clicked.connect(
            self.toggle_global_activity
        )
        activity_header.addWidget(self.activity_panel_title)
        activity_header.addStretch(1)
        activity_header.addWidget(self.activity_status_label)
        activity_header.addWidget(self.activity_toggle_button)
        global_activity_layout.addLayout(activity_header)

        self.progress_label = QLabel("Ready for an operation.")
        self._set_wrapped_label(self.progress_label)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        global_activity_layout.addWidget(self.progress_label)
        global_activity_layout.addWidget(self.progress_bar)

        self.global_log_view = QTextEdit()
        self.global_log_view.setObjectName("globalActivityLog")
        self.global_log_view.setReadOnly(True)
        self.global_log_view.setMaximumHeight(74)
        self.global_log_view.hide()
        global_activity_layout.addWidget(self.global_log_view)
        main_layout.addWidget(global_activity)

        self._set_active_navigation(self.PAGE_CONNECTIONS)
        self.statusBar().showMessage("Ready")

    @staticmethod
    def _set_wrapped_label(label):
        label.setWordWrap(True)
        label.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Preferred,
        )

    @staticmethod
    def _add_page_heading(layout, title_text, description_text):
        heading = QVBoxLayout()
        heading.setSpacing(4)

        title = QLabel(title_text)
        title.setObjectName("pageTitle")
        MainWindow._set_wrapped_label(title)
        heading.addWidget(title)

        description = QLabel(description_text)
        description.setObjectName("pageDescription")
        MainWindow._set_wrapped_label(description)
        heading.addWidget(description)
        layout.addLayout(heading)

    def _build_dashboard_page(self):
        cards = QGridLayout()
        cards.setHorizontalSpacing(12)
        cards.setVerticalSpacing(12)

        self.dashboard_connection_value = self._create_status_card(
            cards,
            0,
            0,
            "CONNECTION",
            "UART disconnected",
        )
        self.dashboard_target_value = self._create_status_card(
            cards,
            0,
            1,
            "BOARD",
            "Not identified",
        )
        self.dashboard_firmware_value = self._create_status_card(
            cards,
            1,
            0,
            "FIRMWARE",
            "None selected",
        )
        self.dashboard_tools_value = self._create_status_card(
            cards,
            1,
            1,
            "PROGRAMMER",
            "Not detected",
        )

        summary = QGroupBox("At a glance")
        summary.setLayout(cards)
        self.dashboard_page_layout.addWidget(summary)

        quick_actions = QGroupBox("Get started")
        actions_layout = QVBoxLayout(quick_actions)
        connect_action = QPushButton("Connect a board")
        connect_action.clicked.connect(self._show_device_page)
        firmware_action = QPushButton("Choose firmware")
        firmware_action.clicked.connect(self._show_repository_page)
        programming_action = QPushButton("Flash firmware")
        programming_action.clicked.connect(self._show_firmware_page)
        actions_layout.addWidget(connect_action)
        actions_layout.addWidget(firmware_action)
        actions_layout.addWidget(programming_action)
        self.dashboard_page_layout.addWidget(quick_actions)
        self.dashboard_page_layout.addStretch(1)

    @staticmethod
    def _create_status_card(layout, row, column, title, initial_value):
        card = QFrame()
        card.setObjectName("statusCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(14, 12, 14, 12)
        card_layout.setSpacing(5)

        title_label = QLabel(title)
        title_label.setObjectName("cardTitle")
        card_layout.addWidget(title_label)

        value_label = QLabel(initial_value)
        value_label.setObjectName("cardValue")
        MainWindow._set_wrapped_label(value_label)
        card_layout.addWidget(value_label)
        layout.addWidget(card, row, column)
        return value_label

    def _build_settings_page(self):
        self._add_page_heading(
            self.settings_page_layout,
            "Preferences",
            "Set defaults for your workspace and serial connection.",
        )

        profile_group = QGroupBox("Supported devices")
        profile_layout = QVBoxLayout(profile_group)
        profile_summary = QLabel(
            "This installation is configured for STM32F103RBT6 boards."
        )
        self._set_wrapped_label(profile_summary)
        profile_layout.addWidget(profile_summary)

        safety_summary = QLabel(
            "Other or unrecognized devices can be identified, but cannot be "
            "flashed until support and safety checks are configured."
        )
        self._set_wrapped_label(safety_summary)
        profile_layout.addWidget(safety_summary)
        self.settings_page_layout.addWidget(profile_group)

        interface_group = QGroupBox("Connection methods")
        interface_layout = QVBoxLayout(interface_group)
        configured_interfaces = QLabel(
            "Available: ST-LINK and supported UART bootloader uploads."
        )
        self._set_wrapped_label(configured_interfaces)
        interface_layout.addWidget(configured_interfaces)
        unavailable_interfaces = QLabel(
            "Other programmers and STM32 models are not enabled in this "
            "installation."
        )
        self._set_wrapped_label(unavailable_interfaces)
        interface_layout.addWidget(unavailable_interfaces)
        self.settings_page_layout.addWidget(interface_group)

        defaults_group = QGroupBox("Default settings")
        defaults_layout = QGridLayout(defaults_group)
        repository_setting_label = QLabel("GitHub repository")
        self._set_wrapped_label(repository_setting_label)
        defaults_layout.addWidget(repository_setting_label, 0, 0)
        self.settings_repository_input = QLineEdit()
        self.settings_repository_input.setPlaceholderText(
            "https://github.com/owner/repository"
        )
        defaults_layout.addWidget(self.settings_repository_input, 0, 1)

        baud_setting_label = QLabel("UART speed (baud)")
        self._set_wrapped_label(baud_setting_label)
        defaults_layout.addWidget(baud_setting_label, 1, 0)
        self.settings_baud_combo = QComboBox()
        self.settings_baud_combo.addItems(
            ["115200", "57600", "38400", "19200", "9600"]
        )
        defaults_layout.addWidget(self.settings_baud_combo, 1, 1)

        defaults_layout.addWidget(QLabel("Data bits"), 2, 0)
        self.settings_data_bits_combo = QComboBox()
        self.settings_data_bits_combo.addItems(["8", "7", "6", "5"])
        defaults_layout.addWidget(self.settings_data_bits_combo, 2, 1)

        defaults_layout.addWidget(QLabel("Parity"), 3, 0)
        self.settings_parity_combo = QComboBox()
        self.settings_parity_combo.addItems(["None", "Even", "Odd"])
        defaults_layout.addWidget(self.settings_parity_combo, 3, 1)

        defaults_layout.addWidget(QLabel("Stop bits"), 4, 0)
        self.settings_stop_bits_combo = QComboBox()
        self.settings_stop_bits_combo.addItems(["1", "1.5", "2"])
        defaults_layout.addWidget(self.settings_stop_bits_combo, 4, 1)

        defaults_layout.addWidget(QLabel("Flow control"), 5, 0)
        self.settings_flow_control_combo = QComboBox()
        self.settings_flow_control_combo.addItems(
            ["None", "RTS/CTS", "XON/XOFF"]
        )
        defaults_layout.addWidget(self.settings_flow_control_combo, 5, 1)

        self.save_settings_button = QPushButton("Save Preferences")
        self.save_settings_button.setObjectName("primaryAction")
        self.save_settings_button.clicked.connect(self.save_settings)
        defaults_layout.addWidget(
            self.save_settings_button,
            6,
            1,
            1,
            1,
            Qt.AlignmentFlag.AlignRight,
        )
        self.settings_page_layout.addWidget(defaults_group)
        self.settings_page_layout.addStretch(1)

    def _load_settings(self):
        repository = self.settings.value("github/repository", "", str)
        baud_rate = self.settings.value("uart/baud_rate", "115200", str)
        if baud_rate not in {
            self.baud_combo.itemText(index)
            for index in range(self.baud_combo.count())
        }:
            baud_rate = "115200"

        self.repository_input.setText(repository)
        self.settings_repository_input.setText(repository)
        self.baud_combo.setCurrentText(baud_rate)
        self.settings_baud_combo.setCurrentText(baud_rate)

        serial_preferences = (
            ("uart/data_bits", "8", self.data_bits_combo,
             self.settings_data_bits_combo),
            ("uart/parity", "None", self.parity_combo,
             self.settings_parity_combo),
            ("uart/stop_bits", "1", self.stop_bits_combo,
             self.settings_stop_bits_combo),
            ("uart/flow_control", "None", self.flow_control_combo,
             self.settings_flow_control_combo),
        )
        for key, default, connection_combo, settings_combo in (
            serial_preferences
        ):
            value = self.settings.value(key, default, str)
            if settings_combo.findText(value) < 0:
                value = default
            connection_combo.setCurrentText(value)
            settings_combo.setCurrentText(value)

    def save_settings(self):
        repository = self.settings_repository_input.text().strip()
        baud_rate = self.settings_baud_combo.currentText()
        if repository:
            try:
                self.parse_repository_url(repository)
            except ValueError as error:
                QMessageBox.warning(
                    self,
                    "Invalid Repository URL",
                    str(error),
                )
                return

        self.settings.setValue("github/repository", repository)
        self.settings.setValue("uart/baud_rate", baud_rate)
        self.settings.setValue(
            "uart/data_bits",
            self.settings_data_bits_combo.currentText(),
        )
        self.settings.setValue(
            "uart/parity",
            self.settings_parity_combo.currentText(),
        )
        self.settings.setValue(
            "uart/stop_bits",
            self.settings_stop_bits_combo.currentText(),
        )
        self.settings.setValue(
            "uart/flow_control",
            self.settings_flow_control_combo.currentText(),
        )
        self.settings.sync()
        if self.settings.status() != QSettings.Status.NoError:
            QMessageBox.warning(
                self,
                "Preferences Not Saved",
                "The application could not persist these preferences.",
            )
            return

        self.repository_input.setText(repository)
        self.baud_combo.setCurrentText(baud_rate)
        self.data_bits_combo.setCurrentText(
            self.settings_data_bits_combo.currentText()
        )
        self.parity_combo.setCurrentText(
            self.settings_parity_combo.currentText()
        )
        self.stop_bits_combo.setCurrentText(
            self.settings_stop_bits_combo.currentText()
        )
        self.flow_control_combo.setCurrentText(
            self.settings_flow_control_combo.currentText()
        )
        self.log("Application preferences saved.")
        self.statusBar().showMessage("Preferences saved", 3000)

    def _refresh_dashboard_status(self):
        if not hasattr(self, "dashboard_connection_value"):
            return

        self.dashboard_connection_value.setText(
            "UART connected"
            if self.serial_manager.is_connected
            else (
                "ST-LINK target identified"
                if getattr(self, "_identified_stm32_target", None)
                else "No active connection"
            )
        )

        target = getattr(self, "_identified_stm32_target", None)
        if target:
            if target.get("profile_supported"):
                self.dashboard_target_value.setText(
                    f"{target.get('profile_part_number')} "
                    f"({target.get('profile_identification_level')} match)"
                )
            else:
                self.dashboard_target_value.setText(
                    f"{target.get('device_name')} - identification only"
                )
        else:
            self.dashboard_target_value.setText("Not identified")

        directory = self.firmware_combo.currentData()
        package = self._available_packages.get(directory, {})
        if package:
            manifest = package.get("manifest", {})
            version = manifest.get("version", "version unknown")
            self.dashboard_firmware_value.setText(
                f"{package.get('firmware_name', directory)} ({version})"
            )
        else:
            self.dashboard_firmware_value.setText("No firmware selected")

        programmer = self._programmer_cli
        self.dashboard_tools_value.setText(
            Path(programmer).name if programmer else "Not detected"
        )

    def toggle_global_activity(self):
        visible = self.global_log_view.isVisible()
        self.global_log_view.setVisible(not visible)
        self.activity_toggle_button.setText(
            "Hide log" if visible else "Show log"
        )

    def clear_activity_logs(self):
        self.log_view.clear()
        self.global_log_view.clear()
        self.log("Activity log cleared.")

    def copy_activity_logs(self):
        from PySide6.QtWidgets import QApplication

        QApplication.clipboard().setText(self.log_view.toPlainText())
        self.statusBar().showMessage("Activity log copied", 3000)

    def export_activity_logs(self):
        dialog = QFileDialog(
            self,
            "Export Activity Log",
            "stm32_firmware_manager.log",
        )
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setNameFilter(
            "Log files (*.log *.txt);;All files (*)"
        )
        dialog.setDefaultSuffix("log")
        dialog.setOption(
            QFileDialog.Option.DontUseNativeDialog,
            True,
        )
        if dialog.exec() != QFileDialog.DialogCode.Accepted:
            return

        selected_files = dialog.selectedFiles()
        if not selected_files:
            return
        file_path = selected_files[0]

        try:
            Path(file_path).write_text(
                self.log_view.toPlainText(),
                encoding="utf-8",
            )
        except OSError as error:
            QMessageBox.critical(
                self,
                "Activity Export Failed",
                f"Could not export the activity log:\n{error}",
            )
            return
        self.statusBar().showMessage(
            f"Activity log exported to {file_path}",
            5000,
        )

    # ------------------------------------------------------
    # Responsive layout
    # ------------------------------------------------------

    def _update_responsive_layout(self):

        width = self.workflow_stack.width()

        if width >= self.WIDE_BREAKPOINT:
            columns = 3
        elif width >= self.MEDIUM_BREAKPOINT:
            columns = 2
        else:
            columns = 1

        if columns != self._info_columns:
            self._info_columns = columns
            layout = self.firmware_layout

            for name_label, value_label in self._info_items:
                layout.removeWidget(name_label)
                layout.removeWidget(value_label)

            for column in range(6):
                layout.setColumnStretch(column, 0)

            for index, (name_label, value_label) in enumerate(
                self._info_items
            ):
                row = index // columns
                column = (index % columns) * 2
                layout.addWidget(name_label, row, column)
                layout.addWidget(value_label, row, column + 1)

            for block in range(columns):
                layout.setColumnStretch(block * 2 + 1, 1)

        connection_columns = (
            2 if width >= self.WIDE_BREAKPOINT else 1
        )
        if connection_columns != self._connection_columns:
            self._connection_columns = connection_columns
            layout = self.connection_options_layout
            for card in self._connection_option_cards:
                layout.removeWidget(card)
            for column in range(2):
                layout.setColumnStretch(
                    column,
                    1 if column < connection_columns else 0,
                )
            for index, card in enumerate(self._connection_option_cards):
                row = index // connection_columns
                column = index % connection_columns
                layout.addWidget(card, row, column)
            layout.invalidate()
            layout.activate()
            self.device_page_layout.invalidate()
            self.device_page_layout.activate()
            self.device_page.updateGeometry()
            self.workflow_stack.updateGeometry()
            self.page_scroll.updateGeometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_responsive_layout()

    def showEvent(self, event):
        super().showEvent(event)
        self._update_responsive_layout()

    # ------------------------------------------------------
    # Styling
    # ------------------------------------------------------

    def _apply_styles(self):
        self.log_view.setObjectName("applicationLogs")
        self.setStyleSheet("""
            QMainWindow, QDialog, QFileDialog {
                background-color: #F4F7FA;
                color: #1F2937;
            }

            QWidget {
                color: #1F2937;
                font-family: "Segoe UI";
                font-size: 10pt;
            }

            QWidget#content, QScrollArea#scroll,
            QWidget#qt_scrollarea_viewport, QStackedWidget#workflowStack,
            QWidget#dashboardPage, QWidget#connectionsPage,
            QWidget#uartPage, QWidget#stlinkPage,
            QWidget#repositoryPage, QWidget#buildPage,
            QWidget#programmingPage, QWidget#settingsPage,
            QWidget#activityPage {
                background-color: #F4F7FA;
            }

            QFrame#navigationSidebar, QFrame#statusCard,
            QFrame#globalActivity, QGroupBox {
                background-color: #FFFFFF;
                border: 1px solid #D9E1EA;
                border-radius: 8px;
            }

            QFrame#navigationSidebar {
                border-radius: 10px;
            }

            QLabel#sidebarBrand {
                color: #172B4D;
                font-size: 22pt;
                font-weight: bold;
            }

            QLabel#sidebarCaption, QLabel#sidebarSection {
                color: #667085;
                font-size: 8pt;
                font-weight: bold;
            }

            QLabel#sidebarNote {
                color: #475467;
                background-color: #F8FAFC;
                border: 1px solid #E4E7EC;
                border-radius: 6px;
                padding: 9px;
                font-size: 9pt;
            }

            QLabel#mainTitle, QLabel#pageTitle {
                color: #172B4D;
                font-weight: bold;
            }

            QLabel#mainTitle {
                font-size: 20pt;
            }

            QLabel#pageTitle {
                font-size: 18pt;
            }

            QLabel#subtitle, QLabel#pageDescription {
                color: #667085;
            }

            QLabel#cardTitle, QLabel#activityPanelTitle, QLabel#infoName {
                color: #667085;
                font-size: 9pt;
                font-weight: bold;
            }

            QLabel#cardValue {
                color: #172B4D;
                font-size: 12pt;
                font-weight: 600;
            }

            QLabel#infoValue {
                color: #1F2937;
                font-weight: 600;
            }

            QLabel#disconnected {
                color: #B42318;
                background-color: #FEF3F2;
                border: 1px solid #FECDCA;
            }

            QLabel#connected, QLabel#operationReady {
                color: #067647;
                background-color: #ECFDF3;
                border: 1px solid #ABEFC6;
            }

            QLabel#operationRunning, QLabel#activityStatus {
                color: #175CD3;
                background-color: #EFF8FF;
                border: 1px solid #B2DDFF;
            }

            QLabel#disconnected, QLabel#connected,
            QLabel#operationReady, QLabel#operationRunning,
            QLabel#activityStatus {
                border-radius: 5px;
                padding: 6px 10px;
                font-weight: bold;
            }

            QLabel#workflowInstruction {
                color: #344054;
                background-color: #EFF6FF;
                border: 1px solid #D1E0FF;
                border-radius: 6px;
                padding: 9px;
            }

            QGroupBox {
                margin-top: 12px;
                padding: 16px 14px 12px;
                color: #344054;
                font-weight: bold;
            }

            QGroupBox::title {
                subcontrol-origin: margin;
                left: 12px;
                padding: 0 5px;
            }

            QLineEdit, QComboBox, QTextEdit, QAbstractSpinBox {
                background-color: #FFFFFF;
                border: 1px solid #D0D5DD;
                border-radius: 5px;
                padding: 7px 8px;
                color: #1F2937;
                selection-background-color: #D1E9FF;
                selection-color: #1849A9;
            }

            QLineEdit:hover, QComboBox:hover, QTextEdit:hover {
                border-color: #98A2B3;
            }

            QLineEdit:focus, QComboBox:focus, QTextEdit:focus,
            QAbstractSpinBox:focus {
                border: 1px solid #2563EB;
            }

            QLineEdit:read-only, QTextEdit:read-only {
                background-color: #F8FAFC;
                color: #475467;
            }

            QLineEdit:disabled, QComboBox:disabled,
            QTextEdit:disabled, QAbstractSpinBox:disabled {
                background-color: #F2F4F7;
                color: #98A2B3;
                border-color: #E4E7EC;
            }

            QComboBox::drop-down {
                width: 24px;
                border: none;
            }

            QComboBox::drop-down:hover {
                background-color: #F2F4F7;
            }

            QAbstractItemView, QComboBox QAbstractItemView,
            QListView, QTreeView, QTableView, QTableWidget {
                background-color: #FFFFFF;
                border: 1px solid #D0D5DD;
                color: #1F2937;
                selection-background-color: #D1E9FF;
                selection-color: #1849A9;
                outline: none;
            }

            QAbstractItemView::item {
                padding: 5px 8px;
                min-height: 22px;
            }

            QAbstractItemView::item:hover {
                background-color: #F2F4F7;
                color: #172B4D;
            }

            QAbstractItemView::item:selected, QTableView::item:selected {
                background-color: #D1E9FF;
                color: #1849A9;
            }

            QAbstractItemView::item:disabled {
                background-color: #F2F4F7;
                color: #98A2B3;
            }

            QHeaderView::section {
                background-color: #F8FAFC;
                color: #475467;
                border: 1px solid #E4E7EC;
                padding: 6px 8px;
                font-weight: bold;
            }

            QTableView {
                gridline-color: #E4E7EC;
                alternate-background-color: #F8FAFC;
            }

            QTabWidget::pane {
                background-color: #FFFFFF;
                border: 1px solid #D9E1EA;
                border-radius: 5px;
            }

            QTabBar::tab {
                background-color: #F2F4F7;
                color: #475467;
                border: 1px solid #E4E7EC;
                padding: 7px 12px;
                margin-right: 3px;
            }

            QTabBar::tab:hover, QTabBar::tab:selected {
                background-color: #EFF6FF;
                color: #1849A9;
            }

            QMenuBar, QMenu {
                background-color: #FFFFFF;
                color: #344054;
            }

            QMenuBar::item, QMenu::item {
                padding: 6px 10px;
            }

            QMenuBar::item:selected, QMenu::item:selected {
                background-color: #EFF6FF;
                color: #1849A9;
            }

            QMenuBar::item:pressed {
                background-color: #D1E9FF;
                color: #1849A9;
            }

            QMenu {
                border: 1px solid #D0D5DD;
                padding: 4px;
            }

            QMenu::item:disabled {
                color: #98A2B3;
            }

            QMenu::separator {
                height: 1px;
                background-color: #E4E7EC;
                margin: 4px 6px;
            }

            QPushButton {
                background-color: #F2F4F7;
                border: 1px solid #D0D5DD;
                border-radius: 5px;
                padding: 8px 13px;
                min-height: 18px;
                color: #344054;
            }

            QPushButton:hover {
                background-color: #E4E7EC;
            }

            QPushButton:focus {
                border: 1px solid #2563EB;
            }

            QPushButton:pressed {
                background-color: #D0D5DD;
            }

            QPushButton:disabled {
                background-color: #F2F4F7;
                color: #98A2B3;
                border-color: #E4E7EC;
            }

            QPushButton#navigationButton {
                background-color: transparent;
                border: 1px solid transparent;
                color: #475467;
                text-align: left;
                padding: 8px 10px;
            }

            QPushButton#navigationButton:hover,
            QPushButton#navigationButton:checked {
                background-color: #EFF6FF;
                border-color: #D1E0FF;
                color: #1849A9;
            }

            QPushButton#navigationButton:focus {
                border-color: #2563EB;
            }

            QPushButton#primaryAction {
                background-color: #2563EB;
                border-color: #2563EB;
                color: #FFFFFF;
                font-weight: bold;
            }

            QPushButton#primaryAction:hover {
                background-color: #1D4ED8;
            }

            QPushButton#primaryAction:pressed {
                background-color: #1E40AF;
            }

            QPushButton#destructiveAction {
                background-color: #B42318;
                border-color: #B42318;
                color: #FFFFFF;
            }

            QPushButton#destructiveAction:hover {
                background-color: #912018;
            }

            QPushButton#destructiveAction:pressed {
                background-color: #7A271A;
            }

            QToolButton {
                background-color: transparent;
                border: none;
                color: #175CD3;
                padding: 5px 0;
                text-align: left;
            }

            QToolButton:hover {
                color: #1849A9;
            }

            QToolButton:focus {
                border: 1px solid #2563EB;
                border-radius: 4px;
            }

            QToolButton:pressed {
                color: #1849A9;
            }

            QProgressBar {
                background-color: #F2F4F7;
                border: 1px solid #D0D5DD;
                border-radius: 5px;
                min-height: 16px;
                text-align: center;
                color: #344054;
            }

            QProgressBar::chunk {
                background-color: #2563EB;
                border-radius: 4px;
            }

            QTextEdit#applicationLogs, QTextEdit#globalActivityLog {
                background-color: #FFFFFF;
                color: #344054;
                border: 1px solid #D0D5DD;
                selection-background-color: #D1E9FF;
                selection-color: #1849A9;
            }

            QMessageBox {
                background-color: #FFFFFF;
                color: #1F2937;
            }

            QMessageBox QLabel {
                color: #1F2937;
                background-color: transparent;
            }

            QStatusBar {
                background-color: #FFFFFF;
                color: #667085;
                border-top: 1px solid #D9E1EA;
            }

            QStatusBar::item {
                border: none;
            }

            QScrollBar:vertical {
                background: transparent;
                width: 10px;
                margin: 2px;
            }

            QScrollBar::handle:vertical {
                background: #CBD5E1;
                border-radius: 4px;
                min-height: 26px;
            }

            QScrollBar::handle:vertical:hover {
                background: #98A2B3;
            }

            QScrollBar:horizontal {
                background: transparent;
                height: 10px;
                margin: 2px;
            }

            QScrollBar::handle:horizontal {
                background: #CBD5E1;
                border-radius: 4px;
                min-width: 26px;
            }

            QScrollBar::handle:horizontal:hover {
                background: #98A2B3;
            }

            QScrollBar::add-line, QScrollBar::sub-line {
                width: 0;
                height: 0;
            }

            QScrollBar::add-page, QScrollBar::sub-page {
                background: transparent;
            }

            QToolTip {
                background-color: #172B4D;
                color: #FFFFFF;
                border: 1px solid #344054;
                padding: 5px;
            }

            QLabel#footer {
                color: #667085;
                font-size: 9pt;
            }
        """)

    # ------------------------------------------------------
    # Logging
    # ------------------------------------------------------

    def log(self, message):

        message_text = str(message)
        lower_message = message_text.lower()

        if any(word in lower_message for word in (
            "failed",
            "failure",
            "error",
            "exception",
            "not supported",
        )):
            color = "#B42318"

        elif any(word in lower_message for word in (
            "warning",
            "skipped",
            "not yet enabled",
        )):
            color = "#9A6700"

        elif any(word in lower_message for word in (
            "successfully",
            "passed",
            "downloaded:",
            "connected to",
            "validation passed",
            "deployment completed",
        )):
            color = "#067647"

        else:
            color = "#344054"

        safe_message = html.escape(message_text)

        entry = f'<span style="color: {color};">{safe_message}</span>'
        self.log_view.append(entry)
        self.global_log_view.append(entry)

        self.logger.info(message_text)

    # ------------------------------------------------------
    # Repository URL handling
    # ------------------------------------------------------

    @staticmethod
    def parse_repository_url(repository_input):

        value = repository_input.strip()

        if not value:
            raise ValueError("Enter a GitHub repository URL.")

        if "://" not in value:
            value = "https://" + value

        parsed = urllib.parse.urlparse(value)

        if parsed.scheme != "https":
            raise ValueError(
                "Only HTTPS GitHub repository URLs are supported."
            )

        if parsed.hostname != "github.com":
            raise ValueError(
                "The repository must be hosted on github.com."
            )

        path = parsed.path.strip("/")

        if path.endswith(".git"):
            path = path[:-4]

        parts = path.split("/")

        if len(parts) != 2 or not all(parts):
            raise ValueError(
                "Enter a repository URL in this format:\n"
                "https://github.com/owner/repository"
            )

        if (
            parsed.query
            or parsed.fragment
            or parsed.username
            or parsed.password
        ):
            raise ValueError(
                "Repository URL must not contain credentials, "
                "query parameters, or fragments."
            )

        return parts[0], parts[1]

    # ------------------------------------------------------
    # Action and connection state management
    # ------------------------------------------------------

    def _uart_settings_support_deployment(self):
        return (
            self.data_bits_combo.currentText() == "8"
            and self.parity_combo.currentText() == "None"
            and self.stop_bits_combo.currentText() == "1"
            and self.flow_control_combo.currentText() == "None"
        )

    def _update_action_states(self):

        busy = self._operation_busy
        connected = self.serial_manager.is_connected

        self.choose_uart_button.setEnabled(not busy)
        self.choose_stlink_button.setEnabled(not busy)
        self.uart_back_button.setEnabled(not busy)
        self.uart_continue_button.setEnabled(not busy)

        self.fetch_button.setEnabled(not busy)
        self.repository_input.setEnabled(not busy)

        self.refresh_button.setEnabled(
            not busy and not connected
        )

        self.port_combo.setEnabled(
            not busy and not connected
        )

        self.baud_combo.setEnabled(
            not busy and not connected
        )

        for control in (
            self.data_bits_combo,
            self.parity_combo,
            self.stop_bits_combo,
            self.flow_control_combo,
            self.settings_data_bits_combo,
            self.settings_parity_combo,
            self.settings_stop_bits_combo,
            self.settings_flow_control_combo,
        ):
            control.setEnabled(not busy and not connected)

        self.connect_button.setEnabled(
            not busy and not connected
        )

        self.disconnect_button.setEnabled(
            not busy and connected
        )

        has_releases = bool(self._releases)
        has_branches = bool(self._branches)

        self.release_combo.setEnabled(
            not busy and has_releases
        )

        self.branch_combo.setEnabled(not busy and has_branches)
        selected_branch = self.branch_combo.currentData()
        branch_inspectable = (
            isinstance(selected_branch, dict)
            and bool(selected_branch.get("inspectable"))
        )
        branch_has_mapping = (
            isinstance(selected_branch, dict)
            and bool(selected_branch.get("flashable"))
        )
        self.load_branch_button.setText(
            "Build & load"
            if branch_inspectable and branch_has_mapping
            else "Inspect branch"
            if branch_inspectable
            else "Load branch"
        )
        self.load_branch_button.setEnabled(
            not busy and has_branches
            and branch_inspectable
        )

        self.load_release_button.setEnabled(
            not busy
            and has_releases
            and self.release_combo.currentData() is not None
        )

        directory = self.firmware_combo.currentData()

        package_available = (
            directory is not None
            and directory in self._available_packages
        )
        selected_package = self._available_packages.get(directory, {})
        requires_swd_build = bool(
            selected_package.get("requires_swd_build")
        )

        self.firmware_combo.setEnabled(
            not busy and bool(self._available_packages)
        )

        self.download_button.setEnabled(
            not busy
            and package_available
            and self._release is not None
            and not requires_swd_build
            and selected_package.get("source_type") == "release"
        )
        if hasattr(self, "build_swd_button"):
            self.build_swd_button.setEnabled(
                not busy
                and package_available
                and requires_swd_build
                and self._release is not None
            )
            if requires_swd_build:
                self.build_status_label.setText(
                    "This release image uses an incompatible layout. Build "
                    "its tagged source for the validated ST-LINK slot."
                )
            else:
                self.build_status_label.setText(
                    "The selected firmware does not require the supported "
                    "ST-LINK source-rebuild workflow."
                )

        downloaded = (
            package_available
            and directory in self._downloaded_packages
        )
        uart_compatible = (
            selected_package.get("source_type")
            not in {"branch", "swd-build"}
        )
        uart_protocol_settings_match = (
            self._uart_settings_support_deployment()
        )

        self.deploy_button.setEnabled(
            not busy
            and connected
            and downloaded
            and uart_compatible
            and uart_protocol_settings_match
        )

        if not connected:
            self.deploy_button.setToolTip(
                "Connect your board before uploading firmware."
            )

        elif not downloaded:
            self.deploy_button.setToolTip(
                "Download the selected firmware before uploading."
            )

        elif not uart_compatible:
            self.deploy_button.setToolTip(
                "This firmware can be uploaded with ST-LINK, not UART."
            )

        elif not uart_protocol_settings_match:
            self.deploy_button.setToolTip(
                "Use the default advanced serial settings for UART uploads."
            )

        else:
            self.deploy_button.setToolTip(
                "Upload the verified firmware to its configured location."
            )

        page_index = self.workflow_stack.currentIndex()
        self.nav_programming_button.setEnabled(package_available)
        self.back_to_repository_button.setEnabled(
            not busy and page_index == self.PAGE_PROGRAMMING
        )
        self.review_firmware_button.setEnabled(
            not busy
            and page_index == self.PAGE_REPOSITORY
            and package_available
        )
        self._set_active_navigation(page_index)
        self._update_swd_action_states()
        self._refresh_dashboard_status()

    def _set_active_navigation(self, page_index):
        if page_index in {self.PAGE_UART, self.PAGE_STLINK}:
            page_index = self.PAGE_CONNECTIONS
        for button in self._navigation_buttons:
            button.setChecked(button.property("pageIndex") == page_index)

    def _show_dashboard_page(self):
        self.workflow_stack.setCurrentIndex(self.PAGE_DASHBOARD)
        self._update_action_states()

    def _show_device_page(self):
        self.workflow_stack.setCurrentIndex(self.PAGE_CONNECTIONS)
        self._update_action_states()

    def _show_uart_page(self):
        self.workflow_stack.setCurrentIndex(self.PAGE_UART)
        self._update_action_states()

    def _show_stlink_page(self):
        self.workflow_stack.setCurrentIndex(self.PAGE_STLINK)
        self._update_action_states()

    def _show_repository_page(self):
        self.workflow_stack.setCurrentIndex(self.PAGE_REPOSITORY)
        self._update_action_states()

    def _show_build_page(self):
        self.workflow_stack.setCurrentIndex(self.PAGE_BUILD)
        self._update_action_states()

    def _show_firmware_page(self):
        directory = self.firmware_combo.currentData()
        if (
            directory is None
            or directory not in self._available_packages
        ):
            QMessageBox.information(
                self,
                "Select Firmware First",
                "Inspect the repository and load a branch or release "
                "package before continuing.",
            )
            return
        self.workflow_stack.setCurrentIndex(self.PAGE_PROGRAMMING)
        self._update_action_states()

    def _continue_firmware_flow(self):
        directory = self.firmware_combo.currentData()
        package = self._available_packages.get(directory, {})
        if package.get("requires_swd_build"):
            self._show_build_page()
        else:
            self._show_firmware_page()

    def _show_settings_page(self):
        self.workflow_stack.setCurrentIndex(self.PAGE_SETTINGS)
        self._update_action_states()

    def _show_activity_page(self):
        self.workflow_stack.setCurrentIndex(self.PAGE_ACTIVITY)
        self._update_action_states()

    def _set_operation_busy(self, busy):

        self._operation_busy = bool(busy)
        if self._operation_busy:
            self.operation_status.setText("RUNNING")
            self.operation_status.setObjectName("operationRunning")
            self.activity_status_label.setText("Operation in progress")
            self.statusBar().showMessage("Operation in progress")
        else:
            self.operation_status.setText("READY")
            self.operation_status.setObjectName("operationReady")
            self.activity_status_label.setText("Idle")
            self.statusBar().showMessage("Ready")
        self.operation_status.style().unpolish(self.operation_status)
        self.operation_status.style().polish(self.operation_status)
        self._update_action_states()

    # ------------------------------------------------------
    # Background worker management
    # ------------------------------------------------------

    def _start_worker(self, worker):

        if (
            self._active_worker is not None
            and self._active_worker.isRunning()
        ):
            QMessageBox.warning(
                self,
                "Operation in Progress",
                "Please wait for the current operation to finish."
            )
            return False

        self._active_worker = worker

        worker.finished.connect(self._worker_finished)
        worker.finished.connect(worker.deleteLater)

        worker.start()

        return True

    def _worker_finished(self):

        self._active_worker = None

        if not self._operation_busy:
            self._update_action_states()

    # ------------------------------------------------------
    # Inspect repository sources
    # ------------------------------------------------------

    def fetch_firmware(self):

        try:
            owner, repository = self.parse_repository_url(
                self.repository_input.text()
            )

        except ValueError as error:

            QMessageBox.warning(
                self,
                "Invalid Repository",
                str(error)
            )
            return

        self._repository_owner = owner
        self._repository_name = repository

        self._release = None
        self._releases.clear()
        self._branches.clear()

        self._available_packages.clear()
        self._downloaded_packages.clear()

        self.release_combo.clear()
        self.release_combo.addItem(
            "Retrieving releases...",
            None
        )

        self.branch_combo.clear()
        self.branch_combo.addItem("Retrieving branches...", None)
        self.firmware_combo.clear()
        self.firmware_combo.addItem("No firmware package loaded", None)

        self.release_label.setText(
            "Inspecting branches and published releases..."
        )

        self.update_firmware_information()
        self.progress_bar.setRange(0, 0)
        self.progress_label.setText(
            "Inspecting GitHub repository..."
        )
        self.log(
            f"Inspecting GitHub repository {owner}/{repository}..."
        )
        self.workflow_instruction.setText(
            "Contacting GitHub for every branch and published release..."
        )
        self._set_operation_busy(True)

        worker = RepositoryInspectionWorker(owner, repository)
        worker.progress.connect(self._on_fetch_progress)
        worker.succeeded.connect(
            self._on_repository_inspection_success
        )
        worker.failed.connect(
            self._on_repository_inspection_error
        )
        if not self._start_worker(worker):
            self._set_operation_busy(False)

    def _on_repository_inspection_success(self, result):
        self._branches = list(result["branches"])
        self._releases = list(result["releases"])
        source_errors = result["errors"]

        self.branch_combo.blockSignals(True)
        self.branch_combo.clear()
        if self._branches:
            for branch in self._branches:
                name = branch["name"]
                commit_sha = branch["commit_sha"]
                if branch["flashable"]:
                    target = BranchFirmwareService.BRANCH_TARGETS[name]
                    label = (
                        f"{name} -> {target['destination']} "
                        f"({commit_sha[:12]})"
                    )
                elif commit_sha:
                    label = (
                        f"{name} ({commit_sha[:12]}; "
                        "inspect project metadata)"
                    )
                else:
                    label = f"{name} (not loadable: no commit SHA)"
                self.branch_combo.addItem(label, branch)
        elif "branches" in source_errors:
            self.branch_combo.addItem("Branch list unavailable", None)
        else:
            self.branch_combo.addItem("No branches found", None)
        self.branch_combo.blockSignals(False)

        self.release_combo.blockSignals(True)
        self.release_combo.clear()
        if self._releases:
            for release in self._releases:
                tag = release["tag_name"]
                label = tag
                if release.get("prerelease"):
                    label += " (Prerelease)"
                published = release.get("published_at")
                if published:
                    label += f" - {published[:10]}"
                self.release_combo.addItem(label, release)
        elif "releases" in source_errors:
            self.release_combo.addItem("Release list unavailable", None)
        else:
            self.release_combo.addItem("No published releases", None)
        self.release_combo.blockSignals(False)

        self._release = None
        self._available_packages.clear()
        self._downloaded_packages.clear()
        self.firmware_combo.clear()
        self.firmware_combo.addItem("No firmware package loaded", None)

        branch_summary = (
            "branch list unavailable"
            if "branches" in source_errors
            else f"{len(self._branches)} branch(es)"
        )
        release_summary = (
            "release list unavailable"
            if "releases" in source_errors
            else f"{len(self._releases)} published release(s)"
        )
        source_summary = (
            f"Repository results: {branch_summary}; {release_summary}."
        )
        if not self._releases and "releases" not in source_errors:
            source_summary += " This repository has no published releases."
        if source_errors:
            details = "; ".join(
                f"{source}: {message}"
                for source, message in source_errors.items()
            )
            source_summary += f" Source warning: {details}"

        self.release_label.setText(source_summary)
        if source_errors:
            self.workflow_instruction.setText(
                "Some GitHub sources could not be retrieved. Retry or "
                "check GitHub access. For API rate limits, configure "
                "GITHUB_TOKEN or wait for the limit to reset."
            )
        else:
            self.workflow_instruction.setText(
                "Repository inspected. Choose a mapped branch or a release. "
                "Unmapped branches can be inspected but are not flashable."
            )
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_label.setText(source_summary)
        self.log(source_summary)
        for error in source_errors.values():
            self.log(f"Repository source retrieval warning: {error}")
        for branch in self._branches:
            self.log(f"Repository branch: {branch['name']}")
        for release in self._releases:
            self.log(
                f"Repository release: {release['tag_name']}"
            )

        self.update_firmware_information()
        self._set_operation_busy(False)

    def _on_repository_inspection_error(self, message):
        self._branches.clear()
        self._releases.clear()
        self.branch_combo.clear()
        self.branch_combo.addItem("Unable to retrieve branches", None)
        self.release_combo.clear()
        self.release_combo.addItem("Unable to retrieve releases", None)
        self.release_label.setText("Repository inspection failed.")
        self.workflow_instruction.setText(
            "Could not inspect this repository. Check the URL and "
            "GitHub connection, then try again."
        )
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_label.setText("Repository inspection failed.")
        self.log(f"Repository inspection failed: {message}")
        self._set_operation_busy(False)
        QMessageBox.critical(
            self,
            "Repository Inspection Failed",
            message,
        )

    def load_selected_branch(self):
        branch = self.branch_combo.currentData()
        if not isinstance(branch, dict) or not branch.get("inspectable"):
            QMessageBox.warning(
                self,
                "Branch Cannot Be Inspected",
                "Choose a branch with a valid commit SHA.",
            )
            return

        self._release = None
        self._available_packages.clear()
        self._downloaded_packages.clear()
        self.firmware_combo.clear()
        self.firmware_combo.addItem("Loading branch firmware...", None)
        is_mapped = bool(branch.get("flashable"))
        action = "Building and loading" if is_mapped else "Inspecting"
        self.release_label.setText(
            f"{action} branch: {branch['name']}"
        )
        self.progress_bar.setRange(0, 0)
        self.progress_label.setText(
            f"{action} {branch['name']} at "
            f"{branch['commit_sha'][:12]}..."
        )
        self.log(
            f"{action} branch {branch['name']} at commit "
            f"{branch['commit_sha']}..."
        )
        self._set_operation_busy(True)

        worker = BranchFirmwareWorker(
            owner=self._repository_owner,
            repository=self._repository_name,
            branch=branch["name"],
            commit_sha=branch["commit_sha"],
            destination_root=self.download_directory / "branches",
        )
        worker.progress.connect(self._on_fetch_progress)
        worker.succeeded.connect(self._on_branch_firmware_success)
        worker.failed.connect(self._on_branch_firmware_error)
        if not self._start_worker(worker):
            self._set_operation_busy(False)

    def _on_branch_firmware_success(self, result):
        package = result["package"]
        package_key = package["firmware_directory"]
        source_build_performed = bool(
            result.get("source_build_performed")
        )
        self._available_packages[package_key] = package
        self._downloaded_packages[package_key] = (
            result["downloaded_package"]
        )
        self.firmware_combo.clear()
        self.firmware_combo.addItem(
            f"{package['firmware_name']} "
            f"({package['manifest']['version']})",
            package_key,
        )
        self.release_label.setText(
            f"Loaded branch {package['branch_name']} at "
            f"{result['commit_sha']}"
        )
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        if source_build_performed:
            configuration = package["build_configuration"]
            self.progress_label.setText(
                f"Source built ({configuration}) and validated."
            )
            self.log(
                "STM32CubeIDE clean build passed for "
                f"{configuration} configuration."
            )
        else:
            self.progress_label.setText(
                "Prebuilt ELF validated; source was not rebuilt."
            )
            self.log(
                "Warning: CubeIDE project files were not found; "
                "the committed ELF was used without rebuilding source."
            )
        self.log(
            f"Branch firmware validated: {package['artifact_path']}"
        )
        self.log(f"Branch commit: {result['commit_sha']}")
        self.log(
            f"Firmware SHA-256: "
            f"{result['downloaded_package']['sha256']}"
        )
        self.log(
            f"Validated ELF memory: "
            f"{result['inspection']['segments']}"
        )
        self.update_firmware_information()
        self._set_operation_busy(False)
        self._show_firmware_page()

        build_summary = (
            f"STM32CubeIDE clean build passed "
            f"({package['build_configuration']})."
            if source_build_performed
            else "CubeIDE project files were not found, so the committed "
            "prebuilt ELF was used. Source was not rebuilt."
        )
        QMessageBox.information(
            self,
            "Branch Firmware Ready",
            "The branch firmware was prepared and validated against the "
            "selected Flash region.\n\n"
            f"{build_summary}\n\n"
            f"Branch: {package['branch_name']}\n"
            f"Commit: {result['commit_sha']}\n"
            f"Destination: {package['destination_name']}\n"
            f"Artifact: {package['artifact_path']}\n\n"
            "The firmware review page is open. Application A/B images "
            "will receive the bootloader-required metadata when flashed. "
            "No Flash erase or write was performed.",
        )

    def _on_branch_firmware_error(self, message):
        self._available_packages.clear()
        self._downloaded_packages.clear()
        self.firmware_combo.clear()
        self.firmware_combo.addItem(
            "No valid branch firmware loaded",
            None,
        )
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_label.setText(
            "Branch firmware could not be loaded."
        )
        self.release_label.setText("Branch: Not loaded")
        self.log(f"Branch firmware loading failed: {message}")
        self.update_firmware_information()
        self._set_operation_busy(False)
        QMessageBox.critical(
            self,
            "Branch Firmware Failed",
            message,
        )

    def _on_fetch_progress(self, message):

        self.progress_label.setText(message)
        self.release_label.setText(message)
        self.log(message)

    def _on_branch_selection_changed(self):
        selected_branch = self.branch_combo.currentData()
        selected_package = self._available_packages.get(
            self.firmware_combo.currentData()
        )
        if (
            selected_package
            and selected_package.get("source_type") == "branch"
            and (
                not isinstance(selected_branch, dict)
                or selected_package.get("branch_name")
                != selected_branch.get("name")
            )
        ):
            self._available_packages.clear()
            self._downloaded_packages.clear()
            self.firmware_combo.clear()
            self.firmware_combo.addItem(
                "Load the selected branch first",
                None,
            )
            self.release_label.setText(
                "Branch selection changed. Load it to revalidate firmware."
            )
            self.update_firmware_information()

        self._update_action_states()

    def _on_release_selection_changed(self, _index=None):

        selected_release = self.release_combo.currentData()

        # Changing release invalidates packages from the previous release.
        self._release = None
        self._available_packages.clear()
        self._downloaded_packages.clear()

        self.firmware_combo.clear()
        self.firmware_combo.addItem(
            "Load the selected release first",
            None
        )

        if selected_release:

            tag = selected_release.get(
                "tag_name",
                "Unknown"
            )

            self.release_label.setText(
                f"Selected release: {tag}. Click Load Release to retrieve its firmware."
            )

            self.progress_label.setText(
                f"Selected release {tag}. It has not been loaded yet."
            )

            self.log(f"Selected release: {tag}")

        else:
            self.release_label.setText(
                "Release: Not selected"
            )

        self.update_firmware_information()
        self._update_action_states()

    # ------------------------------------------------------
    # Load selected release manifests
    # ------------------------------------------------------

    def load_selected_release(self):

        selected_release = self.release_combo.currentData()

        if not selected_release:
            QMessageBox.warning(
                self,
                "No Release Selected",
                "Fetch releases and select a release version first."
            )
            return

        tag = selected_release.get("tag_name")

        if not tag:
            QMessageBox.warning(
                self,
                "Invalid Release",
                "The selected release does not have a valid tag."
            )
            return

        # Clear any previous release's package and download state.
        self._release = None
        self._available_packages.clear()
        self._downloaded_packages.clear()

        self.firmware_combo.clear()
        self.firmware_combo.addItem(
            "Loading firmware packages...",
            None
        )

        self.release_label.setText(
            f"Loading release: {tag}"
        )

        self.progress_bar.setRange(0, 0)

        self.progress_label.setText(
            f"Retrieving firmware manifests for {tag}..."
        )

        self.log(
            f"Loading firmware packages for release {tag}..."
        )

        self._set_operation_busy(True)

        worker = FetchFirmwareWorker(
            self._repository_owner,
            self._repository_name,
            selected_release
        )

        worker.progress.connect(self._on_fetch_progress)
        worker.succeeded.connect(self._on_fetch_success)
        worker.failed.connect(self._on_load_release_error)

        if not self._start_worker(worker):
            self._set_operation_busy(False)

    def _on_fetch_success(self, data):

        self._release = data["release"]

        release_tag = data["release_tag"]

        self._available_packages.clear()
        self._downloaded_packages.clear()

        self.firmware_combo.clear()

        for package in data["packages"]:

            name = package["firmware_name"]
            directory = package["firmware_directory"]

            self._available_packages[directory] = package

            suffix = (
                " - source rebuild required for ST-LINK"
                if package.get("requires_swd_build")
                else ""
            )
            self.firmware_combo.addItem(
                f"{name} ({package['manifest']['version']}){suffix}",
                directory
            )

        self.release_label.setText(
            f"Loaded release: {release_tag}"
        )

        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)

        self.progress_label.setText(
            f"Found {len(data['packages'])} firmware project(s) "
            f"for {release_tag}."
        )

        self.log(
            f"GitHub release {release_tag} loaded successfully."
        )

        for package in data["packages"]:
            self.log(
                f"Available firmware: {package['firmware_name']} "
                f"version {package['manifest']['version']}"
            )

        for error in data["errors"]:
            self.log(f"Firmware skipped: {error}")
        for warning in data.get("warnings", []):
            self.log(f"Firmware compatibility warning: {warning}")

        self.update_firmware_information()
        self._set_operation_busy(False)

        warnings = data.get("warnings", [])
        if data["errors"] or warnings:
            messages = data["errors"] + warnings
            QMessageBox.warning(
                self,
                "Firmware Projects Need Attention",
                "\n".join(messages)
            )

    def _on_load_release_error(self, message):

        self._release = None
        self._available_packages.clear()
        self._downloaded_packages.clear()

        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)

        self.progress_label.setText(
            "Selected release could not be loaded."
        )

        self.firmware_combo.clear()
        self.firmware_combo.addItem(
            "No valid firmware package loaded",
            None
        )

        selected_release = self.release_combo.currentData()

        if selected_release:
            tag = selected_release.get("tag_name", "Unknown")
            self.release_label.setText(
                f"Failed to load release: {tag}"
            )
        else:
            self.release_label.setText(
                "Release: Not available"
            )

        self.log(
            f"Selected release loading failed: {message}"
        )

        self.update_firmware_information()
        self._set_operation_busy(False)

        QMessageBox.critical(
            self,
            "Release Loading Failed",
            message
        )

    def build_selected_swd_project(self):
        project_key = self.firmware_combo.currentData()
        package = self._available_packages.get(project_key)
        if (
            self._release is None
            or not package
            or not package.get("requires_swd_build")
        ):
            QMessageBox.warning(
                self,
                "Source Build Unavailable",
                "Load a release and select a project marked as requiring "
                "an ST-LINK source rebuild."
            )
            return

        release_tag = self._release.get("tag_name")
        if not isinstance(release_tag, str) or not release_tag:
            QMessageBox.warning(
                self,
                "Invalid Release",
                "The selected release does not have a valid tag."
            )
            return

        self.log(
            f"Building {package['firmware_name']} from release "
            f"{release_tag} for the ST-LINK layout."
        )
        self.progress_label.setText(
            f"Preparing source build for {package['firmware_name']}..."
        )
        self._set_operation_busy(True)

        worker = ReleaseProjectBuildWorker(
            owner=self._repository_owner,
            repository=self._repository_name,
            release_tag=release_tag,
            package=package,
            destination_root=self.download_directory / "builds",
        )
        worker.progress.connect(self._on_fetch_progress)
        worker.succeeded.connect(
            self._on_release_project_build_success
        )
        worker.failed.connect(
            self._on_release_project_build_error
        )
        if not self._start_worker(worker):
            self._set_operation_busy(False)

    def _on_release_project_build_success(self, result):
        package = result["package"]
        package_key = package["firmware_directory"]
        self._available_packages[package_key] = package
        self._downloaded_packages[package_key] = (
            result["downloaded_package"]
        )
        self.firmware_combo.setItemText(
            self.firmware_combo.currentIndex(),
            f"{package['firmware_name']} "
            f"({package['manifest']['version']}) - ST-LINK build ready",
        )

        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.progress_label.setText(
            "Source build passed ST-LINK memory validation."
        )
        self.log(
            f"Built ELF: {package['artifact_path']}"
        )
        self.log(f"Release commit: {package['commit_sha']}")
        self.log(
            f"Built firmware SHA-256: "
            f"{result['downloaded_package']['sha256']}"
        )
        self.log(
            "Source build passed ST-LINK application-slot validation. "
            "No Flash erase or write was performed."
        )

        self.update_firmware_information()
        self._set_operation_busy(False)
        self._show_firmware_page()
        QMessageBox.information(
            self,
            "ST-LINK Build Ready",
            "The release source was rebuilt for the selected ST-LINK "
            "slot and passed ELF memory validation.\n\n"
            f"Firmware: {package['firmware_name']}\n"
            f"Destination: {package['destination_name']}\n"
            f"ELF: {package['artifact_path']}\n\n"
            "No Flash erase or write was performed. Review the firmware "
            "and explicitly confirm before flashing."
        )

    def _on_release_project_build_error(self, message):
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_label.setText("ST-LINK source build failed.")
        self.log(f"ST-LINK source build failed: {message}")
        self._set_operation_busy(False)
        QMessageBox.critical(
            self,
            "ST-LINK Source Build Failed",
            message,
        )

    # ------------------------------------------------------
    # Firmware information display
    # ------------------------------------------------------

    def update_firmware_information(self, _index=None):

        directory = self.firmware_combo.currentData()

        if not directory:

            self.firmware_id_label.setText("Not loaded")
            self.version_label.setText("Not loaded")
            self.mcu_label.setText("STM32F103RBT6")
            self.slot_label.setText("Not selected")
            self.size_label.setText("Not available")
            self.validation_label.setText("Not validated")

            self._update_action_states()
            return

        package = self._available_packages.get(directory)

        if not package:
            self._update_action_states()
            return

        manifest = package["manifest"]

        self.firmware_id_label.setText(
            str(manifest.get("firmware_id", "Not specified"))
        )

        self.version_label.setText(
            str(manifest.get("version", "Not specified"))
        )

        target = manifest.get("target", {})

        if not isinstance(target, dict):
            target = {}

        target_mcu = (
            manifest.get("target_mcu")
            or target.get("mcu")
            or "STM32F103RBT6"
        )

        self.mcu_label.setText(str(target_mcu))

        flash = manifest.get("flash", {})

        if not isinstance(flash, dict):
            flash = {}

        self.slot_label.setText(
            str(flash.get("slot", "Not specified"))
        )

        downloaded_package = self._downloaded_packages.get(directory)

        if downloaded_package:

            self.size_label.setText(
                f"{downloaded_package['firmware_size']:,} bytes"
            )

            if package.get("source_type") in {"branch", "swd-build"}:
                self.validation_label.setText(
                    "PASSED - ELF memory validated"
                )
            else:
                self.validation_label.setText(
                    "PASSED - Binary verified"
                )

        else:

            self.size_label.setText(
                f"{package['asset_size']:,} bytes"
            )

            self.validation_label.setText(
                "Manifest passed; binary not downloaded"
            )

        self._update_action_states()

    # ------------------------------------------------------
    # Download selected firmware
    # ------------------------------------------------------

    def download_selected_firmware(self):

        if self._release is None:
            QMessageBox.warning(
                self,
                "No Release",
                "Load a GitHub release first."
            )
            return

        firmware_directory = self.firmware_combo.currentData()

        if not firmware_directory:
            QMessageBox.warning(
                self,
                "No Firmware",
                "Select a valid firmware package."
            )
            return

        package = self._available_packages.get(firmware_directory)

        if not package:
            QMessageBox.warning(
                self,
                "Firmware Not Found",
                "The selected firmware package is not available."
            )
            return

        self._downloaded_packages.pop(firmware_directory, None)

        self.update_firmware_information()

        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)

        self.progress_label.setText(
            "Starting firmware download..."
        )

        release_tag = self._release.get("tag_name", "Unknown")

        self.log(
            f"Starting download: {package['firmware_name']} "
            f"from release {release_tag}"
        )

        self._set_operation_busy(True)

        worker = FirmwareDownloadWorker(
            owner=self._repository_owner,
            repository=self._repository_name,
            release=self._release,
            firmware_directory=firmware_directory,
            destination_root=self.download_directory
        )

        worker.progress.connect(self._on_download_progress)
        worker.succeeded.connect(self._on_download_success)
        worker.failed.connect(self._on_download_error)

        if not self._start_worker(worker):
            self._set_operation_busy(False)

    def _on_download_progress(self, percentage, message):

        self.progress_bar.setValue(percentage)
        self.progress_label.setText(message)
        self.release_label.setText(message)

    def _on_download_success(self, firmware_directory, result):

        self._downloaded_packages[firmware_directory] = result

        self.progress_bar.setValue(100)

        self.progress_label.setText(
            "Firmware downloaded and validated successfully."
        )
        self.release_label.setText(
            "Firmware downloaded and validated. Review the package before "
            "flashing."
        )

        self.log(
            f"Firmware downloaded: {result['firmware_name']}"
        )

        self.log(f"Firmware path: {result['firmware_path']}")
        self.log(f"Manifest path: {result['manifest_path']}")

        self.log(
            "Firmware binary integrity validation passed."
        )

        if self.firmware_combo.currentData() == firmware_directory:
            self.update_firmware_information()

        self._set_operation_busy(False)
        self._show_firmware_page()

        QMessageBox.information(
            self,
            "Download Successful",
            "Firmware downloaded and validated successfully.\n\n"
            f"Firmware: {result['firmware_name']}\n"
            f"Version: {result['version']}\n"
            f"Slot: {result['flash_slot']}\n"
            f"Size: {result['firmware_size']:,} bytes\n\n"
            "The package is ready for deployment."
        )

    def _on_download_error(self, message):

        self.progress_label.setText(
            "Firmware download or validation failed."
        )
        self.release_label.setText(
            "Firmware download or validation failed."
        )

        self.log(f"Firmware download failed: {message}")

        self.validation_label.setText(
            "Download/validation failed"
        )

        self._set_operation_busy(False)

        QMessageBox.critical(
            self,
            "Firmware Download Failed",
            message
        )

    # ------------------------------------------------------
    # UART firmware deployment
    # ------------------------------------------------------

    def deploy_selected_firmware(self):

        if not self.serial_manager.is_connected:
            QMessageBox.warning(
                self,
                "Device Not Connected",
                "Connect to the STM32 before deploying firmware."
            )
            return

        if not self._uart_settings_support_deployment():
            QMessageBox.warning(
                self,
                "Unsupported UART Deployment Settings",
                "The STM32 bootloader protocol requires 8 data bits, "
                "no parity, 1 stop bit, and no flow control.",
            )
            return

        firmware_directory = self.firmware_combo.currentData()

        if not firmware_directory:
            QMessageBox.warning(
                self,
                "No Firmware Selected",
                "Select a firmware package first."
            )
            return

        package = self._downloaded_packages.get(
            firmware_directory
        )

        if not package:
            QMessageBox.warning(
                self,
                "Firmware Not Downloaded",
                "Download and validate the selected firmware first."
            )
            return

        slot = package.get("flash_slot", "Unknown")
        firmware_name = package.get("firmware_name", "Unknown")
        version = package.get("version", "Unknown")

        confirmation = QMessageBox.question(
            self,
            "Confirm Firmware Deployment",
            "You are about to deploy firmware to the STM32.\n\n"
            f"Firmware: {firmware_name}\n"
            f"Version: {version}\n"
            f"Target Flash slot: {slot}\n\n"
            "IMPORTANT:\n"
            "1. The STM32 bootloader must be running and waiting "
            "for the UART update command.\n"
            "2. Do not disconnect power or UART during deployment.\n"
            "3. If communication fails after Flash erase, the "
            "selected slot may be incomplete or unbootable.\n"
            "4. The other firmware slot is not intentionally "
            "targeted by this operation.\n\n"
            "Do you want to continue?",
            QMessageBox.StandardButton.Yes
            | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No
        )

        if confirmation != QMessageBox.StandardButton.Yes:
            self.log("Firmware deployment cancelled by user.")
            return

        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)

        self.progress_label.setText(
            "Preparing UART firmware deployment..."
        )

        self.log(
            f"Starting deployment: {firmware_name}, "
            f"slot {slot}."
        )

        self._set_operation_busy(True)

        worker = DeploymentWorker(
            serial_manager=self.serial_manager,
            firmware_package=package
        )

        worker.progress.connect(self._on_deployment_progress)
        worker.succeeded.connect(self._on_deployment_success)
        worker.failed.connect(self._on_deployment_error)

        if not self._start_worker(worker):
            self._set_operation_busy(False)

    def _on_deployment_progress(self, percentage, message):

        self.progress_bar.setValue(percentage)
        self.progress_label.setText(message)

    def _on_deployment_success(self, result):

        self.progress_bar.setValue(100)

        self.progress_label.setText(
            "Firmware deployment completed successfully."
        )

        self.validation_label.setText(
            "PASSED - Deployment successful"
        )

        self.log("Firmware deployment completed successfully.")

        self.log(f"Target slot: {result['slot']}")
        self.log(f"Firmware size: {result['size']:,} bytes")
        self.log(f"Firmware CRC32: {result['crc32']}")
        self.log(f"Firmware SHA-256: {result['sha256']}")

        self._set_operation_busy(False)

        QMessageBox.information(
            self,
            "Deployment Successful",
            "Firmware deployment completed successfully.\n\n"
            f"Firmware: {result['firmware_name']}\n"
            f"Version: {result['version']}\n"
            f"Target slot: {result['slot']}\n"
            f"Size: {result['size']:,} bytes\n"
            f"CRC32: {result['crc32']}\n\n"
            "The bootloader confirmed the final firmware CRC."
        )

    def _on_deployment_error(self, message, potentially_incomplete):

        self.progress_label.setText(
            "Firmware deployment failed."
        )

        self.log(f"Firmware deployment failed: {message}")

        self._set_operation_busy(False)

        if potentially_incomplete:

            warning = (
                "\n\nWARNING: The failure occurred during or after "
                "the Flash erase stage. The selected firmware slot "
                "may contain an incomplete image and may not boot. "
                "Do not assume that slot is usable. Check the other "
                "slot before relying on it."
            )

        else:

            warning = (
                "\n\nThe error was reported before the host confirmed "
                "the Flash erase stage. Check the connection and "
                "bootloader state before retrying."
            )

        QMessageBox.critical(
            self,
            "Firmware Deployment Failed",
            message + warning
        )

    # ------------------------------------------------------
    # Serial port discovery
    # ------------------------------------------------------

    def refresh_ports(self):

        self.port_combo.clear()

        try:
            ports = list_ports.comports()

            for port in ports:

                description = (
                    f"{port.device} - {port.description}"
                )

                self.port_combo.addItem(
                    description,
                    port.device
                )

            if not ports:
                self.port_combo.addItem(
                    "No COM ports detected",
                    None
                )
                self.log("No serial ports detected.")

            else:
                self.log(
                    f"Detected {len(ports)} serial port(s)."
                )

        except Exception as error:
            self.log(f"Port discovery failed: {error}")

        self._update_action_states()

    # ------------------------------------------------------
    # Serial connection
    # ------------------------------------------------------

    def connect_device(self):

        port = self.port_combo.currentData()

        if not port:
            QMessageBox.warning(
                self,
                "No Device",
                "Please select a valid COM port."
            )
            return

        baudrate = int(self.baud_combo.currentText())
        flow_control = self.flow_control_combo.currentText()
        serial_settings = {
            "bytesize": int(self.data_bits_combo.currentText()),
            "parity": {
                "None": serial.PARITY_NONE,
                "Even": serial.PARITY_EVEN,
                "Odd": serial.PARITY_ODD,
            }[self.parity_combo.currentText()],
            "stopbits": {
                "1": serial.STOPBITS_ONE,
                "1.5": serial.STOPBITS_ONE_POINT_FIVE,
                "2": serial.STOPBITS_TWO,
            }[self.stop_bits_combo.currentText()],
            "rtscts": flow_control == "RTS/CTS",
            "xonxoff": flow_control == "XON/XOFF",
        }

        try:
            self.serial_manager.connect(
                port,
                baudrate=baudrate,
                **serial_settings,
            )

            self.uart_connection_status.setText("CONNECTED")
            self.uart_connection_status.setObjectName("connected")
            self.uart_connection_status.style().unpolish(
                self.uart_connection_status
            )
            self.uart_connection_status.style().polish(
                self.uart_connection_status
            )
            self.connection_status.setText("CONNECTED")
            self.connection_status.setObjectName("connected")

            self.connection_status.style().unpolish(
                self.connection_status
            )
            self.connection_status.style().polish(
                self.connection_status
            )

            self.log(
                f"Connected to {port} at {baudrate} baud "
                f"({self.data_bits_combo.currentText()} data bits, "
                f"{self.parity_combo.currentText()} parity, "
                f"{self.stop_bits_combo.currentText()} stop bits, "
                f"{flow_control} flow control)."
            )

            self.workflow_instruction.setText(
                "Connected. Paste a GitHub repository and choose Inspect "
                "Repository to list all its branches and published "
                "releases. Load a supported firmware choice to continue."
            )
            self._show_repository_page()

        except SerialConnectionError as error:

            self.uart_connection_status.setText("CONNECTION FAILED")
            self.uart_connection_status.setObjectName("disconnected")
            self.uart_connection_status.style().unpolish(
                self.uart_connection_status
            )
            self.uart_connection_status.style().polish(
                self.uart_connection_status
            )
            self.log(f"Connection failed: {error}")

            QMessageBox.critical(
                self,
                "Connection Failed",
                str(error)
            )

    def disconnect_device(self):

        if self._operation_busy:
            return

        try:
            self.serial_manager.disconnect()
            self.log("Serial connection closed.")

        except Exception as error:
            self.log(f"Disconnect error: {error}")

        finally:

            self.uart_connection_status.setText("DISCONNECTED")
            self.uart_connection_status.setObjectName("disconnected")
            self.uart_connection_status.style().unpolish(
                self.uart_connection_status
            )
            self.uart_connection_status.style().polish(
                self.uart_connection_status
            )
            self.connection_status.setText("DISCONNECTED")
            self.connection_status.setObjectName("disconnected")

            self.connection_status.style().unpolish(
                self.connection_status
            )
            self.connection_status.style().polish(
                self.connection_status
            )

            self.workflow_instruction.setText(
                "Step 1: enter a GitHub repository and inspect it. All "
                "branches and published releases will be listed; only "
                "firmware with a known, validated mapping can be flashed."
            )
            self._update_action_states()
            self._update_swd_action_states()

    # ------------------------------------------------------
    # Application closing
    # ------------------------------------------------------

    def closeEvent(self, event):

        monitor_worker = getattr(
            self,
            "_hardware_monitor_worker",
            None,
        )
        if monitor_worker is not None and monitor_worker.isRunning():
            self._stop_hardware_monitor()
            QMessageBox.warning(
                self,
                "Stopping Hardware Monitor",
                "The current ST-LINK read will finish and the hardware "
                "monitor will stop. Close the application again afterward.",
            )
            event.ignore()
            return

        if (
            self._active_worker is not None
            and self._active_worker.isRunning()
        ):

            QMessageBox.warning(
                self,
                "Operation in Progress",
                "A firmware operation is still running.\n\n"
                "Wait for it to finish before closing the application."
            )

            event.ignore()
            return

        if self.serial_manager.is_connected:
            self.serial_manager.disconnect()

        event.accept()
