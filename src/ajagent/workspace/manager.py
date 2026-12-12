"""Lazy single-copy project view. Session state and backups stay outside the mount."""
from hashlib import sha256
import shutil
import time

from ajagent.sandbox.workspace import snapshot
from ajagent.tools.common.base import ToolError
from ajagent.tools.files.workspace import Workspace
from .manifest import scan


class RunWorkspace(Workspace):
    def __init__(self, host, session):
        self.host = host
        self.session = session
        self.policy = session.policy
        # Manifest of the host workspace at the start of this run
        self.base = None
        self._current = None
        self.blocked = False
        # HostWorkspace/.ajagent/sandboxes/<session>/work
        root = session.folder / 'work'
        config = host.config_path
        if config.is_relative_to(host.root):
            config = root / config.relative_to(host.root)
        super().__init__(root, config, host.timeout, host.options)
        if self.root != root:
            raise ToolError('forbidden', 'Unsafe run mount')

    def prepare(self):
        # Lazy allocation of a single-copy workspace for the session
        with self.session.lock:
            if self.blocked:
                raise ToolError('workspace_unsafe', 'Workspace failed isolation checks. End this run.')
            if self.base is not None:
                return
            self.session.acquire_run()
            if self.root.is_symlink():
                raise ToolError('forbidden', 'Unsafe run mount')
            if self.root.exists():
                self.clear()
            try:
                self.base = snapshot(self.host, self.root, self.policy, time.monotonic() + self.timeout)
            except BaseException:
                self.clear()
                raise

    def resolve(self, name):
        self.prepare()
        target = super().resolve(name)
        if target.exists() and not (target.is_file() or target.is_dir()):
            raise ToolError('forbidden', 'Special files are not allowed')
        return target

    def monitor(self):
        # Race-tolerant accounting while the command is still writing.
        try:
            scan(self.root, self.policy, hashes=False, live=True)
        except FileNotFoundError:
            pass

    def check_limits(self):
        self._current = None
        try:
            scan(self.root, self.policy, hashes=False)
        except (OSError, ToolError):
            self.blocked = True
            raise

    def differences(self):
        if self.base is None:
            return {}
        self.prepare()
        # Reuse a scan across status, validation and review until a writer runs.
        if self._current is None:
            self._current = scan(self.root, self.policy)
        return {key: self._current.get(key) for key in sorted(self.base.keys() | self._current.keys())
                if self._current.get(key) != self.base.get(key)}

    def invalidate(self):
        self._current = None

    def host_hash(self, path):
        target = self.host.resolve(path)
        if not target.exists():
            return None
        if not target.is_file() or target.stat().st_size > self.options.max_file_bytes:
            raise ToolError('workspace_conflict', f'Unsupported target: {path}')
        return sha256(target.read_bytes()).hexdigest()

    def refresh_file(self, path):
        """Refresh only an explicitly discarded or restored path."""
        self.invalidate()
        target = self.resolve(path)
        source = self.host.resolve(path)
        digest = self.host_hash(path)
        if digest is None:
            target.unlink(missing_ok=True)
            self.base.pop(path, None)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            target.chmod(0o755 if source.stat().st_mode & 0o111 else 0o644)
            self.base[path] = digest

    def clear(self):
        # Keep the mount inode stable for the next run of this session.
        if self.root.is_symlink():
            raise ToolError('forbidden', 'Unsafe run mount')
        if self.root.exists():
            for path in self.root.iterdir():
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink()
        self.base = None
        self._current = None
        self.blocked = False
