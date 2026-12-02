
from dataclasses import dataclass

from models.device_profile import DeviceProfile
from services.memory_policy import MemoryPolicy
from services.validation_service import AddressRange
from services.firmware_validation_service import FirmwareValidationReport


@dataclass(frozen=True)
class ErasePage:
    page_number: int
    start_address: int
    end_address_exclusive: int
    destination: str

    @property
    def size_bytes(self) -> int:
        return self.end_address_exclusive - self.start_address

    def summary(self) -> dict:
        return {
            "page_number": self.page_number,
            "start_address": f"0x{self.start_address:08X}",
            "end_address_exclusive": (
                f"0x{self.end_address_exclusive:08X}"
            ),
            "size_bytes": self.size_bytes,
            "destination": self.destination,
        }


@dataclass(frozen=True)
class ErasePlan:
    firmware_filename: str
    destination: str
    page_size_bytes: int
    pages: tuple[ErasePage, ...]
    warnings: tuple[str, ...]

    @property
    def total_erase_bytes(self) -> int:
        return sum(page.size_bytes for page in self.pages)

    @property
    def page_count(self) -> int:
        return len(self.pages)

    def summary(self) -> dict:
        return {
            "firmware": self.firmware_filename,
            "destination": self.destination,
            "page_size_bytes": self.page_size_bytes,
            "page_count": self.page_count,
            "total_erase_bytes": self.total_erase_bytes,
            "pages": [
                page.summary() for page in self.pages
            ],
            "warnings": list(self.warnings),
            "hardware_operation_performed": False,
        }


class ErasePlanner:
    """
    Creates a dry-run Flash erase plan.

    This class calculates which Flash pages would need erasing.
    It does not connect to hardware or erase/program Flash.
    """

    def create_plan(
        self,
        report: FirmwareValidationReport,
        device: DeviceProfile,
        policy: MemoryPolicy,
    ) -> ErasePlan:

        # Never create an erase plan for invalid firmware.
        if not report.success:
            raise ValueError(
                "Cannot create an erase plan for invalid firmware."
            )

        # Confirm that the selected device and policy match.
        if policy.target_mcu.upper() != device.part_number.upper():
            raise ValueError(
                "Memory policy and selected device do not match."
            )

        flash = device.flash
        flash_base = flash.base_address
        flash_end = flash.end_address_exclusive
        page_size = flash.page_size_bytes

        if page_size <= 0:
            raise ValueError("Invalid Flash page size.")

        destination = policy.get_allowed_region(
            report.destination.name
        )

        if (
            destination.start != report.destination.start
            or destination.end_exclusive
            != report.destination.end_exclusive
        ):
            raise ValueError(
                "Validation destination does not match the memory policy."
            )

        inspection = report.inspection

        if not inspection.segments:
            raise ValueError("Firmware contains no data segments.")

        # Calculate every Flash page touched by firmware.
        page_numbers = set()

        for segment in inspection.segments:

            if (
                segment.start_address < flash_base
                or segment.end_address_exclusive > flash_end
                or segment.end_address_exclusive
                <= segment.start_address
            ):
                raise ValueError(
                    "Firmware segment has an invalid Flash address range."
                )

            first_page = (
                segment.start_address - flash_base
            ) // page_size

            last_page = (
                segment.end_address_exclusive - 1 - flash_base
            ) // page_size

            for page_number in range(
                first_page,
                last_page + 1,
            ):
                page_numbers.add(page_number)

        # Other allowed regions and all reserved regions are protected.
        protected_regions = (
            policy.allowed_regions + policy.reserved_regions
        )

        protected_regions = tuple(
            region
            for region in protected_regions
            if region.name != destination.name
        )

        pages = []

        for page_number in sorted(page_numbers):

            page_start = (
                flash_base + page_number * page_size
            )

            page_end = page_start + page_size

            # Check the complete page, not just firmware data.
            if (
                page_start < destination.start
                or page_end > destination.end_exclusive
            ):
                raise ValueError(
                    f"Flash page {page_number} "
                    "extends outside the permitted destination region."
                )

            if (
                page_start < flash_base
                or page_end > flash_end
            ):
                raise ValueError(
                    f"Flash page {page_number} "
                    "extends outside physical Flash memory."
                )

            for protected in protected_regions:

                if (
                    page_start < protected.end_exclusive
                    and page_end > protected.start
                ):
                    raise ValueError(
                        f"Flash page {page_number} overlaps "
                        f"protected region '{protected.name}'."
                    )

            pages.append(
                ErasePage(
                    page_number=page_number,
                    start_address=page_start,
                    end_address_exclusive=page_end,
                    destination=destination.name,
                )
            )

        # Detect bytes that would be lost by erasing a whole page
        # but are not represented in the firmware image.
        warnings = []

        segments = sorted(
            inspection.segments,
            key=lambda segment: segment.start_address,
        )

        for page in pages:

            cursor = page.start_address

            for segment in segments:

                overlap_start = max(
                    page.start_address,
                    segment.start_address,
                )

                overlap_end = min(
                    page.end_address_exclusive,
                    segment.end_address_exclusive,
                )

                if overlap_start >= overlap_end:
                    continue

                if overlap_start > cursor:
                    break

                cursor = max(cursor, overlap_end)

            if cursor < page.end_address_exclusive:
                warnings.append(
                    f"Page {page.page_number} "
                    f"(0x{page.start_address:08X}-"
                    f"0x{page.end_address_exclusive:08X}) "
                    "contains bytes not supplied by the firmware. "
                    "Erasing this page would remove those existing bytes."
                )

        return ErasePlan(
            firmware_filename=inspection.image.filename,
            destination=destination.name,
            page_size_bytes=page_size,
            pages=tuple(pages),
            warnings=tuple(warnings),
        )
