"""Unit tests for the research->questions crew wiring's output-type guards.

The happy path (a real CrewAI crew driven by the fake gateway, run through to a
READY session) is covered by the full lifecycle integration test. These tests
pin the three defensive guards in ``app/agents/crews.py`` that protect the
storage layer from a malformed CrewAI result.

CrewAI is a frequently-API-breaking dependency (see CLAUDE.md), so these guards
are load-bearing: if ``kickoff`` ever returns a streaming object instead of a
``CrewOutput``, or a task whose ``.pydantic`` output is not our schema, the stage
must raise a clear ``TypeError`` — which ``run_pipeline`` turns into a user-safe
FAILED status — rather than silently storing ``None``/garbage as the research
brief or question bank and failing confusingly much later.
"""

from __future__ import annotations

import types
import uuid

import pytest
from crewai import CrewOutput
from crewai.tasks.task_output import TaskOutput

from app.agents import crews
from app.agents.gateway import UsageLedger
from app.domain.enums import SeniorityLevel
from tests.conftest import make_settings
from tests.fakes import FakeGateway, make_brief

_JD = "Build and operate scalable Python backend services."


def _ledger() -> UsageLedger:
    return UsageLedger(
        user_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        max_cost_per_session_usd=1.0,
        max_cost_per_user_per_day_usd=5.0,
    )


def _crew_output(task_pydantic: object) -> CrewOutput:
    """A real CrewOutput whose single task carries ``task_pydantic`` as its parsed
    output — the value the stage functions read via ``tasks_output[0].pydantic``."""
    task = TaskOutput(description="d", agent="a", pydantic=task_pydantic)
    return CrewOutput(raw="r", pydantic=None, json_dict=None, tasks_output=[task], token_usage={})


def test_kickoff_single_rejects_non_crewoutput() -> None:
    # A streaming kickoff yields an iterator, not a CrewOutput; the guard must
    # reject it instead of letting a non-CrewOutput flow downstream.
    crew = types.SimpleNamespace(kickoff=lambda: object())
    with pytest.raises(TypeError, match="streaming output"):
        crews._kickoff_single(crew)  # type: ignore[arg-type]


def test_research_stage_rejects_missing_pydantic(monkeypatch: pytest.MonkeyPatch) -> None:
    # tasks_output[0].pydantic is None (strict parsing produced no object): the
    # research stage must raise rather than return None as the brief.
    monkeypatch.setattr(crews, "_kickoff_single", lambda _crew: _crew_output(None))
    with pytest.raises(TypeError, match="ResearchBrief"):
        crews.run_research_stage(
            settings=make_settings(),
            gateway=FakeGateway(),
            ledger=_ledger(),
            target_role="Backend Engineer",
            target_company="Acme",
            seniority=SeniorityLevel.MID,
            job_description=_JD,
            cv_text=None,
        )


def test_questions_stage_rejects_wrong_pydantic_type(monkeypatch: pytest.MonkeyPatch) -> None:
    # A ResearchBrief where a QuestionBank is expected (e.g. a task mix-up) must be
    # rejected, not stored as the question bank.
    monkeypatch.setattr(crews, "_kickoff_single", lambda _crew: _crew_output(make_brief()))
    with pytest.raises(TypeError, match="QuestionBank"):
        crews.run_questions_stage(
            settings=make_settings(),
            gateway=FakeGateway(),
            ledger=_ledger(),
            target_role="Backend Engineer",
            target_company="Acme",
            seniority=SeniorityLevel.MID,
            brief=make_brief(),
        )
