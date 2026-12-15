"""armamentarium.packages — below-decks package-state provider/consumer.

First stub of the package-management surface scoped 2026-09-18: config/mount
state already has a home (armamentarium.config_sync -> Profectionis/fleet-config)
and dataset/ZFS state has one (lamina-replay, stoa/storage), but package
state (apt, Flatpak, Snap, AppImage) had no provider yet. Deliberately a
top-level verb (`armamentarium packages <surface> <action>`), separate from
both `fleet` (machine presence) and `config` (dotfiles) for the same reason
those two stayed separate from each other: each package surface has its own
install/update mechanism, and collapsing them into one verb would blur that.

Scoped surfaces (2026-09-18 discussion, not all implemented yet):
  - apt/Nala   - capture = manually-installed set (`apt-mark showmanual`), not
                 exact pinned versions. THIS MODULE's first real action,
                 `apt_sync_cache`, is narrower than that: it automates the
                 existing manual two-step "copy new .debs to haphaestus, then
                 reindex" workflow (a repo-population action), not yet the
                 full manifest capture/restore of what's installed.
  - flatpak    - capture = app-id + remote + version; restore = plain
                 `flatpak install`. Not yet implemented.
  - snap       - capture = name + revision + channel; restore = plain
                 `snap install`. Not yet implemented.
  - appimage   - capture = name/version + the archived binary itself, stored
                 in Horreum's binaries/ (the same mechanism already used for
                 nvidia driver entries in fleet-offline-repo/manifests/
                 snippets.txt), so restore never needs a source URL. GearLever
                 (itself an ordinary Flatpak entry) handles in-place updates
                 from that archived copy afterward. Not yet implemented.

`apt_sync_cache` replaces Jerry's manual process: copy new .debs out of a
fleet machine's local apt cache (/var/cache/apt/archives/*.deb) into
haphaestus's flat-file repo (Horreum/fleet-offline-repo/), then trigger that
host's existing /usr/local/bin/update-fleet-repo to reindex
(dpkg-scanpackages -> Packages.gz). This is the CLIENT side of that
workflow — it runs on the fleet machine that just installed something, not
on haphaestus itself.

Config: ~/.config/armamentarium/packages.json, e.g.:

    {
      "apt": {
        "host": "haphaestus",
        "remote_repo_dir": "/srv/Archivum/Horreum/fleet-offline-repo",
        "remote_reindex_cmd": "sudo /usr/local/bin/update-fleet-repo",
        "cache_dir": "/var/cache/apt/archives",
        "ssh_identity": "~/.ssh/id_fleet_stoa"
      }
    }

All fields optional except "host" — the rest default to the values shown
above, which match haphaestus's current setup (fleet-repo.service serving
that same directory flat over HTTP on :8080, per systemd unit inspected
2026-09-18).

IMPORTANT: remote_reindex_cmd's default deliberately spells out the
reindex script's absolute path (/usr/local/bin/update-fleet-repo), not
just "update-fleet-repo". Found the hard way 2026-09-18: haphaestus's
sudoers grants NOPASSWD on the exact absolute path
(`youruser ALL=(root) NOPASSWD: /usr/local/bin/update-fleet-repo`), and
over a non-interactive ssh command sudo resolves a bare command name via
its own secure_path before matching sudoers rules — if that resolution
doesn't produce the literal string sudoers was given, the NOPASSWD grant
doesn't match and sudo falls back to asking for a password, which fails
outright with no TTY over ssh ("sudo: a terminal is required ..."). If
you ever change what update-fleet-repo calls itself or grant NOPASSWD on
a different string, keep this default's string identical to whatever is
actually in sudoers.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from typing import Optional

DEFAULT_CONFIG_PATH = Path("~/.config/armamentarium/packages.json").expanduser()

_MANIFEST_DIRS = (
    Path.home() / "Datasets/Cubicles/Gubernaculum/Horreum/fleet-offline-repo/manifests",
    Path("/srv/Archivum/Horreum/fleet-offline-repo/manifests"),
)
_MANUAL_ONLY_FILENAME = "apt-manual-only.txt"
_PROGRESS_INTERVAL = 10

_APT_DEFAULTS = {
    "host": None,
    "remote_repo_dir": "/srv/Archivum/Horreum/fleet-offline-repo",
    "remote_reindex_cmd": "sudo /usr/local/bin/update-fleet-repo",
    "cache_dir": "/var/cache/apt/archives",
    "ssh_identity": None,
    "manual_only_manifest": None,
}


class PackagesError(Exception):
    pass


def _config_path(config_path: Optional[Path] = None) -> Path:
    env = os.environ.get("ARMAMENTARIUM_PACKAGES_CONFIG")
    if config_path:
        return Path(config_path).expanduser()
    if env:
        return Path(env).expanduser()
    return DEFAULT_CONFIG_PATH


def load_apt_config(config_path: Optional[Path] = None) -> dict:
    """Load the "apt" section of packages.json, filled out with defaults.
    Raises PackagesError if no host is configured anywhere (there's no sane
    default for where a fleet machine's cache should sync to)."""
    p = _config_path(config_path)
    data = {}
    if p.is_file():
        try:
            data = json.loads(p.read_text()).get("apt", {})
        except json.JSONDecodeError as e:
            raise PackagesError(f"malformed config at {p}: {e}") from e
    cfg = {**_APT_DEFAULTS, **data}
    if not cfg["host"]:
        raise PackagesError(
            f"no apt.host configured — set it in {p} "
            '(e.g. {"apt": {"host": "haphaestus"}})'
        )
    return cfg


def _load_manual_only_packages(manifest_path: Optional[str]) -> set[str]:
    if manifest_path:
        path = Path(manifest_path).expanduser()
    elif manifest_dir := os.environ.get("FLEET_MANIFESTS"):
        path = Path(manifest_dir).expanduser() / _MANUAL_ONLY_FILENAME
    else:
        path = next((directory / _MANUAL_ONLY_FILENAME for directory in _MANIFEST_DIRS
                     if (directory / _MANUAL_ONLY_FILENAME).is_file()), None)
        if path is None:
            raise PackagesError(
                f"{_MANUAL_ONLY_FILENAME} not found. Set FLEET_MANIFESTS to the "
                "offline repo's manifests directory or set apt.manual_only_manifest "
                "in packages.json."
            )

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as e:
        raise PackagesError(f"cannot read apt manual-only manifest {path}: {e}") from e

    packages = set()
    for line_number, line in enumerate(lines, start=1):
        package = line.partition("#")[0].strip()
        if package:
            if not re.fullmatch(r"[a-z0-9][a-z0-9+.-]+", package):
                raise PackagesError(f"{path}:{line_number}: invalid Debian package name")
            packages.add(package)
    return packages


@dataclass
class AptSyncResult:
    host: str
    dry_run: bool
    rsync_cmd: list
    rsync_returncode: Optional[int]
    rsync_output: str
    reindex_cmd: Optional[list] = None
    reindex_returncode: Optional[int] = None
    reindex_output: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "host": self.host,
            "dry_run": self.dry_run,
            "rsync_cmd": self.rsync_cmd,
            "rsync_returncode": self.rsync_returncode,
            "rsync_output": self.rsync_output,
            "reindex_cmd": self.reindex_cmd,
            "reindex_returncode": self.reindex_returncode,
            "reindex_output": self.reindex_output,
        }


