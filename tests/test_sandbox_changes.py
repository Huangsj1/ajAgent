"""Approval and conflict checks work without Docker."""
import base64
import json

import pytest

from ajagent.core.types import ToolCall
from ajagent.sandbox.policy import SandboxPolicy
from ajagent.tools.execution.runtime import Execution
from test_harness import runner


def writable_runner(tmp_path, ask):
    run = runner(tmp_path, [], ask=ask)
    run.execution = Execution(run.execution.workspace, SandboxPolicy('docker', 'workspace-write'))
    run.registry.update({tool.name: tool for tool in run.execution.specs()})
    return run


def stage(run, tmp_path, name='file.txt'):
    root = tmp_path / 'snapshot'
    root.mkdir()
    (root / name).write_text('old\n')
    (tmp_path / name).write_text('old\n')
    item = {'path': name, 'content': base64.b64encode(b'new\n').decode()}
    proposal = run.execution.changes.stage(root, [item])[0]
    return ToolCall('apply', 'apply_sandbox_change', json.dumps({'proposal_id': proposal['proposal_id']}))


def test_review_and_restore(tmp_path):
    prompts = []
    run = writable_runner(tmp_path, lambda description: prompts.append(description) or 'once')
    call = stage(run, tmp_path)
    result = run.execute(call)
    assert result.ok and prompts[0]['path'] == 'file.txt' and '-old\n+new' in prompts[0]['diff']
    assert (tmp_path / 'file.txt').read_text() == 'new\n'
    assert 'file.txt' in run.hooks.changed
    assert run.execute(call).error['code'] == 'unknown_proposal'
    run.execution.history.restore(result.data['change_id'])
    assert (tmp_path / 'file.txt').read_text() == 'old\n'


@pytest.mark.parametrize('denied', [True, False])
def test_denial_discards(tmp_path, denied):
    run = writable_runner(tmp_path, lambda _: 'once' if denied else 'deny')
    if denied:
        run.policy.denied.add('write_file')
    call = stage(run, tmp_path)
    assert run.execute(call).error['code'] == 'permission_denied'
    assert not run.execution.changes.pending
    assert (tmp_path / 'file.txt').read_text() == 'old\n'


def test_conflict_during_approval(tmp_path):
    def approve(_):
        (tmp_path / 'file.txt').write_text('human')
        return 'once'
    run = writable_runner(tmp_path, approve)
    assert run.execute(stage(run, tmp_path)).error['code'] == 'sandbox_conflict'
    assert (tmp_path / 'file.txt').read_text() == 'human'


def test_no_approval_and_discard(tmp_path):
    run = writable_runner(tmp_path, None)
    call = stage(run, tmp_path)
    assert run.execute(call).error['code'] == 'permission_required'
    run.execution.changes.discard(**json.loads(call.arguments))
    assert not run.execution.changes.pending
    assert (tmp_path / 'file.txt').read_text() == 'old\n'


def test_untrusted_paths_and_data(tmp_path):
    run = writable_runner(tmp_path, None)
    items = [{'path': name, 'content': 'YQ=='} for name in
             ['../escape', '/absolute', '.env', 'a.local.toml', 'config.local.toml', 'a/../b']]
    items += [{'path': 'bad', 'content': '/w=='}, {'path': 'binary', 'content': 'AA=='}]
    assert all(c['status'] == 'rejected' for c in run.execution.changes.stage(tmp_path, items))
    assert not run.execution.changes.pending


def test_full_diff_for_approval(tmp_path):
    run = writable_runner(tmp_path, None)
    root = tmp_path / 'snapshot'
    root.mkdir()
    content = 'x' * 4000 + 'last line'
    item = {'path': 'new.txt', 'content': base64.b64encode(content.encode()).decode()}
    preview = run.execution.changes.stage(root, [item])[0]
    assert preview['diff_truncated']
    approval = run.execution.changes.inspect(preview['proposal_id'])
    assert not approval['diff_truncated'] and 'last line' in approval['diff']


def test_artifact_preserves_exit_code(tmp_path):
    run = runner(tmp_path, [], ask=lambda _: 'once')
    run.output_limit = 1500
    args = {'argv': ['python', '-c', 'print("x"*5000); exit(7)']}
    result = run.execute(ToolCall('test', 'run_command', json.dumps(args)))
    assert result.ok and result.data['artifact'] and result.data['exit_code'] == 7


def test_delete_approval_conflict_and_restore(tmp_path):
    from ajagent.tools.common.base import ToolError

    prompts = []
    run = writable_runner(tmp_path, lambda d: prompts.append(d) or 'once')
    root = tmp_path / 'snapshot'
    root.mkdir()
    target = tmp_path / 'note.md'
    target.write_bytes(b'old\r\n')
    target.chmod(0o755)
    (root / target.name).write_bytes(target.read_bytes())
    proposal = run.execution.changes.stage(root, [{'path': target.name, 'reason': 'deleted'}])[0]
    call = ToolCall('del', 'apply_sandbox_change', json.dumps({'proposal_id': proposal['proposal_id']}))
    result = run.execute(call)
    assert result.ok and prompts[0]['type'] == 'deleted' and '-old' in prompts[0]['diff']
    assert not target.exists() and not run.hooks.validate('ok', None)
    target.write_text('replacement')
    with pytest.raises(ToolError, match='occupies'):
        run.execution.history.restore(result.data['change_id'])
    target.unlink()
    run.execution.history.restore(result.data['change_id'])
    assert target.read_bytes() == b'old\r\n' and target.stat().st_mode & 0o111
