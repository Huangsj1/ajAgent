"""Inspect a quiescent, untrusted run directory without following links."""
from hashlib import sha256
import os
from pathlib import Path
import stat

from ajagent.tools.common.base import ToolError


def fail(error):
    raise error


def scan(root, policy, *, hashes=True, live=False):
    entries = total = 0
    result = {}
    for base, dirs, names, fd in os.fwalk(root, follow_symlinks=False, onerror=fail):
        relative = Path(base).relative_to(root)
        for name in dirs + names:
            entries += 1
            if entries > policy.snapshot_entries:
                raise ToolError('too_large', 'Run workspace entry limit exceeded')
            path = relative / name
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                if live:
                    continue
                raise ToolError('forbidden', f'Unsafe link or special file in run workspace: {path}')
            total += info.st_size
            if total > policy.snapshot_bytes:
                raise ToolError('too_large', 'Run workspace byte limit exceeded')
            if not hashes or any(part.startswith('.') for part in path.parts):
                continue
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(name, flags, dir_fd=fd), 'rb') as stream:
                digest = sha256()
                while chunk := stream.read(65536):
                    digest.update(chunk)
                result[str(path)] = digest.hexdigest()
    return result
