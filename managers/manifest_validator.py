
import hashlib
import hmac
import json
import re

from pathlib import Path, PureWindowsPath

from models.device_profile import DeviceProfile
from services.memory_policy import MemoryPolicy


class ManifestValidator:
    """
    Validates STM32 firmware manifests and firmware binaries.

    Validation includes:
        - Manifest structure and required fields
        - Schema version
        - Device-profile MCU compatibility
        - Build configuration
        - Safe relative file paths
        - Memory-policy Flash destination validation
        - Bootloader protocol configuration
        - Firmware binary size
        - SHA-256 integrity verification

    Flash memory regions are obtained from MemoryPolicy.
    This class does not maintain independent Flash addresses.
    """

    SUPPORTED_SCHEMA_VERSION = 1

    SUPPORTED_ARCHITECTURE = "ARM Cortex-M3"
    SUPPORTED_BUILD_TOOL = "STM32CubeIDE"
    SUPPORTED_FIRMWARE_FORMAT = "bin"

    SUPPORTED_PROTOCOL = "STM32_UART_V1"
    SUPPORTED_BAUDRATE = 115200
    SUPPORTED_CHUNK_SIZE = 128
    SUPPORTED_CRC = "CRC32"

    # Preserve existing manifest slot names and bootloader commands.
    # Actual Flash addresses come exclusively from MemoryPolicy.
    FLASH_DESTINATIONS = {
        "FW1": {
            "region": "application-a",
            "command": "U",
        },
        "FW2": {
            "region": "application-b",
            "command": "V",
        },
    }

    ROOT_REQUIRED_FIELDS = (
        "schema_version",
        "firmware_id",
        "name",
        "version",
        "target",
        "build",
        "flash",
        "bootloader",
        "firmware",
    )

    DEFAULT_DEVICE_PROFILE = (
        Path(__file__).resolve().parent.parent
        / "profiles"
        / "stm32"
        / "stm32f103rbt6.json"
    )

    DEFAULT_MEMORY_POLICY = (
        Path(__file__).resolve().parent.parent
        / "profiles"
        / "platforms"
        / "stm32_firmware_platform.json"
    )

    # ---------------------------------------------------------
    # Basic validation helpers
    # ---------------------------------------------------------

    @staticmethod
    def _is_non_empty_string(value):
        return isinstance(value, str) and bool(value.strip())

    @staticmethod
    def _is_integer(value):
        """
        bool is a subclass of int in Python.
        Explicitly reject booleans when an integer is required.
        """
        return isinstance(value, int) and not isinstance(value, bool)

    @staticmethod
    def _validate_relative_path(
        value,
        field_name,
        allow_dot=False,
    ):
        """
        Validate a relative path independently of the host OS.

        Reject:
            - Absolute paths
            - Windows drive paths
            - UNC paths
            - Backslash separators
            - Parent-directory traversal
            - Empty path components
        """

        if not isinstance(value, str) or not value.strip():
            return False, (
                f"{field_name} must be a non-empty string."
            )

        value = value.strip()

        if allow_dot and value == ".":
            return True, None

        if "\\" in value:
            return False, (
                f"{field_name} must use safe relative paths "
                "with forward slashes."
            )

        windows_path = PureWindowsPath(value)

        if windows_path.is_absolute() or windows_path.drive:
            return False, (
                f"{field_name} must not be an absolute path."
            )

        if value.startswith("/"):
            return False, (
                f"{field_name} must not be an absolute path."
            )

        parts = value.split("/")

        if any(part in ("", ".", "..") for part in parts):
            return False, (
                f"{field_name} contains an invalid path component."
            )

        return True, None

    @staticmethod
    def _parse_flash_address(value):
        """
        Parse a hexadecimal Flash address.
        """

        if not isinstance(value, str):
            raise ValueError(
                "Flash address must be a hexadecimal string."
            )

        if not re.fullmatch(
            r"0[xX][0-9a-fA-F]+",
            value,
        ):
            raise ValueError(
                "Invalid hexadecimal Flash address."
            )

        return int(value, 16)

    # ---------------------------------------------------------
    # Device profile and memory policy
    # ---------------------------------------------------------

    @classmethod
    def _load_validation_context(
        cls,
        device=None,
        policy=None,
        device_profile_path=None,
        memory_policy_path=None,
    ):
        """
        Load the device profile and memory policy.

        Existing DeviceProfile and MemoryPolicy objects can also
        be supplied directly. This supports future GUI integration
        and testing with different device configurations.
        """

        if device is None:

            profile_path = Path(
                device_profile_path or cls.DEFAULT_DEVICE_PROFILE
            )

            device = DeviceProfile.load(profile_path)

        if policy is None:

            policy_path = Path(
                memory_policy_path or cls.DEFAULT_MEMORY_POLICY
            )

            policy = MemoryPolicy.load(
                policy_path,
                device,
            )

        if not getattr(device, "part_number", None):
            raise RuntimeError(
                "Device profile does not define a valid MCU part number."
            )

        if not getattr(policy, "target_mcu", None):
            raise RuntimeError(
                "Memory policy does not define a target MCU."
            )

        if (
            policy.target_mcu.strip().upper()
            != device.part_number.strip().upper()
        ):
            raise RuntimeError(
                "Memory policy target MCU does not match "
                "the loaded device profile."
            )

        return device, policy

    @classmethod
    def _get_flash_destination(
        cls,
        slot_name,
        policy,
    ):
        """
        Resolve a manifest slot to an allowed MemoryPolicy region.
        """

        if not isinstance(slot_name, str):
            return None, None

        destination = cls.FLASH_DESTINATIONS.get(slot_name)

        if destination is None:
            return None, None

        region_name = destination["region"]

        region = policy.get_allowed_region(region_name)

        if region is None:
            raise RuntimeError(
                f"Memory policy does not define the required "
                f"Flash region: {region_name}"
            )

        return destination, region

    # ---------------------------------------------------------
    # Manifest structure validation
    # ---------------------------------------------------------

    @classmethod
    def validate_data(
        cls,
        data,
        device=None,
        policy=None,
        device_profile_path=None,
        memory_policy_path=None,
    ):
        """
        Validate manifest structure and configuration.

        Flash addresses are checked against MemoryPolicy.

        Returns:
            (True, []) when valid.
            (False, errors) when invalid.
        """

        errors = []

        if not isinstance(data, dict):
            return False, [
                "Manifest must contain a JSON object."
            ]

        # --------------------------------------------------
        # 1. Required root fields
        # --------------------------------------------------

        for field in cls.ROOT_REQUIRED_FIELDS:

            if field not in data:
                errors.append(
                    f"Missing required field: {field}"
                )

        if errors:
            return False, errors

        # --------------------------------------------------
        # 2. Load device profile and memory policy
        # --------------------------------------------------

        try:

            device, policy = cls._load_validation_context(
                device=device,
                policy=policy,
                device_profile_path=device_profile_path,
                memory_policy_path=memory_policy_path,
            )

        except (OSError, ValueError, RuntimeError, TypeError) as error:

            return False, [
                f"Could not load device profile or memory policy: {error}"
            ]

        # --------------------------------------------------
        # 3. Schema version
        # --------------------------------------------------

        schema_version = data["schema_version"]

        if (
            not cls._is_integer(schema_version)
            or schema_version != cls.SUPPORTED_SCHEMA_VERSION
        ):
            errors.append(
                "Unsupported manifest schema version."
            )

        # --------------------------------------------------
        # 4. Firmware identity
        # --------------------------------------------------

        for field in ("firmware_id", "name", "version"):

            if not cls._is_non_empty_string(data[field]):
                errors.append(
                    f"'{field}' must be a non-empty string."
                )

        # --------------------------------------------------
        # 5. Target configuration
        # --------------------------------------------------

        target = data["target"]

        if not isinstance(target, dict):

            errors.append(
                "Target configuration must be a JSON object."
            )

        else:

            expected_mcu = device.part_number

            target_mcu = target.get("mcu")

            if (
                not isinstance(target_mcu, str)
                or target_mcu.strip().upper()
                != expected_mcu.strip().upper()
            ):
                errors.append(
                    f"Unsupported MCU. Expected {expected_mcu}."
                )

            if (
                target.get("architecture")
                != cls.SUPPORTED_ARCHITECTURE
            ):
                errors.append(
                    "Unsupported target architecture."
                )

        # --------------------------------------------------
        # 6. Build configuration
        # --------------------------------------------------

        build = data["build"]

        if not isinstance(build, dict):

            errors.append(
                "Build configuration must be a JSON object."
            )

        else:

            if build.get("tool") != cls.SUPPORTED_BUILD_TOOL:
                errors.append(
                    "Unsupported build tool."
                )

            for field in (
                "project_path",
                "configuration",
                "linker_script",
            ):

                if not cls._is_non_empty_string(
                    build.get(field)
                ):
                    errors.append(
                        f"Build field '{field}' "
                        "must be a non-empty string."
                    )

            project_path = build.get("project_path")

            if cls._is_non_empty_string(project_path):

                valid, error = cls._validate_relative_path(
                    project_path,
                    "Project path",
                    allow_dot=True,
                )

                if not valid:
                    errors.append(error)

            linker_script = build.get("linker_script")

            if cls._is_non_empty_string(linker_script):

                valid, error = cls._validate_relative_path(
                    linker_script,
                    "Linker script path",
                )

                if not valid:
                    errors.append(error)

        # --------------------------------------------------
        # 7. Firmware configuration
        # --------------------------------------------------

        firmware = data["firmware"]

        if not isinstance(firmware, dict):

            errors.append(
                "Firmware configuration must be a JSON object."
            )

        else:

            firmware_required = (
                "file",
                "format",
                "sha256",
            )

            for field in firmware_required:

                if field not in firmware:
                    errors.append(
                        f"Missing firmware field: {field}"
                    )

            firmware_file = firmware.get("file")

            if cls._is_non_empty_string(firmware_file):

                valid, error = cls._validate_relative_path(
                    firmware_file,
                    "Firmware file path",
                )

                if not valid:
                    errors.append(error)

            else:

                errors.append(
                    "Firmware file path must be a non-empty string."
                )

            firmware_format = firmware.get("format")

            if (
                not isinstance(firmware_format, str)
                or firmware_format.lower()
                != cls.SUPPORTED_FIRMWARE_FORMAT
            ):
                errors.append(
                    "Unsupported firmware format. Expected BIN."
                )

            sha256 = firmware.get("sha256")

            if (
                not isinstance(sha256, str)
                or not re.fullmatch(
                    r"[0-9a-fA-F]{64}",
                    sha256,
                )
            ):
                errors.append(
                    "Invalid SHA-256 hash. "
                    "Expected 64 hexadecimal characters."
                )

        # --------------------------------------------------
        # 8. Flash configuration - MemoryPolicy based
        # --------------------------------------------------

        flash = data["flash"]

        selected_destination = None

        if not isinstance(flash, dict):

            errors.append(
                "Flash configuration must be a JSON object."
            )

        else:

            slot_name = flash.get("slot")

            try:

                selected_destination, region = (
                    cls._get_flash_destination(
                        slot_name,
                        policy,
                    )
                )

                if selected_destination is None:

                    errors.append(
                        "Invalid Flash slot. Use FW1 or FW2."
                    )

                else:

                    start = cls._parse_flash_address(
                        flash["start_address"]
                    )

                    end = cls._parse_flash_address(
                        flash["end_address_exclusive"]
                    )

                    maximum_size = flash["maximum_size"]

                    if not cls._is_integer(maximum_size):

                        raise ValueError(
                            "Maximum firmware size must be an integer."
                        )

                    if end <= start:

                        raise ValueError(
                            "Flash end address must be greater "
                            "than start address."
                        )

                    if maximum_size <= 0:

                        raise ValueError(
                            "Maximum firmware size must be positive."
                        )

                    # MemoryPolicy is the source of truth.
                    policy_start = region.start
                    policy_end = region.end_exclusive

                    if (
                        not cls._is_integer(policy_start)
                        or not cls._is_integer(policy_end)
                    ):
                        raise ValueError(
                            "Memory policy contains invalid "
                            "Flash region addresses."
                        )

                    if start != policy_start:

                        errors.append(
                            "Flash start address does not match "
                            f"MemoryPolicy region "
                            f"'{selected_destination['region']}'."
                        )

                    if end != policy_end:

                        errors.append(
                            "Flash end address does not match "
                            f"MemoryPolicy region "
                            f"'{selected_destination['region']}'."
                        )

                    expected_size = policy_end - policy_start

                    if maximum_size != expected_size:

                        errors.append(
                            "Maximum firmware size does not match "
                            "the selected MemoryPolicy region size."
                        )

                    if maximum_size != end - start:

                        errors.append(
                            "Maximum size does not match "
                            "the manifest Flash address range."
                        )

            except (KeyError, TypeError, ValueError) as error:

                errors.append(
                    f"Invalid Flash configuration: {error}"
                )

            except RuntimeError as error:

                errors.append(str(error))

        # --------------------------------------------------
        # 9. Bootloader configuration
        # --------------------------------------------------

        bootloader = data["bootloader"]

        if not isinstance(bootloader, dict):

            errors.append(
                "Bootloader configuration must be a JSON object."
            )

        else:

            if bootloader.get("protocol") != cls.SUPPORTED_PROTOCOL:

                errors.append(
                    "Unsupported bootloader protocol."
                )

            baudrate = bootloader.get("baudrate")

            if (
                not cls._is_integer(baudrate)
                or baudrate != cls.SUPPORTED_BAUDRATE
            ):
                errors.append(
                    "Unexpected UART baud rate."
                )

            chunk_size = bootloader.get("chunk_size")

            if (
                not cls._is_integer(chunk_size)
                or chunk_size != cls.SUPPORTED_CHUNK_SIZE
            ):
                errors.append(
                    "Unexpected transfer chunk size."
                )

            if bootloader.get("crc") != cls.SUPPORTED_CRC:

                errors.append(
                    "Unsupported CRC algorithm."
                )

            if selected_destination is not None:

                expected_command = selected_destination["command"]

                if bootloader.get("command") != expected_command:

                    errors.append(
                        "Bootloader command does not match "
                        "the selected Flash slot."
                    )

        return len(errors) == 0, errors

    # ---------------------------------------------------------
    # Filesystem validation
    # ---------------------------------------------------------

    @classmethod
    def validate(
        cls,
        manifest_path,
        device=None,
        policy=None,
        device_profile_path=None,
        memory_policy_path=None,
        require_linker_script=True,
    ):
        """
        Validate a manifest and its associated firmware binary.

        Firmware resolution:

            manifest directory
                / build.project_path
                / firmware.file

        Linker script resolution:

            manifest directory
                / build.project_path
                / build.linker_script

        Returns:
            (True, []) when validation succeeds.
            (False, errors) when validation fails.
        """

        # --------------------------------------------------
        # 1. Read manifest JSON
        # --------------------------------------------------

        try:

            manifest_path = Path(
                manifest_path
            ).resolve(strict=True)

            if not manifest_path.is_file():

                return False, [
                    "Manifest path must point to a regular file."
                ]

            with manifest_path.open(
                "r",
                encoding="utf-8-sig",
            ) as file:

                data = json.load(file)

        except (
            OSError,
            json.JSONDecodeError,
            TypeError,
            ValueError,
            RuntimeError,
        ) as error:

            return False, [
                f"Cannot read manifest: {error}"
            ]

        # --------------------------------------------------
        # 2. Load validation context
        # --------------------------------------------------

        try:

            device, policy = cls._load_validation_context(
                device=device,
                policy=policy,
                device_profile_path=device_profile_path,
                memory_policy_path=memory_policy_path,
            )

        except (OSError, ValueError, RuntimeError, TypeError) as error:

            return False, [
                f"Could not load device profile or memory policy: {error}"
            ]

        # --------------------------------------------------
        # 3. Validate manifest configuration
        # --------------------------------------------------

        is_valid, errors = cls.validate_data(
            data,
            device=device,
            policy=policy,
        )

        if not is_valid:
            return False, errors

        manifest_directory = manifest_path.parent

        # --------------------------------------------------
        # 4. Resolve project directory safely
        # --------------------------------------------------

        project_path_value = data["build"]["project_path"]

        try:

            project_path = (
                manifest_directory / project_path_value
            ).resolve(strict=True)

            project_path.relative_to(
                manifest_directory
            )

        except (OSError, ValueError, RuntimeError):

            return False, [
                "Project path is invalid or escapes "
                "the manifest directory."
            ]

        if not project_path.is_dir():

            return False, [
                "Project path must point to an existing directory."
            ]

        # --------------------------------------------------
        # 5. Verify linker script
        # --------------------------------------------------

        if require_linker_script:

            linker_script_value = data["build"]["linker_script"]

            try:

                linker_script_path = (
                    project_path / linker_script_value
                ).resolve(strict=True)

                linker_script_path.relative_to(
                    project_path
                )

            except (OSError, ValueError, RuntimeError):

                return False, [
                    "Linker script path is invalid, missing, "
                    "or escapes the project directory."
                ]

            if not linker_script_path.is_file():

                return False, [
                    "Linker script path must point to a regular file."
                ]

        # --------------------------------------------------
        # 6. Resolve firmware binary safely
        # --------------------------------------------------

        firmware_file_value = data["firmware"]["file"]

        try:

            firmware_path = (
                project_path / firmware_file_value
            ).resolve(strict=True)

            firmware_path.relative_to(
                project_path
            )

        except (OSError, ValueError, RuntimeError):

            return False, [
                "Firmware path is invalid, missing, "
                "or escapes the project directory."
            ]

        if not firmware_path.is_file():

            return False, [
                "Firmware path must point to a regular file."
            ]

        # --------------------------------------------------
        # 7. Validate firmware size
        # --------------------------------------------------

        try:

            firmware_size = firmware_path.stat().st_size

        except OSError as error:

            return False, [
                f"Cannot read firmware file size: {error}"
            ]

        maximum_size = data["flash"]["maximum_size"]

        if firmware_size == 0:

            return False, [
                "Firmware binary is empty."
            ]

        if firmware_size > maximum_size:

            return False, [
                "Firmware binary exceeds maximum Flash region size."
            ]

        # --------------------------------------------------
        # 8. Calculate SHA-256
        # --------------------------------------------------

        try:

            sha256_hash = hashlib.sha256()

            with firmware_path.open("rb") as firmware:

                for chunk in iter(
                    lambda: firmware.read(4096),
                    b"",
                ):
                    sha256_hash.update(chunk)

            actual_sha256 = sha256_hash.hexdigest()

        except OSError as error:

            return False, [
                f"Cannot read firmware binary: {error}"
            ]

        # --------------------------------------------------
        # 9. Compare SHA-256
        # --------------------------------------------------

        expected_sha256 = data["firmware"]["sha256"]

        if not hmac.compare_digest(
            actual_sha256.lower(),
            expected_sha256.lower(),
        ):

            return False, [
                "Firmware SHA-256 hash mismatch."
            ]

        # --------------------------------------------------
        # 10. Validation successful
        # --------------------------------------------------

        return True, []


# =========================================================
# Direct execution
# =========================================================

if __name__ == "__main__":

    manifest = (
        Path(__file__).resolve().parent.parent
        / "config"
        / "firmware_manifest.example.json"
    )

    valid, errors = ManifestValidator.validate(
        manifest
    )

    if valid:

        print(
            "Manifest validation: PASSED"
        )

    else:

        print(
            "Manifest validation: FAILED"
        )

        for error in errors:
            print(f"- {error}")
