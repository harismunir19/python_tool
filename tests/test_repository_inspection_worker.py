import unittest

from unittest.mock import patch

from ui.main_window import (
    FetchFirmwareWorker,
    RepositoryInspectionWorker,
)


class TestRepositoryInspectionWorker(unittest.TestCase):

    def test_lists_all_branches_and_releases_with_flashable_mapping(self):
        branches = [
            {
                "name": "application-a",
                "commit": {"sha": "a" * 40},
            },
            {
                "name": "feature/led-pattern",
                "commit": {"sha": "b" * 40},
            },
        ]
        releases = [
            {
                "tag_name": "v1.0.0",
                "published_at": "2026-01-02T00:00:00Z",
            },
        ]
        results = []
        worker = RepositoryInspectionWorker("owner", "firmware")
        worker.succeeded.connect(results.append)

        with patch("ui.main_window.GitHubManager") as manager_type:
            manager = manager_type.return_value
            manager.get_branches.return_value = branches
            manager.get_releases.return_value = releases
            worker.run()

        self.assertEqual(len(results), 1)
        self.assertEqual(
            [branch["name"] for branch in results[0]["branches"]],
            ["application-a", "feature/led-pattern"],
        )
        self.assertTrue(results[0]["branches"][0]["flashable"])
        self.assertFalse(results[0]["branches"][1]["flashable"])
        self.assertTrue(results[0]["branches"][0]["inspectable"])
        self.assertTrue(results[0]["branches"][1]["inspectable"])
        self.assertEqual(
            [release["tag_name"] for release in results[0]["releases"]],
            ["v1.0.0"],
        )
        self.assertEqual(results[0]["errors"], {})

    def test_reports_available_source_when_the_other_endpoint_fails(self):
        results = []
        worker = RepositoryInspectionWorker("owner", "firmware")
        worker.succeeded.connect(results.append)

        with patch("ui.main_window.GitHubManager") as manager_type:
            manager = manager_type.return_value
            manager.get_branches.side_effect = RuntimeError("offline")
            manager.get_releases.return_value = []
            worker.run()

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["branches"], [])
        self.assertEqual(results[0]["releases"], [])
        self.assertEqual(results[0]["errors"], {"branches": "offline"})

    def test_release_worker_discovers_projects_from_bin_assets(self):
        release = {
            "tag_name": "v1.0.1",
            "assets": [
                {
                    "name": "FW1_LED.bin",
                    "size": 128,
                    "state": "uploaded",
                    "browser_download_url": (
                        "https://github.com/owner/repository/"
                        "releases/download/v1.0.1/FW1_LED.bin"
                    ),
                },
                {
                    "name": "FW2_LED.bin",
                    "size": 128,
                    "state": "uploaded",
                    "browser_download_url": (
                        "https://github.com/owner/repository/"
                        "releases/download/v1.0.1/FW2_LED.bin"
                    ),
                },
                {
                    "name": "release-notes.txt",
                    "size": 64,
                    "state": "uploaded",
                    "browser_download_url": (
                        "https://github.com/owner/repository/"
                        "releases/download/v1.0.1/release-notes.txt"
                    ),
                },
            ],
        }
        results = []
        worker = FetchFirmwareWorker("owner", "repository", release)
        worker.succeeded.connect(results.append)

        with patch("ui.main_window.GitHubManager") as manager_type, patch(
            "ui.main_window.ManifestValidator.validate_data",
            return_value=(True, []),
        ):
            manager = manager_type.return_value
            manager.get_firmware_manifest.side_effect = (
                lambda owner, repository, tag, project: {
                    "name": project,
                    "version": tag,
                    "firmware": {
                        "file": f"artifacts/{project}.bin",
                    },
                    "flash": {
                        "maximum_size": 1024,
                    },
                }
            )
            worker.run()

        self.assertEqual(len(results), 1)
        self.assertEqual(
            [
                package["firmware_directory"]
                for package in results[0]["packages"]
            ],
            ["FW1_LED", "FW2_LED"],
        )
        self.assertEqual(results[0]["errors"], [])

    def test_release_worker_marks_uart_layout_bin_for_swd_source_build(self):
        release = {
            "tag_name": "v1.0.1",
            "assets": [
                {
                    "name": "FW1_LED.bin",
                    "size": 128,
                    "state": "uploaded",
                    "browser_download_url": (
                        "https://github.com/owner/repository/"
                        "releases/download/v1.0.1/FW1_LED.bin"
                    ),
                },
            ],
        }
        results = []
        worker = FetchFirmwareWorker("owner", "repository", release)
        worker.succeeded.connect(results.append)

        with patch("ui.main_window.GitHubManager") as manager_type, patch(
            "ui.main_window.ManifestValidator.validate_data",
            return_value=(
                False,
                ["Flash start address does not match MemoryPolicy."],
            ),
        ), patch(
            "ui.main_window.RepositoryProjectBuildService.supports_swd_rebuild",
            return_value=True,
        ):
            manager = manager_type.return_value
            manager.get_firmware_manifest.return_value = {
                "name": "FW1_LED",
                "version": "1.0.1",
                "firmware": {"file": "artifacts/FW1_LED.bin"},
                "flash": {"maximum_size": 1024},
                "bootloader": {"protocol": "STM32_UART_V1"},
            }
            worker.run()

        self.assertEqual(len(results), 1)
        package = results[0]["packages"][0]
        self.assertTrue(package["requires_swd_build"])
        self.assertEqual(package["source_type"], "release")
        self.assertEqual(
            results[0]["warnings"],
            [
                "FW1_LED: the published BIN uses the UART Flash layout and "
                "cannot be flashed through ST-LINK; a source build is "
                "required."
            ],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
