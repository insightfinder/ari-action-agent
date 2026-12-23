import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from a2a.server.tasks import InMemoryTaskStore  # noqa: E402
from a2a.types import Artifact, ListTasksRequest, Message, Task, TaskState  # noqa: E402

from common.a2a_server import task_store as task_store_module  # noqa: E402
from common.a2a_server.task_store import FileTaskStore, build_task_store  # noqa: E402


class _User:
    def __init__(self, name):
        self.user_name = name
        self.is_authenticated = True


class _Ctx:
    def __init__(self, user="anonymous"):
        self.user = _User(user)
        self.state = {}


def _task(task_id: str) -> Task:
    task = Task()
    task.id = task_id
    task.context_id = "ctx-" + task_id
    return task


@pytest.mark.asyncio
async def test_a_saved_task_survives_a_new_store_over_the_same_directory(tmp_path):
    ctx = _Ctx()
    first = FileTaskStore(str(tmp_path))
    await first.save(_task("t-1"), ctx)

    second = FileTaskStore(str(tmp_path))
    restored = await second.get("t-1", ctx)

    assert restored is not None
    assert restored.id == "t-1"
    assert restored.context_id == "ctx-t-1"


@pytest.mark.asyncio
async def test_an_unknown_task_is_still_none(tmp_path):
    store = FileTaskStore(str(tmp_path))
    assert await store.get("never-saved", _Ctx()) is None


@pytest.mark.asyncio
async def test_delete_removes_it_from_disk_too(tmp_path):
    ctx = _Ctx()
    store = FileTaskStore(str(tmp_path))
    await store.save(_task("t-2"), ctx)
    await store.delete("t-2", ctx)

    assert await FileTaskStore(str(tmp_path)).get("t-2", ctx) is None


@pytest.mark.asyncio
async def test_a_write_failure_does_not_fail_the_request(tmp_path, monkeypatch):
    ctx = _Ctx()
    store = FileTaskStore(str(tmp_path))

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(store, "_write", boom)
    await store.save(_task("t-3"), ctx)

    assert (await store.get("t-3", ctx)).id == "t-3"


@pytest.mark.asyncio
async def test_a_corrupt_file_is_ignored_rather_than_raising(tmp_path):
    ctx = _Ctx()
    store = FileTaskStore(str(tmp_path))
    await store.save(_task("t-4"), ctx)

    for path in tmp_path.rglob("*.pb"):
        path.write_bytes(b"not a protobuf at all")

    assert await FileTaskStore(str(tmp_path)).get("t-4", ctx) is None


def _finished(task_id: str, second: int, state=TaskState.TASK_STATE_COMPLETED) -> Task:
    task = _task(task_id)
    task.status.state = state
    task.status.timestamp.FromSeconds(second)
    task.artifacts.append(Artifact(artifact_id="a", name="resources"))
    task.history.append(Message(message_id="m"))
    return task


def _disk_full(*args, **kwargs):
    raise OSError(28, "No space left on device")


def _held_in_memory(store) -> int:
    """Tasks reachable from the store itself, wherever it might keep them."""
    import gc

    seen, queue, found = set(), [store.__dict__], 0
    while queue:
        item = queue.pop()
        if id(item) in seen or isinstance(item, type):
            continue
        seen.add(id(item))
        found += isinstance(item, Task)
        queue.extend(r for r in gc.get_referents(item) if not callable(r) and type(r).__name__ != "module")
    return found


@pytest.mark.asyncio
async def test_tasks_leave_memory_once_they_are_on_disk_and_listing_does_not_bring_them_back(tmp_path):
    ctx = _Ctx()
    store = FileTaskStore(str(tmp_path))
    for i in range(30):
        await store.save(_finished(f"t-{i}", i), ctx)
    assert _held_in_memory(store) == 0

    page = await store.list(ListTasksRequest(), ctx)

    assert page.total_size == 30 and _held_in_memory(store) == 0
    assert (await store.get("t-7", ctx)).artifacts[0].name == "resources"


@pytest.mark.asyncio
async def test_listing_filters_orders_and_pages_and_returns_whole_tasks(tmp_path):
    ctx = _Ctx()
    store = FileTaskStore(str(tmp_path))
    for i in range(5):
        await store.save(_finished(f"t-{i}", i), ctx)
    await store.save(_finished("failed", 9, TaskState.TASK_STATE_FAILED), ctx)
    await store.save(_finished("somebody else's", 9), _Ctx("bob"))

    first = await store.list(ListTasksRequest(status=TaskState.TASK_STATE_COMPLETED, page_size=2), ctx)
    second = await store.list(ListTasksRequest(status=TaskState.TASK_STATE_COMPLETED, page_size=2, page_token=first.next_page_token), ctx)

    assert [t.id for t in first.tasks] == ["t-4", "t-3"] and [t.id for t in second.tasks] == ["t-2", "t-1"]
    assert first.total_size == 5
    assert all(len(t.artifacts) == 1 and len(t.history) == 1 for t in first.tasks)
    assert (await store.list(ListTasksRequest(context_id="ctx-failed"), ctx)).tasks[0].id == "failed"


