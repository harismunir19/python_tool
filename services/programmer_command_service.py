
import json
import subprocess

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Optional, Tuple


class ProgrammerCommandError(RuntimeError):
    """Raised when programmer commands cannot be generated safely."""


@dataclass(frozen=True)
class ProgrammerCommand:
    description: str
    arguments: Tuple[str, ...]
    destructive: bool

    @property
    def display_command(self) -> str:
        return subprocess.list2cmdline(list(self.arguments))

    def summary(self) -> dict:
        return {
            "description": self.description,
            "command": self.display_command,
            "destructive": self.destructive,
        }


@dataclass(frozen=True)
class ProgrammerCommandPlan:
    programmer_cli: str
    interface: str
    erase_command: Optional[ProgrammerCommand]
    write_commands: Tuple[ProgrammerCommand, ...]
    warnings: Tuple[str, ...]
    execution_enabled: bool = False
    sector_mapping_verified: bool = False

    @property
    def total_write_commands(self) -> int:
        return len(self.write_commands)

    def summary(self) -> dict:
        return {
            "programmer_cli": self.programmer_cli,
            "interface": self.interface,
            "erase_command": (
                self.erase_command.summary()
                if self.erase_command else None
            ),
            "write_command_count": self.total_write_commands,
            "write_commands": [
                command.summary()
                for command in self.write_commands
            ],
            "warnings": list(self.warnings),
            "sector_mapping_verified": self.sector_mapping_verified,
            "execution_enabled": self.execution_enabled,
            "hardware_operation_performed": False,
        }


