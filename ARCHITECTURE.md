# Architecture

## Layering

```
app/config.py        configuration (pydantic-settings)
app/main.py          NiceGUI entrypoint + /healthz
app/domain/          pure enums — no IO
app/db/              SQLAlchemy models, repositories, session, Alembic, bootstrap
app/services/        business logic (auth, sessions, interview, usage, security)
app/agents/          gateway, crew_llm, crews, prompts, schemas, pricing
app/ui/              NiceGUI pages + components — presentation only
app/middleware/      auth gate
```

**Dependency rule:** `ui → services → (db repositories | agents)`. The UI never
imports the DB or CrewAI; services never build SQL inline (only repositories do);
the agents layer never touches the DB (the service layer bridges them).

## The LLM gateway (single chokepoint)

`openai` is imported in exactly one module: `app/agents/gateway.py`. The gateway
owns the OpenAI sync + async clients and provides text/structured completion
methods that:

- retry transient errors (`RateLimitError`, timeouts, connection, 5xx) with
  exponential backoff + jitter (tenacity), with our own attempt budget;
- map provider errors to typed, **user-safe** exceptions (`RateLimited`,
  `LLMTimeout`, `ContextOverflow`, `CostLimitExceeded`, …);
- extract token usage and compute USD cost (`pricing.py`);
- normalize request params per model family — e.g. drop `temperature` for
  reasoning ("o" series) models, which reject any non-default value with a 400;
- enforce hard cost caps **before** each call;
- log every call (model, latency, tokens, cost, ids) — never prompt text at INFO.

### Why a custom CrewAI `BaseLLM`

CrewAI 1.x lets an agent use a custom `BaseLLM`. `app/agents/crew_llm.py`
implements `GatewayLLM(BaseLLM)` whose `call()` delegates to the gateway, so the
research→questions crew's traffic flows through the same retries/caps/accounting
as everything else — instead of CrewAI's own OpenAI client.

### Accounting & caps (gateway stays DB-free)

The gateway never touches the database. It enforces caps against a `UsageLedger`
that the **service layer** seeds with already-persisted spend (`UsageService`),
then persists the ledger's entries afterward. This keeps the gateway pure and
trivially fakeable in tests, while caps still hold across process restarts
(seed = real running total from `usage_records`).

## Session-creation pipeline (CrewAI)

Two sequential single-agent crews with an explicit brief handoff, run off the
event loop via `asyncio.to_thread`:

```mermaid
flowchart LR
    A[create_session] --> B[status: RESEARCHING]
    B --> C["Role Researcher (crew) → ResearchBrief"]
    C --> D[status: GENERATING, persist brief]
    D --> E["Question Architect (crew) → QuestionBank"]
    E --> F[status: READY, persist questions]
    C -. on error .-> X[status: FAILED + user-safe message]
    E -. on error .-> X
```

Outputs are validated Pydantic models (`ResearchBrief`, `QuestionBank`) via
`output_pydantic`. Splitting into two stages gives true `RESEARCHING → GENERATING
→ READY` progress and persists the brief as soon as it's ready.

## Live mock interview (stateful, NOT a crew)

The interview is a turn loop owned by `InterviewService` — **one interviewer LLM
call per turn**, with state in the database. It is deliberately *not* a single
`crew.kickoff()`.

```mermaid
sequenceDiagram
    actor C as Candidate
    participant UI as Interview page
    participant S as InterviewService
    participant G as LLM Gateway
    participant DB as Database

    C->>UI: open interview
    UI->>S: start(session)
    S->>G: InterviewTurn (Q1)
    S->>DB: persist interviewer turn
    S-->>UI: state (Q1)
    loop each answer
        C->>UI: type answer
        UI->>S: submit_answer(text)
        S->>DB: persist candidate turn
        alt more questions remain
            S->>G: next InterviewTurn (adaptive)
            S->>DB: persist interviewer turn
        else last question answered
            S->>DB: interview_status = COMPLETED
        end
        S-->>UI: updated state
    end
    C->>UI: request feedback
    UI->>S: evaluate()
    S->>G: EvaluationReport (with transcript + rubrics)
    S->>DB: persist report, status = EVALUATED
    S-->>UI: report (radar chart, scores, plan)
```

Each turn seeds a fresh `UsageLedger` from persisted spend, makes one structured
call, and persists the entry — so cost caps hold across the multi-request
interview.

## Persistence

- Async SQLAlchemy 2.x; SQLite by default, Postgres by changing `APP_DATABASE_URL`.
- Portable types only; enums stored as non-native `VARCHAR + CHECK`
  (`native_enum=False`) so the schema is identical across engines.
