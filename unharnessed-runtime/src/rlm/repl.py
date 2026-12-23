"""Minimal CPython REPL runtime speaking newline-delimited JSON over stdio.

Entry point: ``python -m rlm.repl``. The protocol is documented in repl.md
next to this file. Cells execute with top-level await in one persistent
``__main__`` namespace on a single asyncio event loop.
"""

from __future__ import annotations

import _thread
import ast
import asyncio
import codecs
import contextvars
import ctypes
import functools
import inspect
import io
import itertools
import json
import linecache
import os
import pickle
import platform
import select
import selectors
import signal
import sys
import tempfile
import threading
import time
import traceback
import types
import uuid
import weakref
from collections.abc import Awaitable, Callable
from typing import Any

from .bash import _kill_live_handles
from .outputs import LOG as outputs

PROTOCOL_VERSION = 3

DEFAULT_SNAPSHOT_MAX_BYTES = 256 * 1024 * 1024
DEFAULT_SNAPSHOT_MAX_VARIABLE_BYTES = 16 * 1024 * 1024

# Plain ASCII, never a pickle start: _restore_state sniffs it to tell v2 framed
# payloads from legacy (single dill-pickled dict) ones.
_SNAPSHOT_MAGIC = b"UNHARNESSED-KERNEL-SNAPSHOT-V1\n"

# Stream writes must fit one protocol frame: the host buffers whole lines
# before its per-execution truncation, and raw fd writes already arrive as
# 64 KiB pump chunks.
_STREAM_FRAME_TEXT_CAP = 64 * 1024
# The host cuts results at a smaller per-execution maxChars, so this only
# bounds a pathological repr or exception text in transit: past it the frame
# keeps the head, and the done event carries the end (`result_tail`,
# `error_tail`: an exception names its failure last). `_out` keeps the full
# text, within its own caps.
_RESULT_TEXT_CAP = 1_048_576
_RESULT_TRUNCATION_MARKER = f"\n[... result truncated at {_RESULT_TEXT_CAP} characters ...]"
# The end of a capped text the done event carries.
_RESULT_TAIL_CHARS = 65_536
# Oversized display and host_request payloads fail the cell instead of wedging host memory.
_PAYLOAD_CAP = 16 * 1024 * 1024

# Names the session bootstrap re-creates on every start; never snapshotted.
_ALWAYS_SKIP = {"rlm", "mcp", "bash", "asyncio", "In", "Out", "get_ipython", "exit", "quit", "open"}
# IPython-injected names that may appear in a snapshot payload; never restored.
_RESTORE_SKIP = {"In", "Out", "get_ipython"}
# The snapshot record that carries the cell counter, so a revived kernel goes
# on numbering where the saved one stopped: a `<cell-N>` or `_out[N]` the
# conversation names never comes back as another cell.
_CELL_COUNTER_RECORD = "_unharnessed_cell_counter"
_CELL_COUNTER_RECORD_NAME = _CELL_COUNTER_RECORD.encode()
# A pickled int is a few bytes: a bigger counter record is not one.
_CELL_COUNTER_RECORD_MAX = 64
# The target of the last successful snapshot, remembered so an EOF shutdown
# (the host process died without a graceful dispose) can flush the final
# namespace before exit. `None` until this process has committed a snapshot:
# an EOF before that must not overwrite the on-disk payload with a namespace
# the host never considered durable.
_last_snapshot_target: dict[str, Any] | None = None

_protocol_fd: int = -1
# The host's stderr before _setup_fds captures fd 2: the only channel that can
# report a dropped protocol frame without feeding it back into the protocol.
_host_stderr_fd: int = -1
_write_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None
_serve_task: asyncio.Task[Any] | None = None
# The cells' namespace, for the host's out-of-band variable requests.
_user_ns: dict[str, Any] | None = None


class _CellExecution:
    """One running cell, in the context of its code and of every task it starts."""

    def __init__(self, rid: str | None = None, number: int | None = None) -> None:
        self.finished = asyncio.Event()
        self.handle_tail = False
        self.owner: asyncio.Task[Any] | None = None
        self.rid = rid
        self.number = number


class _Exec:
    """One execute request from its receipt to its done.

    `waiting` until its handler starts it (`running`), unless it is refused
    (`refused`: blocking code held the kernel too long) or stopped while it
    waited (`cancelled`) first: the state changes under `_interrupt_lock`,
    so exactly one of them sends the request's error and done, and a request
    refused or stopped never runs later. `number` is its cell number, given
    when it starts, or earlier when the host asks to know it (`cells`).
    """

    __slots__ = ("number", "rid", "started", "state")

    def __init__(self, rid: str) -> None:
        self.rid = rid
        self.state = "waiting"
        self.number: int | None = None
        self.started = threading.Event()


# Asyncio tasks copy cell context at creation, so detached tasks retain their
# output attribution and completion barrier. Threads start with a fresh context.
_current_cell_execution: contextvars.ContextVar[_CellExecution | None] = contextvars.ContextVar(
    "_current_cell_execution", default=None
)


def _current_execution() -> _CellExecution | None:
    """Use the creator, not an arbitrary Context.run or context= argument.

    Keep the execution itself: even a late write by an orphan whose request
    id was reused must go to the original cell number. A copied context is
    still useful off the loop thread (e.g. asyncio.to_thread).
    """
    if _loop is not None and threading.current_thread() is threading.main_thread():
        task = asyncio.current_task(_loop)
        if task is not None:
            execution = _task_owners.get(task)
            if execution is not None:
                return execution
        elif _callback_execution is not None:
            return _callback_execution
    return getattr(_worker, "execution", None) or _current_cell_execution.get()


def _current_cell_number() -> int | None:
    execution = _current_execution()
    return None if execution is None else execution.number


# What each cell printed (`outputs`): `_out[N]` in the cells' namespace;
# `_out[-1]` skips the cell that asks.
outputs.current_cell = _current_cell_number
# Running cell body tasks by request id, oldest first. A backgrounded cell
# keeps its entry while a newer cell runs beside it; both share the loop at
# await points. (`_active` is the one-request view of it, see `_ReplModule`.)
_running_cells: dict[str, asyncio.Task[Any]] = {}
_interrupted: set[str] = set()
_cell_counter = 0
_pending_host: dict[str, "asyncio.Future[dict[str, Any]]"] = {}
# Set on the loop thread once stdin hits EOF or a shutdown request arrives; no
# host reply can arrive after that, so waiting (and future) host_request calls fail.
_host_closed = False

# In-flight dedicated-lane MCP status requests: the serve loop hands them off
# instead of awaiting them inline, so a hanging server bounds its own request
# while the execution queue stays free for the user's cells. Shutdown cancels
# the set before closing the MCP registry.
_mcp_status_tasks: "set[asyncio.Task[None]]" = set()

# Interrupt bookkeeping shared between the reader thread and the loop thread.
_interrupt_lock = threading.Lock()
_inflight: set[str] = set()
_pending_interrupts: dict[str, Any] = {"ids": set(), "any": False}
# Requests whose interrupt the SIGINT handler delivers, each with the number
# of its latest interrupt request. Several, not one slot: the host can stop
# several running cells at once, and SIGINTs sent before the handler runs
# coalesce into one handler call.
_sigint_targets: dict[str, int] = {}
# The number of the interrupt request the handler last delivered, by request
# id: a delivered interrupt (a cancel the task took, a KeyboardInterrupt
# raised into its code) is never delivered again by a later SIGINT, say one
# that stops another cell; only a new request for that cell is. Written by
# the handler alone, so it needs no lock; `_finish_locked` forgets the id.
_sigint_delivered: dict[str, int] = {}
# Signal dispatch, a direct raise into the target's code and the loop turn
# after a cancel are distinct. A child may catch a direct KeyboardInterrupt
# and keep blocking the parent whose cancel still awaits that very child.
_interrupt_raised: dict[str, int] = {}
_cancel_resumed: dict[str, int] = {}
_interrupt_requests = itertools.count(1)
_finishing_rid: str | None = None
_handoff_rids: set[str] = set()
# Execute handlers run as tasks so a new cell can start while a backgrounded
# one waits at an await point; shutdown cancels the set.
_cell_tasks: "set[asyncio.Task[None]]" = set()
# The request each wrapper task in `_cell_tasks` handles: names the cell
# whose finishing (its result's repr, the output drain) holds the loop.
_wrapper_rids: weakref.WeakKeyDictionary[asyncio.Task[Any], str] = weakref.WeakKeyDictionary()
# The request behind each running (or reserved) cell's number (its
# `<cell-N>` code file): names the cell that holds the kernel in a
# KernelBusy refusal, and answers `cells`.
_cell_numbers: dict[int, str] = {}
# Execute requests by id, from receipt to done (see `_Exec`).
_execs: dict[str, _Exec] = {}
# Authoritative on the loop, independent of user-supplied Context objects.
_task_owners: weakref.WeakKeyDictionary[asyncio.Task[Any], _CellExecution] = weakref.WeakKeyDictionary()
_callback_execution: _CellExecution | None = None
# How long a new cell waits for blocking cell code to let go of the loop
# thread before the kernel refuses it.
_SYNC_CELL_ADMISSION_WAIT_S = 5.0
_KERNEL_BUSY_SYNC_CELL = (
    "cell {holder} is running blocking code and holds the kernel, so this cell did not run. "
    "Wait for cell {holder} to finish, or pass stop_cell={holder} to stop it and run this cell."
)
_KERNEL_BUSY_UNKNOWN_CELL = (
    "a running cell is executing blocking code and holds the kernel, so this cell did not run. "
    "Wait for it to finish, or pass stop_cell with its number to stop it and run this cell."
)


def _send(event: dict[str, Any], on_sent: Callable[[], None] | None = None) -> None:
    """Write one protocol frame; the locked single write keeps frames atomic.

    `on_sent` runs once the whole frame is written, still inside the masked
    section: a record of what was sent (`_out`) can never miss a frame the
    host got, or keep one it never got, whatever interrupt lands around it.

    The frame is atomic against the interrupt path too: SIGINT is blocked on
    the main thread for the write, so an interrupt that arrives meanwhile
    stays pending and lands after the last byte. Without that mask, a
    KeyboardInterrupt raised inside the write loop leaves a partial frame on
    the wire, and the next frame's bytes complete a corrupt line that the host
    answers by replacing the kernel. The interrupt path targets the main
    thread, so other threads need no mask; platforms without
    `pthread_sigmask` (Windows) park the Python SIGINT handler across the
    write and re-deliver a deferred interrupt once the frame is out.
    """
    data = (json.dumps(event, separators=(",", ":")) + "\n").encode()
    on_main = threading.current_thread() is threading.main_thread()
    mask_sigint = on_main and hasattr(signal, "pthread_sigmask")
    defer_sigint = on_main and not mask_sigint and hasattr(signal, "signal") and hasattr(signal, "SIGINT")
    deferred = False
    deferred_frame: types.FrameType | None = None
    previous_handler: Any = None
    with _write_lock:
        view = memoryview(data)
        previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT}) if mask_sigint else None
        if defer_sigint:

            def _defer_sigint(signum: int, frame: types.FrameType | None) -> None:
                nonlocal deferred, deferred_frame
                deferred = True
                deferred_frame = frame

            previous_handler = signal.signal(signal.SIGINT, _defer_sigint)
        try:
            while view:
                view = view[os.write(_protocol_fd, view) :]
        except OSError as err:
            try:
                os.write(_host_stderr_fd, f"rlm.repl: dropped protocol frame: {err}\n".encode())
            except OSError:
                pass
        else:
            if on_sent is not None:
                try:
                    on_sent()
                except Exception:  # noqa: BLE001, S110 - the record must never break the protocol write
                    pass
        finally:
            if previous_mask is not None:
                signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
            if defer_sigint and previous_handler is not None:
                signal.signal(signal.SIGINT, previous_handler)
    if deferred:
        if callable(previous_handler):
            previous_handler(signal.SIGINT, deferred_frame)
        elif previous_handler is not getattr(signal, "SIG_IGN", None):
            _thread.interrupt_main()


def _check_payload(event: str, data: dict[str, Any]) -> None:
    """Fail the calling cell when a `data` payload would not fit one protocol frame.

    Strict-dumps validation: default allow_nan=True would let NaN/Infinity
    serialize as non-JSON text and tear the host's protocol framing (a
    non-serializable value raises TypeError here before any bytes are
    written, so NaN is the only corruption vector). The encoded length
    enforces the frame cap; _send re-serializes.
    """
    if len(json.dumps(data, allow_nan=False)) > _PAYLOAD_CAP:
        raise ValueError(f"{event} payload exceeds the {_PAYLOAD_CAP}-character frame cap")


def emit(data: dict[str, Any]) -> None:
    """Ship one display event carrying a dict of MIME type -> JSON payload.

    Thread-safe; the event is tagged with the cell running at call time.
    """
    if not isinstance(data, dict) or not data or not all(isinstance(k, str) for k in data):
        raise TypeError("emit() requires a non-empty dict keyed by MIME type strings")
    _check_payload("display", data)
    _send({"event": "display", "id": current_cell_id(), "data": data})


def is_active() -> bool:
    """True when this process serves the repl protocol (not merely imported)."""
    return _protocol_fd >= 0


def current_cell_id() -> str | None:
    """The id of the cell whose code (or a task it started) is running here."""
    execution = _current_execution()
    return execution.rid if execution is not None else None


def note_handle_tail() -> None:
    """Disambiguate a BashHandle probe from e.g. pandas.DataFrame.tail()."""
    execution = _current_execution()
    if execution is not None:
        execution.handle_tail = True


def current_cell_completion_context() -> tuple[asyncio.Event, asyncio.Task[Any] | None] | None:
    """Return the calling cell's completion barrier and owning execution task."""
    execution = _current_execution()
    if execution is None:
        return None
    return execution.finished, execution.owner


def active_cell_task() -> asyncio.Task[Any] | None:
    """A live cell body task, the newest when cells run side by side, or None
    between cells (global state, not the cell contextvar — detached tasks keep
    stale context copies)."""
    with _interrupt_lock:
        tasks = list(_running_cells.values())
    return next((task for task in reversed(tasks) if not task.done()), None)


