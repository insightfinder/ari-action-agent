import asyncio
import os
import tempfile
import time
from collections import OrderedDict

import structlog
from a2a.auth.user import User
from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore, TaskStore
from a2a.server.tasks.inmemory_task_store import OwnerResolver, resolve_user_scope
from a2a.types import Task, TaskState

logger = structlog.get_logger()

_MAX_AGE_SECONDS = float(os.getenv("TASK_STORE_MAX_AGE_SECONDS", str(7 * 24 * 3600)))

# How many tasks a store remembers the state of (see `FileTaskStore.state`).
_REMEMBERED_STATES = 10_000

# A run is in progress (or was, when the process that followed it stopped).
UNFINISHED_STATES = frozenset(
    {
        TaskState.TASK_STATE_SUBMITTED,
        TaskState.TASK_STATE_WORKING,
    }
)
# The task is over and takes no further messages.
TERMINAL_STATES = frozenset(
    {
        TaskState.TASK_STATE_COMPLETED,
        TaskState.TASK_STATE_FAILED,
        TaskState.TASK_STATE_CANCELED,
        TaskState.TASK_STATE_REJECTED,
    }
)


class _ScopedUser(User):
    def __init__(self, name: str) -> None:
        self._name = name

    @property
    def is_authenticated(self) -> bool:
        return bool(self._name)

    @property
    def user_name(self) -> str:
        return self._name


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in name)[:200]


def _copy(task: Task) -> Task:
    copied = Task()
    copied.CopyFrom(task)
    return copied


