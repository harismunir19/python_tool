"""Isolated CubeProgrammer API host; keep Qt DLLs out of the GUI process."""

from __future__ import annotations

import ctypes
import json
import os
import sys
from pathlib import Path


_RESPONSE_PREFIX = "@@STM32_API@@"


class _Frequencies(ctypes.Structure):
    _fields_ = [
        ("jtagFreq", ctypes.c_uint * 12),
        ("jtagFreqNumber", ctypes.c_uint),
        ("swdFreq", ctypes.c_uint * 12),
        ("swdFreqNumber", ctypes.c_uint),
    ]


class _DebugConnectParameters(ctypes.Structure):
    _fields_ = [
        ("dbgPort", ctypes.c_int),
        ("index", ctypes.c_int),
        ("serialNumber", ctypes.c_char * 33),
        ("firmwareVersion", ctypes.c_char * 20),
        ("targetVoltage", ctypes.c_char * 5),
        ("accessPortNumber", ctypes.c_int),
        ("accessPort", ctypes.c_int),
        ("connectionMode", ctypes.c_int),
        ("resetMode", ctypes.c_int),
        ("isOldFirmware", ctypes.c_int),
        ("freq", _Frequencies),
        ("frequency", ctypes.c_int),
        ("isBridge", ctypes.c_int),
        ("shared", ctypes.c_int),
        ("board", ctypes.c_char * 100),
        ("DBG_Sleep", ctypes.c_int),
        ("speed", ctypes.c_int),
    ]


_InitProgressCallback = ctypes.CFUNCTYPE(None)
_LogMessageCallback = ctypes.CFUNCTYPE(
    None,
    ctypes.c_int,
    ctypes.c_wchar_p,
)
_LoadBarCallback = ctypes.CFUNCTYPE(
    None,
    ctypes.c_int,
    ctypes.c_int,
)


class _DisplayCallbacks(ctypes.Structure):
    _fields_ = [
        ("initProgressBar", _InitProgressCallback),
        ("logMessage", _LogMessageCallback),
        ("loadBar", _LoadBarCallback),
    ]


def _ignore_progress() -> None:
    return None


def _ignore_log_message(message_type: int, message: str | None) -> None:
    del message_type, message


def _ignore_load_bar(current: int, total: int) -> None:
    del current, total


