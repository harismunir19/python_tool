
import serial
import struct
import time

PORT = "COM3"
BAUDRATE = 115200

ACK = 0x06
NACK = 0x15

try:
    with serial.Serial(
        PORT,
        BAUDRATE,
        timeout=0.2,
        write_timeout=2
    ) as ser:

        input(
            "Keep PC13 released, press RESET, "
            "then press ENTER..."
        )

        # Discard startup text before starting the protocol test.
        ser.reset_input_buffer()

        # Step 1: Select FW1.
        ser.write(b"U")
        ser.flush()

        time.sleep(0.2)

        # Step 2: Send test metadata.
        # Size = 1 byte; CRC = 0.
        metadata = struct.pack("<II", 1, 0)

        ser.write(metadata)
        ser.flush()

        print("Sent U command.")
        print("Sent test metadata: size=1, CRC=0")
        print("Waiting for STM32 responses...")

        received = bytearray()
        deadline = time.monotonic() + 9

        while time.monotonic() < deadline:
            data = ser.read(ser.in_waiting or 1)

            if data:
                received.extend(data)

        print("Received:", received.hex(" ").upper())

        if received and received[0] == ACK:
            print("SUCCESS: Metadata was accepted.")

            if len(received) > 1 and received[1] == NACK:
                print("EXPECTED: Firmware data timeout NACK.")
                print("First protocol stage is working.")

        elif received and received[0] == NACK:
            print("FAILURE: STM32 rejected or could not receive metadata.")

        else:
            print("FAILURE: No expected metadata response.")

except serial.SerialException as error:
    print("Serial connection error:", error)
