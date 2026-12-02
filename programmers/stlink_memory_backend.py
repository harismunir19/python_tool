"""Persistent ST-LINK memory access through an isolated CubeProgrammer process."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from enum import Enum
from pathlib import Path
from typing import Callable


class STLinkMemoryError(RuntimeError):
    """Raised when an ST-LINK API operation fails."""


class CoreExecutionState(str, Enum):
    RUNNING = "running"
    HALTED = "halted"


class STLinkMemoryBackend:
    """Keep one CubeProgrammer API connection open for an entire transaction."""

    DHCSR_ADDRESS = 0xE000EDF0
    DHCSR_KEY = 0xA05F0000
    C_DEBUGEN = 1 << 0
    C_HALT = 1 << 1
    C_STEP = 1 << 2
    C_MASKINTS = 1 << 3
    S_HALT = 1 << 17
    _CONTROL_MASK = C_DEBUGEN | C_HALT | C_STEP | C_MASKINTS
    _POLL_INTERVAL_SECONDS = 0.01
    _STATE_TIMEOUT_SECONDS = 1.0
    _RESPONSE_PREFIX = "@@STM32_API@@"

    def __init__(
        self,
        programmer_cli: str | Path,
        probe_serial: str,
        process_factory: Callable = subprocess.Popen,
    ):
        self.programmer_cli = Path(programmer_cli).resolve(strict=True)
        self.probe_serial = str(probe_serial).strip()
        if not self.probe_serial:
            raise ValueError("An ST-LINK serial number is required.")

        self.api_library_path = (
            self.programmer_cli.parent.parent
            / "api"
            / "lib"
            / "CubeProgrammer_API.dll"
        )
        self._process_factory = process_factory
        self._process: subprocess.Popen | None = None
        self._connected = False
        self._saved_control_bits: int | None = None
        self._last_dhcsr: int | None = None
        self._worker_output_tail: list[str] = []
        self.last_output = ""

    def connect(self) -> None:
        if self._connected:
            return
        if not self.api_library_path.is_file():
            raise STLinkMemoryError(
                "The STM32CubeProgrammer API DLL was not found at "
                f"{self.api_library_path}. Install the full CubeProgrammer package."
            )

        project_root = Path(__file__).resolve().parents[1]
        environment = os.environ.copy()
        existing_python_path = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = os.pathsep.join(
            item
            for item in (str(project_root), existing_python_path)
            if item
        )
        try:
            self._process = self._process_factory(
                [
                    sys.executable,
                    "-m",
                    "programmers.stlink_api_worker",
                ],
                cwd=str(project_root),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=environment,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as error:
            raise STLinkMemoryError(
                f"Could not start the isolated CubeProgrammer API process: {error}"
            ) from error

        try:
            self._request(
                "connect",
                api_library_path=str(self.api_library_path),
                probe_serial=self.probe_serial,
            )
            self._connected = True
            self.last_output = (
                f"Connected to ST-LINK {self.probe_serial} in hot-plug mode."
            )
        except Exception:
            self._stop_process()
            raise

    def close(self) -> None:
        process = self._process
        if process is None:
            return

        close_error = None
        try:
            if process.poll() is None:
                try:
                    self._request("close")
                except STLinkMemoryError as error:
                    close_error = error
        finally:
            self._connected = False
            self._stop_process()
        if close_error is not None:
            raise close_error

    def _stop_process(self) -> None:
        process = self._process
        self._process = None
        self._connected = False
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        else:
            process.wait()

    def __enter__(self) -> STLinkMemoryBackend:
        self.connect()
        return self

    def __exit__(self, _exc_type, _exc_value, _traceback) -> None:
        del _exc_type, _exc_value, _traceback
        self.close()

    def _ensure_connected(self) -> None:
        if not self._connected:
            raise STLinkMemoryError("The persistent ST-LINK connection is not open.")

    def _request(self, operation: str, **payload) -> dict:
        process = self._process
        if process is None or process.poll() is not None:
            return_code = None if process is None else process.returncode
            raise STLinkMemoryError(
                "The isolated CubeProgrammer API process is not running"
                + (
                    "."
                    if return_code is None
                    else f" (exit code {return_code})."
                )
            )
        if process.stdin is None or process.stdout is None:
            raise STLinkMemoryError(
                "The isolated CubeProgrammer API process has no IPC streams."
            )

        request = {"operation": operation, **payload}
        try:
            process.stdin.write(json.dumps(request) + "\n")
            process.stdin.flush()
            while True:
                line = process.stdout.readline()
                if not line:
                    return_code = process.poll()
                    details = "\n".join(self._worker_output_tail[-10:])
                    raise STLinkMemoryError(
                        "The isolated CubeProgrammer API process closed its "
                        "response stream"
                        + (
                            "."
                            if return_code is None
                            else f" (exit code {return_code})."
                        )
                        + (f"\nWorker output:\n{details}" if details else "")
                    )
                if line.startswith(self._RESPONSE_PREFIX):
                    response = json.loads(
                        line[len(self._RESPONSE_PREFIX) :]
                    )
                    break
                self._worker_output_tail.append(line.rstrip())
                del self._worker_output_tail[:-20]
        except (BrokenPipeError, OSError, json.JSONDecodeError) as error:
            raise STLinkMemoryError(
                f"Communication with the CubeProgrammer API process failed: {error}"
            ) from error

        if not response.get("ok"):
            message = response.get("error", "Unknown CubeProgrammer API error.")
            self.last_output = message
            raise STLinkMemoryError(message)
        return response

    def read_memory(self, address: int, size: int) -> bytes:
        self._ensure_connected()
        if (
            not 0 <= address <= 0xFFFFFFFF
            or not 0 < size <= 0xFFFFFFFF
            or address + size > 0x100000000
        ):
            raise ValueError("Invalid memory address or read size.")

        response = self._request(
            "read",
            address=address,
            size=size,
        )
        try:
            data = bytes.fromhex(response["data"])
        except (KeyError, ValueError) as error:
            raise STLinkMemoryError(
                "The CubeProgrammer API process returned invalid memory data."
            ) from error
        if len(data) != size:
            raise STLinkMemoryError(
                f"Incomplete memory read at 0x{address:08X}: "
                f"expected {size} bytes, got {len(data)}."
            )
        return data

    def write_memory(self, address: int, data: bytes) -> None:
        self._ensure_connected()
        if not 0 <= address <= 0xFFFFFFFF or not data:
            raise ValueError("Invalid memory address or empty write.")
        if len(data) > 0xFFFFFFFF or address + len(data) > 0x100000000:
            raise ValueError("Memory write exceeds the address space.")
        self._request(
            "write",
            address=address,
            data=data.hex(),
        )

    def read_word(self, address: int) -> int:
        if address % 4:
            raise ValueError("32-bit memory reads must be word-aligned.")
        return int.from_bytes(self.read_memory(address, 4), "little")

    def write_word(self, address: int, value: int) -> None:
        if address % 4:
            raise ValueError("32-bit memory writes must be word-aligned.")
        if not 0 <= value <= 0xFFFFFFFF:
            raise ValueError("32-bit memory values must be between 0 and 0xFFFFFFFF.")
        self.write_memory(address, value.to_bytes(4, "little"))

    def get_execution_state(self) -> CoreExecutionState:
        self._last_dhcsr = self.read_word(self.DHCSR_ADDRESS)
        self.last_output = f"DHCSR=0x{self._last_dhcsr:08X}"
        return (
            CoreExecutionState.HALTED
            if self._last_dhcsr & self.S_HALT
            else CoreExecutionState.RUNNING
        )

    def halt(self) -> str:
        if self._last_dhcsr is None:
            self._last_dhcsr = self.read_word(self.DHCSR_ADDRESS)
        self._saved_control_bits = self._last_dhcsr & self._CONTROL_MASK
        halt_control = (
            (self._saved_control_bits & ~(self.C_HALT | self.C_STEP))
            | self.C_DEBUGEN
            | self.C_HALT
        )
        self.write_word(
            self.DHCSR_ADDRESS, self.DHCSR_KEY | halt_control
        )
        deadline = time.monotonic() + self._STATE_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            self._last_dhcsr = self.read_word(self.DHCSR_ADDRESS)
            if self._last_dhcsr & self.S_HALT:
                self.last_output = f"Core halted (DHCSR=0x{self._last_dhcsr:08X})."
                return self.last_output
            time.sleep(self._POLL_INTERVAL_SECONDS)
        self.last_output = f"Core did not halt (DHCSR=0x{self._last_dhcsr:08X})."
        raise STLinkMemoryError(self.last_output)

    def run(self) -> str:
        if self._saved_control_bits is None:
            raise STLinkMemoryError("No original core state is available to restore.")

        original_control = self._saved_control_bits
        resume_control = (
            (original_control & ~(self.C_HALT | self.C_STEP))
            | self.C_DEBUGEN
        )
        self.write_word(self.DHCSR_ADDRESS, self.DHCSR_KEY | resume_control)

        deadline = time.monotonic() + self._STATE_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            self._last_dhcsr = self.read_word(self.DHCSR_ADDRESS)
            if not self._last_dhcsr & self.S_HALT:
                if not original_control & self.C_DEBUGEN:
                    restored_control = original_control & ~(self.C_HALT | self.C_STEP)
                    self.write_word(
                        self.DHCSR_ADDRESS, self.DHCSR_KEY | restored_control
                    )
                self._saved_control_bits = None
                self.last_output = f"Core resumed (DHCSR=0x{self._last_dhcsr:08X})."
                return self.last_output
            time.sleep(self._POLL_INTERVAL_SECONDS)

        self.last_output = f"Core remained halted (DHCSR=0x{self._last_dhcsr:08X})."
        raise STLinkMemoryError(self.last_output)
