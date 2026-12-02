import base64
import json
import urllib.parse

from managers.github_manager import GitHubManager
from managers.firmware_discovery import FirmwareDiscovery
from managers.manifest_validator import ManifestValidator


def get_repository_files(manager, full_name):
    encoded_name = urllib.parse.quote(full_name, safe="/")
    url = (
        f"{manager.API_URL}/repos/{encoded_name}/git/trees/HEAD"
        "?recursive=1"
    )

    data = manager._request(url)

    if data.get("truncated"):
        print("Warning: GitHub returned a truncated file tree.")

    return [
        item["path"]
        for item in data.get("tree", [])
        if item.get("type") == "blob"
    ]


def get_remote_manifest(manager, full_name, manifest_path):
    encoded_name = urllib.parse.quote(full_name, safe="/")
    encoded_path = urllib.parse.quote(manifest_path, safe="/")

    url = (
        f"{manager.API_URL}/repos/{encoded_name}/contents/{encoded_path}"
    )

    response = manager._request(url)

    if response.get("encoding") != "base64":
        raise RuntimeError("Unexpected GitHub manifest encoding.")

    content = base64.b64decode(response["content"])
    return json.loads(content.decode("utf-8-sig"))


def main():
    manager = GitHubManager()

    if manager.token:
        username = None
        print("Using authenticated GitHub access.")
    else:
        username = input("Enter your GitHub username: ").strip()

    try:
        repositories = manager.get_repositories(username)

        if not repositories:
            print("No repositories found.")
            return

        print(f"\nInspecting {len(repositories)} repositories...")

        for repo in repositories:
            full_name = repo["full_name"]
            print(f"\nRepository: {full_name}")

            try:
                files = get_repository_files(manager, full_name)
                projects = FirmwareDiscovery.find_stm32_projects(files)

                if not projects:
                    print("No STM32 project candidates found.")
                    continue

                print(f"\nSTM32 project candidates found: {len(projects)}")

                for project in projects:
                    project_path = project["project_path"]

                    print(f"\nProject: {project_path}")

                    if not project["candidate"]:
                        print("Status: Not a complete CubeIDE candidate.")
                        continue

                    if not project["has_manifest"]:
                        print("Status: NOT SUPPORTED YET")
                        print("Reason: firmware.json is missing.")
                        continue

                    manifest_path = (
                        "firmware.json"
                        if project_path == "."
                        else f"{project_path}/firmware.json"
                    )

                    try:
                        manifest = get_remote_manifest(
                            manager, full_name, manifest_path
                        )

                        valid, errors = ManifestValidator.validate_data(
                            manifest
                        )

                        if valid:
                            print("Status: MANIFEST VALID")
                            print(f"Firmware: {manifest['name']}")
                            print(f"Version: {manifest['version']}")
                            print(f"MCU: {manifest['target']['mcu']}")
                            print(f"Flash slot: {manifest['flash']['slot']}")
                            print("Note: Build and flash checks are still required.")
                        else:
                            print("Status: MANIFEST INVALID")
                            for error in errors:
                                print(f"  - {error}")

                    except Exception as error:
                        print(f"Manifest inspection failed: {error}")

            except Exception as error:
                print(f"Repository inspection failed: {error}")

    except Exception as error:
        print(f"\nERROR: {error}")


if __name__ == "__main__":
    main()
