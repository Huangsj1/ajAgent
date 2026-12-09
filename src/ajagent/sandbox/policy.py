from dataclasses import dataclass


@dataclass(frozen=True)
class SandboxPolicy:
    # Old configurations retain their original execution environment.
    backend: str = 'local'
    mode: str = 'read-only'
    memory_mb: int = 512
    cpus: float = 1.0
    pids_limit: int = 64
    snapshot_bytes: int = 64 * 1024 * 1024
    snapshot_entries: int = 5000

    def __post_init__(self):
        if self.mode not in ('read-only', 'workspace-write'):
            raise ValueError('Unsupported sandbox.mode')
        if self.mode == 'workspace-write' and self.backend != 'docker':
            raise ValueError('workspace-write requires Docker')
        if self.backend not in ('local', 'docker'):
            raise ValueError('sandbox.backend must be local or docker')
