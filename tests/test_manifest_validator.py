
import json
import unittest
import hashlib
import tempfile
from pathlib import Path

from managers.manifest_validator import ManifestValidator


class TestManifestValidator(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.project_root = Path(__file__).resolve().parents[1]
        cls.example_path = (
            cls.project_root
            / "config"
            / "firmware_manifest.example.json"
        )

    def load_valid_manifest(self):
        with self.example_path.open(
            "r",
            encoding="utf-8-sig"
        ) as file:
            return json.load(file)

    # ==========================================
    # Firmware test environment helper
    # ==========================================

    def create_firmware_test_environment(self, temp_dir):
        project_root = Path(temp_dir) / "project"
        project_root.mkdir()

        firmware_data = b"STM32_TEST_FIRMWARE"

        firmware_path = project_root / "firmware.bin"
        firmware_path.write_bytes(firmware_data)

        data = self.load_valid_manifest()

        linker_script_path = (
            project_root / data["build"]["linker_script"]
        )
        linker_script_path.parent.mkdir(parents=True, exist_ok=True)
        linker_script_path.write_text("", encoding="utf-8")

        data["build"]["project_path"] = "."
        data["firmware"]["file"] = "firmware.bin"
        data["firmware"]["sha256"] = hashlib.sha256(
            firmware_data
        ).hexdigest()

        manifest_path = project_root / "firmware_manifest.json"

        with manifest_path.open("w", encoding="utf-8") as file:
            json.dump(data, file)

        return project_root, firmware_path, manifest_path, data

    # ==========================================
    # Basic manifest validation tests
    # ==========================================

    def test_example_manifest_is_valid(self):
        data = self.load_valid_manifest()

        is_valid, errors = ManifestValidator.validate_data(data)

        self.assertTrue(is_valid, msg=str(errors))
        self.assertEqual(errors, [])

    def test_missing_required_field(self):
        data = self.load_valid_manifest()

        del data["firmware_id"]

        is_valid, errors = ManifestValidator.validate_data(data)

        self.assertFalse(is_valid)
        self.assertTrue(errors)

    def test_unsupported_schema_version(self):
        data = self.load_valid_manifest()

        data["schema_version"] = 99

        is_valid, errors = ManifestValidator.validate_data(data)

        self.assertFalse(is_valid)
        self.assertTrue(errors)

    def test_invalid_target_mcu(self):
        data = self.load_valid_manifest()

        data["target"]["mcu"] = "STM32F407"

        is_valid, errors = ManifestValidator.validate_data(data)

        self.assertFalse(is_valid)
        self.assertTrue(errors)

    def test_invalid_flash_slot(self):
        data = self.load_valid_manifest()

        data["flash"]["slot"] = "FW3"

        is_valid, errors = ManifestValidator.validate_data(data)

        self.assertFalse(is_valid)
        self.assertTrue(errors)

    def test_incorrect_flash_start_address(self):
        data = self.load_valid_manifest()

        data["flash"]["start_address"] = "0x08005000"

        is_valid, errors = ManifestValidator.validate_data(data)

        self.assertFalse(is_valid)
        self.assertTrue(errors)

    def test_unsupported_bootloader_protocol(self):
        data = self.load_valid_manifest()

        data["bootloader"]["protocol"] = "UNKNOWN_PROTOCOL"

        is_valid, errors = ManifestValidator.validate_data(data)

        self.assertFalse(is_valid)
        self.assertTrue(errors)

    def test_bootloader_section_must_be_dictionary(self):
        data = self.load_valid_manifest()

        data["bootloader"] = None

        # Invalid input should return validation errors,
        # not crash with AttributeError or another exception.
        is_valid, errors = ManifestValidator.validate_data(data)

        self.assertFalse(is_valid)
        self.assertTrue(errors)

    # ==========================================
    # Firmware metadata validation tests
    # ==========================================

    def test_firmware_section_must_be_dictionary(self):
        data = self.load_valid_manifest()

        data["firmware"] = None

        is_valid, errors = ManifestValidator.validate_data(data)

        self.assertFalse(is_valid)

        self.assertTrue(
            any(
                "Firmware configuration must be a JSON object" in error
                for error in errors
            )
        )

    def test_unsupported_firmware_format(self):
        data = self.load_valid_manifest()

        data["firmware"]["format"] = "hex"

        is_valid, errors = ManifestValidator.validate_data(data)

        self.assertFalse(is_valid)

        self.assertTrue(
            any(
                "Unsupported firmware format" in error
                for error in errors
            )
        )

    def test_invalid_sha256_length(self):
        data = self.load_valid_manifest()

        data["firmware"]["sha256"] = "123456"

        is_valid, errors = ManifestValidator.validate_data(data)

        self.assertFalse(is_valid)

        self.assertTrue(
            any(
                "Invalid SHA-256 hash" in error
                for error in errors
            )
        )

    def test_invalid_sha256_characters(self):
        data = self.load_valid_manifest()

        data["firmware"]["sha256"] = "Z" * 64

        is_valid, errors = ManifestValidator.validate_data(data)

        self.assertFalse(is_valid)

        self.assertTrue(
            any(
                "Invalid SHA-256 hash" in error
                for error in errors
            )
        )

    def test_empty_firmware_file_path(self):
        data = self.load_valid_manifest()

        data["firmware"]["file"] = ""

        is_valid, errors = ManifestValidator.validate_data(data)

        self.assertFalse(is_valid)

        self.assertTrue(
            any(
                "Firmware file path" in error
                for error in errors
            )
        )

    # ==========================================
    # Actual firmware binary validation tests
    # ==========================================

    def test_missing_firmware_binary(self):
        with tempfile.TemporaryDirectory() as temp_dir:

            _, firmware_path, manifest_path, _ = (
                self.create_firmware_test_environment(temp_dir)
            )

            firmware_path.unlink()

            is_valid, errors = ManifestValidator.validate(manifest_path)

            self.assertFalse(is_valid)
            self.assertTrue(errors)

    def test_empty_firmware_binary(self):
        with tempfile.TemporaryDirectory() as temp_dir:

            _, firmware_path, manifest_path, _ = (
                self.create_firmware_test_environment(temp_dir)
            )

            firmware_path.write_bytes(b"")

            is_valid, errors = ManifestValidator.validate(manifest_path)

            self.assertFalse(is_valid)
            self.assertTrue(errors)

    def test_oversized_firmware_binary(self):
        with tempfile.TemporaryDirectory() as temp_dir:

            _, firmware_path, manifest_path, data = (
                self.create_firmware_test_environment(temp_dir)
            )

            maximum_size = data["flash"]["maximum_size"]

            if isinstance(maximum_size, str):
                maximum_size = int(maximum_size, 0)

            oversized_data = b"A" * (maximum_size + 1)

            firmware_path.write_bytes(oversized_data)

            # Update the hash so this test specifically checks
            # the firmware size limit.
            data["firmware"]["sha256"] = hashlib.sha256(
                oversized_data
            ).hexdigest()

            with manifest_path.open("w", encoding="utf-8") as file:
                json.dump(data, file)

            is_valid, errors = ManifestValidator.validate(manifest_path)

            self.assertFalse(is_valid)
            self.assertTrue(errors)

    def test_firmware_sha256_mismatch(self):
        with tempfile.TemporaryDirectory() as temp_dir:

            _, firmware_path, manifest_path, _ = (
                self.create_firmware_test_environment(temp_dir)
            )

            # Change the binary without updating its manifest hash.
            firmware_path.write_bytes(b"MODIFIED_FIRMWARE_DATA")

            is_valid, errors = ManifestValidator.validate(manifest_path)

            self.assertFalse(is_valid)
            self.assertTrue(errors)

    def test_valid_firmware_binary(self):
        with tempfile.TemporaryDirectory() as temp_dir:

            _, _, manifest_path, _ = (
                self.create_firmware_test_environment(temp_dir)
            )

            is_valid, errors = ManifestValidator.validate(manifest_path)

            self.assertTrue(is_valid, msg=str(errors))
            self.assertEqual(errors, [])

    def test_firmware_path_must_be_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:

            _, firmware_path, manifest_path, _ = (
                self.create_firmware_test_environment(temp_dir)
            )

            # Replace the firmware file with a directory.
            firmware_path.unlink()
            firmware_path.mkdir()

            is_valid, errors = ManifestValidator.validate(manifest_path)

            self.assertFalse(is_valid)
            self.assertTrue(errors)


if __name__ == "__main__":
    unittest.main(verbosity=2)
