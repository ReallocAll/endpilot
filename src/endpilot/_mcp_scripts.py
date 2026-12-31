"""One trusted, connection-local Python namespace. Each execution owns its output and subscriptions."""

import ast
import asyncio
import inspect
import json
import logging
import sys
import traceback
from collections import deque
from dataclasses import fields, is_dataclass
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Literal, NotRequired, TypedDict
from uuid import uuid4

from pydantic import Field

from ._run_scope import RUN_SCOPE, RunSubscriptionScope, current_run_scope

Wait = Annotated[float, Field(strict=True, ge=0, le=30)]
_OUTPUT_CHUNKS = 64
_CHUNK_SIZE = 1024
_State = Literal["running", "succeeded", "failed", "stopped"]
_StopReason = Literal["requested", "connection_released", "server_disconnect", "reader_end", "local_close"]
_Stream = Literal["stdout", "stderr", "log"]


class _Started(TypedDict):
    run_id: str


class _Status(_Started):
    state: _State


class _Output(TypedDict):
    stream: _Stream
    text: str


class _Error(TypedDict):
    error_type: str
    message: str
    attributes: NotRequired[dict[str, Any]]


class _Observation(_Status):
    cursor: int
    lost: int
    output: list[_Output]
    result: Any
    error: _Error | None
    stop_reason: _StopReason | None


class _RoutedStream:
    def __init__(self, stream: _Stream, fallback):
        self._stream = stream
        self._fallback = fallback

    def write(self, text):
        if not isinstance(text, str):
            raise TypeError("write() argument must be str")
        if not text:
            return 0
        scope = current_run_scope()
        if scope is None:
            self._fallback.write(text)
        elif scope.run.state == "running":
            # Callbacks can retain the scope after settlement. The run state is
            # published only after cleanup, so settlement output is captured
            # while a terminal record never changes again.
            scope.run.append(self._stream, text)
        return len(text)

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def flush(self):
        self._fallback.flush()

    def isatty(self):
        return self._fallback.isatty()

    def __getattr__(self, name):
        return getattr(self._fallback, name)


class _RunLogHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        scope = current_run_scope()
        if scope is None or scope.run.state != "running":
            return
        try:
            scope.run.append("log", self.format(record) + "\n")
        except Exception:
            self.handleError(record)


class _NativeOutputRouter:
    def __init__(self):
        self._stdout = sys.stdout
        self._stderr = sys.stderr
        self.stdout = _RoutedStream("stdout", self._stdout)
        self.stderr = _RoutedStream("stderr", self._stderr)
        self._handler = _RunLogHandler()

    def install(self) -> None:
        sys.stdout = self.stdout
        sys.stderr = self.stderr
        logging.getLogger().addHandler(self._handler)

    def restore(self) -> None:
        logging.getLogger().removeHandler(self._handler)
        if sys.stdout is self.stdout:
            sys.stdout = self._stdout
        if sys.stderr is self.stderr:
            sys.stderr = self._stderr


_NATIVE_OUTPUT_ROUTER: _NativeOutputRouter | None = None
_NATIVE_OUTPUT_USERS = 0


def _acquire_native_output() -> None:
    global _NATIVE_OUTPUT_ROUTER, _NATIVE_OUTPUT_USERS
    if _NATIVE_OUTPUT_ROUTER is None:
        _NATIVE_OUTPUT_ROUTER = _NativeOutputRouter()
        _NATIVE_OUTPUT_ROUTER.install()
    _NATIVE_OUTPUT_USERS += 1


def _release_native_output() -> None:
    global _NATIVE_OUTPUT_ROUTER, _NATIVE_OUTPUT_USERS
    if _NATIVE_OUTPUT_USERS == 0:
        return
    _NATIVE_OUTPUT_USERS -= 1
    if _NATIVE_OUTPUT_USERS == 0 and _NATIVE_OUTPUT_ROUTER is not None:
        _NATIVE_OUTPUT_ROUTER.restore()
        _NATIVE_OUTPUT_ROUTER = None


def _convert(value):
    if isinstance(value, Enum):
        return value.name
    if is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: getattr(value, f.name)
            for f in fields(value)
            if not f.name.startswith("_") and f.name != "packet"
        }
    return repr(value)[:2048]


def _result(value):
    # Freeze results. A subsequent cell may mutate the same object.
    data = json.dumps(value, default=_convert, allow_nan=False, ensure_ascii=False)
    if len(data) > 32768:
        return {"truncated": True, "characters": len(data), "preview": data[:2048]}
    return json.loads(data)


