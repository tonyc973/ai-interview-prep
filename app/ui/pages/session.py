"""Session detail: pipeline progress, research brief, and question bank."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from nicegui import ui

from app.agents.schemas import QuestionBank, ResearchBrief
from app.container import Container, get_container
from app.db.models import PrepSession
from app.domain.enums import InterviewStatus, SessionStatus
from app.services.pipeline_progress import RunSnapshot
from app.ui import theme
from app.ui.components.pipeline_live import PipelineLiveView, render_event
from app.ui.util import notify_error, require_user_id

# How often the live panel redraws, and every how many redraws the stored
# status is re-read (the live view itself comes from memory, not the database).
_TICK_S = 0.25
_DB_CHECK_EVERY = 8


@dataclass
class _LiveState:
    """What the poll timer needs while the pipeline is running."""

    view: PipelineLiveView | None = None
    prep: PrepSession | None = None
    ticks: int = 0


@ui.page("/session/{session_id}")
async def session_page(session_id: str) -> None:
    user_id = require_user_id()
    if user_id is None:
        return
    try:
        sid = uuid.UUID(session_id)
    except ValueError:
        notify_error("Invalid session.")
        ui.navigate.to("/")
        return
    container = get_container()
    live = _LiveState()

    with theme.frame("Session"):

        @ui.refreshable
        async def body() -> None:
            live.view, live.prep, live.ticks = None, None, 0
            prep = await container.sessions.get_session(sid, user_id)
            if prep is None:
                ui.label("Session not found.").classes("text-negative")
                return

            with ui.row().classes("glass p-5 w-full items-center justify-between fade-up"):
                with ui.column().classes("gap-1"):
                    ui.label(prep.target_role).classes("display text-2xl font-extrabold")
                    ui.label(f"{prep.target_company}  ·  {prep.seniority.label}").classes(
                        "ink-muted text-sm"
                    )
                if prep.status.is_terminal:
                    theme.status_badge(prep.status.value, _status_color(prep.status))

            if prep.status == SessionStatus.FAILED:
                with ui.column().classes("glass p-6 gap-2 w-full items-start fade-up d1"):
                    with ui.row().classes("items-center gap-2"):
                        ui.icon("error", size="22px").classes("text-[color:var(--rose)]")
                        ui.label("Preparation failed").classes("font-bold")
                    ui.label(prep.error_message or "Something went wrong.").classes("ink-muted")
                    ui.button(
                        "Retry",
                        icon="refresh",
                        on_click=lambda: _retry(container, prep.id, user_id, body, timer),
                    ).classes("cta").props("unelevated")
                _render_activity(container.sessions.live_progress(prep))
                return

            if prep.status != SessionStatus.READY:
                # Built once; the timer updates it in place until the run ends.
                live.view = PipelineLiveView()
                live.prep = prep
                live.view.update(container.sessions.live_progress(prep), prep.status)
                return

            _render_ready(container, prep, body)

        await body()

        async def tick() -> None:
            if live.view is None or live.prep is None:
                return
            snapshot = container.sessions.live_progress(live.prep)
            live.ticks += 1
            finished = snapshot is not None and snapshot.finished
            if finished or live.ticks % _DB_CHECK_EVERY == 0:
                prep = await container.sessions.get_session(sid, user_id)
                if prep is None:
                    timer.active = False
                    return
                live.prep = prep
                if prep.status.is_terminal:
                    # The one and only rebuild: swap the live panel for the results.
                    timer.active = False
                    await body.refresh()
                    return
            live.view.update(snapshot, live.prep.status)

        timer = ui.timer(_TICK_S, tick, active=live.view is not None)


def _render_activity(snapshot: RunSnapshot | None) -> None:
    """The finished run's activity log, collapsed, for transparency after the fact."""
    if snapshot is None or not snapshot.events:
        return
    summary = (
        f"How this was prepared  ·  {snapshot.elapsed_s:.1f}s  ·  "
        f"{snapshot.total_tokens:,} tokens  ·  ${snapshot.total_cost_usd:.4f}"
    )
    with ui.expansion(summary, icon="timeline").classes("w-full"):
        with ui.column().classes("gap-3 w-full p-2"):
            for event in snapshot.events:
                render_event(event)


