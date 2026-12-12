"""Preview text edits and distinguish temporary writes from durable history."""
import difflib

from ajagent.tools.common.base import ToolError
from ajagent.tools.files.history import FileHistory, replace_file


class FileWriter:
    def __init__(self, workspace, *, staged=False):
        self.workspace = workspace
        self.options = workspace.options
        self.staged = staged
        self.history = None if staged else FileHistory(workspace)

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

    def write_file(self, path, content, *, expected=...):
        change = self.preview(path, content)
        target = self.workspace.resolve(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if self.staged:
            replace_file(target, content.encode('utf-8'))
            self.workspace.check_limits()
            change['status'] = 'staged'
            return change, [{'path': path}]
        backup = self.history.prepare(path, content)
        if expected is not ... and (backup['before_sha256'] if backup['existed'] else None) != expected:
            raise ToolError('workspace_conflict', 'Host file changed before replacement')
        replace_file(target, content.encode('utf-8'), exclusive=expected is None)
        self.history.applied(backup)
        change['change_id'] = backup['id']
        return change, [{'path': path}]
