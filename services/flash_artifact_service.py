
import json
import shutil
import tempfile

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path


class FlashArtifactError(RuntimeError):
    """Raised when Flash programming artifacts cannot be exported."""


@dataclass(frozen=True)
class FlashArtifactResult:
    output_directory: Path
    manifest_path: Path
    page_files: tuple
    total_pages: int
    total_bytes: int

    def summary(self) -> dict:
        return {
            "output_directory": str(self.output_directory),
            "manifest_path": str(self.manifest_path),
            "total_pages": self.total_pages,
            "total_bytes": self.total_bytes,
            "page_files": [
                str(path) for path in self.page_files
            ],
        }


class FlashArtifactService:
    """
    Exports a validated programming plan into individual binary
    Flash-page files and a JSON manifest.

    This service performs file operations only.
    It does not connect to or modify hardware.
    """

    def export(
        self,
        programming_plan,
        output_directory,
    ) -> FlashArtifactResult:

        output_directory = Path(output_directory).resolve()

        if output_directory.exists():
            raise FlashArtifactError(
                "Output directory already exists. "
                "Choose a new directory to avoid overwriting "
                f"existing artifacts: {output_directory}"
            )

        if not programming_plan.pages:
            raise FlashArtifactError(
                "Programming plan contains no pages."
            )

        if programming_plan.page_size_bytes <= 0:
            raise FlashArtifactError(
                "Invalid programming-plan page size."
            )

        if programming_plan.hardware_execution_enabled:
            raise FlashArtifactError(
                "Artifact export requires a dry-run programming plan."
            )

        if programming_plan.mass_erase_allowed:
            raise FlashArtifactError(
                "Unexpected mass-erase permission in programming plan."
            )

        pages = sorted(
            programming_plan.pages,
            key=lambda page: page.page_number,
        )

        seen_page_numbers = set()
        page_manifest = []
        page_filenames = []
        total_bytes = 0

        # Validate every page before creating any output files.
        for page in pages:

            if page.page_number < 0:
                raise FlashArtifactError(
                    f"Invalid page number: {page.page_number}"
                )

            if page.page_number in seen_page_numbers:
                raise FlashArtifactError(
                    f"Duplicate page number: {page.page_number}"
                )

            seen_page_numbers.add(page.page_number)

            if len(page.data) != programming_plan.page_size_bytes:
                raise FlashArtifactError(
                    f"Page {page.page_number} has an invalid size."
                )

            expected_end = (
                page.start_address + programming_plan.page_size_bytes
            )

            if page.end_address_exclusive != expected_end:
                raise FlashArtifactError(
                    f"Page {page.page_number} has an invalid "
                    "address range."
                )

            if (
                page.firmware_bytes < 0
                or page.preserved_bytes < 0
                or page.firmware_bytes + page.preserved_bytes
                != programming_plan.page_size_bytes
            ):
                raise FlashArtifactError(
                    f"Page {page.page_number} has invalid "
                    "firmware/preserved byte accounting."
                )

            if not isinstance(page.data, bytes):
                raise FlashArtifactError(
                    f"Page {page.page_number} data must be bytes."
                )

            actual_hash = sha256(page.data).hexdigest()

            if actual_hash != page.sha256:
                raise FlashArtifactError(
                    f"Page {page.page_number} SHA-256 mismatch."
                )

            filename = f"page_{page.page_number:03d}.bin"

            page_filenames.append(filename)

            page_manifest.append({
                "page_number": page.page_number,
                "filename": filename,
                "start_address": f"0x{page.start_address:08X}",
                "end_address_exclusive": (
                    f"0x{page.end_address_exclusive:08X}"
                ),
                "size_bytes": len(page.data),
                "firmware_bytes": page.firmware_bytes,
                "preserved_bytes": page.preserved_bytes,
                "sha256": actual_hash,
            })

            total_bytes += len(page.data)

        if total_bytes != programming_plan.total_program_bytes:
            raise FlashArtifactError(
                "Programming-plan total byte count is inconsistent."
            )

        output_directory.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        # Create files in a temporary sibling directory.
        # Rename it only after all files have been written successfully.
        temporary_directory = Path(
            tempfile.mkdtemp(
                prefix=f".{output_directory.name}_tmp_",
                dir=str(output_directory.parent),
            )
        )

        try:
            for page, filename in zip(pages, page_filenames):

                page_path = temporary_directory / filename

                with page_path.open("xb") as file:
                    file.write(page.data)
                    file.flush()

                written_hash = sha256(
                    page_path.read_bytes()
                ).hexdigest()

                if written_hash != page.sha256:
                    raise FlashArtifactError(
                        f"Export verification failed for {filename}."
                    )

            manifest = {
                "schema_version": 1,
                "artifact_type": "stm32_flash_programming_plan",
                "created_at_utc": (
                    datetime.now(timezone.utc).isoformat()
                ),
                "firmware": programming_plan.firmware_filename,
                "destination": programming_plan.destination,
                "page_size_bytes": (
                    programming_plan.page_size_bytes
                ),
                "programming_unit_bytes": (
                    programming_plan.programming_unit_bytes
                ),
                "total_pages": len(pages),
                "total_program_bytes": total_bytes,
                "total_firmware_bytes": (
                    programming_plan.total_firmware_bytes
                ),
                "total_preserved_bytes": (
                    programming_plan.total_preserved_bytes
                ),
                "erase_strategy": programming_plan.erase_strategy,
                "mass_erase_allowed": (
                    programming_plan.mass_erase_allowed
                ),
                "hardware_execution_enabled": (
                    programming_plan.hardware_execution_enabled
                ),
                "hardware_operation_performed": False,
                "pages": page_manifest,
            }

            temporary_manifest = (
                temporary_directory / "programming_manifest.json"
            )

            with temporary_manifest.open(
                "x",
                encoding="utf-8",
            ) as file:
                json.dump(
                    manifest,
                    file,
                    indent=4,
                )
                file.write("\n")

            # Do not overwrite an existing artifact directory.
            if output_directory.exists():
                raise FlashArtifactError(
                    "Output directory appeared during export. "
                    "No existing files were overwritten."
                )

            temporary_directory.rename(output_directory)

        except Exception:
            if temporary_directory.exists():
                shutil.rmtree(
                    temporary_directory,
                    ignore_errors=True,
                )
            raise

        final_page_files = tuple(
            output_directory / filename
            for filename in page_filenames
        )

        return FlashArtifactResult(
            output_directory=output_directory,
            manifest_path=(
                output_directory / "programming_manifest.json"
            ),
            page_files=final_page_files,
            total_pages=len(pages),
            total_bytes=total_bytes,
        )
