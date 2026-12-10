"""Validate untrusted results and keep immutable, single-use write proposals."""
from base64 import b64decode
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from ajagent.tools.common.base import ToolError, ToolSpec, schema


@dataclass(frozen=True)
class Proposal:
    path: str
    original: str | None    # original file hash, None if the file did not exist
    content: str | None     # None means delete, not an empty file


class Changes:
    def __init__(self, execution):
        self.execution = execution
        self.workspace = execution.workspace
        self.pending = {}

    def _proposal(self, root, item):
        name = item['path']
        path = Path(name)
        if (path.is_absolute() or '..' in path.parts or str(path) != name or not path.parts
                or len(name) > self.workspace.options.path_chars or not name.isprintable()):
            raise ToolError('invalid_path', 'Unsafe change path')
        self.workspace.resolve(name)
        if item.get('reason') == 'deleted':
            original = root / path
            if not original.is_file() or original.stat().st_size > self.workspace.options.max_file_bytes:
                raise ToolError('invalid_delete', 'Deletion requires a bounded snapshot file')
            raw = original.read_bytes()
            if b'\0' in raw:
                raise ToolError('binary', 'Binary file')
            raw.decode('utf-8')
            return Proposal(name, sha256(raw).hexdigest(), None)
        if 'reason' in item:
            raise ToolError(item['reason'], 'Unsupported change')
        raw = b64decode(item['content'], validate=True)
        content = raw.decode('utf-8')
        original = (root / path).read_bytes() if (root / path).is_file() else None
        options = self.workspace.options
        if len(raw) > options.max_file_bytes or len(content) > options.write_chars:
            raise ToolError('too_large', 'Change exceeds write limits')
        if b'\0' in raw or b'\0' in (original or b''):
            raise ToolError('binary', 'Binary file')
        if original is not None:
            original.decode('utf-8')
        return Proposal(name, None if original is None else sha256(original).hexdigest(), content)

    def stage(self, root, items):
        changes = []
        # for each change file
        for item in items:
            try:
                proposal = self._proposal(root, item)
                preview = self._preview(proposal)
                if len(self.pending) >= 64:
                    raise ToolError('pending_limit', 'Discard or apply pending changes first')
            except (ValueError, OSError, ToolError) as error:
                changes.append({'path': item['path'], 'status': 'rejected',
                                'reason': getattr(error, 'code', 'invalid_file')})
                continue
            key = uuid4().hex
            self.pending[key] = proposal
            changes.append({'proposal_id': key, 'status': 'pending', **preview})
        return changes

    def _preview(self, proposal, *, full=False):
        # preview the diff of a workspace file write, checking that the original file has not changed since the snapshot
        target = self.workspace.resolve(proposal.path)
        if target.exists() and (not target.is_file() or target.stat().st_size > self.workspace.options.max_file_bytes):
            raise ToolError('sandbox_conflict', 'Target is no longer a supported file')
        digest = sha256(target.read_bytes()).hexdigest() if target.exists() else None
        if digest != proposal.original:
            raise ToolError('sandbox_conflict', 'Workspace changed since snapshot. Run the command again.')
        if proposal.content is None:
            return {'type': 'deleted', **self.execution.preview(proposal.path, '', full=full)}
        return {'type': 'created' if digest is None else 'modified',
                **self.execution.preview(proposal.path, proposal.content, full=full)}

    def inspect(self, proposal_id):
        if proposal_id not in self.pending:
            raise ToolError('unknown_proposal', 'Sandbox proposal unavailable or already consumed')
        return {'tool': 'apply_sandbox_change', 'proposal_id': proposal_id,
                **self._preview(self.pending[proposal_id], full=True)}

    def apply(self, proposal_id):
        # Recheck after the human approval interval, then reuse FileHistory.
        self.inspect(proposal_id)
        proposal = self.pending.pop(proposal_id)
        if proposal.content is None:
            return self.execution.history.delete(proposal.path, proposal.original)
        return self.execution.write_file(proposal.path, proposal.content)

    def discard(self, proposal_id):
        if self.pending.pop(proposal_id, None) is None:
            raise ToolError('unknown_proposal', 'Sandbox proposal unavailable or already consumed')
        return {'status': 'discarded', 'proposal_id': proposal_id}, []

    def specs(self):
        args = schema({'proposal_id': {'type': 'string', 'pattern': '^[a-f0-9]{32}$'}}, ['proposal_id'])
        return [
            ToolSpec('apply_sandbox_change', 'Request approval to apply one pending creation, modification or deletion. '
                     'Returns a change_id for restore_file. Apply before verifying persistent outputs.',
                     args, self.apply, 'execute', parallel=False),
            ToolSpec('discard_sandbox_change', 'Discard a pending sandbox diff without modifying the workspace.',
                     args, self.discard, 'execute', parallel=False),
        ]
