
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional

from models.device_profile import DeviceProfile


@dataclass(frozen=True)
class ConnectionInfo:
    backend_name: str
    device_part_number: str
    interface: str
    frequency_khz: int
    connected: bool
    details: str = ""


class ProgrammerBackend(ABC):
    """
    Common interface for all hardware programmer backends.

    Every programmer backend must implement these methods.
    """

    @abstractmethod
    def connect(
        self,
        device: DeviceProfile,
        interface: Optional[str] = None,
        frequency_khz: Optional[int] = None
    ) -> ConnectionInfo:
        """Connect to the target MCU."""
        raise NotImplementedError

    @abstractmethod
    def disconnect(self) -> None:
        """Disconnect from the target MCU."""
        raise NotImplementedError

    @property
    @abstractmethod
    def is_connected(self) -> bool:
        """Return the current connection state."""
        raise NotImplementedError
