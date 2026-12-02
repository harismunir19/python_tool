import hashlib
import json
import tempfile
import unittest

from pathlib import Path

from managers.uart_deployment_manager import UARTDeploymentManager


class TestUARTDeploymentManager(unittest.TestCase):

    def test_release_package_does_not_require_linker_script(self):
        project_root = Path(__file__).resolve().parents[1]
        example_manifest = (
            project_root
            / "config"
            / "firmware_manifest.example.json"
        )
        manifest = json.loads(
            example_manifest.read_text(encoding="utf-8-sig")
        )
        firmware_data = b"validated release firmware"

        with tempfile.TemporaryDirectory() as temp_dir:
            package_root = Path(temp_dir)
            firmware_path = (
                package_root
                / manifest["firmware"]["file"]
            )
            firmware_path.parent.mkdir(parents=True)
            firmware_path.write_bytes(firmware_data)
            manifest["firmware"]["sha256"] = hashlib.sha256(
                firmware_data
            ).hexdigest()

            manifest_path = package_root / "firmware_manifest.json"
            manifest_path.write_text(
                json.dumps(manifest),
                encoding="utf-8",
            )

            validated = UARTDeploymentManager._load_and_validate_package({
                "manifest_path": manifest_path,
                "firmware_path": firmware_path,
                "flash_slot": "FW1",
                "bootloader_command": "U",
            })

        self.assertEqual(validated["firmware"], firmware_data)
        self.assertEqual(validated["slot"], "FW1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
