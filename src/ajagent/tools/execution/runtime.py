"""Workspace writes and policy-selected execution tools."""
import difflib

from ajagent.sandbox.changes import Changes
from ajagent.sandbox.docker import DockerExecutor
from ajagent.sandbox.local import LocalExecutor, command as command
from ajagent.sandbox.policy import SandboxPolicy
from ajagent.tools.files.history import FileHistory, replace_file
from ajagent.tools.common.base import ToolError, ToolSpec, schema


class Execution:
    def __init__(self, workspace, policy=SandboxPolicy(), session_id=None):
        self.policy = policy
        self.workspace = workspace
        self.options = workspace.options
        self.timeout = workspace.timeout
        self.history = FileHistory(workspace)
        self.changes = Changes(self) if policy.mode == 'workspace-write' else None
        self.executor = (DockerExecutor(workspace, policy, self.changes, session_id)
                         if policy.backend == 'docker' else LocalExecutor(workspace))

    def close(self):
        if getattr(self.executor, 'session', None):
            self.executor.session.close()

    def preview(self, path, content, *, full=False):
        """Preview the diff of a workspace file write"""
        target = self.workspace.resolve(path)
        if target.exists() and (not target.is_file() or target.stat().st_size > self.options.max_file_bytes):
            raise ToolError('too_large', f'Target must be a file of at most {self.options.max_file_bytes} bytes')
        before = target.read_bytes().decode('utf-8') if target.exists() else ''
        lines = difflib.unified_diff(before.splitlines(True), content.splitlines(True), fromfile=path, tofile=path)
        # Keep adjacent removals/additions distinct when a file has no final newline.
        diff = ''.join(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n' for line in lines)
        limit = len(diff) if full else self.options.diff_chars
        return {'path': path, 'before_chars': len(before), 'after_chars': len(content),
                'diff': diff[:limit], 'diff_truncated': len(diff) > limit}

    def write_file(self, path, content):
        change = self.preview(path, content)
        target = self.workspace.resolve(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        backup = self.history.prepare(path, content)
        replace_file(target, content.encode('utf-8'))
        self.history.applied(backup)
        change['change_id'] = backup['id']
        return change, [{'path': path}]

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
        return extra + [ToolSpec('restore_file', 'Restore one file-tool write only when its current hash still matches. Does not undo commands or external changes.',
                         schema({'change_id': {'type':'string', 'pattern':'^[a-f0-9]{32}$'}}, ['change_id']), self.history.restore, 'execute'),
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