def _cell_number(filename: str) -> int | None:
    """The N of a `<cell-N>` code file name, or None for any other file."""
    if filename.startswith("<cell-") and filename.endswith(">"):
        digits = filename[6:-1]
        if digits.isdigit():
            return int(digits)
    return None


def _main_thread_frames() -> list[types.FrameType]:
    """The loop thread's Python frames, innermost first.

    Read from another thread, so the answer is a snapshot: a cell waiting at
    an await point has no frame there; a cell running synchronous code (or
    blocked in a sync call) does.
    """
    frames: list[types.FrameType] = []
    frame = sys._current_frames().get(threading.main_thread().ident)  # noqa: SLF001
    while frame is not None:
        frames.append(frame)
        frame = frame.f_back
    return frames


def _loop_cell_numbers(frames: list[types.FrameType] | None = None) -> list[int]:
    """The cell numbers of the `<cell-N>` frames on the loop thread's stack,
    innermost first: where the code that runs there was written, which is
    not always the cell that runs it (a function another cell defined)."""
    if frames is None:
        frames = _main_thread_frames()
    return [number for number in (_cell_number(frame.f_code.co_filename) for frame in frames) if number is not None]


# The loop waits for events in its selector (`select`), or in the proactor's
# `_poll` on Windows, called from the loop's `_run_once`.
_SELECTOR_FILE = os.path.abspath(selectors.__file__)
_RUN_ONCE_CODE = getattr(getattr(asyncio.base_events.BaseEventLoop, "_run_once", None), "__code__", None)
# Every loop callback runs inside `Handle._run`, whose `self` is the handle:
# its context names the cell that scheduled it.
_HANDLE_RUN_CODE = getattr(getattr(asyncio.events.Handle, "_run", None), "__code__", None)


def _waiting_for_events(frames: list[types.FrameType]) -> bool:
    """Whether the loop thread sits in its selector waiting for events: then
    nothing holds the loop, and whatever is scheduled runs next."""
    if not frames or _RUN_ONCE_CODE is None:
        return False
    innermost = frames[0].f_code
    if innermost.co_name not in ("select", "_poll"):
        return False
    filename = os.path.abspath(innermost.co_filename)
    if filename != _SELECTOR_FILE and os.path.basename(filename) != "windows_events.py":
        return False
    # A user callback can call a selector too (even the loop's own).
    # Its Handle._run is between the select and the loop dispatch.
    for frame in frames[1:]:
        if frame.f_code is _HANDLE_RUN_CODE:
            return False
        if frame.f_code is _RUN_ONCE_CODE:
            return frame.f_locals.get("self") is _loop
    return False


def _running_handle(frames: list[types.FrameType]) -> Any:
    """The loop callback running on the loop thread, if one is."""
    if _HANDLE_RUN_CODE is None:
        return None
    for frame in frames:
        if frame.f_code is _HANDLE_RUN_CODE:
            try:
                return frame.f_locals.get("self")
            except Exception:  # noqa: BLE001 - an interpreter that cannot read it across threads
                return None
    return None


def _runtime_callback(callback: Any) -> bool:
    """Whether a loop callback is the runtime's or asyncio's own work (a
    task's wake-up, a queued request, a host reply), not a cell's code."""
    while isinstance(callback, functools.partial):
        callback = callback.func
    module = getattr(callback, "__module__", None) or ""
    return (
        isinstance(getattr(callback, "__self__", None), asyncio.Future)
        or module == "asyncio"
        or module.startswith("asyncio.")
        or not _foreign_code(getattr(callback, "__code__", None))
    )


def _loop_occupant() -> dict[str, Any] | None:
    """What the loop thread runs right now, read from the reader thread (a
    snapshot): `None` while it waits for events, the loop then being free.

    Otherwise `owner` is the request whose code it is, when known for sure:
    a running cell's body or finishing work, a task by the cell whose code
    created it, a callback by the cell whose context scheduled it. `live`
    tells whether that request still runs, `number` is then its cell
    number. `user` tells code a cell (or a task, callback or function of
    one) runs from the runtime's own work. `numbers` are the cell frames on
    the stack: where the running code was written, a hint only.
    """
    frames = _main_thread_frames()
    numbers = _loop_cell_numbers(frames)
    running = None
    if _loop is not None:
        try:
            running = asyncio.current_task(_loop)
        except Exception:  # noqa: BLE001 - an interpreter that cannot answer across threads
            running = None
    if running is None and not numbers and _waiting_for_events(frames):
        return None
    owner: str | None = None
    user = bool(numbers)
    if running is not None:
        with _interrupt_lock:
            owner = _task_owner_locked(running)
        if owner is None:
            coro = running.get_coro()
            user = user or _foreign_code(getattr(coro, "cr_code", None) or getattr(coro, "gi_code", None))
    else:
        handle = _running_handle(frames)
        if handle is not None:
            callback = getattr(handle, "_callback", None)
            if isinstance(callback, _CellCallback):
                owner = _live_owner(callback.execution)
                user = True
            if owner is None:
                user = user or not _runtime_callback(getattr(handle, "_callback", None))
    with _interrupt_lock:
        live = owner is not None and _owned_by_live_cell(owner)
        number = next((n for n, rid in _cell_numbers.items() if rid == owner), None) if live else None
    return {"owner": owner, "live": live, "number": number, "user": user or owner is not None, "numbers": numbers}


def _loop_holder(occupant: Any = False) -> dict[str, Any] | None:
    """Whose code holds the loop thread right now, as `cells` reports it:
    `None` while the loop waits for events. `id` and `cell` name a running
    cell when its task or callback holds the loop (`confirmed`); otherwise
    `id` is `null` and `cell`, when present, only names the cell where the
    running code was written."""
    if occupant is False:
        occupant = _loop_occupant()
    if occupant is None:
        return None
    if occupant["live"]:
        return {"id": occupant["owner"], "cell": occupant["number"], "confirmed": True}
    numbers = occupant["numbers"]
    return {"id": None, "cell": numbers[-1] if numbers else None, "confirmed": False}


def _kernel_busy_message(occupant: dict[str, Any] | None) -> str:
    """The refusal naming the running cell whose code holds the loop thread,
    when the kernel knows it for sure."""
    if occupant is not None and occupant["live"] and occupant["number"] is not None:
        return _KERNEL_BUSY_SYNC_CELL.format(holder=occupant["number"])
    return _KERNEL_BUSY_UNKNOWN_CELL


def _next_cell_number_locked() -> int:
    """Hand out the next cell number (caller holds `_interrupt_lock`)."""
    global _cell_counter
    _cell_counter += 1
    return _cell_counter


# The loop's progress, as the admission watch measures it: the highest probe
# the loop thread has run (set there only), and the next probe's number.
_loop_probe_seen = 0
_loop_probes = itertools.count(1)


def _note_loop_probe(probe: int) -> None:
    global _loop_probe_seen
    _loop_probe_seen = max(_loop_probe_seen, probe)


def _send_loop_probe() -> int | None:
    """Schedule a probe on the loop: once it ran, the loop made progress."""
    probe = next(_loop_probes)
    try:
        assert _loop is not None
        _loop.call_soon_threadsafe(_note_loop_probe, probe)
    except Exception:  # noqa: BLE001 - a loop that is closing makes no progress
        return None
    return probe


def _watch_admission(entry: _Exec) -> None:
    """Watch one execute request until its handler starts it, on its own thread.

    While blocking cell code holds the loop thread, nothing can start the
    request: once that code has held it, with the loop making no progress,
    for a bounded wait, the kernel refuses the request instead of queueing
    it behind code that may never yield; an interrupt for it ends the wait
    at once. Code of a cell counts wherever it runs: its body, a task it
    started, a callback it scheduled (a C function included); the runtime's
    own work does not. Either way the request is settled here, for good:
    its handler, if the loop reaches it later, finds it settled and runs
    nothing.
    """
    rid = entry.rid
    held_since: float | None = None
    probe: int | None = None
    while not entry.started.wait(0.02):
        with _interrupt_lock:
            if entry.state != "waiting":
                return
            interrupted = rid in _pending_interrupts["ids"]
        now = time.monotonic()
        occupant = _loop_occupant()
        if occupant is not None and occupant["user"]:
            if held_since is None or probe is None or _loop_probe_seen >= probe:
                # Held from now on, unless the loop runs the probe meanwhile.
                held_since, probe = now, _send_loop_probe()
        else:
            held_since = probe = None
        if not interrupted and (held_since is None or now - held_since < _SYNC_CELL_ADMISSION_WAIT_S):
            continue
        busy = None if interrupted else _kernel_busy_message(occupant)
        with _interrupt_lock:
            if entry.state != "waiting":
                return
            entry.state = "cancelled" if interrupted else "refused"
            number = entry.number
            if number is not None:
                _cell_numbers.pop(number, None)
            if _execs.get(rid) is entry:
                del _execs[rid]
            _finish_locked(rid)
        if busy is None:
            error = {"event": "error", "id": rid, "ename": "KeyboardInterrupt", "evalue": "", "traceback": ["KeyboardInterrupt\n"]}
        else:
            error = {"event": "error", "id": rid, "ename": "KernelBusy", "evalue": busy, "traceback": []}
        done: dict[str, Any] = {"event": "done", "id": rid, "status": "error"}
        if number is not None:
            # The host already named this number: the cell it named ends here.
            outputs.finish(number, "error", None, _error_text(error))
            done["cell"] = number
        _send(error)
        _send(done)
        return


def _owned_by_live_cell(owner: str | None) -> bool:
    """Whether `owner` (a request id) is a cell still running or finishing.
    Read without the lock: the SIGINT handler may run while it is held."""
    return owner is not None and (
        owner in _running_cells or owner == _finishing_rid or owner in _cell_numbers.values()
    )


def _live_owner(execution: _CellExecution | None) -> str | None:
    if execution is None or execution.finished.is_set():
        return None
    return execution.rid


def _task_owner_locked(task: asyncio.Task[Any] | None) -> str | None:
    """The request whose code `task` runs (caller holds `_interrupt_lock`)."""
    if task is None:
        return None
    for rid, running in _running_cells.items():
        if running is task:
            return rid
    return _wrapper_rids.get(task) or _live_owner(_task_owners.get(task))


def _cancel_undelivered(task: asyncio.Task[Any]) -> bool:
    """Follow the cancelled wait chain (including nested gather), without
    a depth cutoff that could turn a long wait into a false delivery."""
    stack: list[Any] = [task]
    visited: set[int] = set()
    while stack:
        item = stack.pop()
        if id(item) in visited:
            continue
        visited.add(id(item))
        if item.cancelled() or getattr(item, "_must_cancel", False):
            return True
        if item.done():
            continue
        waiter = getattr(item, "_fut_waiter", None)
        if waiter is not None:
            stack.append(waiter)
        elif getattr(item, "_cancel_requested", False):
            children = [child for child in getattr(item, "_children", ()) if not child.done()]
            if not children:
                return True  # gather still has to wake its waiter
            stack.extend(children)
    return False


def _confirm_cancel(rid: str, request: int) -> None:
    """Queued *after* cancel woke its waiter. Do not start the grace clock
    inside the signal handler: another cell can hold this thread for ages."""
    if _sigint_targets.get(rid) == request and rid in _running_cells:
        _cancel_resumed[rid] = request


def _task_factory(loop: asyncio.AbstractEventLoop, coro: Any, **kwargs: Any) -> asyncio.Task[Any]:
    """Propagate ownership down the task tree, without changing user context."""
    execution = _current_execution()
    task = _CellTask(coro, loop=loop, **kwargs)
    if execution is not None:
        _task_owners[task] = execution
    return task


class _CellCallback:
    """A loop callback has no current Task. Remember who scheduled it, even
    with an explicit context, and propagate that identity to its children."""

    def __init__(self, execution: _CellExecution, callback: Callable[..., Any]) -> None:
        self.execution = execution
        self.callback = callback

    def __call__(self, *args: Any) -> Any:
        global _callback_execution
        previous = _callback_execution
        try:
            _callback_execution = self.execution
            return self.callback(*args)
        finally:
            _callback_execution = previous


class _DoneCallbacks:
    """The owner of a completion callback is the cell that registered it,
    not the (possibly unrelated) cell that later resolves the future."""

    def add_done_callback(self, callback: Any, *, context: Any = None) -> None:
        execution = _current_execution()
        if execution is not None and not _runtime_callback(callback):
            callback = _CellCallback(execution, callback)
        super().add_done_callback(callback, context=context)

    def remove_done_callback(self, callback: Any) -> int:
        # Preserve asyncio's removal by original callable, including repeated
        # registrations and bound method objects that compare equal.
        removed = super().remove_done_callback(callback)
        for wrapped, _ in self._callbacks or ():
            if isinstance(wrapped, _CellCallback) and wrapped.callback == callback:
                removed += super().remove_done_callback(wrapped)
        return removed


class _CellTask(_DoneCallbacks, asyncio.Task):
    pass


class _CellFuture(_DoneCallbacks, asyncio.Future):
    pass


_worker = threading.local()


def _in_worker(execution: _CellExecution, func: Callable[..., Any], *args: Any) -> Any:
    # asyncio.to_thread copies the user-selected Context. Keep provenance
    # outside it, just for this job; pool threads are reused across cells.
    _worker.execution = execution
    try:
        return func(*args)
    finally:
        del _worker.execution


