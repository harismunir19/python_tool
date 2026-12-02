import hashlib
import re
import subprocess
import tempfile

from pathlib import Path

from services.application_image_packager import (
    ApplicationImagePackager,
)
from services.firmware_validation_service import (
    FirmwareValidationService,
)


class SWDFlashError(RuntimeError):
    """Raised when an SWD programming operation cannot safely complete."""

    def __init__(self, message, flash_may_be_incomplete=False):
        super().__init__(message)
        self.flash_may_be_incomplete = flash_may_be_incomplete


class SWDFlashService:
    """Validate, program, and verify one firmware image over ST-LINK."""

    CONNECT_TIMEOUT_SECONDS = 30
    FLASH_TIMEOUT_SECONDS = 180
    APPLICATION_SLOTS = {
        "application-a": {
            "header_region": "application-a-header",
            "slot_id": 1,
        },
        "application-b": {
            "header_region": "application-b-header",
            "slot_id": 2,
        },
    }
    DEVICE_ID_PATTERN = re.compile(
        r"Device\s+ID\s*:\s*(0x[0-9a-fA-F]+)",
        re.IGNORECASE,
    )
    PROBE_SERIAL_PATTERN = re.compile(r"[A-Za-z0-9]+")

    def __init__(self, firmware_validation_service=None, runner=None):
        self.firmware_validation_service = (
            firmware_validation_service or FirmwareValidationService()
        )
        self.runner = runner or subprocess.run

    @staticmethod
    def _sha256(path):
        digest = hashlib.sha256()
        with Path(path).open("rb") as firmware:
            for chunk in iter(lambda: firmware.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _run_command(command, timeout, runner):
        try:
            return runner(
                command,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            raise error
        except OSError as error:
            raise SWDFlashError(
                f"Could not run STM32CubeProgrammer: {error}"
            ) from error

    @staticmethod
    def _command_output(result):
        return "\n".join(
            part
            for part in (result.stdout or "", result.stderr or "")
            if part
        ).strip()

    def _read_slot_generation(
        self,
        cli_path,
        connection,
        header_region,
        expected_slot_id,
        output_path,
    ):
        command = [
            str(cli_path),
            "-c",
            connection,
            "--upload",
            hex(header_region.start),
            str(ApplicationImagePackager.HEADER_STRUCT.size),
            str(output_path),
        ]
        result = self._run_command(
            command,
            self.CONNECT_TIMEOUT_SECONDS,
            self.runner,
        )
        output = self._command_output(result)
        if result.returncode != 0:
            raise SWDFlashError(
                "Could not read the existing application slot header. "
                "Programming was cancelled.\n"
                f"{output}"
            )

        if (
            not output_path.is_file()
            or output_path.stat().st_size
            != ApplicationImagePackager.HEADER_STRUCT.size
        ):
            raise SWDFlashError(
                "The target returned an incomplete application header. "
                "Programming was cancelled."
            )

        header_fields = ApplicationImagePackager.HEADER_STRUCT.unpack(
            output_path.read_bytes()
        )
        if (
            header_fields[0] != ApplicationImagePackager.HEADER_MAGIC
            or header_fields[1] != ApplicationImagePackager.HEADER_VERSION
            or header_fields[2] != expected_slot_id
        ):
            return None

        return header_fields[5]

    @staticmethod
    def _next_generation(generations):
        valid_generations = [
            generation
            for generation in generations
            if generation is not None
        ]
        if not valid_generations:
            return 1

        newest = valid_generations[0]
        for generation in valid_generations[1:]:
            difference = (generation - newest) & 0xFFFFFFFF
            if difference == 0x80000000:
                raise SWDFlashError(
                    "Application generations are ambiguous. "
                    "Programming was cancelled."
                )
            if 0 < difference < 0x80000000:
                newest = generation

        return (newest + 1) & 0xFFFFFFFF

    def flash(
        self,
        firmware_path,
        destination_name,
        device,
        policy,
        probe_serial,
        programmer_cli,
        progress_callback=None,
    ):
        firmware_path = Path(firmware_path).expanduser().resolve(strict=True)
        cli_path = Path(programmer_cli).expanduser().resolve(strict=True)

        if not firmware_path.is_file():
            raise FileNotFoundError(
                f"Firmware file is not a regular file: {firmware_path}"
            )
        if not cli_path.is_file():
            raise FileNotFoundError(
                f"STM32CubeProgrammer CLI not found: {cli_path}"
            )
        if not isinstance(probe_serial, str) or not (
            self.PROBE_SERIAL_PATTERN.fullmatch(probe_serial.strip())
        ):
            raise ValueError("A valid ST-LINK serial number is required.")
        probe_serial = probe_serial.strip()

        destination = policy.get_allowed_region(destination_name)
        page_size = device.flash.page_size_bytes
        if (
            page_size is None
            or (destination.start - device.flash.base_address) % page_size
            or (destination.end_exclusive - device.flash.base_address)
            % page_size
        ):
            raise SWDFlashError(
                "The selected Flash region is not erase-page aligned. "
                "Programming was cancelled."
            )

        if progress_callback:
            progress_callback(
                "validation",
                5,
                "Validating firmware and Flash address boundaries.",
            )

        report = self.firmware_validation_service.validate_file(
            firmware_path=firmware_path,
            device=device,
            policy=policy,
            destination_name=destination_name,
        )
        if not report.success:
            raise SWDFlashError(
                "Firmware memory validation failed: "
                + "; ".join(report.validation.errors)
            )

        source_hash = report.inspection.image.sha256
        if self._sha256(firmware_path).lower() != source_hash.lower():
            raise SWDFlashError(
                "Firmware changed after validation; programming was cancelled."
            )

        connection = f"port=SWD sn={probe_serial}"
        connect_command = [
            str(cli_path),
            "-c",
            connection,
            f"freq={device.default_frequency_khz}",
        ]

        if progress_callback:
            progress_callback(
                "connection",
                15,
                "Identifying the MCU through the selected ST-LINK.",
            )

        try:
            connect_result = self._run_command(
                connect_command,
                self.CONNECT_TIMEOUT_SECONDS,
                self.runner,
            )
        except subprocess.TimeoutExpired as error:
            raise SWDFlashError(
                "ST-LINK connection timed out; no programming command was run."
            ) from error

        connect_output = self._command_output(connect_result)
        if connect_result.returncode != 0:
            raise SWDFlashError(
                "Could not connect to the target through the selected "
                f"ST-LINK.\n{connect_output}"
            )

        device_match = self.DEVICE_ID_PATTERN.search(connect_output)
        if device_match is None:
            raise SWDFlashError(
                "The connected MCU device ID could not be identified. "
                "Programming was cancelled.\n"
                f"{connect_output}"
            )

        detected_device_id = f"0x{int(device_match.group(1), 16):x}"
        expected_device_ids = {
            f"0x{int(device_id, 0):x}"
            for device_id in device.device_ids
        }
        if detected_device_id not in expected_device_ids:
            raise SWDFlashError(
                f"Wrong MCU detected: {detected_device_id}. "
                f"Expected one of: {', '.join(sorted(expected_device_ids))}. "
                "Programming was cancelled."
            )

        if progress_callback:
            progress_callback(
                "programming",
                25,
                "Preparing the selected image for Flash.",
            )

        with tempfile.TemporaryDirectory(
            prefix="stm32_application_flash_"
        ) as temp_dir:
            programmed_path = firmware_path
            programmed_hash = source_hash
            application_header = None

            slot_configuration = self.APPLICATION_SLOTS.get(
                destination_name
            )
            if slot_configuration:
                header_region = policy.get_allowed_region(
                    slot_configuration["header_region"]
                )
                if progress_callback:
                    progress_callback(
                        "application_header",
                        20,
                        "Reading existing slot generations and building "
                        "the bootloader-compatible application image.",
                    )

                generations = []
                for slot_name, slot_id in (
                    ("application-a", 1),
                    ("application-b", 2),
                ):
                    slot_header_region = policy.get_allowed_region(
                        self.APPLICATION_SLOTS[slot_name]["header_region"]
                    )
                    generation_path = (
                        Path(temp_dir) / f"{slot_name}_header.bin"
                    )
                    generations.append(
                        self._read_slot_generation(
                            cli_path=cli_path,
                            connection=connection,
                            header_region=slot_header_region,
                            expected_slot_id=slot_id,
                            output_path=generation_path,
                        )
                    )

                generation = self._next_generation(generations)
                programmed_path = Path(temp_dir) / "application.hex"
                application_header = ApplicationImagePackager.build(
                    inspection=report.inspection,
                    destination_name=destination_name,
                    destination=destination,
                    header_region=header_region,
                    device=device,
                    generation=generation,
                    output_path=programmed_path,
                )

                programmed_report = (
                    self.firmware_validation_service.validate_file(
                        firmware_path=programmed_path,
                        device=device,
                        policy=policy,
                        destination_name=destination_name,
                        additional_allowed_ranges=(header_region,),
                    )
                )
                if not programmed_report.success:
                    raise SWDFlashError(
                        "Generated application image failed memory "
                        "validation: "
                        + "; ".join(
                            programmed_report.validation.errors
                        )
                    )
                programmed_hash = programmed_report.inspection.image.sha256
            elif destination_name != "bootloader":
                raise SWDFlashError(
                    f"No SWD image format is configured for destination "
                    f"'{destination_name}'."
                )

            if progress_callback:
                progress_callback(
                    "programming",
                    30,
                    "Writing the selected firmware and verifying Flash.",
                )

            write_command = [
                str(cli_path),
                "-c",
                connection,
                f"freq={device.default_frequency_khz}",
                "-w",
                str(programmed_path),
                "-v",
                "-rst",
            ]

            try:
                write_result = self._run_command(
                    write_command,
                    self.FLASH_TIMEOUT_SECONDS,
                    self.runner,
                )
            except subprocess.TimeoutExpired as error:
                raise SWDFlashError(
                    "Programming or verification timed out. Flash may be "
                    "partially updated; keep the target powered and inspect "
                    "it before retrying.",
                    flash_may_be_incomplete=True,
                ) from error
            except SWDFlashError as error:
                raise SWDFlashError(
                    f"Programming command could not complete: {error}",
                    flash_may_be_incomplete=error.flash_may_be_incomplete,
                ) from error

            write_output = self._command_output(write_result)
            if write_result.returncode != 0:
                raise SWDFlashError(
                    "Programming or Flash verification failed. Flash may be "
                    "partially updated; inspect the target before retrying.\n"
                    f"{write_output}",
                    flash_may_be_incomplete=True,
                )

            if progress_callback:
                progress_callback(
                    "complete",
                    100,
                    "Firmware write and verification completed.",
                )

            return {
                "firmware_path": str(firmware_path),
                "destination": destination.name,
                "probe_serial": probe_serial,
                "device": device.part_number,
                "device_id": detected_device_id,
                "sha256": programmed_hash,
                "source_sha256": source_hash,
                "verification": "passed",
                "application_header": application_header,
                "programmer_output": write_output,
            }
