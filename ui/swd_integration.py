
import json
import logging
import threading
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtWidgets import (
    QGroupBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QComboBox,
    QProgressBar,
    QSpinBox,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
)

from managers.toolchain_manager import ToolchainManager
from services.stlink_probe_service import STLinkProbeService
from services.firmware_update_service import FirmwareUpdateService
from services.firmware_deployment_service import FirmwareDeploymentService
from services.swd_flash_service import SWDFlashError, SWDFlashService
from models.device_profile import DeviceProfile
from services.memory_policy import MemoryPolicy
from services.device_profile_registry import DeviceProfileRegistry
from programmers.stlink_memory_backend import STLinkMemoryBackend
from services.hardware_identification_service import (
    HardwareIdentificationService,
)


logger = logging.getLogger("FirmwareManager.SWD")


DEVICE_PROFILE_PATH = (
    Path(__file__).resolve().parent.parent
    / "profiles"
    / "stm32"
    / "stm32f103rbt6.json"
)

MEMORY_POLICY_PATH = (
    Path(__file__).resolve().parent.parent
    / "profiles"
    / "platforms"
    / "stm32_firmware_platform.json"
)


# ==========================================================
# Background worker: ST-LINK probe discovery
# ==========================================================

class STLinkDiscoveryWorker(QThread):

    succeeded = Signal(list, str)
    failed = Signal(str)
    progress = Signal(str)

    def run(self):
        try:
            self.progress.emit(
                "Locating STM32CubeProgrammer..."
            )

            report = ToolchainManager().detect_all()

            programmer_info = (
                report.get("tools", {}).get(
                    "stm32_programmer", {}
                )
            )

            if not programmer_info.get("available"):
                raise RuntimeError(
                    "STM32CubeProgrammer CLI is not available. "
                    "Install it or configure its executable path."
                )

            programmer_cli = programmer_info.get("path")

            if not programmer_cli:
                raise RuntimeError(
                    "Toolchain detection did not return "
                    "the STM32CubeProgrammer CLI path."
                )

            self.progress.emit(
                "Searching for connected ST-LINK probes..."
            )

            probes = STLinkProbeService().list_probes(
                programmer_cli
            )

            self.succeeded.emit(
                list(probes),
                str(programmer_cli)
            )

        except Exception as error:
            logger.exception("ST-LINK discovery failed.")
            self.failed.emit(str(error))


class STLinkIdentificationWorker(QThread):

    succeeded = Signal(dict)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, programmer_cli, probe_serial):
        super().__init__()
        self.programmer_cli = programmer_cli
        self.probe_serial = probe_serial

    def run(self):
        try:
            self.progress.emit(
                "Connecting through ST-LINK to identify the MCU..."
            )
            identity = STLinkProbeService().identify_target(
                self.programmer_cli,
                self.probe_serial,
            )
            resolution = DeviceProfileRegistry().resolve(
                identity["device_id"],
                identity["flash_size_bytes"],
            )
            identity["profile_supported"] = resolution.supported
            identity["profile_message"] = resolution.message
            identity["profile_path"] = (
                str(resolution.profile_path)
                if resolution.profile_path
                else None
            )
            identity["policy_path"] = (
                str(resolution.policy_path)
                if resolution.policy_path
                else None
            )
            identity["profile_part_number"] = (
                resolution.profile.part_number
                if resolution.profile
                else None
            )
            identity["profile_identification_level"] = (
                resolution.profile.identification_level
                if resolution.profile
                else None
            )
            self.succeeded.emit(identity)
        except Exception as error:
            logger.exception("ST-LINK target identification failed.")
            self.failed.emit(str(error))


class HardwareIdentificationWorker(QThread):

    succeeded = Signal(object)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, programmer_cli, probe_serial, profile_path):
        super().__init__()
        self.programmer_cli = programmer_cli
        self.probe_serial = probe_serial
        self.profile_path = profile_path

    def run(self):
        try:
            profile = DeviceProfile.load(self.profile_path)
            with STLinkMemoryBackend(
                self.programmer_cli,
                self.probe_serial,
            ) as backend:
                service = HardwareIdentificationService(
                    backend,
                    profile,
                    progress_callback=self.progress.emit,
                )
                self.succeeded.emit(service.identify())
        except Exception as error:
            logger.exception("STM32 hardware identification failed.")
            self.failed.emit(str(error))


class HardwareMonitorWorker(QThread):

    sampled = Signal(object, bool)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(
        self,
        programmer_cli,
        probe_serial,
        profile_path,
        interval_seconds,
    ):
        super().__init__()
        self.programmer_cli = programmer_cli
        self.probe_serial = probe_serial
        self.profile_path = profile_path
        self.interval_seconds = interval_seconds
        self._stop_event = threading.Event()

    def request_stop(self):
        self._stop_event.set()

    def run(self):
        try:
            profile = DeviceProfile.load(self.profile_path)
            with STLinkMemoryBackend(
                self.programmer_cli,
                self.probe_serial,
            ) as backend:
                service = HardwareIdentificationService(
                    backend,
                    profile,
                    progress_callback=self.progress.emit,
                )
                previous_state = None
                while not self._stop_event.is_set():
                    identity = service.identify()
                    if self._stop_event.is_set():
                        break
                    current_state = (
                        identity.hardware_id,
                        identity.pin_states,
                    )
                    changed = current_state != previous_state
                    self.sampled.emit(identity, changed)
                    previous_state = current_state
                    if self._stop_event.wait(self.interval_seconds):
                        break
        except Exception as error:
            logger.exception("STM32 hardware monitoring stopped.")
            self.failed.emit(str(error))


# ==========================================================
# Background worker: SWD preparation and artifact export
# ==========================================================

