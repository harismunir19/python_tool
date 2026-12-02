
"""UART protocol for the STM32F103RBT6 custom bootloader."""

import math
import struct
import time
import zlib


class BootloaderError(Exception):
    """Raised when the bootloader transfer fails."""


class UARTBootloaderProtocol:
    ACK = 0x06
    NACK = 0x15

    CHUNK_SIZE = 128
    MAX_FIRMWARE_SIZE = 0xE000

    COMMAND_DELAY = 0.1
    METADATA_DELAY = 0.01

    SLOTS = {
        "FW1": b"U",
        "FW2": b"V",
    }

    def __init__(
        self,
        serial_port,
        ack_timeout=10.0,
        command_delay=COMMAND_DELAY,
        progress_callback=None,
    ):
        if serial_port is None:
            raise ValueError("A serial port connection is required.")

        if (
            isinstance(ack_timeout, bool)
            or not isinstance(ack_timeout, (int, float))
            or not math.isfinite(ack_timeout)
            or ack_timeout <= 0
        ):
            raise ValueError("ACK timeout must be a positive finite number.")

        if (
            isinstance(command_delay, bool)
            or not isinstance(command_delay, (int, float))
            or not math.isfinite(command_delay)
            or command_delay < 0
        ):
            raise ValueError("Command delay must be a non-negative finite number.")

        if progress_callback is not None and not callable(progress_callback):
            raise TypeError("Progress callback must be callable.")

        self.serial = serial_port
        self.ack_timeout = float(ack_timeout)
        self.command_delay = float(command_delay)
        self.progress_callback = progress_callback

    def _discard_stale_input(self):
        """
        Discard bytes left in the UART receive buffer before a new transfer.

        This prevents startup debug text or responses from a previous
        communication attempt from being interpreted as protocol ACKs.
        """
        try:
            if hasattr(self.serial, "is_open") and not self.serial.is_open:
                raise BootloaderError("The serial port is not open.")

            reset_input_buffer = getattr(
                self.serial,
                "reset_input_buffer",
                None,
            )

            if not callable(reset_input_buffer):
                raise BootloaderError(
                    "The serial connection does not support input-buffer cleanup."
                )

            reset_input_buffer()

        except BootloaderError:
            raise

        except Exception as error:
            raise BootloaderError(
                f"Could not clear stale UART input data: {error}"
            ) from error

    def _write(self, data, stage):
        """Write all supplied bytes and flush the UART output."""
        try:
            written = self.serial.write(data)

            if written != len(data):
                raise BootloaderError(
                    f"Incomplete UART transmission during {stage}: "
                    f"sent {written!r} of {len(data)} bytes."
                )

            self.serial.flush()

        except BootloaderError:
            raise

        except Exception as error:
            raise BootloaderError(
                f"UART write failed during {stage}: {error}"
            ) from error

    def _read_ack(self, stage):
        """Wait for exactly one ACK or raise a descriptive error."""
        previous_timeout = getattr(self.serial, "timeout", None)
        timeout_changed = hasattr(self.serial, "timeout")

        try:
            if timeout_changed:
                self.serial.timeout = self.ack_timeout

            response = self.serial.read(1)

        except Exception as error:
            raise BootloaderError(
                f"UART read failed during {stage}: {error}"
            ) from error

        finally:
            if timeout_changed:
                try:
                    self.serial.timeout = previous_timeout
                except Exception:
                    pass

        if not response:
            raise BootloaderError(
                f"Timeout waiting for ACK during: {stage}"
            )

        if len(response) != 1:
            raise BootloaderError(
                f"Invalid UART response length during: {stage}"
            )

        value = response[0]

        if value == self.NACK:
            raise BootloaderError(
                f"Bootloader returned NACK during: {stage}"
            )

        if value != self.ACK:
            raise BootloaderError(
                f"Unexpected response 0x{value:02X} during: {stage}"
            )

    def _report_progress(self, stage, completed, total):
        if self.progress_callback is not None:
            self.progress_callback(stage, completed, total)

    def _send_pass(self, firmware, stage):
        """Send firmware in 128-byte chunks, waiting for each ACK."""
        total = len(firmware)

        for offset in range(0, total, self.CHUNK_SIZE):
            chunk = firmware[offset:offset + self.CHUNK_SIZE]

            self._write(chunk, stage)
            self._read_ack(stage)

            completed = min(offset + len(chunk), total)
            self._report_progress(stage, completed, total)

    def transfer(self, firmware, slot):
        """
        Transfer firmware to FW1 or FW2 using the two-pass protocol.

        Protocol sequence:
            1. Clear stale incoming UART data.
            2. Send slot command.
            3. Send 4-byte little-endian size.
            4. Send 4-byte little-endian CRC32.
            5. Receive metadata ACK.
            6. Send first firmware pass, ACK per chunk.
            7. Receive first-pass CRC ACK.
            8. Receive Flash erase ACK.
            9. Send second firmware pass, ACK per chunk.
           10. Receive final Flash CRC ACK.

        The bootloader must already be running and waiting for the
        update command before this method is called.

        After an interrupted or failed transfer, reset the STM32 before
        attempting another deployment.
        """
        if slot not in self.SLOTS:
            raise ValueError("Slot must be FW1 or FW2.")

        if not isinstance(firmware, (bytes, bytearray, memoryview)):
            raise TypeError("Firmware must be bytes-like data.")

        firmware = bytes(firmware)

        if not firmware:
            raise ValueError("Firmware file is empty.")

        if len(firmware) > self.MAX_FIRMWARE_SIZE:
            raise ValueError(
                "Firmware exceeds the 56 KB slot capacity."
            )

        firmware_size = len(firmware)
        firmware_crc = zlib.crc32(firmware) & 0xFFFFFFFF

        metadata = struct.pack(
            "<II",
            firmware_size,
            firmware_crc,
        )

        # 1. Discard startup messages or responses left by an earlier
        # communication attempt. Do this before sending the command.
        self._discard_stale_input()

        # 2. Send the update command. The bootloader does not ACK it.
        self._write(self.SLOTS[slot], "slot command")

        if self.command_delay:
            time.sleep(self.command_delay)

        # 3. Send the firmware size.
        self._write(metadata[:4], "firmware size")

        if self.METADATA_DELAY:
            time.sleep(self.METADATA_DELAY)

        # 4. Send the CRC32.
        self._write(metadata[4:], "firmware CRC32")

        # 5. Wait for metadata confirmation.
        self._read_ack("metadata")

        # 6. First pass: validate incoming firmware before erasing Flash.
        self._send_pass(firmware, "first-pass chunk")

        # 7. Bootloader confirms first-pass CRC.
        self._read_ack("first-pass CRC verification")

        # 8. Bootloader confirms Flash erase completion.
        self._read_ack("flash erase")

        # 9. Second pass: program the selected Flash slot.
        self._send_pass(firmware, "second-pass chunk")

        # 10. Bootloader confirms CRC of programmed Flash.
        self._read_ack("final flash CRC verification")

        self._report_progress(
            "complete",
            firmware_size,
            firmware_size,
        )

        return {
            "slot": slot,
            "size": firmware_size,
            "crc32": f"0x{firmware_crc:08X}",
            "status": "success",
        }
