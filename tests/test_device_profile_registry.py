import tempfile
import unittest

from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from services.device_profile_registry import DeviceProfileRegistry
from services.stlink_probe_service import (
    STLinkProbeError,
    STLinkProbeService,
)


class TestDeviceProfileRegistry(unittest.TestCase):

    def test_resolves_current_profile_and_matching_memory_policy(self):
        project_root = Path(__file__).resolve().parents[1]
        registry = DeviceProfileRegistry(
            profile_directory=project_root / "profiles" / "stm32",
            policy_directory=project_root / "profiles" / "platforms",
        )

        result = registry.resolve("0x410", 128 * 1024)

        self.assertTrue(result.supported)
        self.assertEqual(result.profile.part_number, "STM32F103RBT6")
        self.assertEqual(
            result.policy_path.name,
            "stm32_firmware_platform.json",
        )

    def test_unknown_device_remains_identification_only(self):
        project_root = Path(__file__).resolve().parents[1]
        registry = DeviceProfileRegistry(
            profile_directory=project_root / "profiles" / "stm32",
            policy_directory=project_root / "profiles" / "platforms",
        )

        result = registry.resolve("0x999", 128 * 1024)

        self.assertFalse(result.supported)
        self.assertIn("programming is blocked", result.message)

    def test_flash_capacity_must_match_profile(self):
        project_root = Path(__file__).resolve().parents[1]
        registry = DeviceProfileRegistry(
            profile_directory=project_root / "profiles" / "stm32",
            policy_directory=project_root / "profiles" / "platforms",
        )

        result = registry.resolve("0x410", 64 * 1024)

        self.assertFalse(result.supported)


class TestSTLinkTargetIdentification(unittest.TestCase):

    def test_parses_device_id_name_and_nvm_capacity(self):
        service = STLinkProbeService()
        output = (
            "Device ID : 0x410\n"
            "Device name : STM32F101/F102/F103 Medium-density\n"
            "NVM size : 128 KBytes\n"
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            cli_path = Path(temp_dir) / "STM32_Programmer_CLI.exe"
            cli_path.write_bytes(b"test")
            response = SimpleNamespace(
                returncode=0,
                stdout=output,
                stderr="",
            )
            with patch(
                "services.stlink_probe_service.subprocess.run",
                return_value=response,
            ) as run:
                identity = service.identify_target(
                    cli_path,
                    "066EFF574857847167034233",
                )

        self.assertEqual(identity["device_id"], "0x410")
        self.assertEqual(
            identity["device_name"],
            "STM32F101/F102/F103 Medium-density",
        )
        self.assertEqual(identity["flash_size_bytes"], 128 * 1024)
        self.assertIn("port=SWD sn=066EFF574857847167034233", run.call_args.args[0])
        self.assertNotIn("-w", run.call_args.args[0])

    def test_missing_device_id_blocks_identification(self):
        service = STLinkProbeService()
        with tempfile.TemporaryDirectory() as temp_dir:
            cli_path = Path(temp_dir) / "STM32_Programmer_CLI.exe"
            cli_path.write_bytes(b"test")
            response = SimpleNamespace(
                returncode=0,
                stdout="ST-LINK connected",
                stderr="",
            )
            with patch(
                "services.stlink_probe_service.subprocess.run",
                return_value=response,
            ):
                with self.assertRaisesRegex(
                    STLinkProbeError,
                    "did not report a device ID",
                ):
                    service.identify_target(cli_path, "STLINK123")


if __name__ == "__main__":
    unittest.main(verbosity=2)
