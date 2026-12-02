import unittest
from datetime import datetime
from pathlib import Path

from models.device_profile import DeviceProfile
from programmers.stlink_memory_backend import (
    CoreExecutionState,
    STLinkMemoryError,
)
from services.hardware_identification_service import (
    HardwareIdentificationError,
    HardwareIdentificationService,
)


class FakeMemoryBackend:
    def __init__(
        self,
        hardware_id=0,
        execution_state=CoreExecutionState.RUNNING,
        device_id=0x410,
        uid=bytes.fromhex("00112233445566778899AABB"),
    ):
        self.registers = {
            HardwareIdentificationService.RCC_APB2ENR: 0x12340020,
            HardwareIdentificationService.GPIOC_CRL: 0xA5A51234,
            HardwareIdentificationService.GPIOC_ODR: 0xFFFF00A5,
        }
        self.hardware_id = hardware_id
        self.execution_state = execution_state
        self.device_id = device_id
        self.uid = uid
        self.fail_read_address = None
        self.fail_write = None
        self.fail_halt = False
        self.halt_has_no_effect = False
        self.last_output = ""
        self.write_history = []
        self.run_calls = 0
        self.halt_calls = 0

    def get_execution_state(self):
        self.last_output = f"Core status: {self.execution_state.value}"
        return self.execution_state

    def halt(self):
        self.halt_calls += 1
        if self.fail_halt:
            raise STLinkMemoryError("mock halt failed")
        if not self.halt_has_no_effect:
            self.execution_state = CoreExecutionState.HALTED
        return "mock halt request"

    def run(self):
        self.run_calls += 1
        self.execution_state = CoreExecutionState.RUNNING

    def read_word(self, address):
        if address == self.fail_read_address:
            raise STLinkMemoryError("mock register read failed")
        if address == HardwareIdentificationService.GPIOC_IDR:
            return 0xA5A50000 | self.hardware_id
        if address == HardwareIdentificationService.DBGMCU_IDCODE:
            return self.device_id | (0x2000 << 16)
        return self.registers[address]

    def write_word(self, address, value):
        self.write_history.append((address, value))
        if self.fail_write == (address, value):
            raise STLinkMemoryError("mock register write failed")
        self.registers[address] = value

    def read_memory(self, address, size):
        if address != HardwareIdentificationService.UID_BASE:
            raise AssertionError(f"Unexpected memory address: {address:#x}")
        return self.uid[:size]


