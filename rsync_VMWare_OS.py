#!/usr/bin/env python3
"""Replicate VMware Workstation guests. Prototype beside rsync_VMWare_OS.sh.

The shell script is unchanged. Destination still comes from the script name
(rsync_VMWare_solinari.py pushes to solinari-224). One *.vmx mtime decides the
whole guest directory. The files inside a selected guest, including the split
vmdk extents, are then passed to xargs -P. The thread count comes from the
destination. -f copies even when that remote vmx is newer.

VXFS snapshot helpers are present and idle. They stay off until the
vmware0 snapshot cache size is confirmed. --vxsnap turns them on for one run.
"""

from __future__ import annotations

# v0.2 (2026-11-29): xargs -P over the files of each selected guest
# v0.1 (2026-11-29): first Python port of rsync_VMWare_OS.sh
__version__ = "rsync_VMWare_OS.py,v 0.2 2026/11/29"

import argparse
import fnmatch
import glob
import logging
import os
import shlex
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


class ShellLogFormatter(logging.Formatter):
    """Match the (II)/(WW)/(EE) tags of the shell script."""

    _tags = {
        "DEBUG": "DD",
        "INFO": "II",
        "WARNING": "WW",
        "ERROR": "EE",
        "CRITICAL": "EE",
    }

    def format(self, record: logging.LogRecord) -> str:
        tag = self._tags.get(record.levelname, record.levelname)
        return f"({tag}) {record.getMessage()}"


logger = logging.getLogger("rsync_vmware")
_handler = logging.StreamHandler(sys.stderr)
_handler.setFormatter(ShellLogFormatter())
logger.addHandler(_handler)
logger.setLevel(logging.INFO)
logger.propagate = False


SSH_CIPHER = "aes128-gcm@openssh.com"
RSYNC_RSH = f"ssh -c {SSH_CIPHER} -oCompression=no -oBatchMode=yes"
RSYNC_BASE = (
    "-a --info=name,progress1 --delete --whole-file --skip-compress=vmdk "
    "--exclude=*.log --exclude=*.lck"
)
VXSNAP_PREFIX = "/run/user/0"
VXSNAP_OPTIONS = "cachesize=1536g/autogrow=yes"
SRC_DIRS = ["/shared/vmware0/OS"]
WAIT_SECONDS = 5

DEFAULT_VM_LIST = [
    "Solaris10", "Solaris11", "Solaris8",
    "MacOSX_1008", "MacOSX_1012", "MacOSX_1013", "MacOSX_1014",
    "MacOSX_1015", "MacOSX_1200", "MacOSX_1500",
    "Android_7", "Android_8",
]


@dataclass
class HostConfig:
    remote_host: str = ""
    threads: int = 1
    dst_dirs: Optional[List[str]] = None
    default_vm_list: str = ""
    rsync_path: str = ""
    stat_path: str = ""
    vxfs_snapshots: bool = False
    skip_mount_check: bool = False
    skip_stat_check: bool = False

    def __post_init__(self) -> None:
        if self.dst_dirs is None:
            self.dst_dirs = ["/shared/vmware0/OS"]

    def effective_host(self, detected: str) -> str:
        return self.remote_host or detected


def _std(dst: Optional[List[str]] = None, **overrides: object) -> dict:
    config = {
        "dst_dirs": dst or ["/shared/vmware0/OS"],
        "rsync_path": "",
        "stat_path": "",
        "vxfs_snapshots": False,
        "skip_mount_check": False,
        "skip_stat_check": False,
        "threads": 1,
        "default_vm_list": " ".join(DEFAULT_VM_LIST),
    }
    config.update(overrides)
    return config


