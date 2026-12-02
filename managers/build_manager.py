
import os
import re
import shutil
import subprocess
import tempfile
import time

from pathlib import Path


class BuildManager:
    """Build STM32 projects using their GNU Make build files."""

    BUILD_TIMEOUT = 600

    def __init__(self, make_executable=None):
        self.make_executable = (
            make_executable or self._find_make()
        )

    @staticmethod
    def _find_make():
        """Find GNU Make on the system."""

        for command in ("make", "mingw32-make"):
            executable = shutil.which(command)

            if executable:
                return executable

        raise FileNotFoundError(
            "GNU Make was not found. Install it and add it to PATH."
        )

    @staticmethod
    def _find_makefile(build_dir):
        """Locate the generated Makefile."""

        for filename in ("makefile", "Makefile"):
            candidate = build_dir / filename

            if candidate.is_file():
                return candidate

        raise FileNotFoundError(
            f"No Makefile found in: {build_dir}"
        )

    @staticmethod
    def _prepare_portable_makefile(project_dir, makefile):
        """
        Create a temporary Makefile with project-relative linker paths.

        The original tracked Makefile remains unchanged.
        """

        linker_script = project_dir / "STM32F103RBTX_FLASH.ld"

        if not linker_script.is_file():
            raise FileNotFoundError(
                f"Linker script not found: {linker_script}"
            )

        content = makefile.read_text(
            encoding="utf-8",
            errors="replace",
        )

        # Replace Windows absolute linker-script paths.
        pattern = r'(?i)[A-Z]\:[\\/][^"\s]*?\.ld'

        corrected_content, replacements = re.subn(
            pattern,
            lambda match: "../" + linker_script.name,
            content,
        )

        # Standard ARM GCC does not support this ST-specific option.
        corrected_content = corrected_content.replace(
            "-fcyclomatic-complexity",
            "",
        )

        if replacements == 0:
            raise RuntimeError(
                "No absolute linker-script path was found "
                "in the generated Makefile. "
                "Review the project's build configuration."
            )

        temporary_file = tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            suffix=".tmp",
            prefix="_firmware_manager_",
            dir=makefile.parent,
            delete=False,
        )

        try:
            temporary_file.write(corrected_content)
            temporary_file.close()

        except Exception:
            temporary_file.close()
            Path(temporary_file.name).unlink(missing_ok=True)
            raise

        return Path(temporary_file.name)

    @staticmethod
    def _temporarily_disable_unsupported_flags(build_dir):
        """
        Temporarily remove unsupported compiler options from
        generated Makefile fragments and preserve original contents.
        """

        backups = {}

        for make_fragment in build_dir.rglob("*.mk"):
            original = make_fragment.read_bytes()

            updated = original.replace(
                b"-fcyclomatic-complexity",
                b"",
            )

            if updated != original:
                backups[make_fragment] = original
                make_fragment.write_bytes(updated)

        return backups

    def build_project(self, project_path, configuration="Debug"):
        """Build one STM32 project and return a structured result."""

        project_dir = Path(project_path).expanduser().resolve()
        build_dir = project_dir / configuration

        result = {
            "project": project_dir.name,
            "project_path": str(project_dir),
            "configuration": configuration,
            "success": False,
            "returncode": None,
            "duration_seconds": 0,
            "artifacts": [],
            "output": "",
            "error": None,
        }

        temporary_makefile = None
        makefile_backups = {}
        start_time = time.monotonic()

        try:
            if not project_dir.is_dir():
                raise FileNotFoundError(
                    f"Project directory not found: {project_dir}"
                )

            if not build_dir.is_dir():
                raise FileNotFoundError(
                    f"Build directory not found: {build_dir}"
                )

            makefile = self._find_makefile(build_dir)

            temporary_makefile = self._prepare_portable_makefile(
                project_dir,
                makefile,
            )

            makefile_backups = (
                self._temporarily_disable_unsupported_flags(
                    build_dir
                )
            )

            command = [
                self.make_executable,
                "-f",
                temporary_makefile.name,
                "all",
            ]

            process = subprocess.run(
                command,
                cwd=str(build_dir),
                capture_output=True,
                text=True,
                timeout=self.BUILD_TIMEOUT,
                check=False,
                errors="replace",
            )

            result["returncode"] = process.returncode

            result["output"] = (
                process.stdout + "\n" + process.stderr
            ).strip()

            artifacts = []

            for extension in (".elf", ".hex", ".bin", ".map"):
                artifacts.extend(
                    str(path.resolve())
                    for path in build_dir.glob(f"*{extension}")
                    if path.is_file()
                )

            result["artifacts"] = artifacts

            elf_files = list(build_dir.glob("*.elf"))

            result["success"] = (
                process.returncode == 0
                and bool(elf_files)
            )

            if process.returncode != 0:
                result["error"] = "Firmware compilation failed."

            elif not elf_files:
                result["error"] = (
                    "Build command completed, but no ELF file was found."
                )

        except subprocess.TimeoutExpired:
            result["error"] = (
                f"Build timed out after {self.BUILD_TIMEOUT} seconds."
            )

        except (OSError, RuntimeError, FileNotFoundError) as exc:
            result["error"] = str(exc)

        finally:
            # Restore every original generated Makefile fragment.
            for path, original_content in makefile_backups.items():
                path.write_bytes(original_content)

            # Remove the temporary Makefile.
            if temporary_makefile and temporary_makefile.exists():
                temporary_makefile.unlink()

            result["duration_seconds"] = round(
                time.monotonic() - start_time,
                2,
            )

        return result

    def build_projects(self, workspace, projects):
        """Build multiple projects sequentially."""

        workspace = Path(workspace).expanduser().resolve()

        results = {}

        for project_name in projects:
            project_path = workspace / project_name

            results[project_name] = self.build_project(
                project_path
            )

        return results


if __name__ == "__main__":

    workspace = (
        Path.home() / "STM32_Firmware_Workspace"
    )

    projects = [
        "bootloader",
        "application-a",
        "application-b",
    ]

    manager = BuildManager()

    results = manager.build_projects(
        workspace,
        projects,
    )

    print("\nSTM32 Firmware Build Report")
    print("=" * 55)

    for project_name, result in results.items():

        print(f"\nProject: {project_name}")

        print(
            f"Status: {'SUCCESS' if result['success'] else 'FAILED'}"
        )

        print(
            f"Duration: {result['duration_seconds']} seconds"
        )

        if result["error"]:
            print(f"Error: {result['error']}")

        if result["artifacts"]:
            print("Generated files:")

            for artifact in result["artifacts"]:
                print(f"  {artifact}")

        if not result["success"] and result["output"]:
            print("\nBuild output (last 20 lines):")

            for line in result["output"].splitlines()[-20:]:
                print(line)

    successful = sum(
        1 for result in results.values()
        if result["success"]
    )

    print("\n" + "=" * 55)

    print(
        f"Successful builds: {successful}/{len(results)}"
    )
