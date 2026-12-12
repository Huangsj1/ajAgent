"""Run isolation, final review and task boundaries with a scripted model."""
import json
import os
from pathlib import Path

import pytest

from ajagent.core.types import ToolCall
from ajagent.harness.budget import Budget
from ajagent.harness.hooks import Hooks
from ajagent.sandbox.docker import docker_cli
from ajagent.sandbox.policy import SandboxPolicy
from ajagent.tools.common.base import ToolError
from ajagent.tools.execution.runtime import Execution
from ajagent.tools.files.workspace import Workspace
from test_harness import call, events, final, runner
from test_long_running import attach, objectives


@pytest.fixture
def factory(tmp_path):
    executions = []

    def make(turns=(), ask=lambda _: 'once', **kwargs):
        run = runner(tmp_path, list(turns), ask=ask, **kwargs)
        policy = SandboxPolicy('docker', 'workspace-write', lifecycle='session', workspace_scope='run')
        execution = Execution(Workspace(tmp_path, tmp_path / 'config.local.toml', 15), policy, run.session.id)
        executions.append(execution)
        run.execution = execution
        run.hooks = Hooks(execution.workspace)
        run.registry.update({tool.name: tool for tool in [*execution.workspace.specs(), *execution.specs()]})
        return run

    yield make
    for execution in executions:
        session = execution.executor.session
        execution.close()
        if hasattr(session, 'cli'):
            session.purge(docker_cli())


def tool(run, name, **args):
    return run.execute(ToolCall(name, name, json.dumps(args)))


def write(name='a', content='new'):
    return call('write_file', {'path': name, 'content': content}, name)


def test_lazy_one_snapshot_and_staged_view(factory, tmp_path, monkeypatch):
    from ajagent.workspace import manager
    copies = []
    original = manager.snapshot

    def track(*args):
        copies.append(1)
        return original(*args)

    monkeypatch.setattr(manager, 'snapshot', track)
    run = factory()
    assert not copies
    assert tool(run, 'write_file', path='a', content='1').data['status'] == 'staged'
    assert tool(run, 'read_file', path='a').data['lines'][0]['text'] == '1'
    assert tool(run, 'search_files', query='1').data['matches']
    assert not (tmp_path / 'a').exists() and not run.hooks.changed
    assert tool(run, 'workspace_status').data['changes'] == [{'path': 'a', 'type': 'created'}]
    assert '+1' in tool(run, 'workspace_diff').data['changes'][0]['diff']
    assert tool(run, 'discard_changes').ok
    assert not run.execution.workspace.resolve('a').exists()
    assert copies == [1]


def test_batch_commit_and_restore(factory, tmp_path):
    prompts = []
    run = factory([write(), write('b'), final()], ask=lambda d: prompts.append(d) or 'once')
    result = run.run('write')
    assert result.status == 'completed', result
    assert len(prompts) == 1 and prompts[0]['tool'] == 'commit_changes'
    assert len(prompts[0]['changes']) == 2 and run.hooks.changed == {'a', 'b'}
    assert (tmp_path / 'a').read_text() == 'new'
    assert not list(run.execution.workspace.root.iterdir())
    row = next(e for e in events(run) if e['event'] == 'workspace_committed')
    assert tool(run, 'restore_file', change_id=row['change_id']).ok
    assert not (tmp_path / row['path']).exists()


@pytest.mark.parametrize('reply,expected', [('deny', 'permission_denied'), (None, 'permission_required'),
                                             (['a'], 'workspace_incomplete')])
def test_review_declined_or_partial(factory, tmp_path, reply, expected):
    run = factory([write(), write('b'), final()], ask=(lambda _: reply) if reply is not None else None)
    result = run.run('write')
    assert result.status == expected, result
    assert (tmp_path / 'a').exists() == (reply == ['a'])
    assert not (tmp_path / 'b').exists()