def host_table() -> Dict[str, HostConfig]:
    """Same destinations and exceptions as rsync_VMWare_OS.sh.

    The 224 aliases are intentional. The KVM script uses 228.
    Snapshots are off on every host in this first version.
    """
    nas = _std(
        dst=["/volume1/vmware0/OS"],
        rsync_path="/opt/bin/rsync",
        skip_mount_check=True,
        skip_stat_check=True,
    )
    short = "Android_7 Android_8 MacOSX_1015 MacOSX_1200 MacOSX_1500"
    rows = {
        "daltigoth": _std(remote_host="daltigoth-224", threads=2),
        "palanthas": _std(remote_host="palanthas-224", threads=2),
        "ravenvale": _std(remote_host="ravenvale-224", threads=2),
        "solinari": _std(remote_host="solinari-224", threads=2),
        "solanthus": _std(default_vm_list=short, skip_mount_check=True),
        "thorbardin": _std(default_vm_list=short, skip_mount_check=True),
        "lothlorien": _std(default_vm_list="Android_7 Android_8", skip_mount_check=True),
        "p50r": _std(default_vm_list="Android_7 Android_8", skip_stat_check=True),
        "wayreth": _std(
            default_vm_list="MacOSX_1015",
            skip_mount_check=True,
            skip_stat_check=True,
        ),
        "kalaman": dict(nas),
        "ligett": dict(nas),
        "istar": _std(skip_mount_check=True),
        "ws541": _std(skip_mount_check=True),
        "styx": _std(),
    }
    return {name: HostConfig(**values) for name, values in rows.items()}


def stamp(mtime: int) -> str:
    if mtime <= 0:
        return "missing"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))


