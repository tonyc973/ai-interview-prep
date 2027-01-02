"""Unit tests for the live pipeline progress hub (what the session page renders)."""

from __future__ import annotations

import uuid

from app.agents.gateway import StreamProgress
from app.services.pipeline_progress import (
    EventKind,
    PipelineRun,
    ProgressHub,
    Stage,
    StageState,
)


def test_stage_lifecycle_and_events_are_snapshotted() -> None:
    run = PipelineRun()
    run.log(EventKind.INFO, "Pipeline started")
    run.start_stage(Stage.RESEARCH)
    run.add_usage(tokens=150, cost_usd=0.002)
    run.end_stage(Stage.RESEARCH, ok=True)
    run.start_stage(Stage.QUESTIONS)
    run.end_stage(Stage.QUESTIONS, ok=False)
    run.finish()

    snap = run.snapshot()
    assert [e.title for e in snap.events] == ["Pipeline started"]
    assert snap.stages[Stage.RESEARCH].state == StageState.DONE
    assert snap.stages[Stage.QUESTIONS].state == StageState.FAILED
    assert snap.stages[Stage.RESEARCH].elapsed_s is not None
    assert snap.finished
    assert snap.total_tokens == 150
    assert snap.total_cost_usd == 0.002


def test_waiting_stage_has_no_elapsed_time() -> None:
    snap = PipelineRun().snapshot()
    assert snap.stages[Stage.QUESTIONS].state == StageState.WAITING
    assert snap.stages[Stage.QUESTIONS].elapsed_s is None
    assert not snap.finished


def test_observer_keeps_last_partial_and_resets_on_new_attempt() -> None:
    run = PipelineRun()
    observe = run.observer(Stage.RESEARCH)

    observe(StreamProgress(partial={"role_summary": "A back"}, chars=20))
    # A chunk that did not parse keeps the last good partial but updates the count.
    observe(StreamProgress(partial=None, chars=25))
    stage = run.snapshot().stages[Stage.RESEARCH]
    assert stage.partial == {"role_summary": "A back"}
    assert stage.streamed_chars == 25

    # A retry restarts the stream: the old draft must disappear.
    observe(StreamProgress(partial=None, chars=0))
    assert run.snapshot().stages[Stage.RESEARCH].partial is None


def test_snapshot_partial_is_a_copy() -> None:
    run = PipelineRun()
    run.observer(Stage.RESEARCH)(StreamProgress(partial={"a": 1}, chars=1))
    partial = run.snapshot().stages[Stage.RESEARCH].partial
    assert partial is not None
    partial["a"] = 2
    assert run.snapshot().stages[Stage.RESEARCH].partial == {"a": 1}


def test_hub_replaces_runs_per_session_and_is_bounded() -> None:
    hub = ProgressHub(max_runs=2)
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    first = hub.start(a)
    second = hub.start(a)
    assert hub.get(a) is second
    assert first.run_id != second.run_id

    hub.start(b)
    hub.start(c)
    assert hub.get(a) is None  # oldest evicted
    assert hub.get(b) is not None
    assert hub.get(c) is not None
