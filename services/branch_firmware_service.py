import re
import shutil
import subprocess
import uuid

from pathlib import Path

from managers.firmware_manager import FirmwareManager
from managers.firmware_discovery import FirmwareDiscovery
from managers.github_manager import GitHubManager
from models.device_profile import DeviceProfile
from services.memory_policy import MemoryPolicy
from services.repository_project_build_service import CubeIDEHeadlessBuilder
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

TRUSTED_KEY_STORE_PATH = (
    Path(__file__).resolve().parent.parent
    / "config"
    / "trusted_firmware_keys.json"
)


class BranchFirmwareService:
    """Clone, build when possible, and validate mapped branch firmware."""

    BRANCH_TARGETS = {
        "bootloader": {
            "artifact": "Debug/STM32_SWDBootloader.elf",
            "configuration": "Debug",
            "destination": "bootloader",
        },
        "application-a": {
            "artifact": "Debug/STM32_Application_A.elf",
            "configuration": "Debug",
            "destination": "application-a",
        },
        "application-b": {
            "artifact": "Debug/STM32_Application_B.elf",
            "configuration": "Debug",
            "destination": "application-b",
        },
    }

    def __init__(
        self,
        github_manager=None,
        firmware_manager=None,
        cubeide_builder=None,
        device_profile_path=DEVICE_PROFILE_PATH,
        memory_policy_path=MEMORY_POLICY_PATH,
        trusted_key_store_path=TRUSTED_KEY_STORE_PATH,
    ):
        self.github_manager = github_manager or GitHubManager()
        self.firmware_manager = firmware_manager
        self.cubeide_builder = cubeide_builder or CubeIDEHeadlessBuilder()
        self.device_profile_path = Path(device_profile_path)
        self.memory_policy_path = Path(memory_policy_path)
        self.trusted_key_store_path = Path(trusted_key_store_path)

    @classmethod
    def validate_inspection(
        cls,
        branch,
        inspection,
        device,
        policy,
    ):
        target = cls.BRANCH_TARGETS.get(branch)

        if target is None:
            supported = ", ".join(sorted(cls.BRANCH_TARGETS))
            raise ValueError(
                f"Branch '{branch}' has no configured firmware mapping. "
                f"Supported branches: {supported}."
            )

        region = policy.get_allowed_region(target["destination"])
        validation = ValidationService().validate(
            inspection=inspection,
            device=device,
            allowed_ranges=(region,),
            protected_ranges=policy.reserved_regions,
        )

        if not validation.success:
            raise ValueError(
                "ELF memory validation failed: "
                + "; ".join(validation.errors)
            )

        return target, validation

    @staticmethod
    def _read_commit_sha(project_path):
        try:
            result = subprocess.run(
                [
                    "git",
                    "-C",
                    str(project_path),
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
                f"Could not identify the cloned branch commit: {error}"
            ) from error

        commit_sha = result.stdout.strip().lower()
        if result.returncode != 0 or not re.fullmatch(
            r"[0-9a-f]{40}",
            commit_sha,
        ):
            raise RuntimeError(
                "Git did not return a valid commit SHA for the clone."
            )

        return commit_sha

    def prepare_branch_firmware(
        self,
        owner,
        repository,
        branch,
        expected_commit_sha,
        destination_root,
        progress_callback=None,
    ):
        target = self.BRANCH_TARGETS.get(branch)
        expected_commit_sha = str(expected_commit_sha or "").lower()
        if not re.fullmatch(r"[0-9a-f]{40}", expected_commit_sha):
            raise ValueError(
                "The selected GitHub branch does not have a valid commit SHA. "
                "Fetch the branch list again and retry."
            )

        if progress_callback:
            progress_callback("Cloning the selected GitHub branch...")

        destination_root = Path(destination_root).expanduser().resolve()
        destination_root.mkdir(parents=True, exist_ok=True)
        clone_destination = destination_root / uuid.uuid4().hex

        project_path = self.github_manager.clone_branch(
            owner,
            repository,
            branch,
            clone_destination,
        )

        try:
            commit_sha = self._read_commit_sha(project_path)
            if commit_sha != expected_commit_sha:
                raise RuntimeError(
                    "The branch changed after it was listed. "
                    "Fetch branches again before loading firmware."
                )

            if target is None:
                self._report_unmapped_branch(
                    branch,
                    project_path,
                    progress_callback,
                )

            project_root = Path(project_path).resolve(strict=True)
            project_file = project_root / ".project"
            configuration_file = project_root / ".cproject"
            has_project_metadata = (
                project_file.is_file() or configuration_file.is_file()
            )
            source_build_performed = False

            if has_project_metadata:
                if not project_file.is_file() or not configuration_file.is_file():
                    raise RuntimeError(
                        "Automatic source build requires both .project and "
                        ".cproject files at the mapped project root. "
                        "Refusing to use a potentially stale prebuilt ELF."
                    )

                if progress_callback:
                    progress_callback(
                        "Building the selected branch with STM32CubeIDE "
                        f"({target['configuration']})..."
                    )

                built_artifact, _build_output = (
                    self.cubeide_builder.build_project(
                        project_root,
                        target["configuration"],
                    )
                )
                firmware_path = Path(built_artifact).resolve(strict=True)
                build_directory = (
                    project_root / target["configuration"]
                ).resolve(strict=True)
                try:
                    firmware_path.relative_to(build_directory)
                except ValueError as error:
                    raise RuntimeError(
                        "STM32CubeIDE produced an ELF outside the selected "
                        "build configuration directory."
                    ) from error
                if not firmware_path.is_file() or firmware_path.stat().st_size == 0:
                    raise RuntimeError(
                        "STM32CubeIDE did not produce a non-empty ELF file."
                    )
                source_build_performed = True
            else:
                firmware_path = (
                    project_root
                    .joinpath(*target["artifact"].split("/"))
                    .resolve(strict=True)
                )
                if not firmware_path.is_file():
                    raise FileNotFoundError(
                        f"Expected ELF artifact was not found: "
                        f"{target['artifact']}"
                    )
                if progress_callback:
                    progress_callback(
                        "CubeIDE project files were not found; using the "
                        "committed ELF without rebuilding source."
                    )

            if progress_callback:
                progress_callback(
                    f"Inspecting {'built' if source_build_performed else 'prebuilt'} "
                    f"ELF and validating "
                    f"{target['destination']} memory..."
                )

            firmware_manager = (
                self.firmware_manager or FirmwareManager()
            )
            source = (
                f"https://github.com/{owner}/{repository}"
                f"/tree/{branch}@{commit_sha}"
            )
            inspection = firmware_manager.inspect(
                firmware_path,
                source=source,
            )

            device = DeviceProfile.load(self.device_profile_path)
            policy = MemoryPolicy.load(
                self.memory_policy_path,
                device,
            )
            target, validation = self.validate_inspection(
                branch,
                inspection,
                device,
                policy,
            )

        except Exception:
            shutil.rmtree(project_path, ignore_errors=True)
            raise

        firmware_name = f"{branch} firmware"
        version = commit_sha[:12]
        package_key = f"branch:{branch}:{commit_sha}"
        package = {
            "source_type": "branch",
            "firmware_name": firmware_name,
            "firmware_directory": package_key,
            "branch_name": branch,
            "commit_sha": commit_sha,
            "destination_name": target["destination"],
            "artifact_path": str(firmware_path),
            "source_build_performed": source_build_performed,
            "build_configuration": (
                target["configuration"]
                if source_build_performed
                else None
            ),
            "manifest": {
                "firmware_id": f"{owner}/{repository}:{branch}",
                "name": firmware_name,
                "version": version,
                "target": {
                    "mcu": device.part_number,
                },
                "flash": {
                    "slot": target["destination"],
                },
            },
        }

        downloaded_package = {
            "firmware_name": firmware_name,
            "firmware_path": str(firmware_path),
            "firmware_size": inspection.image.size_bytes,
            "sha256": inspection.image.sha256,
            "version": version,
            "source_type": "branch",
            "source_build_performed": source_build_performed,
            "build_configuration": (
                target["configuration"]
                if source_build_performed
                else None
            ),
        }

        return {
            "package": package,
            "downloaded_package": downloaded_package,
            "commit_sha": commit_sha,
            "inspection": inspection.summary(),
            "validation": validation.summary(),
            "project_path": str(project_path),
            "source_build_performed": source_build_performed,
        }

    def _report_unmapped_branch(
        self,
        branch,
        project_path,
        progress_callback=None,
    ):
        if progress_callback:
            progress_callback(
                "Locating STM32CubeIDE project and deployment metadata..."
            )

        report = FirmwareDiscovery.inspect_project_root(project_path)
        metadata = report["metadata"]
        details = [
            f"STM32 project discovered for branch '{branch}'.",
            f"Project directory: {report['project_path']}",
        ]

        if metadata.get("project_name"):
            details.append(
                f"CubeIDE project: {metadata['project_name']}"
            )
        if metadata.get("mcu"):
            details.append(f"MCU from .ioc: {metadata['mcu']}")
        if metadata.get("ioc_file_version"):
            details.append(
                f"CubeMX file version: {metadata['ioc_file_version']}"
            )
        if metadata.get("cube_mx_version"):
            details.append(
                f"STM32CubeMX version: {metadata['cube_mx_version']}"
            )
        if metadata.get("build_configurations"):
            details.append(
                "Build configurations from .cproject: "
                + ", ".join(metadata["build_configurations"])
            )
        if metadata.get("linker_flash"):
            linker = metadata["linker_flash"]
            details.append(
                f"Linker Flash: 0x{linker['start_address']:08X} through "
                f"0x{linker['end_address_exclusive']:08X} "
                f"({linker['size_bytes']} bytes)"
            )
            device = DeviceProfile.load(self.device_profile_path)
            policy = MemoryPolicy.load(self.memory_policy_path, device)
            application_regions = tuple(
                region
                for region in policy.allowed_regions
                if region.name in {"application-a", "application-b"}
            )
            if metadata.get("mcu", "").strip().upper() != (
                device.part_number.strip().upper()
            ):
                details.append(
                    "No memory policy is configured for the MCU found in "
                    "the .ioc."
                )
            elif not any(
                region.start == linker["start_address"]
                and region.end_exclusive
                == linker["end_address_exclusive"]
                for region in application_regions
            ):
                expected_regions = ", ".join(
                    f"{region.name}=0x{region.start:08X}-"
                    f"0x{region.end_exclusive:08X}"
                    for region in application_regions
                )
                details.append(
                    "Linker Flash does not match one protected application "
                    f"region in the manager policy ({expected_regions})."
                )

        missing = list(report["missing_required_files"])
        if not self.trusted_key_store_path.is_file():
            application_root = Path(__file__).resolve().parent.parent
            try:
                trust_store_label = str(
                    self.trusted_key_store_path.relative_to(application_root)
                )
            except ValueError:
                trust_store_label = str(self.trusted_key_store_path)
            missing.append(
                trust_store_label
            )
        if missing:
            details.append(
                "Required files/configuration missing: "
                + ", ".join(missing)
            )

        root = Path(project_path)
        built_images = [
            path
            for path in root.rglob("*")
            if path.is_file()
            and path.suffix.lower() in {".elf", ".bin"}
        ]
        if not built_images:
            details.append(
                "No prebuilt ELF or BIN was found; this branch contains "
                "source project files only."
            )

        details.append(
            "The branch has no validated deployment mapping. Its "
            "manifest signature and Flash layout must be verified before "
            "it can be loaded; no Flash operation was performed."
        )
        raise ValueError("\n".join(details))
