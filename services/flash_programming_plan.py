
from dataclasses import dataclass
from hashlib import sha256
from typing import Tuple

from services.validation_service import AddressRange


class FlashProgrammingPlanError(RuntimeError):
    """Raised when a safe programming plan cannot be created."""


@dataclass(frozen=True)
class FlashProgrammingPage:
    page_number: int
    start_address: int
    end_address_exclusive: int
    data: bytes
    sha256: str
    firmware_bytes: int
    preserved_bytes: int

    @property
    def size_bytes(self) -> int:
        return len(self.data)

    def summary(self) -> dict:
        return {
            "page_number": self.page_number,
            "start_address": hex(self.start_address),
            "end_address_exclusive": hex(
                self.end_address_exclusive
            ),
            "size_bytes": self.size_bytes,
            "firmware_bytes": self.firmware_bytes,
            "preserved_bytes": self.preserved_bytes,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class FlashProgrammingPlan:
    firmware_filename: str
    destination: str
    page_size_bytes: int
    pages: Tuple[FlashProgrammingPage, ...]

    erase_strategy: str = "individual_pages_only"
    programming_unit_bytes: int = 2
    mass_erase_allowed: bool = False
    hardware_execution_enabled: bool = False

    @property
    def total_pages(self) -> int:
        return len(self.pages)

    @property
    def total_program_bytes(self) -> int:
        return sum(page.size_bytes for page in self.pages)

    @property
    def total_firmware_bytes(self) -> int:
        return sum(page.firmware_bytes for page in self.pages)

    @property
    def total_preserved_bytes(self) -> int:
        return sum(page.preserved_bytes for page in self.pages)

    def summary(self) -> dict:
        return {
            "firmware": self.firmware_filename,
            "destination": self.destination,
            "page_size_bytes": self.page_size_bytes,
            "programming_unit_bytes": (
                self.programming_unit_bytes
            ),
            "total_pages": self.total_pages,
            "total_program_bytes": self.total_program_bytes,
            "total_firmware_bytes": self.total_firmware_bytes,
            "total_preserved_bytes": self.total_preserved_bytes,
            "erase_strategy": self.erase_strategy,
            "mass_erase_allowed": self.mass_erase_allowed,
            "hardware_execution_enabled": (
                self.hardware_execution_enabled
            ),
            "pages": [
                page.summary() for page in self.pages
            ],
        }


class FlashProgrammingPlanService:

    def create_plan(
        self,
        prepared,
        device,
        destination_range: AddressRange,
    ) -> FlashProgrammingPlan:

        flash = device.flash
        page_size = flash.page_size_bytes
        programming_unit = 2

        if not isinstance(destination_range, AddressRange):
            raise FlashProgrammingPlanError(
                "A valid destination AddressRange is required."
            )

        if prepared.destination != destination_range.name:
            raise FlashProgrammingPlanError(
                "Prepared destination does not match "
                "the supplied destination address range."
            )

        if page_size <= 0:
            raise FlashProgrammingPlanError(
                "Invalid Flash page size."
            )

        if page_size % programming_unit != 0:
            raise FlashProgrammingPlanError(
                "Flash page size is not aligned to the "
                "programming unit."
            )

        if not prepared.pages:
            raise FlashProgrammingPlanError(
                "No prepared Flash pages were supplied."
            )

        if prepared.page_size_bytes != page_size:
            raise FlashProgrammingPlanError(
                "Prepared page size does not match the device."
            )

        if (
            destination_range.start < flash.base_address
            or destination_range.end_exclusive
            > flash.end_address_exclusive
        ):
            raise FlashProgrammingPlanError(
                "Destination exceeds physical Flash boundaries."
            )

        planned_pages = []
        seen_page_numbers = set()

        for page in sorted(
            prepared.pages,
            key=lambda item: item.page_number,
        ):

            number = page.page_number
            start = page.start_address
            end = page.end_address_exclusive
            data = page.data

            if number < 0:
                raise FlashProgrammingPlanError(
                    f"Invalid page number: {number}"
                )

            if number in seen_page_numbers:
                raise FlashProgrammingPlanError(
                    f"Duplicate page number: {number}"
                )

            seen_page_numbers.add(number)

            expected_start = (
                flash.base_address + number * page_size
            )
            expected_end = expected_start + page_size

            if start != expected_start or end != expected_end:
                raise FlashProgrammingPlanError(
                    f"Invalid address range for page {number}."
                )

            if (
                start < destination_range.start
                or end > destination_range.end_exclusive
            ):
                raise FlashProgrammingPlanError(
                    f"Page {number} exceeds the selected destination."
                )

            if len(data) != page_size:
                raise FlashProgrammingPlanError(
                    f"Page {number} must contain exactly "
                    f"{page_size} bytes."
                )

            if start % programming_unit != 0:
                raise FlashProgrammingPlanError(
                    f"Page {number} is not half-word aligned."
                )

            if len(data) % programming_unit != 0:
                raise FlashProgrammingPlanError(
                    f"Page {number} data is not half-word aligned."
                )

            if (
                page.firmware_bytes < 0
                or page.preserved_bytes < 0
                or page.firmware_bytes + page.preserved_bytes
                != page_size
            ):
                raise FlashProgrammingPlanError(
                    f"Invalid byte accounting for page {number}."
                )

            actual_hash = sha256(data).hexdigest()

            if actual_hash != page.sha256:
                raise FlashProgrammingPlanError(
                    f"SHA-256 mismatch for page {number}."
                )

            planned_pages.append(
                FlashProgrammingPage(
                    page_number=number,
                    start_address=start,
                    end_address_exclusive=end,
                    data=data,
                    sha256=actual_hash,
                    firmware_bytes=page.firmware_bytes,
                    preserved_bytes=page.preserved_bytes,
                )
            )

        total_bytes = sum(
            page.size_bytes for page in planned_pages
        )

        if total_bytes != prepared.total_prepared_bytes:
            raise FlashProgrammingPlanError(
                "Prepared byte count is inconsistent."
            )

        return FlashProgrammingPlan(
            firmware_filename=prepared.firmware_filename,
            destination=destination_range.name,
            page_size_bytes=page_size,
            pages=tuple(planned_pages),
        )
