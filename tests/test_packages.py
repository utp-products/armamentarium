import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

from armamentarium import packages


@unittest.skipUnless(shutil.which("dpkg-deb") and shutil.which("rsync"),
                     "requires dpkg-deb and rsync")
class TestAptSyncCache(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cache = self.root / "apt cache"
        self.cache.mkdir()
        self.pool = self.root / "pool"
        self.pool.mkdir()
        self.manifest = self.root / "apt-manual-only.txt"
        self.manifest.write_text("# Manually distributed installers\n\nlocal-desktop # fixture\nlocal-driver\n")
        self.config = self.root / "packages.json"
        self.config.write_text(json.dumps({"apt": {
            "host": "pool-host",
            "remote_repo_dir": str(self.pool),
            "cache_dir": str(self.cache),
            "manual_only_manifest": str(self.manifest),
        }}))

    def build_deb(self, package, filename):
        control = self.root / package / "DEBIAN" / "control"
        control.parent.mkdir(parents=True)
        control.write_text(
            f"Package: {package}\nVersion: 1\nArchitecture: all\n"
            "Maintainer: Test <test@example.org>\nDescription: test archive\n"
        )
        subprocess.run(["dpkg-deb", "--build", str(control.parent.parent),
                        str(self.cache / filename)], capture_output=True, check=True)

    def test_manual_only_packages_are_skipped_by_metadata(self):
        self.build_deb("local-desktop", "renamed desktop.deb")
        self.build_deb("local-driver", "renamed driver.deb")
        self.build_deb("regular-package", "chatgpt-looking package.deb")
        (self.cache / "corrupt.deb").write_text("invalid archive")

        run = subprocess.run
        reindex = []

        def run_against_local_pool(argv, **kwargs):
            if argv[0] == "rsync":
                argv = [*argv[:-1], f"{self.pool}/"]
            elif argv[0] == "ssh":
                reindex.append(argv)
                return subprocess.CompletedProcess(argv, 0, "", "")
            return run(argv, **kwargs)

        with patch.object(packages.subprocess, "run", side_effect=run_against_local_pool):
            preview = packages.apt_sync_cache(self.config, dry_run=True)
            self.assertEqual(list(self.pool.iterdir()), [])
            self.assertEqual(reindex, [])
            self.assertIn("chatgpt-looking package.deb", preview.rsync_output)
            self.assertIn("manual-only package (local-desktop)", preview.rsync_output)
            self.assertIn("manual-only package (local-driver)", preview.rsync_output)
            self.assertIn("corrupt.deb: unreadable", preview.rsync_output)

            packages.apt_sync_cache(self.config)

        self.assertEqual([p.name for p in self.pool.iterdir()], ["chatgpt-looking package.deb"])
        self.assertEqual(len(reindex), 1)

    def test_manual_only_cache_skips_transfer_and_reindex(self):
        self.build_deb("local-desktop", "desktop.deb")
        with patch.object(packages.subprocess, "run", wraps=subprocess.run) as run:
            result = packages.apt_sync_cache(self.config)

        self.assertEqual([call.args[0][0] for call in run.call_args_list], ["dpkg-deb"])
        self.assertIsNone(result.rsync_returncode)
        self.assertIsNone(result.reindex_returncode)
        self.assertIn("No eligible cached packages.", result.rsync_output)

    def test_reindex_reports_progress_and_preserves_timeout_output(self):
        self.build_deb("eligible-package", "eligible.deb")
        run = subprocess.run
        messages = []
        heartbeat = Event()

        def progress(message):
            messages.append(message)
            if message.startswith("Reindexing") and "still running" in message:
                heartbeat.set()

        def run_with_slow_reindex(argv, **kwargs):
            if argv[0] == "rsync":
                argv = [*argv[:-1], f"{self.pool}/"]
                self.assertEqual(kwargs["timeout"], 300)
            elif argv[0] == "ssh":
                self.assertEqual(kwargs["timeout"], 900)
                self.assertTrue(heartbeat.wait(2), "no reindex heartbeat was emitted")
                raise subprocess.TimeoutExpired(argv, 900, output=b"Scanning pool\n")
            return run(argv, **kwargs)

        with (patch.object(packages.subprocess, "run", side_effect=run_with_slow_reindex),
              patch.object(packages, "_PROGRESS_INTERVAL", 0.01)):
            with self.assertRaises(packages.PackagesError) as failure:
                packages.apt_sync_cache(self.config, reindex_timeout=900, progress=progress)

        self.assertEqual([p.name for p in self.pool.iterdir()], ["eligible.deb"])
        self.assertTrue(messages[0].startswith("Checking cached .debs"))
        self.assertIn("Package transfer complete", messages)
        self.assertIn("Scanning pool", str(failure.exception))
        self.assertIn("timed out after 900s. Package transfer completed", str(failure.exception))
        self.assertIn("ssh pool-host 'sudo /usr/local/bin/update-fleet-repo'", str(failure.exception))

    def test_missing_or_invalid_manifest_stops_sync(self):
        with patch.object(packages.subprocess, "run") as run:
            self.manifest.unlink()
            with self.assertRaisesRegex(packages.PackagesError, "cannot read"):
                packages.apt_sync_cache(self.config)
            self.manifest.write_text("two packages\n")
            with self.assertRaisesRegex(packages.PackagesError, "invalid Debian package name"):
                packages.apt_sync_cache(self.config)
        run.assert_not_called()
