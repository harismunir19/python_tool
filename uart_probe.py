
import serial
import time

PORT = "COM3"
BAUDRATE = 115200

try:
    with serial.Serial(
        PORT,
        BAUDRATE,
        timeout=0.2,
        write_timeout=2
    ) as ser:

        ser.reset_input_buffer()

        input(
            "Keep PC13 released, press the board RESET button, "
            "then press ENTER here..."
        )

        ser.write(b"U")
        ser.flush()

        print("Sent command U. Waiting for STM32 response...")

        received = bytearray()
        deadline = time.monotonic() + 5

        while time.monotonic() < deadline:
            data = ser.read(ser.in_waiting or 1)
            if data:
                received.extend(data)

        print("Received bytes:", received.hex(" ").upper())

        if 0x15 in received:
            print("SUCCESS: STM32 returned NACK.")
            print("UART communication is working.")
        elif 0x06 in received:
            print("Received ACK. Unexpected at this test stage.")
        else:
            print("No expected response received.")

except serial.SerialException as error:
    print("Serial port error:", error)