def _track_callbacks(loop: asyncio.AbstractEventLoop) -> None:
    # Install only on our private loop. call_later delegates to call_at.
    # A Task wakeup is scheduled by the code that resolved its waiter, not
    # necessarily its creator. Never replace that task's own attribution.
    def track(callback: Any) -> Any:
        execution = _current_execution()
        if execution is None or isinstance(callback, _CellCallback):
            return callback
        if type(callback).__name__ == "TaskStepMethWrapper":
            # Direct asyncio.Task(...) also schedules its first step here.
            _task_owners.setdefault(callback.__self__, execution)
            return callback
        # Task wake-ups and internal runtime callbacks must stay intact;
        # user scheduling of asyncio.create_task is itself a creation site.
        base = callback.func if isinstance(callback, functools.partial) else callback
        if _runtime_callback(base) and base not in (asyncio.create_task, asyncio.ensure_future, loop.create_task):
            return callback
        if inspect.iscoroutinefunction(callback) or not callable(callback):
            return callback
        return _CellCallback(execution, callback)

    soon, threadsafe, at = loop.call_soon, loop.call_soon_threadsafe, loop.call_at

    def call_soon(callback: Any, *args: Any, **kwargs: Any) -> Any:
        return soon(track(callback), *args, **kwargs)

    def call_soon_threadsafe(callback: Any, *args: Any, **kwargs: Any) -> Any:
        return threadsafe(track(callback), *args, **kwargs)

    def call_at(when: float, callback: Any, *args: Any, **kwargs: Any) -> Any:
        return at(when, track(callback), *args, **kwargs)

    submit = loop.run_in_executor

    def run_in_executor(executor: Any, func: Any, *args: Any) -> Any:
        execution = _current_execution()
        if executor is None and execution is not None:
            return submit(executor, _in_worker, execution, func, *args)
        return submit(executor, func, *args)

    loop.create_future = lambda: _CellFuture(loop=loop)
    loop.run_in_executor = run_in_executor
    loop.call_soon = call_soon
    loop.call_soon_threadsafe = call_soon_threadsafe
    loop.call_at = call_at


async def host_request(data: dict[str, Any]) -> dict[str, Any]:
    """Send one typed request to the host and await its raw reply dict."""
    if _loop is None:
        raise RuntimeError("repl runtime is not serving")
    if _host_closed:
        raise RuntimeError("host connection closed; host_request cannot be answered")
    _check_payload("host_request", data)
    rid = uuid.uuid4().hex
    future: asyncio.Future[dict[str, Any]] = _loop.create_future()
    _pending_host[rid] = future
    try:
        _send({"event": "host_request", "id": rid, "data": data})
        return await future
    finally:
        _pending_host.pop(rid, None)


def _fail_pending_host_requests() -> None:
    """Loop-thread half of teardown: no host reply can arrive anymore, so every
    awaiting cell must unblock or the queued shutdown would never be served."""
    global _host_closed
    _host_closed = True
    for future in _pending_host.values():
        if not future.done():
            future.set_exception(RuntimeError("host connection closed; host_request cannot be answered"))


def _resolve_host_reply(rid: str, data: dict[str, Any]) -> None:
    """Reader-thread half of the host bridge; late/unknown replies are dropped."""
    assert _loop is not None

    def deliver() -> None:
        future = _pending_host.get(rid)
        if future is not None and not future.done():
            future.set_result(data)

    _loop.call_soon_threadsafe(deliver)


class _Pump:
    """Reads one captured-output pipe and ships its bytes as stream events."""

    def __init__(self, read_fd: int, write_fd: int, stream: str) -> None:
        self._read_fd = read_fd
        # Private write end: a cell closing/reclaiming fd 1/2 cannot hijack drain tokens.
        self._token_fd = os.dup(write_fd)
        self._stream = stream
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._lock = threading.Lock()
        self._watch: tuple[bytes, threading.Event] | None = None
        self._buf = b""
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def drain(self) -> None:
        """Block until every byte written to the fd so far has been shipped."""
        token = b"\xff<drain:" + uuid.uuid4().hex.encode() + b">\xff"
        seen = threading.Event()
        with self._lock:
            self._watch = (token, seen)
        try:
            os.write(self._token_fd, token)
            # Backstop only: a dead pump (read end closed under it) can never set seen.
            while not seen.wait(0.1):
                if not self._thread.is_alive():
                    return
        except OSError:
            return
        finally:
            with self._lock:
                self._watch = None

    def _run(self) -> None:
        while True:
            try:
                chunk = os.read(self._read_fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            self._feed(chunk)

    def _feed(self, chunk: bytes) -> None:
        data = self._buf + chunk
        self._buf = b""
        with self._lock:
            watch = self._watch
        if watch is None:
            self._emit(data)
            return
        token, seen = watch
        while True:
            i = data.find(token)
            if i == -1:
                break
            self._emit(data[:i])
            self._finish_decode()
            seen.set()
            data = data[i + len(token) :]
        # Hold back a tail that could be the start of a token split across reads.
        hold = 0
        for k in range(min(len(data), len(token) - 1), 0, -1):
            if data.endswith(token[:k]):
                hold = k
                break
        if hold:
            self._buf = data[len(data) - hold :]
            data = data[: len(data) - hold]
        self._emit(data)

    def _emit(self, data: bytes) -> None:
        if not data:
            return
        text = self._decoder.decode(data)
        if text:
            # Raw fd bytes have no provable owner (os.write, C extensions,
            # subprocesses, threads from earlier cells): never credit a cell.
            _send({"event": self._stream, "id": None, "text": text})

    def _finish_decode(self) -> None:
        text = self._decoder.decode(b"", final=True)
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        if text:
            _send({"event": self._stream, "id": None, "text": text})


class _TaggedBuffer(io.RawIOBase):
    """Binary proxy for _TaggedWriter.buffer: bytes go to the raw fd channel.

    Byte ownership cannot be proven at this layer, so buffer writes ride the
    captured pipe and surface as id:null stream events (drained before done
    like any other raw fd write).
    """

    def __init__(self, fallback_fd: int) -> None:
        self._fallback_fd = fallback_fd

    def write(self, data: Any) -> int:
        # memoryview (unlike bytes()) rejects int, matching a real buffer's TypeError.
        view = memoryview(data).cast("B")
        total = len(view)
        # Pipe writes can be short for payloads above the pipe capacity.
        while view:
            view = view[os.write(self._fallback_fd, view) :]
        return total

    def flush(self) -> None:
        pass

    def fileno(self) -> int:
        return self._fallback_fd

    def writable(self) -> bool:
        return True


class _TaggedWriter(io.TextIOBase):
    """sys.stdout/sys.stderr replacement tagging writes with the writer's cell id.

    Python-level writes carry write-time provenance from the cell execution
    contextvar (asyncio tasks inherit the spawning cell's id; user threads see
    None) and ship straight to the protocol, bypassing the fd pipe. fileno()
    and .buffer expose the captured pipe so subprocesses, C-level writers, and
    sys.stdout.buffer.write() keep working through the raw channel
    (null-attributed).
    """

    def __init__(self, stream: str, fallback_fd: int) -> None:
        self._stream = stream
        self._fallback_fd = fallback_fd
        # Keeps one write()'s frames contiguous under concurrent writers.
        self._frame_lock = threading.Lock()
        self._buffer = _TaggedBuffer(fallback_fd)

    def write(self, text: str) -> int:
        if not isinstance(text, str):
            raise TypeError(f"write() argument must be str, not {type(text).__name__}")
        if text:
            execution = _current_execution()
            cell_id = execution.rid if execution is not None else None
            number = execution.number if execution is not None else None
            with self._frame_lock:
                for start in range(0, len(text), _STREAM_FRAME_TEXT_CAP):
                    chunk = text[start : start + _STREAM_FRAME_TEXT_CAP]
                    # Recorded inside the send, frame by frame: `_out[N]` reads
                    # exactly what was shipped, even when an interrupt cuts the
                    # write between two frames.
                    _send(
                        {"event": self._stream, "id": cell_id, "text": chunk},
                        None if number is None else functools.partial(outputs.write, number, self._stream, chunk),
                    )
        return len(text)

    def flush(self) -> None:
        pass

    def fileno(self) -> int:
        return self._fallback_fd

    def writable(self) -> bool:
        return True

    @property
    def buffer(self) -> _TaggedBuffer:
        return self._buffer

    @property
    def encoding(self) -> str:
        return "utf-8"

    @property
    def errors(self) -> str:
        return "replace"


def _consume_task_exception(task: asyncio.Task[Any]) -> None:
    """Retrieve a killed task's exception so no never-retrieved noise is logged."""
    if not task.cancelled():
        task.exception()


def _sigint_handler(signum: int, frame: types.FrameType | None) -> None:
    """Deliver the interrupts `_sigint_targets` names, on the main (loop) thread.

    The handler runs in the context of the code the signal interrupted: a
    cell's body, a task (owned by the cell whose code created it, whatever
    context it was given) or a callback (owned by the cell whose context
    scheduled it), or a cell's finishing repr. A target whose own code holds
    the thread gets a KeyboardInterrupt raised into that code; any other
    target gets a cancel that takes effect at its next step. Code of another
    running cell never gets the exception: the cancel waits until that cell
    yields, and the host asks `cells` who holds the loop meanwhile.

    Each interrupt request is delivered once: a SIGINT sent later for
    another cell never cancels again a cell already cleaning up after its
    own interrupt.
    """
    running = asyncio.current_task(_loop) if _loop is not None else None
    execution = _task_owners.get(running) if running is not None else _callback_execution
    owner = _live_owner(execution)
    raise_now = False
    # No lock (the main thread may hold it): the lookup by target id drops a
    # SIGINT delayed past its request's finish, so it cannot hit a later cell.
    for target, request in tuple(_sigint_targets.items()):
        if _sigint_delivered.get(target) == request:
            continue
        task = _running_cells.get(target)
        if task is None or task.done():
            if task is not None:
                # Handoff: the task is done but _run_guarded's finally has not run
                # yet, so the main thread may be inside loop internals where raising
                # would kill the serve loop. Record it; the finishing phase consumes it.
                _handoff_rids.add(target)
                _sigint_delivered[target] = request
            elif target == _finishing_rid and owner in (None, target):
                # Post-run repr/drain is synchronous main-thread work: raise into it.
                _interrupt_raised[target] = request
                raise_now = True
                _sigint_delivered[target] = request
            continue
        _sigint_delivered[target] = request
        _interrupted.add(target)
        if running is task:
            # The target's own step (sync bytecode or an EINTR-woken syscall): raise into it.
            _interrupt_raised[target] = request
            raise_now = True
            continue
        # Loop idle in select() or another task mid-step: cancel the target (same thread, safe).
        if task.cancel() and _loop is not None:
            _loop.call_soon(_confirm_cancel, target, request)
        if owner == target:
            _interrupt_raised[target] = request
        if running is None:
            # A loop callback, or the loop itself: raise only into the target's own callback.
            raise_now = raise_now or owner == target
            continue
        if running is _serve_task or running in _cell_tasks or running in _running_cells.values():
            # The runtime's own tasks, and another cell's body: the cancel runs when it yields.
            continue
        if owner == target or (execution is not None and execution.finished.is_set()):
            # A task blocked in sync code occupies the only thread and would keep the
            # cancel from ever running: one the target started, or one no running cell
            # owns (left behind by a finished cell). Raise into it to unwind its step;
            # it dies with the KI. A task another running cell started is left alone.
            running.add_done_callback(_consume_task_exception)
            raise_now = True
    for stale in tuple(_sigint_delivered):
        if stale not in _sigint_targets:
            # The request finished while this handler ran.
            _sigint_delivered.pop(stale, None)
    if raise_now:
        raise KeyboardInterrupt


def _request_interrupt(target: str | None) -> None:
    """Deliver an interrupt now, or park it for the request it targets.

    Runs on the reader thread. Without a target id the interrupt applies to
    the newest running request, else to the next queued one; with a target id
    it applies to that request only. A request finishing its post-run repr/drain
    is still interrupted (never parked: parking would hit the NEXT request).
    Interrupts for finished or unknown requests are dropped.
    """
    with _interrupt_lock:
        rid = next(reversed(_running_cells), None) if target is None else target
        task = _running_cells.get(rid) if rid is not None else None
        if task is not None:
            # Active, or in the done-task handoff before _run_guarded's finally:
            # either way the rid still owns the interrupt (parking here would
            # leak it onto the next request); the handler decides delivery.
            _sigint_targets[rid] = next(_interrupt_requests)
        elif _finishing_rid is not None and (target is None or target == _finishing_rid):
            _sigint_targets[_finishing_rid] = next(_interrupt_requests)
        elif target is not None:
            if target in _inflight:
                _pending_interrupts["ids"].add(target)
            return
        elif _inflight:
            _pending_interrupts["any"] = True
            return
        else:
            return
    # SIGINT must land on the main thread, where cells execute. POSIX sends it
    # via signal.pthread_kill; Windows lacks pthread_kill, so _thread.interrupt_main
    # trips the same main-thread _sigint_handler (breaking pure-Python sync cells
    # and the finishing repr/drain while preserving _sigint_targets revalidation
    # and snapshot/restore SIGINT parking). It only sets the pending flag, so a
    # blocking call such as time.sleep breaks only once it returns.
    if hasattr(signal, "pthread_kill"):
        signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)
    else:
        _thread.interrupt_main()
    if _loop is not None:
        # Wake the selector so a cancel scheduled by the handler runs promptly.
        _loop.call_soon_threadsafe(lambda: None)


def _consume_pending_interrupt(rid: str) -> bool:
    """Check-and-clear any interrupt parked for this request."""
    pending = _pending_interrupts["any"] or rid in _pending_interrupts["ids"]
    _pending_interrupts["any"] = False
    _pending_interrupts["ids"].discard(rid)
    return pending


def _consume_handoff_interrupt(rid: str | None = None) -> bool:
    """Check-and-clear an interrupt that landed in the done-task handoff
    (of `rid`, or of any request)."""
    with _interrupt_lock:
        if rid is None:
            pending = bool(_handoff_rids)
            _handoff_rids.clear()
            return pending
        pending = rid in _handoff_rids
        _handoff_rids.discard(rid)
        return pending


def _finish_locked(rid: str) -> None:
    """Drop a finished request; a parked untargeted interrupt survives while others are inflight."""
    global _finishing_rid
    if _finishing_rid == rid:
        _finishing_rid = None
    # An unconsumed handoff interrupt dies with its request (state requests
    # have no cancellable post-run work); it must never hit the next request.
    _handoff_rids.discard(rid)
    _interrupted.discard(rid)
    # The target dies with its request: a later request reusing this id must
    # not match a stale target when a delayed/external SIGINT arrives.
    _sigint_targets.pop(rid, None)
    _sigint_delivered.pop(rid, None)
    _interrupt_raised.pop(rid, None)
    _cancel_resumed.pop(rid, None)
    _inflight.discard(rid)
    _pending_interrupts["ids"].discard(rid)
    if not _inflight:
        _pending_interrupts["any"] = False


