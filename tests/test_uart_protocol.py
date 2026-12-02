import struct
import unittest
import zlib

from bootloader.uart_protocol import (
    UARTBootloaderProtocol,
    BootloaderError,
)


class FakeSerial:
    """Simulates the UART responses from the STM32 bootloader."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.writes = []
        self.timeout = 1
        self.is_open = True

    def write(self, data):
        self.writes.append(bytes(data))
        return len(data)

    def read(self, size=1):
        if not self.responses:
            return b""

        return bytes([self.responses.pop(0)])

    def flush(self):
        pass

    def reset_input_buffer(self):
        pass


class TestUARTBootloaderProtocol(unittest.TestCase):

    def test_successful_fw1_transfer(self):
        firmware = bytes(i % 256 for i in range(300))

        # 1 metadata ACK + 3 first-pass ACKs + 1 CRC ACK
        # + 1 erase ACK + 3 second-pass ACKs + 1 final ACK.
        fake = FakeSerial([0x06] * 10)

        protocol = UARTBootloaderProtocol(
            fake,
            command_delay=0,
        )

        result = protocol.transfer(firmware, "FW1")

        expected_crc = zlib.crc32(firmware) & 0xFFFFFFFF
        expected_metadata = struct.pack(
            "<II", len(firmware), expected_crc
        )

        self.assertEqual(fake.writes[0], b"U")

        # Metadata is transmitted in two separate 4-byte writes.
        self.assertEqual(fake.writes[1], expected_metadata[:4])
        self.assertEqual(fake.writes[2], expected_metadata[4:])

        # Command + two metadata writes + six firmware chunks.
        self.assertEqual(len(fake.writes), 9)

        first_pass = fake.writes[3:6]
        second_pass = fake.writes[6:9]

        self.assertEqual(b"".join(first_pass), firmware)
        self.assertEqual(b"".join(second_pass), firmware)

        self.assertEqual(result["status"], "success")
        self.assertEqual(result["slot"], "FW1")
        self.assertEqual(result["size"], 300)

    def test_nack_is_detected(self):
        firmware = b"test firmware"

        fake = FakeSerial([0x06, 0x15])

        protocol = UARTBootloaderProtocol(
            fake,
            command_delay=0,
        )

        with self.assertRaisesRegex(BootloaderError, "NACK"):
            protocol.transfer(firmware, "FW1")

    def test_timeout_is_detected(self):
        fake = FakeSerial([])

        protocol = UARTBootloaderProtocol(
            fake,
            command_delay=0,
        )

        with self.assertRaisesRegex(BootloaderError, "Timeout"):
            protocol.transfer(b"test firmware", "FW1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
