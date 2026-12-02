
from __future__ import annotations

import shutil
import subprocess
import tempfile

from dataclasses import dataclass
from pathlib import Path

from models.firmware_image import FirmwareImage, FirmwareFormat


@dataclass(frozen=True)
class FirmwareSegment:
    """A continuous range of firmware data, including its actual bytes."""

    start_address: int
    data: bytes

    @property
    def size_bytes(self) -> int:
        return len(self.data)

    @property
    def end_address_exclusive(self) -> int:
        return self.start_address + self.size_bytes

    def summary(self) -> dict:
        return {
            "start_address": f"0x{self.start_address:08X}",
            "end_address_exclusive": (
                f"0x{self.end_address_exclusive:08X}"
            ),
            "size_bytes": self.size_bytes,
        }


@dataclass(frozen=True)
class FirmwareInspection:
    """Inspection result containing firmware addresses and data."""

    image: FirmwareImage
    segments: tuple[FirmwareSegment, ...]

    @property
    def start_address(self) -> int:
        return min(segment.start_address for segment in self.segments)

    @property
    def end_address_exclusive(self) -> int:
        return max(
            segment.end_address_exclusive for segment in self.segments
        )

    @property
    def total_data_bytes(self) -> int:
        return sum(segment.size_bytes for segment in self.segments)

    def summary(self) -> dict:
        return {
            "firmware": self.image.summary(),
            "segments": [
                segment.summary() for segment in self.segments
            ],
            "segment_count": len(self.segments),
            "total_data_bytes": self.total_data_bytes,
            "overall_start_address": (
                f"0x{self.start_address:08X}"
            ),
            "overall_end_address_exclusive": (
                f"0x{self.end_address_exclusive:08X}"
            ),
        }


