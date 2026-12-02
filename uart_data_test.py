
import serial
import struct
import time
import zlib

PORT = "COM3"
BAUDRATE = 115200

ACK = 0x06
NACK = 0x15

try:
    with serial.Serial(
        PORT,
        BAUDRATE,
        timeout=2,
        write_timeout=2
    ) as ser:

        input(
            "Keep PC13 released, press RESET, "
            "then press ENTER..."
        )

        # Discard the startup debug message.
        ser.reset_input_buffer()

        # Select FW1.
        ser.write(b"U")
        ser.flush()
        time.sleep(0.2)

        # Send one byte of test firmware.
        test_data = b"\xAA"
        firmware_size = len(test_data)

        # Deliberately make the CRC incorrect.
        actual_crc = zlib.crc32(test_data) & 0xFFFFFFFF
        incorrect_crc = actual_crc ^ 0x00000001

        metadata = struct.pack(
            "<II",
            firmware_size,
            incorrect_crc
        )

        ser.write(metadata)
        ser.flush()

        print("Sent FW1 command.")
        print("Sent metadata: size=1, deliberately incorrect CRC.")

        # Stage 1: Metadata ACK.
        metadata_response = ser.read(1)

        print("Metadata response:", metadata_response.hex(" ").upper())

        if metadata_response != bytes([ACK]):
            raise RuntimeError("Metadata was not accepted.")

        # Stage 2: Send the test data.
        ser.write(test_data)
        ser.flush()

        chunk_response = ser.read(1)

        print("Chunk response:", chunk_response.hex(" ").upper())

        if chunk_response != bytes([ACK]):
            raise RuntimeError("STM32 did not acknowledge the data chunk.")

        # Stage 3: STM32 should reject the incorrect CRC.
        crc_response = ser.read(1)

        print("CRC response:", crc_response.hex(" ").upper())

        if crc_response == bytes([NACK]):
            print("\nSUCCESS: Firmware data reception is working.")
            print("STM32 detected the incorrect CRC and rejected the data.")
            print("Flash erase/programming should not have started.")

        elif crc_response == bytes([ACK]):
            print("\nUNEXPECTED: STM32 accepted the CRC.")

        else:
            print("\nFAILURE: No valid CRC response received.")

except serial.SerialException as error:
    print("Serial connection error:", error)

except RuntimeError as error:
    print("TEST FAILED:", error)
