"""The SDK's request handler, with a cancel that always reaches the run.

The SDK asks the executor to cancel only when this process is itself following the task. After an API restart it is
not: the SDK then only writes CANCELED on the task, while the Temporal workflow, and the change it may be applying,
carries on. So the workflow is stopped here, for every cancel, before the SDK closes the task.
"""

from a2a.server.agent_execution import RequestContext
from a2a.server.request_handlers import DefaultRequestHandler

from common.a2a_server.executor import AriAgentExecutor
from common.a2a_server.task_store import TERMINAL_STATES


class AriRequestHandler(DefaultRequestHandler):
    def __init__(self, *, agent_executor: AriAgentExecutor, **kwargs) -> None:
        super().__init__(agent_executor=agent_executor, **kwargs)
        self._ari_executor = agent_executor

    async def on_cancel_task(self, params, context):
        task = await self.task_store.get(params.id, context)
        # An unknown task and one that has ended are the SDK's to refuse.
        if task is not None and task.status.state not in TERMINAL_STATES:
            # The lock is kept until the task is closed: a run being started is started first and then stopped, and one
            # that was about to start no longer does, because closing the task cancels the request that would start it.
            async with self._ari_executor.run_lock(params.id):
                # Raises when the workflow could not be told: the caller gets an error and can cancel again, rather than
                # a CANCELED task whose run goes on.
                run = RequestContext(call_context=context, request=params, task_id=params.id)
                if not await self._ari_executor.stop_run(run):
                    # The run has finished, so what it did is done: its result goes on the task first. The SDK then refuses
                    # to cancel an ended task, and closes one that is paused on a proposal. Whoever puts it there does not
                    # need the lock held here.
                    await self._ari_executor.publishing.finished(params.id)
                return await super().on_cancel_task(params, context)
        return await super().on_cancel_task(params, context)
