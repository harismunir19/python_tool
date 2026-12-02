
from __future__ import annotations

import hashlib

from dataclasses import dataclass

from models.device_profile import DeviceProfile
from services.erase_planner import ErasePlan
from services.firmware_validation_service import FirmwareValidationReport


@dataclass(frozen=True)
class FlashPageImage:
    """Complete contents of one prepared Flash page."""

    page_number: int
    start_address: int
    end_address_exclusive: int
    data: bytes
    firmware_bytes: int
    preserved_bytes: int

    @property
    def size_bytes(self) -> int:
        return len(self.data)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    def summary(self) -> dict:
        return {
            "page_number": self.page_number,
            "start_address": f"0x{self.start_address:08X}",
            "end_address_exclusive": (
                f"0x{self.end_address_exclusive:08X}"
            ),
            "size_bytes": self.size_bytes,
            "firmware_bytes": self.firmware_bytes,
            "preserved_bytes": self.preserved_bytes,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class FlashPagePreparationResult:
    """Result of preparing complete Flash page images."""

    firmware_filename: str
    destination: str
    page_size_bytes: int
    pages: tuple[FlashPageImage, ...]

    @property
    def total_pages(self) -> int:
        return len(self.pages)

    @property
    def total_firmware_bytes(self) -> int:
        return sum(page.firmware_bytes for page in self.pages)

    @property
    def total_preserved_bytes(self) -> int:
        return sum(page.preserved_bytes for page in self.pages)

    @property
    def total_prepared_bytes(self) -> int:
        return sum(page.size_bytes for page in self.pages)

    def summary(self) -> dict:
        return {
            "firmware": self.firmware_filename,
            "destination": self.destination,
            "page_size_bytes": self.page_size_bytes,
            "total_pages": self.total_pages,
            "total_firmware_bytes": self.total_firmware_bytes,
            "total_preserved_bytes": self.total_preserved_bytes,
            "total_prepared_bytes": self.total_prepared_bytes,
            "pages": [
                page.summary() for page in self.pages
            ],
            "hardware_operation_performed": False,
        }


class FlashPagePreparationService:
    """
    Prepare complete Flash page images.

    Existing page contents are supplied by the caller.

    Firmware bytes overwrite the corresponding existing bytes.
    All other bytes are preserved.

    This service does not communicate with hardware.
    It does not erase or program Flash.
    """

    def prepare(
        self,
        report: FirmwareValidationReport,
        erase_plan: ErasePlan,
        device: DeviceProfile,
        existing_pages: dict[int, bytes],
    ) -> FlashPagePreparationResult:

        # -------------------------------------------------
        # 1. Validate the firmware report.
        # -------------------------------------------------

        if not report.success:
            raise ValueError(
                "Cannot prepare pages for invalid firmware."
            )

        inspection = report.inspection

        if not inspection.segments:
            raise ValueError(
                "Firmware inspection contains no data segments."
            )

        if erase_plan.firmware_filename != inspection.image.filename:
            raise ValueError(
                "Erase plan belongs to a different firmware file."
            )

        if erase_plan.destination != report.destination.name:
            raise ValueError(
                "Erase plan and validation destination do not match."
            )

        # -------------------------------------------------
        # 2. Validate the device Flash configuration.
        # -------------------------------------------------

        flash = device.flash

        flash_base = flash.base_address
        flash_end = flash.end_address_exclusive
        page_size = flash.page_size_bytes

        if page_size <= 0:
            raise ValueError("Invalid Flash page size.")

        if erase_plan.page_size_bytes != page_size:
            raise ValueError(
                "Erase plan page size does not match the device profile."
            )

        destination = report.destination

        if (
            destination.start < flash_base
            or destination.end_exclusive > flash_end
            or destination.start >= destination.end_exclusive
        ):
            raise ValueError(
                "Destination region is outside physical Flash."
            )

        # -------------------------------------------------
        # 3. Validate the supplied existing page contents.
        # -------------------------------------------------

        if not existing_pages:
            raise ValueError(
                "Existing Flash page contents are required."
            )

        planned_pages = {
            page.page_number: page
            for page in erase_plan.pages
        }

        if len(planned_pages) != len(erase_plan.pages):
            raise ValueError(
                "Erase plan contains duplicate page numbers."
            )

        if set(existing_pages) != set(planned_pages):
            raise ValueError(
                "Existing page data must match the erase plan exactly."
            )

        prepared_data: dict[int, bytearray] = {}

        for page_number, page in planned_pages.items():

            expected_start = (
                flash_base + page_number * page_size
            )

            expected_end = expected_start + page_size

            if (
                page.start_address != expected_start
                or page.end_address_exclusive != expected_end
            ):
                raise ValueError(
                    f"Invalid address range for Flash page {page_number}."
                )

            if (
                page.start_address < destination.start
                or page.end_address_exclusive > destination.end_exclusive
            ):
                raise ValueError(
                    f"Flash page {page_number} is outside "
                    "the permitted destination."
                )

            if (
                page.start_address < flash_base
                or page.end_address_exclusive > flash_end
            ):
                raise ValueError(
                    f"Flash page {page_number} is outside physical Flash."
                )

            original_data = existing_pages[page_number]

            if not isinstance(original_data, (bytes, bytearray)):
                raise TypeError(
                    f"Page {page_number} data must be bytes or bytearray."
                )

            if len(original_data) != page_size:
                raise ValueError(
                    f"Page {page_number} must contain exactly "
                    f"{page_size} bytes."
                )

            prepared_data[page_number] = bytearray(original_data)

        # -------------------------------------------------
        # 4. Overlay firmware bytes onto existing pages.
        # -------------------------------------------------

        firmware_byte_counts = {
            page_number: 0
            for page_number in planned_pages
        }

        total_overlay_bytes = 0

        for segment in inspection.segments:

            if not segment.data:
                raise ValueError(
                    "Firmware contains an empty data segment."
                )

            segment_start = segment.start_address
            segment_end = segment.end_address_exclusive

            if (
                segment_start < destination.start
                or segment_end > destination.end_exclusive
            ):
                raise ValueError(
                    "Firmware segment is outside the destination region."
                )

            source_offset = 0

            for page_number, page in planned_pages.items():

                overlap_start = max(
                    segment_start,
                    page.start_address,
                )

                overlap_end = min(
                    segment_end,
                    page.end_address_exclusive,
                )

                if overlap_start >= overlap_end:
                    continue

                length = overlap_end - overlap_start

                destination_offset = (
                    overlap_start - page.start_address
                )

                prepared_data[page_number][
                    destination_offset:destination_offset + length
                ] = segment.data[
                    source_offset:source_offset + length
                ]

                source_offset += length

                firmware_byte_counts[page_number] += length
                total_overlay_bytes += length

        # Every firmware byte must have been included.
        if total_overlay_bytes != inspection.total_data_bytes:
            raise ValueError(
                "Not all firmware bytes were covered by the erase plan."
            )

        # -------------------------------------------------
        # 5. Build immutable page images.
        # -------------------------------------------------

        page_images = []

        for page_number in sorted(planned_pages):

            page = planned_pages[page_number]

            firmware_bytes = firmware_byte_counts[page_number]

            preserved_bytes = page_size - firmware_bytes

            page_images.append(
                FlashPageImage(
                    page_number=page_number,
                    start_address=page.start_address,
                    end_address_exclusive=page.end_address_exclusive,
                    data=bytes(prepared_data[page_number]),
                    firmware_bytes=firmware_bytes,
                    preserved_bytes=preserved_bytes,
                )
            )

        result = FlashPagePreparationResult(
            firmware_filename=inspection.image.filename,
            destination=destination.name,
            page_size_bytes=page_size,
            pages=tuple(page_images),
        )

        # -------------------------------------------------
        # 6. Final consistency checks.
        # -------------------------------------------------

        if result.total_prepared_bytes != (
            result.total_pages * page_size
        ):
            raise RuntimeError(
                "Prepared page size verification failed."
            )

        if (
            result.total_firmware_bytes
            != inspection.total_data_bytes
        ):
            raise RuntimeError(
                "Prepared firmware byte count verification failed."
            )

        if (
            result.total_firmware_bytes
            + result.total_preserved_bytes
            != result.total_prepared_bytes
        ):
            raise RuntimeError(
                "Prepared page preservation verification failed."
            )

        return result
