
import base64
import binascii
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

from pathlib import Path


class GitHubManager:

    API_URL = "https://api.github.com"

    REQUEST_TIMEOUT = 20
    GIT_TIMEOUT = 300
    PER_PAGE = 100

    DEFAULT_MANIFEST_FILENAME = "firmware_manifest.json"
    LEGACY_MANIFEST_FILENAME = "firmware.json"

    def __init__(self):

        self.token = os.getenv("GITHUB_TOKEN")

    # ---------------------------------------------------------
    # GitHub API
    # ---------------------------------------------------------

    def _request(self, url):

        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "STM32-Firmware-Manager",
        }

        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        request = urllib.request.Request(
            url,
            headers=headers,
        )

        try:

            with urllib.request.urlopen(
                request,
                timeout=self.REQUEST_TIMEOUT,
            ) as response:

                return json.loads(
                    response.read().decode("utf-8")
                )

        except urllib.error.HTTPError as error:

            message = error.read().decode(
                "utf-8",
                errors="replace",
            )

            raise RuntimeError(
                f"GitHub API error {error.code}: {message}"
            ) from error

        except urllib.error.URLError as error:

            raise RuntimeError(
                f"Could not connect to GitHub: {error.reason}"
            ) from error

        except json.JSONDecodeError as error:

            raise RuntimeError(
                "GitHub returned an invalid JSON response."
            ) from error

    @staticmethod
    def _validate_repository(owner, repository):

        if not isinstance(owner, str) or not owner.strip():
            raise ValueError(
                "GitHub repository owner is required."
            )

        if not isinstance(repository, str) or not repository.strip():
            raise ValueError(
                "GitHub repository name is required."
            )

        owner = owner.strip()
        repository = repository.strip()

        for value, field_name in (
            (owner, "owner"),
            (repository, "repository"),
        ):

            if (
                "/" in value
                or "\\" in value
                or "?" in value
                or "#" in value
                or any(character.isspace() for character in value)
            ):
                raise ValueError(
                    f"Invalid GitHub repository {field_name}."
                )

    @staticmethod
    def _validate_file_path(file_path):

        if not isinstance(file_path, str) or not file_path.strip():
            raise ValueError(
                "GitHub file path is required."
            )

        normalized_path = file_path.strip().strip("/")

        path_parts = normalized_path.split("/")

        if (
            not normalized_path
            or "\\" in normalized_path
            or any(
                part in ("", ".", "..")
                for part in path_parts
            )
        ):
            raise ValueError(
                "Invalid GitHub file path."
            )

        return normalized_path

    @staticmethod
    def _encode_repository(owner, repository):

        owner = urllib.parse.quote(
            owner.strip(),
            safe="",
        )

        repository = urllib.parse.quote(
            repository.strip(),
            safe="",
        )

        return owner, repository

    def _repository_api_url(self, owner, repository, endpoint):

        self._validate_repository(owner, repository)

        owner, repository = self._encode_repository(
            owner,
            repository,
        )

        return (
            f"{self.API_URL}/repos/"
            f"{owner}/{repository}/{endpoint.lstrip('/')}"
        )

    # ---------------------------------------------------------
    # Pagination helper
    # ---------------------------------------------------------

    def _get_paginated_list(self, url):

        results = []
        page = 1

        while True:

            separator = "&" if "?" in url else "?"

            page_url = (
                f"{url}{separator}"
                f"per_page={self.PER_PAGE}&page={page}"
            )

            batch = self._request(page_url)

            if not isinstance(batch, list):

                raise RuntimeError(
                    "Unexpected GitHub API response. "
                    "Expected a list."
                )

            if not batch:
                break

            results.extend(batch)

            if len(batch) < self.PER_PAGE:
                break

            page += 1

        return results

    # ---------------------------------------------------------
    # Repository management
    # ---------------------------------------------------------

    def get_repositories(self, username=None):

        if self.token:

            endpoint = (
                "/user/repos"
                "?sort=updated"
            )

        else:

            if (
                not isinstance(username, str)
                or not username.strip()
            ):
                raise ValueError(
                    "Enter your GitHub username "
                    "when no token is configured."
                )

            encoded_username = urllib.parse.quote(
                username.strip(),
                safe="",
            )

            endpoint = (
                f"/users/{encoded_username}/repos"
                "?sort=updated"
            )

        url = f"{self.API_URL}{endpoint}"

        return self._get_paginated_list(url)

    # ---------------------------------------------------------
    # Repository tree and file discovery
    # ---------------------------------------------------------

    def get_repository_tree(
        self,
        owner,
        repository,
        ref="HEAD",
    ):
        """
        Retrieve the complete recursive Git tree.

        Returns the original GitHub tree response.

        A truncated tree is rejected because incomplete discovery
        could cause firmware projects to be missed.
        """

        if not isinstance(ref, str) or not ref.strip():

            raise ValueError(
                "Repository branch, tag, or commit is required."
            )

        url = self._repository_api_url(
            owner,
            repository,
            "git/trees/"
            + urllib.parse.quote(ref.strip(), safe=""),
        )

        url += "?recursive=1"

        response = self._request(url)

        if not isinstance(response, dict):

            raise RuntimeError(
                "Unexpected GitHub repository tree response."
            )

        tree = response.get("tree")

        if not isinstance(tree, list):

            raise RuntimeError(
                "GitHub repository tree does not contain a valid file list."
            )

        if response.get("truncated", False):

            raise RuntimeError(
                "GitHub returned a truncated repository tree. "
                "Complete firmware discovery cannot be guaranteed. "
                "Use a smaller repository or inspect its directories "
                "separately."
            )

        return response

    def get_repository_files(
        self,
        owner,
        repository,
        ref="HEAD",
    ):
        """
        Return all file paths in a repository.

        Directories and symbolic tree entries are excluded.
        """

        tree_response = self.get_repository_tree(
            owner,
            repository,
            ref,
        )

        return [
            item["path"]
            for item in tree_response["tree"]
            if (
                isinstance(item, dict)
                and item.get("type") == "blob"
                and isinstance(item.get("path"), str)
            )
        ]

    # ---------------------------------------------------------
    # Branch management
    # ---------------------------------------------------------

    def get_branches(self, owner, repository):
        """
        Retrieve all branches from a GitHub repository.
        """

        url = self._repository_api_url(
            owner,
            repository,
            "branches",
        )

        return self._get_paginated_list(url)

    @staticmethod
    def validate_branch_name(branch):
        """
        Validate a branch name using Git's own reference-name rules.
        """

        if not isinstance(branch, str) or not branch.strip():

            raise ValueError(
                "GitHub branch name is required."
            )

        branch = branch.strip()

        if branch.startswith("-"):

            raise ValueError(
                "Invalid GitHub branch name."
            )

        try:

            result = subprocess.run(
                [
                    "git",
                    "check-ref-format",
                    "--branch",
                    branch,
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )

        except FileNotFoundError as error:

            raise RuntimeError(
                "Git is not installed or is not available in PATH."
            ) from error

        except subprocess.TimeoutExpired as error:

            raise RuntimeError(
                "Git branch-name validation timed out."
            ) from error

        if result.returncode != 0:

            raise ValueError(
                f"Invalid Git branch name: {branch}"
            )

        return branch

    # ---------------------------------------------------------
    # Git authentication helper
    # ---------------------------------------------------------

    @staticmethod
    def _create_git_askpass(directory):
        """
        Create a temporary Git askpass helper.

        The GitHub token is supplied through the child process
        environment, not embedded in the Git URL or command line.
        """

        helper_path = directory / "git_askpass.py"

        helper_code = (
            "import os\n"
            "import sys\n"
            "\n"
            "prompt = ' '.join(sys.argv[1:]).lower()\n"
            "\n"
            "if 'username' in prompt:\n"
            "    print('x-access-token')\n"
            "elif 'password' in prompt:\n"
            "    print(os.environ.get('STM32_GITHUB_TOKEN', ''))\n"
            "else:\n"
            "    print('')\n"
        )

        helper_path.write_text(
            helper_code,
            encoding="utf-8",
        )

        return helper_path

    def _clone_environment(self, helper_path):

        environment = os.environ.copy()

        environment["GIT_TERMINAL_PROMPT"] = "0"

        if self.token:

            environment["STM32_GITHUB_TOKEN"] = self.token

            # Git executes the askpass command with the prompt
            # as an argument. Quoting supports paths with spaces.
            environment["GIT_ASKPASS"] = (
                f'"{sys.executable}" "{helper_path}"'
            )

        return environment

    # ---------------------------------------------------------
    # Clone branch
    # ---------------------------------------------------------

    @staticmethod
    def _install_cloned_repository(source, destination):
        """Install a verified clone, falling back when Windows blocks rename."""
        try:
            os.replace(source, destination)
            return
        except OSError as rename_error:
            if destination.exists():
                raise RuntimeError(
                    "Clone destination changed before installation; "
                    "the existing destination was left untouched."
                ) from rename_error

        try:
            destination.mkdir()
        except OSError as error:
            raise RuntimeError(
                "Could not install the verified clone: the atomic rename "
                f"failed and the fallback destination could not be created: "
                f"{error}"
            ) from error

        try:
            shutil.copytree(
                source,
                destination,
                dirs_exist_ok=True,
                symlinks=True,
            )
        except (OSError, shutil.Error) as error:
            shutil.rmtree(destination, ignore_errors=True)
            raise RuntimeError(
                "Could not install the verified clone: the atomic rename "
                f"failed and the copy fallback failed: {error}"
            ) from error

        shutil.rmtree(source, ignore_errors=True)

    def clone_branch(
        self,
        owner,
        repository,
        branch,
        destination,
    ):
        return self._clone_reference(
            owner,
            repository,
            branch,
            destination,
            reference_kind="branch",
        )

    def clone_tag(
        self,
        owner,
        repository,
        tag,
        destination,
    ):
        return self._clone_reference(
            owner,
            repository,
            tag,
            destination,
            reference_kind="tag",
        )

    def _clone_reference(
        self,
        owner,
        repository,
        reference,
        destination,
        reference_kind,
    ):
        """
        Clone one branch or release tag into a local folder.

        Features:
            - Shallow clone
            - Private repository authentication using GITHUB_TOKEN
            - No token in repository URL or Git command arguments
            - Temporary staging directory
            - Existing non-empty destination protection
            - Branch verification
            - Cleanup of failed temporary clones

        Returns:
            Path: Absolute path to the cloned project.
        """

        self._validate_repository(
            owner,
            repository,
        )

        if reference_kind not in {"branch", "tag"}:
            raise ValueError("Unsupported Git reference type.")

        reference = self.validate_branch_name(reference)

        if not isinstance(destination, (str, os.PathLike)):

            raise ValueError(
                "A valid destination folder is required."
            )

        destination = Path(
            destination
        ).expanduser().resolve()

        if destination.exists() and not destination.is_dir():

            raise RuntimeError(
                f"Destination exists but is not a directory: "
                f"{destination}"
            )

        if destination.exists() and any(destination.iterdir()):

            raise RuntimeError(
                "Destination folder is not empty. "
                "Choose another folder to avoid overwriting "
                "existing project files."
            )

        owner = owner.strip()
        repository = repository.strip()

        encoded_owner = urllib.parse.quote(
            owner,
            safe="",
        )

        encoded_repository = urllib.parse.quote(
            repository,
            safe="",
        )

        repository_url = (
            f"https://github.com/"
            f"{encoded_owner}/{encoded_repository}.git"
        )

        parent_directory = destination.parent

        parent_directory.mkdir(
            parents=True,
            exist_ok=True,
        )

        staging_directory = Path(
            tempfile.mkdtemp(
                prefix=".stm32_clone_",
                dir=parent_directory,
            )
        )

        clone_destination = (
            staging_directory / "repository"
        )

        helper_path = self._create_git_askpass(
            staging_directory
        )

        command = [
            "git",
            "-c",
            "credential.helper=",
            "clone",
            "--depth",
            "1",
            "--single-branch",
            "--branch",
            reference,
            "--",
            repository_url,
            str(clone_destination),
        ]

        environment = self._clone_environment(
            helper_path
        )

        try:

            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=self.GIT_TIMEOUT,
                check=False,
                env=environment,
            )

            if result.returncode != 0:

                error_output = (
                    result.stderr.strip()
                    or result.stdout.strip()
                    or "Unknown Git error."
                )

                raise RuntimeError(
                    f"Failed to clone {reference_kind} "
                    f"'{reference}':\n"
                    f"{error_output}"
                )

            verification_command = (
                [
                    "git",
                    "-C",
                    str(clone_destination),
                    "branch",
                    "--show-current",
                ]
                if reference_kind == "branch"
                else [
                    "git",
                    "-C",
                    str(clone_destination),
                    "describe",
                    "--tags",
                    "--exact-match",
                    "HEAD",
                ]
            )
            verification = subprocess.run(
                verification_command,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            active_reference = verification.stdout.strip()

            if (
                verification.returncode != 0
                or active_reference != reference
            ):

                raise RuntimeError(
                    f"{reference_kind.title()} verification failed. "
                    f"Expected '{reference}', "
                    f"got '{active_reference or 'unknown'}'."
                )

            # Preserve the existing behavior of accepting an
            # empty destination, but replace it only after a
            # successful clone.

            if destination.exists():

                try:
                    destination.rmdir()

                except OSError as error:

                    raise RuntimeError(
                        "Destination is no longer empty. "
                        "The clone was not moved into it."
                    ) from error

            self._install_cloned_repository(
                clone_destination,
                destination,
            )

            return destination

        except subprocess.TimeoutExpired as error:

            raise RuntimeError(
                f"Git clone operation timed out after "
                f"{self.GIT_TIMEOUT} seconds."
            ) from error

        except FileNotFoundError as error:

            raise RuntimeError(
                "Git is not installed or is not available in PATH. "
                "Install Git and restart the application."
            ) from error

        except OSError as error:

            raise RuntimeError(
                f"Could not complete Git clone operation: {error}"
            ) from error

        finally:

            # The temporary staging directory is owned by this
            # operation and can safely be removed.

            shutil.rmtree(
                staging_directory,
                ignore_errors=True,
            )

    # ---------------------------------------------------------
    # Release management
    # ---------------------------------------------------------

    def get_releases(self, owner, repository):
        """
        Retrieve all published releases, including prereleases.

        Draft releases are excluded.
        """

        url = self._repository_api_url(
            owner,
            repository,
            "releases",
        )

        releases = self._get_paginated_list(url)

        return [
            release
            for release in releases
            if (
                isinstance(release, dict)
                and not release.get("draft", False)
            )
        ]

    def get_latest_release(self, owner, repository):
        """
        Retrieve the latest published, non-prerelease release.
        """

        url = self._repository_api_url(
            owner,
            repository,
            "releases/latest",
        )

        return self._request(url)

    def get_release_by_tag(
        self,
        owner,
        repository,
        tag,
    ):

        if not isinstance(tag, str) or not tag.strip():

            raise ValueError(
                "Release tag is required."
            )

        encoded_tag = urllib.parse.quote(
            tag.strip(),
            safe="",
        )

        url = self._repository_api_url(
            owner,
            repository,
            f"releases/tags/{encoded_tag}",
        )

        return self._request(url)

    # ---------------------------------------------------------
    # File content management
    # ---------------------------------------------------------

    def get_file_content(
        self,
        owner,
        repository,
        file_path,
        ref,
    ):
        """
        Retrieve a text file from a branch, tag, or commit.

        The GitHub Contents API is intended for reasonably small
        files, such as firmware manifests.
        """

        self._validate_repository(
            owner,
            repository,
        )

        if not isinstance(ref, str) or not ref.strip():

            raise ValueError(
                "GitHub branch or tag is required."
            )

        file_path = self._validate_file_path(
            file_path
        )

        encoded_path = urllib.parse.quote(
            file_path,
            safe="/",
        )

        encoded_ref = urllib.parse.quote(
            ref.strip(),
            safe="",
        )

        url = self._repository_api_url(
            owner,
            repository,
            f"contents/{encoded_path}",
        )

        url += f"?ref={encoded_ref}"

        response = self._request(url)

        if not isinstance(response, dict):

            raise RuntimeError(
                "Unexpected response while retrieving GitHub file."
            )

        if response.get("type") != "file":

            raise RuntimeError(
                f"GitHub path is not a file: {file_path}"
            )

        if response.get("encoding") != "base64":

            raise RuntimeError(
                "GitHub returned an unsupported file encoding."
            )

        encoded_content = response.get("content")

        if not isinstance(encoded_content, str):

            raise RuntimeError(
                "GitHub file response does not contain valid content."
            )

        try:

            decoded_bytes = base64.b64decode(
                "".join(encoded_content.split()),
                validate=True,
            )

            return decoded_bytes.decode("utf-8-sig")

        except (
            binascii.Error,
            UnicodeDecodeError,
        ) as error:

            raise RuntimeError(
                f"Could not decode GitHub file: {file_path}"
            ) from error

    # ---------------------------------------------------------
    # Remote manifest management
    # ---------------------------------------------------------

    def get_remote_manifest(
        self,
        owner,
        repository,
        manifest_path,
        ref="HEAD",
    ):
        """
        Retrieve and parse a remote firmware.json manifest.

        Returns:
            dict: Parsed manifest JSON.
        """

        manifest_path = self._validate_file_path(
            manifest_path
        )

        manifest_text = self.get_file_content(
            owner,
            repository,
            manifest_path,
            ref,
        )

        try:

            manifest = json.loads(
                manifest_text
            )

        except json.JSONDecodeError as error:

            raise RuntimeError(
                f"Invalid JSON in firmware manifest: "
                f"{manifest_path}"
            ) from error

        if not isinstance(manifest, dict):

            raise RuntimeError(
                "Firmware manifest must contain a JSON object."
            )

        return manifest

    def get_firmware_manifest(
        self,
        owner,
        repository,
        tag,
        firmware_directory,
        manifest_filename=DEFAULT_MANIFEST_FILENAME,
    ):
        """
        Backward-compatible firmware manifest retrieval.

        The default filename is firmware.json.
        """

        if not isinstance(
            manifest_filename,
            str,
        ) or not manifest_filename.strip():

            raise ValueError(
                "Manifest filename is required."
            )

        manifest_filename = self._validate_file_path(
            manifest_filename
        )

        if "/" in manifest_filename:

            raise ValueError(
                "Manifest filename must be a filename, "
                "not a directory path."
            )

        if firmware_directory == ".":
            manifest_paths = [manifest_filename]
        else:
            firmware_directory = self._validate_file_path(
                firmware_directory
            )
            manifest_paths = [
                f"{firmware_directory}/{manifest_filename}"
            ]

        if manifest_filename == self.DEFAULT_MANIFEST_FILENAME:
            manifest_paths.append(
                self.LEGACY_MANIFEST_FILENAME
                if firmware_directory == "."
                else (
                    f"{firmware_directory}/"
                    f"{self.LEGACY_MANIFEST_FILENAME}"
                )
            )

        for manifest_path in manifest_paths:
            try:
                return self.get_remote_manifest(
                    owner,
                    repository,
                    manifest_path,
                    tag,
                )
            except RuntimeError as error:
                if "GitHub API error 404:" not in str(error):
                    raise

        raise RuntimeError(
            "No supported firmware manifest was found for "
            f"project '{firmware_directory}' at release '{tag}'. "
            f"Tried: {', '.join(manifest_paths)}."
        )

    # ---------------------------------------------------------
    # Release asset helpers
    # ---------------------------------------------------------

    @staticmethod
    def get_release_assets(release):

        if not isinstance(release, dict):

            raise ValueError(
                "Invalid GitHub release data."
            )

        assets = release.get("assets", [])

        if not isinstance(assets, list):

            raise RuntimeError(
                "Invalid release assets information."
            )

        return assets

    def display_release_assets(self, release):

        if not isinstance(release, dict):

            raise ValueError(
                "Invalid GitHub release data."
            )

        print("\nRelease Information")
        print("-------------------")

        print(
            f"Name       : "
            f"{release.get('name') or 'Not specified'}"
        )

        print(
            f"Tag        : "
            f"{release.get('tag_name') or 'Not specified'}"
        )

        print(
            f"Published  : "
            f"{release.get('published_at') or 'Not specified'}"
        )

        print(
            f"Release URL: "
            f"{release.get('html_url') or 'Not available'}"
        )

        assets = self.get_release_assets(release)

        print(
            f"\nRelease assets found: {len(assets)}\n"
        )

        for index, asset in enumerate(
            assets,
            start=1,
        ):

            print(
                f"{index}. {asset.get('name', 'Unknown')}"
            )

            print(
                f"   Size  : {asset.get('size', 0)} bytes"
            )

            print(
                f"   State : {asset.get('state', 'Unknown')}"
            )

            print(
                f"   URL   : "
                f"{asset.get('browser_download_url', 'Not available')}"
            )

            print()

    @staticmethod
    def display_manifest(
        manifest,
        firmware_name,
    ):

        print(
            f"\n{firmware_name} Firmware Manifest"
        )

        print("--------------------------------")

        print(
            json.dumps(
                manifest,
                indent=4,
                ensure_ascii=False,
            )
        )

    def display_repositories(self, repositories):

        print(
            f"\nRepositories found: {len(repositories)}\n"
        )

        for index, repo in enumerate(
            repositories,
            start=1,
        ):

            visibility = (
                "Private"
                if repo.get("private", False)
                else "Public"
            )

            print(
                f"{index}. {repo.get('full_name', 'Unknown')}"
            )

            print(
                f"   Visibility : {visibility}"
            )

            print(
                f"   Language   : "
                f"{repo.get('language') or 'Not specified'}"
            )

            print(
                f"   URL        : "
                f"{repo.get('html_url', 'Not available')}"
            )

            print()


# -------------------------------------------------------------
# Standalone branch-management test
# -------------------------------------------------------------

if __name__ == "__main__":

    manager = GitHubManager()

    owner = "harismunir19"
    repository = "STM32_Firmware_Platform"

    try:

        print(
            "Retrieving repository branches...\n"
        )

        branches = manager.get_branches(
            owner,
            repository,
        )

        for index, branch_info in enumerate(
            branches,
            start=1,
        ):

            print(
                f"{index}. {branch_info.get('name')}"
            )

        print(
            f"\nTotal branches found: {len(branches)}"
        )

        selected_branch = "bootloader"

        workspace = (
            Path.home()
            / "STM32_Firmware_Workspace"
            / selected_branch
        )

        print(
            f"\nCloning branch: {selected_branch}"
        )

        project_path = manager.clone_branch(
            owner,
            repository,
            selected_branch,
            workspace,
        )

        print(
            "\nBranch cloned successfully."
        )

        print(
            f"Project location: {project_path}"
        )

    except (RuntimeError, ValueError) as error:

        print(
            f"\nERROR: {error}"
        )
