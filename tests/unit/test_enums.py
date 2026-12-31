"""Unit tests for domain enum helpers.

``SessionStatus.is_terminal`` is the single source of truth for "the prep
pipeline has stopped moving". The session page's poll timer relies on it to stop
refreshing (``app/ui/pages/session.py``), so a drift between the terminal set
here and the statuses the pipeline can actually rest in would either spin the
timer forever or freeze the UI before the work is done. These tests pin the full
truth table so adding or renaming a status can't silently change which states
count as terminal.
"""

from __future__ import annotations

from app.domain.enums import SessionStatus

# The non-terminal (still-working) states, kept explicit so a newly added status
# must be classified here on purpose rather than defaulting to "not terminal".
_IN_FLIGHT = {
    SessionStatus.PENDING,
    SessionStatus.RESEARCHING,
    SessionStatus.GENERATING,
}
_TERMINAL = {SessionStatus.READY, SessionStatus.FAILED}


def test_terminal_and_in_flight_partition_every_status() -> None:
    # Guards against a status that is neither classified (a gap) nor both
    # (an overlap) — either would mean the poll logic has an undefined case.
    assert set(SessionStatus) == _TERMINAL | _IN_FLIGHT
    assert _TERMINAL.isdisjoint(_IN_FLIGHT)


def test_terminal_statuses_report_terminal() -> None:
    assert all(status.is_terminal for status in _TERMINAL)


def test_in_flight_statuses_report_not_terminal() -> None:
    assert not any(status.is_terminal for status in _IN_FLIGHT)
