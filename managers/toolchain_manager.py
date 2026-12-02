
import os
import platform
import shutil
import subprocess
from pathlib import Path


class ToolchainManager:
    """Detect and inspect external tools used by the firmware manager."""

    COMMAND_TIMEOUT = 10

    TOOL_DEFINITIONS = {
        "git": {
            "commands": ["git"],
            "version_args": ["--version"],
            "required": True,
        },
        "arm_gcc": {
            "commands": ["arm-none-eabi-gcc"],
            "version_args": ["--version"],
            "required": True,
        },
        "arm_g++": {
            "commands": ["arm-none-eabi-g++"],
            "version_args": ["--version"],
            "required": False,
        },
        "objcopy": {
            "commands": ["arm-none-eabi-objcopy"],
            "version_args": ["--version"],
            "required": True,
        },
        "objdump": {
            "commands": ["arm-none-eabi-objdump"],
            "version_args": ["--version"],
            "required": True,
        },
        "size": {
            "commands": ["arm-none-eabi-size"],
            "version_args": ["--version"],
            "required": True,
        },
        "make": {
            "commands": ["make", "mingw32-make"],
            "version_args": ["--version"],
            "required": True,
        },
        "rm": {
            "commands": ["rm"],
            "version_args": ["--version"],
            "required": False,
        },
        "stm32_programmer": {
            "commands": ["STM32_Programmer_CLI"],
            "version_args": ["-h"],
            "required": False,
        },
    }

    def __init__(self):
        self.system = platform.system()

    def _find_executable(self, commands):
        """Find an executable using PATH."""

        for command in commands:
            executable = shutil.which(command)

            if executable:
                return str(Path(executable).resolve())

        return None

    def _find_stm32_programmer(self):
        """Find STM32CubeProgrammer CLI in PATH or common Windows locations."""

        executable = self._find_executable(
            ["STM32_Programmer_CLI"]
        )

        if executable:
            return executable

        if self.system != "Windows":
            return None

        roots = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
        ]

        relative_path = Path(
            "STMicroelectronics/STM32Cube/"
            "STM32CubeProgrammer/bin/STM32_Programmer_CLI.exe"
        )

        for root in roots:
            candidate = root / relative_path

            if candidate.is_file():
                return str(candidate.resolve())

        return None

    def _get_version(self, executable, arguments):
        """Execute a version command and return its output."""

        try:
            result = subprocess.run(
                [executable] + arguments,
                capture_output=True,
                text=True,
                timeout=self.COMMAND_TIMEOUT,
                check=False,
            )

            output = result.stdout.strip() or result.stderr.strip()

            if output:
                first_line = output.splitlines()[0].strip()
                return first_line

            return None

        except (OSError, subprocess.TimeoutExpired):
            return None

    def _get_compiler_target(self, executable):
        """Identify the compiler target architecture."""

        try:
            result = subprocess.run(
                [executable, "-dumpmachine"],
                capture_output=True,
                text=True,
                timeout=self.COMMAND_TIMEOUT,
                check=False,
            )

            if result.returncode == 0:
                return result.stdout.strip() or None

        except (OSError, subprocess.TimeoutExpired):
            pass

        return None

    def _inspect_tool(self, name, definition):
        """Inspect one tool and return structured information."""

        if name == "stm32_programmer":
            executable = self._find_stm32_programmer()
        else:
            executable = self._find_executable(
                definition["commands"]
            )

        result = {
            "installed": executable is not None,
            "available": False,
            "path": executable,
            "version": None,
            "required": definition["required"],
            "error": None,
        }

        if not executable:
            result["error"] = "Executable not found."
            return result

        version = self._get_version(
            executable,
            definition["version_args"],
        )

        result["available"] = version is not None
        result["version"] = version

        if not result["available"]:
            result["error"] = (
                "Executable found, but version command failed."
            )

        if name == "arm_gcc" and result["available"]:
            result["target"] = self._get_compiler_target(executable)

        return result

    def detect_all(self):
        """Detect all supported tools."""

        tools = {}

        for name, definition in self.TOOL_DEFINITIONS.items():
            tools[name] = self._inspect_tool(name, definition)

        missing_required = [
            name
            for name, info in tools.items()
            if info["required"] and not info["available"]
        ]

        return {
            "platform": self.system,
            "tools": tools,
            "summary": {
                "total": len(tools),
                "available": sum(
                    1 for info in tools.values()
                    if info["available"]
                ),
                "missing_required": missing_required,
                "ready_for_build": len(missing_required) == 0,
            },
        }


if __name__ == "__main__":
    manager = ToolchainManager()
    report = manager.detect_all()

    print("\nSTM32 Firmware Manager - Toolchain Report")
    print("=" * 55)

    print(f"Operating System: {report['platform']}")

    for name, info in report["tools"].items():
        print(f"\n{name}")

        if info["available"]:
            print("  Status: Available")
            print(f"  Path:   {info['path']}")
            print(f"  Version: {info['version']}")

            if "target" in info:
                print(f"  Target: {info['target']}")
        elif info["installed"]:
            print("  Status: Found, but could not execute correctly")
            print(f"  Path: {info['path']}")
            print(f"  Error: {info['error']}")
        else:
            print("  Status: Not found")

    print("\n" + "=" * 55)
    print("Available tools:", report["summary"]["available"])
    print("Total tools:", report["summary"]["total"])
    print("Missing required tools:", report["summary"]["missing_required"])
    print("Ready for build:", report["summary"]["ready_for_build"])
