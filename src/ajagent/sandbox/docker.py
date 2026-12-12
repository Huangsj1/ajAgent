"""Offline execution in a disposable or session-owned container."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from uuid import uuid4

from ajagent.tools.common.base import ToolError
from .process import capture
from .session import SessionContainer
from .workspace import remaining, snapshot

IMAGE = 'ajagent-sandbox:v1'


def docker_cli():
    # GUI-launched terminals may omit Docker Desktop's user bin directory.
    binary = shutil.which('docker') or shutil.which(str(Path.home() / '.docker/bin/docker'))
    if not binary:
        raise ToolError('sandbox_unavailable', 'Docker CLI not found')
    return binary


class DockerExecutor:
    def __init__(self, workspace, policy, changes=None, session_id=None):
        self.session = None
        if policy.lifecycle == "session":
            if not session_id:
                raise ValueError("A session ID is required for session execution")
            self.session = SessionContainer(workspace, session_id, policy)
        self.shared = policy.workspace_scope == 'run'
        self.changes = changes
        self.workspace = workspace
        self.policy = policy

    def execute(self, argv, cwd, timeout, *, script=None):
        deadline = time.monotonic() + timeout
        if script is not None:
            argv = ['python', '-B', str(Path('/workspace') / script.relative_to(self.workspace.root)), *argv]
        elif not argv or argv[0] not in self.workspace.options.allowed_commands:
            raise ToolError('forbidden', 'Executable is not allowed')
        cli = docker_cli()
        if self.shared:
            directory = Path('/workspace') / cwd.relative_to(self.workspace.root)
            self.workspace.invalidate()
            try:
                return self._run(cli, self.workspace.root, directory, argv, deadline, script is not None)
            finally:
                # Failed and timed-out commands may have left partial changes too.
                self.workspace.check_limits()
        with tempfile.TemporaryDirectory(prefix='ajagent-') as tmp:
            # create a temp workspace copy to avoid exposing the original workspace to Docker
            root = Path(tmp).resolve() / 'workspace'
            snapshot(self.workspace, root, self.policy, deadline)
            directory = Path('/workspace') / cwd.relative_to(self.workspace.root)
            return self._run(cli, root, directory, argv, deadline, script is not None)

    def _run(self, cli, root, directory, argv, deadline, separate):
        name = self.session.name if self.session else 'ajagent-v1-' + uuid4().hex
        source = self.session.input if self.session else root
        mount = f'type=bind,src={source},dst={"/input" if self.changes else "/workspace"},readonly'
        user = '10001:10001'
        if self.shared:
            mount = f'type=bind,src={root},dst=/workspace'
            if os.getuid():
                user = f'{os.getuid()}:{os.getgid()}'
        policy = self.policy
        options = self.workspace.options
        # All Docker options precede the fixed image. Model arguments are data.
        create = [
            cli, 'create', '--pull=never', '--name', name, '--network=none',
            '--memory', f'{policy.memory_mb}m', '--cpus', str(policy.cpus),
            '--pids-limit', str(policy.pids_limit), '--user', user,
            '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges',
            '--tmpfs', '/tmp:rw,nosuid,nodev,size=64m',
            '--mount', mount,
            '--workdir', '/workspace' if self.changes or self.session else str(directory),
        ]
        # Docker CLI can inject proxy credentials from its own config.
        for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY', 'FTP_PROXY'):
            create.extend(['--env', f'{key}=', '--env', f'{key.lower()}='])
        if self.changes and not self.shared:
            # Workspace edits are isolated from both host files and the session volume.
            create += ['--tmpfs', f'/workspace:rw,nosuid,nodev,uid=10001,gid=10001,size={policy.snapshot_bytes}']
        if self.shared:
            create += ['--ulimit', f'fsize={policy.snapshot_bytes}:{policy.snapshot_bytes}']
        if self.session:
            return self.session.run(cli, root, create, IMAGE, deadline,
                                    lambda cid: self._execute_in_container(cli, cid, root, directory, argv, deadline, separate))
        if self.changes:
            create += [IMAGE, 'sleep', 'infinity']
        else:
            create += [IMAGE, *argv]
        try:
            # 1. Create a disposable container with the workspace snapshot mounted read-only.
            result = subprocess.run(create, capture_output=True, timeout=remaining(deadline))
            if result.returncode:
                raise ToolError('sandbox_unavailable', f'Cannot create sandbox. Check Docker and local image {IMAGE}')
            if self.changes:
                # 2.1 Writable: Copy the read-only snapshot into a writable tmpfs and run the command in it.
                subprocess.run([cli, 'start', name], check=True, capture_output=True, timeout=remaining(deadline))
                return self._execute_in_container(cli, name, root, directory, argv, deadline, separate)
            # 2.2 Read-only: Start the container and attach to its output, with a timeout.
            data, sources = capture([cli, 'start', '-a', name], root, remaining(deadline),
                                    options.command_output_bytes, options, separate)
            data['sandbox'] = {'backend': 'docker', 'mode': 'read-only', 'network': False}
            return data, sources
        except subprocess.CalledProcessError:
            raise ToolError('sandbox_unavailable', 'Cannot start Docker sandbox') from None
        except subprocess.TimeoutExpired:
            raise ToolError('timeout', 'Docker setup timed out') from None
        finally:
            # Killing the attached CLI alone does not stop the daemon's process.
            try:
                removed = subprocess.run([cli, 'rm', '-f', name], capture_output=True, timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                raise ToolError('sandbox_cleanup', f'Check Docker container {name}') from None
            if removed.returncode and b'No such container' not in removed.stderr:
                raise ToolError('sandbox_unavailable', f'Cannot confirm Docker cleanup for {name}')

    def _execute_in_container(self, cli, name, root, directory, argv, deadline, separate):
        options = self.workspace.options
        # 1. Refresh writable /workspace with the snapshot
        if self.changes and not self.shared:
            reset = ("import os, shutil; "
                     "[shutil.rmtree(e.path) if e.is_dir(follow_symlinks=False) else os.unlink(e.path) "
                     "for e in os.scandir('/workspace')]; "
                     "shutil.copytree('/input', '/workspace', dirs_exist_ok=True)")
            setup, _ = capture([cli, 'exec', name, '/usr/local/bin/python', '-I', '-S', '-c', reset],
                               root, remaining(deadline), 4096, options, False)
            if setup['exit_code']:
                raise ToolError('sandbox_unavailable', 'Cannot refresh sandbox workspace. Check tmpfs capacity.')
        # 2. Run the command in the writable /workspace, with a timeout and bounded output.
        data, sources = capture([cli, 'exec', '-w', str(directory), name, *argv], root,
                                remaining(deadline), options.command_output_bytes, options, separate,
                                monitor=self.workspace.monitor if self.shared else None)
        data['sandbox'] = {'backend': 'docker', 'mode': self.policy.mode, 'network': False}
        if self.shared or not self.changes:
            return data, sources
        if data['exit_code'] != 0:
            data['changes'] = []
            return data, sources

        # 3. Collect the changes made in the writable tmpfs and stage them for review.
        collector = Path(__file__).with_name('collect.py').read_text(encoding='utf-8')
        scan = [cli, 'exec', name, '/usr/local/bin/python', '-I', '-S', '-c', collector,
                str(self.policy.snapshot_entries), str(options.max_file_bytes)]
        report, _ = capture(scan, root, remaining(deadline), 2 * 1024 * 1024, options, False)
        if report['exit_code'] or report['truncated']:
            raise ToolError('sandbox_diff', 'Cannot collect changes. Reduce output files or sizes.')
        items = json.loads(report['output'])
        data['changes'] = self.changes.stage(root, items)
        return data, sources
