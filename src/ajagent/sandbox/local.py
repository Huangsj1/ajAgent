"""Host execution for explicitly trusted workspaces and legacy configs."""
import shutil
import sys

from ajagent.options import DEFAULTS, RUNTIME
from ajagent.tools.common.base import ToolError
from .process import capture


def command(argv, cwd, timeout=RUNTIME.tool_timeout, output_limit=None, options=DEFAULTS.tools, *, separate=False, python_script=False):
    output_limit = options.command_output_bytes if output_limit is None else output_limit
    if not argv or (argv[0] not in options.allowed_commands and not (python_script and argv[0] == sys.executable)):
        raise ToolError('forbidden', 'Allowed executables: ' + ', '.join(options.allowed_commands))
    if shutil.which(argv[0]) is None:
        raise ToolError('executable_not_found', f'Executable {argv[0]} is not on PATH; use another available tool or install it.')
    return capture(argv, cwd, timeout, output_limit, options, separate)


class LocalExecutor:
    def __init__(self, workspace):
        self.workspace = workspace

    def execute(self, argv, cwd, timeout, *, script=None):
        if script is not None:
            argv = [sys.executable, '-B', str(script), *argv]
        return command(argv, cwd, timeout, options=self.workspace.options,
                       separate=script is not None, python_script=script is not None)
