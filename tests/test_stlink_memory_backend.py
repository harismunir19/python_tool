import ctypes
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from models.device_profile import DeviceProfile
from programmers.stlink_api_worker import (
    CubeProgrammerAPISession,
    _DebugConnectParameters,
)
from programmers.stlink_memory_backend import (
    CoreExecutionState,
    STLinkMemoryBackend,
    STLinkMemoryError,
)
from services.hardware_identification_service import HardwareIdentificationService


class FakeAPIFunction:
    def __init__(self, callback):
        self.callback = callback
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        return self.callback(*args)


class FakeCubeProgrammerAPI:
    def __init__(self):
        self.probes = (_DebugConnectParameters * 1)()
        self.probes[0].serialNumber = b"066EFF574857847167034233"
        self.memory = {}
        self.allocations = {}
        self.connect_parameters = None
        self.loaders_path = None
        self.display_callbacks = None
        self.disconnect_calls = 0
        self.deleted_lists = 0
        self.functions = {
            "setLoadersPath": FakeAPIFunction(self.set_loaders_path),
            "setDisplayCallbacks": FakeAPIFunction(self.set_display_callbacks),
            "setVerbosityLevel": FakeAPIFunction(lambda _level: None),
            "getStLinkEnumerationList": FakeAPIFunction(self.enumerate),
            "connectStLink": FakeAPIFunction(self.connect),
            "readMemory": FakeAPIFunction(self.read),
            "writeMemory": FakeAPIFunction(self.write),
            "freeLibraryMemory": FakeAPIFunction(self.free),
            "disconnect": FakeAPIFunction(self.on_disconnect),
            "deleteInterfaceList": FakeAPIFunction(self.on_delete_list),
        }

    def __getattr__(self, name):
        try:
            return self.functions[name]
        except KeyError as error:
            raise AttributeError(name) from error

    def enumerate(self, output_list, _shared):
        output = ctypes.cast(
            output_list,
            ctypes.POINTER(ctypes.POINTER(_DebugConnectParameters)),
        )
        output[0] = ctypes.cast(
            self.probes,
            ctypes.POINTER(_DebugConnectParameters),
        )
        return len(self.probes)

    def connect(self, parameters):
        self.connect_parameters = parameters
        return 0

    def set_loaders_path(self, path):
        self.loaders_path = path

    def set_display_callbacks(self, callbacks):
        self.display_callbacks = callbacks

    def read(self, address, output_data, size):
        data = bytes(self.memory.get(address + offset, 0) for offset in range(size))
        allocation = (ctypes.c_ubyte * size).from_buffer_copy(data)
        self.allocations[ctypes.addressof(allocation)] = allocation
        output = ctypes.cast(
            output_data,
            ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte)),
        )
        output[0] = ctypes.cast(
            allocation,
            ctypes.POINTER(ctypes.c_ubyte),
        )
        return 0

    def write(self, address, data_pointer, size):
        data = ctypes.string_at(data_pointer, size)
        for offset, byte in enumerate(data):
            self.memory[address + offset] = byte
        return 0

    def free(self, pointer):
        self.allocations.pop(pointer.value, None)

    def on_disconnect(self):
        self.disconnect_calls += 1

    def on_delete_list(self):
        self.deleted_lists += 1


class FakeStlinkProcess:
    RESPONSE_PREFIX = "@@STM32_API@@"

    def __init__(self):
        self.memory = {}
        self.write_addresses = []
        self.requests = []
        self.responses = []
        self.returncode = None
        self.stdin = SimpleNamespace(write=self._write, flush=lambda: None)
        self.stdout = SimpleNamespace(readline=self._readline)

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.returncode = 0
        return 0

    def terminate(self):
        self.returncode = 0

    def kill(self):
        self.returncode = -9

    def _readline(self):
        if self.responses:
            return self.responses.pop(0)
        return ""

    def _write(self, line):
        request = json.loads(line)
        self.requests.append(request)
        operation = request["operation"]
        if operation == "connect":
            response = {"ok": True}
        elif operation == "read":
            address = request["address"]
            size = request["size"]
            data = bytes(self.memory.get(address + i, 0) for i in range(size))
            response = {"ok": True, "data": data.hex()}
        elif operation == "write":
            address = request["address"]
            data = bytes.fromhex(request["data"])
            self.write_addresses.append(address)
            if address == STLinkMemoryBackend.DHCSR_ADDRESS:
                written = int.from_bytes(data, "little")
                control = written & STLinkMemoryBackend._CONTROL_MASK
                status = (
                    STLinkMemoryBackend.S_HALT
                    if control & STLinkMemoryBackend.C_HALT
                    else 0
                )
                data = (control | status).to_bytes(4, "little")
            for offset, byte in enumerate(data):
                self.memory[address + offset] = byte
            response = {"ok": True}
        elif operation == "close":
            response = {"ok": True}
            self.returncode = 0
        else:
            response = {"ok": False, "error": "Unsupported operation"}
        self.responses.append(
            self.RESPONSE_PREFIX + json.dumps(response) + "\n"
        )