def _run_sync_stage(command: list[str], label: str, timeout: int,
                    progress: Optional[Callable[[str], None]],
                    *, input_text: Optional[str] = None) -> subprocess.CompletedProcess[str]:
    if progress is None:
        return subprocess.run(command, input=input_text, capture_output=True,
                              text=True, timeout=timeout)

    progress(f"{label} (timeout {timeout}s)")
    finished = Event()
    start = monotonic()

    def report_elapsed() -> None:
        while not finished.wait(_PROGRESS_INTERVAL):
            progress(f"{label} — still running ({int(monotonic() - start)}s elapsed)")

    reporter = Thread(target=report_elapsed, daemon=True)
    reporter.start()
    try:
        return subprocess.run(command, input=input_text, capture_output=True,
                              text=True, timeout=timeout)
    finally:
        finished.set()
        reporter.join()


def apt_sync_cache(config_path: Optional[Path] = None, dry_run: bool = False,
                   timeout: int = 300, *, reindex_timeout: Optional[int] = None,
                   progress: Optional[Callable[[str], None]] = None) -> AptSyncResult:
    """rsync new .debs from this machine's apt cache to the configured
    host's fleet-offline-repo, then trigger its reindex script over ssh.

    Match fleet-config's harvest script: skip unreadable archives and
    manual-only packages based on their Package field. Use --ignore-existing
    to leave files already in the pool alone.

    dry_run=True runs rsync with --dry-run (so you see what WOULD copy) and
    skips the remote reindex entirely.
    """
    if reindex_timeout is None:
        reindex_timeout = timeout
    if reindex_timeout <= 0:
        raise PackagesError("reindex timeout must be positive")

    cfg = load_apt_config(config_path)
    manual_only = _load_manual_only_packages(cfg["manual_only_manifest"])
    host = cfg["host"]
    cache_dir = Path(cfg["cache_dir"]).expanduser().absolute()
    if not cache_dir.is_dir():
        raise PackagesError(f"apt cache directory does not exist: {cache_dir}")

    if progress:
        progress(f"Checking cached .debs in {cache_dir}")
    filenames = []
    skipped = []
    next_update = monotonic() + _PROGRESS_INTERVAL
    for index, archive in enumerate(sorted(cache_dir.glob("*.deb")), start=1):
        if progress and monotonic() >= next_update:
            progress(f"Checking cached .debs — {index - 1} entries scanned")
            next_update = monotonic() + _PROGRESS_INTERVAL
        if not archive.is_file():
            continue
        try:
            metadata = subprocess.run(["dpkg-deb", "-f", str(archive), "Package"],
                                      capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError as e:
            raise PackagesError("dpkg-deb is required to inspect cached packages") from e
        except subprocess.TimeoutExpired as e:
            raise PackagesError(f"reading {archive.name} timed out after {timeout}s") from e

        package = metadata.stdout.strip()
        if metadata.returncode or not package:
            skipped.append(f"Skipping {archive.name}: unreadable .deb\n")
        elif package in manual_only:
            skipped.append(f"Skipping {archive.name}: manual-only package ({package})\n")
        else:
            filenames.append(archive.name)

    skipped_output = "".join(skipped)
    if not filenames:
        return AptSyncResult(host, dry_run, [], None,
                             skipped_output + "No eligible cached packages.\n")

    rsync_cmd = ["rsync", "-av", "--ignore-existing", "--from0", "--files-from=-"]
    if dry_run:
        rsync_cmd.append("--dry-run")
    if cfg["ssh_identity"]:
        identity = Path(cfg["ssh_identity"]).expanduser()
        rsync_cmd += ["-e", f"ssh -i {shlex.quote(str(identity))}"]
    rsync_cmd += ["--", f"{cache_dir}/", f"{host}:{cfg['remote_repo_dir']}/"]

    try:
        action = "Previewing" if dry_run else "Syncing"
        proc = _run_sync_stage(rsync_cmd, f"{action} {len(filenames)} eligible .debs to {host}",
                               timeout, progress, input_text="\0".join(filenames) + "\0")
    except subprocess.TimeoutExpired as e:
        raise PackagesError(f"rsync to {host} timed out after {timeout}s") from e

    result = AptSyncResult(
        host=host, dry_run=dry_run, rsync_cmd=rsync_cmd,
        rsync_returncode=proc.returncode,
        rsync_output=skipped_output + (proc.stdout or "") + (proc.stderr or ""),
    )

    if proc.returncode != 0:
        raise PackagesError(
            f"rsync to {host} failed (exit {proc.returncode}):\n{result.rsync_output}"
        )

    if dry_run:
        return result

    ssh_cmd = ["ssh"]
    if cfg["ssh_identity"]:
        ssh_cmd += ["-i", str(Path(cfg["ssh_identity"]).expanduser())]
    ssh_cmd += [host, cfg["remote_reindex_cmd"]]

    if progress:
        progress("Package transfer complete")
    try:
        reindex = _run_sync_stage(ssh_cmd, f"Reindexing the APT pool on {host}",
                                  reindex_timeout, progress)
    except subprocess.TimeoutExpired as e:
        output = "".join(part.decode(errors="replace") if isinstance(part, bytes) else part
                         for part in (e.stdout, e.stderr) if part)
        if output:
            output = output.rstrip() + "\n"
        raise PackagesError(
            f"reindex on {host} timed out after {reindex_timeout}s. Package transfer completed.\n"
            f"{output}"
            f"Check whether reindex is still running. To retry only the reindex: {shlex.join(ssh_cmd)}"
        ) from e

    result.reindex_cmd = ssh_cmd
    result.reindex_returncode = reindex.returncode
    result.reindex_output = (reindex.stdout or "") + (reindex.stderr or "")

    if reindex.returncode != 0:
        raise PackagesError(
            f"debs synced to {host}, but reindex failed (exit {reindex.returncode}):\n"
            f"{result.reindex_output}\n"
            f"note: if this is 'a terminal is required'/'a password is required', "
            f"remote_reindex_cmd in packages.json probably doesn't match the exact "
            f"string sudoers grants NOPASSWD on (see this module's docstring)."
        )

    return result
