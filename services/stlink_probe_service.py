
import logging
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple
from typing import Optional, Tuple


logger = logging.getLogger(__name__)


class STLinkProbeError(RuntimeError):
    """Raised when ST-LINK probe discovery fails."""


@dataclass(frozen=True)
class STLinkProbe:
    serial_number: str
    firmware_version: str = "Unknown"
    access_port_number: str = "Unknown"
    probe_index: Optional[int] = None

    def summary(self) -> dict:
        return {
            "serial_number": self.serial_number,
            "firmware_version": self.firmware_version,
            "access_port_number": self.access_port_number,
            "probe_index": self.probe_index,
        }


class STLinkProbeService:
    """Discovers connected ST-LINK probes using STM32CubeProgrammer."""

    DEVICE_ID_PATTERN = re.compile(
        r"Device\s+ID\s*:\s*(0x[0-9a-fA-F]+)",
        re.IGNORECASE,
    )
    DEVICE_NAME_PATTERN = re.compile(
        r"Device\s+name\s*:\s*(.+)",
        re.IGNORECASE,
    )
    FLASH_SIZE_PATTERN = re.compile(
        r"(?:NVM|Flash)\s+size\s*:\s*([\d,]+)\s*"
        r"(KBytes?|KB|Bytes?|B)",
        re.IGNORECASE,
    )
    SERIAL_PATTERN = re.compile(
        r"ST-LINK\s+SN\s*:\s*([A-Za-z0-9]+)",
        re.IGNORECASE,
    )
    FIRMWARE_PATTERN = re.compile(
        r"ST-LINK\s+FW\s*:\s*(.+)",
        re.IGNORECASE,
    )
    ACCESS_PORT_PATTERN = re.compile(
        r"Access\s+Port\s+Number\s*:\s*(.+)",
        re.IGNORECASE,
    )
    INDEX_PATTERN = re.compile(
        r"ST-Link\s+Probe\s+(\d+)",
        re.IGNORECASE,
    )

    def __init__(self, timeout_seconds: int = 15):
        self.timeout_seconds = timeout_seconds

    @staticmethod
    def _validate_cli(programmer_cli) -> Path:
        if not programmer_cli:
            raise ValueError("STM32CubeProgrammer CLI path is required.")

        cli_path = Path(programmer_cli).expanduser()

        if not cli_path.is_file():
            raise FileNotFoundError(
                f"STM32CubeProgrammer CLI not found: {cli_path}"
            )

        return cli_path.resolve()

    def _parse_probes(self, output: str) -> Tuple[STLinkProbe, ...]:
        probes = []
        current = None
        seen_serials = set()

        def save_current():
            if current is None:
                return

            serial = current["serial_number"]

            if not serial:
                return

            if serial in seen_serials:
                raise STLinkProbeError(
                    f"Duplicate ST-LINK serial number detected: {serial}"
                )

            seen_serials.add(serial)

            probes.append(
                STLinkProbe(
                    serial_number=serial,
                    firmware_version=current["firmware_version"],
                    access_port_number=current["access_port_number"],
                    probe_index=current["probe_index"],
                )
            )

        for line in output.splitlines():
            index_match = self.INDEX_PATTERN.search(line)

            if index_match:
                save_current()

                current = {
                    "serial_number": None,
                    "firmware_version": "Unknown",
                    "access_port_number": "Unknown",
                    "probe_index": int(index_match.group(1)),
                }
                continue

            if current is None:
                # Some CLI versions may not print a probe heading.
                if self.SERIAL_PATTERN.search(line):
                    current = {
                        "serial_number": None,
                        "firmware_version": "Unknown",
                        "access_port_number": "Unknown",
                        "probe_index": None,
                    }
                else:
                    continue

            serial_match = self.SERIAL_PATTERN.search(line)
            firmware_match = self.FIRMWARE_PATTERN.search(line)
            access_match = self.ACCESS_PORT_PATTERN.search(line)

            if serial_match:
                current["serial_number"] = serial_match.group(1).strip()

            if firmware_match:
                current["firmware_version"] = (
                    firmware_match.group(1).strip()
                )

            if access_match:
                current["access_port_number"] = (
                    access_match.group(1).strip()
                )

        save_current()

        return tuple(probes)

    def list_probes(self, programmer_cli) -> Tuple[STLinkProbe, ...]:
        cli_path = self._validate_cli(programmer_cli)

        command = [str(cli_path), "-l"]

        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout_seconds,
                check=False,
            )

        except subprocess.TimeoutExpired as exc:
            raise STLinkProbeError(
                "ST-LINK discovery timed out."
            ) from exc

        except OSError as exc:
            raise STLinkProbeError(
                f"Could not execute STM32CubeProgrammer: {exc}"
            ) from exc

        output = (result.stdout or "") + "\n" + (result.stderr or "")

        if result.returncode != 0:
            raise STLinkProbeError(
                "ST-LINK discovery command failed.\n"
                f"Exit code: {result.returncode}\n"
                f"Output:\n{output}"
            )

        probes = self._parse_probes(output)

        logger.info(
            "ST-LINK discovery completed. Found %d probe(s).",
            len(probes),
        )

        return probes

    def identify_target(self, programmer_cli, probe_serial):
        """Connect through ST-LINK and read MCU identification details."""

        cli_path = self._validate_cli(programmer_cli)
        if (
            not isinstance(probe_serial, str)
            or not re.fullmatch(r"[A-Za-z0-9]+", probe_serial.strip())
        ):
            raise ValueError("A valid ST-LINK serial number is required.")

        command = [
            str(cli_path),
            "-c",
            f"port=SWD sn={probe_serial.strip()}",
            "freq=1000",
        ]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(self.timeout_seconds, 30),
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise STLinkProbeError(
                "ST-LINK target identification timed out."
            ) from error
        except OSError as error:
            raise STLinkProbeError(
                f"Could not identify the STM32 through ST-LINK: {error}"
            ) from error

        output = "\n".join(
            part for part in (result.stdout, result.stderr) if part
        )
        if result.returncode != 0:
            raise STLinkProbeError(
                "STM32CubeProgrammer could not connect to the target.\n"
                f"{output}"
            )

        device_id_match = self.DEVICE_ID_PATTERN.search(output)
        if device_id_match is None:
            raise STLinkProbeError(
                "STM32CubeProgrammer did not report a device ID. "
                "Programming remains disabled.\n"
                f"{output}"
            )

        device_name_match = self.DEVICE_NAME_PATTERN.search(output)
        flash_size_match = self.FLASH_SIZE_PATTERN.search(output)
        flash_size_bytes = None
        if flash_size_match:
            amount = int(flash_size_match.group(1).replace(",", ""))
            unit = flash_size_match.group(2).casefold()
            flash_size_bytes = amount * (1024 if unit.startswith("k") else 1)

        return {
            "device_id": (
                f"0x{int(device_id_match.group(1), 16):X}"
            ),
            "device_name": (
                device_name_match.group(1).strip()
                if device_name_match
                else "Unknown STM32 device"
            ),
            "flash_size_bytes": flash_size_bytes,
            "probe_serial": probe_serial.strip(),
        }
