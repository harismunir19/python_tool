
from typing import Optional

from models.device_profile import DeviceProfile
from programmers.base import ProgrammerBackend, ConnectionInfo


class MockProgrammer(ProgrammerBackend):
    """
    Software-only programmer backend.

    Used for testing application logic without physical hardware.
    It does not erase or program any MCU.
    """

    def __init__(self):
        self._connected = False
        self._connection_info = None

    def connect(
        self,
        device: DeviceProfile,
        interface: Optional[str] = None,
        frequency_khz: Optional[int] = None
    ) -> ConnectionInfo:

        if self._connected:
            raise RuntimeError("A programmer connection is already active.")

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

        self._connected = True

        self._connection_info = ConnectionInfo(
            backend_name="Mock Programmer",
            device_part_number=device.part_number,
            interface=selected_interface,
            frequency_khz=selected_frequency,
            connected=True,
            details="Simulated connection. No physical hardware accessed."
        )

        return self._connection_info

    def disconnect(self) -> None:
        self._connected = False
        self._connection_info = None

    @property
    def is_connected(self) -> bool:
        return self._connected
