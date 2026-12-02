from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class HardwareIdentity:
    mcu_name: str
    hardware_id: int
    pc0: int
    pc1: int
    pc2: int
    pc3: int
    uid: str = field(repr=False)
    device_id: int | None
    revision_id: int | None
    read_at: datetime

    def __post_init__(self):
        if not self.mcu_name.strip():
            raise ValueError("MCU name cannot be empty.")
        if not 0 <= self.hardware_id <= 0x0F:
            raise ValueError("Hardware ID must be between 0 and 15.")
        pin_values = (self.pc0, self.pc1, self.pc2, self.pc3)
        if any(value not in (0, 1) for value in pin_values):
            raise ValueError("Hardware pin states must be 0 or 1.")
        calculated_id = sum(value << bit for bit, value in enumerate(pin_values))
        if self.hardware_id != calculated_id:
            raise ValueError("Hardware ID does not match the pin states.")
        if not re.fullmatch(r"[0-9A-F]{24}", self.uid):
            raise ValueError("MCU UID must contain 24 uppercase hex digits.")
        if self.device_id is not None and not 0 <= self.device_id <= 0x0FFF:
            raise ValueError("Device ID must fit in 12 bits.")
        if (
            self.revision_id is not None
            and not 0 <= self.revision_id <= 0xFFFF
        ):
            raise ValueError("Revision ID must fit in 16 bits.")

    @property
    def hardware_id_hex(self) -> str:
        return f"0x{self.hardware_id:02X}"

    @property
    def pin_states(self) -> tuple[int, int, int, int]:
        return self.pc0, self.pc1, self.pc2, self.pc3