def _finish_request(rid: str) -> None:
    with _interrupt_lock:
        _finish_locked(rid)


_RUNTIME_FILE = __file__


def _cell_stack(stack: traceback.StackSummary) -> traceback.StackSummary | None:
    """Frames from the first cell frame on, minus runtime-internal frames.

    Returns None when no cell frame exists (e.g. a compile-time SyntaxError).
    """
    start = next((i for i, f in enumerate(stack) if f.filename.startswith("<cell-")), None)
    if start is None:
        return None
    return traceback.StackSummary.from_list([f for f in stack[start:] if f.filename != _RUNTIME_FILE])


def _safe_str(exc: BaseException) -> str:
    try:
        return str(exc)
    except BaseException:  # noqa: BLE001 - a broken __str__ must not kill the runtime
        return "<exception str() failed>"


def _cap_text(text: str) -> str:
    if len(text) > _RESULT_TEXT_CAP:
        return text[:_RESULT_TEXT_CAP] + _RESULT_TRUNCATION_MARKER
    return text


def _capped_tail(text: str) -> dict[str, Any] | None:
    """The end of a text `_cap_text` cut, and the characters between the
    kept head and that end: `None` when the cap kept the whole text."""
    if len(text) <= _RESULT_TEXT_CAP:
        return None
    tail = text[max(_RESULT_TEXT_CAP, len(text) - _RESULT_TAIL_CHARS) :]
    return {"text": tail, "omitted": len(text) - _RESULT_TEXT_CAP - len(tail)}


def _cap_traceback_lines(
    lines: list[str], number: int | None = None, lost: int = 0
) -> list[str]:
    """Bound the aggregate, not just each entry: an exception chain can carry
    thousands of entries, and per-entry caps alone would still let one error
    event exceed the host's protocol line limit. Keep the newest entries — the
    outermost exception carries the actionable failure — and lead with a
    truncation marker, naming `_out[number].error` when the cell has one."""
    total = sum(len(line) for line in lines)
    if total <= _RESULT_TEXT_CAP:
        return lines
    kept: list[str] = []
    remaining = _RESULT_TEXT_CAP
    for line in reversed(lines):
        if len(line) > remaining:
            if not kept:
                # Never drop the newest entry: it names the raised exception.
                kept.append(line)
            break
        kept.append(line)
        remaining -= len(line)
    kept.reverse()
    where = ""
    if number is not None:
        where = (
            f"; _out[{number}].error also dropped {lost:,} characters"
            if lost else f"; read the whole traceback from _out[{number}].error"
        )
    kept.insert(
        0,
        f"[... traceback truncated: kept the newest {len(kept)} of {len(lines)} entries "
        f"to fit {_RESULT_TEXT_CAP} characters{where} ...]\n",
    )
    return kept


def _error_event(cell_id: str, exc: BaseException, *, full: bool = False) -> dict[str, Any]:
    """Format the failure once. TracebackException caches even a user-defined
    __str__; the record and both wire fields must describe the same error.
    Executions defer capping the traceback until after journal eviction.
    """
    te = traceback.TracebackException.from_exception(exc)
    stack = _cell_stack(te.stack)
    if stack is None:
        # A compile failure still needs its filename, source and caret.
        lines = list(te.format_exception_only())
    else:
        te.stack = stack
        lines = list(te.format())
    return {
        "event": "error",
        "id": cell_id,
        "ename": type(exc).__name__,
        "evalue": _cap_text(str(te)),
        "traceback": lines if full else _cap_traceback_lines([_cap_text(line) for line in lines]),
    }


def _interrupt_event(cell_id: str, exc: BaseException) -> dict[str, Any]:
    """Report a cancelled await-suspended cell as a KeyboardInterrupt."""
    stack = _cell_stack(traceback.extract_tb(exc.__traceback__))
    lines = []
    if stack:
        lines = ["Traceback (most recent call last):\n"]
        lines.extend(stack.format())
    lines.append("KeyboardInterrupt\n")
    return {"event": "error", "id": cell_id, "ename": "KeyboardInterrupt", "evalue": "", "traceback": lines}


def _import_mcp_client(tree: ast.Module) -> None:
    """Make a cell's `import mcp` end on the pre-imported client (`rlm.mcp`).

    Models write it by habit, and it rebound `mcp` to the SDK package of the
    same name: every `mcp.call_tool` after it failed. The SDK is still
    imported, and the client answers for it (`rlm.mcp.__getattr__`), so
    `mcp.ClientSession` and `import mcp.types` keep working.
    `import mcp as sdk` and `from mcp import ...` are left alone.
    """
    if "rlm.mcp" not in sys.modules:
        return
    for node in ast.walk(tree):
        if not isinstance(node, ast.Import):
            continue
        names: list[ast.alias] = []
        for alias in node.names:
            if alias.asname is None and alias.name.partition(".")[0] == "mcp":
                alias.asname = "mcp"
                names += [alias, ast.copy_location(ast.alias("rlm.mcp", "mcp"), alias)]
            else:
                names.append(alias)
        node.names = names


def _compile_cell(code: str, filename: str) -> tuple[list[types.CodeType], bool]:
    """Compile a cell; a trailing expression compiles separately in eval mode."""
    linecache.cache[filename] = (len(code), None, code.splitlines(keepends=True), filename)
    tree = ast.parse(code, filename)
    _import_mcp_client(tree)
    trailing: ast.Expression | None = None
    if tree.body and isinstance(tree.body[-1], ast.Expr):
        trailing = ast.Expression(tree.body.pop().value)
    flags = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
    codes: list[types.CodeType] = []
    if tree.body:
        codes.append(compile(tree, filename, "exec", flags=flags, dont_inherit=True))
    if trailing is not None:
        codes.append(compile(trailing, filename, "eval", flags=flags, dont_inherit=True))
    return codes, trailing is not None


async def _run_codes(codes: list[types.CodeType], ns: dict[str, Any]) -> Any:
    value: Any = None
    for code_obj in codes:
        value = eval(code_obj, ns)  # noqa: S307 - executing the model's cell is the runtime's job
        if code_obj.co_flags & inspect.CO_COROUTINE:
            value = await value
    return value


async def _run_guarded(
    task: asyncio.Task[Any], rid: str, *, full: bool = False
) -> tuple[str, Any, dict[str, Any] | None]:
    """Await a request task; returns (status, value, error event or None)."""
    with _interrupt_lock:
        _interrupted.discard(rid)
        _running_cells[rid] = task
        if _consume_pending_interrupt(rid):
            # Interrupt parked before activation: cancel before the first step.
            _interrupted.add(rid)
            task.cancel()
    try:
        value = await task
        return "ok", value, None
    except asyncio.CancelledError as exc:
        if rid in _interrupted:
            return "error", None, _interrupt_event(rid, exc)
        return "error", None, _error_event(rid, exc, full=full)
    except BaseException as exc:  # noqa: BLE001 - every cell failure becomes an error event
        return "error", None, _error_event(rid, exc, full=full)
    finally:
        with _interrupt_lock:
            global _finishing_rid
            # The rid stays inflight and interrupt-targetable through the
            # post-run repr/drain; the handler closes the window via _finish_request.
            # Set before clearing _running_cells: the lock-free handler must always see
            # the rid in one of the two slots, never a torn in-between state.
            _finishing_rid = rid
            _running_cells.pop(rid, None)


async def _handle_execute(req: dict[str, Any], ns: dict[str, Any]) -> None:
    cell_id = req["id"]
    entry: _Exec | None = req.get("_exec")
    with _interrupt_lock:
        if entry is None:
            # A caller that skipped the request reader (tests): no admission watch.
            entry = _Exec(cell_id)
        elif entry.state != "waiting":
            # Refused or stopped while it waited: its error and done are out.
            return
        entry.state = "running"
        if entry.number is None:
            entry.number = _next_cell_number_locked()
        number = entry.number
        _cell_numbers[number] = cell_id
        _execs[cell_id] = entry
    entry.started.set()
    filename = f"<cell-{number}>"
    outputs.begin(number)
    # `_out` is the kernel's record: a cell that deleted or rebound it gets it
    # back, so the `_out[N]` a result names always reads.
    ns["_out"] = outputs
    execution = _CellExecution(cell_id, number)
    execution_token = _current_cell_execution.set(execution)
    status = "error"
    result_text: str | None = None
    result_full: str | None = None
    error: dict[str, Any] | None = None
    journaled = False
    try:
        try:
            codes, has_trailing = _compile_cell(req["code"], filename)
        except BaseException as exc:  # noqa: BLE001 - a cell that does not compile is that cell's error
            with _interrupt_lock:
                # It never reached _run_guarded: an interrupt parked for it is its own.
                if cell_id in _inflight:
                    _consume_pending_interrupt(cell_id)
                _finish_locked(cell_id)
            error = _error_event(cell_id, exc, full=True)
        else:
            assert _loop is not None
            task = _loop.create_task(_run_codes(codes, ns))
            execution.owner = task
            status, value, error = await _run_guarded(task, cell_id, full=True)
            try:
                if _consume_handoff_interrupt(cell_id) and status == "ok":
                    # SIGINT landed between the task's completion and the finishing
                    # phase: it targeted this request, so cancel its remaining work.
                    status, error = "error", _error_event(cell_id, KeyboardInterrupt(), full=True)
                if status == "ok" and has_trailing and value is not None:
                    try:
                        ns["_"] = value
                        result_full = repr(value)
                    except BaseException as exc:  # noqa: BLE001 - a broken __repr__ is a cell error
                        status, error = "error", _error_event(cell_id, exc, full=True)
                if result_full is not None:
                    result_text = _cap_text(result_full)
                _drain_output()
            except BaseException as exc:  # noqa: BLE001 - an interrupt of the finishing work is this cell's
                status, error = "error", _error_event(cell_id, exc, full=True)
                result_text = result_full = None
            finally:
                # Close the interrupt window before the protocol sends so a
                # handler-raised KeyboardInterrupt can never tear a frame mid-_send.
                _finish_request(cell_id)
        # The record keeps the whole traceback, whatever the event's caps
        # left out (older entries of a long chain, the middle of a long
        # line); when the event cut its last line, the done carries that
        # line's end, where the exception names itself.
        failure_lines = error.get("traceback") if error else None
        error_full = _error_text(error)
        error_tail = _capped_tail(failure_lines[-1]) if failure_lines else None
        # The record settles first: the next cell, started once the host has
        # the done, reads this cell's final status.
        dropped = outputs.finish(number, status, result_full, error_full)
        journaled = True
        done: dict[str, Any] = {"event": "done", "id": cell_id, "status": status, "cell": number}
        result_tail = None if result_full is None else _capped_tail(result_full)
        if execution.handle_tail:
            done["handle_tail"] = True
        if result_tail is not None:
            done["result_tail"] = result_tail
        if error_tail is not None:
            done["error_tail"] = error_tail
        if dropped is None:
            # The record no longer keeps this cell (its total cap): no
            # result may point to `_out[N]`.
            done["unrecorded"] = True
        elif dropped:
            # What `_out[N]` could not keep, so a result never promises it.
            done["dropped"] = dropped
        if result_text is not None:
            _send({"event": "result", "id": cell_id, "text": result_text})
        if error is not None:
            if failure_lines:
                error["traceback"] = _cap_traceback_lines(
                    [_cap_text(line) for line in failure_lines],
                    number if dropped is not None else None,
                    (dropped or {}).get("error", 0),
                )
            _send(error)
        _send(done)
    finally:
        if not journaled:
            outputs.finish(number, "error", None, _error_text(error))
        execution.owner = None
        execution.finished.set()
        with _interrupt_lock:
            _cell_numbers.pop(number, None)
            if _execs.get(cell_id) is entry:
                del _execs[cell_id]
        _current_cell_execution.reset(execution_token)


def _error_text(error: dict[str, Any] | None) -> str | None:
    """An error event as the text `_out[N].error` keeps."""
    if error is None:
        return None
    lines = error.get("traceback") or []
    if lines:
        return "".join(lines)
    evalue = error.get("evalue") or ""
    return f"{error.get('ename')}: {evalue}" if evalue else str(error.get("ename"))


def _drain_output() -> None:
    # Per-stream, and ValueError too: a cell may close sys.stdout/sys.stderr, and
    # flushing a closed file raises ValueError, or rebind them to a flush-less
    # object (AttributeError); neither may kill the serve loop nor skip flushing
    # the other stream.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError, AttributeError):
            pass
    _pump_out.drain()
    _pump_err.drain()


class _SnapshotSizeLimitExceeded(Exception):
    pass


class _CappedWriter:
    def __init__(self, sink: Any, limit: int) -> None:
        self._sink = sink
        self._limit = limit
        self.written = 0

    def write(self, chunk: Any) -> int:
        size = len(chunk)
        if self.written + size > self._limit:
            raise _SnapshotSizeLimitExceeded()
        self._sink.write(chunk)
        self.written += size
        return size


