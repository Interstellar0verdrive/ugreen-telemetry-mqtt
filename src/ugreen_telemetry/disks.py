"""Identify SATA and USB disks by where they are attached, not by their Linux name."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path


# SCSI host, target and LUN numbers of USB disks are handed out again at every plug.
_USB_HOST = re.compile(r"host\d+|target\d+:\d+:\d+\Z")
_SCSI_ADDRESS = re.compile(r"\d+:\d+:\d+:(\d+)\Z")


def physical_device(name: str, sys_root: Path) -> Path:
    """Resolve /sys/block/<name>/device; raises OSError if the disk is gone."""
    return (sys_root / "block" / name / "device").resolve(strict=True)


def is_usb(device: Path) -> bool:
    # USB bridges and sticks often report rotational=1 and may not pass SMART.
    return any(part.startswith("usb") for part in device.parts)


def disk_id(device: Path, sys_root: Path) -> str:
    """Return a 10-character ID for the disk at this bus position.

    SATA disks use their host sysfs path, the same path that keys their Home
    Assistant entities. A USB disk drops the SCSI host and target numbers, so it
    keeps its ID when it is plugged into the same port again.
    """
    relative = device.relative_to(sys_root.resolve(strict=True))
    if is_usb(device):
        parts = [part for part in relative.parts if not _USB_HOST.fullmatch(part)]
        relative = Path(*(_SCSI_ADDRESS.sub(r"lun\1", part) for part in parts))
    return hashlib.sha256(str(Path("/sys") / relative).encode("utf-8")).hexdigest()[:10]


def current_disk_id(name: str, sys_root: Path) -> str | None:
    try:
        return disk_id(physical_device(name, sys_root), sys_root)
    except (OSError, ValueError):
        return None
