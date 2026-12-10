"""Real Docker lifecycle tests. Never touch containers outside a test workspace."""
import os
import subprocess
import time

import pytest

from ajagent.sandbox.docker import docker_cli
from ajagent.sandbox.policy import SandboxPolicy
from ajagent.tools.common.base import ToolError
from ajagent.tools.execution.runtime import Execution
from ajagent.tools.files.workspace import Workspace


@pytest.fixture
def session_factory(tmp_path):
    if os.getenv('AJAGENT_TEST_DOCKER') != '1':
        pytest.skip('requires Docker')
    created = []

    def make(key='session_a', mode='workspace-write', idle=60):
        policy = SandboxPolicy('docker', mode, lifecycle='session', idle_seconds=idle)
        execution = Execution(Workspace(tmp_path, tmp_path / 'cfg', 15), policy, key)
        created.append(execution)
        return execution

    yield make
    for execution in created:
        execution.close()
    for execution in created:
        execution.executor.session.purge(docker_cli())


def command(execution, code):
    data, _ = execution.run_command(['python', '-c', code])
    assert data['exit_code'] == 0, data
    return data


def state(name):
    return subprocess.check_output([docker_cli(), 'inspect', '-f', '{{.State.Status}}', name], text=True).strip()


def test_reuse_resume_and_isolation(session_factory, tmp_path):
    a = session_factory()
    assert a.executor.session.container is None
    (tmp_path / 'a').write_text('host')
    first = command(a, 'open("/session/data","w").write("persist"); open("a","w").write("unapproved")')
    a.changes.discard(first['changes'][0]['proposal_id'])
    second = command(a, 'print(open("a").read(),open("/session/data").read())')
    assert second['output'].strip() == 'host persist'
    assert first['sandbox']['container'] == second['sandbox']['container']
    b = session_factory('session_b')
    other = command(b, 'import os; assert not os.path.exists("/session/data")')
    assert other['sandbox']['container'] != first['sandbox']['container']
    resumed = session_factory()
    with pytest.raises(ToolError) as error:
        command(resumed, 'pass')
    assert error.value.code == 'sandbox_busy'
    a.close()
    assert state(a.executor.session.name) == 'exited'
    (tmp_path / 'a').write_text('edited')
    result = command(resumed, 'print(open("a").read(),open("/session/data").read())')
    assert result['output'].strip() == 'edited persist'
    assert result['sandbox']['container'] == first['sandbox']['container']


def test_idle_timeout_recovery_and_policy_change(session_factory):
    a = session_factory(idle=1)
    first = command(a, 'open("/session/data","w").write("saved")')
    name = a.executor.session.name
    until = time.monotonic() + 8
    while state(name) != 'exited' and time.monotonic() < until:
        time.sleep(.2)
    assert state(name) == 'exited'
    assert command(a, 'pass')['sandbox']['container'] == first['sandbox']['container']
    a.timeout = 1
    with pytest.raises(ToolError) as error:
        command(a, 'import time; time.sleep(20)')
    assert error.value.code == 'timeout' and state(name) == 'exited'
    a.close()
    b = session_factory(mode='read-only')
    result = command(b, 'print(open("/session/data").read())')
    assert result['output'].strip() == 'saved'
    assert result['sandbox']['container'] != first['sandbox']['container']
    assert command(b, 'print(42)')['output'].strip() == '42'
    b.executor.session.purge(docker_cli())
    assert subprocess.run([docker_cli(), 'volume', 'inspect', b.executor.session.volume],
                          capture_output=True).returncode != 0


def test_recover_after_crash_or_container_loss(session_factory):
    a = session_factory()
    first = command(a, 'open("/session/value","w").write("persisted")')
    a.close()
    name = a.executor.session.name
    # Simulate a previous process exiting without closing the running container.
    subprocess.run([docker_cli(), 'start', name], check=True, capture_output=True)
    subprocess.run([docker_cli(), 'exec', name, 'touch', '/tmp/stale'], check=True)
    resumed = session_factory()
    result = command(resumed, 'import os; assert not os.path.exists("/tmp/stale")')
    assert result['sandbox']['container'] == first['sandbox']['container']
    subprocess.run([docker_cli(), 'rm', '-f', name], check=True, capture_output=True)
    rebuilt = command(resumed, 'print(open("/session/value").read())')
    assert rebuilt['output'].strip() == 'persisted'
    assert rebuilt['sandbox']['container'] != first['sandbox']['container']
