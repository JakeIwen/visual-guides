#!/usr/bin/env python3
"""Deploy the independent visual-guides service to vanpi.

The default ``status`` and ``check`` operations are read-only. ``apply`` is the
only mutating operation. It installs an immutable release and a fixed systemd
unit, then prunes releases beyond ``KEEP_RELEASES``; it never configures GPIO,
edits boot configuration, or reboots the Pi.
"""

import argparse
from contextlib import contextmanager, suppress
import errno
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import time


PROJECT = Path(__file__).resolve().parent if "__file__" in globals() else None
ROOT = Path("/home/pi/visual-guides")
RELEASES = ROOT / "releases"
CURRENT = ROOT / "current"
PREVIOUS = ROOT / "previous"
UNIT_PATH = Path("/etc/systemd/system/visual-guides.service")
TOKEN = Path("/home/pi/.config/visual-guides/api-token")
OWNER_MARKER = ROOT / ".managed-by-visual-guides-deploy"
# Under root-only /run, so a reboot clears it.
DEPLOY_LOCK = Path("/run/visual-guides-deploy.lock")
UNIT_NAME = "visual-guides.service"
PORT = 8791
MAX_ARCHIVE = 32 * 1024 * 1024
RELEASE_ID = r"[0-9a-f]{24}"
# current, previous, then the most recently applied others.
KEEP_RELEASES = 3
PRUNING_NAME = rf"\.{RELEASE_ID}\.pruning"
# rmtree takes dir_fd from Python 3.11; the Pi runs 3.11.
CAN_PRUNE = sys.version_info >= (3, 11) and shutil.rmtree.avoids_symlink_attacks
STATIC_SUFFIXES = {".css", ".gif", ".html", ".ico", ".jpeg", ".jpg", ".js", ".json", ".png", ".svg", ".txt", ".webp"}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def artifact_paths(project):
    """Return the explicit code/static allowlist, with no generated content."""
    paths = []
    for path in project.glob("*.py"):
        if path.name != "deploy.py" and not path.name.startswith("test_") and not path.name.endswith("_test.py"):
            paths.append(path)
    static = project / "static"
    if static.is_dir():
        for path in static.rglob("*"):
            if path.is_file() and path.suffix.lower() in STATIC_SUFFIXES:
                paths.append(path)
    relative = sorted(path.relative_to(project).as_posix() for path in paths)
    if "app.py" not in relative:
        raise ValueError("app.py is required")
    return relative


def build_manifest(project):
    files = {}
    for relative in artifact_paths(project):
        path = project / relative
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"refusing non-regular artifact: {relative}")
        files[relative] = sha256(path.read_bytes())
    unit = (project / "visual-guides.service").read_bytes()
    manifest = {"schema": 1, "files": files, "unit_sha256": sha256(unit)}
    manifest["release"] = sha256(canonical(manifest))[:24]
    return manifest


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def make_archive(project, manifest):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for relative in manifest["files"]:
            info = archive.gettarinfo(str(project / relative), relative)
            info.mode = 0o644
            with (project / relative).open("rb") as stream:
                archive.addfile(info, stream)
        data = canonical(manifest) + b"\n"
        info = tarfile.TarInfo("manifest.json")
        info.mode, info.size = 0o644, len(data)
        archive.addfile(info, io.BytesIO(data))
    if output.tell() > MAX_ARCHIVE:
        raise ValueError("release archive exceeds 32 MiB")
    return output.getvalue()


def run_ssh(target, mode, *, stdin=b"", manifest=None):
    if not re.fullmatch(r"[A-Za-z0-9_.@:-]+", target) or target.startswith("-"):
        raise ValueError("invalid SSH target")
    source = Path(__file__).read_text()
    command = f"sudo -n /usr/bin/python3 -c {shlex.quote(source)} --remote-{mode}"
    if manifest is not None:
        command += " --manifest " + shlex.quote(canonical(manifest).decode())
    try:
        result = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=5", "--", target, command],
            input=stdin, capture_output=True, timeout=45 if mode != "apply" else 90,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"SSH {mode} failed: {error}") from error
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()[-1200:]
        raise RuntimeError(f"remote {mode} failed ({result.returncode}): {detail}")
    return json.loads(result.stdout or b"{}")


