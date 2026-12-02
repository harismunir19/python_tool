import json

from dataclasses import dataclass
from pathlib import Path

from models.device_profile import DeviceProfile
from services.memory_policy import MemoryPolicy


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROFILE_DIRECTORY = PROJECT_ROOT / "profiles" / "stm32"
DEFAULT_POLICY_DIRECTORY = PROJECT_ROOT / "profiles" / "platforms"


@dataclass(frozen=True)
class DeviceProfileResolution:
    supported: bool
    message: str
    profile: DeviceProfile | None = None
    profile_path: Path | None = None
    policy_path: Path | None = None


class DeviceProfileRegistry:
    """Resolve detected MCU identities to validated device profiles."""

    def __init__(
        self,
        profile_directory=DEFAULT_PROFILE_DIRECTORY,
        policy_directory=DEFAULT_POLICY_DIRECTORY,
    ):
        self.profile_directory = Path(profile_directory)
        self.policy_directory = Path(policy_directory)

    def resolve(self, device_id, flash_size_bytes):
        if (
            isinstance(flash_size_bytes, bool)
            or not isinstance(flash_size_bytes, int)
            or flash_size_bytes <= 0
        ):
            return DeviceProfileResolution(
                False,
                "Flash capacity was not identified; programming is disabled.",
            )

        candidates = []
        for profile_path in sorted(self.profile_directory.glob("*.json")):
            profile = DeviceProfile.load(profile_path)
            if (
                profile.matches_device_id(device_id)
                and profile.flash.size_bytes == flash_size_bytes
            ):
                candidates.append((profile_path, profile))

        if not candidates:
            return DeviceProfileResolution(
                False,
                "No installed profile matches this device ID and Flash "
                "capacity. Identification is available; programming is "
                "blocked until a validated profile and memory policy are "
                "installed.",
            )

        if len(candidates) != 1:
            names = ", ".join(
                profile.part_number
                for _, profile in candidates
            )
            return DeviceProfileResolution(
                False,
                "The detected identity matches multiple profiles "
                f"({names}); programming is disabled until the profile "
                "is unambiguous.",
            )

        profile_path, profile = candidates[0]
        if "SWD" not in profile.interfaces:
            return DeviceProfileResolution(
                False,
                f"Profile {profile.part_number} does not enable SWD "
                "programming.",
                profile=profile,
                profile_path=profile_path,
            )

        matching_policies = []
        for policy_path in sorted(self.policy_directory.glob("*.json")):
            with policy_path.open("r", encoding="utf-8") as policy_file:
                policy_data = json.load(policy_file)
            if (
                isinstance(policy_data, dict)
                and isinstance(policy_data.get("target_mcu"), str)
                and policy_data["target_mcu"].strip().casefold()
                == profile.part_number.casefold()
            ):
                MemoryPolicy.load(policy_path, profile)
                matching_policies.append(policy_path)

        if len(matching_policies) != 1:
            if not matching_policies:
                message = (
                    f"Profile {profile.part_number} matches the detected "
                    "device, but no validated memory policy is installed. "
                    "Programming is blocked."
                )
            else:
                message = (
                    f"Multiple memory policies match {profile.part_number}; "
                    "selecting one is not yet supported. Programming is "
                    "blocked."
                )
            return DeviceProfileResolution(
                False,
                message,
                profile=profile,
                profile_path=profile_path,
            )

        policy_path = matching_policies[0]
        match_level = profile.identification_level
        message = (
            f"Validated {match_level}-level profile {profile.part_number} "
            f"and memory policy {policy_path.stem}."
        )
        return DeviceProfileResolution(
            True,
            message,
            profile=profile,
            profile_path=profile_path,
            policy_path=policy_path,
        )
