# STM32F103 hardware identity test

This feature reads the PC0-PC3 hardware ID, the MCU's 96-bit unique ID, and
optionally the DBGMCU device/revision ID. It uses a persistent STM32CubeProgrammer
API connection in an isolated helper process, avoiding conflicts between
CubeProgrammer's Qt libraries and the application's PySide6 libraries. It uses
ST-LINK hot-plug mode and does not erase or program Flash. The CPU is halted only
when it was running before the read; the service restores the original GPIO
configuration and CPU state before reporting success. The full
STM32CubeProgrammer installation, including its API DLL, is required.

The bootloader configures PC0-PC3 as GPIO inputs with pull-downs. The SWD
reader also temporarily configures them as pull-down inputs while sampling.
Therefore an unconnected strap reads as `0`; to produce a `1`, the external
strap must drive the pin to 3.3 V. All 16 IDs are read as
`PC0 + 2*PC1 + 4*PC2 + 8*PC3`.

The configured `0x410` device ID and 128 KiB Flash capacity identify the
STM32F1 medium-density family; they do not prove the exact package suffix
`STM32F103RBT6`.

## Safe bench setup

- Use an STM32F103RBT6 board supported by the configured device profile and a
  working ST-LINK connection.
- Connect the board to a stable, current-limited 3.3 V supply and share ground
  with the signal source.
- Confirm PC0-PC3 are available and are not connected to another circuit that
  actively drives them. Disconnect conflicting drivers before testing.
- Set each input low by connecting it to GND, or high by connecting it to
  3.3 V through a 1 kOhm to 10 kOhm series resistor.
- Never apply 5 V to PC0-PC3. Never short the 3.3 V rail to GND.
- Keep the wiring still while taking a sample; monitoring is periodic and can
  miss pulses shorter than the sampling interval and ST-LINK transaction time.

## Manual acceptance checks

1. Connect ST-LINK, scan for the probe, select it, and identify the target.
   Confirm the detected device is supported by the STM32F103RBT6 profile.
2. Record whether the target CPU is running or halted and note the original
   GPIOC settings if they are available from the board's normal debug workflow.
3. Use the four input straps to apply each pattern from `0000` through `1111`,
   with PC0 as the least-significant bit and PC3 as the most-significant bit.
   Select **Read hardware identity** for each pattern.
4. Confirm the displayed hardware ID equals the applied four-bit pattern and
   that the individual PC0-PC3 states are correct.
5. Confirm the 24-character MCU unique ID stays the same across reads. The UID
   is displayed in the UI but intentionally omitted from the activity log.
6. Confirm DBGMCU device ID and revision are shown when readable. For the
   configured STM32F103RBT6 profile, the family device ID should be `0x410`.
7. Repeat while the CPU is initially halted, then repeat while it is running.
   Verify that the initially halted CPU remains halted and the initially
   running CPU resumes after each read.
8. Compare GPIO settings before and after each read. Confirm PC0-PC3 are
   restored and no Flash contents changed.
9. Start monitoring, change a strap, and confirm the displayed hardware ID
   updates. Stop monitoring and confirm no further samples are taken.
10. Disconnect ST-LINK during a read or monitoring session. The operation must
    report an error, stop monitoring, and must not report a successful
    identity if GPIO or CPU-state restoration cannot be verified.

## Automated coverage

The mocked service tests cover all 16 hardware-ID values, UID length and
formatting, device-ID validation, GPIO bit preservation, restoration on
success and failure, and preserving the initial CPU execution state. Backend
tests cover the persistent hot-plug session, core halt/resume, memory access,
and invalid inputs. These tests do not replace the physical-board checks above.
