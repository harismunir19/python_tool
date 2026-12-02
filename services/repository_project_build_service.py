import os
import re
import shutil
import subprocess
import tempfile
import uuid
import xml.etree.ElementTree as ET

from pathlib import Path, PurePosixPath

from managers.firmware_manager import FirmwareManager
from managers.github_manager import GitHubManager
from managers.manifest_validator import ManifestValidator
from models.device_profile import DeviceProfile
from services.memory_policy import MemoryPolicy
from services.validation_service import ValidationService


DEVICE_PROFILE_PATH = (
    Path(__file__).resolve().parent.parent
    / "profiles"
    / "stm32"
    / "stm32f103rbt6.json"
)

MEMORY_POLICY_PATH = (
    Path(__file__).resolve().parent.parent
    / "profiles"
    / "platforms"
    / "stm32_firmware_platform.json"
)


class CubeIDEHeadlessBuilder:
    """Build one imported STM32CubeIDE project without opening the GUI."""

    APPLICATION_ID = "org.eclipse.cdt.managedbuilder.core.headlessbuild"
    BUILD_TIMEOUT_SECONDS = 600

    @staticmethod
    def find_executable():
        configured_path = os.environ.get("STM32_CUBE_IDE")
        if configured_path:
            executable = Path(configured_path).expanduser()
            if executable.is_file():
                return executable.resolve()
            raise FileNotFoundError(
                "STM32_CUBE_IDE does not point to an existing executable: "
                f"{executable}"
            )

        executable = shutil.which("stm32cubeide.exe") or shutil.which(
            "stm32cubeide"
        )
        if executable:
            return Path(executable).resolve()

        install_root = Path(r"C:\ST")
        if install_root.is_dir():
            candidates = sorted(
                install_root.glob(
                    r"STM32CubeIDE_*\STM32CubeIDE\stm32cubeide.exe"
                ),
                reverse=True,
            )
            for candidate in candidates:
                if candidate.is_file():
                    return candidate.resolve()

        raise FileNotFoundError(
            "STM32CubeIDE was not found. Set STM32_CUBE_IDE to the full "
            "path of stm32cubeide.exe."
        )

    @staticmethod
    def _read_project_name(project_directory):
        project_file = Path(project_directory) / ".project"
        try:
            project_name = ET.parse(project_file).getroot().findtext("name")
        except (ET.ParseError, OSError) as error:
            raise RuntimeError(
                f"Could not read STM32CubeIDE project metadata: {error}"
            ) from error

        if (
            not isinstance(project_name, str)
            or not project_name.strip()
            or any(character in project_name for character in ("/", "\\"))
        ):
            raise RuntimeError(
                "STM32CubeIDE project metadata contains an invalid name."
            )

        return project_name.strip()

    def build_project(self, project_directory, configuration):
        project_directory = Path(project_directory).resolve(strict=True)
        if not project_directory.is_dir():
            raise NotADirectoryError(
                f"STM32CubeIDE project directory not found: "
                f"{project_directory}"
            )

        if not isinstance(configuration, str) or not re.fullmatch(
            r"[A-Za-z0-9_.-]+",
            configuration,
        ):
            raise ValueError("Invalid STM32CubeIDE build configuration.")

        project_name = self._read_project_name(project_directory)
        executable = self.find_executable()

        with tempfile.TemporaryDirectory(
            prefix="stm32_cubeide_workspace_"
        ) as workspace:
            command = [
                str(executable),
                "-nosplash",
                "-application",
                self.APPLICATION_ID,
                "-data",
                workspace,
                "-import",
                str(project_directory),
                "-cleanBuild",
                f"{project_name}/{configuration}",
            ]

            try:
                result = subprocess.run(
                    command,
                    cwd=str(project_directory),
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=self.BUILD_TIMEOUT_SECONDS,
                    check=False,
                )
            except subprocess.TimeoutExpired as error:
                raise RuntimeError(
                    "STM32CubeIDE build timed out after "
                    f"{self.BUILD_TIMEOUT_SECONDS} seconds."
                ) from error
            except OSError as error:
                raise RuntimeError(
                    f"Could not start STM32CubeIDE: {error}"
                ) from error

        output = "\n".join(
            part
            for part in (result.stdout, result.stderr)
            if part
        ).strip()
        if result.returncode != 0:
            raise RuntimeError(
                "STM32CubeIDE reported a build failure.\n"
                + output[-6000:]
            )

        build_directory = project_directory / configuration
        expected_elf = build_directory / f"{project_name}.elf"
        if expected_elf.is_file() and expected_elf.stat().st_size:
            return expected_elf.resolve(), output

        elf_files = [
            path
            for path in build_directory.glob("*.elf")
            if path.is_file() and path.stat().st_size
        ]
        if len(elf_files) != 1:
            raise RuntimeError(
                "STM32CubeIDE completed without producing one unambiguous "
                f"ELF artifact in {build_directory}.\n{output[-6000:]}"
            )

        return elf_files[0].resolve(), output


