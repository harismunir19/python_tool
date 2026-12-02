import hashlib
import struct
import tempfile
import unittest
import zlib

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from managers.firmware_manager import FirmwareSegment
from models.device_profile import DeviceProfile
from services.application_image_packager import (
    ApplicationImagePackager,
)
from services.firmware_validation_service import FirmwareValidationService
from services.memory_policy import MemoryPolicy
from services.swd_flash_service import (
    SWDFlashError,
    SWDFlashService,
)


class TestSWDFlashService(unittest.TestCase):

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

    def _create_service(self, device_id="0x410", write_code=0):
        firmware_data = b"validated ELF"
        firmware_hash = hashlib.sha256(firmware_data).hexdigest()
        validator = Mock()
        validator.validate_file.return_value = SimpleNamespace(
            success=True,
            inspection=SimpleNamespace(
                image=SimpleNamespace(sha256=firmware_hash),
            ),
            validation=SimpleNamespace(errors=()),
        )
        runner = Mock(side_effect=[
            SimpleNamespace(
                returncode=0,
                stdout=f"Device ID : {device_id}",
                stderr="",
            ),
            SimpleNamespace(
                returncode=write_code,
                stdout="Verify OK",
                stderr="",
            ),
        ])
        return (
            firmware_data,
            validator,
            runner,
            SWDFlashService(
                firmware_validation_service=validator,
                runner=runner,
            ),
        )

    def test_programming_checks_identity_and_verifies_without_mass_erase(self):
        firmware_data, validator, runner, service = self._create_service()

        with tempfile.TemporaryDirectory() as temp_dir:
            firmware_path = Path(temp_dir) / "firmware.elf"
            cli_path = Path(temp_dir) / "STM32_Programmer_CLI.exe"
            firmware_path.write_bytes(firmware_data)
            cli_path.write_bytes(b"test executable")

            result = service.flash(
                firmware_path=firmware_path,
                destination_name="bootloader",
                device=self.device,
                policy=self.policy,
                probe_serial="066EFF574857847167034233",
                programmer_cli=cli_path,
            )

        self.assertEqual(result["verification"], "passed")
        self.assertEqual(result["device_id"], "0x410")
        self.assertEqual(runner.call_count, 2)
        validator.validate_file.assert_called_once()

        write_command = runner.call_args_list[1].args[0]
        self.assertIn("-w", write_command)
        self.assertIn("-v", write_command)
        self.assertIn("-rst", write_command)
        self.assertNotIn("-e", write_command)
        self.assertIn(
            "port=SWD sn=066EFF574857847167034233",
            write_command,
        )

    def test_wrong_device_id_prevents_any_write(self):
        firmware_data, _, runner, service = self._create_service(
            device_id="0x999",
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            firmware_path = Path(temp_dir) / "firmware.elf"
            cli_path = Path(temp_dir) / "STM32_Programmer_CLI.exe"
            firmware_path.write_bytes(firmware_data)
            cli_path.write_bytes(b"test executable")

            with self.assertRaisesRegex(SWDFlashError, "Wrong MCU detected"):
                service.flash(
                    firmware_path=firmware_path,
                    destination_name="bootloader",
                    device=self.device,
                    policy=self.policy,
                    probe_serial="066EFF574857847167034233",
                    programmer_cli=cli_path,
                )

        self.assertEqual(runner.call_count, 1)

    def test_memory_validation_failure_prevents_cli_connection(self):
        firmware_data, validator, runner, service = self._create_service()
        validator.validate_file.return_value.success = False
        validator.validate_file.return_value.validation.errors = (
            "firmware is outside the selected Flash region",
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            firmware_path = Path(temp_dir) / "firmware.elf"
            cli_path = Path(temp_dir) / "STM32_Programmer_CLI.exe"
            firmware_path.write_bytes(firmware_data)
            cli_path.write_bytes(b"test executable")

            with self.assertRaisesRegex(
                SWDFlashError,
                "memory validation failed",
            ):
                service.flash(
                    firmware_path=firmware_path,
                    destination_name="bootloader",
                    device=self.device,
                    policy=self.policy,
                    probe_serial="066EFF574857847167034233",
                    programmer_cli=cli_path,
                )

        runner.assert_not_called()

    def test_application_flash_adds_header_and_increments_generation(self):
        project_root = Path(__file__).resolve().parents[1]
        code = struct.pack(
            "<II",
            0x20005000,
            0x08004409,
        ) + b"\x11\x22\x33\x44\x55\x66\x77\x88"
        firmware_data = b"ELF source fixture"
        source_hash = hashlib.sha256(firmware_data).hexdigest()
        source_report = SimpleNamespace(
            success=True,
            inspection=SimpleNamespace(
                image=SimpleNamespace(sha256=source_hash),
                segments=(
                    FirmwareSegment(
                        start_address=0x08004400,
                        data=code,
                    ),
                ),
            ),
            validation=SimpleNamespace(errors=()),
        )

        class ApplicationValidator:

            def __init__(self):
                self.calls = []
                self.hex_validator = FirmwareValidationService()

            def validate_file(self, **arguments):
                self.calls.append(arguments)
                if Path(arguments["firmware_path"]).suffix == ".elf":
                    return source_report
                return self.hex_validator.validate_file(**arguments)

        validator = ApplicationValidator()
        write_commands = []

        def runner(command, **_kwargs):
            if "--upload" in command:
                address = int(
                    command[command.index("--upload") + 1],
                    0,
                )
                slot_id = 1 if address == 0x08004000 else 2
                generation = 7 if slot_id == 1 else 8
                header = ApplicationImagePackager.HEADER_STRUCT.pack(
                    ApplicationImagePackager.HEADER_MAGIC,
                    ApplicationImagePackager.HEADER_VERSION,
                    slot_id,
                    16,
                    zlib.crc32(code) & 0xFFFFFFFF,
                    generation,
                    0,
                    0,
                    0,
                )
                Path(command[-1]).write_bytes(header)
                return SimpleNamespace(
                    returncode=0,
                    stdout="",
                    stderr="",
                )

            if "-w" in command:
                write_commands.append(list(command))
                return SimpleNamespace(
                    returncode=0,
                    stdout="Verify OK",
                    stderr="",
                )

            return SimpleNamespace(
                returncode=0,
                stdout="Device ID : 0x410",
                stderr="",
            )

        service = SWDFlashService(
            firmware_validation_service=validator,
            runner=runner,
        )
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

        with tempfile.TemporaryDirectory() as temp_dir:
            firmware_path = Path(temp_dir) / "firmware.elf"
            cli_path = Path(temp_dir) / "STM32_Programmer_CLI.exe"
            firmware_path.write_bytes(firmware_data)
            cli_path.write_bytes(b"test executable")

            result = service.flash(
                firmware_path=firmware_path,
                destination_name="application-a",
                device=device,
                policy=policy,
                probe_serial="066EFF574857847167034233",
                programmer_cli=cli_path,
            )

        self.assertEqual(len(validator.calls), 2)
        self.assertEqual(result["application_header"]["generation"], 9)
        self.assertEqual(result["application_header"]["image_crc32"],
                         zlib.crc32(code) & 0xFFFFFFFF)
        self.assertEqual(len(write_commands), 1)
        self.assertIn("-w", write_commands[0])
        packaged_path = write_commands[0][
            write_commands[0].index("-w") + 1
        ]
        self.assertTrue(packaged_path.endswith(".hex"))
        self.assertNotIn("-e", write_commands[0])

    def test_write_failure_is_reported_as_potentially_incomplete(self):
        firmware_data, _, _, service = self._create_service(write_code=1)

        with tempfile.TemporaryDirectory() as temp_dir:
            firmware_path = Path(temp_dir) / "firmware.elf"
            cli_path = Path(temp_dir) / "STM32_Programmer_CLI.exe"
            firmware_path.write_bytes(firmware_data)
            cli_path.write_bytes(b"test executable")

            with self.assertRaises(SWDFlashError) as context:
                service.flash(
                    firmware_path=firmware_path,
                    destination_name="bootloader",
                    device=self.device,
                    policy=self.policy,
                    probe_serial="066EFF574857847167034233",
                    programmer_cli=cli_path,
                )

        self.assertTrue(context.exception.flash_may_be_incomplete)


if __name__ == "__main__":
    unittest.main(verbosity=2)
