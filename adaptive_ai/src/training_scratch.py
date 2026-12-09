"""Verified, installation-private tmpfs for supervised Linux training jobs."""
import hashlib
import os
import shutil
import stat

from runtime_sqlite_cache import memory_headroom
from storage_budget import MIB, StoragePressure
from training_status_transport import ROOT, _verified_tmpfs


TMPFS_RESERVE = 8 * MIB


def generation_directory(result_directory):
    installation = hashlib.sha256(os.fsencode(result_directory)).hexdigest()[:24]
    return ROOT / ('homemind-training-' + installation)


def scratch_pressure(reason, detail):
    error = StoragePressure(f'Training tmpfs: {detail}; previous model retained')
    error.reason = reason
    return error


def verify_directory(directory, *, create=False):
    if directory.parent != ROOT or not _verified_tmpfs():
        raise scratch_pressure('training_tmpfs_unavailable', '/dev/shm is not a verified tmpfs mount')
    try:
        if create:
            directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_dev != ROOT.stat().st_dev):
            raise OSError('training directory is not private or resides on another filesystem')
    except OSError as exc:
        raise scratch_pressure('training_tmpfs_unavailable', str(exc)) from exc


def generation_limit(directory, *, existing_bytes, maximum_bytes):
    """Leave room for the journal and preserve host and container memory headroom."""
    verify_directory(directory)
    _, available_mb = memory_headroom()
    try:
        free = shutil.disk_usage(directory).free
    except OSError as exc:
        raise scratch_pressure('training_tmpfs_unavailable', str(exc)) from exc
    if available_mb is None:
        raise scratch_pressure('training_tmpfs_unavailable', 'RAM headroom is unknown')
    capacity = min(maximum_bytes, (existing_bytes + max(0, free - TMPFS_RESERVE)) // 2,
                   (existing_bytes + int(max(0., available_mb) * MIB / 4)) // 2)
    if capacity < max(16 * MIB, existing_bytes):
        raise scratch_pressure('training_tmpfs_capacity', f'available generation capacity is {capacity} bytes')
    return capacity
