
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple
import logging

from models.device_profile import DeviceProfile
from services.memory_policy import MemoryPolicy

from services.firmware_validation_service import (
    FirmwareValidationService,
    FirmwareValidationReport,
)

from services.erase_planner import (
    ErasePlanner,
    ErasePlan,
)

from services.flash_read_service import FlashReadService

from services.flash_page_service import (
    FlashPagePreparationService,
    FlashPagePreparationResult,
)

from services.flash_programming_plan import (
    FlashProgrammingPlanService,
    FlashProgrammingPlan,
)

from managers.toolchain_manager import ToolchainManager


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FirmwareUpdatePreparationResult:
    firmware_path: str
    destination: str
    interface: str

    probe_serial: Optional[str] = None

    validation_report: Optional[FirmwareValidationReport] = None
    erase_plan: Optional[ErasePlan] = None
    page_preparation: Optional[FlashPagePreparationResult] = None
    programming_plan: Optional[FlashProgrammingPlan] = None

    programmer_cli: Optional[str] = None

    warnings: Tuple[str, ...] = ()
    errors: Tuple[str, ...] = ()

    failed_stage: Optional[str] = None

    hardware_operation_performed: bool = False
    hardware_execution_enabled: bool = False

    @property
    def success(self) -> bool:
        return (
            self.programming_plan is not None
            and not self.errors
            and not self.failed_stage
            and not self.hardware_operation_performed
            and not self.hardware_execution_enabled
        )

    def summary(self) -> dict:
        return {
            "success": self.success,
            "firmware_path": self.firmware_path,
            "destination": self.destination,
            "interface": self.interface,
            "probe_serial": self.probe_serial,
            "programmer_cli": self.programmer_cli,
            "failed_stage": self.failed_stage,
            "validation": (
                self.validation_report.summary()
                if self.validation_report else None
            ),
            "erase_plan": (
                self.erase_plan.summary()
                if self.erase_plan else None
            ),
            "page_preparation": (
                self.page_preparation.summary()
                if self.page_preparation else None
            ),
            "programming_plan": (
                self.programming_plan.summary()
                if self.programming_plan else None
            ),
            "warnings": list(self.warnings),
            "errors": list(self.errors),
            "hardware_operation_performed": (
                self.hardware_operation_performed
            ),
            "hardware_execution_enabled": (
                self.hardware_execution_enabled
            ),
        }


