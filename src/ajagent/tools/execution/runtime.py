"""Workspace writes and policy-selected execution tools."""

from ajagent.workspace.manager import RunWorkspace
from ajagent.workspace.commit import CommitManager
from ajagent.sandbox.changes import Changes
from ajagent.sandbox.docker import DockerExecutor
from ajagent.sandbox.local import LocalExecutor, command as command
from ajagent.sandbox.policy import SandboxPolicy
from ajagent.tools.files.writer import FileWriter
from ajagent.tools.common.base import ToolError, ToolSpec, schema


class Execution:
    def __init__(self, workspace, policy=SandboxPolicy(), session_id=None):
        self.host = workspace
        self.commit = None
        self.policy = policy
        self.workspace = workspace
        self.options = workspace.options
        self.timeout = workspace.timeout
        self.writer = FileWriter(workspace)
        self.history = self.writer.history
        self.changes = (Changes(self) if policy.mode == 'workspace-write' and policy.workspace_scope == 'command'
                        else None)
        self.executor = (DockerExecutor(workspace, policy, self.changes, session_id)
                         if policy.backend == 'docker' else LocalExecutor(workspace))

        if policy.workspace_scope == 'run':
            self.workspace = RunWorkspace(workspace, self.executor.session)
            self.executor.workspace = self.workspace
            self.commit = CommitManager(self.workspace, self.writer)
            self.writer = FileWriter(self.workspace, staged=True)

    def close(self):
        if getattr(self.executor, 'session', None):
            session = self.executor.session
            try:
                if self.commit and session.lease:
                    session._stop()
                    self.workspace.clear()
            finally:
                session.close()

    def preview(self, path, content, *, full=False):
        return self.writer.preview(path, content, full=full)

    def write_file(self, path, content):
        return self.writer.write_file(path, content)

    def run_command(self, argv, directory='.'):
        cwd = self.workspace.resolve(directory)
        if not cwd.is_dir():
            raise ToolError('not_found', 'Working directory does not exist')
        return self.executor.execute(argv, cwd, self.timeout)

    def run_python(self, path, args=None):
        target = self.workspace.resolve(path)
        if target.suffix != '.py' or not target.is_file():
            raise ToolError('invalid_script', 'Choose an existing workspace .py file')
        data, _ = self.executor.execute(args or [], self.workspace.root, self.timeout, script=target)
        return data, [{'path': path, 'kind': 'script'}]

    def specs(self):
        environment = ('in an offline read-only Docker workspace copy' if self.policy.backend == 'docker'
                       else 'on the host without isolation')
        if self.changes:
            environment = ('in a refreshed offline Docker workspace copy. Review changes and call '
                           'apply_sandbox_change per file to persist them')
        if self.policy.lifecycle == 'session':
            environment += '. Use /session for persistent scratch files. /workspace refreshes before each command'
        extra = self.changes.specs() if self.changes else []
        restore = self.history.restore
        if self.commit:
            extra = self.commit.specs()
            restore = self.commit.restore
            environment = ('in the same offline /workspace as file tools throughout this run. '
                           'Edits are staged until commit. Use /session for persistent scratch files')
        return extra + [ToolSpec('restore_file', 'Restore one file-tool write only when its current hash still matches. Does not undo commands or external changes.',
                         schema({'change_id': {'type':'string', 'pattern':'^[a-f0-9]{32}$'}}, ['change_id']), restore, 'execute'),
                ToolSpec('run_python', f'Execute an approved workspace Python script {environment}.', schema({
            'path': {'type': 'string', 'maxLength': self.options.path_chars},
            'args': {'type': 'array', 'maxItems': self.options.command_max_args,
                     'items': {'type': 'string', 'maxLength': self.options.command_arg_chars}}}, ['path']), self.run_python, 'execute'),
            ToolSpec('write_file', 'Create or replace a UTF-8 workspace file after permission.', schema({
            'path': {'type': 'string', 'minLength': 1, 'maxLength': self.options.path_chars},
            'content': {'type': 'string', 'maxLength': self.options.write_chars}}, ['path', 'content']), self.write_file, 'write'),
            ToolSpec('run_command', f'Run an approved argv list {environment}.', schema({
                'argv': {'type': 'array', 'minItems': 1, 'maxItems': self.options.command_max_args,
                         'items': {'type': 'string', 'maxLength': self.options.command_arg_chars}},
                'directory': {'type': 'string', 'maxLength': self.options.path_chars}}, ['argv']), self.run_command, 'execute')]
