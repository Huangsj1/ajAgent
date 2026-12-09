"""Run inside Docker with isolated Python. Never import project code here."""
import base64
import json
import os
from pathlib import Path
import stat
import sys


def files(root, limit):
    # get all regular files under root with their relative paths, up to limit entries
    result = {}
    count = 0
    for directory, dirs, names in os.walk(root, onerror=fail):
        count += len(dirs) + len(names)
        if count > limit:
            raise ValueError('Too many entries')
        for name in dirs[:] + names:
            path = Path(directory) / name
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                continue
            regular = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            result[str(path.relative_to(root))] = path if regular else None
    return result


def fail(error):
    raise error


def collect(limit, max_bytes):
    # Collect all changes files between /input and /workspace
    old = files('/input', limit)
    new = files('/workspace', limit)
    changes = []
    for name in sorted(old.keys() | new.keys()):
        previous, current = old.get(name), new.get(name)
        item = {'path': name}
        if name not in new:
            item['reason'] = 'deleted'
        elif current is None:
            item['reason'] = 'link_or_special'
        else:
            mode = stat.S_IMODE(current.stat().st_mode)
            before = previous.read_bytes() if previous else None
            with current.open('rb') as stream:
                content = stream.read(max(max_bytes, len(before or b'')) + 1)
            if previous and mode != stat.S_IMODE(previous.stat().st_mode):
                item['reason'] = 'mode_changed'
            elif before == content:
                continue
            elif not previous and mode & 0o7111:
                item['reason'] = 'unsupported_mode'
            elif len(content) > max_bytes:
                item['reason'] = 'too_large'
            else:
                item['content'] = base64.b64encode(content).decode('ascii')
        changes.append(item)
        if len(changes) > 64:
            raise ValueError('Too many changes')
    print(json.dumps(changes))


if __name__ == '__main__':
    collect(int(sys.argv[1]), int(sys.argv[2]))