class ProgrammerCommandService:
    """
    Generates STM32CubeProgrammer command previews.

    This service never executes commands.

    The erase-sector mapping is a candidate mapping until it has
    been confirmed against the connected target's reported memory
    layout.
    """

    def build_preview(
        self,
        programming_plan,
        artifact_result,
        programmer_cli,
        interface="SWD",
    ) -> ProgrammerCommandPlan:

        cli_path = Path(programmer_cli)

        if not cli_path.is_file():
            raise ProgrammerCommandError(
                f"Programmer CLI does not exist: {cli_path}"
            )

        if not artifact_result.manifest_path.is_file():
            raise ProgrammerCommandError(
                "Programming manifest does not exist."
            )

        if not programming_plan.pages:
            raise ProgrammerCommandError(
                "Programming plan contains no pages."
            )

        if programming_plan.mass_erase_allowed:
            raise ProgrammerCommandError(
                "Mass erase must not be allowed."
            )

        if programming_plan.hardware_execution_enabled:
            raise ProgrammerCommandError(
                "Only dry-run programming plans are accepted."
            )

        interface = interface.upper()

        if interface != "SWD":
            raise ProgrammerCommandError(
                "This initial backend supports SWD only."
            )

        manifest = json.loads(
            artifact_result.manifest_path.read_text(
                encoding="utf-8"
            )
        )

        if manifest.get("hardware_operation_performed") is not False:
            raise ProgrammerCommandError(
                "Manifest does not confirm a dry-run export."
            )

        if manifest.get("hardware_execution_enabled") is not False:
            raise ProgrammerCommandError(
                "Manifest indicates hardware execution is enabled."
            )

        if manifest.get("total_pages") != len(programming_plan.pages):
            raise ProgrammerCommandError(
                "Manifest page count does not match programming plan."
            )

        if (
            manifest.get("total_program_bytes")
            != programming_plan.total_program_bytes
        ):
            raise ProgrammerCommandError(
                "Manifest byte count does not match programming plan."
            )

        manifest_pages = {
            item["page_number"]: item
            for item in manifest.get("pages", [])
        }

        if len(manifest_pages) != len(programming_plan.pages):
            raise ProgrammerCommandError(
                "Manifest contains missing or duplicate page entries."
            )

        page_files = {
            path.name: path
            for path in artifact_result.page_files
        }

        if len(page_files) != len(artifact_result.page_files):
            raise ProgrammerCommandError(
                "Duplicate artifact filenames detected."
            )

        warnings = []

        # Candidate erase mapping:
        # STM32F1 medium-density Flash page numbers start at zero.
        # CLI sector-code mapping must still be checked on the target.
        candidate_sector_codes = []

        for page in sorted(
            programming_plan.pages,
            key=lambda item: item.page_number,
        ):

            manifest_page = manifest_pages.get(page.page_number)

            if manifest_page is None:
                raise ProgrammerCommandError(
                    f"Page {page.page_number} is missing from manifest."
                )

            filename = manifest_page.get("filename")

            if filename not in page_files:
                raise ProgrammerCommandError(
                    f"Artifact file missing for page {page.page_number}."
                )

            page_path = page_files[filename]

            if not page_path.is_file():
                raise ProgrammerCommandError(
                    f"Artifact file does not exist: {page_path}"
                )

            data = page_path.read_bytes()

            if len(data) != programming_plan.page_size_bytes:
                raise ProgrammerCommandError(
                    f"Incorrect binary size for page {page.page_number}."
                )

            actual_hash = sha256(data).hexdigest()

            if actual_hash != page.sha256:
                raise ProgrammerCommandError(
                    f"Binary SHA-256 mismatch for page {page.page_number}."
                )

            if manifest_page.get("sha256") != actual_hash:
                raise ProgrammerCommandError(
                    f"Manifest SHA-256 mismatch for page {page.page_number}."
                )

            if (
                int(manifest_page["start_address"], 16)
                != page.start_address
            ):
                raise ProgrammerCommandError(
                    f"Manifest address mismatch for page {page.page_number}."
                )

            if (
                int(manifest_page["end_address_exclusive"], 16)
                != page.end_address_exclusive
            ):
                raise ProgrammerCommandError(
                    f"Manifest end-address mismatch for page {page.page_number}."
                )

            candidate_sector_codes.append(page.page_number)

        if (
            len(artifact_result.page_files)
            != len(programming_plan.pages)
        ):
            raise ProgrammerCommandError(
                "Unexpected number of page binary files."
            )

        # Candidate only. Do not execute until the CLI's sector
        # indices are confirmed against the target's memory layout.
        erase_arguments = [
            str(cli_path),
            "-c",
            f"port={interface}",
            "-e",
        ]

        erase_arguments.extend(
            str(code) for code in candidate_sector_codes
        )

        erase_command = ProgrammerCommand(
            description=(
                "CANDIDATE ONLY: erase selected Flash pages. "
                "Sector-code mapping is not yet verified."
            ),
            arguments=tuple(erase_arguments),
            destructive=True,
        )

        # Each page is written separately.
        # --skipErase prevents the write operation from initiating
        # another erase. The explicit erase must happen first.
        write_commands = []

        for page in sorted(
            programming_plan.pages,
            key=lambda item: item.page_number,
        ):

            manifest_page = manifest_pages[page.page_number]
            page_path = page_files[manifest_page["filename"]]

            arguments = (
                str(cli_path),
                "-c",
                f"port={interface}",
                "-w",
                str(page_path),
                f"0x{page.start_address:08X}",
                "--skipErase",
                "-v",
            )

            write_commands.append(
                ProgrammerCommand(
                    description=(
                        f"Program and verify page {page.page_number}"
                    ),
                    arguments=arguments,
                    destructive=True,
                )
            )

        warnings.append(
            "The erase-sector codes are candidate values based on "
            "STM32F1 Flash page numbers. Confirm the CLI's reported "
            "sector indices and addresses before execution."
        )

        warnings.append(
            "Write commands use --skipErase and must only run after "
            "the intended pages have been erased successfully."
        )

        warnings.append(
            "Commands are previews only. This service does not "
            "execute erase, write, or verify operations."
        )

        return ProgrammerCommandPlan(
            programmer_cli=str(cli_path),
            interface=interface,
            erase_command=erase_command,
            write_commands=tuple(write_commands),
            warnings=tuple(warnings),
            execution_enabled=False,
            sector_mapping_verified=False,
        )