def _read_snapshot_records(fh: Any, max_bytes: int, max_variable_bytes: int) -> dict[str, bytes]:
    """Framing damage is a corrupt snapshot: a restore error, never a partial namespace.
    Length fields are bounds-checked before their reads, so a corrupt header cannot force a huge
    allocation; the writer's own per-record and aggregate caps bound every blob read, so a
    sparse multi-gigabyte file cannot OOM the process either."""
    fh.seek(0, os.SEEK_END)
    size = fh.tell()
    fh.seek(len(_SNAPSHOT_MAGIC))
    records: dict[str, bytes] = {}
    total = 0
    while fh.tell() < size:
        header = fh.read(4)
        if len(header) < 4:
            raise ValueError("truncated snapshot record")
        name_len = int.from_bytes(header, "little")
        if fh.tell() + name_len + 8 > size:
            raise ValueError("truncated snapshot record")
        # The name is bounded by the same aggregate cap as the blobs: a
        # corrupt or sparse snapshot declaring a multi-gigabyte name must
        # fail the cap BEFORE the read allocates it (the same OOM class
        # the blob caps close).
        if name_len > max_bytes:
            raise ValueError("snapshot record name exceeds the aggregate byte cap")
        name = fh.read(name_len)
        raw_len = fh.read(8)
        blob_len = int.from_bytes(raw_len, "little")
        if len(raw_len) < 8 or fh.tell() + blob_len > size:
            raise ValueError("truncated snapshot record")
        total += blob_len
        if total > max_bytes:
            raise ValueError("snapshot payload exceeds the aggregate byte cap")
        if name == _CELL_COUNTER_RECORD_NAME and (blob_len > max_variable_bytes or blob_len > _CELL_COUNTER_RECORD_MAX):
            # The runtime's own counter, written past a cap by an older
            # runtime: skip it unread. Only the numbering continuity goes.
            fh.seek(blob_len, os.SEEK_CUR)
            continue
        if blob_len > max_variable_bytes:
            raise ValueError("snapshot record exceeds the per-variable byte cap")
        blob = fh.read(blob_len)
        if len(blob) < blob_len:
            raise ValueError("truncated snapshot record")
        records[name.decode("utf-8")] = blob
    return records


