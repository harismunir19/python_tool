
import hashlib
import json
import os
import re
import shutil
import subprocess

from pathlib import Path


class FlashManager:
    """Program STM32 firmware using ST-LINK and STM32CubeProgrammer."""

    EXPECTED_MCU = "STM32F103RBT6"
    EXPECTED_DEVICE_ID = "0x410"

    FLASH_TIMEOUT = 180
    CONNECT_TIMEOUT = 30
    SWD_FREQUENCY = 4000

    PROJECT_LAYOUTS = {
        "bootloader": {
            "start": 0x08000000,
            "end": 0x08003C00,
        },
        "application-a": {
            "start": 0x08004400,
            "end": 0x08012000,
        },
        "application-b": {
            "start": 0x08012400,
            "end": 0x08020000,
        },
    }

    def __init__(self, programmer_path=None):

        self.programmer = (
            str(programmer_path)
            if programmer_path
            else self._find_programmer()
        )

    @staticmethod
    def _find_programmer():
        """Locate STM32CubeProgrammer CLI."""

        executable = shutil.which("STM32_Programmer_CLI")

        if executable:
            return str(Path(executable).resolve())

        if os.name == "nt":
            roots = [
                Path(os.environ.get(
                    "ProgramFiles", r"C:\Program Files"
                )),
                Path(os.environ.get(
                    "ProgramFiles(x86)",
                    r"C:\Program Files (x86)"
                )),
            ]

            relative = Path(
                "STMicroelectronics/STM32Cube/"
                "STM32CubeProgrammer/bin/"
                "STM32_Programmer_CLI.exe"
            )

            for root in roots:
                candidate = root / relative

                if candidate.is_file():
                    return str(candidate.resolve())

        raise FileNotFoundError(
            "STM32CubeProgrammer CLI was not found."
        )

    @staticmethod
    def _sha256(file_path):

        digest = hashlib.sha256()

        with open(file_path, "rb") as file:
            for chunk in iter(
                lambda: file.read(1024 * 1024),
                b"",
            ):
                digest.update(chunk)

        return digest.hexdigest()

    def _run(self, arguments, timeout):

        command = [self.programmer] + arguments

        process = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            errors="replace",
        )

        output = (
            process.stdout + "\n" + process.stderr
        ).strip()

        return {
            "success": process.returncode == 0,
            "returncode": process.returncode,
            "output": output,
        }

    def connect(self):
        """Connect to the STM32 through ST-LINK / SWD."""

        result = {
            "success": False,
            "device_id": None,
            "output": "",
            "error": None,
        }

        try:
            response = self._run(
                [
                    "-c",
                    "port=SWD",
                    f"freq={self.SWD_FREQUENCY}",
                ],
                self.CONNECT_TIMEOUT,
            )

            result["output"] = response["output"]

            if not response["success"]:
                result["error"] = (
                    "Could not connect to STM32 using ST-LINK."
                )
                return result

            match = re.search(
                r"Device ID\s*:\s*(0x[0-9a-fA-F]+)",
                response["output"],
                re.IGNORECASE,
            )

            if not match:
                result["error"] = (
                    "Connection succeeded, but the MCU device ID "
                    "could not be identified. Programming cancelled."
                )
                return result

            device_id = match.group(1).lower()

            result["device_id"] = device_id

            if device_id != self.EXPECTED_DEVICE_ID.lower():
                result["error"] = (
                    f"Wrong MCU detected: {device_id}. "
                    f"Expected {self.EXPECTED_DEVICE_ID}."
                )
                return result

            result["success"] = True

        except (OSError, subprocess.TimeoutExpired) as exc:
            result["error"] = str(exc)

        return result

    def _validate_firmware(self, hex_path, manifest_path):

        hex_path = Path(hex_path).resolve()
        manifest_path = Path(manifest_path).resolve()

        if not hex_path.is_file():
            raise FileNotFoundError(
                f"Firmware HEX file not found: {hex_path}"
            )

        if not manifest_path.is_file():
            raise FileNotFoundError(
                f"Firmware manifest not found: {manifest_path}"
            )

        with manifest_path.open(
            "r",
            encoding="utf-8",
        ) as file:
            manifest = json.load(file)

        project = manifest["project"].lower()

        if project not in self.PROJECT_LAYOUTS:
            raise ValueError(
                f"Unknown firmware project: {project}"
            )

        if manifest["mcu"] != self.EXPECTED_MCU:
            raise ValueError(
                "Firmware MCU does not match the target MCU."
            )

        expected_layout = self.PROJECT_LAYOUTS[project]
        flash = manifest["flash"]

        actual_start = int(
            flash["actual_start_address"],
            16,
        )

        actual_end = int(
            flash["actual_end_address_exclusive"],
            16,
        )

        if actual_start != expected_layout["start"]:
            raise ValueError(
                "Firmware start address does not match "
                "the assigned Flash region."
            )

        if (
            actual_end <= actual_start
            or actual_end > expected_layout["end"]
        ):
            raise ValueError(
                "Firmware exceeds its assigned Flash region."
            )

        hex_metadata = manifest["files"]["hex"]

        if hex_path.name != hex_metadata["name"]:
            raise ValueError(
                "HEX filename does not match the manifest."
            )

        actual_hash = self._sha256(hex_path)

        if actual_hash.lower() != hex_metadata["sha256"].lower():
            raise ValueError(
                "Firmware SHA-256 verification failed. "
                "The HEX file may have been modified."
            )

        return {
            "project": project,
            "hex_path": hex_path,
            "start_address": actual_start,
            "end_address": actual_end,
        }

    def flash_firmware(self, hex_path, manifest_path):
        """
        Program one firmware image.

        The method never performs a mass erase.
        It verifies the written firmware and resets the MCU.
        """

        result = {
            "success": False,
            "project": None,
            "device_id": None,
            "output": "",
            "error": None,
        }

        try:
            firmware = self._validate_firmware(
                hex_path,
                manifest_path,
            )

            result["project"] = firmware["project"]

            # Identify the target before programming.
            connection = self.connect()

            result["output"] += connection["output"]

            if not connection["success"]:
                raise RuntimeError(connection["error"])

            result["device_id"] = connection["device_id"]

            # HEX already contains its Flash addresses.
            # Do not provide a separate write address.
            response = self._run(
                [
                    "-c",
                    "port=SWD",
                    f"freq={self.SWD_FREQUENCY}",
                    "-w",
                    str(firmware["hex_path"]),
                    "-v",
                    "-rst",
                ],
                self.FLASH_TIMEOUT,
            )

            result["output"] += "\n" + response["output"]

            if not response["success"]:
                raise RuntimeError(
                    "Firmware programming or verification failed."
                )

            result["success"] = True

        except (
            OSError,
            RuntimeError,
            ValueError,
            KeyError,
            subprocess.TimeoutExpired,
        ) as exc:
            result["error"] = str(exc)

        return result


if __name__ == "__main__":

    manager = FlashManager()

    print("\nSTM32 ST-LINK Connection Test")
    print("=" * 55)

    connection = manager.connect()

    print(connection["output"])

    if connection["success"]:
        print("\nConnection successful.")
        print(f"Detected device ID: {connection['device_id']}")
        print("Target MCU: STM32F103RBT6")
    else:
        print("\nConnection failed.")
        print("Reason:", connection["error"])

    print("=" * 55)