class FileTaskStore(TaskStore):
    """One file per task, so tasks outlive the process.

    The files are the store: a task is read from its file every time, and only its state is remembered once it is
    written, however many tasks the process has served. The exception is a task whose latest state could not be
    written (a full volume): `_unsaved` keeps it, so the request still completes, until a later write succeeds.

    A task that has ended keeps its state: a write that would change it is dropped. More than one writer can hold a
    task (the reconciler, the SDK's own copy of a running task, a cancel), and the one that comes late must not turn
    a cancelled task into a completed one, or the reverse."""

    def __init__(
        self,
        root: str,
        owner_resolver: OwnerResolver = resolve_user_scope,
    ) -> None:
        self._root = root
        self._resolve = owner_resolver
        self._unsaved: dict[str, Task] = {}  # by the path of the file each belongs in
        # By path: which file the state was read from or written to (`_signature`), and the state.
        self._states: OrderedDict[str, tuple[tuple, int]] = OrderedDict()
        os.makedirs(self._root, exist_ok=True)
        self._prune()

    def _owner_dir(self, owner: str) -> str:
        return os.path.join(self._root, _safe(owner))

    def _path(self, owner: str, task_id: str) -> str:
        return os.path.join(self._owner_dir(owner), _safe(task_id) + ".pb")

    def _prune(self) -> None:
        cutoff = time.time() - _MAX_AGE_SECONDS
        removed = 0
        for dirpath, _, filenames in os.walk(self._root):
            for name in filenames:
                path = os.path.join(dirpath, name)
                try:
                    if os.path.getmtime(path) < cutoff:
                        os.remove(path)
                        removed += 1
                except OSError:
                    continue
        if removed:
            logger.info("task_store_pruned", removed=removed, root=self._root)

    @staticmethod
    def _signature(path: str) -> tuple | None:
        try:
            stat = os.stat(path)
        except OSError:
            return None
        return stat.st_mtime_ns, stat.st_size, stat.st_ino

    def _remember_state(self, path: str, state: int) -> None:
        signature = self._signature(path)
        if signature is None:
            return
        self._states[path] = (signature, state)
        self._states.move_to_end(path)
        while len(self._states) > _REMEMBERED_STATES:
            self._states.popitem(last=False)

    def state(self, task_id: str, context: ServerCallContext) -> int | None:
        """The state of the task as `get` returns it, None for an unknown one. The file is read only when it is not the
        one this store last wrote or read: a task can hold megabytes of results."""
        owner = self._resolve(context)
        path = self._path(owner, task_id)
        unsaved = self._unsaved.get(path)
        if unsaved is not None:
            return unsaved.status.state
        signature = self._signature(path)
        if signature is None:
            return None
        remembered = self._states.get(path)
        if remembered is not None and remembered[0] == signature:
            return remembered[1]
        task = self._read(owner, task_id)
        if task is None:
            return None
        self._remember_state(path, task.status.state)
        return task.status.state

    def _write(self, owner: str, task: Task) -> None:
        directory = self._owner_dir(owner)
        os.makedirs(directory, exist_ok=True)
        payload = task.SerializeToString()
        handle, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
        try:
            with os.fdopen(handle, "wb") as fh:
                fh.write(payload)
                # A volume may report that it is full only here, and a write still in the page cache is lost with
                # the node: what is said to be recorded has to be.
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path(owner, task.id))
            self._remember_state(self._path(owner, task.id), task.status.state)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _read(self, owner: str, task_id: str) -> Task | None:
        try:
            with open(self._path(owner, task_id), "rb") as fh:
                return Task.FromString(fh.read())
        except FileNotFoundError:
            return None
        except Exception as exc:
            logger.warning("task_store_unreadable", task_id=task_id, error=str(exc))
            return None

    def _remove(self, owner: str, task_id: str) -> None:
        try:
            os.remove(self._path(owner, task_id))
        except OSError:
            pass

    def _outlines(self, owner: str) -> list[Task]:
        """Every stored task of `owner` without its artifacts and history: what listing filters and sorts by, small
        enough to hold for all of them at once."""
        directory = self._owner_dir(owner)
        try:
            names = os.listdir(directory)
        except OSError:
            return []
        found = {}
        for name in names:
            if name.endswith(".pb"):
                task = self._read(owner, name[: -len(".pb")])
                if task is not None:
                    found[os.path.join(directory, name)] = task
                    task.ClearField("artifacts")
                    task.ClearField("history")
        for path, task in list(self._unsaved.items()):
            if os.path.dirname(path) == directory:
                found[path] = Task(id=task.id, context_id=task.context_id, status=task.status)
        return list(found.values())

    async def save(self, task: Task, context: ServerCallContext) -> None:
        stored = self.state(task.id, context)
        if stored in TERMINAL_STATES and task.status.state != stored:
            logger.warning(
                "task_store_kept_terminal_state",
                task_id=task.id,
                state=TaskState.Name(stored),
                dropped=TaskState.Name(task.status.state),
            )
            return
        owner = self._resolve(context)
        path = self._path(owner, task.id)
        try:
            self._write(owner, task)
        except Exception as exc:
            logger.warning("task_store_write_failed", task_id=task.id, error=str(exc))
            self._unsaved[path] = _copy(task)
        else:
            self._unsaved.pop(path, None)

    async def get(self, task_id: str, context: ServerCallContext) -> Task | None:
        owner = self._resolve(context)
        unsaved = self._unsaved.get(self._path(owner, task_id))
        return _copy(unsaved) if unsaved is not None else self._read(owner, task_id)

    def on_disk(self, task_id: str, context: ServerCallContext) -> bool:
        """Whether the task as `get` returns it is in its file, so that the next process finds the same."""
        path = self._path(self._resolve(context), task_id)
        return path not in self._unsaved and os.path.exists(path)

    async def list(self, params, context: ServerCallContext):
        # The SDK's own store does the filtering, ordering and paging, over outlines that go when this returns; only
        # the tasks of the page are then read whole. In a thread, because it reads every stored task of the caller.
        index = InMemoryTaskStore(owner_resolver=self._resolve)
        for outline in await asyncio.to_thread(self._outlines, self._resolve(context)):
            await index.save(outline, context)
        page = await index.list(params, context)
        for entry in page.tasks:
            whole = await self.get(entry.id, context)
            if whole is not None:
                entry.CopyFrom(whole)
        return page

    async def delete(self, task_id: str, context: ServerCallContext) -> None:
        owner = self._resolve(context)
        self._unsaved.pop(self._path(owner, task_id), None)
        self._remove(owner, task_id)

    def unfinished(self) -> "list[tuple[ServerCallContext, Task]]":
        found = []
        for dirpath, _, filenames in os.walk(self._root):
            relative = os.path.relpath(dirpath, self._root)
            owner = "" if relative == os.curdir else relative
            for name in sorted(filenames):
                if not name.endswith(".pb"):
                    continue
                task = self._read(owner, name[: -len(".pb")])
                if task is None or task.status.state not in UNFINISHED_STATES:
                    continue
                found.append((ServerCallContext(user=_ScopedUser(owner)), task))
        return found


def build_task_store(root: str) -> TaskStore:
    if not root:
        return InMemoryTaskStore()
    try:
        return FileTaskStore(root)
    except Exception as exc:
        logger.warning("task_store_falling_back_to_memory", root=root, error=str(exc))
        return InMemoryTaskStore()
