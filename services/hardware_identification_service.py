from __future__ import annotations

from datetime import datetime
from typing import Callable

from models.device_profile import DeviceProfile
from models.hardware_identity import HardwareIdentity
from programmers.stlink_memory_backend import (
    CoreExecutionState,
    STLinkMemoryBackend,
    STLinkMemoryError,
)


class HardwareIdentificationError(RuntimeError):
    """Raised when hardware identification or safe restoration fails."""


class HardwareIdentificationService:
    RCC_APB2ENR = 0x40021018
    GPIOC_CRL = 0x40011000
    GPIOC_IDR = 0x40011008
    GPIOC_ODR = 0x4001100C
    UID_BASE = 0x1FFFF7E8
    DBGMCU_IDCODE = 0xE0042000

    GPIO_CLOCK_BIT = 1 << 4
    GPIO_PIN_MASK = 0x0F
    GPIO_CRL_MASK = 0xFFFF
    GPIO_INPUT_PULL_CONFIG = 0x8888
    UID_SIZE_BYTES = 12

    def __init__(
        self,
        backend: STLinkMemoryBackend,
        device: DeviceProfile,
        progress_callback: Callable[[str], None] | None = None,
        clock: Callable[[], datetime] = datetime.now,
    ):
        self.backend = backend
        self.device = device
        self.progress_callback = progress_callback
        self.clock = clock

    def _report(self, message: str) -> None:
        if self.progress_callback is not None:
            self.progress_callback(message)

    def _write_and_verify(self, address: int, value: int, label: str) -> None:
        self.backend.write_word(address, value)
        actual = self.backend.read_word(address)
        if actual != value:
            raise HardwareIdentificationError(
                f"{label} did not retain the requested value."
            )

    def _restore_registers(
        self,
        original_values: dict[int, tuple[int, str]],
    ) -> list[str]:
        errors = []
        restore_order = (
            self.GPIOC_ODR,
            self.GPIOC_CRL,
            self.RCC_APB2ENR,
        )
        for address in restore_order:
            original = original_values.get(address)
            if original is None:
                continue
            value, label = original
            try:
                self._write_and_verify(address, value, label)
            except (
                OSError,
                STLinkMemoryError,
                HardwareIdentificationError,
            ) as error:
                errors.append(f"{label}: {error}")
        return errors

    def identify(self) -> HardwareIdentity:
        original_values: dict[int, tuple[int, str]] = {}
        execution_state = None
        halt_attempted = False
        operation_error = None
        restoration_errors = []
        identity_values: tuple[
            int,
            tuple[int, int, int, int],
            str,
            int | None,
            int | None,
        ] | None = None
        device_id = None
        revision_id = None
        optional_read_warning = None

        try:
            self._report("Checking the MCU execution state.")
            execution_state = self.backend.get_execution_state()
            if not isinstance(execution_state, CoreExecutionState):
                raise HardwareIdentificationError(
                    "The MCU execution state could not be determined; "
                    "no GPIO registers were changed."
                )
            if execution_state == CoreExecutionState.RUNNING:
                halt_attempted = True
                halt_output = self.backend.halt()
                state_after_halt = self.backend.get_execution_state()
                if state_after_halt != CoreExecutionState.HALTED:
                    raise HardwareIdentificationError(
                        "The MCU did not halt for identification. "
                        f"Halt request: {halt_output or '(empty)'}. "
                        f"Current status: "
                        f"{self.backend.last_output or '(empty)'}"
                    )

            self._report("Saving the original GPIO settings.")
            original_values = {
                self.RCC_APB2ENR: (
                    self.backend.read_word(self.RCC_APB2ENR),
                    "GPIOC clock",
                ),
                self.GPIOC_CRL: (
                    self.backend.read_word(self.GPIOC_CRL),
                    "GPIOC configuration",
                ),
                self.GPIOC_ODR: (
                    self.backend.read_word(self.GPIOC_ODR),
                    "GPIOC output data",
                ),
            }

            original_clock = original_values[self.RCC_APB2ENR][0]
            original_crl = original_values[self.GPIOC_CRL][0]
            original_odr = original_values[self.GPIOC_ODR][0]
            self._report("Setting PC0-PC3 to input pull-down mode.")
            self._write_and_verify(
                self.RCC_APB2ENR,
                original_clock | self.GPIO_CLOCK_BIT,
                "GPIOC clock",
            )
            self._write_and_verify(
                self.GPIOC_CRL,
                (original_crl & ~self.GPIO_CRL_MASK)
                | self.GPIO_INPUT_PULL_CONFIG,
                "GPIOC configuration",
            )
            self._write_and_verify(
                self.GPIOC_ODR,
                original_odr & ~self.GPIO_PIN_MASK,
                "GPIOC output data",
            )

            self._report("Reading hardware pins and the MCU UID.")
            input_register = self.backend.read_word(self.GPIOC_IDR)
            hardware_id = input_register & self.GPIO_PIN_MASK
            pin_states = (
                hardware_id & 1,
                (hardware_id >> 1) & 1,
                (hardware_id >> 2) & 1,
                (hardware_id >> 3) & 1,
            )

            uid_bytes = self.backend.read_memory(
                self.UID_BASE,
                self.UID_SIZE_BYTES,
            )
            if len(uid_bytes) != self.UID_SIZE_BYTES:
                raise HardwareIdentificationError(
                    "The MCU UID read was incomplete."
                )
            uid = uid_bytes.hex().upper()

            try:
                idcode = self.backend.read_word(self.DBGMCU_IDCODE)
                device_id = idcode & 0x0FFF
                revision_id = (idcode >> 16) & 0xFFFF
                if not self.device.matches_device_id(f"0x{device_id:X}"):
                    raise HardwareIdentificationError(
                        "The DBGMCU device ID does not match the selected "
                        f"profile: 0x{device_id:03X}."
                    )
            except (OSError, STLinkMemoryError) as error:
                optional_read_warning = (
                    f"DBGMCU device ID/revision unavailable: {error}"
                )
                device_id = None
                revision_id = None

            identity_values = (
                hardware_id,
                pin_states,
                uid,
                device_id,
                revision_id,
            )
        except (
            OSError,
            STLinkMemoryError,
            HardwareIdentificationError,
            ValueError,
        ) as error:
            operation_error = str(error)
        finally:
            restoration_errors.extend(
                self._restore_registers(original_values)
            )
            if (
                execution_state == CoreExecutionState.RUNNING
                and halt_attempted
            ):
                try:
                    self.backend.run()
                except (
                    OSError,
                    STLinkMemoryError,
                    HardwareIdentificationError,
                ) as error:
                    restoration_errors.append(f"Target resume: {error}")

        if operation_error or restoration_errors:
            messages = []
            if operation_error:
                messages.append(f"Identification failed: {operation_error}")
            if restoration_errors:
                messages.append(
                    "Safe restoration failed: "
                    + "; ".join(restoration_errors)
                )
            raise HardwareIdentificationError("\n".join(messages))

        if identity_values is None:
            raise HardwareIdentificationError(
                "Identification did not produce a complete result."
            )

        self._report("Hardware identification completed.")
        if optional_read_warning:
            self._report(optional_read_warning)

        (
            hardware_id,
            pin_states,
            uid,
            device_id,
            revision_id,
        ) = identity_values
        pc0, pc1, pc2, pc3 = pin_states
        mcu_name = (
            self.device.part_number
            if self.device.identification_level == "device"
            else f"{self.device.family} family"
        )
        return HardwareIdentity(
            mcu_name=mcu_name,
            hardware_id=hardware_id,
            pc0=pc0,
            pc1=pc1,
            pc2=pc2,
            pc3=pc3,
            uid=uid,
            device_id=device_id,
            revision_id=revision_id,
            read_at=self.clock(),
        )
