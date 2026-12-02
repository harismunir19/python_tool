
import io
import tempfile
import unittest
import urllib.error

from pathlib import Path
from unittest.mock import patch

from managers.firmware_download_manager import FirmwareDownloadManager


class FakeResponse:
    """Simulates an HTTP response without making a network request."""

    def __init__(
        self,
        content,
        url="https://release-assets.githubusercontent.com/test.bin"
    ):
        self.content = content
        self.url = url
        self.position = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def geturl(self):
        return self.url

    def read(self, size=-1):
        if size is None or size < 0:
            result = self.content[self.position:]
            self.position = len(self.content)
            return result

        result = self.content[
            self.position:self.position + size
        ]

        self.position += len(result)

        return result


class FakeGitHubManager:
    """Provides controlled GitHub responses for unit tests."""

    token = None

    def __init__(self, manifest=None):
        self.manifest = manifest

    def get_firmware_manifest(
        self,
        owner,
        repository,
        tag,
        firmware_directory
    ):
        return self.manifest


class TestFirmwareDownloadManager(unittest.TestCase):

    def setUp(self):
        self.manager = FirmwareDownloadManager(
            github_manager=FakeGitHubManager()
        )

        self.firmware_content = b"STM32_TEST_FIRMWARE"

        self.asset = {
            "name": "FW1_LED.bin",
            "size": len(self.firmware_content),
            "state": "uploaded",
            "browser_download_url": (
                "https://github.com/test/release/download/FW1_LED.bin"
            )
        }

    # --------------------------------------------------
    # Release validation
    # --------------------------------------------------

    def test_valid_release(self):
        release = {
            "tag_name": "v1.0.0",
            "assets": [self.asset]
        }

        tag, assets = self.manager._validate_release(release)

        self.assertEqual(tag, "v1.0.0")
        self.assertEqual(assets, [self.asset])

    def test_release_without_tag_fails(self):
        release = {
            "assets": [self.asset]
        }

        with self.assertRaises(ValueError):
            self.manager._validate_release(release)

    def test_release_with_invalid_assets_fails(self):
        release = {
            "tag_name": "v1.0.0",
            "assets": None
        }

        with self.assertRaises(ValueError):
            self.manager._validate_release(release)

    # --------------------------------------------------
    # Safe path validation
    # --------------------------------------------------

    def test_safe_relative_path(self):
        path = self.manager._safe_relative_path(
            "artifacts/FW1_LED.bin",
            "Firmware file path"
        )

        self.assertEqual(
            path.as_posix(),
            "artifacts/FW1_LED.bin"
        )

    def test_unsafe_relative_paths_are_rejected(self):
        unsafe_paths = [
            "../firmware.bin",
            "artifacts/../../firmware.bin",
            "/firmware.bin",
            "C:/firmware.bin",
            "artifacts\\firmware.bin"
        ]

        for path in unsafe_paths:
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    self.manager._safe_relative_path(
                        path,
                        "Firmware file path"
                    )

    def test_safe_directory_name(self):
        result = self.manager._safe_directory_name("v1.0.0")

        self.assertEqual(result, "v1.0.0")

    def test_unsafe_directory_name_is_rejected(self):
        unsafe_names = [
            "../firmware",
            "folder/name",
            "folder\\name",
            "..",
            "."
        ]

        for name in unsafe_names:
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    self.manager._safe_directory_name(name)

    # --------------------------------------------------
    # Release asset validation
    # --------------------------------------------------

    def test_find_existing_release_asset(self):
        result = self.manager._find_release_asset(
            [self.asset],
            "FW1_LED.bin"
        )

        self.assertEqual(result, self.asset)

    def test_missing_release_asset_fails(self):
        with self.assertRaises(RuntimeError):
            self.manager._find_release_asset(
                [self.asset],
                "FW2_LED.bin"
            )

    def test_duplicate_release_assets_fail(self):
        with self.assertRaises(RuntimeError):
            self.manager._find_release_asset(
                [self.asset, self.asset.copy()],
                "FW1_LED.bin"
            )

    def test_release_asset_with_invalid_size_fails(self):
        invalid_asset = self.asset.copy()
        invalid_asset["size"] = -1

        with self.assertRaises(RuntimeError):
            self.manager._find_release_asset(
                [invalid_asset],
                "FW1_LED.bin"
            )

    def test_release_asset_with_invalid_state_fails(self):
        invalid_asset = self.asset.copy()
        invalid_asset["state"] = "new"

        with self.assertRaises(RuntimeError):
            self.manager._find_release_asset(
                [invalid_asset],
                "FW1_LED.bin"
            )

    def test_release_asset_with_untrusted_url_fails(self):
        invalid_asset = self.asset.copy()
        invalid_asset["browser_download_url"] = (
            "https://example.com/firmware.bin"
        )

        with self.assertRaises(RuntimeError):
            self.manager._find_release_asset(
                [invalid_asset],
                "FW1_LED.bin"
            )

    # --------------------------------------------------
    # Binary download tests
    # --------------------------------------------------

    def test_successful_download(self):
        with tempfile.TemporaryDirectory() as directory:

            destination = Path(directory) / "FW1_LED.bin"

            response = FakeResponse(self.firmware_content)

            progress_updates = []

            with patch(
                "managers.firmware_download_manager.urllib.request.urlopen",
                return_value=response
            ):
                result = self.manager._download_asset(
                    self.asset,
                    destination,
                    lambda downloaded, expected: (
                        progress_updates.append(
                            (downloaded, expected)
                        )
                    )
                )

            self.assertEqual(result, destination)
            self.assertTrue(destination.exists())

            self.assertEqual(
                destination.read_bytes(),
                self.firmware_content
            )

            self.assertTrue(progress_updates)

            self.assertEqual(
                progress_updates[-1],
                (
                    len(self.firmware_content),
                    len(self.firmware_content)
                )
            )

    def test_incomplete_download_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:

            destination = Path(directory) / "FW1_LED.bin"

            response = FakeResponse(b"SHORT")

            with patch(
                "managers.firmware_download_manager.urllib.request.urlopen",
                return_value=response
            ):
                with self.assertRaises(RuntimeError):
                    self.manager._download_asset(
                        self.asset,
                        destination
                    )

            self.assertFalse(destination.exists())

            self.assertFalse(
                destination.with_name(
                    destination.name + ".part"
                ).exists()
            )

    def test_oversized_download_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:

            destination = Path(directory) / "FW1_LED.bin"

            oversized_content = (
                self.firmware_content + b"EXTRA_DATA"
            )

            response = FakeResponse(oversized_content)

            with patch(
                "managers.firmware_download_manager.urllib.request.urlopen",
                return_value=response
            ):
                with self.assertRaises(RuntimeError):
                    self.manager._download_asset(
                        self.asset,
                        destination
                    )

            self.assertFalse(destination.exists())

            self.assertFalse(
                destination.with_name(
                    destination.name + ".part"
                ).exists()
            )

    def test_untrusted_redirect_host_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:

            destination = Path(directory) / "FW1_LED.bin"

            response = FakeResponse(
                self.firmware_content,
                url="https://malicious.example/firmware.bin"
            )

            with patch(
                "managers.firmware_download_manager.urllib.request.urlopen",
                return_value=response
            ):
                with self.assertRaises(RuntimeError):
                    self.manager._download_asset(
                        self.asset,
                        destination
                    )

            self.assertFalse(destination.exists())

    def test_http_error_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:

            destination = Path(directory) / "FW1_LED.bin"

            error = urllib.error.HTTPError(
                url=self.asset["browser_download_url"],
                code=404,
                msg="Not Found",
                hdrs=None,
                fp=io.BytesIO(b"Asset not found")
            )

            with patch(
                "managers.firmware_download_manager.urllib.request.urlopen",
                side_effect=error
            ):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "HTTP 404"
                ):
                    self.manager._download_asset(
                        self.asset,
                        destination
                    )

            self.assertFalse(destination.exists())

    def test_network_error_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:

            destination = Path(directory) / "FW1_LED.bin"

            error = urllib.error.URLError("Connection timed out")

            with patch(
                "managers.firmware_download_manager.urllib.request.urlopen",
                side_effect=error
            ):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "connection failed"
                ):
                    self.manager._download_asset(
                        self.asset,
                        destination
                    )

            self.assertFalse(destination.exists())

    # --------------------------------------------------
    # Complete firmware package tests
    # --------------------------------------------------

    @staticmethod
    def create_valid_manifest():
        return {
            "name": "STM32F103RBT6 FW1 LED Firmware",
            "firmware_id": "FW1_LED",
            "version": "1.0.0",

            "build": {
                "project_path": "."
            },

            "firmware": {
                "file": "artifacts/FW1_LED.bin"
            },

            "flash": {
                "slot": "FW1",
                "start_address": "0x08004400",
                "maximum_size": 56320
            },

            "bootloader": {
                "command": "U"
            }
        }

    def test_successful_firmware_package_download(self):

        manifest = self.create_valid_manifest()

        fake_github = FakeGitHubManager(manifest)

        manager = FirmwareDownloadManager(fake_github)

        release = {
            "tag_name": "v1.0.0",
            "assets": [self.asset]
        }

        def fake_download(asset, destination, progress_callback=None):
            destination.parent.mkdir(
                parents=True,
                exist_ok=True
            )

            destination.write_bytes(
                self.firmware_content
            )

            return destination

        with tempfile.TemporaryDirectory() as directory:

            with patch(
                "managers.firmware_download_manager.ManifestValidator.validate_data",
                return_value=(True, [])
            ), patch(
                "managers.firmware_download_manager.ManifestValidator.validate",
                return_value=(True, [])
            ), patch.object(
                manager,
                "_download_asset",
                side_effect=fake_download
            ):

                result = manager.download_firmware(
                    owner="test-owner",
                    repository="test-repository",
                    release=release,
                    firmware_directory="FW1_LED",
                    destination_root=directory
                )

            self.assertTrue(result["validation_status"])

            self.assertEqual(
                result["firmware_size"],
                len(self.firmware_content)
            )

            self.assertEqual(
                result["flash_slot"],
                "FW1"
            )

            self.assertTrue(
                Path(result["firmware_path"]).exists()
            )

            self.assertTrue(
                Path(result["manifest_path"]).exists()
            )

    def test_invalid_manifest_stops_download(self):

        manifest = self.create_valid_manifest()

        fake_github = FakeGitHubManager(manifest)

        manager = FirmwareDownloadManager(fake_github)

        release = {
            "tag_name": "v1.0.0",
            "assets": [self.asset]
        }

        with tempfile.TemporaryDirectory() as directory:

            with patch(
                "managers.firmware_download_manager.ManifestValidator.validate_data",
                return_value=(
                    False,
                    ["Invalid firmware configuration"]
                )
            ), patch.object(
                manager,
                "_download_asset"
            ) as download_mock:

                with self.assertRaisesRegex(
                    RuntimeError,
                    "manifest validation failed"
                ):
                    manager.download_firmware(
                        owner="test-owner",
                        repository="test-repository",
                        release=release,
                        firmware_directory="FW1_LED",
                        destination_root=directory
                    )

                download_mock.assert_not_called()

    def test_sha256_validation_failure_is_rejected(self):

        manifest = self.create_valid_manifest()

        fake_github = FakeGitHubManager(manifest)

        manager = FirmwareDownloadManager(fake_github)

        release = {
            "tag_name": "v1.0.0",
            "assets": [self.asset]
        }

        def fake_download(asset, destination, progress_callback=None):
            destination.parent.mkdir(
                parents=True,
                exist_ok=True
            )

            destination.write_bytes(
                self.firmware_content
            )

            return destination

        with tempfile.TemporaryDirectory() as directory:

            with patch(
                "managers.firmware_download_manager.ManifestValidator.validate_data",
                return_value=(True, [])
            ), patch(
                "managers.firmware_download_manager.ManifestValidator.validate",
                return_value=(
                    False,
                    ["SHA-256 hash mismatch"]
                )
            ), patch.object(
                manager,
                "_download_asset",
                side_effect=fake_download
            ):

                with self.assertRaisesRegex(
                    RuntimeError,
                    "Downloaded firmware validation failed"
                ):
                    manager.download_firmware(
                        owner="test-owner",
                        repository="test-repository",
                        release=release,
                        firmware_directory="FW1_LED",
                        destination_root=directory
                    )


if __name__ == "__main__":
    unittest.main()