def test_conflict_after_prompt_is_checked_before_first_write(factory, tmp_path):
    def approve(_):
        (tmp_path / 'b').write_text('human')
        return 'once'
    run = factory([write(), write('b'), final()], ask=approve)
    result = run.run('write')
    assert result.status == 'workspace_conflict', result
    assert not (tmp_path / 'a').exists() and (tmp_path / 'b').read_text() == 'human'


def test_deny_overrides_and_budget_recovery(factory, tmp_path):
    run = factory(denied=['write_file'])
    assert tool(run, 'write_file', path='a', content='a').error['code'] == 'permission_denied'
    run = factory([write(), final()], budget=Budget(max_tool_calls=1))
    result = run.run('write')
    assert result.status == 'budget_limit', result
    assert not (tmp_path / 'a').exists()
    row = next(e for e in events(run) if e['event'] == 'workspace_uncommitted')
    assert json.loads(Path(row['artifact']).read_text())['changes'][0]['path'] == 'a'


def test_task_checkpoint_and_denial(factory, tmp_path):
    run = factory(ask=lambda _: 'deny')
    store = attach(run)
    try:
        store.create('test', objectives()[:1])
        store.start('1')
        run.execution.write_file('1.txt', '1')
        with pytest.raises(ToolError, match='denied'):
            store.verify('cannot pass')
        assert store.data['tasks'][0]['status'] == 'running'
        assert store.directory.is_relative_to(tmp_path / '.ajagent/tasks')
        assert not (tmp_path / '1.txt').exists()
    finally:
        store.close()


def test_unsafe_files_and_cancel(factory, tmp_path):
    run = factory()
    work = run.execution.workspace
    work.prepare()
    (work.root / 'unsafe').symlink_to(tmp_path)
    with pytest.raises(ToolError):
        work.check_limits()
    assert not tool(run, 'read_file', path='unsafe/secret').ok
    assert not tool(run, 'commit_changes').ok

    def cancel(_):
        raise KeyboardInterrupt
    run = factory([write(), final()], ask=cancel)
    assert run.run('cancel').status == 'cancelled'
    assert not (tmp_path / 'a').exists()
    assert not list(run.execution.workspace.root.iterdir())


docker = pytest.mark.skipif(os.getenv('AJAGENT_TEST_DOCKER') != '1', reason='requires Docker')


@docker
def test_shared_docker_commands_and_task(factory, tmp_path, monkeypatch):
    from ajagent.workspace import manager
    original = manager.snapshot
    copies = []

    def snapshot(*args):
        copies.append(1)
        return original(*args)

    monkeypatch.setattr(manager, 'snapshot', snapshot)
    run = factory()
    store = attach(run)
    try:
        store.create('test', objectives()[:1])
        store.start('1')
        run.execution.write_file('run.py', 'open("1.txt","w").write("1")')
        first = tool(run, 'run_python', path='run.py')
        assert first.ok and first.data['exit_code'] == 0, first
        assert tool(run, 'read_file', path='1.txt').data['lines'][0]['text'] == '1'
        assert not (tmp_path / '1.txt').exists()
        second = tool(run, 'run_command', argv=['python', '-c', 'print(open("1.txt").read())'])
        assert second.data['output'].strip() == '1'
        assert first.data['sandbox']['container'] == second.data['sandbox']['container']
        assert store.verify('done')[0]['status'] == 'passed'
        assert (tmp_path / '1.txt').read_text() == '1'
        run.execution.write_file('other', 'checkpoint')
        store.checkpoint('done', 'next')
        assert (tmp_path / 'other').exists() and copies == [1]
    finally:
        store.close()


@docker
def test_failed_command_repair_and_delete(factory, tmp_path):
    (tmp_path / 'old').write_text('old')
    run = factory()
    failure = tool(run, 'run_command', argv=['python', '-c', 'import os;os.unlink("old");exit(7)'])
    assert failure.data['exit_code'] == 7
    assert (tmp_path / 'old').exists()
    assert tool(run, 'workspace_status').data['changes'][0]['type'] == 'deleted'
    apply = tool(run, 'commit_changes')
    assert apply.ok and not (tmp_path / 'old').exists()
    assert tool(run, 'restore_file', change_id=apply.data['applied'][0]['change_id']).ok
    assert tool(run, 'read_file', path='old').ok