class VMWareReplicator:
    def __init__(self) -> None:
        self.force_checksum = False
        self.force_action = False
        self.poweroff = False
        self.test_only = False
        self.update_only = False
        self.debug = False
        self.vxfs_snapshots = False
        self.remote_host = ""
        self.host_config = HostConfig()
        self.stat_available = True
        self.configs = host_table()
        self.child_processes: List[subprocess.Popen] = []
        os.environ["RSYNC_RSH"] = RSYNC_RSH

    def script_host(self) -> Optional[str]:
        base = os.path.basename(sys.argv[0])
        if base.startswith("rsync_VMWare_"):
            base = base[len("rsync_VMWare_"):]
        for suffix in ("_OS.py", "_OS.sh", ".py", ".sh"):
            if base.endswith(suffix):
                base = base[: -len(suffix)]
                break
        if base in ("", "OS"):
            return None
        return base

    def validate_host(self, hostname: str) -> str:
        if not hostname:
            logger.error("Empty destination host")
            sys.exit(127)
        try:
            socket.gethostbyname(hostname)
        except socket.gaierror:
            logger.error(f'Unable to resolve host "{hostname}"')
            sys.exit(127)
        if hostname == socket.gethostname():
            logger.error(f"Don't run this on {hostname} to push files to {hostname}")
            sys.exit(127)
        return hostname

    def setup_host(self, detected: str) -> None:
        self.host_config = self.configs.get(detected, HostConfig())
        self.remote_host = self.validate_host(self.host_config.effective_host(detected))
        logger.info(f"Remote destination: {self.remote_host}")

    def run_command(
        self,
        command: List[str],
        check: bool = True,
        input_text: Optional[str] = None,
    ) -> subprocess.CompletedProcess:
        return subprocess.run(
            command,
            input=input_text,
            capture_output=True,
            text=True,
            check=check,
        )

    def run_ssh(self, command: str, check: bool = True, input_text: Optional[str] = None) -> subprocess.CompletedProcess:
        return self.run_command(
            ["ssh", "-q", "-c", SSH_CIPHER, "-oCompression=no", "-oBatchMode=yes", self.remote_host, command],
            check=check,
            input_text=input_text,
        )

    def cleanup(self) -> None:
        for process in list(self.child_processes):
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    process.terminate()
            self.child_processes.remove(process)

    def test_ssh(self) -> None:
        logger.info(f"Testing SSH connectivity to {self.remote_host}...")
        result = self.run_ssh("echo ok", check=False)
        if result.returncode != 0 or result.stdout.strip() != "ok":
            logger.error(f"SSH connectivity to {self.remote_host} failed")
            if result.stderr.strip():
                logger.error(result.stderr.strip())
            sys.exit(127)
        logger.info(f"SSH connectivity to {self.remote_host}: OK")

    def test_stat(self) -> None:
        local = self.run_command(["stat", "--version"], check=False)
        if local.returncode != 0:
            logger.warning("Local stat failed. Guest selection will not use vmx times.")
            self.stat_available = False
            return
        remote_bin = self.host_config.stat_path or "stat"
        remote = self.run_ssh(f"{remote_bin} --version", check=False)
        if remote.returncode != 0:
            logger.warning(f"stat failed on {self.remote_host}. Guest selection will not use vmx times.")
            self.stat_available = False
            return
        logger.info("Stat available on source and destination")

    def check_mounts(self) -> None:
        if self.host_config.skip_mount_check:
            logger.info(f"Mount check skipped for {self.remote_host}")
            return
        result = self.run_ssh("cat /proc/mounts", check=False)
        if result.returncode != 0:
            logger.error(f"Could not read mounts on {self.remote_host}")
            sys.exit(127)
        mounted = {}
        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                mounted[parts[1]] = parts[0]
        for dst in self.host_config.dst_dirs or []:
            parent = os.path.dirname(dst)
            device = mounted.get(parent)
            if not device:
                logger.error(f"Directory {dst} does not have a matching remote mount point")
                sys.exit(127)
            logger.info(f"Found remote mount point: {self.remote_host}:{device}")

    def vmrun_guests(self, remote: bool) -> set:
        where = self.remote_host if remote else "local"
        try:
            if remote:
                result = self.run_ssh("vmrun -T ws list", check=False)
                text = result.stdout
                failed = result.returncode != 0
            else:
                result = self.run_command(["vmrun", "-T", "ws", "list"], check=False)
                text = result.stdout
                failed = result.returncode != 0
        except Exception as exc:
            logger.warning(f"Could not list running VMs on {where}: {exc}")
            return set()
        if failed and "Total running VMs" not in text:
            logger.warning(f"Could not list running VMs on {where}")
            return set()
        guests = set()
        for line in text.splitlines():
            path = line.strip()
            parts = path.split("/")
            if "OS" in parts:
                index = parts.index("OS")
                if index + 1 < len(parts) - 1:
                    guests.add(parts[index + 1])
        logger.info(f"Running guests on {where}: {' '.join(sorted(guests)) if guests else '(none)'}")
        return guests

    def resolve_guests(self, requested: List[str], src_dir: str, explicit: bool) -> List[str]:
        names = requested or self.host_config.default_vm_list.split()
        found: List[str] = []
        for name in names:
            matches = sorted(glob.glob(os.path.join(src_dir, name)))
            dirs = [path for path in matches if os.path.isdir(path)]
            if not dirs and explicit:
                logger.warning(f"No guest directory matches {name}")
            found.extend(os.path.basename(path) for path in dirs)
        guests = sorted(set(found))
        logger.info(f"Default VM List: {self.host_config.default_vm_list}")
        logger.info(f"Temp. VM List: {' '.join(guests)}")
        return guests

    def choose_vmx(self, guest_dir: str) -> Optional[str]:
        matches = sorted(
            path for path in glob.glob(os.path.join(guest_dir, "*vmx"))
            if os.path.isfile(path)
        )
        if not matches:
            return None
        if len(matches) > 1:
            logger.warning(f"Multiple vmx files in {guest_dir}; comparing the newest")
            return max(matches, key=lambda path: os.stat(path).st_mtime)
        return matches[0]

    def batch_remote_mtimes(self, paths: List[str]) -> Dict[str, int]:
        if not paths:
            return {}
        stat_bin = self.host_config.stat_path or "stat"
        script = (
            "while IFS= read -r f || [ -n \"$f\" ]; do "
            f'if [ -f "$f" ]; then {stat_bin} -L -c \'%Y %n\' "$f"; '
            'else printf "0 %s\\n" "$f"; fi; done'
        )
        result = self.run_ssh(
            f"bash -c {shlex.quote(script)}",
            check=False,
            input_text="\n".join(paths) + "\n",
        )
        if result.returncode != 0:
            logger.warning(f"Batch stat failed: {result.stderr.strip()}")
            return {}
        mtimes: Dict[str, int] = {}
        for line in result.stdout.splitlines():
            epoch, _, path = line.partition(" ")
            if path:
                try:
                    mtimes[path] = int(epoch)
                except ValueError:
                    mtimes[path] = 0
        logger.info(f"Batch stat completed: {len(mtimes)} vmx file(s)")
        return mtimes

    def running_block(self, guest: str, local_running: set, remote_running: set) -> bool:
        blocked = False
        for where, running in (("locally", local_running), (self.remote_host, remote_running)):
            if guest not in running:
                continue
            if self.force_action:
                logger.warning(f"{guest} is running {where}. -f continues anyway.")
            else:
                logger.warning(f"{guest} is running {where}. Skipping.")
                blocked = True
        return blocked

    def select_guests(self, guests: List[str], src_dir: str, local_running: set, remote_running: set) -> List[str]:
        vmx_by_guest: Dict[str, str] = {}
        for guest in guests:
            if self.running_block(guest, local_running, remote_running):
                continue
            vmx = self.choose_vmx(os.path.join(src_dir, guest))
            if not vmx:
                logger.warning(f"No vmx in {src_dir}/{guest}. Skipping.")
                continue
            vmx_by_guest[guest] = vmx

        compare = not (
            self.force_action or self.host_config.skip_stat_check or not self.stat_available
        )
        remote_mtimes = self.batch_remote_mtimes(list(vmx_by_guest.values())) if compare else {}
        if compare and vmx_by_guest and not remote_mtimes:
            logger.error("Could not stat the remote vmx files. No guests will be copied.")
            return []

        selected: List[str] = []
        for guest, vmx in vmx_by_guest.items():
            if not compare:
                reason = "force" if self.force_action else "stat check skipped"
                logger.info(f"*** Will rsync {guest} ({reason}) to {self.remote_host}")
                selected.append(guest)
                continue
            local_m = int(os.stat(vmx).st_mtime)
            remote_m = remote_mtimes.get(vmx, 0)
            guest_label = f"{guest} ({os.path.basename(vmx)})"
            if local_m > remote_m:
                logger.info(
                    f"*** Will rsync {guest_label}: local {stamp(local_m)} "
                    f"is newer than {self.remote_host} {stamp(remote_m)}"
                )
                selected.append(guest)
            elif local_m == remote_m:
                logger.info(f"stat() times on {guest_label} are identical, skipping")
            else:
                logger.info(
                    f"{guest_label} on {self.remote_host} is newer "
                    f"({stamp(remote_m)} > local {stamp(local_m)}). Skipping. -f overrides this."
                )
        return selected

    def rsync_prefix(self) -> List[str]:
        command = ["rsync", *RSYNC_BASE.split()]
        if self.host_config.rsync_path:
            command.extend(["--rsync-path", self.host_config.rsync_path])
        if self.force_checksum:
            command.append("-c")
        if self.update_only:
            command.append("-u")
        if self.test_only or self.debug:
            command.append("-n")
        return command

    def rsync_argv(self, sources: List[str], destination: str) -> List[str]:
        return [*self.rsync_prefix(), *sources, destination]

    def guest_files(self, guest_dir: str) -> List[str]:
        """Files under one guest. Log and lock files stay out of the list."""
        files: List[str] = []
        for root, _dirs, names in os.walk(guest_dir, followlinks=False):
            for name in names:
                if fnmatch.fnmatch(name, "*.log") or fnmatch.fnmatch(name, "*.lck"):
                    continue
                path = os.path.join(root, name)
                if os.path.isfile(path) or os.path.islink(path):
                    files.append(path)
        return files

    def sync_files_parallel(self, files: List[str], remote_dir: str) -> bool:
        """Pass the file list to xargs -P, using the destination's thread count."""
        if not files:
            return True
        workers = max(1, self.host_config.threads)
        destination = f"{self.remote_host}:{remote_dir}/"
        command = [
            "xargs", "-d", r"\n", "-P", str(workers), "-I", "%",
            *self.rsync_prefix(), "%", destination,
        ]
        logger.info(
            f"Parallel rsync of {len(files)} file(s) to {destination}, {workers} at a time"
        )
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self.child_processes.append(process)
        code = 1
        try:
            assert process.stdin is not None
            process.stdin.write("\n".join(files) + "\n")
            process.stdin.close()
            code = process.wait()
        except KeyboardInterrupt:
            self.cleanup()
            raise
        finally:
            if process in self.child_processes:
                self.child_processes.remove(process)
        if code != 0:
            logger.error(f"xargs rsync exited {code}")
            return False
        return True

    def run_rsync(self, command: List[str]) -> bool:
        process = subprocess.Popen(command)
        self.child_processes.append(process)
        code = process.wait()
        if process in self.child_processes:
            self.child_processes.remove(process)
        if code != 0:
            logger.error(f"rsync exited {code}")
            return False
        return True

    def sync_guests(self, guest_dirs: List[str], dst_dir: str) -> bool:
        if not guest_dirs:
            return True
        ok = True
        for guest_dir in guest_dirs:
            guest = os.path.basename(guest_dir.rstrip("/"))
            groups: Dict[str, List[str]] = {}
            for path in self.guest_files(guest_dir):
                rel_dir = os.path.dirname(os.path.relpath(path, guest_dir))
                remote = f"{dst_dir}/{guest}"
                if rel_dir and rel_dir != ".":
                    remote = remote + "/" + rel_dir.replace(os.sep, "/")
                groups.setdefault(remote, []).append(path)
            if not groups:
                logger.warning(f"No files to copy in {guest_dir}")
                continue
            if not self.test_only and not self.debug:
                quoted = " ".join(shlex.quote(path) for path in sorted(groups))
                made = self.run_ssh(f"mkdir -p {quoted}", check=False)
                if made.returncode != 0:
                    logger.error(f"Could not create destination directories for {guest}")
                    ok = False
                    continue
            guest_ok = True
            for remote, paths in groups.items():
                if not self.sync_files_parallel(paths, remote):
                    guest_ok = False
            if not guest_ok:
                ok = False
                continue
            # Per-file rsync does not remove extents that no longer exist.
            logger.info(f"Removing destination files in {guest} that are no longer in the source")
            if not self.run_rsync(self.rsync_argv(
                [guest_dir + "/"],
                f"{self.remote_host}:{dst_dir}/{guest}/",
            )):
                ok = False
        return ok

    def remove_cores(self, guest_dir: str) -> None:
        for root, _dirs, files in os.walk(guest_dir):
            for name in files:
                if name.startswith("core.") or (name.startswith("vmcores") and name.endswith("gz")):
                    path = os.path.join(root, name)
                    logger.info(f"Removing {path}")
                    try:
                        os.remove(path)
                    except OSError as exc:
                        logger.warning(f"Could not remove {path}: {exc}")

    def copy_scripts(self, dst_dir: str) -> bool:
        parent = os.path.dirname(dst_dir)
        scripts = os.path.dirname(os.path.abspath(sys.argv[0]))
        if os.path.basename(scripts) != "scripts":
            scripts = os.path.join(os.path.dirname(SRC_DIRS[0]), "scripts")
        logger.info(f"Copying scripts directory to {self.remote_host}:{parent}/")
        return self.run_rsync(self.rsync_argv([scripts], f"{self.remote_host}:{parent}/"))

    def vxfs_identity(self, src_dir: str) -> Optional[Tuple[str, str, str, str, str]]:
        if not shutil_which("vxsnap"):
            return None
        mount = self.run_command(["df", "--output=target", src_dir], check=False)
        if mount.returncode != 0:
            return None
        lines = mount.stdout.splitlines()
        fs_mount = lines[1].strip() if len(lines) > 1 else ""
        fstype = self.run_command(["findmnt", "-no", "FSTYPE", fs_mount], check=False)
        if fstype.stdout.strip() != "vxfs":
            return None
        source = self.run_command(["findmnt", "-no", "SOURCE", fs_mount], check=False).stdout.strip()
        parts = source.split("/")
        if len(parts) < 6:
            return None
        vxdg, vxlv = parts[4], parts[5]
        snap_lv = f"{vxlv}_snapshot"
        snap_mnt = f"{VXSNAP_PREFIX}/{snap_lv}"
        return vxdg, vxlv, snap_lv, snap_mnt, fs_mount

    def check_existing_snapshot(self, src_dir: str) -> Optional[Tuple[str, str, str, str, str]]:
        identity = self.vxfs_identity(src_dir)
        if not identity:
            return None
        vxdg, vxlv, snap_lv, snap_mnt, fs_mount = identity
        mounted = self.run_command(["findmnt", "-no", "FSTYPE", snap_mnt], check=False)
        if mounted.returncode == 0 and mounted.stdout.strip() == "vxfs":
            logger.info(f"Found existing VXFS snapshot mount: {snap_mnt}")
            return identity
        return None

    def create_snapshot(self, src_dir: str) -> Optional[Tuple[str, str, str, str, str]]:
        identity = self.vxfs_identity(src_dir)
        if not identity:
            logger.error(f"{src_dir} is not on vxfs or vxsnap is missing")
            return None
        vxdg, vxlv, snap_lv, snap_mnt, _fs_mount = identity
        if self.debug or self.test_only:
            logger.info(f"Dry-run: would create VXFS snapshot {vxdg}/{snap_lv}")
            return None
        logger.info(f"Creating VXFS snapshot for {vxdg}/{vxlv}...")
        self.run_command(["vxsnap", "-g", vxdg, "prepare", vxlv], check=False)
        made = self.run_command(
            ["vxsnap", "-g", vxdg, "make", f"source={vxlv}/newvol={snap_lv}/{VXSNAP_OPTIONS}"],
            check=False,
        )
        if made.returncode != 0:
            logger.error(f"vxsnap make failed: {(made.stderr or made.stdout).strip()}")
            self.run_command(["vxsnap", "-g", vxdg, "-f", "unprepare", vxlv], check=False)
            return None
        device = f"/dev/vx/dsk/{vxdg}/{snap_lv}"
        if not os.path.exists(device):
            logger.error(f"Snapshot device {device} was not created")
            self.run_command(["vxsnap", "-g", vxdg, "-f", "unprepare", vxlv], check=False)
            return None
        os.makedirs(snap_mnt, exist_ok=True)
        mounted = self.run_command(["mount", "-t", "vxfs", "-o", "ro,noatime,largefiles", device, snap_mnt], check=False)
        if mounted.returncode != 0:
            logger.error(f"Mount of {device} failed: {mounted.stderr.strip()}")
            self.destroy_snapshot(vxdg, vxlv, snap_lv, snap_mnt)
            return None
        return identity

    def destroy_snapshot(self, vxdg: str, vxlv: str, snap_lv: str, snap_mnt: str) -> None:
        if self.debug or self.test_only:
            return
        mounted = self.run_command(["findmnt", "-no", "FSTYPE", snap_mnt], check=False)
        if mounted.returncode == 0 and mounted.stdout.strip() == "vxfs":
            umount = self.run_command(["umount", snap_mnt], check=False)
            if umount.returncode != 0:
                logger.warning(f"Failed to unmount {snap_mnt}. Snapshot left in place.")
                return
        logger.info(f"Destroying VXFS snapshot {vxdg}/{snap_lv}")
        self.run_command(["vxsnap", "-g", vxdg, "dis", snap_lv], check=False)
        self.run_command(["vxedit", "-g", vxdg, "-fr", "rm", snap_lv], check=False)
        self.run_command(["vxsnap", "-g", vxdg, "-f", "unprepare", vxlv], check=False)

    def do_poweroff(self) -> None:
        if self.test_only or self.debug:
            logger.info("Poweroff ignored on a test or debug run")
            return
        logger.info(f"Running hastop -local on {self.remote_host}")
        self.run_ssh("sync; hastop -local", check=False)
        logger.info(f"Running /sbin/poweroff on {self.remote_host}")
        self.run_ssh("sync; /sbin/poweroff", check=False)

    def main(self) -> int:
        parser = argparse.ArgumentParser(
            description="Replicate VMware Workstation guests. The .vmx mtime gates each guest directory.",
        )
        parser.add_argument("-c", "--checksum", action="store_true", help="Force checksums")
        parser.add_argument("-d", "--debug", action="store_true", help="Dry-run, and do not take a snapshot")
        parser.add_argument("-f", "--force", action="store_true", help="Copy even if the destination vmx is newer")
        parser.add_argument("-p", "--poweroff", action="store_true", help="hastop -local and poweroff the destination after a real copy")
        parser.add_argument("-s", "--novxsnap", action="store_true", help="Do not take a VXFS snapshot")
        parser.add_argument("--vxsnap", action="store_true", help="Take a VXFS snapshot for this run (off unless asked)")
        parser.add_argument("-t", "--test", action="store_true", help="rsync -n. Do not copy, delete, snapshot, or power off")
        parser.add_argument("-u", "--update", action="store_true", help="Pass -u to rsync")
        parser.add_argument("--host", dest="host", help="Destination host, overriding the script name")
        parser.add_argument("-V", "--version", action="version", version=__version__)
        parser.add_argument("vm_list", nargs="*", help="Guest directories to consider")
        args = parser.parse_args()

        if os.geteuid() != 0:
            logger.error("This script must be run as root")
            sys.exit(1)

        self.force_checksum = args.checksum
        self.debug = args.debug
        self.force_action = args.force
        self.poweroff = args.poweroff
        self.test_only = args.test
        self.update_only = args.update
        if args.novxsnap:
            self.vxfs_snapshots = False
            logger.info("VXFS snapshots disabled by -s")
        elif args.vxsnap:
            self.vxfs_snapshots = True
            logger.info("VXFS snapshots enabled by --vxsnap")
        else:
            self.vxfs_snapshots = False
            logger.info("VXFS snapshots are off. Pass --vxsnap to take one.")

        detected = args.host or self.script_host()
        if not detected:
            logger.error("Could not tell the destination from the script name. Pass --host.")
            sys.exit(127)
        if not args.host:
            self.validate_host(detected)
        self.setup_host(detected)
        self.test_ssh()
        if not self.host_config.skip_stat_check:
            self.test_stat()
        self.check_mounts()

        local_running = self.vmrun_guests(remote=False)
        remote_running = self.vmrun_guests(remote=True)

        success = True
        for index, src_dir in enumerate(SRC_DIRS):
            if not os.path.isdir(src_dir):
                logger.warning(f"VM directory {src_dir} not found")
                continue
            dst_dir = self.host_config.dst_dirs[index]
            guests = self.resolve_guests(args.vm_list, src_dir, explicit=bool(args.vm_list))
            selected = self.select_guests(guests, src_dir, local_running, remote_running)
            logger.info(f"Final VM List: {' '.join(selected)}")

            created: Optional[Tuple[str, str, str, str, str]] = None
            source_root = src_dir
            try:
                if selected and self.vxfs_snapshots:
                    existing = self.check_existing_snapshot(src_dir)
                    if existing:
                        created = None
                        _vxdg, _vxlv, _snap_lv, snap_mnt, fs_mount = existing
                        source_root = src_dir.replace(fs_mount, snap_mnt, 1)
                        logger.info(f"Reading guests from existing snapshot {source_root}")
                    else:
                        made = self.create_snapshot(src_dir)
                        if self.test_only or self.debug:
                            logger.info("Dry-run uses the live tree. No snapshot is taken.")
                        elif not made:
                            logger.error("Snapshot was requested and was not created. Guests will not be copied.")
                            selected = []
                            success = False
                        else:
                            created = made
                            _vxdg, _vxlv, _snap_lv, snap_mnt, fs_mount = made
                            source_root = src_dir.replace(fs_mount, snap_mnt, 1)

                dry = self.test_only or self.debug
                if not dry:
                    logger.info(f"Waiting {WAIT_SECONDS} seconds...")
                    time.sleep(WAIT_SECONDS)
                    for guest in selected:
                        self.remove_cores(os.path.join(src_dir, guest))

                guest_dirs = [os.path.join(source_root, guest) for guest in selected]
                if not self.sync_guests(guest_dirs, dst_dir):
                    success = False
                if not self.copy_scripts(dst_dir):
                    success = False
            finally:
                if created:
                    self.destroy_snapshot(*created[:4])

        if self.poweroff:
            self.do_poweroff()
        return 0 if success else 1


def shutil_which(name: str) -> Optional[str]:
    import shutil
    return shutil.which(name)


if __name__ == "__main__":
    replicator = VMWareReplicator()
    try:
        sys.exit(replicator.main())
    except KeyboardInterrupt:
        logger.warning("Interrupted")
        replicator.cleanup()
        sys.exit(130)
    except Exception as exc:
        logger.error(f"Unexpected error: {exc}")
        sys.exit(1)
