import tempfile
import unittest

from pathlib import Path

from managers.firmware_discovery import FirmwareDiscovery


class TestFirmwareDiscovery(unittest.TestCase):

    def test_inspects_project_metadata_and_reports_missing_deployment_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            project_root = Path(temp_dir)
            project_directory = project_root / "Projects" / "fixed_led"
            project_directory.mkdir(parents=True)
            (project_directory / "fixed_led.ioc").write_text(
                "File.Version=6\n"
                "MxCube.Version=6.18.1\n"
                "Mcu.CPN=STM32F103RBT6\n",
                encoding="utf-8",
            )
            (project_directory / ".project").write_text(
                "<?xml version='1.0'?>"
                "<projectDescription><name>fixed_led</name>"
                "</projectDescription>",
                encoding="utf-8",
            )
            (project_directory / ".cproject").write_text(
                "<?xml version='1.0'?>"
                "<cproject><storageModule name='Debug'/>"
                "<storageModule name='Release'/></cproject>",
                encoding="utf-8",
            )
            (project_directory / "STM32F103RBTX_FLASH.ld").write_text(
                "MEMORY\n{\n"
                "  FLASH (rx) : ORIGIN = 0x08000000, LENGTH = 128K\n"
                "}\n",
                encoding="utf-8",
            )

            report = FirmwareDiscovery.inspect_project_root(project_root)

        self.assertEqual(report["project_path"], "Projects/fixed_led")
        self.assertEqual(report["metadata"]["mcu"], "STM32F103RBT6")
        self.assertEqual(report["metadata"]["project_name"], "fixed_led")
        self.assertEqual(
            report["metadata"]["build_configurations"],
            ["Debug", "Release"],
        )
        self.assertEqual(
            report["metadata"]["linker_flash"]["start_address"],
            0x08000000,
        )
        self.assertEqual(
            report["metadata"]["linker_flash"]["end_address_exclusive"],
            0x08020000,
        )
        self.assertEqual(
            report["missing_required_files"],
            ["firmware.json", "firmware.json.sig"],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
