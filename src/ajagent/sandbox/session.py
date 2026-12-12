"""Own a Docker container and private data volume for one workspace/session pair."""
import fcntl
from hashlib import sha256
import json
import shutil
import subprocess
from threading import RLock, Timer
import time

from ajagent.tools.common.base import ToolError
from .workspace import remaining


class SessionContainer:
    def __init__(self, workspace, session_id, policy):
        key = sha256(f'{workspace.root}\0{session_id}'.encode()).hexdigest()[:32]
        self.name = f'ajagent-session-{key}'
        self.volume = self.name + '-data'
        self.folder = workspace.root / '.ajagent' / 'sandboxes' / key
        self.input = self.folder / 'input'
        self.policy = policy
        self.lock = RLock()
        self.lease = self.timer = self.container = None
        self.paused = False

    def _acquire(self):
        # Acquire a lock on the session folder to prevent multiple processes from using the same container.
        if self.lease:
            return
        for path in (self.folder.parent.parent, self.folder.parent, self.folder, self.input):
            if path.is_symlink():
                raise ToolError('forbidden', 'Unsafe session sandbox directory')
            path.mkdir(exist_ok=True)
        stream = (self.folder / 'lock').open('a')
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            stream.close()
            raise ToolError('sandbox_busy', 'This session is already running in another process') from None
        self.lease = stream

    def acquire_run(self):
        self._acquire()
        # A previous CLI may have died while its container could still write.
        self.marker = self.folder / 'mounted'
        if self.marker.exists() and not self.container:
            from .docker import docker_cli
            self.cli = docker_cli()
            info = self._inspect('container', self.name, time.monotonic() + 5)
            if info and info['State']['Running']:
                self.container = info['Id']
                self.paused = info['State']['Paused']
                self._stop()
            self.marker.unlink(missing_ok=True)

    def _call(self, *args, deadline, missing=False):
        # Run a Docker CLI command with a timeout and optional missing resource tolerance.
        try:
            result = subprocess.run([self.cli, *args], timeout=remaining(deadline),
                                    capture_output=True, text=True)
        except subprocess.TimeoutExpired:
            raise ToolError('timeout', 'Session Docker operation timed out') from None
        if result.returncode:
            if missing and 'no such' in result.stderr.lower():
                return None
            raise ToolError('sandbox_unavailable', f'Docker {args[0]} failed for {self.name}')
        return result.stdout.strip()

    def _inspect(self, kind, name, deadline):
        # Inspect a Docker container or volume and verify ownership by this session.
        raw = self._call(kind, 'inspect', name, deadline=deadline, missing=True)
        if raw is None:
            return None
        info = json.loads(raw)[0]
        labels = info['Config']['Labels'] if kind == 'container' else info['Labels']
        if (labels or {}).get('ajagent.owner') != self.name:
            raise ToolError('sandbox_conflict', 'Docker resource belongs to another owner')
        return info

    def _ensure(self, create, image, deadline):
        # Never resume a container built with obsolete limits or an old image.
        info = self._inspect('container', self.name, deadline)
        image_id = self._call('image', 'inspect', '--format', '{{.Id}}', image, deadline=deadline)
        fingerprint = sha256(repr((create[1:], image_id)).encode()).hexdigest()
        if info and info['Config']['Labels'].get('ajagent.policy') != fingerprint:
            self._call('rm', '-f', info['Id'], deadline=deadline)
            info = None
        owner = 'ajagent.owner=' + self.name
        # 1. Create a persistent volume for this session
        if not self._inspect('volume', self.volume, deadline):
            self._call('volume', 'create', '--label', owner, self.volume, deadline=deadline)
        # 2. Create a disposable container for this session
        if not info:
            self.container = self._call(*create[1:], '--label', owner, '--label', 'ajagent.policy=' + fingerprint,
                                        '--mount', f'type=volume,src={self.volume},dst=/session',
                                        '--env', 'HOME=/session', '--init', image, 'sleep', 'infinity',
                                        deadline=deadline)
        else:
            # A running container without this lease's handle outlived its previous CLI.
            # Restart it to drop orphan processes and volatile mounts before reuse.
            if info['State']['Paused']:
                self._call('unpause', info['Id'], deadline=deadline)
                self.paused = False
            if info['State']['Running'] and self.container != info['Id']:
                self._call('stop', '-t', '1', info['Id'], deadline=deadline)
                info['State']['Running'] = False
            self.container = info['Id']
        # 3. Start the container and ensure the persistent /session volume is initialized with a sticky world-writable directory.
        if not info or not info['State']['Running']:
            self._call('start', self.container, deadline=deadline)
            # Only initialize the volume root. User commands run without root privileges.
            self._call('exec', '-u', '0', self.container, '/bin/chmod', '1777', '/session', deadline=deadline)
        return self.container

    def _stop(self):
        with self.lock:
            if self.timer:
                self.timer.cancel()
                self.timer = None
            if self.container:
                if self.paused:
                    self._call('unpause', self.container, deadline=time.monotonic() + 5, missing=True)
                    self.paused = False
                self._call('stop', '-t', '1', self.container, deadline=time.monotonic() + 6, missing=True)
                self.container = None

    def _idle(self):
        with self.lock:
            if self.timer and time.monotonic() >= self.expires:
                self._stop()

    def run(self, cli, root, create, image, deadline, execute):
        with self.lock:
            self._acquire()
            self.cli = cli
            if self.timer:
                self.timer.cancel()
                self.timer = None
            try:
                shared = self.policy.workspace_scope == 'run'
                if shared:
                    self.marker.touch()
                else:
                    self._clear_input()
                    shutil.copytree(root, self.input, dirs_exist_ok=True)
                container = self._ensure(create, image, deadline)
                data, sources = execute(container)
                if shared:
                    # Freeze detached descendants before host tools inspect untrusted paths.
                    self._call('pause', container, deadline=deadline)
                    self.paused = True
                    data['sandbox']['workspace_scope'] = 'run'
                data['sandbox'].update(lifecycle='session', container=container[:12], persistent_dir='/session')
                self.expires = time.monotonic() + self.policy.idle_seconds
                self.timer = Timer(self.policy.idle_seconds, self._idle)
                self.timer.daemon = True
                self.timer.start()
                return data, sources
            except BaseException:
                # Terminate all in-container descendants on timeout or cancellation.
                self._stop()
                raise
            finally:
                if self.policy.workspace_scope != 'run':
                    self._clear_input()

    def _clear_input(self):
        for path in self.input.iterdir():
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()

    def close(self):
        with self.lock:
            try:
                self._stop()
                if self.lease and hasattr(self, 'marker'):
                    self.marker.unlink(missing_ok=True)
            finally:
                if self.lease:
                    self.lease.close()
                    self.lease = None

    def purge(self, cli):
        """Explicit cleanup only. Never remove the transcript or the real workspace."""
        with self.lock:
            self._acquire()
            self.cli = cli
            try:
                self._stop()
                deadline = time.monotonic() + 15
                info = self._inspect('container', self.name, deadline)
                if info:
                    self._call('rm', '-f', info['Id'], deadline=deadline)
                if self._inspect('volume', self.volume, deadline):
                    self._call('volume', 'rm', self.volume, deadline=deadline)
                self._clear_input()
            finally:
                self.close()