class TestSTLinkMemoryBackend(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        install_dir = Path(self.temp_dir.name)
        self.bin_dir = install_dir / "bin"
        self.bin_dir.mkdir()
        self.cli_path = self.bin_dir / "STM32_Programmer_CLI.exe"
        self.cli_path.touch()
        api_dir = install_dir / "api" / "lib"
        api_dir.mkdir(parents=True)
        (api_dir / "CubeProgrammer_API.dll").touch()
        self.processes = []

    def tearDown(self):
        self.temp_dir.cleanup()

    def _backend(self, serial="066EFF574857847167034233"):
        def create_process(*_args, **_kwargs):
            process = FakeStlinkProcess()
            self.processes.append(process)
            return process

        return STLinkMemoryBackend(
            self.cli_path,
            serial,
            process_factory=create_process,
        )

    @staticmethod
    def _set_word(process, address, value):
        for offset, byte in enumerate(value.to_bytes(4, "little")):
            process.memory[address + offset] = byte

    @staticmethod
    def _get_word(process, address):
        return int.from_bytes(
            bytes(process.memory.get(address + offset, 0) for offset in range(4)),
            "little",
        )

    def test_cubeprogrammer_api_wrapper_uses_selected_probe_and_frees_read_data(self):
        api = FakeCubeProgrammerAPI()
        session = CubeProgrammerAPISession(
            self.cli_path.parent.parent
            / "api"
            / "lib"
            / "CubeProgrammer_API.dll",
            "066EFF574857847167034233",
            api=api,
        )
        session.connect()
        session.write_memory(0x40011000, b"\x88\x88\x00\x00")
        self.assertEqual(
            session.read_memory(0x40011000, 4),
            b"\x88\x88\x00\x00",
        )
        session.close()

        self.assertEqual(ctypes.sizeof(_DebugConnectParameters), 312)
        self.assertEqual(api.connect_parameters.dbgPort, 1)
        self.assertEqual(api.connect_parameters.connectionMode, 1)
        self.assertTrue(
            Path(api.loaders_path.decode()).samefile(self.cli_path.parent)
        )
        self.assertIsNotNone(api.display_callbacks)
        self.assertEqual(api.disconnect_calls, 1)
        self.assertEqual(api.deleted_lists, 1)
        self.assertEqual(api.allocations, {})

    def test_one_isolated_process_spans_connection_and_memory_operations(self):
        backend = self._backend()
        with backend:
            backend.write_word(0x40011000, 0x00008888)
            self.assertEqual(backend.read_word(0x40011000), 0x00008888)

        self.assertEqual(len(self.processes), 1)
        process = self.processes[0]
        self.assertEqual(
            [request["operation"] for request in process.requests],
            ["connect", "write", "read", "close"],
        )
        self.assertIn("CubeProgrammer_API.dll", process.requests[0]["api_library_path"])

    def test_halt_and_resume_preserve_initial_running_state(self):
        backend = self._backend()
        with backend:
            self.assertEqual(
                backend.get_execution_state(),
                CoreExecutionState.RUNNING,
            )
            backend.halt()
            self.assertEqual(
                backend.get_execution_state(),
                CoreExecutionState.HALTED,
            )
            backend.run()
            self.assertEqual(
                backend.get_execution_state(),
                CoreExecutionState.RUNNING,
            )

        process = self.processes[0]
        dhcsr = self._get_word(process, STLinkMemoryBackend.DHCSR_ADDRESS)
        self.assertFalse(dhcsr & STLinkMemoryBackend.S_HALT)
        self.assertFalse(dhcsr & STLinkMemoryBackend.C_DEBUGEN)

    def test_initially_halted_target_is_not_resumed(self):
        backend = self._backend()
        process = FakeStlinkProcess()
        self.processes.append(process)
        backend._process_factory = lambda *_args, **_kwargs: process
        initial = (
            STLinkMemoryBackend.S_HALT
            | STLinkMemoryBackend.C_DEBUGEN
            | STLinkMemoryBackend.C_HALT
        )
        self._set_word(process, STLinkMemoryBackend.DHCSR_ADDRESS, initial)

        with backend:
            self.assertEqual(
                backend.get_execution_state(),
                CoreExecutionState.HALTED,
            )

        self.assertTrue(
            self._get_word(process, STLinkMemoryBackend.DHCSR_ADDRESS)
            & STLinkMemoryBackend.S_HALT
        )
        self.assertNotIn(
            STLinkMemoryBackend.DHCSR_ADDRESS,
            process.write_addresses,
        )

    def test_identification_uses_one_process_through_gpio_restore_and_resume(self):
        backend = self._backend()
        process = FakeStlinkProcess()
        self.processes.append(process)
        backend._process_factory = lambda *_args, **_kwargs: process
        service_type = HardwareIdentificationService
        for address, value in (
            (service_type.RCC_APB2ENR, 0x20),
            (service_type.GPIOC_CRL, 0x1234),
            (service_type.GPIOC_ODR, 0xA5),
            (service_type.GPIOC_IDR, 5),
            (service_type.DBGMCU_IDCODE, 0x410),
        ):
            self._set_word(process, address, value)
        uid = bytes(range(service_type.UID_SIZE_BYTES))
        for offset, byte in enumerate(uid):
            process.memory[service_type.UID_BASE + offset] = byte
        profile = DeviceProfile.load(
            Path(__file__).resolve().parents[1]
            / "profiles"
            / "stm32"
            / "stm32f103rbt6.json"
        )

        with backend:
            identity = HardwareIdentificationService(
                backend,
                profile,
            ).identify()

        self.assertEqual(identity.hardware_id, 5)
        self.assertEqual(identity.device_id, 0x410)
        self.assertEqual(process.requests[0]["operation"], "connect")
        self.assertEqual(process.requests[-1]["operation"], "close")
        self.assertTrue(
            all(request["operation"] != "connect" for request in process.requests[1:])
        )
        for address, expected in (
            (service_type.RCC_APB2ENR, 0x20),
            (service_type.GPIOC_CRL, 0x1234),
            (service_type.GPIOC_ODR, 0xA5),
        ):
            self.assertEqual(self._get_word(process, address), expected)
        dhcsr = self._get_word(process, STLinkMemoryBackend.DHCSR_ADDRESS)
        self.assertFalse(dhcsr & STLinkMemoryBackend.S_HALT)
        self.assertFalse(dhcsr & STLinkMemoryBackend.C_DEBUGEN)

    def test_worker_errors_are_reported_to_caller(self):
        backend = self._backend()
        with backend:
            process = self.processes[0]
            original_writer = process.stdin.write
            process.stdin.write = lambda _line: process.responses.append(
                process.RESPONSE_PREFIX
                + json.dumps({"ok": False, "error": "RuntimeError: API error 7"})
                + "\n"
            )
            with self.assertRaisesRegex(STLinkMemoryError, "API error 7"):
                backend.read_word(0x40011000)
            process.stdin.write = original_writer

    def test_worker_disconnect_errors_are_not_suppressed(self):
        backend = self._backend()
        backend.connect()
        process = self.processes[0]
        process.stdin.write = lambda _line: process.responses.append(
            process.RESPONSE_PREFIX
            + json.dumps({"ok": False, "error": "RuntimeError: disconnect failed"})
            + "\n"
        )

        with self.assertRaisesRegex(STLinkMemoryError, "disconnect failed"):
            backend.close()
        self.assertIsNone(backend._process)

    def test_rejects_invalid_memory_ranges_and_register_values(self):
        with self._backend() as backend:
            with self.assertRaises(ValueError):
                backend.read_memory(0xFFFFFFFF, 2)
            with self.assertRaises(ValueError):
                backend.read_memory(0x40000000, 0)
            with self.assertRaises(ValueError):
                backend.read_memory(0, 0x100000000)
            with self.assertRaises(ValueError):
                backend.read_word(0x40011002)
            with self.assertRaises(ValueError):
                backend.read_word(0x100000000)
            with self.assertRaises(ValueError):
                backend.write_word(0x40011000, 0x100000000)
            with self.assertRaises(ValueError):
                backend.write_word(0x100000000, 0)

    def test_rejects_empty_probe_serial(self):
        with self.assertRaises(ValueError):
            self._backend(serial=" ")


if __name__ == "__main__":
    unittest.main(verbosity=2)
