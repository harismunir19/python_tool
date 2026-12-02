
from dataclasses import dataclass
from pathlib import Path

from models.device_profile import DeviceProfile
from managers.firmware_manager import FirmwareManager
from services.memory_policy import MemoryPolicy
from services.validation_service import (
    ValidationService,
    ValidationResult,
    AddressRange,
)


@dataclass(frozen=True)
class FirmwareValidationReport:
    inspection: object
    validation: ValidationResult
    destination: AddressRange

    @property
    def success(self) -> bool:
        return self.validation.success

    def summary(self) -> dict:
        return {
            "success": self.success,
            "firmware": self.inspection.image.filename,
            "firmware_format": (
                self.inspection.image.firmware_format.value
            ),
            "destination": self.destination.name,
            "segments": self.validation.checked_segments,
            "errors": list(self.validation.errors),
            "warnings": list(self.validation.warnings),
        }


class FirmwareValidationService:

    def __init__(
        self,
        firmware_manager=None,
        validation_service=None,
    ):
        self.firmware_manager = (
            firmware_manager or FirmwareManager()
        )

        self.validation_service = (
            validation_service or ValidationService()
        )

    def validate_file(
        self,
        firmware_path,
        device: DeviceProfile,
        policy: MemoryPolicy,
        destination_name: str,
        load_address=None,
        additional_allowed_ranges=(),
    ) -> FirmwareValidationReport:

        if not getattr(device, "part_number", None):
            raise ValueError(
                "The selected device has no valid MCU part number."
            )

        if not getattr(policy, "target_mcu", None):
            raise ValueError(
                "The memory policy has no target MCU."
            )

        # Check that the selected device and memory policy match.
        if (
            policy.target_mcu.strip().upper()
            != device.part_number.strip().upper()
        ):
            raise ValueError(
                "Memory policy and selected device do not match."
            )

        # Resolve the permitted destination region.
        destination = policy.get_allowed_region(destination_name)

        if destination is None:
            raise ValueError(
                f"Destination '{destination_name}' "
                "is not defined in the memory policy."
            )

        # BIN files do not contain their own load address.
        # Their address must come from the selected destination.
        firmware_path = Path(firmware_path)

        if firmware_path.suffix.lower() == ".bin":

            if load_address is None:
                load_address = destination.start

            if load_address != destination.start:
                raise ValueError(
                    "BIN load address must match the selected "
                    "MemoryPolicy destination start address."
                )

        # Inspect firmware and extract its memory segments.
        inspection = self.firmware_manager.inspect(
            firmware_path,
            load_address=load_address,
        )

        if not inspection.segments:
            raise ValueError(
                "Firmware inspection contains no data segments."
            )

        # Protect all other allowed and reserved regions.
        allowed_region_names = {
            destination.name,
            *(region.name for region in additional_allowed_ranges),
        }
        protected_regions = tuple(
            region
            for region in (
                policy.allowed_regions + policy.reserved_regions
            )
            if region.name not in allowed_region_names
        )

        # Validate firmware against physical Flash and platform policy.
        result = self.validation_service.validate(
            inspection=inspection,
            device=device,
            allowed_ranges=(
                destination,
                *additional_allowed_ranges,
            ),
            protected_ranges=protected_regions,
        )

        return FirmwareValidationReport(
            inspection=inspection,
            validation=result,
            destination=destination,
        )
