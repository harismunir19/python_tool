
from __future__ import annotations

from dataclasses import dataclass

from models.device_profile import DeviceProfile
from managers.firmware_manager import FirmwareInspection


@dataclass(frozen=True)
class AddressRange:
    """Represent a memory address range using an exclusive end address."""

    start: int
    end_exclusive: int
    name: str = "Memory region"

    def __post_init__(self):
        if not 0 <= self.start < 0x100000000:
            raise ValueError(f"Invalid start address for {self.name}.")

        if not self.start < self.end_exclusive <= 0x100000000:
            raise ValueError(f"Invalid end address for {self.name}.")

    @classmethod
    def from_values(
        cls,
        start: int | str,
        end_exclusive: int | str,
        name: str = "Memory region",
    ) -> AddressRange:
        """Create a range from integers or hexadecimal strings."""

        def parse(value):
            if isinstance(value, bool):
                raise ValueError("Boolean values are not valid addresses.")

            if isinstance(value, int):
                return value

            if isinstance(value, str):
                return int(value, 0)

            raise ValueError("Address must be an integer or string.")

        return cls(
            start=parse(start),
            end_exclusive=parse(end_exclusive),
            name=name,
        )

    def contains(self, start: int, end_exclusive: int) -> bool:
        """Check whether another complete range fits inside this range."""

        return (
            self.start <= start
            and start < end_exclusive
            and end_exclusive <= self.end_exclusive
        )

    def overlaps(self, start: int, end_exclusive: int) -> bool:
        """Check whether two half-open address ranges overlap."""

        return (
            start < self.end_exclusive
            and self.start < end_exclusive
        )


@dataclass(frozen=True)
class ValidationResult:
    """Result of firmware compatibility validation."""

    success: bool
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    checked_segments: int

    def summary(self) -> dict:
        return {
            "success": self.success,
            "checked_segments": self.checked_segments,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


class ValidationService:
    """
    Validate firmware address ranges against an MCU memory profile.

    Allowed ranges and protected ranges are optional policy inputs.
    Without an allowed-range policy, the physical Flash region is used.
    """

    @staticmethod
    def _check_segment_order(segments) -> list[str]:
        """Detect invalid or overlapping firmware segments."""

        errors = []

        ordered = sorted(
            segments,
            key=lambda segment: segment.start_address,
        )

        previous_end = None

        for segment in ordered:
            start = segment.start_address
            end = segment.end_address_exclusive

            if start < 0 or end > 0x100000000 or end <= start:
                errors.append(
                    f"Invalid firmware segment: "
                    f"0x{start:08X} - 0x{end:08X}"
                )
                continue

            if previous_end is not None and start < previous_end:
                errors.append(
                    f"Firmware segments overlap at 0x{start:08X}."
                )

            previous_end = max(previous_end or 0, end)

        return errors

    def validate(
        self,
        inspection: FirmwareInspection,
        device: DeviceProfile,
        allowed_ranges: tuple[AddressRange, ...] | None = None,
        protected_ranges: tuple[AddressRange, ...] = (),
    ) -> ValidationResult:
        """
        Validate all firmware segments.

        allowed_ranges:
            If provided, every firmware segment must fit entirely
            inside one of these ranges.

        protected_ranges:
            Firmware must not overlap any of these ranges.
        """

        errors = []
        warnings = []

        segments = inspection.segments

        if not segments:
            errors.append("Firmware contains no address segments.")

            return ValidationResult(
                success=False,
                errors=tuple(errors),
                warnings=tuple(warnings),
                checked_segments=0,
            )

        errors.extend(self._check_segment_order(segments))

        flash = device.flash

        physical_flash = AddressRange(
            start=flash.base_address,
            end_exclusive=flash.end_address_exclusive,
            name="Physical Flash",
        )

        if allowed_ranges is None:
            effective_allowed_ranges = (physical_flash,)
        else:
            effective_allowed_ranges = tuple(allowed_ranges)

            if not effective_allowed_ranges:
                errors.append(
                    "The allowed firmware memory policy is empty."
                )

            for region in effective_allowed_ranges:
                if not (
                    physical_flash.contains(
                        region.start,
                        region.end_exclusive,
                    )
                ):
                    errors.append(
                        f"Allowed region '{region.name}' extends "
                        "outside physical Flash."
                    )

        for segment in segments:
            start = segment.start_address
            end = segment.end_address_exclusive

            # First check physical MCU Flash boundaries.
            if not physical_flash.contains(start, end):
                errors.append(
                    f"Firmware segment 0x{start:08X}-0x{end:08X} "
                    "is outside physical MCU Flash."
                )
                continue

            # Then check optional firmware-specific allowed regions.
            if not any(
                region.contains(start, end)
                for region in effective_allowed_ranges
            ):
                errors.append(
                    f"Firmware segment 0x{start:08X}-0x{end:08X} "
                    "is outside the permitted firmware regions."
                )

            # Finally check protected memory.
            for protected in protected_ranges:
                if protected.overlaps(start, end):
                    errors.append(
                        f"Firmware segment 0x{start:08X}-0x{end:08X} "
                        f"overlaps protected region '{protected.name}'."
                    )

        if allowed_ranges is None and not protected_ranges:
            warnings.append(
                "Only physical Flash boundaries were checked. "
                "No project-specific memory protection policy "
                "was supplied."
            )

        return ValidationResult(
            success=not errors,
            errors=tuple(errors),
            warnings=tuple(warnings),
            checked_segments=len(segments),
        )