def _snapshot_state(
    ns: dict[str, Any],
    path: str,
    manifest_path: str,
    max_bytes: int,
    max_variable_bytes: int,
    prune_oversized: bool,
    committed: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    import datetime

    try:
        import dill
    except Exception as err:  # noqa: BLE001 - dill is provisioned by the host, not a hard dep
        return {"error": f"dill unavailable: {err}"}
    dill.settings["recurse"] = True

    saved: list[str] = []
    skipped: list[dict[str, str]] = []
    oversized: list[str] = []
    missing = object()

    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    temps: list[str] = []

    def stage_temp(target: str, mode: str):
        # Unique same-directory temps: a fixed '.tmp' name could alias the other
        # final path (clobbering it) or collide with a concurrent snapshot.
        fd, name = tempfile.mkstemp(
            dir=os.path.dirname(target) or ".", prefix=os.path.basename(target) + ".", suffix=".tmp"
        )
        temps.append(name)
        try:
            return os.fdopen(fd, mode), name
        except BaseException:
            os.close(fd)  # fdopen never took ownership: the raw fd would leak
            raise

    def discard_temps() -> None:
        for stale in temps:
            try:
                os.remove(stale)
            except OSError:
                pass

    # Stage both temps before replacing anything: any failure up to the first
    # replace leaves the previous payload+manifest pair fully intact.
    stage = "write"
    parked: list[int] = []
    handler_installed = False
    previous = None
    try:
        try:
            if max_bytes < len(_SNAPSHOT_MAGIC):
                # Even the header alone busts the cap: keep the committed-payload <= cap invariant.
                return {"error": "write failed: snapshot exceeds aggregate snapshot size cap"}
            fh, tmp = stage_temp(path, "wb")
            with fh:
                # Single pass: each variable is dill-serialized exactly once, streamed
                # into the staged temp. The record header is charged against the aggregate
                # cap up front, so a completed record can never overflow it (no prefix re-dump).
                total = fh.write(_SNAPSHOT_MAGIC)
                for name in list(ns.keys()):
                    if name.startswith("_") or name in _ALWAYS_SKIP:
                        continue
                    value = ns.get(name, missing)
                    if value is missing:
                        # A background thread deleted the name after the key listing.
                        skipped.append({"name": name, "reason": "deleted during snapshot"})
                        continue
                    try:
                        encoded = name.encode("utf-8")
                    except UnicodeEncodeError as err:
                        # A lone-surrogate name (e.g. "\ud800") cannot ride the
                        # v2 record header; skip it like any other unserializable
                        # name instead of failing the whole snapshot.
                        skipped.append({"name": name, "reason": f"{type(err).__name__}: {_safe_str(err)[:200]}"})
                        continue
                    # Record header: 4-byte name length + 8-byte blob length, plus the name itself.
                    budget = max_bytes - total - 12 - len(encoded)
                    # Prune mode measures at the full per-variable cap: only that cap decides
                    # pruned-ness, and the write always re-measures — in-place mutation
                    # defeats any name-based size tracking from an earlier dump.
                    limit = max_variable_bytes if prune_oversized else min(max_variable_bytes, budget)
                    buffer = io.BytesIO()
                    try:
                        dill.dump(value, _CappedWriter(buffer, limit))
                        blob = buffer.getvalue()
                    except _SnapshotSizeLimitExceeded:
                        if not prune_oversized and budget < max_variable_bytes:
                            skipped.append({"name": name, "reason": "exceeds aggregate snapshot size cap"})
                        else:
                            skipped.append({"name": name, "reason": "exceeds per-variable snapshot size cap"})
                            oversized.append(name)
                        continue
                    except Exception as err:  # noqa: BLE001 - one unpicklable name must not abort the snapshot
                        skipped.append({"name": name, "reason": f"{type(err).__name__}: {_safe_str(err)[:200]}"})
                        continue
                    if total + 12 + len(encoded) + len(blob) > max_bytes:
                        # Only reachable in prune mode, where the measurement cap ignores the budget.
                        skipped.append({"name": name, "reason": "exceeds aggregate snapshot size cap"})
                        continue
                    fh.write(len(encoded).to_bytes(4, "little"))
                    fh.write(encoded)
                    fh.write(len(blob).to_bytes(8, "little"))
                    fh.write(blob)
                    total += 12 + len(encoded) + len(blob)
                    saved.append(name)
                # Not a name: never listed as saved, never restored as one,
                # and only in the room the saved names left under both caps
                # (a reader holds every record to both, this one included).
                encoded = _CELL_COUNTER_RECORD.encode()
                blob = pickle.dumps(_cell_counter)
                if len(blob) <= max_variable_bytes and total + 12 + len(encoded) + len(blob) <= max_bytes:
                    fh.write(len(encoded).to_bytes(4, "little"))
                    fh.write(encoded)
                    fh.write(len(blob).to_bytes(8, "little"))
                    fh.write(blob)
                    total += 12 + len(encoded) + len(blob)
                saved.sort()
                pruned = sorted(name for name in oversized if name in ns) if prune_oversized else []
                manifest = {
                    "version": 1,
                    "savedNames": saved,
                    "skipped": skipped,
                    "pruned": pruned,
                    "bytes": total,
                    "pythonVersion": sys.version.split()[0],
                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                }
                stage = "manifest write"
                fh, manifest_tmp = stage_temp(manifest_path, "w")
                with fh:
                    json.dump(manifest, fh)
        except BaseException as err:  # noqa: BLE001 - Exception -> error dict, rest propagates
            if not isinstance(err, Exception):
                raise  # e.g. KeyboardInterrupt: clean up (outer finally), then propagate
            return {"error": f"{stage} failed: {err}"}

        # A SIGINT-raised KeyboardInterrupt anywhere from the first commit through the
        # last cleanup removal would desync payload/manifest/namespace or misreport a
        # committed snapshot: park SIGINT until the end; it is consumed, see below.
        previous = signal.signal(signal.SIGINT, lambda signum, frame: parked.append(signum))
        handler_installed = True
        try:
            os.replace(tmp, path)
        except OSError as err:
            return {"error": f"write failed: {err}"}
        try:
            os.replace(manifest_tmp, manifest_path)
        except OSError as err:
            # Fail before the prune deletions so a bad manifest path never destroys state.
            return {"error": f"manifest write failed: {err}"}
        for name in pruned:
            ns.pop(name, None)
        result = {"saved": saved, "skipped": skipped, "pruned": pruned, "bytes": total}
        # Publish while still parked: a later KeyboardInterrupt into this task finds the committed result (see _handle_state).
        if committed is not None:
            committed.append(result)
    finally:
        # The one guaranteed cleanup point (unique owned names: after a successful
        # commit the renamed temps no longer exist, so this is a no-op). It runs with
        # SIGINT still parked; the nested finally makes the restore the guaranteed
        # last action even when cleanup itself fails.
        try:
            discard_temps()
        finally:
            if handler_installed:
                signal.signal(signal.SIGINT, previous)
                # The parked SIGINT is consumed, not re-raised: with the manifest committed and
                # the namespace pruned, the destructive snapshot has succeeded, and re-raising
                # would misreport it as failed and risk the host discarding the only copy of
                # the pruned variables. The interrupt targeted this now-complete request.
    return result


def _revive_with_live_globals(
    value: Any,
    ns: dict[str, Any],
    backfill: list[tuple[str, Any]] | None = None,
    memo: dict[int, Any] | None = None,
) -> Any:
    """Rebind restored __main__ callables onto the live namespace, collecting
    names their saved globals carry but ns lacks as backfill for the caller
    to apply at commit (live ns values always win)."""
    import functools

    if memo is None:
        memo = {}
    if id(value) in memo:
        return memo[id(value)]

    def revive(dep: Any) -> Any:
        return _revive_with_live_globals(dep, ns, backfill, memo)

    if isinstance(value, functools.partial):
        # No placeholder memo entry: a partial is immutable, so it could never be patched;
        # every cycle passes through a function, which is memoized before recursing.
        rebuilt = revive(value.func)
        changed = rebuilt is not value.func
        args = []
        keywords = {}
        for arg in value.args:
            revived = revive(arg)
            changed = changed or revived is not arg
            args.append(revived)
        for key, arg in value.keywords.items():
            revived = revive(arg)
            changed = changed or revived is not arg
            keywords[key] = revived
        if not changed:
            # An unchanged partial still carries its original attributes:
            # __main__ callables there would keep frozen snapshot globals, so
            # revive them in place. Memoize first — an attribute can cycle
            # back to this partial.
            memo[id(value)] = value
            value.__dict__.update({key: revive(attr) for key, attr in value.__dict__.items()})
            return value
        rebuilt_partial = functools.partial(rebuilt, *args, **keywords)
        # Memoize before the attribute walk: attributes can hold the partial
        # itself (a self-cycle or mutual partials), and unlike the function
        # branch below there is no outer memo entry yet. Once set, the
        # not-changed fast path also returns the rebuilt one.
        memo[id(value)] = rebuilt_partial
        rebuilt_partial.__dict__.update({key: revive(attr) for key, attr in value.__dict__.items()})
        return rebuilt_partial
    atoms = (int, float, str, bytes, bool, type(None))
    # dill loads __main__.__dict__ by reference, so a saved globals() IS the live ns: never walk it.
    if value is ns:
        return value
    if isinstance(value, (list, dict, set)):
        # Memoized before recursing and revived in place: cycles and identity come for free.
        # Skipping atoms keeps the walk over million-element containers near dill.loads cost.
        memo[id(value)] = value
        if isinstance(value, set):
            # Iterate a snapshot: discard+add during iteration would skip members.
            for item in list(value):
                revived = item if type(item) in atoms else revive(item)
                if revived is not item:
                    value.discard(item)
                    value.add(revived)
        elif isinstance(value, list):
            for key, item in enumerate(value):
                revived = item if type(item) in atoms else revive(item)
                if revived is not item:
                    value[key] = revived
        else:
            # Keys can be __main__ callables too: revive them, or lookups
            # through the dict keep observing frozen globals. The snapshot
            # tolerates the delete+reinsert a rebuilt key needs.
            for key, item in list(value.items()):
                revived = item if type(item) in atoms else revive(item)
                revived_key = key if type(key) in atoms else revive(key)
                if revived_key is not key:
                    del value[key]
                    value[revived_key] = revived
                elif revived is not item:
                    value[key] = revived
        return value
    if type(value) is tuple:
        items = tuple(item if type(item) in atoms else revive(item) for item in value)
        if all(new is old for new, old in zip(items, value)):
            items = value
        return memo.setdefault(id(value), items)
    if type(value) is frozenset:
        # Immutable: rebuild when any member revived (identity equality makes
        # the comparison exact — a rebuilt function never equals the original).
        items = frozenset(item if type(item) in atoms else revive(item) for item in value)
        if items == value:
            items = value
        return memo.setdefault(id(value), items)
    if not isinstance(value, types.FunctionType) or value.__module__ != "__main__" or value.__globals__ is ns:
        return value
    # Defaults and cell contents are revived only after the rebound function is memoized, so a
    # function reachable from its own defaults or closure resolves to it. Cells are revived in
    # place: holders this walk never sees (attribute-held siblings) must keep sharing them.
    rebound = types.FunctionType(value.__code__, ns, value.__name__, None, value.__closure__)
    memo[id(value)] = rebound
    if backfill is not None:
        for name, dep in value.__globals__.items():
            # Snapshots never save _-prefixed or skip-listed names; backfill must not smuggle them past that policy.
            if name in ns or name.startswith("_") or name in _ALWAYS_SKIP or name in _RESTORE_SKIP:
                continue
            backfill.append((name, revive(dep)))
    if value.__defaults__:
        rebound.__defaults__ = tuple(revive(dep) for dep in value.__defaults__)
    if value.__kwdefaults__:
        rebound.__kwdefaults__ = {key: revive(dep) for key, dep in value.__kwdefaults__.items()}
    for cell in value.__closure__ or ():
        if id(cell) in memo:
            continue
        memo[id(cell)] = cell
        try:
            contents = cell.cell_contents
        except ValueError:
            continue
        cell.cell_contents = revive(contents)
    rebound.__doc__ = value.__doc__
    rebound.__dict__.update({key: revive(attr) for key, attr in value.__dict__.items()})
    rebound.__annotations__ = value.__annotations__
    rebound.__qualname__ = value.__qualname__
    rebound.__module__ = value.__module__
    # PEP 695 generics carry their type params here on 3.12+; plain 3.11
    # functions lack the attribute entirely, hence the getattr guard.
    params = getattr(value, "__type_params__", None)
    if params is not None:
        rebound.__type_params__ = params
    return rebound


def _restore_state(
    ns: dict[str, Any],
    path: str,
    committed: list[dict[str, Any]] | None = None,
    max_bytes: int | None = None,
    max_variable_bytes: int | None = None,
) -> dict[str, Any]:
    if not os.path.exists(path):
        return {"restored": [], "failed": [], "reason": "snapshot not found"}
    try:
        import dill
    except Exception as err:  # noqa: BLE001
        return {"error": f"dill unavailable: {err}"}
    saved_globals: list[dict[str, Any]] = []
    unhook = _hook_restore_unpickling(dill, ns, saved_globals)
    try:
        if not getattr(unhook, "guards_files", False):
            # Without the hook a saved file handle reopens with its saved mode:
            # "w" would truncate the user's file. Refuse rather than risk it.
            return {"error": f"dill {getattr(dill, '__version__', '?')} lacks the file-handle rebuilder a safe restore needs"}
        return _restore_loaded(ns, path, committed, max_bytes, max_variable_bytes, dill, saved_globals)
    finally:
        unhook()


class _RestoredFileStub(io.IOBase):
    """Closed placeholder for a file handle that a snapshot restore revived.

    Keeps the saved name and mode for inspection; read, write and the other
    I/O calls raise ValueError("I/O operation on closed file.") like any
    closed file. It never touches the path it names.
    """

    def __init__(self, name: Any, mode: Any) -> None:
        super().__init__()
        self.name = name
        self.mode = mode
        self.close()

    def read(self, size: int = -1) -> Any:
        self._checkClosed()

    def write(self, data: Any) -> Any:
        self._checkClosed()

    def __repr__(self) -> str:
        return f"<closed file {self.name!r} mode={self.mode!r} (restored from snapshot)>"


def _restored_filehandle(name: Any, mode: Any, *args: Any) -> Any:
    """dill's file-handle rebuilder for a restore: it never opens anything.

    dill saves a file object as _create_filehandle(name, mode, ...), and its
    revival reopens name with the saved mode: "w"/"w+" truncate the user's
    file (even for a handle that was closed when saved), "x" fails when the
    file exists and creates it when it does not, and a pipe/socket-backed file
    comes back as its raw fd NUMBER, which reopening and closing kills for
    whatever owns that fd now (e.g. the event loop's self-pipe). Raw fd
    records fail just that name; path records revive as a closed stub; the
    standard streams revive as dill revives them, with no file opened.
    """
    if isinstance(name, int):
        raise pickle.UnpicklingError(f"refusing to reopen raw file descriptor {name} from a snapshot")
    standard = {"<stdin>": sys.__stdin__, "<stdout>": sys.__stdout__, "<stderr>": sys.__stderr__}
    if isinstance(name, str) and name in standard:
        return standard[name]
    return _RestoredFileStub(name, mode)


def _resume_cell_numbering(blob: Any) -> None:
    """Number the next cells after the saved kernel's last one."""
    global _cell_counter
    try:
        saved = pickle.loads(blob) if isinstance(blob, bytes) else blob
    except Exception:  # noqa: BLE001 - a damaged counter only loses the continuity
        return
    if isinstance(saved, int) and not isinstance(saved, bool):
        with _interrupt_lock:
            _cell_counter = max(_cell_counter, saved)


def _hook_restore_unpickling(dill: Any, ns: dict[str, Any], saved_globals: list[dict[str, Any]]) -> Callable[[], None]:
    """Patch dill's rebuilders for the restore's unpickling; returns the undo.

    No file handle reopens (see `_restored_filehandle`).

    Every lock revives free: dill rebuilds an RLock nobody held as one that
    can never be acquired again (owner 0 still takes it), and a lock held at
    the snapshot would stay held by a thread of the dead process.

    Every __main__ function revives onto the live namespace, wherever it sits
    (a bound method, a slot, a library object no walk reaches); the globals
    it was saved with go to `saved_globals` for the backfill. Without these
    hooks (a dill that renamed them) the restore walk rebinds what it reaches."""
    impl = getattr(dill, "_dill", None)
    originals: dict[str, Any] = {}
    if callable(getattr(impl, "_create_filehandle", None)):
        originals["_create_filehandle"] = impl._create_filehandle
        impl._create_filehandle = _restored_filehandle
    names = ("_create_lock", "_create_rlock", "_create_function")
    if all(callable(getattr(impl, name, None)) for name in names):
        originals.update({name: getattr(impl, name) for name in names})
        create_function = originals["_create_function"]

        def create_live_function(fcode: Any, fglobals: Any, *args: Any, **kwargs: Any) -> Any:
            # dill fills the saved globals into this dict after the function exists.
            if isinstance(fglobals, dict) and fglobals is not ns and fglobals.get("__name__") == "__main__":
                saved_globals.append(fglobals)
                fglobals = ns
            return create_function(fcode, fglobals, *args, **kwargs)

        impl._create_lock = lambda *_args: threading.Lock()
        impl._create_rlock = lambda *_args: threading.RLock()
        impl._create_function = create_live_function

    def undo() -> None:
        for name, original in originals.items():
            setattr(impl, name, original)

    # Whether no saved file handle can reopen during this restore.
    undo.guards_files = "_create_filehandle" in originals  # type: ignore[attr-defined]
    return undo


def _restore_loaded(
    ns: dict[str, Any],
    path: str,
    committed: list[dict[str, Any]] | None,
    max_bytes: int | None,
    max_variable_bytes: int | None,
    dill: Any,
    saved_globals: list[dict[str, Any]],
) -> dict[str, Any]:
    try:
        with open(path, "rb") as fh:
            if fh.read(len(_SNAPSHOT_MAGIC)) == _SNAPSHOT_MAGIC:
                payload = _read_snapshot_records(
                    fh,
                    max_bytes if max_bytes is not None else DEFAULT_SNAPSHOT_MAX_BYTES,
                    (
                        max_variable_bytes
                        if max_variable_bytes is not None
                        else DEFAULT_SNAPSHOT_MAX_VARIABLE_BYTES
                    ),
                )
            else:
                # Legacy: one dill-pickled dict; old snapshot files must keep restoring.
                fh.seek(0)
                payload = dill.load(fh)
    except Exception as err:  # noqa: BLE001 - a corrupt snapshot yields an empty restore
        return {"error": f"load failed: {_safe_str(err)}"}
    if not isinstance(payload, dict):
        return {"error": "corrupt snapshot: not a dict"}

    staged: dict[str, Any] = {}
    # Per name: the saved globals its functions carried that ns lacks.
    saved_backfill: dict[str, list[tuple[str, Any]]] = {}
    failed: list[dict[str, str]] = []
    for name, blob in payload.items():
        if name in _RESTORE_SKIP:
            continue
        if name == _CELL_COUNTER_RECORD:
            _resume_cell_numbering(blob)
            continue
        saved_globals.clear()
        try:
            staged[name] = dill.loads(blob)
        except Exception as err:  # noqa: BLE001 - revive every other name regardless
            failed.append({"name": name, "reason": f"{type(err).__name__}: {_safe_str(err)[:200]}"})
            continue
        saved_backfill[name] = [
            (dep_name, dep)
            for fglobals in saved_globals
            for dep_name, dep in fglobals.items()
            # Snapshots never save _-prefixed or skip-listed names; backfill must not smuggle them past that policy.
            if not (dep_name in ns or dep_name.startswith("_") or dep_name in _ALWAYS_SKIP or dep_name in _RESTORE_SKIP)
        ]
    # Revive every staged name before parking: a failure must never abort the
    # apply halfway and leave the namespace half old, half new.
    prepared: dict[str, Any] = {}
    backfill: list[tuple[str, Any]] = []
    revive_failed: list[dict[str, str]] = []
    for name, value in staged.items():
        # The backfill entries a name's revival produced merge only if THAT
        # name revives: a failed revival adds nothing (its saved globals
        # would partially restore state the failure report says failed).
        name_backfill: list[tuple[str, Any]] = list(saved_backfill.get(name, ()))
        try:
            prepared[name] = _revive_with_live_globals(value, ns, name_backfill)
        except Exception as err:  # noqa: BLE001 - one broken revival must not abort the restore
            revive_failed.append({"name": name, "reason": f"{type(err).__name__}: {_safe_str(err)[:200]}"})
            continue
        backfill.extend(name_backfill)
    result = {"restored": sorted(prepared), "failed": failed + revive_failed}
    # Park SIGINT across the whole apply so it is all-or-nothing; the parked interrupt is consumed by the commit (as in snapshot).
    previous = signal.signal(signal.SIGINT, lambda signum, frame: None)
    try:
        for name, value in prepared.items():
            ns[name] = value
        for name, value in backfill:
            # prepared names already sit in ns here: a restored value always beats backfill.
            if name not in ns:
                ns[name] = value
        # Publish while still parked: a later KeyboardInterrupt into this task finds the committed result (see _handle_state).
        if committed is not None:
            committed.append(result)
    finally:
        signal.signal(signal.SIGINT, previous)
    return result


# The runtime's own sources: its tasks, threads and callbacks (the request
# reader, the pumps, bash(), MCP) never change the user namespace.
_RUNTIME_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep


def _foreign_code(code: Any) -> bool:
    filename = getattr(code, "co_filename", None)
    return not (isinstance(filename, str) and os.path.abspath(filename).startswith(_RUNTIME_DIR))


def _user_background_work() -> bool:
    """Whether code a cell started can still change the namespace with no cell
    settling: a pending task, a queued loop callback or a live thread that is
    not the runtime's own. Unknown shapes count as user work: a false alarm
    costs the host one re-dump, a miss lets it replay a stale snapshot."""
    import functools

    with _interrupt_lock:
        # A cell still running can change the namespace at its next await.
        if any(entry.state == "running" for entry in _execs.values()):
            return True
    if _loop is not None:
        for task in asyncio.all_tasks(_loop):
            coro = task.get_coro()
            if not task.done() and _foreign_code(getattr(coro, "cr_code", None) or getattr(coro, "gi_code", None)):
                return True
        for handle in [*getattr(_loop, "_ready", ()), *getattr(_loop, "_scheduled", ())]:
            callback = getattr(handle, "_callback", None)
            if isinstance(callback, _CellCallback):
                callback = callback.callback
            while isinstance(callback, functools.partial):
                callback = callback.func
            # Task steps and asyncio's own wake-ups belong to the tasks checked above.
            module = getattr(callback, "__module__", None) or ""
            if (
                handle.cancelled()
                or isinstance(getattr(callback, "__self__", None), asyncio.Future)
                or module == "asyncio"
                or module.startswith("asyncio.")
            ):
                continue
            if _foreign_code(getattr(callback, "__code__", None)):
                return True
    for thread in threading.enumerate():
        if thread is threading.current_thread() or thread is threading.main_thread():
            continue
        target = getattr(thread, "_target", None)
        run = target if target is not None else type(thread).run
        if _foreign_code(getattr(run, "__code__", None)):
            return True
    return False


async def _handle_state(req: dict[str, Any], ns: dict[str, Any]) -> None:
    """Run snapshot/restore as an interruptible task and reply in the done event."""
    rid = req["id"]
    committed: list[dict[str, Any]] = []

    async def run() -> dict[str, Any]:
        if req["type"] == "snapshot":
            prune = req.get("prune_oversized", False)
            if not isinstance(prune, bool):
                return {"error": "prune_oversized must be a boolean"}
            for field in ("max_bytes", "max_variable_bytes"):
                # Any present value must be a non-negative int; a JSON null is not a valid way to ask
                # for the default, and a negative cap would prune every user variable from ns.
                if field in req and (
                    isinstance(req[field], bool) or not isinstance(req[field], int) or req[field] < 0
                ):
                    return {"error": f"{field} must be a non-negative integer"}
            # realpath resolves symlinks, so aliased paths cannot silently clobber the payload.
            if os.path.realpath(req["path"]) == os.path.realpath(req["manifest_path"]):
                return {"error": "path and manifest_path must differ"}
            # Checked on both sides of the dump: a thread can mutate while it runs.
            background = _user_background_work()
            result = _snapshot_state(
                ns,
                req["path"],
                req["manifest_path"],
                req.get("max_bytes", DEFAULT_SNAPSHOT_MAX_BYTES),
                req.get("max_variable_bytes", DEFAULT_SNAPSHOT_MAX_VARIABLE_BYTES),
                prune,
                committed,
            )
            if "error" not in result:
                result["background"] = background or _user_background_work()
            return result
        with _interrupt_lock:
            running = any(entry.state == "running" for entry in _execs.values())
        if running:
            # A cell waiting at an await would resume on a namespace swapped under it.
            return {"error": "a cell is running: a restore needs an idle kernel"}
        return _restore_state(
            ns,
            req["path"],
            committed,
            req.get("max_bytes", DEFAULT_SNAPSHOT_MAX_BYTES),
            req.get("max_variable_bytes", DEFAULT_SNAPSHOT_MAX_VARIABLE_BYTES),
        )

    assert _loop is not None
    task = _loop.create_task(run())
    outcome: tuple[str, Any, dict[str, Any] | None] | None = None
    try:
        outcome = await _run_guarded(task, rid)
        interrupted = rid in _interrupted
        _finish_request(rid)  # no post-run repr/drain: close the interrupt window now
    except KeyboardInterrupt:
        # A finishing-targeted SIGINT can raise anywhere between _run_guarded's
        # finally publishing _finishing_rid and _finish_request clearing it; the
        # handler only raises once _finishing_rid is set, so the task is already
        # complete (destructively so for a pruning snapshot). Consume the
        # interrupt and report the task's real outcome; escaping to the backstop
        # would misreport a committed snapshot as failed.
        interrupted = rid in _interrupted
        _finish_request(rid)
        if outcome is None:
            # The KeyboardInterrupt pre-empted _run_guarded's return: recover
            # the completed task's outcome with _run_guarded's failure mapping.
            try:
                outcome = ("ok", task.result(), None)
            except asyncio.CancelledError as exc:
                event = _interrupt_event(rid, exc) if interrupted else _error_event(rid, exc)
                outcome = ("error", None, event)
            except BaseException as exc:  # noqa: BLE001 - every request failure becomes an error event
                outcome = ("error", None, _error_event(rid, exc))
    status, result, error = outcome
    if (
        committed
        and interrupted
        and error is not None
        and error.get("ename") == "KeyboardInterrupt"
    ):
        # Recover only a protocol interrupt that landed after the commit; a user KeyboardInterrupt keeps interrupted reporting.
        status, result, error = "ok", committed[0], None
    if status != "ok":
        reason = "interrupted" if error and error.get("ename") == "KeyboardInterrupt" else (
            f"{error.get('ename')}: {error.get('evalue')}" if error else "failed"
        )
        _send({"event": "done", "id": rid, "status": "error", "reason": reason})
        return
    if "error" in result:
        _send({"event": "done", "id": rid, "status": "error", "reason": result["error"]})
        return
    if req["type"] == "snapshot":
        global _last_snapshot_target
        _last_snapshot_target = {
            "path": req["path"],
            "manifest_path": req["manifest_path"],
            "max_bytes": req.get("max_bytes", DEFAULT_SNAPSHOT_MAX_BYTES),
            "max_variable_bytes": req.get("max_variable_bytes", DEFAULT_SNAPSHOT_MAX_VARIABLE_BYTES),
        }
    _send({"event": "done", "id": rid, "status": "ok", **result})


def _flush_final_snapshot(ns: dict[str, Any]) -> None:
    """EOF-only best-effort final snapshot before exit.

    The host died without a graceful dispose (crash, SIGKILL, worker exit
    path that skipped `shutdown`), so its debounced snapshots stop at the
    last one. Flush the current namespace to the last-known target so a
    resume revives state up to the EOF instead of up to the debounce.
    Atomic staging (temp + rename) means an interrupted flush leaves the
    previous payload intact, never a torn one.
    """
    target = _last_snapshot_target
    if target is None:
        return
    try:
        _snapshot_state(
            ns,
            target["path"],
            target["manifest_path"],
            target["max_bytes"],
            target["max_variable_bytes"],
            False,
            None,
        )
    except BaseException:  # noqa: BLE001 - never block or crash the shutdown path
        pass


def _list_names(ns: dict[str, Any]) -> list[str]:
    """User-defined top-level names, filtered like the snapshot."""
    # Non-string keys (globals()[1] = 1) are not user-listable names.
    return sorted(
        name for name in ns if isinstance(name, str) and not name.startswith("_") and name not in _ALWAYS_SKIP
    )


async def _handle_list_names(req: dict[str, Any], ns: dict[str, Any]) -> None:
    _send({"event": "done", "id": req["id"], "status": "ok", "names": _list_names(ns)})


async def _handle_mcp_status(req: dict[str, Any], ns: dict[str, Any]) -> None:
    from . import mcp as mcp_mod

    servers = req.get("servers")
    if not isinstance(servers, list) or not all(isinstance(name, str) for name in servers):
        raise ValueError("mcp_status requires a list of server names")
    timeout_ms = req.get("timeout_ms", 10_000)
    if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, (int, float)) or timeout_ms <= 0:
        raise ValueError("mcp_status timeout_ms must be a positive number")
    connections = await mcp_mod.status(servers, float(timeout_ms))
    _send({"event": "done", "id": req["id"], "status": "ok", "connections": connections})


