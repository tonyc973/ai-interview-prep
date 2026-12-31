"""Auth service tests: registration, login, generic errors, lockout."""

from __future__ import annotations

import pytest
from argon2 import PasswordHasher

from app.config import Settings
from app.db.base import session_scope
from app.db.repositories import LoginAttemptRepository, UserRepository
from app.services import security
from app.services.auth import (
    AccountLocked,
    AuthService,
    EmailAlreadyRegistered,
    InvalidCredentials,
    InvalidEmail,
    WeakPassword,
    _lockout_penalty,
)

STRONG = "tr0ub4dor-galaxy-stew-9173"
EMAIL = "person@example.com"


async def test_register_then_login(settings: Settings, db: None) -> None:
    auth = AuthService(settings)
    user = await auth.register(EMAIL, STRONG)
    assert user.email == EMAIL
    logged_in = await auth.authenticate(EMAIL, STRONG, ip="1.2.3.4")
    assert logged_in.id == user.id


async def test_register_rejects_weak_password(settings: Settings, db: None) -> None:
    auth = AuthService(settings)
    with pytest.raises(WeakPassword):
        await auth.register(EMAIL, "password1234")


async def test_register_rejects_overlong_password(settings: Settings, db: None) -> None:
    # Over the configured ceiling: rejected before any zxcvbn/argon2 work so an
    # unbounded password cannot be used as a DoS lever on registration.
    auth = AuthService(settings)
    overlong = "A1!" + "a" * settings.password_max_length
    with pytest.raises(WeakPassword) as excinfo:
        await auth.register(EMAIL, overlong)
    assert str(settings.password_max_length) in excinfo.value.user_message


async def test_register_rejects_invalid_email(settings: Settings, db: None) -> None:
    auth = AuthService(settings)
    with pytest.raises(InvalidEmail):
        await auth.register("not-an-email", STRONG)


async def test_register_rejects_duplicate(settings: Settings, db: None) -> None:
    auth = AuthService(settings)
    await auth.register(EMAIL, STRONG)
    with pytest.raises(EmailAlreadyRegistered):
        await auth.register(EMAIL.upper(), STRONG)


async def test_wrong_password_is_generic(settings: Settings, db: None) -> None:
    auth = AuthService(settings)
    await auth.register(EMAIL, STRONG)
    with pytest.raises(InvalidCredentials) as exc:
        await auth.authenticate(EMAIL, "the-wrong-password-here", ip="1.2.3.4")
    assert exc.value.user_message == "Invalid email or password."


async def test_unknown_email_is_generic(settings: Settings, db: None) -> None:
    auth = AuthService(settings)
    with pytest.raises(InvalidCredentials) as exc:
        await auth.authenticate("ghost@example.com", STRONG, ip="1.2.3.4")
    assert exc.value.user_message == "Invalid email or password."


async def test_malformed_email_is_generic_and_still_throttled(settings: Settings, db: None) -> None:
    """A malformed login email is refused with the *same* generic error as any
    other failure, and the attempt is still recorded so it counts toward
    throttling.

    Login must never reveal that an email is merely malformed (vs. wrong
    password / unknown account) — that would be an enumeration/validity tell the
    non-login ``register`` path deliberately exposes but ``authenticate`` must
    not. Equally, a malformed email must not be a throttling bypass: the failed
    attempt is persisted by IP, so flooding the login form with garbage emails
    still trips the per-IP lockout. This guards the early
    ``normalize_email``-failure branch in ``authenticate``.
    """
    auth = AuthService(settings)
    for _ in range(settings.login_max_failures):
        with pytest.raises(InvalidCredentials) as exc:
            await auth.authenticate("not-an-email", STRONG, ip="9.9.9.9")
        assert exc.value.user_message == "Invalid email or password."

    # The malformed attempts were recorded, so the IP is now locked out: a
    # subsequent (well-formed) attempt from the same IP is refused as locked.
    with pytest.raises(AccountLocked):
        await auth.authenticate("ghost@example.com", STRONG, ip="9.9.9.9")