class CubeProgrammerAPISession:
    """Owns the vendor API and its persistent ST-LINK connection."""

    HOTPLUG_MODE = 1
    SWD_PORT = 1

    def __init__(self, api_library_path: str | Path, probe_serial: str, api=None):
        self.api_library_path = Path(api_library_path).resolve(strict=True)
        self.probe_serial = str(probe_serial).strip()
        if not self.probe_serial:
            raise ValueError("An ST-LINK serial number is required.")
        self._dll_directory_handles = []
        self._api = api if api is not None else self._load_api()
        self._callbacks = _DisplayCallbacks(
            _InitProgressCallback(_ignore_progress),
            _LogMessageCallback(_ignore_log_message),
            _LoadBarCallback(_ignore_load_bar),
        )
        self._bind_api_functions()
        self._probe_list = ctypes.POINTER(_DebugConnectParameters)()
        self._enumeration_loaded = False
        self._connection_attempted = False
        self.connected = False

    def _load_api(self):
        if not self.api_library_path.is_file():
            raise FileNotFoundError(
                f"CubeProgrammer API DLL not found: {self.api_library_path}"
            )

        if hasattr(os, "add_dll_directory"):
            for directory in (
                self.api_library_path.parent,
                self.api_library_path.parent.parent.parent / "bin",
            ):
                if directory.is_dir():
                    self._dll_directory_handles.append(
                        os.add_dll_directory(str(directory))
                    )

        try:
            return ctypes.CDLL(str(self.api_library_path))
        except OSError as error:
            raise RuntimeError(
                f"Could not load CubeProgrammer API at "
                f"{self.api_library_path}: {error}"
            ) from error

    def _bind_api_functions(self) -> None:
        api = self._api
        api.setLoadersPath.argtypes = [ctypes.c_char_p]
        api.setLoadersPath.restype = None
        api.setDisplayCallbacks.argtypes = [_DisplayCallbacks]
        api.setDisplayCallbacks.restype = None
        api.setVerbosityLevel.argtypes = [ctypes.c_int]
        api.setVerbosityLevel.restype = None
        api.getStLinkEnumerationList.argtypes = [
            ctypes.POINTER(ctypes.POINTER(_DebugConnectParameters)),
            ctypes.c_int,
        ]
        api.getStLinkEnumerationList.restype = ctypes.c_int
        api.connectStLink.argtypes = [_DebugConnectParameters]
        api.connectStLink.restype = ctypes.c_int
        api.readMemory.argtypes = [
            ctypes.c_uint,
            ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte)),
            ctypes.c_uint,
        ]
        api.readMemory.restype = ctypes.c_int
        api.writeMemory.argtypes = [
            ctypes.c_uint,
            ctypes.POINTER(ctypes.c_char),
            ctypes.c_uint,
        ]
        api.writeMemory.restype = ctypes.c_int
        api.freeLibraryMemory.argtypes = [ctypes.c_void_p]
        api.freeLibraryMemory.restype = None
        api.disconnect.argtypes = []
        api.disconnect.restype = None
        api.deleteInterfaceList.argtypes = []
        api.deleteInterfaceList.restype = None

    def connect(self) -> None:
        loaders_path = self.api_library_path.parent.parent.parent / "bin"
        self._api.setLoadersPath(os.fsencode(str(loaders_path)))
        self._api.setDisplayCallbacks(self._callbacks)
        self._api.setVerbosityLevel(0)
        self._probe_list = ctypes.POINTER(_DebugConnectParameters)()
        count = self._api.getStLinkEnumerationList(
            ctypes.byref(self._probe_list), 0
        )
        self._enumeration_loaded = True
        if count <= 0 or not self._probe_list:
            raise RuntimeError(
                "No ST-LINK probes were returned by the CubeProgrammer API."
            )

        selected = None
        for index in range(count):
            probe = self._probe_list[index]
            serial = bytes(probe.serialNumber).split(b"\0", 1)[0].decode(
                "ascii", errors="replace"
            )
            if serial == self.probe_serial:
                selected = _DebugConnectParameters.from_buffer_copy(
                    ctypes.string_at(
                        ctypes.byref(probe),
                        ctypes.sizeof(_DebugConnectParameters),
                    )
                )
                break

        if selected is None:
            raise RuntimeError(
                f"ST-LINK probe {self.probe_serial} is no longer available."
            )

        selected.dbgPort = self.SWD_PORT
        selected.connectionMode = self.HOTPLUG_MODE
        selected.shared = 0
        self._connection_attempted = True
        result = self._api.connectStLink(selected)
        if result != 0:
            raise RuntimeError(
                f"CubeProgrammer could not connect to ST-LINK "
                f"(API error {result})."
            )
        self.connected = True

    def read_memory(self, address: int, size: int) -> bytes:
        if not self.connected:
            raise RuntimeError("The persistent ST-LINK connection is not open.")
        data_pointer = ctypes.POINTER(ctypes.c_ubyte)()
        result = self._api.readMemory(
            address, ctypes.byref(data_pointer), size
        )
        try:
            if result != 0:
                raise RuntimeError(
                    f"ST-LINK read failed at 0x{address:08X} "
                    f"(API error {result})."
                )
            if not data_pointer:
                raise RuntimeError(
                    f"ST-LINK returned no data at 0x{address:08X}."
                )
            return ctypes.string_at(data_pointer, size)
        finally:
            if data_pointer:
                self._api.freeLibraryMemory(
                    ctypes.cast(data_pointer, ctypes.c_void_p)
                )

    def write_memory(self, address: int, data: bytes) -> None:
        if not self.connected:
            raise RuntimeError("The persistent ST-LINK connection is not open.")
        buffer = (ctypes.c_char * len(data)).from_buffer_copy(data)
        result = self._api.writeMemory(address, buffer, len(data))
        if result != 0:
            raise RuntimeError(
                f"ST-LINK write failed at 0x{address:08X} "
                f"(API error {result})."
            )

    def close(self) -> None:
        try:
            if self._connection_attempted:
                self._api.disconnect()
        finally:
            self.connected = False
            self._connection_attempted = False
            if self._enumeration_loaded:
                self._api.deleteInterfaceList()
                self._enumeration_loaded = False
                self._probe_list = ctypes.POINTER(_DebugConnectParameters)()


def _send_response(response: dict) -> None:
    sys.stdout.write(_RESPONSE_PREFIX + json.dumps(response) + "\n")
    sys.stdout.flush()


def _serve() -> None:
    session = None
    for line in sys.stdin:
        try:
            request = json.loads(line)
            operation = request["operation"]
            if operation == "connect":
                if session is not None:
                    raise RuntimeError("An ST-LINK session is already active.")
                session = CubeProgrammerAPISession(
                    request["api_library_path"],
                    request["probe_serial"],
                )
                try:
                    session.connect()
                except Exception:
                    session.close()
                    session = None
                    raise
                response = {"ok": True}
            elif operation == "read":
                if session is None:
                    raise RuntimeError("No ST-LINK API session is active.")
                data = session.read_memory(
                    int(request["address"]),
                    int(request["size"]),
                )
                response = {"ok": True, "data": data.hex()}
            elif operation == "write":
                if session is None:
                    raise RuntimeError("No ST-LINK API session is active.")
                session.write_memory(
                    int(request["address"]),
                    bytes.fromhex(request["data"]),
                )
                response = {"ok": True}
            elif operation == "close":
                if session is not None:
                    session.close()
                    session = None
                _send_response({"ok": True})
                return
            else:
                raise ValueError(f"Unknown operation: {operation!r}")
            _send_response(response)
        except Exception as error:
            _send_response(
                {
                    "ok": False,
                    "error": f"{type(error).__name__}: {error}",
                }
            )

    if session is not None:
        session.close()


if __name__ == "__main__":
    _serve()
