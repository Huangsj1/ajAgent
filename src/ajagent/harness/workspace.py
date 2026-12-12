"""Harness boundaries for working-copy review and durable task checks."""
from dataclasses import replace
from uuid import uuid4

from ajagent.core.types import ToolCall
from ajagent.tools.common.base import ToolError


def prepare_commit(runner, tool, args):
    manager = runner.execution.commit
    review = manager.review(**args)
    accepted = {item['path'] for item in review['changes']}

    def apply(**_):
        return manager.apply(review, accepted, runner)

    # Bind approval to these exact bytes, never to a future batch with the same paths.
    return replace(tool, handler=apply), review, accepted


def commit_boundary(runner, reason):
    manager = runner.execution.commit
    if not manager or runner.parent is not None:
        return
    if manager.refused:
        raise ToolError('permission_denied', 'Some workspace changes were declined. Review the committed files.')
    if not manager.select():
        return
    runner.budget.check()
    call = ToolCall('review-' + uuid4().hex, 'commit_changes', '{}')
    result = runner.execute(call)
    runner.session.append({'event': 'workspace_review', 'reason': reason, 'result': runner.clean(vars(result))})
    runner.session.flush()
    if reason == 'before_finish':
        # This synthetic call has no outer model tool batch to close it.
        runner.batch_finished()
    if not result.ok:
        raise ToolError(result.error['code'], result.error['message'])
    if manager.refused or manager.select():
        raise ToolError('workspace_incomplete', 'Not all workspace changes were committed. Check accepted files.')


def finish_workspace(runner, status):
    manager = runner.execution.commit
    if not manager or runner.parent is not None:
        return
    try:
        # Never authorize writes in a failure path. Keep a redacted review for recovery.
        if manager.view.base is not None and status not in {'completed', 'cancelled'}:
            try:
                review = manager.review()
                if review['changes']:
                    path = runner.events.artifact(review)
                    runner.events.emit('workspace_uncommitted', runner.step, artifact=str(path))
            except (ToolError, ValueError, OSError) as exc:
                runner.events.emit('workspace_uncommitted', runner.step, error=str(exc))
    finally:
        runner.execution.close()
