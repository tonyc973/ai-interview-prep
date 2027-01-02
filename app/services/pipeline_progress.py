"""Live, in-memory progress for the research -> questions pipeline.

``SessionService.run_pipeline`` records what the agents are doing here (stage
starts, the LLM calls with their model, tokens, cost and latency, and the
partial structured output while it streams), and the session page reads it a
few times a second to render an activity log and a live draft.

Writers run in the pipeline's worker thread and readers on the event loop, so
every access goes through one lock and readers get immutable snapshots.

This is deliberately process-local and not persisted: it is a live view, and the
durable outcome (status, brief, question bank, usage records) is still stored in
the database. After a restart the page falls back to the stored status. Only the
most recent runs are kept (``_MAX_RUNS``), so memory stays bounded.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from app.agents.gateway import StreamProgress

_MAX_RUNS = 100


class Stage(StrEnum):
    RESEARCH = "research"
    QUESTIONS = "questions"


class StageState(StrEnum):
    WAITING = "waiting"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class EventKind(StrEnum):
    INFO = "info"
    LLM = "llm"
    DONE = "done"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class ActivityEvent:
    """One line of the activity log. ``offset_s`` is seconds since the run began."""

    offset_s: float
    kind: EventKind
    title: str
    detail: str | None = None
    stage: Stage | None = None


@dataclass(frozen=True, slots=True)
class StageSnapshot:
    state: StageState
    elapsed_s: float | None
    partial: dict[str, Any] | None
    streamed_chars: int


@dataclass(frozen=True, slots=True)
class RunSnapshot:
    run_id: uuid.UUID
    events: tuple[ActivityEvent, ...]
    stages: dict[Stage, StageSnapshot]
    elapsed_s: float
    finished: bool
    total_tokens: int
    total_cost_usd: float


@dataclass
class _StageRecord:
    state: StageState = StageState.WAITING
    started: float | None = None
    ended: float | None = None
    partial: dict[str, Any] | None = None
    streamed_chars: int = 0


@dataclass
class PipelineRun:
    """Mutable progress of one pipeline run. Thread-safe."""

    run_id: uuid.UUID = field(default_factory=uuid.uuid4)
    _clock_start: float = field(default_factory=time.monotonic)
    _finished_at: float | None = None
    _events: list[ActivityEvent] = field(default_factory=list)
    _stages: dict[Stage, _StageRecord] = field(
        default_factory=lambda: {stage: _StageRecord() for stage in Stage}
    )
    _tokens: int = 0
    _cost: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def _now(self) -> float:
        return time.monotonic() - self._clock_start

    # -- writers --------------------------------------------------------------
    def log(
        self,
        kind: EventKind,
        title: str,
        detail: str | None = None,
        *,
        stage: Stage | None = None,
    ) -> None:
        with self._lock:
            self._events.append(ActivityEvent(self._now(), kind, title, detail, stage))

    def start_stage(self, stage: Stage) -> None:
        with self._lock:
            record = self._stages[stage]
            record.state = StageState.RUNNING
            record.started = self._now()

    def end_stage(self, stage: Stage, *, ok: bool) -> None:
        with self._lock:
            record = self._stages[stage]
            record.state = StageState.DONE if ok else StageState.FAILED
            record.ended = self._now()

    def observer(self, stage: Stage) -> _StageObserver:
        """A gateway ``StreamObserver`` that records partial output for ``stage``."""
        return _StageObserver(self, stage)

    def _stream(self, stage: Stage, progress: StreamProgress) -> None:
        with self._lock:
            record = self._stages[stage]
            record.streamed_chars = progress.chars
            if progress.partial is not None or progress.chars == 0:
                record.partial = progress.partial

    def add_usage(self, *, tokens: int, cost_usd: float) -> None:
        with self._lock:
            self._tokens += tokens
            self._cost += cost_usd

    def finish(self) -> None:
        with self._lock:
            self._finished_at = self._now()

    # -- reader ---------------------------------------------------------------
    def snapshot(self) -> RunSnapshot:
        with self._lock:
            now = self._now()
            stages: dict[Stage, StageSnapshot] = {}
            for stage, record in self._stages.items():
                elapsed: float | None = None
                if record.started is not None:
                    elapsed = (record.ended if record.ended is not None else now) - record.started
                stages[stage] = StageSnapshot(
                    state=record.state,
                    elapsed_s=elapsed,
                    partial=dict(record.partial) if record.partial is not None else None,
                    streamed_chars=record.streamed_chars,
                )
            return RunSnapshot(
                run_id=self.run_id,
                events=tuple(self._events),
                stages=stages,
                elapsed_s=self._finished_at if self._finished_at is not None else now,
                finished=self._finished_at is not None,
                total_tokens=self._tokens,
                total_cost_usd=self._cost,
            )


class _StageObserver:
    """Callable adapter: gateway progress -> one stage of a run."""

    def __init__(self, run: PipelineRun, stage: Stage) -> None:
        self._run = run
        self._stage = stage

    def __call__(self, progress: StreamProgress) -> None:
        self._run._stream(self._stage, progress)


class ProgressHub:
    """Keeps the latest run per session (bounded LRU)."""

    def __init__(self, max_runs: int = _MAX_RUNS) -> None:
        self._runs: OrderedDict[uuid.UUID, PipelineRun] = OrderedDict()
        self._max_runs = max_runs
        self._lock = threading.Lock()

    def start(self, session_id: uuid.UUID) -> PipelineRun:
        """Begin a fresh run for ``session_id``, replacing any earlier one."""
        run = PipelineRun()
        with self._lock:
            self._runs.pop(session_id, None)
            self._runs[session_id] = run
            while len(self._runs) > self._max_runs:
                self._runs.popitem(last=False)
        return run

    def get(self, session_id: uuid.UUID) -> PipelineRun | None:
        with self._lock:
            return self._runs.get(session_id)