class FirmwareUpdateService:
    """
    Coordinates the firmware preparation workflow.

    Workflow:
        1. Validate device and memory policy.
        2. Inspect and validate firmware.
        3. Create a dry-run erase plan.
        4. Locate STM32CubeProgrammer.
        5. Read existing Flash pages using the selected ST-LINK.
        6. Prepare complete Flash page images.
        7. Create a dry-run programming plan.

    Hardware access is read-only.

    This service does not execute Flash erase or programming commands.
    """

    def __init__(
        self,
        firmware_validation_service=None,
        erase_planner=None,
        toolchain_manager=None,
        flash_read_service=None,
        flash_page_preparation_service=None,
        flash_programming_plan_service=None,
    ):
        self.firmware_validation_service = (
            firmware_validation_service
            or FirmwareValidationService()
        )

        self.erase_planner = erase_planner or ErasePlanner()

        self.toolchain_manager = (
            toolchain_manager or ToolchainManager()
        )

        self.flash_read_service = (
            flash_read_service or FlashReadService()
        )

        self.flash_page_preparation_service = (
            flash_page_preparation_service
            or FlashPagePreparationService()
        )

        self.flash_programming_plan_service = (
            flash_programming_plan_service
            or FlashProgrammingPlanService()
        )

    @staticmethod
    def _notify(callback, stage, percentage, message):
        """Send progress information to the GUI or caller."""

        if callback is None:
            return

        try:
            callback(stage, percentage, message)
        except Exception:
            logger.exception(
                "Firmware preparation progress callback failed."
            )

    @staticmethod
    def _get_programmer_cli(
        toolchain_manager,
        programmer_cli=None,
    ):
        """Resolve and validate STM32CubeProgrammer CLI."""

        if programmer_cli is not None:
            cli_path = Path(programmer_cli).expanduser()

            if not cli_path.is_file():
                raise FileNotFoundError(
                    f"STM32CubeProgrammer CLI not found: {cli_path}"
                )

            return str(cli_path.resolve())

        report = toolchain_manager.detect_all()

        programmer_info = (
            report.get("tools", {}).get("stm32_programmer", {})
        )

        if not programmer_info.get("available"):
            raise RuntimeError(
                "STM32CubeProgrammer CLI is not available. "
                "Install it or provide its executable path."
            )

        cli_path = programmer_info.get("path")

        if not cli_path:
            raise RuntimeError(
                "Toolchain detection did not return a "
                "STM32CubeProgrammer executable path."
            )

        cli_path = Path(cli_path).expanduser()

        if not cli_path.is_file():
            raise FileNotFoundError(
                f"STM32CubeProgrammer CLI not found: {cli_path}"
            )

        return str(cli_path.resolve())

    @staticmethod
    def _create_result(
        firmware_path,
        destination,
        interface,
        probe_serial=None,
        validation_report=None,
        erase_plan=None,
        page_preparation=None,
        programming_plan=None,
        programmer_cli=None,
        warnings=(),
        errors=(),
        failed_stage=None,
    ):
        return FirmwareUpdatePreparationResult(
            firmware_path=str(firmware_path),
            destination=str(destination),
            interface=str(interface),
            probe_serial=probe_serial,
            validation_report=validation_report,
            erase_plan=erase_plan,
            page_preparation=page_preparation,
            programming_plan=programming_plan,
            programmer_cli=programmer_cli,
            warnings=tuple(warnings),
            errors=tuple(errors),
            failed_stage=failed_stage,
            hardware_operation_performed=False,
            hardware_execution_enabled=False,
        )

    def prepare(
        self,
        firmware_path,
        device: DeviceProfile,
        policy: MemoryPolicy,
        destination_name: str,
        probe_serial: str,
        programmer_cli=None,
        interface="SWD",
        timeout_seconds=30,
        progress_callback=None,
    ) -> FirmwareUpdatePreparationResult:
        """
        Prepare a firmware update without erasing or programming Flash.

        The selected ST-LINK serial number is mandatory.

        Progress callback:
            callback(stage, percentage, message)

        Returns:
            FirmwareUpdatePreparationResult
        """

        original_firmware_path = firmware_path
        destination = destination_name
        normalized_interface = "SWD"

        warnings = []

        validation_report = None
        erase_plan = None
        page_preparation = None
        programming_plan = None
        resolved_programmer_cli = None

        # -------------------------------------------------
        # 1. Validate inputs and memory policy.
        # -------------------------------------------------

        self._notify(
            progress_callback,
            "configuration",
            0,
            "Checking device, memory policy, and selected ST-LINK.",
        )

        try:
            if not isinstance(interface, str):
                raise ValueError(
                    "Interface must be a valid string."
                )

            normalized_interface = interface.strip().upper()

            if normalized_interface != "SWD":
                raise ValueError(
                    "Only SWD interface is supported."
                )

            if not isinstance(probe_serial, str):
                raise ValueError(
                    "A valid ST-LINK probe serial number is required."
                )

            probe_serial = probe_serial.strip()

            if not probe_serial:
                raise ValueError(
                    "A valid ST-LINK probe serial number must be selected."
                )

            if not isinstance(destination_name, str):
                raise ValueError(
                    "Destination name must be a valid string."
                )

            destination_name = destination_name.strip()

            if not destination_name:
                raise ValueError(
                    "A firmware destination must be selected."
                )

            if (
                isinstance(timeout_seconds, bool)
                or not isinstance(timeout_seconds, (int, float))
                or timeout_seconds <= 0
            ):
                raise ValueError(
                    "Timeout must be a positive number of seconds."
                )

            if firmware_path is None:
                raise ValueError(
                    "Firmware file path is required."
                )

            firmware_path = (
                Path(firmware_path)
                .expanduser()
                .resolve()
            )

            if not firmware_path.is_file():
                raise FileNotFoundError(
                    f"Firmware file not found: {firmware_path}"
                )

            if policy is None or device is None:
                raise ValueError(
                    "Both device profile and memory policy are required."
                )

            if (
                policy.target_mcu.strip().upper()
                != device.part_number.strip().upper()
            ):
                raise ValueError(
                    "Selected device and memory policy do not match."
                )

            destination = policy.get_allowed_region(
                destination_name
            )

            if destination is None:
                raise ValueError(
                    f"Destination '{destination_name}' "
                    "is not allowed by the memory policy."
                )

        except Exception as error:
            logger.exception(
                "Firmware preparation configuration failed."
            )

            return self._create_result(
                original_firmware_path,
                destination_name,
                normalized_interface,
                probe_serial=(
                    probe_serial if isinstance(probe_serial, str)
                    and probe_serial else None
                ),
                errors=(str(error),),
                failed_stage="configuration",
            )

        # -------------------------------------------------
        # 2. Inspect and validate firmware.
        # -------------------------------------------------

        self._notify(
            progress_callback,
            "firmware_validation",
            10,
            "Inspecting firmware and validating memory addresses.",
        )

        try:
            validation_report = (
                self.firmware_validation_service.validate_file(
                    firmware_path=firmware_path,
                    device=device,
                    policy=policy,
                    destination_name=destination_name,
                )
            )

            warnings.extend(
                validation_report.validation.warnings
            )

            if not validation_report.success:
                errors = tuple(
                    validation_report.validation.errors
                )

                return self._create_result(
                    firmware_path,
                    destination_name,
                    normalized_interface,
                    probe_serial=probe_serial,
                    validation_report=validation_report,
                    warnings=warnings,
                    errors=errors,
                    failed_stage="firmware_validation",
                )

        except Exception as error:
            logger.exception("Firmware validation failed.")

            return self._create_result(
                firmware_path,
                destination_name,
                normalized_interface,
                probe_serial=probe_serial,
                validation_report=validation_report,
                warnings=warnings,
                errors=(str(error),),
                failed_stage="firmware_validation",
            )

        # -------------------------------------------------
        # 3. Create dry-run erase plan.
        # -------------------------------------------------

        self._notify(
            progress_callback,
            "erase_planning",
            25,
            "Calculating affected Flash pages.",
        )

        try:
            erase_plan = self.erase_planner.create_plan(
                report=validation_report,
                device=device,
                policy=policy,
            )

            warnings.extend(erase_plan.warnings)

        except Exception as error:
            logger.exception("Flash erase planning failed.")

            return self._create_result(
                firmware_path,
                destination_name,
                normalized_interface,
                probe_serial=probe_serial,
                validation_report=validation_report,
                warnings=warnings,
                errors=(str(error),),
                failed_stage="erase_planning",
            )

        # -------------------------------------------------
        # 4. Locate STM32CubeProgrammer.
        # -------------------------------------------------

        self._notify(
            progress_callback,
            "toolchain",
            35,
            "Locating STM32CubeProgrammer.",
        )

        try:
            resolved_programmer_cli = self._get_programmer_cli(
                self.toolchain_manager,
                programmer_cli,
            )

        except Exception as error:
            logger.exception(
                "STM32CubeProgrammer detection failed."
            )

            return self._create_result(
                firmware_path,
                destination_name,
                normalized_interface,
                probe_serial=probe_serial,
                validation_report=validation_report,
                erase_plan=erase_plan,
                warnings=warnings,
                errors=(str(error),),
                failed_stage="toolchain",
            )

        # -------------------------------------------------
        # 5. Read existing Flash pages using selected probe.
        # -------------------------------------------------

        self._notify(
            progress_callback,
            "flash_read",
            50,
            f"Reading Flash through ST-LINK {probe_serial}. "
            "No erase or write operation.",
        )

        try:
            existing_pages = self.flash_read_service.read_pages(
                erase_plan=erase_plan,
                device=device,
                programmer_cli=resolved_programmer_cli,
                probe_serial=probe_serial,
                interface=normalized_interface,
                timeout_seconds=timeout_seconds,
            )

        except Exception as error:
            logger.exception("Existing Flash page read failed.")

            return self._create_result(
                firmware_path,
                destination_name,
                normalized_interface,
                probe_serial=probe_serial,
                validation_report=validation_report,
                erase_plan=erase_plan,
                programmer_cli=resolved_programmer_cli,
                warnings=warnings,
                errors=(str(error),),
                failed_stage="flash_read",
            )

        # -------------------------------------------------
        # 6. Prepare complete Flash page images.
        # -------------------------------------------------

        self._notify(
            progress_callback,
            "page_preparation",
            70,
            "Preparing Flash pages and preserving existing bytes.",
        )

        try:
            page_preparation = (
                self.flash_page_preparation_service.prepare(
                    report=validation_report,
                    erase_plan=erase_plan,
                    device=device,
                    existing_pages=existing_pages,
                )
            )

        except Exception as error:
            logger.exception("Flash page preparation failed.")

            return self._create_result(
                firmware_path,
                destination_name,
                normalized_interface,
                probe_serial=probe_serial,
                validation_report=validation_report,
                erase_plan=erase_plan,
                programmer_cli=resolved_programmer_cli,
                warnings=warnings,
                errors=(str(error),),
                failed_stage="page_preparation",
            )

        # -------------------------------------------------
        # 7. Create validated programming plan.
        # -------------------------------------------------

        self._notify(
            progress_callback,
            "programming_plan",
            90,
            "Validating prepared pages and generating programming plan.",
        )

        try:
            programming_plan = (
                self.flash_programming_plan_service.create_plan(
                    prepared=page_preparation,
                    device=device,
                    destination_range=destination,
                )
            )

        except Exception as error:
            logger.exception(
                "Flash programming plan generation failed."
            )

            return self._create_result(
                firmware_path,
                destination_name,
                normalized_interface,
                probe_serial=probe_serial,
                validation_report=validation_report,
                erase_plan=erase_plan,
                page_preparation=page_preparation,
                programmer_cli=resolved_programmer_cli,
                warnings=warnings,
                errors=(str(error),),
                failed_stage="programming_plan",
            )

        # -------------------------------------------------
        # 8. Preparation completed.
        # -------------------------------------------------

        self._notify(
            progress_callback,
            "completed",
            100,
            "Firmware preparation completed. "
            "No Flash erase or write performed.",
        )

        warnings.append(
            "This result is a preparation plan only. "
            "No Flash erase or programming operation was performed."
        )

        return self._create_result(
            firmware_path,
            destination_name,
            normalized_interface,
            probe_serial=probe_serial,
            validation_report=validation_report,
            erase_plan=erase_plan,
            page_preparation=page_preparation,
            programming_plan=programming_plan,
            programmer_cli=resolved_programmer_cli,
            warnings=warnings,
        )
