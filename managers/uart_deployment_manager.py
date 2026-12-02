
"""Validated UART firmware deployment for STM32F103RBT6."""

import hashlib
import hmac
import json
from pathlib import Path

from managers.manifest_validator import ManifestValidator
from bootloader.uart_protocol import (
    UARTBootloaderProtocol,
    BootloaderError,
)


class UARTDeploymentError(Exception):
    """Raised when firmware deployment cannot safely proceed."""


class UARTDeploymentManager:
    """
    Validates a downloaded firmware package and transfers it
    through an existing SerialConnectionManager connection.

    This manager does not open or close the serial port.
    The caller owns the serial connection lifecycle.
    """

    SLOT_COMMANDS = {
        "FW1": "U",
        "FW2": "V",
    }

    def __init__(
        self,
        serial_manager,
        ack_timeout=10.0,
        command_delay=0.1,
    ):
        if serial_manager is None:
            raise ValueError("A serial connection manager is required.")

        self.serial_manager = serial_manager
        self.ack_timeout = ack_timeout
        self.command_delay = command_delay

    @staticmethod
    def _load_and_validate_package(package):
        if not isinstance(package, dict):
            raise UARTDeploymentError(
                "Invalid firmware package information."
            )

        manifest_value = package.get("manifest_path")
        firmware_value = package.get("firmware_path")

        if not manifest_value or not firmware_value:
            raise UARTDeploymentError(
                "Firmware package is missing its manifest or binary path."
            )

        try:
            manifest_path = Path(manifest_value).resolve(strict=True)
            firmware_path = Path(firmware_value).resolve(strict=True)
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            raise UARTDeploymentError(
                f"Cannot resolve firmware package paths: {error}"
            ) from error

        if not manifest_path.is_file():
            raise UARTDeploymentError(
                "Manifest is not a regular file."
            )

        if not firmware_path.is_file():
            raise UARTDeploymentError(
                "Firmware binary is not a regular file."
            )

        valid, errors = ManifestValidator.validate(
            manifest_path,
            require_linker_script=False,
        )

        if not valid:
            raise UARTDeploymentError(
                "Firmware package validation failed: "
                + "; ".join(errors)
            )

        try:
            with manifest_path.open("r", encoding="utf-8-sig") as file:
                manifest = json.load(file)

        except (OSError, json.JSONDecodeError) as error:
            raise UARTDeploymentError(
                f"Cannot read firmware manifest: {error}"
            ) from error

        try:
            project_path = (
                manifest_path.parent / manifest["build"]["project_path"]
            ).resolve(strict=True)

            expected_firmware_path = (
                project_path / manifest["firmware"]["file"]
            ).resolve(strict=True)

        except (KeyError, OSError, RuntimeError, TypeError, ValueError) as error:
            raise UARTDeploymentError(
                f"Invalid firmware paths in manifest: {error}"
            ) from error

        if firmware_path != expected_firmware_path:
            raise UARTDeploymentError(
                "Firmware binary path does not match the manifest."
            )

        try:
            firmware = firmware_path.read_bytes()

        except OSError as error:
            raise UARTDeploymentError(
                f"Cannot read firmware binary: {error}"
            ) from error

        if not firmware:
            raise UARTDeploymentError(
                "Firmware binary is empty."
            )

        if len(firmware) > manifest["flash"]["maximum_size"]:
            raise UARTDeploymentError(
                "Firmware binary exceeds the selected Flash slot capacity."
            )

        expected_hash = manifest["firmware"]["sha256"].lower()
        actual_hash = hashlib.sha256(firmware).hexdigest().lower()

        if not hmac.compare_digest(actual_hash, expected_hash):
            raise UARTDeploymentError(
                "Firmware SHA-256 verification failed immediately before deployment."
            )

        slot = manifest["flash"]["slot"]
        command = manifest["bootloader"]["command"]

        if slot not in UARTDeploymentManager.SLOT_COMMANDS:
            raise UARTDeploymentError(
                "Unsupported firmware Flash slot."
            )

        if command != UARTDeploymentManager.SLOT_COMMANDS[slot]:
            raise UARTDeploymentError(
                "Bootloader command does not match the firmware Flash slot."
            )

        if package.get("flash_slot") != slot:
            raise UARTDeploymentError(
                "Selected package slot does not match its manifest."
            )

        if package.get("bootloader_command") != command:
            raise UARTDeploymentError(
                "Selected package bootloader command does not match its manifest."
            )

        return {
            "manifest": manifest,
            "manifest_path": manifest_path,
            "firmware_path": firmware_path,
            "firmware": firmware,
            "slot": slot,
            "command": command,
            "sha256": actual_hash,
        }

    def deploy(self, package, progress_callback=None):
        """
        Deploy a previously downloaded firmware package.

        progress_callback(stage, completed, total) is optional.

        Requirements:
            - The serial connection must already be open.
            - The STM32 bootloader must be waiting for its update command.
            - After an interrupted or failed transfer, reset the STM32
              before starting another deployment.
        """
        if not self.serial_manager.is_connected:
            raise UARTDeploymentError(
                "Connect to the STM32 before deploying firmware."
            )

        validated = self._load_and_validate_package(package)

        try:
            serial_port = self.serial_manager.connection

        except Exception as error:
            raise UARTDeploymentError(
                f"Cannot access the active serial connection: {error}"
            ) from error

        if serial_port is None:
            raise UARTDeploymentError(
                "The serial connection is unavailable."
            )

        if hasattr(serial_port, "is_open") and not serial_port.is_open:
            raise UARTDeploymentError(
                "The serial port is not open. Reconnect before deployment."
            )

        protocol = UARTBootloaderProtocol(
            serial_port=serial_port,
            ack_timeout=self.ack_timeout,
            command_delay=self.command_delay,
            progress_callback=progress_callback,
        )

        try:
            result = protocol.transfer(
                validated["firmware"],
                validated["slot"],
            )

        except BootloaderError as error:
            raise UARTDeploymentError(
                f"Firmware transfer failed: {error}"
            ) from error

        except OSError as error:
            raise UARTDeploymentError(
                f"UART communication error during firmware deployment: {error}"
            ) from error

        return {
            **result,
            "firmware_name": validated["manifest"]["name"],
            "version": validated["manifest"]["version"],
            "firmware_path": str(validated["firmware_path"]),
            "manifest_path": str(validated["manifest_path"]),
            "sha256": validated["sha256"],
        }
