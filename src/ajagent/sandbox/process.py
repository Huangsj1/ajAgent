"""Bounded output and process group cleanup shared by both backends."""
import os
import selectors
import signal
import subprocess
import time

from ajagent.tools.common.base import ToolError


def capture(argv, cwd, timeout, output_limit, options, separate, monitor=None):
    # No shell; descendants share a process group for cancellation and timeout.
    process = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE if separate else subprocess.STDOUT,
                               start_new_session=True)
    output = {'stdout': bytearray(), 'stderr': bytearray()}
    tails = {'stdout': bytearray(), 'stderr': bytearray()}
    capacity = output_limit // 2 if separate else output_limit
    truncated = False
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ, 'stdout')
    if separate:
        selector.register(process.stderr, selectors.EVENT_READ, 'stderr')
    deadline = time.monotonic() + timeout
    next_check = time.monotonic() + 0.5
    try:
        while selector.get_map():
            if time.monotonic() >= deadline:
                raise ToolError('timeout', 'Command timed out; process group terminated')
            if monitor and time.monotonic() >= next_check:
                monitor()
                next_check = time.monotonic() + 0.5
            for key, _ in selector.select(min(options.command_poll_seconds, max(0, deadline - time.monotonic()))):
                chunk = os.read(key.fileobj.fileno(), options.command_chunk_bytes)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                # Keep the start and the end: test failures are often at the end.
                head, tail = output[key.data], tails[key.data]
                room = max(0, capacity // 2 - len(head))
                head.extend(chunk[:room])
                tail.extend(chunk[room:])
                tail_limit = capacity - capacity // 2
                if len(tail) > tail_limit:
                    del tail[:len(tail) - tail_limit]
                    truncated = True
        process.wait(timeout=max(.001, deadline - time.monotonic()))
        decoded = {key: (value + tails[key]).decode('utf-8', errors='replace') for key, value in output.items()}
        streams = decoded if separate else {'output': decoded['stdout']}
        return {'exit_code': process.returncode, **streams, 'truncated': truncated,
                'output_layout': 'head_tail' if truncated else 'complete'}, []
    except subprocess.TimeoutExpired:
        raise ToolError('timeout', 'Command timed out; process group terminated') from None
    finally:
        # Also terminate descendants that closed their inherited output pipe.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        selector.close()
        process.stdout.close()
        if process.stderr:
            process.stderr.close()