@docker
def test_validate_staged_command_output(factory, tmp_path):
    run = factory([call('run_command', {'argv': ['python', '-c', 'open("value","w").write("xyz")']}), final()])
    run.hooks.validation_command = ['python', '-c', 'assert open("value").read()=="xyz"']
    result = run.run('generate')
    assert result.status == 'completed', result
    assert (tmp_path / 'value').read_text() == 'xyz'
    assert len([e for e in events(run) if e['event'] == 'tool_finished' and e['tool'] == 'run_command']) == 2


def test_local_search_and_delegated_patch_share_run(factory, tmp_path):
    import httpx
    from ajagent.config import Settings
    from ajagent.tools.runtime.loader import ToolManager
    from ajagent.tools.delegation.proposals import Proposals, digest
    from test_delegation import contract

    run = factory()
    settings = Settings('deepseek', 'fake', 'fake', 'https://example.test', tmp_path, tmp_path / 'cfg')
    config = {'tools': {'enabled': ['files', 'execution', 'retrieval', 'delegation']},
              'rag': {'sources': ['local'], 'rerank': False}}
    with httpx.Client() as client, ToolManager(settings, config, run, client):
        run.execution.write_file('new.py', 'def staged_marker(): pass')
        result = tool(run, 'retrieve', query='staged_marker', mode='symbol')
        assert result.ok and result.data['hits'][0]['uri'] == str(tmp_path / 'new.py'), result
        proposals = Proposals(run, contract('edit'))
        data, _ = proposals.propose('new.py', digest(b'def staged_marker(): pass'), 'print(1)', 'demo')
        assert tool(run, 'apply_proposal', artifact=data['artifact'], review='OK').data['status'] == 'staged'
        assert not (tmp_path / 'new.py').exists()
        assert tool(run, 'read_file', path='new.py').data['lines'][0]['text'] == 'print(1)'


@docker
def test_timeout_and_resume_keep_only_approved_project_files(factory, tmp_path):
    run = factory()
    execution = run.execution
    execution.write_file('scratch', 'uncommitted')
    first = execution.run_command(['python', '-c', 'open("/session/keep","w").write("ok")'])[0]
    execution.timeout = 1
    with pytest.raises(ToolError) as error:
        execution.run_command(['python', '-c', 'import time; time.sleep(20)'])
    assert error.value.code == 'timeout'
    execution.close()
    execution.timeout = 15
    next_run = execution.run_command(['python', '-c', 'import os; assert not os.path.exists("scratch");print(open("/session/keep").read())'])[0]
    assert first['sandbox']['container'] == next_run['sandbox']['container']
    assert next_run['output'].strip() == 'ok'


def test_config_rejects_incompatible_modes():
    from ajagent.options import Options
    for sandbox in ({'workspace_scope': 'bad'}, {'workspace_scope': 'run'},
                    {'workspace_scope': 'run', 'backend': 'docker', 'lifecycle': 'session'}):
        with pytest.raises(ValueError):
            Options.from_config({'sandbox': sandbox})


@docker
def test_plan_end_to_end_and_staged_check_outputs(factory, tmp_path):
    plan = objectives()[:1]
    plan[0]['checks'] = [['python', '-c', 'open("1.txt","w").write("1")']]
    run = factory([call('plan_tasks', {'goal': 'produce', 'tasks': plan}, 'plan'),
                   call('start_task', {'task_id': '1'}, 'start'),
                   call('verify_task', {'summary': 'created'}, 'verify'), final('verified')])
    store = attach(run)
    try:
        assert run.run('create').status == 'completed'
        assert (tmp_path / '1.txt').read_text() == '1'
        assert store.data['tasks'][0]['status'] == 'passed'
        assert store.hashes(store.data['tasks'][0]) == store.data['tasks'][0]['hashes']
    finally:
        store.close()