class RepositoryProjectBuildService:
    """Build a release project for the configured ST-LINK slot layout."""

    UART_SLOT_DESTINATIONS = {
        "FW1": "application-a",
        "FW2": "application-b",
    }

    FLASH_LINE_PATTERN = re.compile(
        r"(?m)^(?P<prefix>\s*FLASH\s*\(rx\)\s*:\s*ORIGIN\s*=\s*)"
        r"(?P<origin>0[xX][0-9a-fA-F]+)"
        r"(?P<separator>\s*,\s*LENGTH\s*=\s*)"
        r"(?P<length>[0-9]+)(?P<unit>[KkMm]?)\s*$"
    )

    def __init__(
        self,
        github_manager=None,
        cubeide_builder=None,
        firmware_manager=None,
        device_profile_path=DEVICE_PROFILE_PATH,
        memory_policy_path=MEMORY_POLICY_PATH,
    ):
        self.github_manager = github_manager or GitHubManager()
        self.cubeide_builder = cubeide_builder or CubeIDEHeadlessBuilder()
        self.firmware_manager = firmware_manager or FirmwareManager()
        self.device_profile_path = Path(device_profile_path)
        self.memory_policy_path = Path(memory_policy_path)

    @classmethod
    def supports_swd_rebuild(cls, manifest, validation_errors):
        if not isinstance(manifest, dict):
            return False

        try:
            device = DeviceProfile.load(DEVICE_PROFILE_PATH)
            policy = MemoryPolicy.load(MEMORY_POLICY_PATH, device)
            target = manifest["target"]
            build = manifest["build"]
            firmware = manifest["firmware"]
            flash = manifest["flash"]
            bootloader = manifest["bootloader"]
            slot = flash["slot"]
            destination_name = cls.UART_SLOT_DESTINATIONS[slot]
            destination = policy.get_allowed_region(destination_name)
            header_region = policy.get_allowed_region(
                f"{destination_name}-header"
            )
            expected_errors = {
                "Flash start address does not match "
                f"MemoryPolicy region '{destination_name}'.",
                "Maximum firmware size does not match the selected "
                "MemoryPolicy region size.",
            }
            return (
                bootloader.get("protocol") == "STM32_UART_V1"
                and target.get("mcu", "").strip().upper()
                == device.part_number.strip().upper()
                and build.get("tool") == "STM32CubeIDE"
                and firmware.get("format", "").lower() == "bin"
                and ManifestValidator._parse_flash_address(
                    flash["start_address"]
                ) == header_region.start
                and ManifestValidator._parse_flash_address(
                    flash["end_address_exclusive"]
                ) == destination.end_exclusive
                and flash["maximum_size"]
                == destination.end_exclusive - header_region.start
                and set(validation_errors) == expected_errors
            )
        except (KeyError, AttributeError, TypeError, ValueError, RuntimeError):
            return False

    @staticmethod
    def _relative_path(value, field_name):
        if (
            not isinstance(value, str)
            or not value.strip()
            or "\\" in value
        ):
            raise ValueError(f"{field_name} must be a safe relative path.")

        path = PurePosixPath(value.strip())
        if (
            path.is_absolute()
            or any(part in ("", "..") for part in path.parts)
        ):
            raise ValueError(f"{field_name} must be a safe relative path.")
        return path

    @staticmethod
    def _length_bytes(length, unit):
        multiplier = {
            "": 1,
            "k": 1024,
            "m": 1024 * 1024,
        }[unit.lower()]
        return int(length) * multiplier

    @classmethod
    def _relocate_linker_script(
        cls,
        linker_script,
        source_start,
        destination,
    ):
        content = Path(linker_script).read_text(
            encoding="utf-8",
            errors="strict",
        )
        matches = list(cls.FLASH_LINE_PATTERN.finditer(content))
        if len(matches) != 1:
            raise RuntimeError(
                "Expected exactly one FLASH memory declaration in the "
                "project linker script."
            )

        match = matches[0]
        current_start = int(match.group("origin"), 16)
        current_length = cls._length_bytes(
            match.group("length"),
            match.group("unit"),
        )
        current_end = current_start + current_length

        if (
            current_start == destination.start
            and current_end == destination.end_exclusive
        ):
            return

        if (
            current_start != source_start
            or current_end != destination.end_exclusive
        ):
            raise RuntimeError(
                "The source linker script Flash range does not match the "
                "known release layout. Refusing to rewrite it."
            )

        destination_size = (
            destination.end_exclusive - destination.start
        )
        if destination_size % 1024:
            raise RuntimeError(
                "The selected ST-LINK Flash slot size is not representable "
                "in the linker script."
            )

        replacement = (
            f"{match.group('prefix')}0x{destination.start:08X}"
            f"{match.group('separator')}{destination_size // 1024}K"
        )
        updated = (
            content[:match.start()]
            + replacement
            + content[match.end():]
        )
        Path(linker_script).write_text(
            updated,
            encoding="utf-8",
            newline="",
        )

    @staticmethod
    def _read_commit_sha(repository_path):
        try:
            result = subprocess.run(
                [
                    "git",
                    "-C",
                    str(repository_path),
                    "rev-parse",
                    "HEAD",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(
                f"Could not identify the release source commit: {error}"
            ) from error

        commit_sha = result.stdout.strip().lower()
        if (
            result.returncode != 0
            or not re.fullmatch(r"[0-9a-f]{40}", commit_sha)
        ):
            raise RuntimeError(
                "Git did not return a valid commit SHA for the release tag."
            )
        return commit_sha

    def build_release_project(
        self,
        owner,
        repository,
        release_tag,
        firmware_directory,
        manifest,
        destination_root,
        progress_callback=None,
    ):
        valid, validation_errors = ManifestValidator.validate_data(manifest)
        if valid or not self.supports_swd_rebuild(
            manifest,
            validation_errors,
        ):
            raise ValueError(
                "This release project is not eligible for the safe "
                "ST-LINK source-build path."
            )

        slot = manifest["flash"]["slot"]
        destination_name = self.UART_SLOT_DESTINATIONS[slot]
        device = DeviceProfile.load(self.device_profile_path)
        policy = MemoryPolicy.load(self.memory_policy_path, device)
        destination = policy.get_allowed_region(destination_name)
        header_region = policy.get_allowed_region(
            f"{destination_name}-header"
        )

        project_name = str(firmware_directory).strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]+", project_name):
            raise ValueError("Invalid firmware project directory.")

        destination_root = Path(destination_root).expanduser().resolve()
        destination_root.mkdir(parents=True, exist_ok=True)
        clone_path = destination_root / uuid.uuid4().hex

        try:
            if progress_callback:
                progress_callback(
                    f"Cloning release source {release_tag}..."
                )
            repository_path = self.github_manager.clone_tag(
                owner,
                repository,
                release_tag,
                clone_path,
            )

            source_project_path = (
                Path(repository_path) / project_name
            ).resolve(strict=True)
            source_project_path.relative_to(Path(repository_path).resolve())

            project_relative_path = self._relative_path(
                manifest["build"]["project_path"],
                "Project path",
            )
            if project_relative_path == PurePosixPath("."):
                project_path = source_project_path
            else:
                project_path = (
                    source_project_path
                    / Path(*project_relative_path.parts)
                ).resolve(strict=True)
                project_path.relative_to(
                    Path(repository_path).resolve()
                )

            linker_relative_path = self._relative_path(
                manifest["build"]["linker_script"],
                "Linker script path",
            )
            linker_script = (
                project_path / Path(*linker_relative_path.parts)
            ).resolve(strict=True)
            linker_script.relative_to(project_path.resolve())

            if progress_callback:
                progress_callback(
                    "Relocating the project linker range to the "
                    "ST-LINK application slot."
                )
            self._relocate_linker_script(
                linker_script,
                header_region.start,
                destination,
            )

            if progress_callback:
                progress_callback(
                    "Building the selected STM32CubeIDE project..."
                )
            artifact_path, build_output = (
                self.cubeide_builder.build_project(
                    project_path,
                    manifest["build"]["configuration"],
                )
            )

            if progress_callback:
                progress_callback(
                    "Inspecting the ELF and validating the ST-LINK slot..."
                )
            source = (
                f"https://github.com/{owner}/{repository}"
                f"/tree/{release_tag}/{project_name}"
            )
            inspection = self.firmware_manager.inspect(
                artifact_path,
                source=source,
            )
            validation = ValidationService().validate(
                inspection=inspection,
                device=device,
                allowed_ranges=(destination,),
                protected_ranges=policy.reserved_regions,
            )
            if not validation.success:
                raise RuntimeError(
                    "Built ELF failed ST-LINK memory validation: "
                    + "; ".join(validation.errors)
                )

            commit_sha = self._read_commit_sha(repository_path)
            firmware_name = manifest.get("name", project_name)
            package = {
                "source_type": "swd-build",
                "requires_swd_build": False,
                "firmware_name": firmware_name,
                "firmware_directory": project_name,
                "destination_name": destination_name,
                "release_tag": release_tag,
                "commit_sha": commit_sha,
                "artifact_path": str(artifact_path),
                "manifest": manifest,
                "build_output": build_output,
                "project_path": str(project_path),
            }
            downloaded_package = {
                "firmware_name": firmware_name,
                "firmware_path": str(artifact_path),
                "firmware_size": inspection.image.size_bytes,
                "sha256": inspection.image.sha256,
                "version": manifest["version"],
                "source_type": "swd-build",
            }
            return {
                "package": package,
                "downloaded_package": downloaded_package,
                "inspection": inspection.summary(),
                "validation": validation.summary(),
            }
        except Exception:
            shutil.rmtree(clone_path, ignore_errors=True)
            raise
