
import subprocess
import tempfile
from pathlib import Path


class FlashReadError(RuntimeError):
    """Raised when a Flash memory read operation fails."""


class FlashReadService:
    """
    Reads existing STM32 Flash pages through STM32CubeProgrammer.

    This service is read-only. It does not erase or program Flash.
    A specific ST-LINK probe must be selected by serial number.
    """

    def read_pages(
        self,
        erase_plan,
        device,
        programmer_cli,
        probe_serial,
        interface="SWD",
        timeout_seconds=30,
    ) -> dict[int, bytes]:

        cli_path = Path(programmer_cli).expanduser()

        if not cli_path.is_file():
            raise FileNotFoundError(
                f"STM32CubeProgrammer CLI not found: {cli_path}"
            )

        if not isinstance(probe_serial, str) or not probe_serial.strip():
            raise ValueError(
                "A valid ST-LINK probe serial number is required."
            )

        probe_serial = probe_serial.strip()
        interface = interface.upper()

        if interface != "SWD":
            raise ValueError(
                "This implementation currently supports SWD only."
            )

        flash = device.flash
        page_size = flash.page_size_bytes

        if erase_plan.page_size_bytes != page_size:
            raise FlashReadError(
                "Erase plan page size does not match device Flash page size."
            )

        if not erase_plan.pages:
            raise FlashReadError("Erase plan contains no pages.")

        existing_pages = {}
        seen_page_numbers = set()

        with tempfile.TemporaryDirectory(
            prefix="stm32_flash_read_"
        ) as temp_dir:

            temp_path = Path(temp_dir)

            for page in erase_plan.pages:

                page_number = page.page_number
                start_address = page.start_address
                end_address = page.end_address_exclusive

                if page_number in seen_page_numbers:
                    raise FlashReadError(
                        f"Duplicate page number: {page_number}"
                    )

                seen_page_numbers.add(page_number)

                expected_start = (
                    flash.base_address + page_number * page_size
                )
                expected_end = expected_start + page_size

                if start_address != expected_start:
                    raise FlashReadError(
                        f"Invalid start address for page {page_number}."
                    )

                if end_address != expected_end:
                    raise FlashReadError(
                        f"Invalid end address for page {page_number}."
                    )

                if start_address < flash.base_address:
                    raise FlashReadError(
                        f"Page {page_number} starts outside Flash."
                    )

                if end_address > flash.end_address_exclusive:
                    raise FlashReadError(
                        f"Page {page_number} exceeds Flash capacity."
                    )

                output_file = (
                    temp_path / f"flash_page_{page_number}.bin"
                )

                connection = (
                    f"port={interface} sn={probe_serial}"
                )

                command = [
                    str(cli_path),
                    "-c",
                    connection,
                    "--upload",
                    hex(start_address),
                    str(page_size),
                    str(output_file),
                ]

                try:
                    result = subprocess.run(
                        command,
                        capture_output=True,
                        text=False,
                        timeout=timeout_seconds,
                        check=False,
                    )

                except subprocess.TimeoutExpired as exc:
                    raise FlashReadError(
                        f"Reading page {page_number} timed out."
                    ) from exc

                except OSError as exc:
                    raise FlashReadError(
                        "Could not execute STM32CubeProgrammer: "
                        f"{exc}"
                    ) from exc

                stdout = (result.stdout or b"").decode(
                    "utf-8", errors="replace"
                )
                stderr = (result.stderr or b"").decode(
                    "utf-8", errors="replace"
                )

                output = stdout + "\n" + stderr

                if result.returncode != 0:
                    raise FlashReadError(
                        f"Failed to read page {page_number}.\n"
                        f"Exit code: {result.returncode}\n"
                        f"Programmer output:\n{output}"
                    )

                if not output_file.is_file():
                    raise FlashReadError(
                        f"Read output file was not created for "
                        f"page {page_number}.\n"
                        f"Programmer output:\n{output}"
                    )

                page_data = output_file.read_bytes()

                if len(page_data) != page_size:
                    raise FlashReadError(
                        f"Incorrect data size for page {page_number}. "
                        f"Expected {page_size} bytes, "
                        f"received {len(page_data)} bytes.\n"
                        f"Programmer output:\n{output}"
                    )

                existing_pages[page_number] = page_data

        if len(existing_pages) != len(erase_plan.pages):
            raise FlashReadError(
                "Not all planned Flash pages were read successfully."
            )

        return existing_pages
