
import json

from dataclasses import dataclass
from pathlib import Path
from typing import Tuple

from models.device_profile import DeviceProfile, parse_address
from services.validation_service import AddressRange


@dataclass(frozen=True)
class MemoryPolicy:
    platform_name: str
    target_mcu: str
    allowed_regions: Tuple[AddressRange, ...]
    reserved_regions: Tuple[AddressRange, ...]

    @classmethod
    def load(cls, path, device: DeviceProfile):
        policy_path = Path(path)

        if not policy_path.is_file():
            raise FileNotFoundError(
                f"Memory policy file not found: {policy_path}"
            )

        try:
            with policy_path.open("r", encoding="utf-8") as file:
                data = json.load(file)

        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Invalid memory policy JSON: {exc}"
            ) from exc

        if not isinstance(data, dict):
            raise ValueError("Memory policy must contain a JSON object.")

        version = data.get("policy_version")

        if isinstance(version, bool) or version != 1:
            raise ValueError(
                f"Unsupported memory policy version: {version}"
            )

        platform_name = data.get("platform_name")
        target_mcu = data.get("target_mcu")

        if not isinstance(platform_name, str) or not platform_name.strip():
            raise ValueError("Missing or invalid platform_name.")

        if not isinstance(target_mcu, str) or not target_mcu.strip():
            raise ValueError("Missing or invalid target_mcu.")

        if target_mcu.upper() != device.part_number.upper():
            raise ValueError(
                f"Memory policy targets {target_mcu}, "
                f"but selected device is {device.part_number}."
            )

        device_summary = device.summary()

        physical_flash_start = parse_address(
            device_summary["flash_base"],
            "Device Flash base address"
        )

        physical_flash_end = parse_address(
            device_summary["flash_end_exclusive"],
            "Device Flash end address"
        )

        layout = data.get("flash_layout")

        if not isinstance(layout, dict):
            raise ValueError("Missing or invalid flash_layout.")

        try:
            layout_start = parse_address(
                layout["base_address"],
                "Policy Flash base address"
            )

            layout_end = parse_address(
                layout["end_address_exclusive"],
                "Policy Flash end address"
            )

        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                "Invalid Flash layout addresses."
            ) from exc

        if (
            layout_start != physical_flash_start
            or layout_end != physical_flash_end
        ):
            raise ValueError(
                "Policy Flash layout does not match the physical "
                "Flash boundaries in the device profile."
            )

        allowed = cls._load_regions(
            data.get("allowed_regions"),
            "allowed_regions",
            physical_flash_start,
            physical_flash_end
        )

        reserved = cls._load_regions(
            data.get("reserved_regions", []),
            "reserved_regions",
            physical_flash_start,
            physical_flash_end
        )

        cls._check_overlaps(allowed, "allowed")
        cls._check_overlaps(reserved, "reserved")

        # Check that allowed regions do not overlap reserved regions.
        for allowed_region in allowed:
            for reserved_region in reserved:

                if allowed_region.overlaps(
                    reserved_region.start,
                    reserved_region.end_exclusive
                ):
                    raise ValueError(
                        f"Allowed region '{allowed_region.name}' "
                        f"overlaps reserved region "
                        f"'{reserved_region.name}'."
                    )

        return cls(
            platform_name=platform_name.strip(),
            target_mcu=target_mcu.strip(),
            allowed_regions=tuple(allowed),
            reserved_regions=tuple(reserved)
        )

    @staticmethod
    def _load_regions(
        entries,
        field_name,
        flash_start,
        flash_end
    ):
        if not isinstance(entries, list):
            raise ValueError(f"{field_name} must be a list.")

        if field_name == "allowed_regions" and not entries:
            raise ValueError("At least one allowed region is required.")

        regions = []
        names = set()

        for index, entry in enumerate(entries):

            if not isinstance(entry, dict):
                raise ValueError(
                    f"{field_name}[{index}] must be an object."
                )

            name = entry.get("name")

            if not isinstance(name, str) or not name.strip():
                raise ValueError(
                    f"{field_name}[{index}] has an invalid name."
                )

            name = name.strip()

            if name in names:
                raise ValueError(
                    f"Duplicate region name in {field_name}: {name}"
                )

            names.add(name)

            try:
                start = parse_address(
                    entry["start_address"],
                    f"{field_name}[{index}] start address"
                )

                end = parse_address(
                    entry["end_address_exclusive"],
                    f"{field_name}[{index}] end address"
                )

            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(
                    f"Invalid address in {field_name} region '{name}'."
                ) from exc

            if start >= end:
                raise ValueError(
                    f"Invalid address range for region '{name}'."
                )

            if start < flash_start or end > flash_end:
                raise ValueError(
                    f"Region '{name}' is outside physical Flash."
                )

            regions.append(
                AddressRange(
                    start=start,
                    end_exclusive=end,
                    name=name
                )
            )

        return regions

    @staticmethod
    def _check_overlaps(regions, category):

        for index, first in enumerate(regions):

            for second in regions[index + 1:]:

                if first.overlaps(
                    second.start,
                    second.end_exclusive
                ):
                    raise ValueError(
                        f"{category.capitalize()} regions overlap: "
                        f"'{first.name}' and '{second.name}'."
                    )

    def get_allowed_region(self, name):

        for region in self.allowed_regions:

            if region.name == name:
                return region

        raise ValueError(
            f"Allowed region '{name}' does not exist in this policy."
        )

    def summary(self):
        return {
            "platform_name": self.platform_name,
            "target_mcu": self.target_mcu,

            "allowed_regions": [
                {
                    "name": region.name,
                    "start": f"0x{region.start:08X}",
                    "end_exclusive": f"0x{region.end_exclusive:08X}"
                }
                for region in self.allowed_regions
            ],

            "reserved_regions": [
                {
                    "name": region.name,
                    "start": f"0x{region.start:08X}",
                    "end_exclusive": f"0x{region.end_exclusive:08X}"
                }
                for region in self.reserved_regions
            ]
        }
