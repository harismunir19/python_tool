
from __future__ import annotations

import hashlib

from dataclasses import dataclass
from enum import Enum
from pathlib import Path


class FirmwareFormat(Enum):
    """Supported firmware file formats."""

    HEX = "hex"
    BIN = "bin"
    ELF = "elf"
    SREC = "srec"


@dataclass(frozen=True)
class FirmwareImage:
    """
    Standard representation of a firmware image.

    This class stores firmware metadata. It does not parse firmware
    contents or communicate with the programming hardware.
    """

    path: Path
    firmware_format: FirmwareFormat
    size_bytes: int
    sha256: str
    load_address: int | None = None
    source: str | None = None

    def __post_init__(self):
        if self.size_bytes <= 0:
            raise ValueError("Firmware file cannot be empty.")

        if len(self.sha256) != 64:
            raise ValueError("Invalid SHA-256 hash.")

        if any(c not in "0123456789abcdef" for c in self.sha256.lower()):
            raise ValueError("SHA-256 must contain hexadecimal characters.")

        if self.load_address is not None:
            if isinstance(self.load_address, bool):
                raise ValueError("Invalid firmware load address.")

            if not isinstance(self.load_address, int):
                raise ValueError("Load address must be an integer.")

            if not 0 <= self.load_address <= 0xFFFFFFFF:
                raise ValueError(
                    "Load address is outside the 32-bit address range."
                )

        if (
            self.firmware_format != FirmwareFormat.BIN
            and self.load_address is not None
        ):
            raise ValueError(
                "A manual load address is only supported for BIN files."
            )

    @staticmethod
    def _detect_format(path: Path) -> FirmwareFormat:
        """Detect firmware format using the file extension."""

        extension = path.suffix.lower()

        formats = {
            ".hex": FirmwareFormat.HEX,
            ".ihx": FirmwareFormat.HEX,
            ".bin": FirmwareFormat.BIN,
            ".elf": FirmwareFormat.ELF,
            ".srec": FirmwareFormat.SREC,
            ".s19": FirmwareFormat.SREC,
            ".s28": FirmwareFormat.SREC,
            ".s37": FirmwareFormat.SREC,
        }

        firmware_format = formats.get(extension)

        if firmware_format is None:
            raise ValueError(
                f"Unsupported firmware file extension: {extension}"
            )

        return firmware_format

    @staticmethod
    def _parse_address(value: int | str | None) -> int | None:
        """Convert an integer or hexadecimal string into an address."""

        if value is None:
            return None

        if isinstance(value, bool):
            raise ValueError("Invalid firmware load address.")

        if isinstance(value, int):
            address = value
        elif isinstance(value, str):
            try:
                address = int(value, 0)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid firmware load address: {value}"
                ) from exc
        else:
            raise ValueError("Load address must be an integer or string.")

        if not 0 <= address <= 0xFFFFFFFF:
            raise ValueError(
                "Load address is outside the 32-bit address range."
            )

        return address

    @staticmethod
    def _calculate_sha256(path: Path) -> str:
        """Calculate the SHA-256 checksum using a memory-efficient method."""

        digest = hashlib.sha256()

        with path.open("rb") as file:
            for chunk in iter(
                lambda: file.read(1024 * 1024),
                b"",
            ):
                digest.update(chunk)

        return digest.hexdigest()

    @classmethod
    def from_file(
        cls,
        file_path: str | Path,
        load_address: int | str | None = None,
        source: str | None = None,
    ) -> FirmwareImage:
        """
        Create a firmware image from a local file.

        BIN files may receive an optional programming address.
        HEX, ELF and SREC contain their own address information.
        """

        path = Path(file_path).expanduser().resolve()

        if not path.is_file():
            raise FileNotFoundError(
                f"Firmware file not found: {path}"
            )

        firmware_format = cls._detect_format(path)

        parsed_address = cls._parse_address(load_address)

        if (
            firmware_format != FirmwareFormat.BIN
            and parsed_address is not None
        ):
            raise ValueError(
                "Do not provide a manual address for HEX, ELF or SREC files."
            )

        size_bytes = path.stat().st_size

        if size_bytes == 0:
            raise ValueError("Firmware file is empty.")

        sha256 = cls._calculate_sha256(path)

        return cls(
            path=path,
            firmware_format=firmware_format,
            size_bytes=size_bytes,
            sha256=sha256,
            load_address=parsed_address,
            source=source,
        )

    @property
    def filename(self) -> str:
        return self.path.name

    @property
    def requires_load_address(self) -> bool:
        """Return whether a manual programming address is required."""

        return (
            self.firmware_format == FirmwareFormat.BIN
            and self.load_address is None
        )

    @property
    def address_is_embedded(self) -> bool:
        """Return whether the file format contains address information."""

        return self.firmware_format != FirmwareFormat.BIN

    def summary(self) -> dict:
        """Return firmware metadata in a serializable dictionary."""

        return {
            "filename": self.filename,
            "path": str(self.path),
            "format": self.firmware_format.value,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "load_address": (
                f"0x{self.load_address:08X}"
                if self.load_address is not None
                else None
            ),
            "requires_load_address": self.requires_load_address,
            "address_is_embedded": self.address_is_embedded,
            "source": self.source,
        }
