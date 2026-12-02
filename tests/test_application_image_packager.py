import struct
import tempfile
import unittest
import zlib

from pathlib import Path
from types import SimpleNamespace

from managers.firmware_manager import FirmwareManager, FirmwareSegment
from models.device_profile import DeviceProfile
from services.application_image_packager import (
    ApplicationImagePackager,
)
from services.firmware_validation_service import FirmwareValidationService
from services.memory_policy import MemoryPolicy


class TestApplicationImagePackager(unittest.TestCase):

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

    def test_builds_bootloader_header_and_crc_checked_hex(self):
        code = struct.pack(
            "<II",
            0x20005000,
            0x08004409,
        ) + b"\x11\x22\x33\x44\x55\x66\x77\x88"
        inspection = SimpleNamespace(
            segments=(
                FirmwareSegment(
                    start_address=0x08004400,
                    data=code,
                ),
            ),
        )
        destination = self.policy.get_allowed_region("application-a")
        header_region = self.policy.get_allowed_region(
            "application-a-header"
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            output_path = Path(temp_dir) / "application.hex"
            metadata = ApplicationImagePackager.build(
                inspection=inspection,
                destination_name="application-a",
                destination=destination,
                header_region=header_region,
                device=self.device,
                generation=9,
                output_path=output_path,
            )

            packaged = FirmwareManager().inspect(output_path)
            report = FirmwareValidationService().validate_file(
                firmware_path=output_path,
                device=self.device,
                policy=self.policy,
                destination_name="application-a",
                additional_allowed_ranges=(header_region,),
            )

        self.assertTrue(report.success, msg=str(report.validation.errors))
        self.assertEqual(len(packaged.segments), 2)
        self.assertEqual(packaged.segments[0].start_address, 0x08004000)
        self.assertEqual(packaged.segments[1].start_address, 0x08004400)

        header = ApplicationImagePackager.HEADER_STRUCT.unpack(
            packaged.segments[0].data
        )
        self.assertEqual(header[0], ApplicationImagePackager.HEADER_MAGIC)
        self.assertEqual(header[1], 1)
        self.assertEqual(header[2], 1)
        self.assertEqual(header[3], len(code))
        self.assertEqual(header[4], zlib.crc32(code) & 0xFFFFFFFF)
        self.assertEqual(header[5], 9)
        self.assertEqual(metadata["image_crc32"], header[4])

    def test_rejects_application_with_invalid_vector_table(self):
        inspection = SimpleNamespace(
            segments=(
                FirmwareSegment(
                    start_address=0x08004400,
                    data=struct.pack(
                        "<II",
                        0x10000000,
                        0x08004409,
                    ),
                ),
            ),
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            with self.assertRaisesRegex(
                ValueError,
                "Invalid application stack pointer",
            ):
                ApplicationImagePackager.build(
                    inspection=inspection,
                    destination_name="application-a",
                    destination=self.policy.get_allowed_region(
                        "application-a"
                    ),
                    header_region=self.policy.get_allowed_region(
                        "application-a-header"
                    ),
                    device=self.device,
                    generation=1,
                    output_path=Path(temp_dir) / "application.hex",
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
