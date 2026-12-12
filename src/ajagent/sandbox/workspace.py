"""Stage regular files without exposing the original workspace to Docker."""
from hashlib import sha256
import os
from pathlib import Path
import stat
import time

from ajagent.tools.common.base import ToolError


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise ToolError('timeout', 'Sandbox deadline exceeded')
    return seconds


def snapshot(workspace, destination, policy, deadline):
    manifest = {}
    entries = size = 0
    destination.mkdir(exist_ok=True)
    destination.chmod(0o755)
    # Anchor file opens to directory descriptors even if a path is replaced.
    for base, dirs, names, fd in os.fwalk(workspace.root, follow_symlinks=False):
        relative = Path(base).relative_to(workspace.root)
        for name in dirs[:] + names:
            remaining(deadline)
            entries += 1
            if entries > policy.snapshot_entries:
                raise ToolError('too_large', 'Sandbox snapshot entry limit exceeded')
            path = relative / name
            try:
                workspace.resolve(path)
            except ToolError:
                if name in dirs:
                    dirs.remove(name)
                continue
            target = destination / path
            if name in dirs:
                target.mkdir()
                target.chmod(0o755)
                continue
            if not stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                continue
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(name, flags, dir_fd=fd), 'rb') as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    continue
                digest = sha256() if policy.workspace_scope == "run" else None
                with target.open('xb') as output:
                    while chunk := source.read(65536):
                        remaining(deadline)
                        size += len(chunk)
                        if size > policy.snapshot_bytes:
                            raise ToolError('too_large', 'Sandbox snapshot byte limit exceeded')
                        if digest is not None:
                            digest.update(chunk)
                        output.write(chunk)
                if digest is not None:
                    manifest[str(path)] = digest.hexdigest()
                target.chmod(0o755 if info.st_mode & 0o111 else 0o644)
    return manifest