class FirmwareManager:
    """
    Inspect firmware and retain its actual programmed bytes.

    Supported formats:
        HEX  - Intel HEX
        BIN  - Raw binary
        SREC - Motorola S-record
        ELF  - Converted using ARM GNU objcopy
    """

    COMMAND_TIMEOUT = 30

    def __init__(self, objcopy_path: str | None = None):
        self.objcopy = (
            str(objcopy_path)
            if objcopy_path
            else self._find_objcopy()
        )

    @staticmethod
    def _find_objcopy() -> str:
        executable = shutil.which("arm-none-eabi-objcopy")

        if not executable:
            raise FileNotFoundError(
                "arm-none-eabi-objcopy was not found. "
                "Install ARM GNU Toolchain or provide its path."
            )

        return str(Path(executable).resolve())

    @staticmethod
    def _merge_ranges(
        ranges: list[tuple[int, bytes]],
    ) -> tuple[FirmwareSegment, ...]:
        """
        Merge adjacent firmware data records.

        Overlapping records are rejected to avoid ambiguous data.
        """

        if not ranges:
            raise ValueError("No firmware data records were found.")

        ranges.sort(key=lambda item: item[0])

        merged: list[FirmwareSegment] = []

        current_start, current_data = ranges[0]

        if not current_data:
            raise ValueError("Empty firmware data record.")

        current_data = bytearray(current_data)
        current_end = current_start + len(current_data)

        for start, data in ranges[1:]:

            if not data:
                raise ValueError("Empty firmware data record.")

            end = start + len(data)

            if start < current_end:
                raise ValueError(
                    "Overlapping firmware data ranges detected."
                )

            if start == current_end:
                current_data.extend(data)
                current_end = end

            else:
                merged.append(
                    FirmwareSegment(
                        start_address=current_start,
                        data=bytes(current_data),
                    )
                )

                current_start = start
                current_data = bytearray(data)
                current_end = end

        merged.append(
            FirmwareSegment(
                start_address=current_start,
                data=bytes(current_data),
            )
        )

        return tuple(merged)

    @staticmethod
    def _parse_hex(
        file_path: Path,
    ) -> tuple[FirmwareSegment, ...]:
        """Parse Intel HEX records and retain actual data bytes."""

        ranges: list[tuple[int, bytes]] = []
        upper_address = 0
        eof_found = False

        with file_path.open("r", encoding="ascii") as file:

            for line_number, raw_line in enumerate(file, start=1):

                line = raw_line.strip()

                if not line:
                    continue

                if eof_found:
                    raise ValueError(
                        f"Data found after HEX EOF at line {line_number}."
                    )

                if not line.startswith(":"):
                    raise ValueError(
                        f"Invalid HEX record at line {line_number}."
                    )

                try:
                    record = bytes.fromhex(line[1:])
                except ValueError as exc:
                    raise ValueError(
                        f"Invalid HEX data at line {line_number}."
                    ) from exc

                if len(record) < 5:
                    raise ValueError(
                        f"Incomplete HEX record at line {line_number}."
                    )

                byte_count = record[0]
                address = int.from_bytes(record[1:3], "big")
                record_type = record[3]
                data = record[4:-1]

                if len(record) != byte_count + 5:
                    raise ValueError(
                        f"Incorrect HEX record length at line {line_number}."
                    )

                if sum(record) & 0xFF:
                    raise ValueError(
                        f"HEX checksum failure at line {line_number}."
                    )

                if record_type == 0x00:

                    if byte_count == 0:
                        continue

                    start = upper_address + address
                    end = start + byte_count

                    if end > 0x100000000:
                        raise ValueError(
                            "HEX address exceeds the 32-bit address space."
                        )

                    ranges.append((start, data))

                elif record_type == 0x01:

                    if byte_count != 0 or address != 0:
                        raise ValueError("Invalid HEX EOF record.")

                    eof_found = True

                elif record_type == 0x02:

                    if byte_count != 2 or address != 0:
                        raise ValueError(
                            f"Invalid HEX extended segment record "
                            f"at line {line_number}."
                        )

                    upper_address = (
                        int.from_bytes(data, "big") << 4
                    )

                elif record_type == 0x04:

                    if byte_count != 2 or address != 0:
                        raise ValueError(
                            f"Invalid HEX extended linear record "
                            f"at line {line_number}."
                        )

                    upper_address = (
                        int.from_bytes(data, "big") << 16
                    )

                elif record_type in (0x03, 0x05):

                    if byte_count != 4 or address != 0:
                        raise ValueError(
                            f"Invalid HEX start-address record "
                            f"at line {line_number}."
                        )

                else:
                    raise ValueError(
                        f"Unsupported HEX record type "
                        f"0x{record_type:02X}."
                    )

        if not eof_found:
            raise ValueError("HEX EOF record is missing.")

        return FirmwareManager._merge_ranges(ranges)

    @staticmethod
    def _parse_srec(
        file_path: Path,
    ) -> tuple[FirmwareSegment, ...]:
        """Parse Motorola S-records and retain actual data bytes."""

        ranges: list[tuple[int, bytes]] = []

        address_lengths = {
            "1": 2,
            "2": 3,
            "3": 4,
        }

        with file_path.open("r", encoding="ascii") as file:

            for line_number, raw_line in enumerate(file, start=1):

                line = raw_line.strip()

                if not line:
                    continue

                if len(line) < 4 or line[0] != "S":
                    raise ValueError(
                        f"Invalid SREC record at line {line_number}."
                    )

                record_type = line[1]

                if record_type not in "0123456789":
                    raise ValueError(
                        f"Invalid SREC type at line {line_number}."
                    )

                try:
                    record = bytes.fromhex(line[2:])
                except ValueError as exc:
                    raise ValueError(
                        f"Invalid SREC data at line {line_number}."
                    ) from exc

                if not record:
                    raise ValueError(
                        f"Incomplete SREC record at line {line_number}."
                    )

                count = record[0]

                if len(record) != count + 1:
                    raise ValueError(
                        f"Incorrect SREC record length at line {line_number}."
                    )

                if sum(record) & 0xFF != 0xFF:
                    raise ValueError(
                        f"SREC checksum failure at line {line_number}."
                    )

                if record_type in address_lengths:

                    address_length = address_lengths[record_type]

                    if count < address_length + 1:
                        raise ValueError(
                            f"Incomplete SREC data record "
                            f"at line {line_number}."
                        )

                    address = int.from_bytes(
                        record[1:1 + address_length],
                        "big",
                    )

                    data = record[
                        1 + address_length:-1
                    ]

                    if not data:
                        continue

                    end = address + len(data)

                    if end > 0x100000000:
                        raise ValueError(
                            "SREC address exceeds the 32-bit address space."
                        )

                    ranges.append((address, data))

                elif record_type in "0789":
                    continue

                elif record_type in "056":
                    continue

                elif record_type == "0":
                    continue

                else:
                    raise ValueError(
                        f"Unsupported SREC type S{record_type}."
                    )

        return FirmwareManager._merge_ranges(ranges)

    def _parse_elf(
        self,
        file_path: Path,
    ) -> tuple[FirmwareSegment, ...]:
        """Convert ELF to HEX using ELF load addresses."""

        with tempfile.TemporaryDirectory() as temp_dir:

            hex_path = Path(temp_dir) / "inspection.hex"

            command = [
                self.objcopy,
                "-O",
                "ihex",
                str(file_path),
                str(hex_path),
            ]

            process = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=self.COMMAND_TIMEOUT,
                check=False,
                errors="replace",
            )

            if process.returncode != 0:
                raise RuntimeError(
                    process.stderr.strip()
                    or process.stdout.strip()
                    or "Could not convert ELF to Intel HEX."
                )

            if (
                not hex_path.is_file()
                or hex_path.stat().st_size == 0
            ):
                raise RuntimeError(
                    "ELF conversion did not produce a valid HEX file."
                )

            return self._parse_hex(hex_path)

    def inspect(
        self,
        file_path: str | Path,
        load_address: int | str | None = None,
        source: str | None = None,
    ) -> FirmwareInspection:
        """Inspect firmware and retain all programmed data."""

        image = FirmwareImage.from_file(
            file_path,
            load_address=load_address,
            source=source,
        )

        if image.firmware_format == FirmwareFormat.HEX:

            segments = self._parse_hex(image.path)

        elif image.firmware_format == FirmwareFormat.SREC:

            segments = self._parse_srec(image.path)

        elif image.firmware_format == FirmwareFormat.ELF:

            segments = self._parse_elf(image.path)

        elif image.firmware_format == FirmwareFormat.BIN:

            if image.load_address is None:
                raise ValueError(
                    "BIN files require a programming address."
                )

            end = image.load_address + image.size_bytes

            if end > 0x100000000:
                raise ValueError(
                    "BIN firmware exceeds the 32-bit address space."
                )

            data = image.path.read_bytes()

            segments = (
                FirmwareSegment(
                    start_address=image.load_address,
                    data=data,
                ),
            )

        else:
            raise ValueError("Unsupported firmware format.")

        return FirmwareInspection(
            image=image,
            segments=segments,
        )


if __name__ == "__main__":

    manager = FirmwareManager()

    print("STM32 Firmware Inspection")
    print("=" * 60)

    firmware_path = (
        input("Enter firmware file path: ").strip().strip('"')
    )

    try:

        inspection = manager.inspect(firmware_path)

        print("\nInspection successful.")
        print("=" * 60)

        for key, value in inspection.summary().items():
            print(f"{key}: {value}")

        print(
            "\nActual firmware bytes retained:",
            sum(len(segment.data) for segment in inspection.segments),
        )

    except (
        OSError,
        ValueError,
        RuntimeError,
        subprocess.TimeoutExpired,
    ) as exc:

        print("\nFirmware inspection failed.")
        print("Reason:", exc)

    print("=" * 60)