def defer_cleanup(callback):
    """Resolve the owning cell at call time, even for functions defined in a previous cell."""
    scope = current_run_scope()
    if scope is None or not callable(callback):
        raise ValueError("defer_cleanup expects a callable in a running cell")
    scope.run._cleanups.append(callback)


class _Run:
    def __init__(self):
        self.id = uuid4().hex
        self.state = "running"
        self.error = self.result = self.stop_reason = None
        self._cleanups = []
        self.output = deque(maxlen=_OUTPUT_CHUNKS)
        self.cursor = 0
        self._observation_change = None
        self.settling = False

    def cancel(self, reason):
        if self.state == "running" and not self.settling and not self.stop_reason:
            self.stop_reason = reason
            self.task.cancel()

    def finished(self, task):
        # A task cancelled before its first turn cannot enter its finally block.
        if task.cancelled():
            self.state = "stopped"
        elif error := task.exception():
            self.fail(error)
        self._publish_observation()

    def fail(self, error):
        self.state = "failed"
        attributes = {"traceback": "".join(traceback.format_exception(error))[-4096:]}
        for name in (
            "transfer_progress",
            "trade_progress",
            "collection_progress",
            "placement_progress",
            "navigation_edit_receipts",
            "translation_key",
            "reason",
            "status",
        ):
            if name in vars(error):
                try:
                    attributes[name] = _result(vars(error)[name])
                except (ValueError, TypeError, RecursionError):
                    continue
        self.error = {
            "error_type": type(error).__name__,
            "message": str(error)[:2048],
            "attributes": attributes,
        }

    async def execute(self, source, filename, namespace):
        scope = RunSubscriptionScope(self)
        with scope.active():
            error = None
            try:
                tree = ast.parse(source, filename)
                key = "_result_" + self.id
                if tree.body and isinstance(tree.body[-1], ast.Expr):
                    last = tree.body[-1]
                    tree.body[-1] = ast.copy_location(
                        ast.Assign([ast.Name(id=key, ctx=ast.Store())], last.value), last
                    )
                code = compile(
                    ast.fix_missing_locations(tree),
                    filename,
                    "exec",
                    flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT,
                    dont_inherit=True,
                )
                pending = eval(code, namespace)
                if pending is not None:
                    await pending
                value = namespace.pop(key, None)
                try:
                    self.result = _result(value)
                except (ValueError, TypeError, RecursionError):
                    self.result = {"preview": repr(value)[:2048], "type": type(value).__name__}
            except BaseException as exc:
                error = exc
            finally:
                self.settling = True
                cleanup_error = await self._settle_native(scope)
            if cleanup_error or (error and not isinstance(error, asyncio.CancelledError)):
                self.fail(error if error and not isinstance(error, asyncio.CancelledError) else cleanup_error)
            elif self.stop_reason or error:
                self.state = "stopped"
            else:
                self.state = "succeeded"
            self._publish_observation()

    def append(self, stream: _Stream, text: str) -> None:
        chunks = (len(text) + _CHUNK_SIZE - 1) // _CHUNK_SIZE
        self.cursor += chunks
        start = max(0, chunks - _OUTPUT_CHUNKS) * _CHUNK_SIZE
        for offset in range(start, len(text), _CHUNK_SIZE):
            self.output.append((stream, text[offset : offset + _CHUNK_SIZE]))
        if chunks:
            self._publish_observation()

    def _publish_observation(self) -> None:
        if self._observation_change is not None:
            changed, self._observation_change = self._observation_change, None
            changed.set()

    async def observe(self, cursor: int, wait_seconds: float) -> _Observation:
        if not 0 <= cursor <= self.cursor:
            raise ValueError("cursor must be between zero and the current script cursor")
        if wait_seconds and cursor == self.cursor and self.state == "running":
            # The cursor check and event selection run without yielding to a publisher.
            if self._observation_change is None:
                self._observation_change = asyncio.Event()
            try:
                async with asyncio.timeout(wait_seconds):
                    await self._observation_change.wait()
            except TimeoutError:
                pass
        floor = self.cursor - len(self.output)
        return {
            "run_id": self.id,
            "state": self.state,
            "cursor": self.cursor,
            "lost": max(0, floor - cursor),
            "result": self.result,
            "error": self.error,
            "stop_reason": self.stop_reason if self.state == "stopped" else None,
            "output": [
                {"stream": stream, "text": text}
                for index, (stream, text) in enumerate(self.output, floor)
                if index >= cursor
            ],
        }

    async def _settle_native(self, scope: RunSubscriptionScope):
        first_error = None
        try:
            scope.close()
        except BaseException as error:
            first_error = error
        await self._drain_tagged_tasks(scope)
        while self._cleanups:
            try:
                cleanup = self._cleanups.pop()()
                if inspect.isawaitable(cleanup):
                    await cleanup
            except BaseException as error:
                if first_error is None:
                    first_error = error
        await self._drain_tagged_tasks(scope)
        return first_error

    @staticmethod
    async def _drain_tagged_tasks(scope: RunSubscriptionScope) -> None:
        current = asyncio.current_task()
        tagged = [
            task
            for task in asyncio.all_tasks()
            if task is not current and task.get_context().get(RUN_SCOPE) is scope
        ]
        for task in tagged:
            if not task.cancelling():
                task.cancel()
        if tagged:
            await asyncio.gather(*tagged, return_exceptions=True)


