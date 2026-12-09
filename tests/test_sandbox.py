"""Sandbox policy, staging and fail-closed behavior without a Docker daemon."""
import os
import time

import pytest

from ajagent.options import Options
from ajagent.sandbox.policy import SandboxPolicy
from ajagent.sandbox.workspace import snapshot
from ajagent.tools.common.base import ToolError
from ajagent.tools.execution.runtime import Execution
from ajagent.tools.files.workspace import Workspace


@pytest.mark.parametrize('bad', [{'backend': 'auto'}, {'network': True}, {'cpus': 0},
                                 {'memory_mb': False}, {'pids_limit': -1}])
def test_invalid_policy(bad):
    with pytest.raises(ValueError):
        Options.from_config({'sandbox': bad})


def test_snapshot_filters_and_bounds(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    ws = Workspace(root, root / 'settings.toml')
    for name in ['settings.toml', '.env', 'a.local.toml', 'secret', 'ok']:
        (root / name).write_text('data')
    (root / 'link').symlink_to(root / 'ok')
    (root / 'alias').hardlink_to(root / 'secret')
    (root / '.git').mkdir()
    (root / 'empty').mkdir()
    os.mkfifo(root / 'pipe')
    deadline = time.monotonic() + 5
    snapshot(ws, tmp_path / 'copy', SandboxPolicy(), deadline)
    assert sorted(p.name for p in (tmp_path / 'copy').iterdir()) == ['empty', 'ok']
    for key in ['snapshot_entries', 'snapshot_bytes']:
        with pytest.raises(ToolError, match='limit'):
            snapshot(ws, tmp_path / key, SandboxPolicy(**{key: 1}), deadline)


def test_no_local_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr('ajagent.sandbox.docker.shutil.which', lambda _: None)
    execution = Execution(Workspace(tmp_path, tmp_path / 'config'), SandboxPolicy('docker'))
    with pytest.raises(ToolError) as error:
        execution.run_command(['python', '-c', 'open("unexpected", "w")'])
    assert error.value.code == 'sandbox_unavailable'
    assert not (tmp_path / 'unexpected').exists()
    with pytest.raises(ToolError, match='not allowed'):
        execution.run_command(['bash'])
