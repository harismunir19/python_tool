
import json
import re
import xml.etree.ElementTree as ET

from pathlib import Path, PurePosixPath


class FirmwareDiscovery:
    """
    Discover STM32 firmware projects from repository file paths.

    This module only analyzes repository structure.
    It does not download, modify, or execute firmware.
    """

    MANIFEST_FILENAME = "firmware.json"
    MANIFEST_SIGNATURE_FILENAME = "firmware.json.sig"
    IOC_FILENAME_SUFFIX = ".ioc"
    CUBEIDE_PROJECT_FILENAME = ".project"
    CUBEIDE_CONFIGURATION_FILENAME = ".cproject"
    LINKER_SCRIPT_SUFFIX = ".ld"
    LINKER_FLASH_PATTERN = re.compile(
        r"(?m)^\s*FLASH\s*\([^)]*\)\s*:\s*ORIGIN\s*=\s*"
        r"(0[xX][0-9a-fA-F]+)\s*,\s*LENGTH\s*=\s*"
        r"([0-9]+)\s*([KkMm]?)"
    )

    @staticmethod
    def _normalize_file_path(file_path):
        """
        Normalize and validate a repository-relative file path.
        """

        if not isinstance(file_path, str) or not file_path.strip():
            return None

        normalized = file_path.strip().replace("\\", "/")

        path = PurePosixPath(normalized)

        if (
            path.is_absolute()
            or any(part in ("", ".", "..") for part in path.parts)
        ):
            return None

        return path

    @classmethod
    def find_stm32_projects(cls, files):
        """
        Discover STM32 projects from repository file paths.

        Returns:
            list[dict]: Structured project discovery results.
        """

        if files is None:
            raise ValueError(
                "Repository file list is required."
            )

        projects = {}

        for file_path in files:

            path = cls._normalize_file_path(file_path)

            if path is None:
                continue

            filename = path.name

            # Identify the file type before creating a project.
            if filename.lower().endswith(cls.IOC_FILENAME_SUFFIX):
                marker = "IOC"
            elif filename.lower() == cls.CUBEIDE_PROJECT_FILENAME:
                marker = "PROJECT"
            elif filename.lower() == cls.CUBEIDE_CONFIGURATION_FILENAME:
                marker = "CPROJECT"
            elif filename.lower().endswith(cls.LINKER_SCRIPT_SUFFIX):
                marker = "LINKER"
            elif filename.lower() == cls.MANIFEST_FILENAME:
                marker = "MANIFEST"
            elif filename.lower() == cls.MANIFEST_SIGNATURE_FILENAME:
                marker = "SIGNATURE"
            else:
                # Ignore files that are not project markers.
                continue

            project_path = str(path.parent)
            projects.setdefault(project_path, {}).setdefault(
                marker,
                [],
            ).append(path.name)

        results = []

        for project_path, markers in sorted(projects.items()):
            metadata_paths = {
                name.lower(): sorted(markers.get(marker, []))
                for marker, name in (
                    ("IOC", "ioc"),
                    ("PROJECT", "project"),
                    ("CPROJECT", "cproject"),
                    ("LINKER", "linker_scripts"),
                    ("MANIFEST", "manifest"),
                    ("SIGNATURE", "signature"),
                )
            }
            missing_required_files = []
            if not metadata_paths["ioc"]:
                missing_required_files.append("*.ioc")
            if not metadata_paths["project"]:
                missing_required_files.append(".project")
            if not metadata_paths["cproject"]:
                missing_required_files.append(".cproject")
            if not metadata_paths["linker_scripts"]:
                missing_required_files.append("*.ld linker script")
            if not metadata_paths["manifest"]:
                missing_required_files.append(cls.MANIFEST_FILENAME)
            if not metadata_paths["signature"]:
                missing_required_files.append(
                    cls.MANIFEST_SIGNATURE_FILENAME
                )

            has_ioc = bool(metadata_paths["ioc"])
            has_project = bool(metadata_paths["project"])
            has_manifest = bool(metadata_paths["manifest"])

            results.append({
                "project_path": project_path,
                "has_ioc": has_ioc,
                "has_cubeide_project": has_project,
                "has_cproject": bool(metadata_paths["cproject"]),
                "has_manifest": has_manifest,
                "has_manifest_signature": bool(metadata_paths["signature"]),
                "linker_scripts": metadata_paths["linker_scripts"],
                "metadata_paths": metadata_paths,
                "missing_required_files": missing_required_files,
                "candidate": has_ioc and has_project,
            })

        return results

    @classmethod
    def inspect_project_root(cls, project_root):
        """Locate and inspect STM32CubeIDE metadata under a cloned project."""
        root = Path(project_root).expanduser().resolve(strict=True)
        if not root.is_dir():
            raise NotADirectoryError(
                f"Cloned repository is not a directory: {root}"
            )

        files = [
            path.relative_to(root).as_posix()
            for path in root.rglob("*")
            if path.is_file()
        ]
        projects = cls.find_stm32_projects(files)
        candidates = [
            project
            for project in projects
            if (
                project["has_ioc"]
                or project["has_cubeide_project"]
                or project["has_cproject"]
            )
        ]
        if not candidates:
            raise ValueError(
                "No STM32CubeIDE project metadata was found. "
                "Expected an .ioc file and .project file."
            )
        if len(candidates) != 1:
            paths = ", ".join(
                project["project_path"] for project in candidates
            )
            raise ValueError(
                "Multiple STM32 project candidates were found; "
                f"select one project explicitly: {paths}"
            )

        project = candidates[0]
        project_path = root
        if project["project_path"] != ".":
            project_path = root.joinpath(
                *PurePosixPath(project["project_path"]).parts
            )

        metadata = {}
        metadata_paths = project["metadata_paths"]
        if len(metadata_paths["ioc"]) == 1:
            metadata.update(
                cls._read_ioc(
                    cls._resolve_metadata_file(
                        project_path,
                        metadata_paths["ioc"][0],
                    )
                )
            )
        if len(metadata_paths["project"]) == 1:
            metadata["project_name"] = cls._read_project_name(
                cls._resolve_metadata_file(
                    project_path,
                    metadata_paths["project"][0],
                )
            )
        if len(metadata_paths["cproject"]) == 1:
            metadata["build_configurations"] = (
                cls._read_build_configurations(
                    cls._resolve_metadata_file(
                        project_path,
                        metadata_paths["cproject"][0],
                    )
                )
            )
        if len(metadata_paths["linker_scripts"]) == 1:
            linker_path = cls._resolve_metadata_file(
                project_path,
                metadata_paths["linker_scripts"][0],
            )
            metadata["linker_flash"] = cls._read_linker_flash(linker_path)
        if len(metadata_paths["manifest"]) == 1:
            manifest_path = cls._resolve_metadata_file(
                project_path,
                metadata_paths["manifest"][0],
            )
            with manifest_path.open("r", encoding="utf-8-sig") as file:
                manifest = json.load(file)
            if not isinstance(manifest, dict):
                raise ValueError("firmware.json must contain a JSON object.")
            metadata["manifest"] = manifest

        project["metadata"] = metadata
        project["repository_root"] = str(root)
        return project

    @classmethod
    def _resolve_metadata_file(cls, project_path, relative_path):
        normalized = cls._normalize_file_path(relative_path)
        if normalized is None:
            raise ValueError(
                f"Invalid project metadata path: {relative_path}"
            )
        resolved_root = Path(project_path).resolve(strict=True)
        resolved_path = resolved_root.joinpath(*normalized.parts).resolve(
            strict=True
        )
        try:
            resolved_path.relative_to(resolved_root)
        except ValueError as error:
            raise ValueError(
                f"Project metadata path escapes its project directory: "
                f"{relative_path}"
            ) from error
        if not resolved_path.is_file():
            raise FileNotFoundError(
                f"Project metadata is not a regular file: {relative_path}"
            )
        return resolved_path

    @staticmethod
    def _read_ioc(ioc_path):
        values = {}
        with ioc_path.open("r", encoding="utf-8-sig") as file:
            for line in file:
                key, separator, value = line.rstrip("\r\n").partition("=")
                if separator:
                    values[key] = value
        return {
            "mcu": values.get("Mcu.CPN") or values.get("Mcu.Name"),
            "ioc_file_version": values.get("File.Version"),
            "cube_mx_version": values.get("MxCube.Version"),
            "ioc_filename": ioc_path.name,
        }

    @staticmethod
    def _read_project_name(project_path):
        root = ET.parse(project_path).getroot()
        if root.tag != "projectDescription":
            raise ValueError(
                f"{project_path.name} is not an Eclipse project file."
            )
        name = root.findtext("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(
                f"{project_path.name} does not define a project name."
            )
        return name.strip()

    @staticmethod
    def _read_build_configurations(cproject_path):
        root = ET.parse(cproject_path).getroot()
        if root.tag != "cproject":
            raise ValueError(
                f"{cproject_path.name} is not an Eclipse C project file."
            )
        configurations = sorted({
            element.get("name").strip()
            for element in root.findall(".//storageModule")
            if isinstance(element.get("name"), str)
            and element.get("name").strip()
        })
        return configurations

    @classmethod
    def _read_linker_flash(cls, linker_path):
        content = linker_path.read_text(encoding="utf-8-sig")
        match = cls.LINKER_FLASH_PATTERN.search(content)
        if match is None:
            raise ValueError(
                f"Could not locate a FLASH ORIGIN/LENGTH in "
                f"{linker_path.name}."
            )
        origin = int(match.group(1), 16)
        multiplier = {
            "": 1,
            "k": 1024,
            "m": 1024 * 1024,
        }[match.group(3).lower()]
        length = int(match.group(2)) * multiplier
        return {
            "linker_script": linker_path.name,
            "start_address": origin,
            "end_address_exclusive": origin + length,
            "size_bytes": length,
        }

    @staticmethod
    def get_project_candidates(projects):
        """
        Return projects containing both STM32CubeMX
        and STM32CubeIDE project markers.
        """

        if not isinstance(projects, list):
            raise ValueError(
                "Projects must be provided as a list."
            )

        return [
            project
            for project in projects
            if (
                isinstance(project, dict)
                and project.get("candidate") is True
            )
        ]

    @staticmethod
    def display_projects(projects):
        """
        Console display helper for development and debugging.

        GUI code should consume structured return values.
        """

        print(
            f"\nSTM32 project candidates found: {len(projects)}\n"
        )

        for index, project in enumerate(projects, start=1):

            print(
                f"{index}. {project['project_path']}"
            )

            print(
                f"   CubeMX IOC       : {project['has_ioc']}"
            )

            print(
                f"   CubeIDE metadata : "
                f"{project['has_cubeide_project']}"
            )

            print(
                f"   Firmware manifest: "
                f"{project['has_manifest']}"
            )

            print(
                f"   Candidate        : "
                f"{project['candidate']}"
            )

            print()