class SWDPreparationWorker(QThread):

    progress = Signal(int, str)
    succeeded = Signal(dict)
    failed = Signal(str)

    def __init__(
        self,
        firmware_package,
        probe_serial,
        destination_name,
        programmer_cli,
        output_directory,
        device_profile_path=DEVICE_PROFILE_PATH,
        memory_policy_path=MEMORY_POLICY_PATH,
    ):
        super().__init__()

        self.firmware_package = dict(firmware_package)
        self.probe_serial = probe_serial
        self.destination_name = destination_name
        self.programmer_cli = programmer_cli
        self.output_directory = Path(output_directory)
        self.device_profile_path = Path(device_profile_path)
        self.memory_policy_path = Path(memory_policy_path)

    def _report_progress(self, stage, percentage, message):
        self.progress.emit(
            percentage,
            f"{stage}: {message}"
        )

    def run(self):
        try:
            downloaded = self.firmware_package.get(
                "downloaded_package"
            )

            if not isinstance(downloaded, dict):
                raise RuntimeError(
                    "Downloaded firmware information is missing."
                )

            firmware_path = downloaded.get("firmware_path")

            if not firmware_path:
                raise RuntimeError(
                    "Downloaded firmware path is missing."
                )

            firmware_path = Path(firmware_path)

            if not firmware_path.is_file():
                raise FileNotFoundError(
                    f"Firmware file not found: {firmware_path}"
                )

            if not self.probe_serial:
                raise ValueError(
                    "No ST-LINK probe serial number was selected."
                )

            if not self.programmer_cli:
                raise ValueError(
                    "STM32CubeProgrammer CLI path is missing."
                )

            self.progress.emit(
                2,
                "Loading STM32 device profile and memory policy..."
            )

            device = DeviceProfile.load(
                self.device_profile_path
            )

            policy = MemoryPolicy.load(
                self.memory_policy_path,
                device,
            )

            if (
                policy.target_mcu.strip().upper()
                != device.part_number.strip().upper()
            ):
                raise RuntimeError(
                    "Device profile and memory policy do not match."
                )

            self.progress.emit(
                5,
                "Starting read-only SWD preparation..."
            )

            update_service = FirmwareUpdateService()

            preparation = update_service.prepare(
                firmware_path=firmware_path,
                device=device,
                policy=policy,
                destination_name=self.destination_name,
                probe_serial=self.probe_serial,
                programmer_cli=self.programmer_cli,
                interface="SWD",
                progress_callback=self._report_progress,
            )

            if not preparation.success:
                details = "\n".join(preparation.errors)

                raise RuntimeError(
                    "Firmware preparation failed.\n"
                    f"Failed stage: {preparation.failed_stage}\n"
                    f"{details}"
                )

            if preparation.hardware_operation_performed:
                raise RuntimeError(
                    "Safety check failed: preparation reports "
                    "a hardware operation was performed."
                )

            if preparation.hardware_execution_enabled:
                raise RuntimeError(
                    "Safety check failed: hardware execution "
                    "must remain disabled."
                )

            self.progress.emit(
                95,
                "Exporting deployment artifacts and command previews..."
            )

            # The artifact service requires a new output directory.
           

            deployment = FirmwareDeploymentService().export_and_preview(
                preparation_result=preparation,
                output_directory=self.output_directory,
            )

            if not deployment.success:
                details = "\n".join(deployment.errors)

                raise RuntimeError(
                    "Deployment artifact generation failed.\n"
                    f"Failed stage: {deployment.failed_stage}\n"
                    f"{details}"
                )

            if deployment.destructive_hardware_operation_performed:
                raise RuntimeError(
                    "Safety check failed: destructive hardware "
                    "operation is reported."
                )

            if deployment.erase_write_execution_enabled:
                raise RuntimeError(
                    "Safety check failed: erase/write execution "
                    "must remain disabled."
                )

            if (
                deployment.command_plan is None
                or deployment.command_plan.execution_enabled
            ):
                raise RuntimeError(
                    "Safety check failed: invalid programmer "
                    "command plan."
                )

            result = {
                "preparation_summary": preparation.summary(),
                "deployment_summary": deployment.summary(),
                "output_directory": str(
                    deployment.artifact_result.output_directory
                ),
                "manifest_path": str(
                    deployment.artifact_result.manifest_path
                ),
                "page_files": [
                    str(path)
                    for path in deployment.artifact_result.page_files
                ],
                "probe_serial": self.probe_serial,
                "destination": self.destination_name,
                "hardware_operation_performed": False,
                "erase_write_execution_enabled": False,
            }

            self.progress.emit(
                100,
                "SWD preparation and artifact export completed."
            )

            self.succeeded.emit(result)

        except Exception as error:
            logger.exception("SWD preparation failed.")
            self.failed.emit(str(error))


class SWDFlashWorker(QThread):

    progress = Signal(int, str)
    succeeded = Signal(dict)
    failed = Signal(str, bool)

    def __init__(
        self,
        firmware_package,
        probe_serial,
        destination_name,
        programmer_cli,
        device_profile_path=DEVICE_PROFILE_PATH,
        memory_policy_path=MEMORY_POLICY_PATH,
    ):
        super().__init__()
        self.firmware_package = dict(firmware_package)
        self.probe_serial = probe_serial
        self.destination_name = destination_name
        self.programmer_cli = programmer_cli
        self.device_profile_path = Path(device_profile_path)
        self.memory_policy_path = Path(memory_policy_path)

    def _report_progress(self, stage, percentage, message):
        self.progress.emit(
            percentage,
            f"{stage}: {message}",
        )

    def run(self):
        try:
            downloaded = self.firmware_package.get(
                "downloaded_package"
            )
            if not isinstance(downloaded, dict):
                raise RuntimeError(
                    "Downloaded firmware information is missing."
                )

            firmware_path = downloaded.get("firmware_path")
            if not firmware_path:
                raise RuntimeError(
                    "Downloaded firmware path is missing."
                )

            device = DeviceProfile.load(self.device_profile_path)
            policy = MemoryPolicy.load(
                self.memory_policy_path,
                device,
            )
            result = SWDFlashService().flash(
                firmware_path=firmware_path,
                destination_name=self.destination_name,
                device=device,
                policy=policy,
                probe_serial=self.probe_serial,
                programmer_cli=self.programmer_cli,
                progress_callback=self._report_progress,
            )
            self.succeeded.emit(result)

        except SWDFlashError as error:
            logger.exception("SWD firmware flashing failed.")
            self.failed.emit(
                str(error),
                error.flash_may_be_incomplete,
            )
        except Exception as error:
            logger.exception("SWD firmware flashing failed.")
            self.failed.emit(str(error), False)


# ==========================================================
# SWD GUI integration mixin
# ==========================================================

