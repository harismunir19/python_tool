import tempfile
import unittest

from pathlib import Path

from models.device_profile import DeviceProfile
from services.firmware_update_service import FirmwareUpdateService
from services.memory_policy import MemoryPolicy


class TestFirmwareUpdateService(unittest.TestCase):

    def test_elf_validation_does_not_receive_a_manual_load_address(self):
        project_root = Path(__file__).resolve().parents[1]
        device = DeviceProfile.load(
            project_root
            / "profiles"
            / "stm32"
            / "stm32f103rbt6.json"
        )
        policy = MemoryPolicy.load(
            project_root
            / "profiles"
            / "platforms"
            / "stm32_firmware_platform.json",
            device,
        )

        class CaptureValidationService:

            def __init__(self):
                self.arguments = None

            def validate_file(self, **arguments):
                self.arguments = arguments
                raise RuntimeError("Stop after capturing validation inputs.")

        validation_service = CaptureValidationService()
        update_service = FirmwareUpdateService(
            firmware_validation_service=validation_service,
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            firmware_path = Path(temp_dir) / "firmware.elf"
            firmware_path.write_bytes(b"ELF test")

            with self.assertLogs(
                "services.firmware_update_service",
                level="ERROR",
            ):
                result = update_service.prepare(
                    firmware_path=firmware_path,
                    device=device,
                    policy=policy,
                    destination_name="bootloader",
                    probe_serial="066EFF574857847167034233",
                )

        self.assertEqual(result.failed_stage, "firmware_validation")
        self.assertIsNotNone(validation_service.arguments)
        self.assertNotIn("load_address", validation_service.arguments)


if __name__ == "__main__":
    unittest.main(verbosity=2)