class MCPScripts:
    def __init__(self, player):
        self.player = player
        self.namespace = {}
        self.runs = {}
        self.root = Path.cwd().resolve()
        self.active = False

    def summary(self):
        latest = next(reversed(self.runs.values()), None)
        return [
            {"run_id": r.id, "state": r.state, "cursor": r.cursor}
            for r in self.runs.values()
            if r.state == "running" or r is latest
        ]

    async def python_repl(
        self, code: str | None = None, path: str | None = None, wait_seconds: Wait = 2
    ) -> _Observation:
        """Execute trusted Python on the live event loop. Use top-level await, bot and a final expression.
        Variables persist until disconnect. Avoid blocking calls. Use wait_seconds=0 for background work.
        A path runs as a cell under the server directory. Concurrent cells share globals.
        """
        if (code is None) == (path is None):
            raise ValueError("provide code or path")
        filename = "<mcp>"
        if path is not None:
            file = (self.root / path).resolve(strict=True)
            if not file.is_relative_to(self.root) or not file.is_file():
                raise ValueError("expected a file under the working directory")
            filename = str(file)
            with file.open("rb") as stream:
                code = stream.read(1048577)
        if len(code if isinstance(code, bytes) else code.encode()) > 1048576:
            raise ValueError("source exceeds 1 MiB")
        bot = self.player.connected_bot()
        if asyncio.get_running_loop() is not self.player._bot_loop:
            raise RuntimeError("use the Client event loop")
        if len(self.runs) >= 32:
            oldest = next((k for k, v in self.runs.items() if v.task.done()), None)
            if oldest is None:
                raise RuntimeError("32 cells are already running")
            del self.runs[oldest]
        if not self.active:
            _acquire_native_output()
            self.active = True
            self.namespace.update(__name__="__console__", asyncio=asyncio, defer_cleanup=defer_cleanup)
        self.namespace.update(bot=bot, **self.player.bindings)
        run = _Run()
        self.runs[run.id] = run
        if path is not None:
            self.namespace["__file__"] = filename
        run.task = asyncio.create_task(run.execute(code, filename, self.namespace), name="cell-" + run.id)
        run.task.add_done_callback(run.finished)
        if wait_seconds:
            await asyncio.wait([run.task], timeout=wait_seconds)
        return await run.observe(0, 0)

    def get(self, run_id):
        if run_id not in self.runs:
            raise ValueError("unknown or expired run_id")
        return self.runs[run_id]

    async def python_status(self, run_id: str, cursor: int = 0, wait_seconds: Wait = 0) -> _Observation:
        """Read output after cursor. Wait for output or completion. lost counts expired chunks."""
        return await self.get(run_id).observe(cursor, wait_seconds)

    async def python_stop(self, run_id: str) -> _Status:
        """Request cooperative cancellation and wait for subscription and child task cleanup."""
        run = self.get(run_id)
        run.cancel("requested")
        await asyncio.wait([run.task])
        return {"run_id": run.id, "state": run.state}

    async def close(self):
        if self.active:
            for run in self.runs.values():
                run.cancel("connection_released")
            if self.runs:
                await asyncio.wait([r.task for r in self.runs.values()])
            self.namespace.clear()
            self.runs.clear()
            self.active = False
            _release_native_output()