class TestHardwareIdentificationService(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        project_root = Path(__file__).resolve().parents[1]
        cls.device = DeviceProfile.load(
            project_root
            / "profiles"
            / "stm32"
            / "stm32f103rbt6.json"
        )

    def _service(self, backend):
        return HardwareIdentificationService(
            backend=backend,
            device=self.device,
            clock=lambda: datetime(2026, 12, 1, 12, 0, 0),
        )

    def test_all_hardware_id_values_map_to_pc0_through_pc3(self):
        for expected_id in range(16):
            with self.subTest(hardware_id=expected_id):
                result = self._service(
                    FakeMemoryBackend(hardware_id=expected_id)
                ).identify()
                self.assertEqual(result.hardware_id, expected_id)
                self.assertEqual(
                    result.pin_states,
                    tuple((expected_id >> bit) & 1 for bit in range(4)),
                )
                self.assertEqual(
                    result.hardware_id_hex,
                    f"0x{expected_id:02X}",
                )

    def test_uid_is_read_in_address_order_and_formatted_as_uppercase_hex(self):
        backend = FakeMemoryBackend()
        identity = self._service(backend).identify()

        self.assertEqual(identity.uid, "00112233445566778899AABB")
        self.assertEqual(identity.device_id, 0x410)
        self.assertEqual(identity.revision_id, 0x2000)
        self.assertEqual(identity.mcu_name, "STM32F1 family")
        self.assertNotIn(identity.uid, repr(identity))
        self.assertEqual(
            identity.read_at,
            datetime(2026, 12, 1, 12, 0, 0),
        )

    def test_restores_registers_and_resumes_a_running_target(self):
        backend = FakeMemoryBackend(hardware_id=5)
        original_registers = dict(backend.registers)

        self._service(backend).identify()

        self.assertEqual(backend.registers, original_registers)
        self.assertEqual(backend.halt_calls, 1)
        self.assertEqual(backend.run_calls, 1)
        self.assertEqual(
            backend.execution_state,
            CoreExecutionState.RUNNING,
        )

    def test_does_not_resume_a_target_that_started_halted(self):
        backend = FakeMemoryBackend(
            execution_state=CoreExecutionState.HALTED,
        )

        self._service(backend).identify()

        self.assertEqual(backend.halt_calls, 0)
        self.assertEqual(backend.run_calls, 0)
        self.assertEqual(
            backend.execution_state,
            CoreExecutionState.HALTED,
        )

    def test_unknown_execution_state_fails_before_changing_gpio(self):
        backend = FakeMemoryBackend()
        original_registers = dict(backend.registers)
        backend.get_execution_state = lambda: None

        with self.assertRaisesRegex(
            HardwareIdentificationError,
            "execution state could not be determined",
        ):
            self._service(backend).identify()

        self.assertEqual(backend.registers, original_registers)
        self.assertEqual(backend.write_history, [])
        self.assertEqual(backend.run_calls, 0)

    def test_halt_failure_is_reported_and_run_is_retried(self):
        backend = FakeMemoryBackend()
        backend.fail_halt = True
        original_registers = dict(backend.registers)

        with self.assertRaisesRegex(
            HardwareIdentificationError,
            "mock halt failed",
        ):
            self._service(backend).identify()

        self.assertEqual(backend.registers, original_registers)
        self.assertEqual(backend.run_calls, 1)

    def test_halt_no_effect_includes_status_and_changes_no_gpio(self):
        backend = FakeMemoryBackend()
        backend.halt_has_no_effect = True
        original_registers = dict(backend.registers)

        with self.assertRaisesRegex(
            HardwareIdentificationError,
            "Halt request: mock halt request. Current status: Core status: running",
        ):
            self._service(backend).identify()

        self.assertEqual(backend.registers, original_registers)
        self.assertEqual(backend.write_history, [])
        self.assertEqual(backend.run_calls, 1)

    def test_restores_registers_and_core_after_a_required_read_fails(self):
        backend = FakeMemoryBackend(hardware_id=5)
        original_registers = dict(backend.registers)
        backend.fail_read_address = HardwareIdentificationService.GPIOC_IDR

        with self.assertRaisesRegex(
            HardwareIdentificationError,
            "mock register read failed",
        ):
            self._service(backend).identify()

        self.assertEqual(backend.registers, original_registers)
        self.assertEqual(backend.run_calls, 1)

    def test_invalid_dbgmcu_device_id_fails_and_restores_state(self):
        backend = FakeMemoryBackend(device_id=0x999)
        original_registers = dict(backend.registers)

        with self.assertRaisesRegex(
            HardwareIdentificationError,
            "does not match the selected profile",
        ):
            self._service(backend).identify()

        self.assertEqual(backend.registers, original_registers)
        self.assertEqual(backend.run_calls, 1)

    def test_optional_dbgmcu_read_failure_does_not_fabricate_identity(self):
        backend = FakeMemoryBackend()
        backend.fail_read_address = HardwareIdentificationService.DBGMCU_IDCODE
        messages = []
        service = HardwareIdentificationService(
            backend=backend,
            device=self.device,
            progress_callback=messages.append,
        )

        identity = service.identify()

        self.assertIsNone(identity.device_id)
        self.assertIsNone(identity.revision_id)
        self.assertTrue(
            any("DBGMCU device ID/revision unavailable" in item for item in messages)
        )

    def test_incomplete_uid_fails_but_restores_original_state(self):
        backend = FakeMemoryBackend(uid=b"\x00" * 11)
        original_registers = dict(backend.registers)

        with self.assertRaisesRegex(
            HardwareIdentificationError,
            "incomplete",
        ):
            self._service(backend).identify()

        self.assertEqual(backend.registers, original_registers)
        self.assertEqual(backend.run_calls, 1)

    def test_restoration_error_is_reported_and_other_restores_are_attempted(self):
        backend = FakeMemoryBackend()
        original_registers = dict(backend.registers)
        backend.fail_write = (
            HardwareIdentificationService.GPIOC_ODR,
            original_registers[HardwareIdentificationService.GPIOC_ODR],
        )

        with self.assertRaisesRegex(
            HardwareIdentificationError,
            "Safe restoration failed",
        ):
            self._service(backend).identify()

        restored_addresses = {
            address for address, _ in backend.write_history
        }
        self.assertIn(HardwareIdentificationService.GPIOC_CRL, restored_addresses)
        self.assertIn(HardwareIdentificationService.RCC_APB2ENR, restored_addresses)
        self.assertEqual(backend.run_calls, 1)

    def test_gpio_setup_preserves_unrelated_register_bits(self):
        backend = FakeMemoryBackend(hardware_id=0x0F)
        original_crl = backend.registers[
            HardwareIdentificationService.GPIOC_CRL
        ]
        original_odr = backend.registers[
            HardwareIdentificationService.GPIOC_ODR
        ]
        original_clock = backend.registers[
            HardwareIdentificationService.RCC_APB2ENR
        ]

        self._service(backend).identify()

        expected_crl = (
            original_crl
            & ~HardwareIdentificationService.GPIO_CRL_MASK
        ) | HardwareIdentificationService.GPIO_INPUT_PULL_CONFIG
        expected_odr = original_odr & ~HardwareIdentificationService.GPIO_PIN_MASK
        expected_clock = (
            original_clock | HardwareIdentificationService.GPIO_CLOCK_BIT
        )
        self.assertIn(
            (HardwareIdentificationService.GPIOC_CRL, expected_crl),
            backend.write_history,
        )
        self.assertIn(
            (HardwareIdentificationService.GPIOC_ODR, expected_odr),
            backend.write_history,
        )
        self.assertIn(
            (HardwareIdentificationService.RCC_APB2ENR, expected_clock),
            backend.write_history,
        )
        self.assertTrue(
            {
                address
                for address, _ in backend.write_history
            }.issubset(
                {
                    HardwareIdentificationService.RCC_APB2ENR,
                    HardwareIdentificationService.GPIOC_CRL,
                    HardwareIdentificationService.GPIOC_ODR,
                }
            )
        )


if __name__ == "__main__":
    unittest.main()
