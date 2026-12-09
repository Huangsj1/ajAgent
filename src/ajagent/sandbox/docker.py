"""One disposable, offline Linux container per approved command."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
from uuid import uuid4

from ajagent.tools.common.base import ToolError
from .process import capture
from .workspace import remaining, snapshot

IMAGE = 'ajagent-sandbox:v1'


def docker_cli():
    # GUI-launched terminals may omit Docker Desktop's user bin directory.
    binary = shutil.which('docker') or shutil.which(str(Path.home() / '.docker/bin/docker'))
    if not binary:
        raise ToolError('sandbox_unavailable', 'Docker CLI not found')
    return binary


class DockerExecutor:
    def __init__(self, workspace, policy, changes=None):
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
        with tempfile.TemporaryDirectory(prefix='ajagent-') as tmp:
            # create a temp workspace copy to avoid exposing the original workspace to Docker
            root = Path(tmp).resolve() / 'workspace'
            snapshot(self.workspace, root, self.policy, deadline)
            directory = Path('/workspace') / cwd.relative_to(self.workspace.root)
            return self._run(cli, root, directory, argv, deadline, script is not None)

    def _run(self, cli, root, directory, argv, deadline, separate):
        name = 'ajagent-v1-' + uuid4().hex
        policy = self.policy
        options = self.workspace.options
        # All Docker options precede the fixed image. Model arguments are data.
        create = [
            cli, 'create', '--pull=never', '--name', name, '--network=none',
            '--memory', f'{policy.memory_mb}m', '--cpus', str(policy.cpus),
            '--pids-limit', str(policy.pids_limit), '--user', '10001:10001',
            '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges',
            '--tmpfs', '/tmp:rw,nosuid,nodev,size=64m',
            '--mount', f'type=bind,src={root},dst={"/input" if self.changes else "/workspace"},readonly',
            '--workdir', '/workspace' if self.changes else str(directory),
        ]
        # Docker CLI can inject proxy credentials from its own config.
        for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY', 'FTP_PROXY'):
            create.extend(['--env', f'{key}=', '--env', f'{key.lower()}='])
        if self.changes:
            # Only the container's bounded tmpfs is writable, never a host bind mount.
            create += ['--tmpfs', f'/workspace:rw,nosuid,nodev,uid=10001,gid=10001,size={policy.snapshot_bytes}',
                       IMAGE, 'sleep', 'infinity']
        else:
            create += [IMAGE, *argv]
        try:
            # 1. Create a disposable container with the workspace snapshot mounted read-only.
            result = subprocess.run(create, capture_output=True, timeout=remaining(deadline))
            if result.returncode:
                raise ToolError('sandbox_unavailable', f'Cannot create sandbox. Check Docker and local image {IMAGE}')
            if self.changes:
                # 2.1 Writable: Copy the read-only snapshot into a writable tmpfs and run the command in it.
                return self._writable(cli, name, root, directory, argv, deadline, separate)
            # 2.2 Read-only: Start the container and attach to its output, with a timeout.
            data, sources = capture([cli, 'start', '-a', name], root, remaining(deadline),
                                    options.command_output_bytes, options, separate)
            data['sandbox'] = {'backend': 'docker', 'mode': 'read-only', 'network': False}
            return data, sources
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

    def _writable(self, cli, name, root, directory, argv, deadline, separate):
        options = self.workspace.options
        # 1. Start the container and copy the read-only snapshot into a writable tmpfs.
        for command in ([cli, 'start', name], [cli, 'exec', name, 'cp', '-R', '/input/.', '/workspace']):
            setup = subprocess.run(command, capture_output=True, timeout=remaining(deadline))
            if setup.returncode:
                raise ToolError('sandbox_unavailable', 'Cannot prepare writable sandbox. Check tmpfs capacity.')
        # 2. Run the command in the writable tmpfs, with a timeout and bounded output.
        data, sources = capture([cli, 'exec', '-w', str(directory), name, *argv], root,
                                remaining(deadline), options.command_output_bytes, options, separate)
        data['sandbox'] = {'backend': 'docker', 'mode': self.policy.mode, 'network': False}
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
