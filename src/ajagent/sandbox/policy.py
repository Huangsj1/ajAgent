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
    lifecycle: str = 'command'
    idle_seconds: int = 900
    workspace_scope: str = 'command'

    def __post_init__(self):
        if self.workspace_scope not in ('command', 'run'):
            raise ValueError('workspace_scope must be command or run')
        if self.workspace_scope == 'run' and (self.lifecycle != 'session' or self.mode != 'workspace-write'):
            raise ValueError('Run workspaces require session lifecycle and workspace-write mode')
        if self.lifecycle not in ('command', 'session') or (self.lifecycle == 'session' and self.backend != 'docker'):
            raise ValueError('Session lifecycle requires Docker; choose command or session')
        if self.mode not in ('read-only', 'workspace-write'):
            raise ValueError('Unsupported sandbox.mode')
        if self.mode == 'workspace-write' and self.backend != 'docker':
            raise ValueError('workspace-write requires Docker')
        if self.backend not in ('local', 'docker'):
            raise ValueError('sandbox.backend must be local or docker')
