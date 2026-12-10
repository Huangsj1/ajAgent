"""Explicit session sandbox cleanup without loading model credentials."""
import argparse
from pathlib import Path

from ajagent.tools.common.base import ToolError
from ajagent.tools.common.persistence import identifier
from ajagent.tools.files.workspace import Workspace
from .docker import docker_cli
from .policy import SandboxPolicy
from .session import SessionContainer


def main():
    parser = argparse.ArgumentParser(description='Remove the specified session container and its /session volume.')
    parser.add_argument('action', choices=['purge'])
    parser.add_argument('session_id')
    parser.add_argument('--workspace', type=Path, default=Path.cwd())
    parser.add_argument('--yes', action='store_true', required=True, help='Permanently delete sandbox data')
    args = parser.parse_args()
    if not args.workspace.is_dir():
        parser.error('Workspace does not exist')
    try:
        workspace = Workspace(args.workspace, args.workspace / 'config.local.toml')
        session = SessionContainer(workspace, identifier(args.session_id), SandboxPolicy('docker'))
        session.purge(docker_cli())
        print(f'Removed sandbox resources for {args.session_id}. Session history retained.')
    except (ValueError, ToolError, OSError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
