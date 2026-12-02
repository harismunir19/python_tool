"""Serial port discovery and connection management."""

import serial
from serial.tools import list_ports


class SerialConnectionError(Exception):
    """Raised when a serial connection cannot be established."""


class SerialConnectionManager:
    DEFAULT_BAUDRATE = 115200

    def __init__(self):
        self._serial = None

    @staticmethod
    def discover_ports():
        """Return available serial ports and their descriptions."""
        return [
            {
                "device": port.device,
                "description": port.description,
                "hardware_id": port.hwid,
            }
            for port in list_ports.comports()
        ]

    @property
    def is_connected(self):
        return self._serial is not None and self._serial.is_open

    @property
    def connection(self):
        if not self.is_connected:
            raise SerialConnectionError("No active serial connection.")

        return self._serial

    def connect(
        self,
        port,
        baudrate=DEFAULT_BAUDRATE,
        read_timeout=1.0,
        write_timeout=5.0,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        rtscts=False,
        xonxoff=False,
    ):
        """Open an explicitly selected serial port."""
        if not isinstance(port, str) or not port.strip():
            raise ValueError("A valid COM port must be specified.")

        if self.is_connected:
            raise SerialConnectionError(
                "A serial connection is already open. Close it first."
            )

        try:
            self._serial = serial.Serial(
                port=port,
                baudrate=baudrate,
                bytesize=bytesize,
                parity=parity,
                stopbits=stopbits,
                timeout=read_timeout,
                write_timeout=write_timeout,
                rtscts=rtscts,
                xonxoff=xonxoff,
            )

            return self._serial

        except (serial.SerialException, OSError) as error:
            self._serial = None
            raise SerialConnectionError(
                f"Could not open {port}: {error}"
            ) from error

    def disconnect(self):
        """Close the serial port if it is open."""
        if self._serial is not None:
            try:
                if self._serial.is_open:
                    self._serial.close()
            finally:
                self._serial = None

    def __enter__(self):
        if not self.is_connected:
            raise SerialConnectionError(
                "Connect to a serial port before entering this context."
            )

        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.disconnect()
