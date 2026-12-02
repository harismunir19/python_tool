
import os
import re
import shutil
import subprocess

from pathlib import Path
from typing import Optional

from models.device_profile import DeviceProfile
from programmers.base import ProgrammerBackend, ConnectionInfo


class STM32CubeProgrammer(ProgrammerBackend):
    """
    STM32CubeProgrammer CLI backend.

    Currently supports connection and device identification only.
    Erase and firmware programming are intentionally not implemented.
    """

    def __init__(self, cli_path: Optional[str] = None):
        self.cli_path = self._find_cli(cli_path)
        self._connected = False
        self._connection_info = None
        self.last_device_id = None

    @staticmethod
    def _find_cli(custom_path=None):
        candidates = []

        # 1. Custom path provided by the application
        if custom_path:
            candidates.append(Path(custom_path))

        # 2. Environment variable
        environment_path = os.environ.get("STM32_CUBEPROG_CLI")
        if environment_path:
            candidates.append(Path(environment_path))

        # 3. Search system PATH
        executable = shutil.which("STM32_Programmer_CLI")
        if executable:
            candidates.append(Path(executable))

        # 4. Default Windows installation locations
        if os.name == "nt":
            candidates.extend([
                Path(
                    r"C:\Program Files\STMicroelectronics\STM32Cube"
                    r"\STM32CubeProgrammer\bin"
                    r"\STM32_Programmer_CLI.exe"
                ),
                Path(
                    r"C:\Program Files\STMicroelectronics\STM32"
                    r"\STM32CubeProgrammer\bin"
                    r"\STM32_Programmer_CLI.exe"
                )
            ])

        # 5. Validate candidate paths
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate.resolve())

        searched_paths = "\n".join(str(p) for p in candidates)

        raise FileNotFoundError(
            "STM32CubeProgrammer CLI was not found.\n"
            "Install STM32CubeProgrammer or provide its executable path.\n"
            f"Searched paths:\n{searched_paths}"
        )

    def _run(self, arguments, timeout=30):
        command = [self.cli_path] + arguments

        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False
            )

        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                "STM32CubeProgrammer command timed out."
            ) from exc

        except OSError as exc:
            raise RuntimeError(
                f"Could not execute STM32CubeProgrammer: {exc}"
            ) from exc

        output = "\n".join(
            part for part in (result.stdout, result.stderr) if part
        )

        if result.returncode != 0:
            raise RuntimeError(
                "STM32CubeProgrammer command failed.\n" + output
            )

        return output

    @staticmethod
    def _extract_device_id(output):
        match = re.search(
            r"Device\s*ID\s*[:=]\s*(0x[0-9a-fA-F]+)",
            output,
            re.IGNORECASE
        )

        if not match:
            raise RuntimeError(
                "Could not identify the MCU Device ID from CLI output.\n"
                + output
            )

        return match.group(1).lower()

    def connect(
        self,
        device: DeviceProfile,
        interface: Optional[str] = None,
        frequency_khz: Optional[int] = None
    ) -> ConnectionInfo:

        if self._connected:
            raise RuntimeError(
                "A programmer connection is already marked as active."
            )

        selected_interface = (
            interface or device.default_interface
        ).upper()

        selected_frequency = (
            frequency_khz or device.default_frequency_khz
        )

        supported_interfaces = [
            item.upper() for item in device.interfaces
        ]

        if selected_interface not in supported_interfaces:
            raise ValueError(
                f"Interface {selected_interface} is not supported "
                f"by {device.part_number}."
            )

        if selected_frequency <= 0:
            raise ValueError("Programming frequency must be positive.")

        if selected_interface != "SWD":
            raise NotImplementedError(
                "This backend currently supports SWD connection only."
            )

        output = self._run([
            "-c",
            f"port={selected_interface}",
            f"freq={selected_frequency}"
        ])

        detected_id = self._extract_device_id(output)

        if not device.matches_device_id(detected_id):
            raise RuntimeError(
                f"Unexpected MCU Device ID: {detected_id}. "
                f"Expected one of: {device.device_ids}"
            )

        self.last_device_id = detected_id
        self._connected = True

        identification_note = (
            "Device ID confirms the configured identification level: "
            f"{device.identification_level}. "
            "It does not necessarily prove the exact MCU part number."
        )

        self._connection_info = ConnectionInfo(
            backend_name="STM32CubeProgrammer",
            device_part_number=device.part_number,
            interface=selected_interface,
            frequency_khz=selected_frequency,
            connected=True,
            details=(
                f"Detected Device ID: {detected_id}. "
                f"{identification_note}"
            )
        )

        return self._connection_info

    def disconnect(self):
        # CLI connections are process-based. The CLI process exits
        # after each command, so this resets our local connection state.
        self._connected = False
        self._connection_info = None
        self.last_device_id = None

    @property
    def is_connected(self):
        return self._connected