async def _handle_request(
    handler: Callable[[dict[str, Any], dict[str, Any]], Awaitable[None]],
    req: dict[str, Any],
    ns: dict[str, Any],
) -> None:
    # Backstop: one broken request (e.g. RecursionError in compile) fails alone, never the serve loop.
    try:
        await handler(req, ns)
    except BaseException as exc:  # noqa: BLE001 - any per-request failure becomes error+done
        rid = req["id"]
        with _interrupt_lock:
            # Only a still-inflight request (never reached _run_guarded, e.g. compile
            # failure) owns a parked interrupt; after _run_guarded finished it, a parked
            # "any" belongs to the next request and must survive.
            if rid in _inflight:
                _consume_pending_interrupt(rid)
            _finish_locked(rid)
        _send(_error_event(rid, exc))
        _send({"event": "done", "id": rid, "status": "error"})


async def _mcp_status_lane(req: dict[str, Any], ns: dict[str, Any]) -> None:
    """One dedicated-lane `mcp_status` request.

    The failure shape mirrors `_handle_request`'s backstop (one broken
    request fails alone, never the lane, never the serve loop); a
    shutdown cancellation is silent by design — the host is already
    tearing the kernel down and owns the deadline.
    """
    try:
        await _handle_mcp_status(req, ns)
    except asyncio.CancelledError:
        raise
    except BaseException as exc:  # noqa: BLE001 - one broken lane request fails alone
        rid = req["id"]
        try:
            _send(_error_event(rid, exc))
            _send({"event": "done", "id": rid, "status": "error"})
        except BaseException:
            pass


def _spawn_mcp_status_lane(req: dict[str, Any], ns: dict[str, Any]) -> None:
    """Hand one `mcp_status` request to the dedicated lane.

    `mcp_status` opens and lists the configured generic servers (the eager
    background settle and the connections view both ride it), and a slow or
    unreachable server can hold it for the whole per-server timeout. Awaiting
    it inline on the execution queue would park the user's first python cell
    behind a server handshake that no cell asked for (finding: the eager
    settle must never contend with the user's first-turn path; the join point
    stays at first use through the registry's per-server locks). The lane task
    runs on the same loop (the registry dispatch joins concurrent listings
    and an early user call onto the same in-flight open), so ordering between
    cells is untouched — only status work stops occupying the cell queue.
    """
    task = asyncio.get_running_loop().create_task(_mcp_status_lane(req, ns))
    _mcp_status_tasks.add(task)
    task.add_done_callback(_mcp_status_tasks.discard)


