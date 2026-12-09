"""One disposable, offline Linux container per approved command."""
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
    def __init__(self, workspace, policy):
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
            '--mount', f'type=bind,src={root},dst=/workspace,readonly',
            '--workdir', str(directory),
        ]
        # Docker CLI can inject proxy credentials from its own config.
        for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY', 'FTP_PROXY'):
            create.extend(['--env', f'{key}=', '--env', f'{key.lower()}='])
        create += [IMAGE, *argv]
        try:
            # 1. Create a disposable container with the workspace snapshot mounted read-only.
            result = subprocess.run(create, capture_output=True, timeout=remaining(deadline))
            if result.returncode:
                raise ToolError('sandbox_unavailable', f'Cannot create sandbox. Check Docker and local image {IMAGE}')
            # 2. Start the container and attach to its output, with a timeout.
            data, sources = capture([cli, 'start', '-a', name], root, remaining(deadline),
                                    options.command_output_bytes, options, separate)
            data['sandbox'] = {'backend': 'docker', 'mode': 'read-only', 'network': False}
            return data, sources
        except subprocess.TimeoutExpired:
            raise ToolError('timeout', 'Docker creation timed out') from None
        finally:
            # Killing the attached CLI alone does not stop the daemon's process.
            try:
                removed = subprocess.run([cli, 'rm', '-f', name], capture_output=True, timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                raise ToolError('sandbox_cleanup', f'Check Docker container {name}') from None
            if removed.returncode and b'No such container' not in removed.stderr:
                raise ToolError('sandbox_unavailable', f'Cannot confirm Docker cleanup for {name}')
