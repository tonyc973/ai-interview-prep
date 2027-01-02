"""Live view of the research -> questions pipeline (presentation only).

Built once when the session page opens and then updated in place from
``RunSnapshot``s: no element is torn down and rebuilt while the agents work, so
nothing flickers. It shows three things:

* a stepper with each stage's state, elapsed time and how much has streamed,
* the live draft: the structured output filling in field by field as the model
  streams it,
* the activity log: every step the pipeline took, including each LLM call with
  its model, tokens, cost and latency.

All text goes through ``ui.label`` (escaped), never markdown or HTML, because
model output derived from the user's JD/CV is untrusted.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Literal

from nicegui import ui

from app.domain.enums import SessionStatus
from app.services.pipeline_progress import (
    ActivityEvent,
    EventKind,
    RunSnapshot,
    Stage,
    StageSnapshot,
    StageState,
)

_FieldKind = Literal["text", "list", "questions"]


@dataclass(frozen=True, slots=True)
class _FieldSpec:
    key: str
    title: str
    kind: _FieldKind


_STAGE_TITLES = {Stage.RESEARCH: "Research brief", Stage.QUESTIONS: "Question bank"}
_STAGE_AGENTS = {Stage.RESEARCH: "Role researcher", Stage.QUESTIONS: "Question architect"}

_FIELDS: dict[Stage, tuple[_FieldSpec, ...]] = {
    Stage.RESEARCH: (
        _FieldSpec("role_summary", "Role summary", "text"),
        _FieldSpec("key_competencies", "Key competencies", "list"),
        _FieldSpec("likely_interview_format", "Likely interview format", "text"),
        _FieldSpec("company_values", "Company values", "list"),
        _FieldSpec("signals_to_emphasize", "Signals to emphasize", "list"),
        _FieldSpec(
            "inferred_assumptions", "Inferred assumptions (not stated in your inputs)", "list"
        ),
    ),
    Stage.QUESTIONS: (
        _FieldSpec("technical", "Technical questions", "questions"),
        _FieldSpec("behavioral", "Behavioral questions", "questions"),
        _FieldSpec("company", "Company & values questions", "questions"),
        _FieldSpec("study_plan", "Study plan", "list"),
    ),
}

_EVENT_ICONS = {
    EventKind.INFO: ("radio_button_checked", "var(--sky)"),
    EventKind.LLM: ("bolt", "var(--violet)"),
    EventKind.DONE: ("check_circle", "var(--green)"),
    EventKind.ERROR: ("error", "var(--rose)"),
}

_STATUS_TEXT = {
    SessionStatus.PENDING: "Queued",
    SessionStatus.RESEARCHING: "Researching",
    SessionStatus.GENERATING: "Writing questions",
}


def _format_value(spec: _FieldSpec, value: Any) -> tuple[str, str]:
    """(section title, body text) for one partially streamed field."""
    if spec.kind == "text":
        return spec.title, str(value or "")
    items = value if isinstance(value, list) else []
    if spec.kind == "list":
        return spec.title, "\n".join(f"• {item}" for item in items if item)
    lines: list[str] = []
    for i, item in enumerate(items, start=1):
        text = item.get("question") if isinstance(item, dict) else None
        if text:
            lines.append(f"{i}. {text}")
    return f"{spec.title} · {len(items)}", "\n".join(lines)


def _seconds(value: float | None) -> str:
    return f"{value:.1f}s" if value is not None else ""


class _FieldRow:
    def __init__(self, spec: _FieldSpec) -> None:
        self.spec = spec
        with ui.column().classes("gap-1 w-full") as self.root:
            self.title = ui.label(spec.title).classes("font-bold text-sm")
            self.body = ui.label("").classes(
                "ink-muted text-sm whitespace-pre-line leading-relaxed"
            )
        self.root.set_visibility(False)

    def update(self, partial: dict[str, Any], *, is_tail: bool, streaming: bool) -> None:
        present = self.spec.key in partial
        self.root.set_visibility(present)
        if not present:
            return
        title, body = _format_value(self.spec, partial[self.spec.key])
        if self.title.text != title:
            self.title.text = title
        if self.body.text != body:
            self.body.text = body
        # The blinking caret marks where the model is writing right now.
        if is_tail and streaming:
            self.body.classes(add="caret")
        else:
            self.body.classes(remove="caret")


class _StageStep:
    def __init__(self, stage: Stage, index: int) -> None:
        with ui.row().classes("glass-2 px-4 py-3 items-center gap-3 flex-1 min-w-[220px]"):
            self.icon = ui.icon("radio_button_unchecked", size="22px").classes("ink-muted")
            with ui.column().classes("gap-0"):
                ui.label(f"{index}. {_STAGE_TITLES[stage]}").classes("font-bold text-sm")
                ui.label(_STAGE_AGENTS[stage]).classes("ink-muted text-xs")
            ui.space()
            self.meta = ui.label("waiting").classes("mono text-xs ink-muted")

    def update(self, snap: StageSnapshot) -> None:
        icon, color, spin = {
            StageState.WAITING: ("radio_button_unchecked", "var(--muted)", False),
            StageState.RUNNING: ("autorenew", "var(--teal)", True),
            StageState.DONE: ("check_circle", "var(--green)", False),
            StageState.FAILED: ("error", "var(--rose)", False),
        }[snap.state]
        self.icon.name = icon
        self.icon.style(f"color:{color}")
        if spin:
            self.icon.classes(add="spin")
        else:
            self.icon.classes(remove="spin")
        if snap.state == StageState.WAITING:
            meta = "waiting"
        elif snap.state == StageState.RUNNING:
            received = f" · {snap.streamed_chars:,} chars" if snap.streamed_chars else ""
            meta = f"{_seconds(snap.elapsed_s)}{received}"
        else:
            meta = _seconds(snap.elapsed_s)
        if self.meta.text != meta:
            self.meta.text = meta


def render_event(event: ActivityEvent) -> None:
    """One activity-log row. Also used for the static log on the ready page."""
    icon, color = _EVENT_ICONS[event.kind]
    with ui.row().classes("items-start gap-3 w-full no-wrap"):
        ui.label(f"+{event.offset_s:5.1f}s").classes("mono text-xs ink-muted pt-[2px] shrink-0")
        ui.icon(icon, size="16px").style(f"color:{color}").classes("pt-[2px] shrink-0")
        with ui.column().classes("gap-0 min-w-0"):
            ui.label(event.title).classes("text-sm font-semibold")
            if event.detail:
                ui.label(event.detail).classes("ink-muted text-xs leading-relaxed")


class PipelineLiveView:
    """The in-progress panel of the session page."""

    def __init__(self) -> None:
        self._rendered_events = 0
        self._run_id: uuid.UUID | None = None
        with ui.column().classes("w-full gap-4"):
            with ui.row().classes("glass p-5 w-full items-center gap-4"):
                with ui.column().classes("gap-0"):
                    ui.label("Preparing your session").classes("display text-xl font-bold")
                    self._status = ui.label("Queued").classes("ink-muted text-sm")
                ui.space()
                self._totals = ui.label("").classes("mono text-xs ink-muted")

            with ui.row().classes("w-full gap-3"):
                self._steps = {
                    stage: _StageStep(stage, i) for i, stage in enumerate(Stage, start=1)
                }

            with ui.element("div").classes("w-full grid gap-4 grid-cols-1 lg:grid-cols-5"):
                with ui.column().classes("glass p-5 gap-3 lg:col-span-3 min-w-0"):
                    self._draft_title = ui.label("Live draft").classes("font-bold")
                    self._waiting = ui.label("Waiting for the model to start writing…").classes(
                        "ink-muted text-sm shimmer"
                    )
                    self._rows: dict[Stage, list[_FieldRow]] = {}
                    self._stage_boxes: dict[Stage, ui.column] = {}
                    for stage in Stage:
                        with ui.column().classes("gap-3 w-full") as box:
                            self._rows[stage] = [_FieldRow(spec) for spec in _FIELDS[stage]]
                        box.set_visibility(False)
                        self._stage_boxes[stage] = box

                with ui.column().classes("glass p-5 gap-2 lg:col-span-2 min-w-0"):
                    ui.label("Agent activity").classes("font-bold")
                    self._log_area = ui.scroll_area().classes("w-full h-[420px]")
                    with self._log_area:
                        self._log = ui.column().classes("gap-3 w-full pr-2")

            self._unavailable = ui.label(
                "The live activity of this run isn't available (it started before the "
                "server last restarted). This page will update when it finishes."
            ).classes("ink-muted text-sm")
            self._unavailable.set_visibility(False)

    def update(self, snapshot: RunSnapshot | None, status: SessionStatus) -> None:
        status_text = _STATUS_TEXT.get(status, status.value)
        if snapshot is None:
            # Just queued: the run has not registered yet. Otherwise the run began
            # in an earlier server process and its live log is gone.
            self._unavailable.set_visibility(status != SessionStatus.PENDING)
            if self._status.text != status_text:
                self._status.text = status_text
            return
        self._unavailable.set_visibility(False)
        if snapshot.run_id != self._run_id:
            # A new run (e.g. after Retry) starts with an empty log.
            self._run_id = snapshot.run_id
            self._log.clear()
            self._rendered_events = 0

        for stage, step in self._steps.items():
            step.update(snapshot.stages[stage])

        running = [s for s in Stage if snapshot.stages[s].state == StageState.RUNNING]
        if running:
            status_text = f"{_STAGE_AGENTS[running[0]]} is working"
        if self._status.text != status_text:
            self._status.text = status_text
        totals = (
            f"{snapshot.elapsed_s:.1f}s · {snapshot.total_tokens:,} tokens · "
            f"${snapshot.total_cost_usd:.4f}"
        )
        if self._totals.text != totals:
            self._totals.text = totals

        self._update_draft(snapshot, running[0] if running else None)
        self._append_events(snapshot.events)

    def _update_draft(self, snapshot: RunSnapshot, running: Stage | None) -> None:
        # Show the stage being written; once nothing runs, the last one that produced output.
        shown = running
        if shown is None:
            with_output = [s for s in Stage if snapshot.stages[s].partial]
            shown = with_output[-1] if with_output else None
        for stage, box in self._stage_boxes.items():
            box.set_visibility(stage == shown)
        partial = snapshot.stages[shown].partial if shown is not None else None
        self._waiting.set_visibility(running is not None and not partial)
        title = f"Live draft · {_STAGE_TITLES[shown]}" if shown is not None else "Live draft"
        if self._draft_title.text != title:
            self._draft_title.text = title
        if shown is None or not partial:
            return
        rows = self._rows[shown]
        present = [row for row in rows if row.spec.key in partial]
        tail = present[-1] if present else None
        for row in rows:
            row.update(partial, is_tail=row is tail, streaming=shown == running)

    def _append_events(self, events: tuple[ActivityEvent, ...]) -> None:
        if len(events) <= self._rendered_events:
            return
        with self._log:
            for event in events[self._rendered_events :]:
                render_event(event)
        self._rendered_events = len(events)
        self._log_area.scroll_to(percent=1.0)
