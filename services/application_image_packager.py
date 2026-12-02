import struct
import zlib

from pathlib import Path


class ApplicationImagePackager:

    HEADER_MAGIC = 0x424F4F54
    HEADER_VERSION = 1
    HEADER_STRUCT = struct.Struct("<IHHIIIIII")
    SLOT_IDS = {
        "application-a": 1,
        "application-b": 2,
    }

    @staticmethod
    def _intel_hex_record(address, record_type, data):
        fields = bytes((
            len(data),
            (address >> 8) & 0xFF,
            address & 0xFF,
            record_type,
        )) + data
        checksum = (-sum(fields)) & 0xFF
        return f":{fields.hex().upper()}{checksum:02X}"

    @classmethod
    def _write_intel_hex(cls, output_path, segments):
        records = []
        current_upper_address = None

        for start_address, data in segments:
            offset = 0
            while offset < len(data):
                address = start_address + offset
                upper_address = address >> 16
                if upper_address != current_upper_address:
                    upper_data = upper_address.to_bytes(2, "big")
                    records.append(
                        cls._intel_hex_record(0, 4, upper_data)
                    )
                    current_upper_address = upper_address

                record_size = min(
                    16,
                    len(data) - offset,
                    0x10000 - (address & 0xFFFF),
                )
                records.append(
                    cls._intel_hex_record(
                        address & 0xFFFF,
                        0,
                        data[offset:offset + record_size],
                    )
                )
                offset += record_size

        records.append(cls._intel_hex_record(0, 1, b""))
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            "\n".join(records) + "\n",
            encoding="ascii",
        )

    @classmethod
    def build(
        cls,
        inspection,
        destination_name,
        destination,
        header_region,
        device,
        generation,
        output_path,
    ):
        slot_id = cls.SLOT_IDS.get(destination_name)
        if slot_id is None:
            raise ValueError(
                f"Application header is not configured for "
                f"'{destination_name}'."
            )

        page_size = device.flash.page_size_bytes
        if (
            page_size is None
            or header_region.end_exclusive - header_region.start != page_size
            or header_region.end_exclusive != destination.start
        ):
            raise ValueError(
                "Application header region does not match the device "
                "Flash page layout."
            )

        if isinstance(generation, bool) or not (
            isinstance(generation, int)
            and 0 <= generation <= 0xFFFFFFFF
        ):
            raise ValueError("Application generation must be a uint32.")

        if not inspection.segments:
            raise ValueError("Application ELF contains no Flash segments.")

        code_start = destination.start
        code_end = max(
            segment.end_address_exclusive
            for segment in inspection.segments
        )
        if code_end > destination.end_exclusive:
            raise ValueError(
                "Application code exceeds the selected Flash slot."
            )

        if min(
            segment.start_address
            for segment in inspection.segments
        ) != code_start:
            raise ValueError(
                "Application code must begin at the configured vector-table "
                "address."
            )

        image_size = code_end - code_start
        if image_size < 8:
            raise ValueError(
                "Application image does not contain a complete vector table."
            )

        code_image = bytearray(b"\xff" * image_size)
        for segment in inspection.segments:
            if not destination.contains(
                segment.start_address,
                segment.end_address_exclusive,
            ):
                raise ValueError(
                    "Application segment is outside the configured code slot."
                )
            offset = segment.start_address - code_start
            code_image[offset:offset + len(segment.data)] = segment.data

        stack_pointer, reset_handler = struct.unpack_from(
            "<II",
            code_image,
        )
        if not (
            device.ram.base_address <= stack_pointer
            <= device.ram.end_address_exclusive
            and stack_pointer % 8 == 0
        ):
            raise ValueError(
                f"Invalid application stack pointer 0x{stack_pointer:08X}."
            )

        reset_address = reset_handler & ~1
        if (
            reset_handler & 1 == 0
            or not code_start <= reset_address < code_end
        ):
            raise ValueError(
                f"Invalid application reset handler 0x{reset_handler:08X}."
            )

        image_crc32 = zlib.crc32(code_image) & 0xFFFFFFFF
        header = cls.HEADER_STRUCT.pack(
            cls.HEADER_MAGIC,
            cls.HEADER_VERSION,
            slot_id,
            image_size,
            image_crc32,
            generation,
            0,
            0,
            0,
        )

        cls._write_intel_hex(
            output_path,
            (
                (header_region.start, header),
                (code_start, bytes(code_image)),
            ),
        )

        return {
            "header_address": header_region.start,
            "code_address": code_start,
            "slot_id": slot_id,
            "generation": generation,
            "image_size": image_size,
            "image_crc32": image_crc32,
        }
