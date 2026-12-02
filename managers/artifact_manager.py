
import hashlib
import json
import re
import shutil
import subprocess

from datetime import datetime, timezone
from pathlib import Path


class ArtifactManager:
    """Generate and validate STM32 firmware deployment artifacts."""

    MCU = "STM32F103RBT6"

    # Flash regions are taken from the existing project linker scripts.
    PROJECT_LAYOUTS = {
        "bootloader": {
            "flash_start": 0x08000000,
            "flash_size": 15 * 1024,
        },
        "application-a": {
            "flash_start": 0x08004400,
            "flash_size": 55 * 1024,
        },
        "application-b": {
            "flash_start": 0x08012400,
            "flash_size": 55 * 1024,
        },
    }

    FLASH_START = 0x08000000
    FLASH_END = 0x08020000

    COMMAND_TIMEOUT = 30

    def __init__(self):
        self.objcopy = self._find_tool("arm-none-eabi-objcopy")
        self.objdump = self._find_tool("arm-none-eabi-objdump")

    @staticmethod
    def _find_tool(name):
        executable = shutil.which(name)

        if not executable:
            raise FileNotFoundError(
                f"Required tool not found: {name}"
            )

        return executable

    @staticmethod
    def _sha256(file_path):
        digest = hashlib.sha256()

        with open(file_path, "rb") as file:
            for chunk in iter(
                lambda: file.read(1024 * 1024),
                b"",
            ):
                digest.update(chunk)

        return digest.hexdigest()

    def _run_command(self, command, cwd):
        process = subprocess.run(
            command,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=self.COMMAND_TIMEOUT,
            check=False,
            errors="replace",
        )

        if process.returncode != 0:
            raise RuntimeError(
                process.stderr.strip()
                or process.stdout.strip()
                or "External command failed."
            )

        return process.stdout

    def _inspect_flash_sections(self, elf_path, project_layout):
        """Inspect ELF sections and validate their Flash load addresses."""

        output = self._run_command(
            [self.objdump, "-h", str(elf_path)],
            elf_path.parent,
        )

        section_pattern = re.compile(
            r"^\s*\d+\s+(\S+)\s+"
            r"([0-9a-fA-F]+)\s+"
            r"([0-9a-fA-F]+)\s+"
            r"([0-9a-fA-F]+)"
        )

        flash_sections = []

        for line in output.splitlines():
            match = section_pattern.match(line)

            if not match:
                continue

            name = match.group(1)
            size = int(match.group(2), 16)
            load_address = int(match.group(4), 16)

            if size == 0:
                continue

            # Only consider sections whose load addresses
            # fall inside the STM32's physical Flash range.
            if not (
                self.FLASH_START
                <= load_address
                < self.FLASH_END
            ):
                continue

            section_end = load_address + size

            if section_end > self.FLASH_END:
                raise RuntimeError(
                    f"Section {name} exceeds MCU Flash memory."
                )

            flash_sections.append({
                "name": name,
                "start": load_address,
                "end": section_end,
                "size": size,
            })

        if not flash_sections:
            raise RuntimeError(
                "No loadable Flash sections found in ELF."
            )

        expected_start = project_layout["flash_start"]
        expected_end = (
            expected_start + project_layout["flash_size"]
        )

        actual_start = min(
            section["start"] for section in flash_sections
        )

        actual_end = max(
            section["end"] for section in flash_sections
        )

        if actual_start != expected_start:
            raise RuntimeError(
                f"Incorrect firmware start address: "
                f"0x{actual_start:08X}. "
                f"Expected: 0x{expected_start:08X}"
            )

        for section in flash_sections:
            if (
                section["start"] < expected_start
                or section["end"] > expected_end
            ):
                raise RuntimeError(
                    f"Section {section['name']} is outside "
                    f"the assigned Flash region."
                )

        return {
            "flash_start": expected_start,
            "flash_end_exclusive": expected_end,
            "actual_start": actual_start,
            "actual_end_exclusive": actual_end,
            "flash_sections": flash_sections,
        }

    def generate_artifacts(self, project_path, configuration="Debug"):
        """Generate HEX, BIN and manifest files from a compiled ELF."""

        project_dir = Path(project_path).expanduser().resolve()
        build_dir = project_dir / configuration

        result = {
            "project": project_dir.name,
            "success": False,
            "elf": None,
            "hex": None,
            "bin": None,
            "manifest": None,
            "metadata": None,
            "error": None,
        }

        try:
            project_name = project_dir.name.lower()

            if project_name not in self.PROJECT_LAYOUTS:
                raise ValueError(
                    f"Unknown project layout: {project_name}"
                )

            if not build_dir.is_dir():
                raise FileNotFoundError(
                    f"Build directory not found: {build_dir}"
                )

            elf_files = list(build_dir.glob("*.elf"))

            if len(elf_files) != 1:
                raise RuntimeError(
                    f"Expected exactly one ELF file, "
                    f"found {len(elf_files)}."
                )

            elf_path = elf_files[0]

            layout = self.PROJECT_LAYOUTS[project_name]

            memory_info = self._inspect_flash_sections(
                elf_path,
                layout,
            )

            hex_path = elf_path.with_suffix(".hex")
            bin_path = elf_path.with_suffix(".bin")
            manifest_path = elf_path.with_suffix(
                ".manifest.json"
            )

            # Generate Intel HEX with embedded addresses.
            self._run_command(
                [
                    self.objcopy,
                    "-O",
                    "ihex",
                    str(elf_path),
                    str(hex_path),
                ],
                build_dir,
            )

            # Generate raw binary.
            self._run_command(
                [
                    self.objcopy,
                    "-O",
                    "binary",
                    str(elf_path),
                    str(bin_path),
                ],
                build_dir,
            )

            if not hex_path.is_file() or not bin_path.is_file():
                raise RuntimeError(
                    "HEX or BIN output was not generated."
                )

            if hex_path.stat().st_size == 0:
                raise RuntimeError("Generated HEX file is empty.")

            if bin_path.stat().st_size == 0:
                raise RuntimeError("Generated BIN file is empty.")

            metadata = {
                "project": project_name,
                "mcu": self.MCU,
                "configuration": configuration,
                "generated_at_utc": (
                    datetime.now(timezone.utc).isoformat()
                ),
                "flash": {
                    "start_address": (
                        f"0x{memory_info['flash_start']:08X}"
                    ),
                    "end_address_exclusive": (
                        f"0x{memory_info['flash_end_exclusive']:08X}"
                    ),
                    "actual_start_address": (
                        f"0x{memory_info['actual_start']:08X}"
                    ),
                    "actual_end_address_exclusive": (
                        f"0x{memory_info['actual_end_exclusive']:08X}"
                    ),
                    "binary_load_address": (
                        f"0x{memory_info['actual_start']:08X}"
                    ),
                },
                "files": {
                    "elf": {
                        "name": elf_path.name,
                        "size_bytes": elf_path.stat().st_size,
                        "sha256": self._sha256(elf_path),
                    },
                    "hex": {
                        "name": hex_path.name,
                        "size_bytes": hex_path.stat().st_size,
                        "sha256": self._sha256(hex_path),
                    },
                    "bin": {
                        "name": bin_path.name,
                        "size_bytes": bin_path.stat().st_size,
                        "sha256": self._sha256(bin_path),
                    },
                },
            }

            metadata["flash"]["sections"] = [
                {
                    "name": section["name"],
                    "start": f"0x{section['start']:08X}",
                    "end_exclusive": f"0x{section['end']:08X}",
                    "size_bytes": section["size"],
                }
                for section in memory_info["flash_sections"]
            ]

            manifest_path.write_text(
                json.dumps(metadata, indent=4),
                encoding="utf-8",
            )

            result.update({
                "success": True,
                "elf": str(elf_path),
                "hex": str(hex_path),
                "bin": str(bin_path),
                "manifest": str(manifest_path),
                "metadata": metadata,
            })

        except (
            OSError,
            RuntimeError,
            ValueError,
            subprocess.TimeoutExpired,
        ) as exc:
            result["error"] = str(exc)

        return result

    def generate_all(self, workspace, projects):
        """Generate artifacts for multiple firmware projects."""

        workspace = Path(workspace).expanduser().resolve()
        results = {}

        for project in projects:
            results[project] = self.generate_artifacts(
                workspace / project
            )

        return results


if __name__ == "__main__":
    workspace = (
        Path.home() / "STM32_Firmware_Workspace"
    )

    projects = [
        "bootloader",
        "application-a",
        "application-b",
    ]

    manager = ArtifactManager()

    results = manager.generate_all(
        workspace,
        projects,
    )

    print("\nSTM32 Firmware Artifact Report")
    print("=" * 60)

    for name, result in results.items():
        print(f"\nProject: {name}")
        print(
            f"Status: "
            f"{'SUCCESS' if result['success'] else 'FAILED'}"
        )

        if result["error"]:
            print(f"Error: {result['error']}")
            continue

        print(f"ELF:      {result['elf']}")
        print(f"HEX:      {result['hex']}")
        print(f"BIN:      {result['bin']}")
        print(f"Manifest: {result['manifest']}")

        print(
            "Flash start: "
            f"{result['metadata']['flash']['actual_start_address']}"
        )

        print(
            "Flash end:   "
            f"{result['metadata']['flash']['actual_end_address_exclusive']}"
        )

    successful = sum(
        1 for result in results.values()
        if result["success"]
    )

    print("\n" + "=" * 60)
    print(f"Successful artifact generations: {successful}/3")