- A constraint **naming convention** on the metadata makes Alembic autogenerate
  deterministic. The baseline migration is committed; `app.main` runs
  `alembic upgrade head` on startup.

## Decisions (resolved ambiguities → stricter/cleaner option)

- **Live pipeline progress is in-memory, not persisted.** The session page shows
  an activity log and the structured output streaming in (`app/services/pipeline_progress.py`,
  fed by the gateway's optional `on_progress` streaming in `complete_structured_sync`).
  It is a live view only, kept per process and bounded to the latest 100 runs; the
  durable outcome (status, brief, questions, usage records) stays in the database,
  and after a restart the page falls back to the stored status. The page builds the
  live panel once and updates it in place (no periodic re-render), and the log
  states plainly that the researcher uses no live web search.
- **Project location.** Built in `ai-interview-prep/` (a dedicated git repo), not
  scattered into `$HOME`, which contains unrelated projects.
- **All LLM traffic through the gateway.** Even CrewAI's crew calls route through
  `GatewayLLM → LLMGateway`, rather than letting CrewAI use its own client. This
  is what makes "never import openai outside the gateway" literally true.
- **Evaluator via the gateway, not a crew.** The Evaluator persona runs as a
  single structured gateway call (like the interviewer) rather than a
  `crew.kickoff()`. Rationale: the turn loop already lives outside crews, this
  keeps cost-capping and deterministic testing uniform, and it still honors
  "evaluation runs as a final task on demand." The research→questions pipeline
  *does* use real CrewAI crews.
- **Naive UTC everywhere.** All timestamps are stored and compared as naive UTC
  (`utcnow()`), because SQLite drops tzinfo on read; mixing aware/naive otherwise
  corrupts datetime math and `created_at >= since` filters. Consistent and
  portable to Postgres.
- **Cost caps enforced against a seeded ledger.** The gateway is DB-free; the
  service seeds caps from persisted spend and persists afterward (see above).
- **Unknown models are costed at a conservative upper bound.** `pricing.cost_usd`
  feeds those hard cost caps, so a model missing from the price table is billed at
  the *maximum* known input and output rates — never the cheapest. An unrecognized
  model then over-counts rather than under-counts spend: under-counting is the
  unsafe direction for a budget cap (it would let real spend exceed the configured
  cap before the ledger trips), so the cap instead errs toward refusing calls
  slightly early. The gateway still logs `llm.unknown_model_pricing` so an operator
  can add the model to `PRICES` and restore exact accounting.
- **Question-bank counts are guided, not schema-enforced.** Prompts request
  ~10/8/5 questions; the schema makes each category list a required field but does
  not constrain its length (list-length limits are deliberately avoided — see the
  schema-design note in `app/agents/schemas.py`), so a slightly-off model response
  still validates and degrades gracefully instead of hard-failing.
- **Background pipeline via `asyncio.to_thread`.** Keeps services framework-
  agnostic (no NiceGUI import in services) while never blocking the event loop;
  the UI backgrounds the coroutine and polls `status`.
- **Numeric guardrail config fails fast.** On top of the required-secret checks,
  the operational/security bounds (cost caps, request timeout, retry budget,
  JD/CV limits, interview length, and the login-lockout settings) are validated
  at startup: amounts must be `> 0`, counts `>= 1`, and the lockout *max* must be
  `>= base`. These are not loosened by a bad value — a `0` cost cap refuses every
  call and a `0` lockout base disables login throttling entirely — so an invalid
  value is rejected with a readable `ConfigError` rather than silently shipping a
  half-working, guardrail-free deployment.
- **Log level fails fast too.** `APP_LOG_LEVEL` is validated against the names
  `logging` can resolve and canonicalized to upper case. `configure_logging`
  otherwise silently falls back to INFO for any unknown value, so a typo
  (`EROR`, `verbose`) would ship the wrong verbosity unnoticed — e.g. an operator
  who set `ERROR` to quiet a production stream would instead get INFO noise. It is
  rejected at startup like the numeric guardrails rather than degrading quietly.
- **Registration reveals email-taken.** A deliberate UX trade-off (no email
  verification in v1); login remains fully non-enumerable.
- **Passwords are length-bounded (min *and* max).** On top of the minimum length,
  a configurable maximum (`APP_PASSWORD_MAX_LENGTH`, default 128) is enforced
  before zxcvbn or argon2 run. zxcvbn's cost grows super-linearly with length and
  argon2 hashes the full password, so an unbounded password on the unthrottled
  registration path would be a cheap DoS lever; capping it closes that. argon2 is
  still used (no bcrypt 72-byte truncation), so the cap is a resource ceiling, not
  a correctness crutch.