async def _serve(queue: asyncio.Queue[dict[str, Any]], ns: dict[str, Any]) -> None:
    while True:
        req = await queue.get()
        # A cell (or a snapshot-restored prior handler) may have rebound SIGINT; the
        # protocol handler must own it before each request. Mid-cell rebinds remain
        # that cell's own problem for that cell only.
        signal.signal(signal.SIGINT, _sigint_handler)
        rtype = req.get("type")
        if rtype == "shutdown":
            rid = req.get("id")
            # Captured before any await: a cell that settles during the waits
            # below leaves `_cell_tasks` but still needs the second flush.
            cells = set(_cell_tasks)
            if req.get("eof"):
                # Host stdin closed without a shutdown request: the host
                # process is gone, so this is the last chance to persist.
                _flush_final_snapshot(ns)
            # The dedicated MCP status lane goes first: a still-listing
            # server is cancelled (bounded, silent) so the registry close
            # below cannot race an in-flight open under the host's 5s
            # shutdown deadline.
            if _mcp_status_tasks:
                for task in list(_mcp_status_tasks):
                    task.cancel()
                await asyncio.wait(set(_mcp_status_tasks), timeout=1.0)
                _mcp_status_tasks.clear()
            # A cell still running at shutdown gets a short grace (a cell
            # whose host request just failed finishes with that error), then
            # its handler reports the cancellation as its error and done.
            if cells:
                await asyncio.wait(cells, timeout=0.5)
                if _cell_tasks:
                    for task in list(_cell_tasks):
                        task.cancel()
                    await asyncio.wait(set(_cell_tasks), timeout=0.5)
                if req.get("eof"):
                    # The first flush ran before these cells settled; it stays
                    # first because the owner watchdog may exit at any moment.
                    # Persist the settled cells' last writes too.
                    _flush_final_snapshot(ns)
            # MCP children must close before the loop dies; close() is internally bounded under the host's 5s deadline.
            mcp_mod = sys.modules.get("rlm.mcp")
            if mcp_mod is not None:
                try:
                    await mcp_mod.close()
                except BaseException as exc:
                    print(f"MCP shutdown failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            # Kill live bash children now; atexit would wait on parked executor threads.
            _kill_live_handles()
            if isinstance(rid, str):
                _send({"event": "done", "id": rid, "status": "ok"})
            return
        if rtype == "execute":
            # A task, not an inline await: a new cell may start while a
            # backgrounded one waits at an await point. The host admits a
            # second execute only beside a backgrounded cell.
            task = asyncio.get_running_loop().create_task(_handle_request(_handle_execute, req, ns))
            _cell_tasks.add(task)
            _wrapper_rids[task] = req["id"]
            task.add_done_callback(_cell_tasks.discard)
        elif rtype in ("snapshot", "restore"):
            await _handle_request(_handle_state, req, ns)
        elif rtype == "list_names":
            await _handle_request(_handle_list_names, req, ns)
        elif rtype == "mcp_status":
            # The dedicated lane (see `_spawn_mcp_status_lane`): status/open
            # work never occupies the execution queue.
            _spawn_mcp_status_lane(req, ns)


def _handle_bash_activity(req: dict[str, Any]) -> None:
    """Out-of-band: a running cell must not block inspection or cancellation."""
    from .bash import activity_request

    rid = req["id"]
    try:
        response = activity_request(req["action"], req.get("activityId"), req.get("lines", 50))
        frame = {"event": "done", "id": rid, "status": "ok", **response}
        _cap_bash_activity_frame(frame)
        _send(frame)
    except (KeyError, ValueError) as exc:
        _send({"event": "done", "id": rid, "status": "error", "reason": str(exc)})


def _handle_variables(req: dict[str, Any]) -> None:
    """Out-of-band, on a thread of its own: the panel's list of variables
    (`variables`) or one value's preview (`variable_preview`). A list reads
    only names, types and sizes; a value is formatted only between cells,
    and a slow `__repr__` must not hold up the request reader."""
    from .variables import describe, lookup, preview

    rid = req["id"]
    try:
        if _user_ns is None:
            raise RuntimeError("The kernel is not serving")
        if req["type"] == "variables":
            response: dict[str, Any] = {"variables": describe(_user_ns, _ALWAYS_SKIP)}
        else:
            with _interrupt_lock:
                busy = bool(_inflight)
            if busy:
                raise RuntimeError("busy")
            response = preview(lookup(_user_ns, _ALWAYS_SKIP, req["name"]))
    except Exception as exc:  # noqa: BLE001 - every failure is this request's answer
        reason = exc.args[0] if exc.args and isinstance(exc.args[0], str) else type(exc).__name__
        _send({"event": "done", "id": rid, "status": "error", "reason": reason[:300]})
        return
    _send({"event": "done", "id": rid, "status": "ok", **response})


def _handle_cells(rid: str, reserve: list[str]) -> None:
    """Out-of-band, on the reader thread: the cells' numbers by request id
    (`cells`), the execute requests still waiting to start (`waiting`), whose
    code holds the loop thread (`loop`, see `_loop_holder`; `null` while the
    loop waits for events), and the interrupted cells whose cancel the loop
    has not delivered yet (`cancel_pending`): the host tells a cell that
    ignores its interrupt from one that waits for another cell to let go of
    the loop; `probe` tells whether the loop made progress since an earlier
    `cells` (it ran that request's probe). `dropped` gives, by request id,
    what the record (`_out[N]`) of a numbered cell lost so far, and
    `unrecorded` the numbered cells it no longer keeps: a partial result
    never promises more than `_out` holds.

    `reserve` names requests whose number the host is about to show: one
    still waiting gets its number now, the one it runs under.
    """
    reserved: list[int] = []
    with _interrupt_lock:
        for request in reserve:
            entry = _execs.get(request)
            if entry is not None and entry.state == "waiting" and entry.number is None:
                entry.number = _next_cell_number_locked()
                _cell_numbers[entry.number] = request
                reserved.append(entry.number)
        cells = {request: number for number, request in _cell_numbers.items()}
        waiting = sorted(request for request, entry in _execs.items() if entry.state == "waiting")
        interrupted = [(request, task) for request, task in _running_cells.items() if request in _interrupted]
    for number in reserved:
        outputs.begin(number, "waiting")
    pending: list[str] = []
    delivered: list[str] = []
    for request, task in interrupted:
        try:
            # A synchronous finally may be blocking the very step woken by
            # cancel: the callback queued behind it cannot acknowledge yet.
            running = asyncio.current_task(_loop) if _loop is not None else None
            stepping = (
                running is not None
                and (running is task or _live_owner(_task_owners.get(running)) == request)
                and running.cancelling() > 0
            )
            token = _sigint_targets[request]
            # A raise in this cell (including its child or callback) is
            # positive delivery in its own right. Only the asynchronous
            # path needs confirmation through the cancelled waiter chain.
            taken = _interrupt_raised.get(request) == token or (
                (stepping or _cancel_resumed.get(request) == token) and not _cancel_undelivered(task)
            )
        except Exception:  # noqa: BLE001 - a race or unknown waiter is not proof
            taken = False
        (delivered if taken else pending).append(request)
    finishing = _finishing_rid
    if finishing is not None and finishing in _interrupt_raised:
        delivered.append(finishing)
    dropped: dict[str, dict[str, int]] = {}
    unrecorded: list[str] = []
    for request, number in cells.items():
        losses = outputs.losses(number)
        if losses is None:
            unrecorded.append(request)
        elif losses:
            dropped[request] = losses
    # Read before the probe goes: sending it wakes the loop.
    holder = _loop_holder()
    # The loop made progress since an earlier `cells` once it ran that
    # request's probe: `seen` is the last probe it ran, `sent` this one's.
    seen = _loop_probe_seen
    sent = _send_loop_probe()
    reply: dict[str, Any] = {
        "event": "done",
        "id": rid,
        "status": "ok",
        "cells": cells,
        "waiting": waiting,
        "loop": holder,
        "cancel_pending": pending,
        "interrupt_delivered": delivered,
        "records": outputs.records(),
        "probe": {"sent": sent, "seen": seen},
    }
    if dropped:
        reply["dropped"] = dropped
    if unrecorded:
        reply["unrecorded"] = sorted(unrecorded)
    _send(reply)


def _cap_bash_activity_frame(frame: dict[str, Any]) -> None:
    """Keep the serialized response under the 16 KiB wire cap.

    json escaping can expand one character to six bytes (uXXXX-style), so
    the byte slices in `activity_request` cannot bound the frame alone. Trim
    from the oldest end: a tail keeps its newest lines, a list keeps its
    newest rows.
    """
    from .bash import _cap_activity_rows, _cap_tail_text

    tail = frame.get("tail")
    if isinstance(tail, str):
        frame["tail"] = _cap_tail_text(frame, tail)
        return
    rows = frame.get("activities")
    if isinstance(rows, list):
        _cap_activity_rows(frame, rows)



_REQUIRED_FIELDS = {
    "execute": ("id", "code"),
    "snapshot": ("id", "path", "manifest_path"),
    "restore": ("id", "path"),
    "list_names": ("id",),
    # mcp_status's server list is a JSON array, so only its id is a
    # string-required field; the handler validates the list itself.
    "mcp_status": ("id",),
    "bash_activity": ("id", "action"),
    "variables": ("id",),
    "variable_preview": ("id", "name"),
    "cells": ("id",),
    "shutdown": (),
}


def _protocol_error(message: str) -> None:
    _send({"event": "error", "id": None, "ename": "ProtocolError", "evalue": message, "traceback": []})


def _handle_request_line(raw: bytes, queue: asyncio.Queue[dict[str, Any]]) -> None:
    assert _loop is not None
    req = json.loads(raw)
    if not isinstance(req, dict):
        raise ValueError("request is not a JSON object")
    rtype = req.get("type")
    if rtype == "interrupt":
        if "id" in req and not isinstance(req["id"], str):
            _protocol_error("interrupt request id must be a string")
            return
        _request_interrupt(req.get("id"))
        return
    if rtype == "host_reply":
        # Bypass the FIFO queue: the awaiting cell IS the in-flight
        # execute, so a queued reply would deadlock behind it.
        rid = req.get("id")
        data = req.get("data")
        if isinstance(rid, str) and isinstance(data, dict):
            _resolve_host_reply(rid, data)
        else:
            _protocol_error("host_reply request needs string id and dict data")
        return
    if not isinstance(rtype, str) or rtype not in _REQUIRED_FIELDS:
        _protocol_error(f"unknown request type: {rtype!r}")
        return
    missing = [f for f in _REQUIRED_FIELDS[rtype] if not isinstance(req.get(f), str)]
    if missing:
        _protocol_error(f"{rtype} request needs string fields: {', '.join(missing)}")
        return
    if rtype == "bash_activity":
        if req["action"] not in ("list", "tail", "kill", "kill_all"):
            _protocol_error("unknown bash activity action")
            return
        if req["action"] in ("tail", "kill") and not isinstance(req.get("activityId"), str):
            _protocol_error("bash activity tail/kill requires string activityId")
            return
        if len(req["id"]) > 256 or len(req.get("activityId") or "") > 256:
            # Frame metadata rides every response: an unbounded id would
            # leave no room for the capped payload.
            _protocol_error("bash activity ids must stay under 256 characters")
            return
        # Like host_reply, this bypasses the cell FIFO. Handles remain owned
        # by the runtime, not by an arbitrary PID supplied by the client.
        _handle_bash_activity(req)
        return
    if rtype == "cells":
        reserve = req.get("reserve", [])
        if (
            len(req["id"]) > 256
            or not isinstance(reserve, list)
            or len(reserve) > 64
            or not all(isinstance(rid, str) and len(rid) <= 256 for rid in reserve)
        ):
            _protocol_error("cells request ids must stay under 256 characters, reserve at most 64 of them")
            return
        _handle_cells(req["id"], reserve)
        return
    if rtype in ("variables", "variable_preview"):
        if len(req["id"]) > 256 or len(req.get("name") or "") > 256:
            _protocol_error("variable request ids and names must stay under 256 characters")
            return
        # Like bash_activity, this bypasses the cell FIFO.
        threading.Thread(target=_handle_variables, args=(req,), daemon=True).start()
        return
    if rtype in ("execute", "snapshot", "restore"):
        with _interrupt_lock:
            # A reused in-flight id would corrupt interrupt/finish bookkeeping.
            duplicate = req["id"] in _inflight
            if not duplicate:
                _inflight.add(req["id"])
                if rtype == "execute":
                    # The request carries its own entry: a later request that
                    # reuses the id can never pick up this one's state.
                    req["_exec"] = _execs[req["id"]] = _Exec(req["id"])
        # The protocol write can block on backpressure: never send under the lock.
        if duplicate:
            _protocol_error(f"duplicate in-flight request id: {req['id']!r}")
            return
    if rtype == "execute":
        threading.Thread(target=_watch_admission, args=(req["_exec"],), daemon=True).start()
    if rtype == "shutdown":
        # No host reply follows a shutdown; a cell awaiting host_request
        # must fail now or it would block _serve from ever consuming this.
        _loop.call_soon_threadsafe(_fail_pending_host_requests)
    _loop.call_soon_threadsafe(queue.put_nowait, req)


def _read_requests(stdin_fd: int, queue: asyncio.Queue[dict[str, Any]]) -> None:
    assert _loop is not None
    with os.fdopen(stdin_fd, "rb") as stream:
        for raw in stream:
            raw = raw.strip()
            if not raw:
                continue
            try:
                # The whole per-line handling sits inside the backstop: hostile
                # input (RecursionError from pathological nesting, unhashable
                # field types, ...) must never kill the reader thread.
                _handle_request_line(raw, queue)
            except BaseException as err:  # noqa: BLE001
                _protocol_error(f"{type(err).__name__}: {_safe_str(err)}")
    # Host closed stdin: shut the runtime down. The marker distinguishes
    # this from the host's explicit shutdown request (which runs after the
    # host flushed its own final snapshot, so no runtime-side flush runs).
    _loop.call_soon_threadsafe(_fail_pending_host_requests)
    _loop.call_soon_threadsafe(queue.put_nowait, {"type": "shutdown", "eof": True})


def _resolve_owner_pid() -> int:
    raw = os.environ.get("UNHARNESSED_KERNEL_OWNER_PID", "")
    try:
        owner = int(raw)
    except ValueError:
        owner = 0
    return owner if owner > 0 else os.getppid()


def _owner_alive_posix(owner: int, initial_ppid: int) -> bool:
    # Reparenting is the race-free parent-death signal when the owner is the
    # parent; the kill-0 probe covers an env-designated non-parent owner.
    if initial_ppid == owner and os.getppid() != initial_ppid:
        return False
    try:
        os.kill(owner, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass  # EPERM etc.: alive but unprobeable
    return True


def _wait_owner_windows(owner: int) -> None:
    # Blocks until the owner exits. os.kill(pid, 0) on Windows TERMINATES the
    # target, so a SYNCHRONIZE handle wait is the only sound probe.
    from ctypes import wintypes

    SYNCHRONIZE = 0x00100000
    INFINITE = 0xFFFFFFFF
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    handle = k32.OpenProcess(SYNCHRONIZE, False, owner)
    if not handle:
        return  # already gone (or unprobeable): exit rather than run ownerless
    try:
        k32.WaitForSingleObject(handle, INFINITE)
    finally:
        k32.CloseHandle(handle)


def _wait_owner_posix(owner: int, initial_ppid: int) -> None:
    # Blocks until the owner exits: the OS exit notification (kqueue NOTE_EXIT
    # on macOS/BSD, a pidfd on Linux) wakes this thread once, with no polling.
    # Registration binds whichever process holds the pid right now, so the
    # liveness check after it catches a parent owner that died (and whose pid
    # may be reused) before the watch existed.
    try:
        if hasattr(select, "kqueue"):
            kq = select.kqueue()
            # max_events=0 makes a registration error raise (ESRCH for a gone
            # owner) instead of arriving as an EV_ERROR event.
            kq.control(
                [select.kevent(owner, select.KQ_FILTER_PROC, select.KQ_EV_ADD, select.KQ_NOTE_EXIT)],
                0,
                0,
            )
            wait_for_exit = functools.partial(kq.control, None, 1)
        else:
            poller = select.poll()
            poller.register(os.pidfd_open(owner), select.POLLIN)
            wait_for_exit = poller.poll
    except ProcessLookupError:
        return  # already gone
    except (AttributeError, OSError):
        # Slow fallback, only where exit notification is unavailable: Linux
        # before 5.3, a seccomp filter denying pidfd_open, a CPython built
        # without os.pidfd_open.
        while _owner_alive_posix(owner, initial_ppid):
            time.sleep(30.0)
        return
    if _owner_alive_posix(owner, initial_ppid):
        wait_for_exit()


def _owner_watchdog(owner: int, initial_ppid: int) -> None:
    if os.name == "nt":
        _wait_owner_windows(owner)
    else:
        _wait_owner_posix(owner, initial_ppid)
    # Event-loop-independent by design: a synchronous cell monopolizes the
    # loop, so the queued EOF shutdown can never run; hard-exit from here.
    try:
        _kill_live_handles()
    except BaseException:  # noqa: BLE001
        pass
    os._exit(1)


def _start_owner_watchdog() -> None:
    threading.Thread(
        target=_owner_watchdog, args=(_resolve_owner_pid(), os.getppid()), daemon=True
    ).start()


_pump_out: _Pump
_pump_err: _Pump


def _setup_fds() -> int:
    """Reserve stdout for the protocol; route fds 1/2 through captured pipes."""
    global _protocol_fd, _pump_out, _pump_err, _host_stderr_fd
    _protocol_fd = os.dup(1)
    os.set_inheritable(_protocol_fd, False)
    _host_stderr_fd = os.dup(2)
    os.set_inheritable(_host_stderr_fd, False)
    out_r, out_w = os.pipe()
    err_r, err_w = os.pipe()
    os.dup2(out_w, 1)
    os.dup2(err_w, 2)
    os.close(out_w)
    os.close(err_w)
    sys.stdout = _TaggedWriter("stdout", fallback_fd=os.dup(1))
    sys.stderr = _TaggedWriter("stderr", fallback_fd=os.dup(2))
    stdin_fd = os.dup(0)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    sys.stdin = open(os.devnull, "r")  # user input() sees EOF, never protocol frames
    _pump_out = _Pump(out_r, 1, "stdout")
    _pump_err = _Pump(err_r, 2, "stderr")
    return stdin_fd


def main() -> None:
    global _loop, _serve_task, _user_ns, _cell_counter
    stdin_fd = _setup_fds()
    _start_owner_watchdog()

    # Alias the executing module so an in-cell `from rlm.repl import emit`
    # binds the live module, not a second copy.
    sys.modules.setdefault("rlm.repl", sys.modules[__name__])
    # A real __main__ module makes dill pickle user functions/classes by value.
    user_module = types.ModuleType("__main__")
    user_module.__dict__["__builtins__"] = __builtins__
    sys.modules["__main__"] = user_module
    _user_ns = user_module.__dict__
    # What each cell printed, read back as `_out[N]` (never snapshotted: `_`).
    _user_ns["_out"] = outputs
    # The host's earlier kernels of this session numbered cells up to here.
    base = os.environ.get("UNHARNESSED_CELL_BASE", "")
    if base.isdigit():
        _cell_counter = int(base)

    _loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_loop)
    # Every task remembers the cell that started it (`_task_owners`).
    _loop.set_task_factory(_task_factory)
    _track_callbacks(_loop)
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    # The kernel owns its signal mask. A host that blocks SIGINT on the
    # spawning thread (tokio-style signal handling) leaks that mask through
    # fork+exec — an inherited-blocked SIGINT silences the whole interrupt
    # machinery: a user interrupt raises a signal that never delivers, and a
    # stuck cell wedges the session. Unblock before arming the handler.
    if hasattr(signal, "pthread_sigmask"):
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})
    signal.signal(signal.SIGINT, _sigint_handler)
    threading.Thread(target=_read_requests, args=(stdin_fd, queue), daemon=True).start()

    _send({"event": "ready", "protocol": PROTOCOL_VERSION, "python": platform.python_version()})

    _serve_task = _loop.create_task(_serve(queue, user_module.__dict__))
    # A KeyboardInterrupt escaping a cell or background task stops
    # run_until_complete; the interrupt is already recorded, so resume serving.
    while not _serve_task.done():
        try:
            _loop.run_until_complete(_serve_task)
        except KeyboardInterrupt:
            continue
    _loop.close()


class _OneRequestView:
    """`_active` as it read before cells ran side by side: one slot naming the
    newest running request as "task", "rid" and "interrupted"."""

    def __getitem__(self, key: str) -> Any:
        rid = next(reversed(_running_cells), None)
        if key == "rid":
            return rid
        if key == "task":
            return None if rid is None else _running_cells.get(rid)
        if key == "interrupted":
            return rid is not None and rid in _interrupted
        raise KeyError(key)

    def update(self, values: dict[str, Any]) -> None:
        """Make the slot's request the only running one (no rid: none runs)."""
        rid = values.get("rid")
        _running_cells.clear()
        _interrupted.clear()
        if rid is not None:
            _running_cells[rid] = values.get("task")
            if values.get("interrupted"):
                _interrupted.add(rid)


class _ReplModule(types.ModuleType):
    """The module, with the one-request views of its interrupt bookkeeping
    (`_active`, `_sigint_target`, `_handoff_interrupted`) for callers written
    before cells ran side by side. The runtime itself keeps the per-request
    state these views read and write."""

    @property
    def _active(self) -> _OneRequestView:
        return _OneRequestView()

    @property
    def _sigint_target(self) -> str | None:
        return next(iter(_sigint_targets), None)

    @_sigint_target.setter
    def _sigint_target(self, rid: str | None) -> None:
        _sigint_targets.clear()
        _sigint_delivered.clear()
        _interrupt_raised.clear()
        _cancel_resumed.clear()
        if rid is not None:
            _sigint_targets[rid] = next(_interrupt_requests)

    @property
    def _handoff_interrupted(self) -> bool:
        return bool(_handoff_rids)

    @_handoff_interrupted.setter
    def _handoff_interrupted(self, value: bool) -> None:
        _handoff_rids.clear()
        rid = next(reversed(_running_cells), None) or _finishing_rid
        if value and rid is not None:
            _handoff_rids.add(rid)


sys.modules[__name__].__class__ = _ReplModule


if __name__ == "__main__":
    main()
