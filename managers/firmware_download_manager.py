
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

from pathlib import Path, PurePosixPath, PureWindowsPath

from managers.github_manager import GitHubManager
from managers.manifest_validator import ManifestValidator


class FirmwareDownloadManager:
    """
    Downloads firmware release packages from GitHub.

    Responsibilities:
        - Retrieve firmware manifests from a release tag.
        - Match firmware binaries with release assets.
        - Download firmware binaries safely.
        - Preserve the manifest directory structure.
        - Verify downloaded file sizes.
        - Run ManifestValidator before accepting a package.

    This class does not perform UART flashing.
    """

    DOWNLOAD_TIMEOUT = 60
    DOWNLOAD_CHUNK_SIZE = 8192

    def __init__(self, github_manager=None):
        self.github_manager = (
            github_manager
            if github_manager is not None
            else GitHubManager()
        )

    # --------------------------------------------------
    # General validation helpers
    # --------------------------------------------------

    @staticmethod
    def _validate_release(release):
        if not isinstance(release, dict):
            raise ValueError("Invalid GitHub release information.")

        tag = release.get("tag_name")

        if not isinstance(tag, str) or not tag.strip():
            raise ValueError("GitHub release tag is missing.")

        assets = release.get("assets")

        if not isinstance(assets, list):
            raise ValueError("GitHub release assets are invalid.")

        return tag.strip(), assets

    @staticmethod
    def _safe_directory_name(value):
        """
        Convert a release tag or firmware name into a safe directory name.
        """
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Directory name cannot be empty.")

        value = value.strip()

        if value in (".", ".."):
            raise ValueError("Invalid directory name.")

        if not re.fullmatch(r"[A-Za-z0-9._-]+", value):
            raise ValueError(
                "Directory name contains unsupported characters."
            )

        return value

    @staticmethod
    def _safe_relative_path(value, field_name):
        """
        Validate a manifest-provided relative path.

        Both POSIX and Windows absolute paths are rejected.
        """
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                f"{field_name} must be a non-empty relative path."
            )

        value = value.strip()

        if "\\" in value:
            raise ValueError(
                f"{field_name} must use forward-slash separators."
            )

        windows_path = PureWindowsPath(value)

        if windows_path.is_absolute() or windows_path.drive:
            raise ValueError(
                f"{field_name} must not be an absolute path."
            )

        if value.startswith("/"):
            raise ValueError(
                f"{field_name} must not be an absolute path."
            )

        path = PurePosixPath(value)

        if any(part in ("", ".", "..") for part in value.split("/")):
            if value != ".":
                raise ValueError(
                    f"{field_name} contains an unsafe path component."
                )

        return path

    @staticmethod
    def _resolve_inside(base_directory, relative_path):
        """
        Resolve a relative path and ensure it remains inside base_directory.
        """
        base_directory = Path(base_directory).resolve()

        target = (
            base_directory / Path(*relative_path.parts)
        ).resolve()

        try:
            target.relative_to(base_directory)

        except ValueError as error:
            raise ValueError(
                "Requested path escapes the download directory."
            ) from error

        return target

    @staticmethod
    def _atomic_write_text(destination, content):
        """
        Save text through a temporary file and atomic replacement.
        """
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)

        temporary_path = destination.with_name(
            destination.name + ".part"
        )

        try:
            with temporary_path.open(
                "w",
                encoding="utf-8"
            ) as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())

            os.replace(temporary_path, destination)

        finally:
            if temporary_path.exists():
                temporary_path.unlink()

    # --------------------------------------------------
    # GitHub release asset handling
    # --------------------------------------------------

    @staticmethod
    def _find_release_asset(assets, expected_filename):
        """
        Find exactly one uploaded release asset by filename.
        """
        matches = [
            asset
            for asset in assets
            if isinstance(asset, dict)
            and asset.get("name") == expected_filename
        ]

        if not matches:
            raise RuntimeError(
                f"Firmware asset not found in release: "
                f"{expected_filename}"
            )

        if len(matches) > 1:
            raise RuntimeError(
                f"Multiple release assets have the name: "
                f"{expected_filename}"
            )

        asset = matches[0]

        if asset.get("state") != "uploaded":
            raise RuntimeError(
                f"Firmware asset is not fully uploaded: "
                f"{expected_filename}"
            )

        size = asset.get("size")

        if (
            isinstance(size, bool)
            or not isinstance(size, int)
            or size <= 0
        ):
            raise RuntimeError(
                f"Invalid release asset size: {expected_filename}"
            )

        download_url = asset.get("browser_download_url")

        if not isinstance(download_url, str):
            raise RuntimeError(
                f"Missing download URL: {expected_filename}"
            )

        parsed_url = urllib.parse.urlparse(download_url)

        if (
            parsed_url.scheme != "https"
            or parsed_url.hostname != "github.com"
        ):
            raise RuntimeError(
                "Unexpected GitHub release asset download URL."
            )

        return asset

    # --------------------------------------------------
    # Firmware binary download
    # --------------------------------------------------

    def _download_asset(
        self,
        asset,
        destination,
        progress_callback=None
    ):
        """
        Download one release asset into a temporary file.

        The final filename is only created after the complete
        download has been received successfully.
        """
        destination = Path(destination)

        destination.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        temporary_path = destination.with_name(
            destination.name + ".part"
        )

        expected_size = asset["size"]
        download_url = asset["browser_download_url"]

        headers = {
            "User-Agent": "STM32-Firmware-Manager",
            "Accept": "application/octet-stream"
        }

        token = getattr(
            self.github_manager,
            "token",
            None
        )

        if token:
            headers["Authorization"] = f"Bearer {token}"

        request = urllib.request.Request(
            download_url,
            headers=headers
        )

        downloaded_size = 0

        try:
            with urllib.request.urlopen(
                request,
                timeout=self.DOWNLOAD_TIMEOUT
            ) as response:

                final_url = urllib.parse.urlparse(response.geturl())

                allowed_hosts = {
                    "github.com",
                    "release-assets.githubusercontent.com"
                }

                if (
                    final_url.scheme != "https"
                    or final_url.hostname not in allowed_hosts
                ):
                    raise RuntimeError(
                        "Unexpected host in firmware download redirect."
                    )

                with temporary_path.open("wb") as output:

                    while True:
                        chunk = response.read(
                            self.DOWNLOAD_CHUNK_SIZE
                        )

                        if not chunk:
                            break

                        downloaded_size += len(chunk)

                        if downloaded_size > expected_size:
                            raise RuntimeError(
                                "Downloaded firmware exceeds "
                                "the expected release asset size."
                            )

                        output.write(chunk)

                        if progress_callback is not None:
                            progress_callback(
                                downloaded_size,
                                expected_size
                            )

                    output.flush()
                    os.fsync(output.fileno())

            if downloaded_size != expected_size:
                raise RuntimeError(
                    "Downloaded firmware size does not match "
                    "the GitHub release asset size."
                )

            os.replace(
                temporary_path,
                destination
            )

            return destination

        except urllib.error.HTTPError as error:
            message = error.read().decode(
                "utf-8",
                errors="replace"
            )

            raise RuntimeError(
                f"Firmware download failed with HTTP "
                f"{error.code}: {message}"
            ) from error

        except urllib.error.URLError as error:
            raise RuntimeError(
                f"Firmware download connection failed: "
                f"{error.reason}"
            ) from error

        finally:
            if temporary_path.exists():
                temporary_path.unlink()

    # --------------------------------------------------
    # Download one firmware package
    # --------------------------------------------------

    def download_firmware(
        self,
        owner,
        repository,
        release,
        firmware_directory,
        destination_root,
        progress_callback=None
    ):
        """
        Download and validate one firmware package.

        Example:
            download_firmware(
                owner="harismunir19",
                repository="STM32F103RBT6_Projects",
                release=release,
                firmware_directory="FW1_LED",
                destination_root="downloads"
            )

        Returns:
            Dictionary containing:
                firmware_name
                release_tag
                manifest_path
                firmware_path
                firmware_size
                validation_status
        """

        # ----------------------------------------------
        # 1. Validate release
        # ----------------------------------------------

        release_tag, assets = self._validate_release(release)

        release_tag = self._safe_directory_name(
            release_tag
        )

        firmware_directory = self._safe_directory_name(
            firmware_directory
        )

        destination_root = Path(destination_root).resolve()

        # ----------------------------------------------
        # 2. Retrieve manifest from exact release tag
        # ----------------------------------------------

        manifest = self.github_manager.get_firmware_manifest(
            owner,
            repository,
            release_tag,
            firmware_directory
        )

        # ----------------------------------------------
        # 3. Validate manifest configuration
        # ----------------------------------------------

        valid, errors = ManifestValidator.validate_data(
            manifest
        )

        if not valid:
            raise RuntimeError(
                "Firmware manifest validation failed: "
                + "; ".join(errors)
            )

        # ----------------------------------------------
        # 4. Identify firmware file
        # ----------------------------------------------

        firmware_relative_path = self._safe_relative_path(
            manifest["firmware"]["file"],
            "Firmware file path"
        )

        firmware_filename = firmware_relative_path.name

        if not firmware_filename:
            raise RuntimeError(
                "Firmware filename is missing from the manifest."
            )

        # ----------------------------------------------
        # 5. Find matching GitHub release asset
        # ----------------------------------------------

        asset = self._find_release_asset(
            assets,
            firmware_filename
        )

        maximum_size = manifest["flash"]["maximum_size"]

        if asset["size"] > maximum_size:
            raise RuntimeError(
                "Release asset exceeds the firmware flash slot capacity."
            )

        # ----------------------------------------------
        # 6. Prepare package directories
        # ----------------------------------------------

        package_directory = (
            destination_root
            / release_tag
            / firmware_directory
        )

        package_directory.mkdir(
            parents=True,
            exist_ok=True
        )

        project_path_value = manifest["build"]["project_path"]

        project_relative_path = self._safe_relative_path(
            project_path_value,
            "Project path"
        )

        if project_path_value == ".":
            project_directory = package_directory

        else:
            project_directory = self._resolve_inside(
                package_directory,
                project_relative_path
            )

        firmware_path = self._resolve_inside(
            project_directory,
            firmware_relative_path
        )

        manifest_path = (
            package_directory / "firmware_manifest.json"
        )

        # ----------------------------------------------
        # 7. Save manifest
        # ----------------------------------------------

        manifest_content = json.dumps(
            manifest,
            indent=4,
            ensure_ascii=False
        )

        self._atomic_write_text(
            manifest_path,
            manifest_content
        )

        # ----------------------------------------------
        # 8. Download firmware binary
        # ----------------------------------------------

        self._download_asset(
            asset,
            firmware_path,
            progress_callback
        )

        # ----------------------------------------------
        # 9. Validate downloaded package
        # ----------------------------------------------

        valid, errors = ManifestValidator.validate(
            manifest_path
        )

        if not valid:
            raise RuntimeError(
                "Downloaded firmware validation failed: "
                + "; ".join(errors)
            )

        # ----------------------------------------------
        # 10. Return successful package information
        # ----------------------------------------------

        return {
            "firmware_name": manifest["name"],
            "firmware_id": manifest["firmware_id"],
            "version": manifest["version"],
            "release_tag": release_tag,
            "manifest_path": manifest_path,
            "firmware_path": firmware_path,
            "firmware_size": firmware_path.stat().st_size,
            "flash_slot": manifest["flash"]["slot"],
            "start_address": manifest["flash"]["start_address"],
            "bootloader_command": manifest["bootloader"]["command"],
            "validation_status": True
        }

    # --------------------------------------------------
    # Download multiple firmware packages
    # --------------------------------------------------

    def download_release(
        self,
        owner,
        repository,
        release,
        firmware_projects,
        destination_root
    ):
        """
        Download multiple firmware packages from one release.

        firmware_projects example:
            {
                "FW1_LED": "FW1_LED",
                "FW2_LED": "FW2_LED"
            }

        Returns a list of successful package information.
        """
        if not isinstance(firmware_projects, dict):
            raise ValueError(
                "Firmware projects must be provided as a dictionary."
            )

        if not firmware_projects:
            raise ValueError(
                "At least one firmware project must be selected."
            )

        results = []

        for firmware_name, firmware_directory in firmware_projects.items():

            print(
                f"\nDownloading firmware: {firmware_name}"
            )

            result = self.download_firmware(
                owner=owner,
                repository=repository,
                release=release,
                firmware_directory=firmware_directory,
                destination_root=destination_root
            )

            results.append(result)

            print(
                f"Validation passed: {firmware_name}"
            )

        return results


