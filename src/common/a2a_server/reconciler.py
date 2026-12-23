import asyncio
import os

import structlog
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskManager, TaskStore, TaskUpdater
from a2a.types import Part, Task
from temporalio.client import WorkflowFailureError

from common.a2a_server.confirmations import NOT_STARTED, confirmation_never_started
from common.a2a_server.executor import _publish_result
from common.a2a_server.publishing import Publishing
from common.a2a_server.task_store import UNFINISHED_STATES, FileTaskStore
from common.orchestration.temporal_client import get_temporal_client

logger = structlog.get_logger()

_CONCURRENCY = int(os.getenv("TASK_RECONCILE_CONCURRENCY", "4"))


class _CollectingQueue(EventQueue):
    def __init__(self) -> None:
        self.events: list = []

    async def enqueue_event(self, event) -> None:
        self.events.append(event)


async def _persist(
    store: TaskStore, context: ServerCallContext, task: Task, result: dict | None, publishing: Publishing
) -> None:
    """Publishes `result` on the task, or with None fails the task with the fixed NOT_STARTED text."""
    async with publishing.turn(result or {}):
        queue = _CollectingQueue()
        updater = TaskUpdater(queue, task.id, task.context_id)
        if result is None:
            await updater.failed(message=updater.new_agent_message([Part(text=NOT_STARTED)]))
        else:
            await _publish_result(updater, result)
        manager = TaskManager(store, context, task.id, task.context_id, None)
        for event in queue.events:
            await manager.process(event)


async def _reconcile_one(store: TaskStore, context: ServerCallContext, task: Task, client, publishing: Publishing) -> bool:
    """Publishes the result of the task's run once it has one. Returns whether it did: not on a task that ended
    while this waited, e.g. one its caller cancelled."""
    handle = client.get_workflow_handle(task.id)
    try:
        result = await handle.result()
        result.pop("data", None)  # every step's result once more; nothing of it is published
    except WorkflowFailureError as exc:
        # The run ended without a result (terminated, say), so none will ever come. The executor says the same.
        result = {"status": "failed", "message": f"Internal error: {exc}"}
    # Read again: the wait can take as long as the run.
    task = await store.get(task.id, context)
    if task is None or task.status.state not in UNFINISHED_STATES:
        return False
    if confirmation_never_started(task, result):
        # The API stopped after recording the confirmation as used and before starting its run: the latest run
        # is still the proposal, so publishing it again would offer a proposal that can no longer be confirmed.
        logger.warning("task_reconciled_confirmation_not_started", task_id=task.id)
        await _persist(store, context, task, None, publishing)
    else:
        await _persist(store, context, task, result, publishing)
    return True


async def reconcile_unfinished_tasks(store: TaskStore, publishing: Publishing | None = None) -> None:
    """Publishes the results of the runs a former process followed. `publishing` is the executor's: large results take
    turns, and a cancel waits for the result of a finished run, whoever publishes it."""
    publishing = publishing or Publishing()
    if not isinstance(store, FileTaskStore):
        return

    try:
        pending = store.unfinished()
    except Exception as exc:
        logger.warning("task_reconcile_scan_failed", error=str(exc))
        return

    if not pending:
        return

    logger.info("task_reconcile_start", count=len(pending), task_ids=[t.id for _, t in pending])

    try:
        client = await get_temporal_client()
    except Exception as exc:
        logger.warning("task_reconcile_no_client", error=str(exc))
        return

    semaphore = asyncio.Semaphore(_CONCURRENCY)

    async def run(context: ServerCallContext, task: Task) -> None:
        async with semaphore:
            try:
                with publishing.following(task.id):
                    published = await _reconcile_one(store, context, task, client, publishing)
                logger.info("task_reconciled" if published else "task_already_ended", task_id=task.id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("task_reconcile_failed", task_id=task.id, error=str(exc))

    await asyncio.gather(*(run(context, task) for context, task in pending))
