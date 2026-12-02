import unittest
from unittest.mock import MagicMock, patch

import serial

from managers.serial_manager import (
    SerialConnectionManager,
    SerialConnectionError,
)


class TestSerialConnectionManager(unittest.TestCase):

    @patch("managers.serial_manager.serial.Serial")
    def test_connect_with_correct_configuration(self, mock_serial):
        device = MagicMock()
        device.is_open = True
        mock_serial.return_value = device

        manager = SerialConnectionManager()
        manager.connect("COM3")

        mock_serial.assert_called_once_with(
            port="COM3",
            baudrate=115200,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=1.0,
            write_timeout=5.0,
            rtscts=False,
            xonxoff=False,
        )

        self.assertTrue(manager.is_connected)
        self.assertIs(manager.connection, device)

    @patch("managers.serial_manager.serial.Serial")
    def test_connect_accepts_explicit_uart_settings(self, mock_serial):
        device = MagicMock()
        device.is_open = True
        mock_serial.return_value = device

        manager = SerialConnectionManager()
        manager.connect(
            "COM7",
            baudrate=57600,
            bytesize=serial.SEVENBITS,
            parity=serial.PARITY_EVEN,
            stopbits=serial.STOPBITS_TWO,
            rtscts=True,
        )

        mock_serial.assert_called_once_with(
            port="COM7",
            baudrate=57600,
            bytesize=serial.SEVENBITS,
            parity=serial.PARITY_EVEN,
            stopbits=serial.STOPBITS_TWO,
            timeout=1.0,
            write_timeout=5.0,
            rtscts=True,
            xonxoff=False,
        )

    @patch("managers.serial_manager.serial.Serial")
    def test_disconnect_closes_port(self, mock_serial):
        device = MagicMock()
        device.is_open = True
        mock_serial.return_value = device

        manager = SerialConnectionManager()
        manager.connect("COM3")
        manager.disconnect()

        device.close.assert_called_once()
        self.assertFalse(manager.is_connected)

    @patch("managers.serial_manager.serial.Serial")
    def test_duplicate_connection_rejected(self, mock_serial):
        device = MagicMock()
        device.is_open = True
        mock_serial.return_value = device

        manager = SerialConnectionManager()
        manager.connect("COM3")

        with self.assertRaises(SerialConnectionError):
            manager.connect("COM3")

        mock_serial.assert_called_once()

    @patch("managers.serial_manager.serial.Serial")
    def test_connection_failure_reported(self, mock_serial):
        mock_serial.side_effect = serial.SerialException(
            "Port is unavailable"
        )

        manager = SerialConnectionManager()

        with self.assertRaises(SerialConnectionError):
            manager.connect("COM3")

        self.assertFalse(manager.is_connected)

    def test_connection_property_requires_open_port(self):
        manager = SerialConnectionManager()

        with self.assertRaises(SerialConnectionError):
            _ = manager.connection


if __name__ == "__main__":
    unittest.main(verbosity=2)