def safe_manifest(raw):
    manifest = json.loads(raw) if isinstance(raw, str) else raw
    if manifest.get("schema") != 1 or not re.fullmatch(RELEASE_ID, manifest.get("release", "")):
        raise ValueError("invalid release manifest")
    unsigned = {key: value for key, value in manifest.items() if key != "release"}
    if sha256(canonical(unsigned))[:24] != manifest["release"]:
        raise ValueError("release digest mismatch")
    files = manifest.get("files")
    if not isinstance(files, dict) or "app.py" not in files:
        raise ValueError("invalid file manifest")
    for name, digest in files.items():
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("unsafe manifest entry")
    if not re.fullmatch(r"[0-9a-f]{64}", manifest.get("unit_sha256", "")):
        raise ValueError("invalid unit digest")
    return manifest


def open_child(name, parent):
    """Open one directory entry, refusing a symlink or anything not a directory."""
    try:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError(f"refusing symlinked or non-directory path component: {name}") from error
        raise


@contextmanager
def open_directory(path):
    """Yield a descriptor reached from / without following any symlink."""
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in path.parts[1:]:
            child = open_child(name, descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def open_deployment():
    """Yield the current id, previous id and a descriptor for the releases directory.

    The pi account can replace entries under its home, so the links and every
    later listing, rename and delete go through one descriptor chain: swapping a
    path afterwards cannot redirect them. Raises FileNotFoundError before the
    first deployment.
    """
    with open_directory(ROOT) as root:
        releases = open_child(RELEASES.name, root)
        try:
            yield (link_release(CURRENT.name, root, releases),
                   link_release(PREVIOUS.name, root, releases), releases)
        finally:
            os.close(releases)


def link_release(link, root, releases):
    """Return the release id a managed link names, or None when it is absent."""
    try:
        info = os.stat(link, dir_fd=root, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISLNK(info.st_mode):
        raise ValueError(f"refusing unmanaged path: {link}")
    folder, _, release = os.readlink(link, dir_fd=root).partition("/")
    if folder != RELEASES.name or not re.fullmatch(RELEASE_ID, release):
        raise ValueError(f"refusing foreign release link: {link}")
    try:
        os.close(open_child(release, releases))
    except FileNotFoundError as error:
        raise ValueError(f"release link target is missing: {link}") from error
    return release


def installed_links(manifest=None):
    """Return the current and previous link targets, or None for each absent one.

    Also refuses a manifest whose release id is taken by anything but a directory.
    """
    try:
        with open_deployment() as (current, previous, releases):
            if manifest:
                with suppress(FileNotFoundError):
                    os.close(open_child(manifest["release"], releases))
            return tuple(release and f"releases/{release}" for release in (current, previous))
    except FileNotFoundError:
        if os.path.lexists(CURRENT) or os.path.lexists(PREVIOUS):
            raise ValueError("release link without a releases directory") from None
        return None, None


def regular_sha(path):
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError(f"refusing non-regular file: {path}")
    return sha256(path.read_bytes())


def systemctl(*args, check=True):
    return subprocess.run(["/usr/bin/systemctl", *args], capture_output=True, text=True, check=check, timeout=20)


def listener_owner():
    result = subprocess.run(["/usr/bin/ss", "-H", "-ltnp", f"sport = :{PORT}"], capture_output=True, text=True, timeout=10)
    if result.returncode:
        detail = result.stderr.strip()[-500:]
        raise RuntimeError(f"listener discovery failed ({result.returncode}): {detail}")
    return result.stdout.strip()


def inspect_remote(manifest=None):
    if ROOT.exists():
        allowed = {"releases", "current", "previous", OWNER_MARKER.name}
        unexpected = sorted(path.name for path in ROOT.iterdir() if path.name not in allowed)
        if unexpected or (any(ROOT.iterdir()) and not OWNER_MARKER.is_file()):
            raise ValueError("refusing pre-existing unmanaged deployment root")
    current, previous = installed_links(manifest)
    unit_sha = regular_sha(UNIT_PATH)
    active = systemctl("is-active", UNIT_NAME, check=False).stdout.strip()
    enabled = systemctl("is-enabled", UNIT_NAME, check=False).stdout.strip()
    listener = listener_owner()
    if listener and active != "active":
        raise ValueError(f"port {PORT} has a foreign listener")
    installed = None
    if current and manifest:
        installed = json.loads((ROOT / current / "manifest.json").read_text())
        safe_manifest(installed)
        verify_release(ROOT / current, installed)
    if unit_sha is not None and manifest:
        managed_hashes = {manifest["unit_sha256"]}
        if installed:
            managed_hashes.add(installed["unit_sha256"])
        if unit_sha not in managed_hashes or (not current and unit_sha != manifest["unit_sha256"]):
            raise ValueError("existing service unit is not managed by this checkout")
    return {"current": current, "previous": previous, "unit_sha256": unit_sha, "active": active, "enabled": enabled, "port_listening": bool(listener)}


def extract_release(archive_stream, manifest, destination):
    destination.mkdir(mode=0o755)
    seen = set()
    with tarfile.open(fileobj=archive_stream, mode="r|gz") as archive:
        for member in archive:
            if not member.isfile() or member.name not in {*manifest["files"], "manifest.json"} or member.name in seen:
                raise ValueError("archive contains an unexpected member")
            data = archive.extractfile(member).read()
            expected = sha256(data)
            if member.name == "manifest.json":
                if safe_manifest(data.decode()) != manifest:
                    raise ValueError("archive manifest mismatch")
            elif expected != manifest["files"][member.name]:
                raise ValueError(f"artifact checksum mismatch: {member.name}")
            path = destination / member.name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o644)
            seen.add(member.name)
    if seen != {*manifest["files"], "manifest.json"}:
        raise ValueError("archive is incomplete")


def verify_release(release, manifest):
    """Verify all content in an existing immutable release before reuse."""
    expected = {*manifest["files"], "manifest.json"}
    found = set()
    for path in release.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"reused release contains a symlink: {path}")
        if path.is_file():
            found.add(path.relative_to(release).as_posix())
    if found != expected:
        raise ValueError("reused release file set does not match its manifest")
    if regular_sha(release / "manifest.json") != sha256(canonical(manifest) + b"\n"):
        raise ValueError("release ID collision or unmanaged release")
    for relative, digest in manifest["files"].items():
        if regular_sha(release / relative) != digest:
            raise ValueError(f"reused release checksum mismatch: {relative}")


