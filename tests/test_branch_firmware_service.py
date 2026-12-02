import unittest
import tempfile

from pathlib import Path
from unittest.mock import patch

from managers.firmware_manager import (
    FirmwareImage,
    FirmwareFormat,
    FirmwareInspection,
    FirmwareSegment,
)
from models.device_profile import DeviceProfile
from services.branch_firmware_service import BranchFirmwareService
from services.memory_policy import MemoryPolicy


class TestBranchFirmwareService(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        project_root = Path(__file__).resolve().parents[1]
        cls.device = DeviceProfile.load(
            project_root
            / "profiles"
            / "stm32"
            / "stm32f103rbt6.json"
        )
        cls.policy = MemoryPolicy.load(
            project_root
            / "profiles"
            / "platforms"
            / "stm32_firmware_platform.json",
            cls.device,
        )

    @staticmethod
    def make_inspection(start_address):
        image = FirmwareImage(
            path=Path("test.elf"),
            firmware_format=FirmwareFormat.ELF,
            size_bytes=4,
            sha256="0" * 64,
        )
        return FirmwareInspection(
            image=image,
            segments=(
                FirmwareSegment(
                    start_address=start_address,
                    data=b"\x00\x00\x00\x00",
                ),
            ),
        )

    def test_valid_branch_image_matches_configured_region(self):
        target, result = BranchFirmwareService.validate_inspection(
            "application-a",
            self.make_inspection(0x08004400),
            self.device,
            self.policy,
        )

        self.assertEqual(target["artifact"], "Debug/STM32_Application_A.elf")
        self.assertEqual(target["destination"], "application-a")
        self.assertTrue(result.success)

    def test_branch_image_in_another_slot_is_rejected(self):
        with self.assertRaisesRegex(
            ValueError,
            "outside the permitted firmware regions",
        ):
            BranchFirmwareService.validate_inspection(
                "application-a",
                self.make_inspection(0x08012400),
                self.device,
                self.policy,
            )

    def test_unmapped_branch_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "no configured firmware mapping"):
            BranchFirmwareService.validate_inspection(
                "feature/test",
                self.make_inspection(0x08004400),
                self.device,
                self.policy,
            )

    def test_prepare_branch_returns_verified_package_metadata(self):
        commit_sha = "a" * 40
        inspection = self.make_inspection(0x08004400)

        class FakeGitHubManager:

            def clone_branch(
                self,
                owner,
                repository,
                branch,
                destination,
            ):
                artifact = (
                    destination
                    / "Debug"
                    / "STM32_Application_A.elf"
                )
                artifact.parent.mkdir(parents=True)
                artifact.write_bytes(b"ELF")
                return destination

        class FakeFirmwareManager:

            def inspect(self, file_path, source=None):
                return inspection

        with tempfile.TemporaryDirectory() as temp_dir:
            service = BranchFirmwareService(
                github_manager=FakeGitHubManager(),
                firmware_manager=FakeFirmwareManager(),
                device_profile_path=(
                    Path(__file__).resolve().parents[1]
                    / "profiles"
                    / "stm32"
                    / "stm32f103rbt6.json"
                ),
                memory_policy_path=(
                    Path(__file__).resolve().parents[1]
                    / "profiles"
                    / "platforms"
                    / "stm32_firmware_platform.json"
                ),
            )

            with patch.object(
                BranchFirmwareService,
                "_read_commit_sha",
                return_value=commit_sha,
            ):
                result = service.prepare_branch_firmware(
                    owner="example",
                    repository="firmware",
                    branch="application-a",
                    expected_commit_sha=commit_sha,
                    destination_root=Path(temp_dir) / "branches",
                )

        package = result["package"]
        self.assertEqual(result["commit_sha"], commit_sha)
        self.assertEqual(package["destination_name"], "application-a")
        self.assertEqual(
            Path(package["artifact_path"]).name,
            "STM32_Application_A.elf",
        )
        self.assertEqual(
            result["downloaded_package"]["sha256"],
            "0" * 64,
        )
        self.assertFalse(result["source_build_performed"])

    def test_prepare_branch_builds_cubeide_project_before_validation(self):
        commit_sha = "c" * 40
        inspection = self.make_inspection(0x08012400)

        class FakeGitHubManager:

            cloned_path = None

            def clone_branch(
                self,
                owner,
                repository,
                branch,
                destination,
            ):
                destination.mkdir(parents=True)
                (destination / ".project").write_text(
                    "<projectDescription><name>STM32_Application_B</name>"
                    "</projectDescription>",
                    encoding="utf-8",
                )
                (destination / ".cproject").write_text(
                    "<cproject/>",
                    encoding="utf-8",
                )
                (destination / "Debug").mkdir()
                self.cloned_path = destination
                return destination

        class FakeCubeIDEBuilder:

            calls = []

            def build_project(self, project_directory, configuration):
                self.calls.append((project_directory, configuration))
                artifact = (
                    project_directory
                    / configuration
                    / "STM32_Application_B.elf"
                )
                artifact.write_bytes(b"new build")
                return artifact, "build passed"

        class FakeFirmwareManager:

            inspected_path = None

            def inspect(self, file_path, source=None):
                self.inspected_path = Path(file_path)
                return inspection

        github_manager = FakeGitHubManager()
        cubeide_builder = FakeCubeIDEBuilder()
        firmware_manager = FakeFirmwareManager()
        with tempfile.TemporaryDirectory() as temp_dir:
            service = BranchFirmwareService(
                github_manager=github_manager,
                firmware_manager=firmware_manager,
                cubeide_builder=cubeide_builder,
                device_profile_path=(
                    Path(__file__).resolve().parents[1]
                    / "profiles"
                    / "stm32"
                    / "stm32f103rbt6.json"
                ),
                memory_policy_path=(
                    Path(__file__).resolve().parents[1]
                    / "profiles"
                    / "platforms"
                    / "stm32_firmware_platform.json"
                ),
            )

            with patch.object(
                BranchFirmwareService,
                "_read_commit_sha",
                return_value=commit_sha,
            ):
                result = service.prepare_branch_firmware(
                    owner="example",
                    repository="firmware",
                    branch="application-b",
                    expected_commit_sha=commit_sha,
                    destination_root=Path(temp_dir) / "branches",
                )
            expected_artifact = (
                github_manager.cloned_path
                / "Debug"
                / "STM32_Application_B.elf"
            )
            built_artifact_contents = expected_artifact.read_bytes()

        self.assertEqual(
            cubeide_builder.calls,
            [(github_manager.cloned_path.resolve(), "Debug")],
        )
        self.assertEqual(firmware_manager.inspected_path, expected_artifact)
        self.assertEqual(built_artifact_contents, b"new build")
        self.assertTrue(result["source_build_performed"])
        self.assertEqual(
            result["package"]["build_configuration"],
            "Debug",
        )
        self.assertEqual(
            result["package"]["destination_name"],
            "application-b",
        )

    def test_cubeide_build_failure_does_not_fall_back_to_old_elf(self):
        commit_sha = "d" * 40

        class FakeGitHubManager:

            def clone_branch(
                self,
                owner,
                repository,
                branch,
                destination,
            ):
                destination.mkdir(parents=True)
                (destination / ".project").write_text(
                    "<projectDescription><name>STM32_Application_B</name>"
                    "</projectDescription>",
                    encoding="utf-8",
                )
                (destination / ".cproject").write_text(
                    "<cproject/>",
                    encoding="utf-8",
                )
                (destination / "Debug").mkdir()
                (
                    destination
                    / "Debug"
                    / "STM32_Application_B.elf"
                ).write_bytes(b"old build")
                return destination

        class FailingCubeIDEBuilder:

            def build_project(self, project_directory, configuration):
                raise RuntimeError("CubeIDE compile error")

        with tempfile.TemporaryDirectory() as temp_dir:
            service = BranchFirmwareService(
                github_manager=FakeGitHubManager(),
                firmware_manager=object(),
                cubeide_builder=FailingCubeIDEBuilder(),
                device_profile_path=(
                    Path(__file__).resolve().parents[1]
                    / "profiles"
                    / "stm32"
                    / "stm32f103rbt6.json"
                ),
                memory_policy_path=(
                    Path(__file__).resolve().parents[1]
                    / "profiles"
                    / "platforms"
                    / "stm32_firmware_platform.json"
                ),
            )

            with patch.object(
                BranchFirmwareService,
                "_read_commit_sha",
                return_value=commit_sha,
            ):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "CubeIDE compile error",
                ):
                    service.prepare_branch_firmware(
                        owner="example",
                        repository="firmware",
                        branch="application-b",
                        expected_commit_sha=commit_sha,
                        destination_root=Path(temp_dir) / "branches",
                    )

    def test_unmapped_branch_reports_missing_project_deployment_files(self):
        commit_sha = "b" * 40

        class FakeGitHubManager:

            def clone_branch(
                self,
                owner,
                repository,
                branch,
                destination,
            ):
                destination.mkdir(parents=True)
                (destination / "fixed_led.ioc").write_text(
                    "File.Version=6\n"
                    "MxCube.Version=6.18.1\n"
                    "Mcu.CPN=STM32F103RBT6\n",
                    encoding="utf-8",
                )
                (destination / ".project").write_text(
                    "<projectDescription><name>fixed_led</name>"
                    "</projectDescription>",
                    encoding="utf-8",
                )
                (destination / ".cproject").write_text(
                    "<cproject><storageModule name='Debug'/>"
                    "</cproject>",
                    encoding="utf-8",
                )
                (destination / "STM32F103RBTX_FLASH.ld").write_text(
                    "MEMORY\n{\n"
                    "FLASH (rx) : ORIGIN = 0x08000000, LENGTH = 128K\n"
                    "}\n",
                    encoding="utf-8",
                )
                return destination

        with tempfile.TemporaryDirectory() as temp_dir:
            service = BranchFirmwareService(
                github_manager=FakeGitHubManager(),
                device_profile_path=(
                    Path(__file__).resolve().parents[1]
                    / "profiles"
                    / "stm32"
                    / "stm32f103rbt6.json"
                ),
                memory_policy_path=(
                    Path(__file__).resolve().parents[1]
                    / "profiles"
                    / "platforms"
                    / "stm32_firmware_platform.json"
                ),
            )

            with patch.object(
                BranchFirmwareService,
                "_read_commit_sha",
                return_value=commit_sha,
            ):
                with self.assertRaises(ValueError) as error:
                    service.prepare_branch_firmware(
                        owner="example",
                        repository="firmware",
                        branch="fixed-led",
                        expected_commit_sha=commit_sha,
                        destination_root=Path(temp_dir) / "branches",
                    )

        message = str(error.exception)
        self.assertIn("MCU from .ioc: STM32F103RBT6", message)
        self.assertIn("CubeMX file version: 6", message)
        self.assertIn("STM32CubeMX version: 6.18.1", message)
        self.assertIn("Linker Flash: 0x08000000 through 0x08020000", message)
        self.assertIn(
            "Linker Flash does not match one protected application region",
            message,
        )
        self.assertIn("firmware.json", message)
        self.assertIn("firmware.json.sig", message)
        self.assertIn("No prebuilt ELF or BIN", message)
        self.assertIn("no Flash operation was performed", message)


if __name__ == "__main__":
    unittest.main(verbosity=2)