# ==================================================
# Direct execution / standalone test
# ==================================================

if __name__ == "__main__":

    OWNER = "harismunir19"
    REPOSITORY = "STM32F103RBT6_Projects"

    FIRMWARE_PROJECTS = {
        "FW1_LED": "FW1_LED",
        "FW2_LED": "FW2_LED"
    }

    DOWNLOAD_DIRECTORY = (
        Path(__file__).resolve().parent.parent
        / "downloads"
    )

    manager = FirmwareDownloadManager()

    try:
        print("Retrieving latest GitHub release...")

        release = manager.github_manager.get_latest_release(
            OWNER,
            REPOSITORY
        )

        print(
            f"Release selected: {release.get('tag_name')}"
        )

        results = manager.download_release(
            owner=OWNER,
            repository=REPOSITORY,
            release=release,
            firmware_projects=FIRMWARE_PROJECTS,
            destination_root=DOWNLOAD_DIRECTORY
        )

        print("\nFirmware download summary")
        print("=========================")

        for result in results:
            print(f"\nFirmware : {result['firmware_name']}")
            print(f"Version  : {result['version']}")
            print(f"Slot     : {result['flash_slot']}")
            print(f"Size     : {result['firmware_size']} bytes")
            print(f"Binary   : {result['firmware_path']}")
            print(f"Manifest : {result['manifest_path']}")
            print("Validation: PASSED")

        print("\nAll selected firmware packages are ready.")

    except (RuntimeError, ValueError, OSError) as error:
        print(f"\nERROR: {error}")
