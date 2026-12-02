import tempfile
import unittest

from pathlib import Path
from unittest.mock import patch

from managers.github_manager import GitHubManager


class TestGitHubBranchInstallation(unittest.TestCase):

    def test_copy_fallback_installs_clone_when_rename_is_denied(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "staging" / "repository"
            destination = root / "branches" / "branch-id"
            source.mkdir(parents=True)
            (source / ".git").mkdir()
            (source / ".git" / "HEAD").write_text(
                "ref: refs/heads/application-a\n",
                encoding="utf-8",
            )
            (source / "firmware.elf").write_bytes(b"ELF")
            destination.parent.mkdir()

            with patch(
                "managers.github_manager.os.replace",
                side_effect=PermissionError("Access is denied"),
            ):
                GitHubManager._install_cloned_repository(
                    source,
                    destination,
                )

            self.assertEqual(
                (destination / "firmware.elf").read_bytes(),
                b"ELF",
            )
            self.assertTrue((destination / ".git" / "HEAD").is_file())
            self.assertFalse(source.exists())

    def test_copy_fallback_does_not_replace_a_raced_destination(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "staging" / "repository"
            destination = root / "branches" / "branch-id"
            source.mkdir(parents=True)
            (source / "firmware.elf").write_bytes(b"ELF")
            destination.mkdir(parents=True)
            sentinel = destination / "user-file.txt"
            sentinel.write_text("keep", encoding="utf-8")

            with patch(
                "managers.github_manager.os.replace",
                side_effect=PermissionError("Access is denied"),
            ):
                with self.assertRaisesRegex(
                    RuntimeError,
                    "destination changed",
                ):
                    GitHubManager._install_cloned_repository(
                        source,
                        destination,
                    )

            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
            self.assertTrue((source / "firmware.elf").is_file())

    def test_release_manifest_defaults_to_canonical_filename(self):
        manager = GitHubManager()
        manifest = {"name": "FW1"}

        with patch.object(
            manager,
            "get_remote_manifest",
            return_value=manifest,
        ) as get_remote_manifest:
            result = manager.get_firmware_manifest(
                "owner",
                "repository",
                "v1.0.1",
                "FW1_LED",
            )

        self.assertEqual(result, manifest)
        get_remote_manifest.assert_called_once_with(
            "owner",
            "repository",
            "FW1_LED/firmware_manifest.json",
            "v1.0.1",
        )

    def test_release_manifest_falls_back_to_legacy_filename_on_404(self):
        manager = GitHubManager()
        manifest = {"name": "FW1"}

        with patch.object(
            manager,
            "get_remote_manifest",
            side_effect=[
                RuntimeError("GitHub API error 404: Not Found"),
                manifest,
            ],
        ) as get_remote_manifest:
            result = manager.get_firmware_manifest(
                "owner",
                "repository",
                "v1.0.1",
                "FW1_LED",
            )

        self.assertEqual(result, manifest)
        self.assertEqual(
            [
                call.args[2]
                for call in get_remote_manifest.call_args_list
            ],
            [
                "FW1_LED/firmware_manifest.json",
                "FW1_LED/firmware.json",
            ],
        )

    def test_release_manifest_does_not_hide_non_404_errors(self):
        manager = GitHubManager()

        with patch.object(
            manager,
            "get_remote_manifest",
            side_effect=RuntimeError(
                "GitHub API error 403: Forbidden"
            ),
        ) as get_remote_manifest:
            with self.assertRaisesRegex(RuntimeError, "403"):
                manager.get_firmware_manifest(
                    "owner",
                    "repository",
                    "v1.0.1",
                    "FW1_LED",
                )

        get_remote_manifest.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