def _render_ready(container: Container, prep: PrepSession, body: Any) -> None:
    brief = container.sessions.parse_brief(prep)
    questions = container.sessions.parse_questions(prep)
    _render_activity(container.sessions.live_progress(prep))

    with ui.row().classes("w-full gap-2 fade-up d1"):
        if prep.interview_status in (
            InterviewStatus.NOT_STARTED,
            InterviewStatus.IN_PROGRESS,
        ):
            label = (
                "Resume mock interview"
                if (prep.interview_status == InterviewStatus.IN_PROGRESS)
                else "Start mock interview"
            )
            ui.button(
                label,
                icon="record_voice_over",
                on_click=lambda: ui.navigate.to(f"/session/{prep.id}/interview"),
            ).classes("cta").props("unelevated")
        if prep.interview_status == InterviewStatus.EVALUATED:
            ui.button(
                "View feedback report",
                icon="assessment",
                on_click=lambda: ui.navigate.to(f"/session/{prep.id}/report"),
            ).props("outline color=secondary")
        elif prep.interview_status in (InterviewStatus.COMPLETED, InterviewStatus.EVALUATING):
            ui.button(
                "Continue to feedback",
                icon="assessment",
                on_click=lambda: ui.navigate.to(f"/session/{prep.id}/interview"),
            ).props("outline color=secondary")

    with (
        ui.tabs()
        .classes("w-full fade-up d2")
        .props("active-color=primary indicator-color=primary") as tabs
    ):
        brief_tab = ui.tab("Research brief", icon="travel_explore")
        questions_tab = ui.tab("Question bank", icon="quiz")
        plan_tab = ui.tab("Study plan", icon="checklist")
    with ui.tab_panels(tabs, value=brief_tab).classes("w-full"):
        with ui.tab_panel(brief_tab):
            _render_brief(brief)
        with ui.tab_panel(questions_tab):
            _render_questions(questions)
        with ui.tab_panel(plan_tab):
            _render_plan(questions)


def _render_brief(brief: ResearchBrief | None) -> None:
    if brief is None:
        ui.label("No brief available.")
        return
    with ui.column().classes("glass p-5 gap-3 w-full"):
        ui.label(brief.role_summary).classes("text-base leading-relaxed")
        _chip_section("Key competencies", brief.key_competencies)
        with ui.column().classes("glass-2 p-3 gap-1 w-full"):
            ui.label("Likely interview format").classes("font-bold text-sm")
            ui.label(brief.likely_interview_format).classes("ink-muted text-sm")
        _chip_section("Company values", brief.company_values)
        _chip_section("Signals to emphasize", brief.signals_to_emphasize)
        if brief.inferred_assumptions:
            with ui.expansion("Inferred assumptions (not stated in inputs)").classes("w-full"):
                for item in brief.inferred_assumptions:
                    ui.label(f"• {item}").classes("ink-muted text-sm")


def _render_questions(questions: QuestionBank | None) -> None:
    if questions is None:
        ui.label("No questions available.")
        return
    for title, items in (
        ("Technical", questions.technical),
        ("Behavioral", questions.behavioral),
        ("Company & values", questions.company),
    ):
        theme.section_title(f"{title}  ·  {len(items)}")
        for q in items:
            with ui.expansion(q.question).classes("w-full"):
                with ui.row().classes("gap-2 items-center"):
                    theme.status_badge(q.difficulty.value, "amber")
                    ui.label(q.target_competency).classes("ink-muted text-xs")
                ui.label("Rubric").classes("font-bold text-sm mt-1")
                ui.label(q.rubric).classes("ink-muted text-sm")


def _render_plan(questions: QuestionBank | None) -> None:
    if questions is None or not questions.study_plan:
        ui.label("No study plan available.")
        return
    with ui.column().classes("glass p-5 gap-3 w-full"):
        for i, step in enumerate(questions.study_plan, start=1):
            with ui.row().classes("items-start gap-3"):
                ui.label(f"{i:02d}").classes("mono text-[color:var(--teal)] font-bold")
                ui.label(step).classes("text-sm leading-relaxed")


def _chip_section(title: str, items: list[str]) -> None:
    if not items:
        return
    ui.label(title).classes("font-bold text-sm mt-1")
    with ui.row().classes("flex-wrap gap-2"):
        for item in items:
            ui.label(item).classes("pill")


async def _retry(
    container: Container,
    session_id: uuid.UUID,
    user_id: uuid.UUID,
    body: Any,
    timer: ui.timer,
) -> None:
    from nicegui import background_tasks

    # Re-arm the poll timer (the page disables it once a session is terminal) so
    # the UI tracks the re-run through to READY/FAILED instead of freezing.
    if await container.sessions.retry_pipeline(session_id, user_id):
        timer.active = True
        background_tasks.create(container.sessions.run_pipeline(session_id))
    await body.refresh()


def _status_color(status: SessionStatus) -> str:
    return {
        SessionStatus.PENDING: "grey",
        SessionStatus.RESEARCHING: "blue",
        SessionStatus.GENERATING: "blue",
        SessionStatus.READY: "green",
        SessionStatus.FAILED: "red",
    }.get(status, "grey")
