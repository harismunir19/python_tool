
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple
import logging

from services.flash_artifact_service import (
    FlashArtifactService,
    FlashArtifactResult,
)

from services.programmer_command_service import (
    ProgrammerCommandService,
    ProgrammerCommandPlan,
)


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FirmwareDeploymentResult:
    preparation_result: object

    artifact_result: Optional[FlashArtifactResult] = None
    command_plan: Optional[ProgrammerCommandPlan] = None

    warnings: Tuple[str, ...] = ()
    errors: Tuple[str, ...] = ()

    failed_stage: Optional[str] = None

    # This service never executes erase or write commands.
    destructive_hardware_operation_performed: bool = False
    erase_write_execution_enabled: bool = False

    @property
    def success(self) -> bool:
        return (
            self.preparation_result.success
            and self.artifact_result is not None
            and self.command_plan is not None
            and not self.errors
            and self.failed_stage is None
            and not self.destructive_hardware_operation_performed
            and not self.erase_write_execution_enabled
            and not self.command_plan.execution_enabled
        )

    def summary(self) -> dict:
        return {
            "success": self.success,
            "failed_stage": self.failed_stage,
            "preparation": self.preparation_result.summary(),
            "artifacts": (
                self.artifact_result.summary()
                if self.artifact_result else None
            ),
            "programmer_commands": (
                self.command_plan.summary()
                if self.command_plan else None
            ),
            "warnings": list(self.warnings),
            "errors": list(self.errors),
            "destructive_hardware_operation_performed": (
                self.destructive_hardware_operation_performed
            ),
            "erase_write_execution_enabled": (
                self.erase_write_execution_enabled
            ),
        }


class FirmwareDeploymentService:
    """
    Creates a deployment package from a prepared firmware update.

    Responsibilities:
        1. Export validated Flash page binaries.
        2. Generate a programming manifest.
        3. Validate exported artifacts.
        4. Generate STM32CubeProgrammer command previews.

    This service performs file operations only.

    It never executes erase or write commands.
    """

    def __init__(
        self,
        artifact_service=None,
        programmer_command_service=None,
    ):
        self.artifact_service = (
            artifact_service or FlashArtifactService()
        )

        self.programmer_command_service = (
            programmer_command_service
            or ProgrammerCommandService()
        )

    def export_and_preview(
        self,
        preparation_result,
        output_directory,
    ) -> FirmwareDeploymentResult:
        """
        Export artifacts and generate command previews.

        Args:
            preparation_result:
                Successful FirmwareUpdatePreparationResult.

            output_directory:
                New directory where deployment artifacts will be saved.

        Returns:
            FirmwareDeploymentResult
        """

        warnings = list(
            preparation_result.warnings
        )

        artifact_result = None
        command_plan = None

        # -------------------------------------------------
        # 1. Verify preparation result.
        # -------------------------------------------------

        if not preparation_result.success:

            return FirmwareDeploymentResult(
                preparation_result=preparation_result,
                warnings=tuple(warnings),
                errors=(
                    "Cannot export deployment artifacts because "
                    "firmware preparation was not successful.",
                ),
                failed_stage="preparation_check",
            )

        if preparation_result.programming_plan is None:

            return FirmwareDeploymentResult(
                preparation_result=preparation_result,
                warnings=tuple(warnings),
                errors=(
                    "Preparation result does not contain "
                    "a programming plan.",
                ),
                failed_stage="preparation_check",
            )

        if preparation_result.hardware_execution_enabled:

            return FirmwareDeploymentResult(
                preparation_result=preparation_result,
                warnings=tuple(warnings),
                errors=(
                    "Hardware execution must remain disabled "
                    "during artifact export.",
                ),
                failed_stage="safety_check",
            )

        if not preparation_result.programmer_cli:

            return FirmwareDeploymentResult(
                preparation_result=preparation_result,
                warnings=tuple(warnings),
                errors=(
                    "STM32CubeProgrammer CLI path is missing.",
                ),
                failed_stage="toolchain_check",
            )

        # -------------------------------------------------
        # 2. Export programming artifacts.
        # -------------------------------------------------

        try:

            artifact_result = self.artifact_service.export(
                programming_plan=(
                    preparation_result.programming_plan
                ),
                output_directory=output_directory,
            )

        except Exception as error:

            logger.exception(
                "Firmware deployment artifact export failed."
            )

            return FirmwareDeploymentResult(
                preparation_result=preparation_result,
                warnings=tuple(warnings),
                errors=(str(error),),
                failed_stage="artifact_export",
            )

        # -------------------------------------------------
        # 3. Generate programmer command previews.
        # -------------------------------------------------

        try:

            command_plan = (
                self.programmer_command_service.build_preview(
                    programming_plan=(
                        preparation_result.programming_plan
                    ),
                    artifact_result=artifact_result,
                    programmer_cli=(
                        preparation_result.programmer_cli
                    ),
                    interface=preparation_result.interface,
                )
            )

            warnings.extend(command_plan.warnings)

        except Exception as error:

            logger.exception(
                "Programmer command preview generation failed."
            )

            return FirmwareDeploymentResult(
                preparation_result=preparation_result,
                artifact_result=artifact_result,
                warnings=tuple(warnings),
                errors=(str(error),),
                failed_stage="command_preview",
            )

        # -------------------------------------------------
        # 4. Final safety verification.
        # -------------------------------------------------

        if command_plan.execution_enabled:

            return FirmwareDeploymentResult(
                preparation_result=preparation_result,
                artifact_result=artifact_result,
                command_plan=command_plan,
                warnings=tuple(warnings),
                errors=(
                    "Unexpected command execution permission detected.",
                ),
                failed_stage="safety_check",
            )

        if command_plan.sector_mapping_verified:

            warnings.append(
                "The command plan reports verified sector mapping. "
                "This application has not independently verified "
                "the target's erase-sector mapping."
            )

        warnings.append(
            "Deployment package created successfully. "
            "Erase and write commands are previews only."
        )

        return FirmwareDeploymentResult(
            preparation_result=preparation_result,
            artifact_result=artifact_result,
            command_plan=command_plan,
            warnings=tuple(warnings),
            errors=(),
            failed_stage=None,
            destructive_hardware_operation_performed=False,
            erase_write_execution_enabled=False,
        )
