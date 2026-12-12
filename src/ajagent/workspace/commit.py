"""Review a fixed set of file versions. Only the harness can approve a commit."""
from hashlib import sha256
import json

from ajagent.harness.budget import BudgetExceeded
from ajagent.tools.common.base import ToolError, ToolSpec, schema


class CommitManager:
    def __init__(self, view, host_execution):
        self.view = view
        self.host = host_execution
        self.refused = False

    def select(self, paths=None):
        changes = self.view.differences()
        if paths is not None:
            if set(paths) - changes.keys():
                raise ToolError('unknown_change', 'Choose pending paths from workspace_status')
            changes = {name: changes[name] for name in paths}
        return changes

    def status(self):
        return {'changes': [{'path': name, 'type': self.kind(name, digest)}
                            for name, digest in self.select().items()]}, []

    def kind(self, name, digest):
        return 'deleted' if digest is None else 'modified' if name in self.view.base else 'created'

    def review(self, paths=None, *, full=True):
        changes = self.select(paths)
        if len(changes) > 64:
            raise ToolError('too_large', 'Review at most 64 changed files at a time')
        entries = []
        total = 0
        for name, digest in changes.items():
            self.check_host(name)
            content = self.content(name, digest)
            preview = self.host.preview(name, content or '', full=full)
            total += len(preview['diff'])
            if total > 2 * 1024 * 1024:
                raise ToolError('too_large', 'Review fewer files at a time')
            entries.append({**preview, 'type': self.kind(name, digest), 'before': self.view.base.get(name),
                            'after': digest})
        token = sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()
        return {'tool': 'commit_changes', 'review_id': token, 'changes': entries}

    def check_host(self, name):
        if not name.isprintable() or len(name) > self.view.options.path_chars:
            raise ToolError('forbidden', 'Unsafe change path')
        if self.view.host_hash(name) != self.view.base.get(name):
            raise ToolError('workspace_conflict', f'{name} changed outside the run. Discard or rebase first.')
        target = self.view.host.resolve(name)
        if target.is_file() and b'\0' in target.read_bytes():
            raise ToolError('binary', f'Cannot commit binary file: {name}')

    def content(self, name, digest):
        target = self.view.resolve(name)
        if digest is None:
            if target.exists():
                raise ToolError('workspace_conflict', f'{name} is no longer deleted')
            return None
        if target.stat().st_size > self.view.options.max_file_bytes:
            raise ToolError('too_large', f'File exceeds commit limit: {name}')
        raw = target.read_bytes()
        if sha256(raw).hexdigest() != digest:
            raise ToolError('workspace_conflict', f'{name} changed during review')
        text = raw.decode('utf-8')
        if '\0' in text or len(text) > self.view.options.write_chars:
            raise ToolError('unsupported_change', f'Only bounded text changes can be committed: {name}')
        return text

    def apply(self, review, accepted, runner):
        # Validate the entire batch before writing the first approved path.
        entries = review['changes']
        names = [entry['path'] for entry in entries]
        if names and self.review(names)['review_id'] != review['review_id']:
            raise ToolError('workspace_conflict', 'Changes no longer match the approved diff')
        applied, rejected = [], []
        for entry in entries:
            try:
                runner.budget.check()
            except BudgetExceeded as exc:
                raise ToolError('budget_limit', str(exc)) from None
            name = entry['path']
            if name not in accepted:
                rejected.append(name)
                self.refused = True
                self.view.refresh_file(name)
                continue
            self.check_host(name)
            content = self.content(name, entry['after'])
            if content is None:
                result, _ = self.host.history.delete(name, entry['before'])
                self.view.base.pop(name)
            else:
                result, _ = self.host.write_file(name, content, expected=entry['before'])
                self.view.base[name] = entry['after']
            runner.hooks.changed.add(name)
            record = {'path': name, 'type': entry['type'], 'change_id': result['change_id']}
            runner.events.emit('workspace_committed', runner.step, **record)
            applied.append(record)
        return {'applied': applied, 'rejected': rejected}, [{'path': row['path']} for row in applied]

    def discard(self, paths=None):
        names = list(self.select(paths))
        for name in names:
            self.view.refresh_file(name)
        return {'discarded': names}, []

    def restore(self, change_id):
        if self.select():
            raise ToolError('workspace_dirty', 'Commit or discard current changes before restoring history')
        result = self.host.history.restore(change_id)
        if self.view.base is not None:
            self.view.refresh_file(result[0]['path'])
        return result

    def specs(self):
        paths = schema({'paths': {'type': 'array', 'minItems': 1, 'maxItems': 64, 'uniqueItems': True,
                                  'items': {'type': 'string', 'minLength': 1}}}, [])
        def unauthorized(**kwargs):
            raise ToolError('permission_required', 'Commit requires harness review')
        return [
            ToolSpec('workspace_status', 'List pending project file changes in this run.', schema({}, []), self.status),
            ToolSpec('workspace_diff', 'Preview pending text changes. Omit paths for all.', paths,
                     lambda **args: (self.review(full=False, **args), [])),
            ToolSpec('commit_changes', 'Request review and persist pending paths. Automatic before finish, task checks and checkpoints.',
                     paths, unauthorized, 'execute', parallel=False),
            ToolSpec('discard_changes', 'Reset selected working files to host versions. Omit paths for all pending files.',
                     paths, self.discard, 'execute', parallel=False),
        ]