async def test_inactive_account_is_rejected_generically_and_still_verifies(
    settings: Settings, db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An inactive account is refused with the same generic error as a wrong
    password, and the (expensive) argon2 verify still runs.

    Skipping the verify for inactive accounts would make their rejection
    measurably faster than an active account's wrong-password rejection, leaking
    account state by timing — the side-channel ``verify_dummy`` closes for
    unknown emails. This guards the equal-timing branch in ``authenticate``.
    """
    auth = AuthService(settings)
    await auth.register(EMAIL, STRONG)
    async with session_scope() as session:
        stored = await UserRepository(session).get_by_email(EMAIL)
        assert stored is not None
        stored.is_active = False  # committed on scope exit

    calls: list[str] = []
    real_verify = security.verify_password

    def _spy(password_hash: str, password: str) -> bool:
        calls.append(password_hash)
        return real_verify(password_hash, password)

    monkeypatch.setattr(security, "verify_password", _spy)

    # Even the correct password is refused once the account is inactive.
    with pytest.raises(InvalidCredentials) as exc:
        await auth.authenticate(EMAIL, STRONG, ip="1.2.3.4")
    assert exc.value.user_message == "Invalid email or password."
    assert calls, "argon2 verify must run even for an inactive account"


async def test_lockout_after_repeated_failures(settings: Settings, db: None) -> None:
    auth = AuthService(settings)  # login_max_failures = 3 in test settings
    await auth.register(EMAIL, STRONG)
    for _ in range(settings.login_max_failures):
        with pytest.raises(InvalidCredentials):
            await auth.authenticate(EMAIL, "nope-nope-nope", ip="9.9.9.9")
    # Now locked — even the correct password is refused.
    with pytest.raises(AccountLocked):
        await auth.authenticate(EMAIL, STRONG, ip="9.9.9.9")


async def test_lockout_is_enforced_per_account_without_a_client_ip(
    settings: Settings, db: None
) -> None:
    """Per-account lockout still trips when the request carries no client IP.

    ``authenticate`` accepts ``ip: str | None`` — a client IP is not always
    available (e.g. NiceGUI behind a proxy that strips it), and the signature
    deliberately allows ``None``. Every other lockout test supplies an IP, so
    the per-account branch is only ever exercised alongside the per-IP one. Here
    the IP is ``None`` throughout, so ``failures_for_ip_since`` contributes
    nothing and the lockout must rest entirely on the per-account failure count
    (and on resolving the last-failure timestamp from the account alone, with no
    IP timestamp to fall back on). A regression that leaned on the IP branch —
    or mishandled the IP-less last-failure resolution — would let brute-force
    attempts past the throttle whenever the source IP is unknown.
    """
    auth = AuthService(settings)  # login_max_failures = 3 in test settings
    await auth.register(EMAIL, STRONG)

    for _ in range(settings.login_max_failures):
        with pytest.raises(InvalidCredentials):
            await auth.authenticate(EMAIL, "nope-nope-nope", ip=None)

    # The account is locked purely on its own failure count, and the lockout is
    # reported even when queried without an IP.
    remaining = await auth.lockout_remaining(EMAIL, None)
    assert remaining is not None
    assert remaining > 0

    # Even the correct password is refused while the per-account lockout holds.
    with pytest.raises(AccountLocked):
        await auth.authenticate(EMAIL, STRONG, ip=None)


async def test_lockout_is_enforced_per_ip_across_distinct_emails(
    settings: Settings, db: None
) -> None:
    """Per-IP throttling blocks credential stuffing from a single source.

    SECURITY.md promises lockout is computed per account *and* per IP. Every
    other lockout test hammers one email, so the per-account counter alone
    reaches the threshold and would mask a regression in the IP branch. Here no
    single account ever reaches ``login_max_failures`` — each distinct email
    fails exactly once — yet the shared IP accumulates the threshold, so a
    *fresh* account becomes locked from that IP while remaining reachable from a
    clean IP (proving the lock is IP-scoped, not global).
    """
    auth = AuthService(settings)  # login_max_failures = 3 in test settings
    shared_ip = "7.7.7.7"

    # One failure each against a different (non-existent) email, all one IP.
    for i in range(settings.login_max_failures):
        with pytest.raises(InvalidCredentials):
            await auth.authenticate(f"spray{i}@example.com", "nope-nope-nope", ip=shared_ip)

    # No individual account hit the per-account threshold: one of the sprayed
    # emails, checked from an unrelated clean IP, is not locked on its own.
    assert await auth.lockout_remaining("spray0@example.com", "5.5.5.5") is None

    # A brand-new victim account is nonetheless locked out from the shared IP...
    assert await auth.lockout_remaining("victim@example.com", shared_ip) is not None
    with pytest.raises(AccountLocked):
        await auth.authenticate("victim@example.com", "nope-nope-nope", ip=shared_ip)

    # ...but the very same attempt from a different, clean IP is not locked
    # (it fails as generic invalid credentials, not AccountLocked).
    with pytest.raises(InvalidCredentials):
        await auth.authenticate("victim@example.com", "nope-nope-nope", ip="8.8.8.8")


async def test_lockout_remaining_reports_seconds(settings: Settings, db: None) -> None:
    auth = AuthService(settings)
    await auth.register(EMAIL, STRONG)
    for _ in range(settings.login_max_failures):
        with pytest.raises(InvalidCredentials):
            await auth.authenticate(EMAIL, "nope-nope-nope", ip="9.9.9.9")
    remaining = await auth.lockout_remaining(EMAIL, "9.9.9.9")
    assert remaining is not None
    assert remaining > 0


async def _seed_failures(email: str, ip: str, count: int) -> None:
    """Persist ``count`` failed login attempts for (email, ip) back to back."""
    async with session_scope() as session:
        attempts = LoginAttemptRepository(session)
        for _ in range(count):
            await attempts.record(email=email, ip=ip, success=False)


async def test_lockout_penalty_escalates_with_each_additional_failure(
    settings: Settings, db: None
) -> None:
    """Each failure past the threshold doubles the lockout window — the
    exponential backoff SECURITY.md (and the showcase) advertise.

    The lockout math lives in ``lockout_remaining``. Every other lockout test
    only asserts that *some* positive time remains once the threshold is
    crossed, so a regression that flattened the curve to a constant delay would
    pass them all. Here we seed a precise number of failures and pin the penalty
    curve itself: ``base * 2**overage`` where ``overage = failures - max_failures``.
    """
    auth = AuthService(settings)

    previous = 0.0
    for extra in range(4):  # overage 0,1,2,3 — all below the cap in test settings
        failures = settings.login_max_failures + extra
        # A fresh (email, ip) per step so the failure count is exactly `failures`.
        email, ip = f"escalate{extra}@example.com", f"3.3.3.{extra}"
        await _seed_failures(email, ip, failures)

        remaining = await auth.lockout_remaining(email, ip)
        assert remaining is not None

        expected = settings.login_lockout_base_seconds * (2**extra)
        # Sub-second elapsed since the just-seeded failure, so `remaining` sits
        # just under the full penalty rather than exactly on it.
        assert expected - 1.5 < remaining <= expected
        assert remaining > previous  # strictly increasing with each failure
        previous = remaining


async def test_lockout_penalty_is_capped_at_the_configured_maximum(
    settings: Settings, db: None
) -> None:
    """No matter how many failures pile up, the lockout is clamped to
    ``login_lockout_max_seconds``.

    Without the clamp, ``base · 2**overage`` grows without bound, so a flood of
    attempts would push the retry delay to an effectively permanent lockout. At
    this many failures the uncapped value (``2 · 2**20``) overshoots the cap by
    orders of magnitude, so the clamp must engage.
    """
    auth = AuthService(settings)
    email, ip = "flood@example.com", "4.4.4.4"
    await _seed_failures(email, ip, settings.login_max_failures + 20)

    remaining = await auth.lockout_remaining(email, ip)
    assert remaining is not None
    assert remaining <= settings.login_lockout_max_seconds
    assert remaining > settings.login_lockout_max_seconds - 1.5


def test_lockout_penalty_follows_the_exponential_curve() -> None:
    # Below saturation the penalty is exactly base * 2**overage.
    assert _lockout_penalty(base_seconds=2, max_seconds=10_000, overage=0) == 2
    assert _lockout_penalty(base_seconds=2, max_seconds=10_000, overage=1) == 4
    assert _lockout_penalty(base_seconds=2, max_seconds=10_000, overage=3) == 16
    assert _lockout_penalty(base_seconds=5, max_seconds=10_000, overage=4) == 80


def test_lockout_penalty_clamps_to_the_maximum() -> None:
    assert _lockout_penalty(base_seconds=2, max_seconds=60, overage=20) == 60


def test_lockout_penalty_exponent_is_bounded_for_attacker_sized_overage() -> None:
    """A sustained flood can push the failure count — and thus ``overage`` — into
    the millions. The exponent is clamped to the saturation point, so an enormous
    ``overage`` returns the cap immediately instead of building a huge integer,
    and the clamp never changes a result: at or past the saturation exponent the
    penalty already equals the cap, matching the unclamped definition.
    """
    cap = 900
    saturation = cap.bit_length()
    # One below saturation still follows the raw curve (clamp is inert here).
    assert _lockout_penalty(base_seconds=2, max_seconds=cap, overage=saturation - 1) == min(
        2 * 2 ** (saturation - 1), cap
    )
    # At saturation and for an attacker-sized overage, the result is exactly the
    # cap — and the second call does not depend on the full 2**overage integer.
    assert _lockout_penalty(base_seconds=2, max_seconds=cap, overage=saturation) == cap
    assert _lockout_penalty(base_seconds=2, max_seconds=cap, overage=5_000_000) == cap


async def test_login_upgrades_outdated_password_hash(settings: Settings, db: None) -> None:
    """A correct login transparently re-hashes credentials stored with weaker,
    outdated argon2 parameters (the opportunistic upgrade in authenticate)."""
    auth = AuthService(settings)
    user = await auth.register(EMAIL, STRONG)

    # Overwrite the stored hash with one made using deliberately weak parameters,
    # which the current (default) hasher must flag as needing a rehash.
    weak_hash = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash(STRONG)
    assert security.needs_rehash(weak_hash)  # precondition
    async with session_scope() as session:
        users = UserRepository(session)
        stored = await users.get_by_email(EMAIL)
        assert stored is not None
        await users.set_password_hash(stored, weak_hash)

    logged_in = await auth.authenticate(EMAIL, STRONG, ip="1.2.3.4")
    assert logged_in.id == user.id

    async with session_scope() as session:
        refreshed = await UserRepository(session).get_by_email(EMAIL)
    assert refreshed is not None
    assert refreshed.password_hash != weak_hash  # it was upgraded
    assert not security.needs_rehash(refreshed.password_hash)
    assert security.verify_password(refreshed.password_hash, STRONG)


async def test_login_keeps_current_password_hash(settings: Settings, db: None) -> None:
    """A login with an already-current hash must not needlessly re-hash it."""
    auth = AuthService(settings)
    await auth.register(EMAIL, STRONG)
    async with session_scope() as session:
        before = await UserRepository(session).get_by_email(EMAIL)
        assert before is not None
        original_hash = before.password_hash

    await auth.authenticate(EMAIL, STRONG, ip="1.2.3.4")

    async with session_scope() as session:
        after = await UserRepository(session).get_by_email(EMAIL)
    assert after is not None
    assert after.password_hash == original_hash


async def test_new_user_defaults_to_dark_mode(settings: Settings, db: None) -> None:
    # Regression: dark is the app-wide default (the login/register pages and the
    # theme's storage fallback both render dark), so a freshly-registered account
    # must persist dark too — otherwise the first login flips the UI to the light
    # variant the instant the user signs in. Assert the model default on a user
    # read back from the DB (not just the in-session instance).
    auth = AuthService(settings)
    created = await auth.register(EMAIL, STRONG)
    refreshed = await auth.get_user(created.id)
    assert refreshed is not None
    assert refreshed.dark_mode is True


async def test_set_dark_mode(settings: Settings, db: None) -> None:
    # Flip away from the dark default so this exercises the write (a no-op
    # set_dark_mode would otherwise pass against the default-True preference).
    auth = AuthService(settings)
    user = await auth.register(EMAIL, STRONG)
    await auth.set_dark_mode(user.id, False)
    refreshed = await auth.get_user(user.id)
    assert refreshed is not None
    assert refreshed.dark_mode is False
