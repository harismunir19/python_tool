
from __future__ import annotations

import json

from dataclasses import dataclass
from pathlib import Path
from typing import Any


def parse_address(value: Any, field_name: str) -> int:
    """Convert an integer or hexadecimal string into an address."""

    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an address.")

    if isinstance(value, int):
        address = value
    elif isinstance(value, str):
        try:
            address = int(value, 0)
        except ValueError as exc:
            raise ValueError(
                f"Invalid address for {field_name}: {value}"
            ) from exc
    else:
        raise ValueError(
            f"{field_name} must be an integer or hexadecimal string."
        )

    if not 0 <= address <= 0xFFFFFFFF:
        raise ValueError(
            f"{field_name} is outside the 32-bit address range."
        )

    return address


@dataclass(frozen=True)
class MemoryRegion:
    """Describe a physical MCU memory region."""

    name: str
    base_address: int
    size_bytes: int
    page_size_bytes: int | None = None

    def __post_init__(self):
        if self.base_address < 0:
            raise ValueError(f"{self.name} base address cannot be negative.")

        if self.size_bytes <= 0:
            raise ValueError(f"{self.name} size must be positive.")

        end_address = self.base_address + self.size_bytes

        if end_address > 0x100000000:
            raise ValueError(f"{self.name} exceeds the 32-bit address space.")

        if self.page_size_bytes is not None:
            if self.page_size_bytes <= 0:
                raise ValueError(
                    f"{self.name} page size must be positive."
                )

            if self.size_bytes % self.page_size_bytes != 0:
                raise ValueError(
                    f"{self.name} size must be divisible by its page size."
                )

    @property
    def end_address_exclusive(self) -> int:
        """Return the first address after this memory region."""

        return self.base_address + self.size_bytes

    def contains_range(self, start: int, end_exclusive: int) -> bool:
        """Check whether a complete address range is inside this region."""

        return (
            start >= self.base_address
            and end_exclusive > start
            and end_exclusive <= self.end_address_exclusive
        )


@dataclass(frozen=True)
class DeviceProfile:
    """Validated hardware profile for a microcontroller."""

    profile_version: int
    manufacturer: str
    family: str
    part_number: str

    device_ids: tuple[str, ...]
    identification_level: str

    architecture: str

    flash: MemoryRegion
    ram: MemoryRegion

    interfaces: tuple[str, ...]
    default_interface: str
    default_frequency_khz: int

    @classmethod
    def load(cls, profile_path: str | Path) -> DeviceProfile:
        """Load and validate a device profile from a JSON file."""

        path = Path(profile_path).expanduser().resolve()

        if not path.is_file():
            raise FileNotFoundError(
                f"Device profile not found: {path}"
            )

        try:
            with path.open("r", encoding="utf-8") as file:
                data = json.load(file)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Invalid JSON in device profile: {path}"
            ) from exc

        if not isinstance(data, dict):
            raise ValueError("Device profile root must be a JSON object.")

        return cls.from_dict(data)

    @classmethod
    def from_dict(cls, data: dict) -> DeviceProfile:
        """Build a profile from parsed JSON data."""

        try:
            identity = data["identification"]
            core = data["core"]
            memory = data["memory"]
            flash_data = memory["flash"]
            ram_data = memory["ram"]
            programming = data["programming"]

            flash = MemoryRegion(
                name="Flash",
                base_address=parse_address(
                    flash_data["base_address"],
                    "memory.flash.base_address",
                ),
                size_bytes=int(flash_data["size_bytes"]),
                page_size_bytes=int(
                    flash_data["page_size_bytes"]
                ),
            )

            ram = MemoryRegion(
                name="RAM",
                base_address=parse_address(
                    ram_data["base_address"],
                    "memory.ram.base_address",
                ),
                size_bytes=int(ram_data["size_bytes"]),
            )

            raw_device_ids = identity["device_ids"]

            if not isinstance(raw_device_ids, list) or not raw_device_ids:
                raise ValueError(
                    "At least one device ID must be configured."
                )

            device_ids = []

            for raw_id in raw_device_ids:
                device_id = parse_address(
                    raw_id,
                    "identification.device_ids",
                )

                device_ids.append(f"0x{device_id:X}".lower())

            interfaces = programming["interfaces"]

            if not isinstance(interfaces, list) or not interfaces:
                raise ValueError(
                    "At least one programming interface is required."
                )

            interfaces = tuple(
                str(interface).strip().upper()
                for interface in interfaces
            )

            if any(not interface for interface in interfaces):
                raise ValueError(
                    "Programming interfaces cannot be empty."
                )

            default_interface = str(
                programming["default_interface"]
            ).strip().upper()

            if default_interface not in interfaces:
                raise ValueError(
                    "Default interface must be in the supported interfaces."
                )

            frequency = int(
                programming["default_frequency_khz"]
            )

            if frequency <= 0:
                raise ValueError(
                    "Default programming frequency must be positive."
                )

            profile_version = int(data["profile_version"])

            if profile_version <= 0:
                raise ValueError("Profile version must be positive.")

            identification_level = str(
                identity["identification_level"]
            ).strip().lower()

            if not identification_level:
                raise ValueError(
                    "Identification level cannot be empty."
                )

            return cls(
                profile_version=profile_version,
                manufacturer=str(data["manufacturer"]),
                family=str(data["family"]),
                part_number=str(data["part_number"]),
                device_ids=tuple(dict.fromkeys(device_ids)),
                identification_level=identification_level,
                architecture=str(core["architecture"]),
                flash=flash,
                ram=ram,
                interfaces=interfaces,
                default_interface=default_interface,
                default_frequency_khz=frequency,
            )

        except KeyError as exc:
            raise ValueError(
                f"Missing required device profile field: {exc}"
            ) from exc
        except (TypeError, OverflowError) as exc:
            raise ValueError(
                f"Invalid device profile value: {exc}"
            ) from exc

    def matches_device_id(self, detected_id: str) -> bool:
        """Check whether a detected ID matches this profile."""

        try:
            normalized = f"0x{parse_address(detected_id, 'device_id'):X}".lower()
        except ValueError:
            return False

        return normalized in self.device_ids

    def summary(self) -> dict:
        """Return useful device information for the application."""

        return {
            "manufacturer": self.manufacturer,
            "family": self.family,
            "part_number": self.part_number,
            "architecture": self.architecture,
            "flash_base": f"0x{self.flash.base_address:08X}",
            "flash_size_bytes": self.flash.size_bytes,
            "flash_end_exclusive": (
                f"0x{self.flash.end_address_exclusive:08X}"
            ),
            "flash_page_size_bytes": self.flash.page_size_bytes,
            "ram_base": f"0x{self.ram.base_address:08X}",
            "ram_size_bytes": self.ram.size_bytes,
            "device_ids": list(self.device_ids),
            "identification_level": self.identification_level,
            "interfaces": list(self.interfaces),
            "default_interface": self.default_interface,
            "default_frequency_khz": self.default_frequency_khz,
        }
