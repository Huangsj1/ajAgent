"""Run with AJAGENT_TEST_DOCKER=1 after building the V1 image."""
import os
import subprocess

import pytest

from ajagent.sandbox.docker import docker_cli
from ajagent.sandbox.policy import SandboxPolicy
from ajagent.tools.common.base import ToolError
from ajagent.tools.execution.runtime import Execution
from ajagent.tools.files.workspace import Workspace

pytestmark = pytest.mark.skipif(os.getenv('AJAGENT_TEST_DOCKER') != '1', reason='requires Docker V1 image')


@pytest.fixture
def execution(tmp_path):
    return Execution(Workspace(tmp_path, tmp_path / 'config', timeout=10), SandboxPolicy('docker'))


def test_script_isolation(execution, tmp_path, monkeypatch):
    monkeypatch.setenv('AJAGENT_FAKE_SECRET', 'private')
    (tmp_path / '.env').write_text('private')
    (tmp_path / 'config').write_text('private')
    (tmp_path / 'check.py').write_text("""
import os, sys
from pathlib import Path
assert os.getuid() == 10001
assert not os.getenv('AJAGENT_FAKE_SECRET')
assert not Path('.env').exists() and not Path('config').exists()
# Docker Desktop may expose inactive tunnel interfaces even with network=none.
import errno, socket
with socket.socket() as sock:
    sock.settimeout(1)
    assert sock.connect_ex(('192.0.2.1', 443)) == errno.ENETUNREACH
assert not Path(sys.argv[1]).exists()
assert Path('/sys/fs/cgroup/memory.max').read_text().strip() == str(512 * 1024**2)
assert Path('/sys/fs/cgroup/pids.max').read_text().strip() == '64'
assert Path('/sys/fs/cgroup/cpu.max').read_text().split()[0] != 'max'
Path('/tmp/transient').touch()
print('hello')
print('warning', file=sys.stderr)
Path('blocked').touch()
""")
    data, _ = execution.run_python('check.py', [str(tmp_path / 'check.py')])
    assert data['exit_code'] != 0 and data['stdout'] == 'hello\n', data
    assert 'warning' in data['stderr'] and 'Read-only' in data['stderr']
    assert not (tmp_path / 'blocked').exists()


def test_commands(execution, tmp_path):
    directory = tmp_path / '子目录'
    directory.mkdir()
    (directory / 'test_ok.py').write_text('def test_ok(): assert True')
    for argv in [['pytest', '-q'], ['rg', 'test_ok', '.']]:
        data, _ = execution.run_command(argv, directory.name)
        assert data['exit_code'] == 0 and data['sandbox']['mode'] == 'read-only', data
    data, _ = execution.run_command(['python', '-c', 'print("x"*30000); print("tail"); exit(7)'])
    assert data['exit_code'] == 7 and data['truncated'] and data['output'].endswith('tail\n')


def test_timeout_cleanup(execution):
    def containers():
        return set(subprocess.check_output([docker_cli(), 'ps', '-aq', '--filter', 'name=ajagent-v1-']).split())
    before = containers()
    execution.timeout = 1
    with pytest.raises(ToolError) as error:
        execution.run_command(['python', '-c', 'import time; time.sleep(20)'])
    assert error.value.code == 'timeout'
    assert not containers() - before


def test_task_verification_uses_sandbox(tmp_path, execution):
    from test_harness import runner
    from test_long_running import attach, objectives

    run = runner(tmp_path, [], ask=lambda _: 'once')
    run.execution = execution
    run.registry.update({tool.name: tool for tool in execution.specs()})
    store = attach(run)
    try:
        store.create('Test', objectives()[:1])
        store.start('1')
        execution.write_file('1.txt', '1')
        result, _ = store.verify('OK')
        assert result['status'] == 'passed'
        assert result['evidence'][0]['result']['sandbox']['backend'] == 'docker'
    finally:
        store.close()


def test_writable_copy_and_review(tmp_path):
    from test_sandbox_changes import writable_runner
    from test_long_running import attach, objectives
    from ajagent.core.types import ToolCall
    import json

    run = writable_runner(tmp_path, lambda _: 'once')
    run.execution.workspace.timeout = 15
    store = attach(run)
    try:
        store.create('Test', objectives()[:1])
        store.start('1')
        (tmp_path / 'demo.py').write_text("""
from pathlib import Path
assert Path('/input/demo.py').is_file()
Path('1.txt').write_text('1')
Path('demo.py').write_text('print(1)')
Path('nested').mkdir()
Path('nested/新.txt').write_text('中文')
Path('.env').write_text('private')
Path('binary').write_bytes(b'abc\\0')
Path('symlink').symlink_to('/etc/passwd')
Path('delete.me').unlink()
Path('mode').chmod(0o755)
""")
        for name in ['delete.me', 'mode']:
            (tmp_path / name).write_text('safe')
        data, _ = run.execution.run_python('demo.py')
        assert data['exit_code'] == 0, data
        changes = {item['path']: item for item in data['changes']}
        assert not (tmp_path / '1.txt').exists()
        assert (tmp_path / 'delete.me').read_text() == 'safe'
        assert changes['delete.me']['type'] == 'deleted'
        deleted, _ = run.execution.changes.apply(changes['delete.me']['proposal_id'])
        assert not (tmp_path / 'delete.me').exists()
        run.execution.history.restore(deleted['change_id'])
        assert (tmp_path / 'delete.me').read_text() == 'safe'
        for name in ['.env', 'binary', 'symlink', 'mode']:
            assert changes[name]['status'] == 'rejected', changes
        assert changes['demo.py']['type'] == 'modified'
        assert changes['nested/新.txt']['type'] == 'created'
        args = {'proposal_id': changes['1.txt']['proposal_id']}
        result = run.execute(ToolCall('test', 'apply_sandbox_change', json.dumps(args)))
        assert result.ok
        assert store.verify('OK')[0]['status'] == 'passed'
        run.execution.history.restore(result.data['change_id'])
        assert not (tmp_path / '1.txt').exists()
    finally:
        store.close()


def test_writable_failure_and_timeout(tmp_path):
    execution = Execution(Workspace(tmp_path, tmp_path / 'config', timeout=10),
                          SandboxPolicy('docker', 'workspace-write'))
    (tmp_path / 'sub').mkdir()
    data, _ = execution.run_command(['python', '-c', 'open("unexpected","w"); exit(7)'], 'sub')
    assert data['exit_code'] == 7 and data['changes'] == []
    execution.timeout = 1
    with pytest.raises(ToolError) as error:
        execution.run_command(['python', '-c', 'import time; time.sleep(20)'])
    assert error.value.code == 'timeout'
    assert not execution.changes.pending and not (tmp_path / 'sub/unexpected').exists()
