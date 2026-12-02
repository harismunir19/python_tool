import unittest

from bootloader.uart_protocol import UARTBootloaderProtocol
from test_uart_protocol import FakeSerial


class TestUARTProtocolEdgeCases(unittest.TestCase):

    def test_fw2_odd_size_transfer(self):
        firmware = bytes(range(129))
        fake = FakeSerial([0x06] * 8)

        protocol = UARTBootloaderProtocol(fake, command_delay=0)
        result = protocol.transfer(firmware, "FW2")

        self.assertEqual(fake.writes[0], b"V")
        self.assertEqual(result["slot"], "FW2")

        # Metadata occupies writes 1 and 2.
        self.assertEqual(len(fake.writes[1]), 4)
        self.assertEqual(len(fake.writes[2]), 4)

        # First pass: 128-byte chunk and 1-byte chunk.
        self.assertEqual(
            [len(chunk) for chunk in fake.writes[3:5]],
            [128, 1],
        )

        # Second pass: 128-byte chunk and 1-byte chunk.
        self.assertEqual(
            [len(chunk) for chunk in fake.writes[5:7]],
            [128, 1],
        )

        self.assertEqual(b"".join(fake.writes[3:5]), firmware)
        self.assertEqual(b"".join(fake.writes[5:7]), firmware)

    def test_invalid_slot_rejected(self):
        fake = FakeSerial([])
        protocol = UARTBootloaderProtocol(fake, command_delay=0)

        with self.assertRaises(ValueError):
            protocol.transfer(b"firmware", "FW3")

        self.assertEqual(fake.writes, [])

    def test_empty_firmware_rejected(self):
        fake = FakeSerial([])
        protocol = UARTBootloaderProtocol(fake, command_delay=0)

        with self.assertRaises(ValueError):
            protocol.transfer(b"", "FW1")

        self.assertEqual(fake.writes, [])

    def test_oversized_firmware_rejected(self):
        fake = FakeSerial([])
        protocol = UARTBootloaderProtocol(fake, command_delay=0)

        firmware = bytes(0xE000 + 1)

        with self.assertRaises(ValueError):
            protocol.transfer(firmware, "FW1")

        self.assertEqual(fake.writes, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