@pytest.mark.asyncio
async def test_a_task_that_could_not_be_written_is_kept_until_it_can_be(tmp_path, monkeypatch):
    ctx = _Ctx()
    store = FileTaskStore(str(tmp_path))
    await store.save(_finished("t-1", 1, TaskState.TASK_STATE_WORKING), ctx)
    assert store.on_disk("t-1", ctx)

    with monkeypatch.context() as full:
        full.setattr(store, "_write", _disk_full)
        await store.save(_finished("t-1", 2), ctx)

    # The process answers with the latest state and knows that the next process would not.
    assert (await store.get("t-1", ctx)).status.state == TaskState.TASK_STATE_COMPLETED and not store.on_disk("t-1", ctx)
    assert (await store.list(ListTasksRequest(), ctx)).tasks[0].status.state == TaskState.TASK_STATE_COMPLETED
    assert (await FileTaskStore(str(tmp_path)).get("t-1", ctx)).status.state == TaskState.TASK_STATE_WORKING

    await store.save(_finished("t-1", 3), ctx)

    assert store.on_disk("t-1", ctx) and _held_in_memory(store) == 0
    assert not store.on_disk("never-saved", ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", ["CANCELED", "COMPLETED", "FAILED", "REJECTED"])
async def test_a_task_that_has_ended_keeps_its_state_whoever_writes_next(tmp_path, ended):
    ctx = _Ctx()
    state = TaskState.Value(f"TASK_STATE_{ended}")
    store = FileTaskStore(str(tmp_path))
    await store.save(_finished("t-1", 1, TaskState.TASK_STATE_WORKING), ctx)
    await store.save(_finished("t-1", 2, state), ctx)

    for late in ("WORKING", "INPUT_REQUIRED", "COMPLETED", "CANCELED"):
        await store.save(_finished("t-1", 3, TaskState.Value(f"TASK_STATE_{late}")), ctx)

    assert (await store.get("t-1", ctx)).status.state == state


@pytest.mark.asyncio
async def test_saving_a_task_does_not_read_the_stored_one_and_still_sees_what_another_store_wrote(tmp_path, monkeypatch):
    """A result can be megabytes, and a running task is saved several times."""
    ctx, reads = _Ctx(), []
    store, other = FileTaskStore(str(tmp_path)), FileTaskStore(str(tmp_path))
    read = FileTaskStore._read
    monkeypatch.setattr(FileTaskStore, "_read", lambda self, owner, task_id: reads.append(task_id) or read(self, owner, task_id))

    for i in range(3):
        await store.save(_finished("t-1", i, TaskState.TASK_STATE_WORKING), ctx)
    assert store.state("t-1", ctx) == TaskState.TASK_STATE_WORKING and store.state("unknown", ctx) is None
    assert "t-1" not in reads

    await other.save(_finished("t-1", 4, TaskState.TASK_STATE_CANCELED), ctx)
    await store.save(_finished("t-1", 5), ctx)

    assert store.state("t-1", ctx) == (await store.get("t-1", ctx)).status.state == TaskState.TASK_STATE_CANCELED


@pytest.mark.asyncio
async def test_the_states_a_store_remembers_stay_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(task_store_module, "_REMEMBERED_STATES", 3)
    ctx = _Ctx()
    store = FileTaskStore(str(tmp_path))
    for i in range(6):
        await store.save(_finished(f"t-{i}", i), ctx)

    assert len(store._states) == 3
    assert store.state("t-0", ctx) == TaskState.TASK_STATE_COMPLETED  # read from its file


@pytest.mark.asyncio
async def test_a_paused_task_still_moves_on(tmp_path):
    ctx = _Ctx()
    store = FileTaskStore(str(tmp_path))
    for state in ("WORKING", "INPUT_REQUIRED", "WORKING", "COMPLETED"):
        await store.save(_finished("t-1", 1, TaskState.Value(f"TASK_STATE_{state}")), ctx)
        assert (await store.get("t-1", ctx)).status.state == TaskState.Value(f"TASK_STATE_{state}")


def test_an_unset_root_keeps_the_in_memory_store():
    assert isinstance(build_task_store(""), InMemoryTaskStore)


def test_a_root_that_cannot_be_created_falls_back_instead_of_crashing(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    assert isinstance(build_task_store(str(blocker / "tasks")), InMemoryTaskStore)