def replace_link(path, target):
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.symlink_to(target)
    os.replace(temporary, path)


def ensure_private_token():
    account = pwd.getpwnam("pi")
    TOKEN.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if TOKEN.exists():
        if regular_sha(TOKEN) is None:
            raise ValueError("token is not a regular file")
        value = TOKEN.read_text().strip()
        try:
            value.encode("ascii")
        except UnicodeEncodeError as error:
            raise ValueError("existing API token is not ASCII") from error
        if not 24 <= len(value) <= 512 or any(character.isspace() for character in value):
            raise ValueError("existing API token has an invalid format")
    else:
        fd = os.open(TOKEN, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(secrets.token_urlsafe(32) + "\n")
    os.chown(TOKEN.parent, account.pw_uid, account.pw_gid)
    os.chown(TOKEN, account.pw_uid, account.pw_gid)
    TOKEN.parent.chmod(0o700)
    TOKEN.chmod(0o600)


def health_ok(attempts=20):
    import urllib.request
    for _ in range(attempts):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/health", timeout=2) as response:
                body = json.loads(response.read())
                if response.status == 200 and body == {"ok": True, "service": "visual-guides"}:
                    return True
        except (OSError, ValueError):
            pass
        time.sleep(0.5)
    return False


def restore_deployment(before, prior_unit):
    """Best-effort restoration of every service state changed during cutover."""
    if before["current"]:
        replace_link(CURRENT, before["current"])
    else:
        CURRENT.unlink(missing_ok=True)
    if before["previous"]:
        replace_link(PREVIOUS, before["previous"])
    else:
        PREVIOUS.unlink(missing_ok=True)
    if prior_unit is None:
        UNIT_PATH.unlink(missing_ok=True)
    else:
        temporary = UNIT_PATH.with_name(f".{UNIT_PATH.name}.{os.getpid()}.rollback")
        temporary.write_bytes(prior_unit)
        temporary.chmod(0o644)
        os.replace(temporary, UNIT_PATH)
    systemctl("daemon-reload")
    if before["enabled"] == "enabled":
        systemctl("enable", UNIT_NAME)
    else:
        systemctl("disable", UNIT_NAME, check=False)
    if before["active"] == "active":
        systemctl("restart", UNIT_NAME)
    else:
        systemctl("stop", UNIT_NAME, check=False)


def apply_release(manifest):
    if sha256(UNIT_TEMPLATE.encode()) != manifest["unit_sha256"]:
        raise ValueError("embedded service unit differs from manifest")
    before = inspect_remote(manifest)
    target = f"releases/{manifest['release']}"
    if (before["current"] == target and before["unit_sha256"] == manifest["unit_sha256"]
            and before["active"] == "active" and before["enabled"] == "enabled"
            and health_ok(attempts=1)):
        # inspect_remote verified every installed file before this no-op.
        return before
    prior_unit = UNIT_PATH.read_bytes() if before["unit_sha256"] else None
    release = RELEASES / manifest["release"]
    if os.path.lexists(release):
        with open_directory(release) as descriptor:
            verify_release(release, manifest)
            os.utime(descriptor)  # Pruning orders releases by last apply.
    else:
        RELEASES.mkdir(parents=True, exist_ok=True, mode=0o755)
        incoming = RELEASES / ("." + manifest["release"] + f".{os.getpid()}.incoming")
        try:
            extract_release(sys.stdin.buffer, manifest, incoming)
            os.rename(incoming, release)
        finally:
            if incoming.exists():
                shutil.rmtree(incoming)
    account = pwd.getpwnam("pi")
    os.chown(ROOT, account.pw_uid, account.pw_gid)
    if not OWNER_MARKER.exists():
        OWNER_MARKER.write_text("schema=1\n")
        OWNER_MARKER.chmod(0o644)
    ensure_private_token()
    try:
        if before["current"] and before["current"] != target:
            replace_link(PREVIOUS, before["current"])
        replace_link(CURRENT, target)
        unit_bytes = UNIT_TEMPLATE.encode()
        temporary = UNIT_PATH.with_name(f".{UNIT_PATH.name}.{os.getpid()}.tmp")
        temporary.write_bytes(unit_bytes)
        temporary.chmod(0o644)
        os.replace(temporary, UNIT_PATH)
        systemctl("daemon-reload")
        systemctl("enable", UNIT_NAME)
        systemctl("restart", UNIT_NAME)
        if not health_ok():
            raise RuntimeError("health check failed")
    except Exception as error:
        try:
            restore_deployment(before, prior_unit)
        except Exception as rollback_error:
            raise RuntimeError(
                f"deployment failed and rollback failed: {rollback_error}"
            ) from error
        raise RuntimeError(f"deployment failed; restored previous state: {error}") from error
    return inspect_remote(manifest)


def scan_releases(releases):
    """Return {release id: mtime}, interrupted prunes, and entries to leave alone."""
    applied, unfinished, unrecognised = {}, [], []
    for name in sorted(os.listdir(releases)):
        info = os.stat(name, dir_fd=releases, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            unrecognised.append(name)
        elif re.fullmatch(RELEASE_ID, name):
            applied[name] = info.st_mtime_ns
        elif re.fullmatch(PRUNING_NAME, name):
            unfinished.append(name)
        else:
            unrecognised.append(name)
    return applied, unfinished, unrecognised


def surplus_releases(applied, current, previous):
    """Choose what exceeds KEEP_RELEASES; the linked releases are never surplus.

    A release directory's mtime is its last apply: extraction sets it, reuse
    refreshes it, and nothing else writes inside an immutable release.
    """
    linked = {current, previous} - {None}
    others = sorted(applied.keys() - linked, key=lambda name: (applied[name], name), reverse=True)
    return sorted(others[max(0, KEEP_RELEASES - len(linked)):])


def remove_release(name, releases):
    """Delete one scanned entry of the open releases directory."""
    if re.fullmatch(RELEASE_ID, name):
        # Renaming first means an interrupted delete never leaves a partial tree
        # under a release id, where it would block redeploying that release.
        pruning = f".{name}.pruning"
        try:
            os.rename(name, pruning, src_dir_fd=releases, dst_dir_fd=releases)
        except FileNotFoundError:
            return
        name = pruning
    shutil.rmtree(name, dir_fd=releases)


def prune_releases(verified):
    """Delete surplus releases. Call only after ``verified`` is active and healthy."""
    if not CAN_PRUNE:
        raise RuntimeError("this Python cannot delete through a directory descriptor")
    with open_deployment() as (current, previous, releases):
        if current != verified:
            raise ValueError("refusing to prune: current is not the release just verified")
        applied, unfinished, unrecognised = scan_releases(releases)
        surplus = surplus_releases(applied, current, previous)
        pruned, failed = [], {}
        for name in [*unfinished, *surplus]:
            try:
                remove_release(name, releases)
                pruned.append(name)
            except OSError as error:
                failed[name] = str(error)
    return {"limit": KEEP_RELEASES, "found": len(applied), "pruned": pruned, "failed": failed,
            "kept": sorted(applied.keys() - set(surplus)), "unrecognised": unrecognised}


def preview_prune(manifest):
    """Report what applying this manifest would prune, changing nothing."""
    try:
        with open_deployment() as (current, previous, releases):
            applied, unfinished, unrecognised = scan_releases(releases)
    except FileNotFoundError:
        current, previous, applied, unfinished, unrecognised = None, None, {}, [], []
    found = len(applied)
    if manifest["release"] != current:
        current, previous = manifest["release"], current or previous
        applied.setdefault(current, 0)
    surplus = surplus_releases(applied, current, previous)
    return {"limit": KEEP_RELEASES, "found": found, "would_prune": [*unfinished, *surplus],
            "would_keep": sorted(applied.keys() - set(surplus)), "unrecognised": unrecognised}


def prune_report(operation, *args):
    """Report any pruning error as data: it must not fail a verified deployment."""
    try:
        return operation(*args)
    except Exception as error:
        return {"limit": KEEP_RELEASES, "error": f"{type(error).__name__}: {error}"}


def prune_summary(report):
    if "error" in report:
        return f"WARNING: releases were not pruned: {report['error']}"
    if "would_prune" in report:
        text = (f"Releases: {report['found']} on the Pi; a deploy would prune {len(report['would_prune'])}"
                f" and keep {len(report['would_keep'])} (limit {report['limit']}).")
    else:
        text = (f"Releases: {report['found']} on the Pi; pruned {len(report['pruned'])}"
                f" and kept {len(report['kept'])} (limit {report['limit']}).")
    if report["unrecognised"]:
        text += f"\nLeft alone, not a release: {', '.join(report['unrecognised'])}"
    for name, error in report.get("failed", {}).items():
        text += f"\nWARNING: could not prune {name}: {error}"
    return text


@contextmanager
def deployment_lock():
    """Keep one deployment from pruning a release another is about to activate."""
    with DEPLOY_LOCK.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("another deployment is running") from error
        yield


def remote_check(manifest):
    return {**inspect_remote(manifest), "prune": prune_report(preview_prune, manifest)}


def remote_apply(manifest):
    with deployment_lock():
        result = apply_release(manifest)
        # apply_release raises unless this release is active and healthy, so a
        # failed or rolled-back deployment never gets here.
        return {**result, "prune": prune_report(prune_releases, manifest["release"])}


UNIT_TEMPLATE = """[Unit]
Description=Visual wiring guides
After=network.target

[Service]
Type=simple
User=pi
Group=pi
WorkingDirectory=/home/pi/visual-guides/current
ExecStart=/usr/bin/python3 /home/pi/visual-guides/current/app.py --bind 0.0.0.0 --port 8791 --static-root /home/pi/visual-guides/current/static --token-file /home/pi/.config/visual-guides/api-token
Restart=on-failure
RestartSec=5
TimeoutStopSec=20
PrivateTmp=true
ProtectSystem=strict
ProtectHome=read-only
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", choices=("status", "check", "apply"), default="status")
    parser.add_argument("--target", default="pi@vanpi.lan")
    parser.add_argument("--manifest", help=argparse.SUPPRESS)
    parser.add_argument("--remote-status", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--remote-check", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--remote-apply", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    remote = "apply" if args.remote_apply else "check" if args.remote_check else "status" if args.remote_status else None
    if remote:
        manifest = safe_manifest(args.manifest) if args.manifest else None
        operation = {"apply": remote_apply, "check": remote_check, "status": inspect_remote}[remote]
        result = operation(manifest)
        print(json.dumps(result, sort_keys=True))
        return
    manifest = build_manifest(PROJECT)
    unit = (PROJECT / "visual-guides.service").read_text()
    if unit != UNIT_TEMPLATE or sha256(unit.encode()) != manifest["unit_sha256"]:
        parser.error("visual-guides.service differs from the fixed embedded unit")
    if args.action == "status":
        result = run_ssh(args.target, "status")
    elif args.action == "check":
        result = run_ssh(args.target, "check", manifest=manifest)
    else:
        run_ssh(args.target, "check", manifest=manifest)
        result = run_ssh(args.target, "apply", stdin=make_archive(PROJECT, manifest), manifest=manifest)
    print(json.dumps({"release": manifest["release"], "remote": result}, indent=2, sort_keys=True))
    if "prune" in result:
        print(prune_summary(result["prune"]), file=sys.stderr)


if __name__ == "__main__":
    main()