class SWDIntegrationMixin:

    def _init_swd_integration(self):

        self._stlink_probes = []
        self._programmer_cli = None
        self._last_swd_result = None
        self._identified_stm32_target = None
        self._selected_device_profile_path = None
        self._selected_memory_policy_path = None

        self._swd_probe_worker = None
        self._swd_identification_worker = None
        self._hardware_identification_worker = None
        self._hardware_monitor_worker = None
        self._hardware_monitor_stopping = False
        self._hardware_monitor_error = None
        self._swd_preparation_worker = None
        self._swd_flash_worker = None

    # ------------------------------------------------------
    # Device interface and SWD programming UI
    # ------------------------------------------------------

    def _build_stlink_device_ui(self, device_layout):
        group = QGroupBox("ST-LINK")
        layout = QVBoxLayout(group)
        layout.setSpacing(10)

        description = QLabel(
            "Scan for your ST-LINK, then connect to identify the board. "
            "The board is checked before any firmware can be flashed."
        )
        self._set_wrapped_label(description)
        layout.addWidget(description)

        probe_row = QHBoxLayout()
        probe_row.addWidget(QLabel("Probe"))

        self.stlink_combo = QComboBox()
        self.stlink_combo.addItem("Scan for probes", None)
        self.stlink_combo.setMinimumContentsLength(12)
        self.stlink_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.stlink_combo.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Fixed,
        )
        self.stlink_combo.currentIndexChanged.connect(
            self._on_stlink_probe_selection_changed
        )
        probe_row.addWidget(self.stlink_combo, 1)

        self.stlink_refresh_button = QPushButton("Scan")
        self.stlink_refresh_button.clicked.connect(
            self.refresh_stlink_probes
        )
        probe_row.addWidget(self.stlink_refresh_button)
        layout.addLayout(probe_row)

        self.stlink_information_label = QLabel(
            "No board connected."
        )
        self._set_wrapped_label(self.stlink_information_label)
        layout.addWidget(self.stlink_information_label)

        connection_status_row = QHBoxLayout()
        connection_status_row.addWidget(QLabel("Status"))
        self.stlink_connection_status = QLabel("DISCONNECTED")
        self.stlink_connection_status.setObjectName("disconnected")
        connection_status_row.addWidget(self.stlink_connection_status)
        connection_status_row.addStretch(1)
        layout.addLayout(connection_status_row)

        self.stlink_identify_button = QPushButton("Connect and identify board")
        self.stlink_identify_button.setObjectName("primaryAction")
        self.stlink_identify_button.clicked.connect(
            self.identify_stlink_target
        )
        layout.addWidget(self.stlink_identify_button)

        connection_actions = QVBoxLayout()
        connection_manage_row = QHBoxLayout()
        self.stlink_disconnect_button = QPushButton("Disconnect")
        self.stlink_disconnect_button.setEnabled(False)
        self.stlink_disconnect_button.setToolTip(
            "Clear the identified target and disable ST-LINK programming."
        )
        self.stlink_disconnect_button.clicked.connect(
            self.disconnect_stlink_target
        )
        connection_manage_row.addWidget(self.stlink_disconnect_button)
        self.stlink_back_button = QPushButton("Change connection")
        self.stlink_back_button.clicked.connect(self._show_device_page)
        connection_manage_row.addWidget(self.stlink_back_button)
        connection_manage_row.addStretch(1)
        connection_actions.addLayout(connection_manage_row)

        connection_continue_row = QHBoxLayout()
        connection_continue_row.addStretch(1)
        self.stlink_continue_button = QPushButton("Choose firmware")
        self.stlink_continue_button.setObjectName("primaryAction")
        self.stlink_continue_button.setEnabled(False)
        self.stlink_continue_button.clicked.connect(
            self._show_repository_page
        )
        connection_continue_row.addWidget(self.stlink_continue_button)
        connection_actions.addLayout(connection_continue_row)
        layout.addLayout(connection_actions)

        device_layout.addWidget(group)

        identity_group = QGroupBox("Hardware identity")
        identity_layout = QVBoxLayout(identity_group)
        identity_layout.setSpacing(10)

        identity_description = QLabel(
            "Read the PC0-PC3 hardware ID and the MCU's unique ID. "
            "The original GPIO settings and CPU running state are restored "
            "after each read. Flash memory is not changed."
        )
        self._set_wrapped_label(identity_description)
        identity_layout.addWidget(identity_description)

        identity_form = QFormLayout()
        identity_form.setHorizontalSpacing(12)
        identity_form.setVerticalSpacing(8)
        self.hardware_identity_value = QLabel("Not read")
        self.hardware_identity_pins = QLabel("PC0: -   PC1: -   PC2: -   PC3: -")
        self._set_wrapped_label(self.hardware_identity_pins)
        self.hardware_identity_uid = QLabel("Not read")
        self.hardware_identity_uid.setTextInteractionFlags(
            self.hardware_identity_uid.textInteractionFlags()
            | Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self._set_wrapped_label(self.hardware_identity_uid)
        self.hardware_identity_target = QLabel("Not read")
        self._set_wrapped_label(self.hardware_identity_target)
        self.hardware_identity_read_at = QLabel("Not read")
        identity_form.addRow("Hardware ID", self.hardware_identity_value)
        identity_form.addRow("Pin states", self.hardware_identity_pins)
        identity_form.addRow("MCU unique ID", self.hardware_identity_uid)
        identity_form.addRow("MCU / silicon ID", self.hardware_identity_target)
        identity_form.addRow("Last read", self.hardware_identity_read_at)
        identity_layout.addLayout(identity_form)

        self.hardware_identity_status = QLabel(
            "Connect and identify an MCU before reading hardware identity."
        )
        self._set_wrapped_label(self.hardware_identity_status)
        identity_layout.addWidget(self.hardware_identity_status)

        identity_read_row = QHBoxLayout()
        self.hardware_identity_read_button = QPushButton(
            "Read hardware identity"
        )
        self.hardware_identity_read_button.clicked.connect(
            self.read_hardware_identity
        )
        identity_read_row.addWidget(self.hardware_identity_read_button)
        identity_read_row.addStretch(1)
        identity_layout.addLayout(identity_read_row)

        monitor_interval_form = QFormLayout()
        self.hardware_monitor_interval = QSpinBox()
        self.hardware_monitor_interval.setRange(1, 3600)
        self.hardware_monitor_interval.setValue(2)
        self.hardware_monitor_interval.setSuffix(" s")
        self.hardware_monitor_interval.setToolTip(
            "Minimum delay between samples. Each sample also requires "
            "several ST-LINK transactions."
        )
        monitor_interval_form.addRow(
            "Sample interval",
            self.hardware_monitor_interval,
        )
        identity_layout.addLayout(monitor_interval_form)

        monitor_action_row = QHBoxLayout()
        self.hardware_monitor_button = QPushButton("Start monitoring")
        self.hardware_monitor_button.clicked.connect(
            self.start_hardware_monitoring
        )
        self.hardware_monitor_stop_button = QPushButton("Stop monitoring")
        self.hardware_monitor_stop_button.clicked.connect(
            self._stop_hardware_monitor
        )
        monitor_action_row.addWidget(self.hardware_monitor_button)
        monitor_action_row.addWidget(self.hardware_monitor_stop_button)
        monitor_action_row.addStretch(1)
        identity_layout.addLayout(monitor_action_row)

        monitor_note = QLabel(
            "Monitoring samples pins periodically; short pulses between "
            "samples may be missed."
        )
        self._set_wrapped_label(monitor_note)
        identity_layout.addWidget(monitor_note)
        device_layout.addWidget(identity_group)

    def _build_swd_ui(self, main_layout):

        group = QGroupBox("ST-LINK upload")
        layout = QVBoxLayout(group)
        layout.setSpacing(10)

        description = QLabel(
            "The firmware is checked against the connected board before "
            "writing. You will be asked to confirm, and the upload is verified."
        )
        self._set_wrapped_label(description)
        layout.addWidget(description)

        # Preparation progress

        self.swd_progress_label = QLabel(
            "No update check has been run."
        )
        self._set_wrapped_label(self.swd_progress_label)

        self.swd_progress_bar = QProgressBar()
        self.swd_progress_bar.setRange(0, 100)
        self.swd_progress_bar.setValue(0)

        layout.addWidget(self.swd_progress_label)
        layout.addWidget(self.swd_progress_bar)

        # Preparation and programming actions

        action_row = QVBoxLayout()

        self.swd_prepare_button = QPushButton("Check update (no changes)")

        self.swd_prepare_button.setToolTip(
            "Review the board's existing firmware and prepare an update. "
            "This does not erase or write to the board."
        )

        self.swd_prepare_button.clicked.connect(
            self.prepare_swd_package
        )

        self.swd_flash_button = QPushButton("Flash firmware")
        self.swd_flash_button.setObjectName("destructiveAction")
        self.swd_flash_button.setToolTip(
            "Write and verify the selected firmware. You must confirm "
            "before the board is changed."
        )
        self.swd_flash_button.clicked.connect(
            self.flash_selected_firmware
        )

        action_row.addWidget(self.swd_prepare_button)
        action_row.addWidget(self.swd_flash_button)
        layout.addLayout(action_row)

        # Results

        result_label = QLabel("Update details")

        layout.addWidget(result_label)

        self.swd_result_view = QTextEdit()
        self.swd_result_view.setReadOnly(True)
        self.swd_result_view.setMinimumHeight(150)
        self.swd_result_view.setPlaceholderText(
            "Update check and upload details will appear here."
        )

        layout.addWidget(self.swd_result_view)

        main_layout.addWidget(group)

        # Invalidate previous result when selected firmware changes.
        self.firmware_combo.currentIndexChanged.connect(
            self._on_swd_package_changed
        )

        self._update_swd_action_states()

    # ------------------------------------------------------
    # Package selection
    # ------------------------------------------------------

    @staticmethod
    def _resolve_destination_name(package):
        destination_name = package.get("destination_name")
        if destination_name in {
            "bootloader",
            "application-a",
            "application-b",
        }:
            return destination_name

        manifest = package.get("manifest", {})

        if not isinstance(manifest, dict):
            raise ValueError(
                "Firmware manifest is invalid."
            )

        flash = manifest.get("flash", {})

        if not isinstance(flash, dict):
            raise ValueError(
                "Firmware manifest does not contain valid Flash settings."
            )

        slot = flash.get("slot")

        if not isinstance(slot, str) or not slot.strip():
            raise ValueError(
                "Firmware manifest does not specify a Flash slot."
            )

        normalized = slot.strip().lower().replace("_", "-")

        mapping = {
            "fw1": "application-a",
            "fw1-led": "application-a",
            "application-a": "application-a",
            "slot-a": "application-a",

            "fw2": "application-b",
            "fw2-led": "application-b",
            "application-b": "application-b",
            "slot-b": "application-b",
        }

        destination = mapping.get(normalized)

        if destination is None:
            raise ValueError(
                f"Unsupported firmware slot '{slot}'. "
                "No safe memory-policy mapping is configured."
            )

        return destination

    def _get_selected_downloaded_package(self):

        directory = self.firmware_combo.currentData()

        if not directory:
            return None

        package = self._available_packages.get(directory)

        if not package:
            return None

        downloaded = self._downloaded_packages.get(directory)

        if not downloaded:
            return None

        combined = dict(package)
        combined["downloaded_package"] = downloaded

        return combined

    def _on_swd_package_changed(self, _index=None):

        self._last_swd_result = None

        if hasattr(self, "swd_result_view"):
            self.swd_result_view.clear()

        if hasattr(self, "swd_progress_bar"):
            self.swd_progress_bar.setValue(0)

        if hasattr(self, "swd_progress_label"):
            self.swd_progress_label.setText(
                "Firmware selection changed. "
                "Validate before preparing or flashing."
            )

        self._update_swd_action_states()

    # ------------------------------------------------------
    # Action states
    # ------------------------------------------------------

    def _update_swd_action_states(self):

        if not hasattr(self, "stlink_combo"):
            return

        busy = self._operation_busy
        selected_serial = self.stlink_combo.currentData()
        monitor_worker = self._hardware_monitor_worker
        monitor_running = bool(
            monitor_worker is not None and monitor_worker.isRunning()
        )
        monitor_active = monitor_worker is not None

        self.stlink_refresh_button.setEnabled(
            not busy
        )

        self.stlink_combo.setEnabled(
            not busy and self.stlink_combo.count() > 1
        )

        self.stlink_identify_button.setEnabled(
            not busy
            and bool(selected_serial)
            and bool(self._programmer_cli)
        )
        self.stlink_disconnect_button.setEnabled(
            (
                not busy
                or monitor_running
            )
            and self._identified_stm32_target is not None
        )
        self.stlink_continue_button.setEnabled(
            not busy and self._identified_stm32_target is not None
        )
        self.stlink_back_button.setEnabled(not busy)

        package = self._get_selected_downloaded_package()
        identified_target_supported = bool(
            self._identified_stm32_target
            and self._identified_stm32_target.get("profile_supported")
            and self._selected_device_profile_path
            and self._selected_memory_policy_path
        )

        self.swd_prepare_button.setEnabled(
            not busy
            and bool(selected_serial)
            and identified_target_supported
            and package is not None
            and bool(self._programmer_cli)
        )
        self.swd_flash_button.setEnabled(
            not busy
            and bool(selected_serial)
            and identified_target_supported
            and package is not None
            and bool(self._programmer_cli)
        )

        if not hasattr(self, "hardware_identity_read_button"):
            return

        hardware_identity_supported = bool(
            self._identified_stm32_target
            and self._identified_stm32_target.get("profile_supported")
            and self._selected_device_profile_path
            and selected_serial
            and self._programmer_cli
        )
        self.hardware_identity_read_button.setEnabled(
            not busy and hardware_identity_supported
        )
        self.hardware_monitor_interval.setEnabled(
            not busy and not monitor_active
        )
        self.hardware_monitor_button.setEnabled(
            not busy and not monitor_active and hardware_identity_supported
        )
        self.hardware_monitor_stop_button.setEnabled(
            monitor_active and not self._hardware_monitor_stopping
        )

    def _on_stlink_probe_selection_changed(self, _index=None):
        monitor_worker = self._hardware_monitor_worker
        if monitor_worker is not None and monitor_worker.isRunning():
            self._hardware_monitor_stopping = True
            monitor_worker.request_stop()
        self._identified_stm32_target = None
        self._selected_device_profile_path = None
        self._selected_memory_policy_path = None
        self._clear_hardware_identity_display()
        if hasattr(self, "stlink_connection_status"):
            self._set_stlink_connection_status("DISCONNECTED", False)
        if hasattr(self, "stlink_information_label"):
            if self.stlink_combo.currentData():
                self.stlink_information_label.setText(
                    "Probe selected. Connect and identify the MCU before "
                    "preparing or flashing firmware."
                )
            else:
                self.stlink_information_label.setText(
                    "No ST-LINK target identified."
                )
        self._update_swd_action_states()
        if hasattr(self, "dashboard_target_value"):
            self._refresh_dashboard_status()

    def _set_stlink_connection_status(self, text, connected):
        self.stlink_connection_status.setText(text)
        self.stlink_connection_status.setObjectName(
            "connected" if connected else "disconnected"
        )
        self.stlink_connection_status.style().unpolish(
            self.stlink_connection_status
        )
        self.stlink_connection_status.style().polish(
            self.stlink_connection_status
        )

    def disconnect_stlink_target(self):
        monitor_worker = self._hardware_monitor_worker
        if monitor_worker is not None and monitor_worker.isRunning():
            self._hardware_monitor_stopping = True
            monitor_worker.request_stop()
            self._identified_stm32_target = None
            self._selected_device_profile_path = None
            self._selected_memory_policy_path = None
            self._set_stlink_connection_status("DISCONNECTED", False)
            self.stlink_information_label.setText(
                "Monitoring is stopping. ST-LINK target identification "
                "has been cleared."
            )
            self._clear_hardware_identity_display()
            self.hardware_identity_status.setText(
                "Stopping the current read before disconnecting."
            )
            self.log(
                "ST-LINK monitor stopped by disconnect request; "
                "programming is disabled."
            )
            self._update_swd_action_states()
            self._refresh_dashboard_status()
            return

        if self._operation_busy:
            return

        self._identified_stm32_target = None
        self._selected_device_profile_path = None
        self._selected_memory_policy_path = None
        self._clear_hardware_identity_display()
        self._set_stlink_connection_status("DISCONNECTED", False)
        self.stlink_information_label.setText(
            "Target identification cleared. Reconnect and identify the MCU "
            "before preparing or flashing firmware."
        )
        self.log("ST-LINK target disconnected; programming is disabled.")
        self._update_swd_action_states()
        self._refresh_dashboard_status()

    def _require_hardware_identity_target(self):
        if self._operation_busy:
            return None

        probe_serial = self.stlink_combo.currentData()
        profile_path = self._selected_device_profile_path
        target_supported = bool(
            self._identified_stm32_target
            and self._identified_stm32_target.get("profile_supported")
            and profile_path
        )
        if (
            not probe_serial
            or not self._programmer_cli
            or not target_supported
        ):
            QMessageBox.warning(
                self,
                "Supported ST-LINK Target Required",
                "Connect and identify a supported STM32 target before "
                "reading hardware identity.",
            )
            return None
        return probe_serial, profile_path

    def _invalidate_stlink_hardware_identity(self, message):
        self._identified_stm32_target = None
        self._selected_device_profile_path = None
        self._selected_memory_policy_path = None
        self._clear_hardware_identity_display()
        self._set_stlink_connection_status("IDENTIFICATION ERROR", False)
        self.stlink_information_label.setText(message)
        self._update_swd_action_states()
        self._refresh_dashboard_status()

    def read_hardware_identity(self):
        target = self._require_hardware_identity_target()
        if target is None:
            return
        probe_serial, profile_path = target
        worker = HardwareIdentificationWorker(
            self._programmer_cli,
            probe_serial,
            profile_path,
        )
        worker.progress.connect(self._on_hardware_identity_progress)
        worker.succeeded.connect(self._on_hardware_identity_success)
        worker.failed.connect(self._on_hardware_identity_error)
        self._hardware_identification_worker = worker
        self.hardware_identity_status.setText(
            "Reading hardware pins and MCU identity..."
        )
        self._set_operation_busy(True)
        if not self._start_worker(worker):
            self._hardware_identification_worker = None
            self._set_operation_busy(False)

    def start_hardware_monitoring(self):
        worker = self._hardware_monitor_worker
        if worker is not None:
            return

        target = self._require_hardware_identity_target()
        if target is None:
            return
        probe_serial, profile_path = target
        worker = HardwareMonitorWorker(
            self._programmer_cli,
            probe_serial,
            profile_path,
            self.hardware_monitor_interval.value(),
        )
        worker.progress.connect(self._on_hardware_monitor_progress)
        worker.sampled.connect(self._on_hardware_monitor_sample)
        worker.failed.connect(self._on_hardware_monitor_error)
        worker.finished.connect(self._on_hardware_monitor_finished)
        self._hardware_monitor_worker = worker
        self._hardware_monitor_stopping = False
        self._hardware_monitor_error = None
        self.hardware_identity_status.setText("Starting hardware monitor...")
        self.log(
            "Starting PC0-PC3 hardware ID monitoring; MCU UID is not logged."
        )
        self._set_operation_busy(True)
        if not self._start_worker(worker):
            self._hardware_monitor_worker = None
            self._set_operation_busy(False)

    def _stop_hardware_monitor(self):
        worker = self._hardware_monitor_worker
        if worker is None:
            return
        self._hardware_monitor_stopping = True
        worker.request_stop()
        self.hardware_identity_status.setText(
            "Stopping after the current ST-LINK read..."
        )
        self.log("Stopping hardware identity monitoring.")
        self._update_swd_action_states()

    def _on_hardware_identity_progress(self, message):
        self.hardware_identity_status.setText(message)
        self.progress_label.setText(message)

    def _display_hardware_identity(self, identity):
        self.hardware_identity_value.setText(identity.hardware_id_hex)
        self.hardware_identity_pins.setText(
            "   ".join(
                f"PC{index}: {value}"
                for index, value in enumerate(identity.pin_states)
            )
        )
        self.hardware_identity_uid.setText(
            " ".join(
                identity.uid[index:index + 8]
                for index in range(0, len(identity.uid), 8)
            )
        )
        silicon_details = []
        if identity.device_id is not None:
            silicon_details.append(
                f"Device ID 0x{identity.device_id:03X}"
            )
        if identity.revision_id is not None:
            silicon_details.append(
                f"Revision 0x{identity.revision_id:04X}"
            )
        details = " | ".join(silicon_details) or "DBGMCU ID unavailable"
        target = self._identified_stm32_target or {}
        profile_part = target.get("profile_part_number")
        profile_level = target.get("profile_identification_level")
        target_label = identity.mcu_name
        if profile_level == "family" and profile_part:
            target_label = (
                f"{target_label} (family-level profile: {profile_part})"
            )
        self.hardware_identity_target.setText(
            f"{target_label} | {details}"
        )
        self.hardware_identity_read_at.setText(
            identity.read_at.strftime("%Y-%m-%d %H:%M:%S")
        )

    def _clear_hardware_identity_display(self):
        if not hasattr(self, "hardware_identity_value"):
            return
        self.hardware_identity_value.setText("Not read")
        self.hardware_identity_pins.setText(
            "PC0: -   PC1: -   PC2: -   PC3: -"
        )
        self.hardware_identity_uid.setText("Not read")
        self.hardware_identity_target.setText("Not read")
        self.hardware_identity_read_at.setText("Not read")
        self.hardware_identity_status.setText(
            "Connect and identify an MCU before reading hardware identity."
        )

    def _log_hardware_id(self, identity):
        pin_text = ", ".join(
            f"PC{index}={value}"
            for index, value in enumerate(identity.pin_states)
        )
        self.log(
            f"Hardware identity: HW_ID {identity.hardware_id_hex}; "
            f"{pin_text}. MCU UID omitted from the activity log."
        )

    def _on_hardware_identity_success(self, identity):
        self._display_hardware_identity(identity)
        self.hardware_identity_status.setText(
            "Hardware identity read successfully. GPIO and CPU state "
            "were restored."
        )
        self._log_hardware_id(identity)
        self._hardware_identification_worker = None
        self._set_operation_busy(False)

    def _on_hardware_identity_error(self, message):
        self._invalidate_stlink_hardware_identity(
            "Hardware identity could not be verified. Reconnect and identify "
            "the MCU before programming."
        )
        self.hardware_identity_status.setText(
            "Hardware identity failed; target programming is disabled."
        )
        self.log(f"Hardware identity read failed: {message}")
        self._hardware_identification_worker = None
        self._set_operation_busy(False)
        QMessageBox.critical(
            self,
            "Hardware Identity Failed",
            message,
        )

    def _on_hardware_monitor_progress(self, message):
        if not self._hardware_monitor_stopping:
            self.hardware_identity_status.setText(message)

    def _on_hardware_monitor_sample(self, identity, changed):
        if (
            self._hardware_monitor_stopping
            or self._identified_stm32_target is None
        ):
            return
        self._display_hardware_identity(identity)
        self.hardware_identity_status.setText(
            "Monitoring PC0-PC3. GPIO and CPU state are restored after "
            "each sample."
        )
        if changed:
            self._log_hardware_id(identity)

    def _on_hardware_monitor_error(self, message):
        self._hardware_monitor_error = message
        self._invalidate_stlink_hardware_identity(
            "Hardware monitoring failed. Reconnect and identify the MCU "
            "before programming."
        )
        self.hardware_identity_status.setText(
            "Monitoring failed; target programming is disabled."
        )
        self.log(f"Hardware monitoring stopped: {message}")

    def _on_hardware_monitor_finished(self):
        error = self._hardware_monitor_error
        was_stopping = self._hardware_monitor_stopping
        self._hardware_monitor_worker = None
        self._hardware_monitor_stopping = False
        self._hardware_monitor_error = None
        if error:
            self.hardware_identity_status.setText(
                f"Monitoring stopped: {error}"
            )
            QMessageBox.critical(
                self,
                "Hardware Monitoring Stopped",
                error,
            )
        elif was_stopping:
            self.hardware_identity_status.setText("Monitoring stopped.")
        else:
            self.hardware_identity_status.setText(
                "Hardware monitor finished."
            )
        self._set_operation_busy(False)

    # ------------------------------------------------------
    # Probe discovery
    # ------------------------------------------------------

    def refresh_stlink_probes(self):

        if self._operation_busy:
            return

        self.stlink_combo.clear()
        self.stlink_combo.addItem(
            "Discovering ST-LINK probes...",
            None
        )
        self._identified_stm32_target = None
        self._selected_device_profile_path = None
        self._selected_memory_policy_path = None
        self._clear_hardware_identity_display()

        self.stlink_information_label.setText(
            "Searching for connected ST-LINK probes..."
        )
        self._set_stlink_connection_status("DISCOVERING", False)

        self.progress_label.setText("Discovering ST-LINK probes...")
        self.swd_progress_label.setText(
            "ST-LINK discovery in progress..."
        )

        self.swd_progress_bar.setRange(0, 0)

        self.log(
            "Starting ST-LINK probe discovery."
        )

        self._set_operation_busy(True)

        worker = STLinkDiscoveryWorker()

        worker.progress.connect(
            self._on_stlink_discovery_progress
        )

        worker.succeeded.connect(
            self._on_stlink_discovery_success
        )

        worker.failed.connect(
            self._on_stlink_discovery_error
        )

        self._swd_probe_worker = worker

        if not self._start_worker(worker):
            self._swd_probe_worker = None
            self._set_operation_busy(False)

    def identify_stlink_target(self):
        if self._operation_busy:
            return

        probe_serial = self.stlink_combo.currentData()
        if not probe_serial or not self._programmer_cli:
            QMessageBox.warning(
                self,
                "ST-LINK Required",
                "Discover and select an ST-LINK probe first.",
            )
            return

        self.stlink_information_label.setText(
            "Connecting to the MCU and reading its identity..."
        )
        self._clear_hardware_identity_display()
        self._set_stlink_connection_status("CONNECTING", False)
        self.progress_label.setText(
            "Identifying target through ST-LINK..."
        )
        self.progress_bar.setRange(0, 0)
        self.log(
            f"Identifying STM32 target through ST-LINK {probe_serial}."
        )

        worker = STLinkIdentificationWorker(
            programmer_cli=self._programmer_cli,
            probe_serial=probe_serial,
        )
        worker.progress.connect(self._on_stlink_identification_progress)
        worker.succeeded.connect(self._on_stlink_identification_success)
        worker.failed.connect(self._on_stlink_identification_error)
        self._swd_identification_worker = worker
        self._set_operation_busy(True)
        if not self._start_worker(worker):
            self._swd_identification_worker = None
            self._set_operation_busy(False)

    def _on_stlink_identification_progress(self, message):
        self.progress_label.setText(message)
        self.log(message)

    def _on_stlink_identification_success(self, identity):
        self._identified_stm32_target = identity
        self._selected_device_profile_path = identity.get("profile_path")
        self._selected_memory_policy_path = identity.get("policy_path")

        flash_size = identity.get("flash_size_bytes")
        flash_text = (
            f"{flash_size // 1024} KiB Flash"
            if isinstance(flash_size, int)
            else "Flash capacity unavailable"
        )
        profile_status = identity["profile_message"]
        details = (
            f"Detected {identity['device_name']} "
            f"(device ID {identity['device_id']}, {flash_text}). "
            f"{profile_status}"
        )
        self.stlink_information_label.setText(details)
        self._set_stlink_connection_status("TARGET IDENTIFIED", True)
        self.log(details)

        profile_name = identity.get("profile_part_number")
        if identity.get("profile_supported") and profile_name:
            level = identity.get("profile_identification_level", "unknown")
            self.dashboard_target_value.setText(
                f"{profile_name} ({level}-level match)"
            )
            if level != "device":
                self.log(
                    "Target profile is family-level; exact package "
                    "variant is not established by the MCU device ID."
                )
        else:
            self.dashboard_target_value.setText(
                f"{identity['device_name']} - identification only"
            )

        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.progress_label.setText("Target identification completed.")
        self._swd_identification_worker = None
        self._set_operation_busy(False)

    def _on_stlink_identification_error(self, message):
        self._identified_stm32_target = None
        self._selected_device_profile_path = None
        self._selected_memory_policy_path = None
        self._clear_hardware_identity_display()
        self._set_stlink_connection_status("DISCONNECTED", False)
        self.stlink_information_label.setText(
            "Target identification failed. Programming is disabled."
        )
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_label.setText("Target identification failed.")
        self.log(f"ST-LINK target identification failed: {message}")
        self._swd_identification_worker = None
        self._set_operation_busy(False)
        QMessageBox.critical(
            self,
            "Target Identification Failed",
            message,
        )

    def _on_stlink_discovery_progress(self, message):

        self.swd_progress_label.setText(message)
        self.progress_label.setText(message)
        self.log(message)

    def _on_stlink_discovery_success(
        self,
        probes,
        programmer_cli,
    ):

        self._stlink_probes = list(probes)
        self._programmer_cli = programmer_cli

        self.stlink_combo.blockSignals(True)
        self.stlink_combo.clear()

        if not probes:

            self.stlink_combo.addItem(
                "No ST-LINK probes detected",
                None
            )

            self.stlink_information_label.setText(
                "No connected ST-LINK probes were found. "
                "Check the USB connection and ST-LINK driver."
            )
            self._set_stlink_connection_status("NO PROBE", False)

            self.log(
                "ST-LINK discovery completed: no probes found."
            )

        else:

            for probe in probes:

                serial = probe.serial_number

                label = (
                    f"{serial} "
                    f"(FW: {probe.firmware_version})"
                )

                self.stlink_combo.addItem(
                    label,
                    serial
                )

            self.stlink_information_label.setText(
                f"Detected {len(probes)} ST-LINK probe(s). "
                "Select the probe connected to the intended STM32."
            )
            self._set_stlink_connection_status("PROBE READY", False)

            self.log(
                f"Detected {len(probes)} ST-LINK probe(s)."
            )

            for probe in probes:
                self.log(
                    f"ST-LINK: {probe.serial_number}, "
                    f"firmware: {probe.firmware_version}"
                )

        self.swd_progress_bar.setRange(0, 100)
        self.swd_progress_bar.setValue(0)

        self.swd_progress_label.setText(
            f"ST-LINK discovery completed. "
            f"{len(probes)} probe(s) detected."
        )
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.progress_label.setText(
            f"ST-LINK discovery completed. {len(probes)} probe(s) detected."
        )

        self.stlink_combo.blockSignals(False)
        self._swd_probe_worker = None
        self._set_operation_busy(False)
        self._refresh_dashboard_status()

    def _on_stlink_discovery_error(self, message):

        self._stlink_probes = []
        self._programmer_cli = None
        self._identified_stm32_target = None
        self._selected_device_profile_path = None
        self._selected_memory_policy_path = None
        self._clear_hardware_identity_display()
        self._set_stlink_connection_status("DISCOVERY FAILED", False)

        self.stlink_combo.clear()
        self.stlink_combo.addItem(
            "Probe discovery failed",
            None
        )

        self.stlink_information_label.setText(
            "ST-LINK discovery failed."
        )

        self.swd_progress_bar.setRange(0, 100)
        self.swd_progress_bar.setValue(0)

        self.swd_progress_label.setText(
            "ST-LINK discovery failed."
        )
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_label.setText("ST-LINK discovery failed.")

        self.log(
            f"ST-LINK discovery failed: {message}"
        )

        self._swd_probe_worker = None
        self._set_operation_busy(False)
        self._refresh_dashboard_status()

        QMessageBox.critical(
            self,
            "ST-LINK Discovery Failed",
            message
        )

    # ------------------------------------------------------
    # SWD preparation
    # ------------------------------------------------------

    def prepare_swd_package(self):

        if self._operation_busy:
            return

        package = self._get_selected_downloaded_package()

        if package is None:
            QMessageBox.warning(
                self,
                "Firmware Not Downloaded",
                "Select and download a firmware package first."
            )
            return

        if not (
            self._identified_stm32_target
            and self._identified_stm32_target.get("profile_supported")
        ):
            QMessageBox.warning(
                self,
                "Supported Target Required",
                "Identify the MCU and load a unique matching profile and "
                "memory policy before preparing an SWD package.",
            )
            return

        probe_serial = self.stlink_combo.currentData()

        if not probe_serial:
            QMessageBox.warning(
                self,
                "No ST-LINK Selected",
                "Discover and select an ST-LINK probe first."
            )
            return

        if not self._programmer_cli:
            QMessageBox.warning(
                self,
                "Programmer Not Available",
                "Refresh ST-LINK probes to detect STM32CubeProgrammer."
            )
            return

        try:
            destination_name = self._resolve_destination_name(
                package
            )

        except ValueError as error:
            QMessageBox.warning(
                self,
                "Invalid Firmware Destination",
                str(error)
            )
            return

        firmware_name = package.get(
            "firmware_name",
            "Unknown"
        )

        version = package.get(
            "manifest", {}
        ).get("version", "Unknown")

        confirmation = QMessageBox.question(
            self,
            "Confirm Read-Only Flash Access",
            "The application is about to connect to the selected "
            "ST-LINK and read existing STM32 Flash pages.\n\n"
            f"Firmware: {firmware_name}\n"
            f"Version: {version}\n"
            f"Destination: {destination_name}\n"
            f"ST-LINK serial: {probe_serial}\n\n"
            "IMPORTANT:\n"
            "1. Confirm that this probe is connected to the intended MCU.\n"
            "2. Reading Flash does not erase or program firmware.\n"
            "3. The programmer may temporarily halt or reset the target.\n"
            "4. No erase or write command will be executed.\n\n"
            "Continue with read-only preparation?",
            QMessageBox.StandardButton.Yes
            | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )

        if confirmation != QMessageBox.StandardButton.Yes:
            self.log(
                "SWD preparation cancelled by user."
            )
            return

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")

        output_directory = (
            Path(__file__).resolve().parent.parent
            / "deployment_packages"
            / f"{firmware_name}_{timestamp}"
        )

        self.swd_result_view.clear()

        self.swd_progress_bar.setRange(0, 100)
        self.swd_progress_bar.setValue(0)

        self.swd_progress_label.setText(
            "Starting read-only SWD preparation..."
        )

        self.log(
            f"Starting SWD preparation for {firmware_name}, "
            f"destination {destination_name}, "
            f"ST-LINK {probe_serial}."
        )

        worker = SWDPreparationWorker(
            firmware_package=package,
            probe_serial=probe_serial,
            destination_name=destination_name,
            programmer_cli=self._programmer_cli,
            output_directory=output_directory,
            device_profile_path=self._selected_device_profile_path,
            memory_policy_path=self._selected_memory_policy_path,
        )

        worker.progress.connect(
            self._on_swd_preparation_progress
        )

        worker.succeeded.connect(
            self._on_swd_preparation_success
        )

        worker.failed.connect(
            self._on_swd_preparation_error
        )

        self._swd_preparation_worker = worker

        self._set_operation_busy(True)

        if not self._start_worker(worker):
            self._swd_preparation_worker = None
            self._set_operation_busy(False)

    def _on_swd_preparation_progress(
        self,
        percentage,
        message,
    ):

        self.swd_progress_bar.setValue(percentage)
        self.swd_progress_label.setText(message)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(percentage)
        self.progress_label.setText(message)

    def _on_swd_preparation_success(self, result):

        self._last_swd_result = result

        self.swd_progress_bar.setValue(100)

        self.swd_progress_label.setText(
            "SWD preparation completed successfully."
        )

        display = {
            "probe_serial": result["probe_serial"],
            "destination": result["destination"],
            "output_directory": result["output_directory"],
            "manifest_path": result["manifest_path"],
            "page_files": result["page_files"],
            "preparation": result["preparation_summary"],
            "deployment": result["deployment_summary"],
            "safety": {
                "hardware_operation_performed": False,
                "erase_write_execution_enabled": False,
            },
        }

        self.swd_result_view.setPlainText(
            json.dumps(
                display,
                indent=4,
                default=str,
            )
        )

        self.log(
            "SWD preparation and artifact export completed successfully."
        )

        self.log(
            f"Deployment package: {result['output_directory']}"
        )

        self.log(
            f"Programming manifest: {result['manifest_path']}"
        )

        self.log(
            "Safety status: no Flash erase or write was executed."
        )

        self._swd_preparation_worker = None
        self._set_operation_busy(False)

        QMessageBox.information(
            self,
            "SWD Preparation Successful",
            "The read-only SWD preparation completed successfully.\n\n"
            f"ST-LINK: {result['probe_serial']}\n"
            f"Destination: {result['destination']}\n"
            f"Flash pages prepared: {len(result['page_files'])}\n\n"
            f"Output:\n{result['output_directory']}\n\n"
            "Erase and write commands are previews only. "
            "No Flash erase or programming was performed."
        )

    def _on_swd_preparation_error(self, message):

        self.swd_progress_label.setText(
            "SWD preparation failed."
        )

        self.swd_result_view.setPlainText(
            f"SWD preparation failed:\n\n{message}"
        )

        self.log(
            f"SWD preparation failed: {message}"
        )

        self._swd_preparation_worker = None
        self._set_operation_busy(False)

        QMessageBox.critical(
            self,
            "SWD Preparation Failed",
            message
        )

    # ------------------------------------------------------
    # Explicit SWD programming
    # ------------------------------------------------------

    def flash_selected_firmware(self):

        if self._operation_busy:
            return

        package = self._get_selected_downloaded_package()
        if package is None:
            QMessageBox.warning(
                self,
                "Firmware Not Downloaded",
                "Select and download or load a firmware package first.",
            )
            return

        if not (
            self._identified_stm32_target
            and self._identified_stm32_target.get("profile_supported")
        ):
            QMessageBox.warning(
                self,
                "Supported Target Required",
                "Identify the MCU and load a unique matching profile and "
                "memory policy before flashing.",
            )
            return

        probe_serial = self.stlink_combo.currentData()
        if not probe_serial:
            QMessageBox.warning(
                self,
                "No ST-LINK Selected",
                "Discover and select the ST-LINK connected to the "
                "intended STM32 first.",
            )
            return

        if not self._programmer_cli:
            QMessageBox.warning(
                self,
                "Programmer Not Available",
                "Refresh ST-LINK probes to detect STM32CubeProgrammer.",
            )
            return

        try:
            destination_name = self._resolve_destination_name(package)
        except ValueError as error:
            QMessageBox.warning(
                self,
                "Invalid Firmware Destination",
                str(error),
            )
            return

        firmware_name = package.get("firmware_name", "Unknown")
        manifest = package.get("manifest", {})
        version = (
            manifest.get("version", "Unknown")
            if isinstance(manifest, dict)
            else "Unknown"
        )
        downloaded = package.get("downloaded_package", {})
        firmware_path = downloaded.get("firmware_path", "Unknown")
        application_note = ""
        if destination_name in SWDFlashService.APPLICATION_SLOTS:
            application_note = (
                "For application slots, both slot headers will be read; "
                "the selected image will be packaged with the bootloader's "
                "required slot ID, CRC32, and next generation number.\n"
            )
        identity_note = ""
        if (
            self._identified_stm32_target.get(
                "profile_identification_level"
            )
            != "device"
        ):
            identity_note = (
                "The MCU ID is a family-level match, not a unique part "
                "number. Verify the physical MCU marking and board before "
                "continuing.\n"
            )

        confirmation = QMessageBox.question(
            self,
            "Confirm Firmware Flash",
            "This operation writes firmware to the MCU over SWD.\n\n"
            f"Firmware: {firmware_name}\n"
            f"Version: {version}\n"
            f"Destination: {destination_name}\n"
            f"File: {firmware_path}\n"
            f"ST-LINK serial: {probe_serial}\n"
            "Expected MCU profile: "
            f"{self._identified_stm32_target.get('profile_part_number')}\n\n"
            f"{identity_note}"
            "The application revalidates the image and checks the MCU "
            "device ID before writing. STM32CubeProgrammer may erase "
            "Flash pages required by the image; no mass-erase command "
            "is issued. The write is verified and the target is reset. "
            "If interrupted, firmware may be left partially programmed.\n"
            f"{application_note}\n"
            "Do you want to continue?",
            QMessageBox.StandardButton.Yes
            | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )

        if confirmation != QMessageBox.StandardButton.Yes:
            self.log("SWD firmware flash cancelled by user.")
            return

        self._last_swd_result = None
        self.swd_result_view.clear()
        self.swd_progress_bar.setRange(0, 100)
        self.swd_progress_bar.setValue(0)
        self.swd_progress_label.setText(
            "Starting MCU identity check and firmware validation..."
        )
        self.log(
            f"Starting SWD flash for {firmware_name}, "
            f"destination {destination_name}, "
            f"ST-LINK {probe_serial}."
        )

        worker = SWDFlashWorker(
            firmware_package=package,
            probe_serial=probe_serial,
            destination_name=destination_name,
            programmer_cli=self._programmer_cli,
            device_profile_path=self._selected_device_profile_path,
            memory_policy_path=self._selected_memory_policy_path,
        )
        worker.progress.connect(self._on_swd_flash_progress)
        worker.succeeded.connect(self._on_swd_flash_success)
        worker.failed.connect(self._on_swd_flash_error)
        self._swd_flash_worker = worker
        self._set_operation_busy(True)

        if not self._start_worker(worker):
            self._swd_flash_worker = None
            self._set_operation_busy(False)

    def _on_swd_flash_progress(self, percentage, message):
        self.swd_progress_bar.setValue(percentage)
        self.swd_progress_label.setText(message)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(percentage)
        self.progress_label.setText(message)

    def _on_swd_flash_success(self, result):
        self.swd_progress_bar.setValue(100)
        self.swd_progress_label.setText(
            "Firmware programmed and verified successfully."
        )
        self.swd_result_view.setPlainText(
            json.dumps(result, indent=4, default=str)
        )
        self.log(
            f"SWD flash succeeded for {result['destination']} "
            f"on {result['device']} (device ID {result['device_id']})."
        )
        self.log(f"Firmware SHA-256: {result['sha256']}")
        if result.get("application_header"):
            header = result["application_header"]
            self.log(
                f"Bootloader header generation {header['generation']}, "
                f"CRC32 0x{header['image_crc32']:08X}."
            )
        self._swd_flash_worker = None
        self._set_operation_busy(False)
        QMessageBox.information(
            self,
            "Firmware Flash Successful",
            f"{result['destination']} firmware was programmed and "
            f"verified on {result['device']}.\n\n"
            f"SHA-256: {result['sha256']}",
        )

    def _on_swd_flash_error(self, message, flash_may_be_incomplete):
        if flash_may_be_incomplete:
            self.swd_progress_label.setText(
                "Flash failed; firmware may be partially programmed."
            )
            self.log(
                "SWD flash failed; target may be partially programmed: "
                f"{message}"
            )
            title = "Flash Failed - Target May Be Incomplete"
            detail = (
                "Do not disconnect target power. Check the connection and "
                "programming log before retrying."
            )
            icon = QMessageBox.Icon.Warning
        else:
            self.swd_progress_label.setText(
                "SWD validation or connection failed; no write completed."
            )
            self.log(f"SWD flash stopped before completion: {message}")
            title = "SWD Flash Cancelled"
            detail = "The firmware write did not complete."
            icon = QMessageBox.Icon.Critical

        self.swd_result_view.setPlainText(
            f"{message}\n\n{detail}"
        )
        self._swd_flash_worker = None
        self._set_operation_busy(False)
        QMessageBox(icon, title, f"{message}\n\n{detail}", parent=self).exec()
