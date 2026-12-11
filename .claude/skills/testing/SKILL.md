---
name: testing
description: Use when writing, organizing, or speeding up tests for Python libraries or web app back ends. Covers the unit/integration split, marking and excluding tests that hit unowned code or live services, and the "don't mock what you don't own" alternative-implementations pattern.
applies-to: [python, webapp]
---

# Testing

## Purpose
Keep the default test run fast, cheap, and deterministic. Tests that reach into code or services you don't own belong to an integration phase that does not run by default. Avoid brittle mocking of third-party interfaces by owning the boundary instead.

## The two phases

- **Unit tests — the default run.** Fast, offline, deterministic. No network, no real database, no filesystem beyond `tmp_path`, no clock/UUID/randomness you can't control. These run on every change and in CI by default. Aim for milliseconds per test.
- **Integration tests — opt-in only.** Anything that exercises *unowned* code or a real service (a live database, an external HTTP API, a message broker, a browser). These are marked and **excluded from the default run**; they run only when explicitly requested (a dedicated integration phase, a nightly job, or a manual `-m integration`).

The dividing question is ownership, not speed: *does this test depend on code or a service I don't control?* If yes, it's integration.

## Marking & excluding integration tests (pytest)

Register the marker and exclude it by default in `pyproject.toml`:

```toml
[tool.pytest.ini_options]
addopts = '-m "not integration"'
markers = [
    'integration: touches unowned code or live services (DB, HTTP, browser); excluded from the default run',
]
```

Then:

```python
import pytest

@pytest.mark.integration
async def test_against_real_postgres(pg_dsn):
    ...
```

- Default `pytest` → unit only.
- `pytest -m integration` → integration only.
- `pytest -m 'integration or not integration'` (or `--override-ini addopts=`) → everything.

Never let an unmarked test silently depend on a live service — that's how a "unit" suite becomes slow and flaky.

## Don't mock what you don't own

When you find yourself heavily mocking a third-party interface (a DB driver like `asyncpg`, an SDK, an HTTP client's internals), stop and introduce **your own object at the right level of abstraction** — a clear, maintainable bridge to that third party — then provide more than one real implementation of *that*:

- A production implementation that wraps the third-party library.
- A simple, dependency-free implementation for tests, prototyping, and lightweight production use.

This is **not** mocking in the brittle sense — both are real, usable implementations. Example: rather than mocking `asyncpg`, define your own `DataDB` interface with a PostgreSQL-backed implementation *and* an in-memory one built from plain lists/dicts/`numpy`. The in-memory version gives fast, reliable unit tests with no fragile patching — and ships as a genuine feature (no-dependency mode). The Postgres-backed path is then what your *integration* tests cover.

Reference: Hynek Schlawack, ["Don't Mock What You Don't Own" in 5 Minutes](https://hynek.me/articles/what-to-mock-in-5-mins/).

## HTTP boundaries

Let callers inject the client — accept an `httpx.AsyncClient` parameter instead of constructing one inside your function. Tests then pass a client with a mock transport, no patching required:

```python
from http import HTTPStatus
import httpx

test_client = httpx.AsyncClient(
    transport=httpx.MockTransport(
        lambda request: httpx.Response(HTTPStatus.NOT_FOUND, content='Not Found')
    )
)
```

For richer request/response scripting, use [`pytest-httpx`](https://github.com/Colin-b/pytest_httpx). Real HTTP calls to a live endpoint stay behind `@pytest.mark.integration`.

## Async mocks: leave no coroutine un-awaited

A `RuntimeWarning: coroutine '…' was never awaited` in a test run is a signal, not noise. Usually a mock caused
it, but once there are dozens, a real dropped call hides among them. Keep the count at zero. The two usual causes:

- **A bare mock for a fire-and-forget scheduler** (`asyncio.create_task`, a `spawn_background` helper) drops the
  coroutine it's handed, and nothing checks what was scheduled. Use a collecting stand-in that closes what it
  collects:

  ```python
  @pytest.fixture
  def spawned():
      '''Stand-in for a fire-and-forget scheduler: patch it with side_effect=spawned.append, assert on what
      was scheduled, and every coroutine is closed at teardown instead of leaking.'''
      coros = []
      yield coros
      for c in coros:
          if hasattr(c, 'close'):
              c.close()

  def test_refusal_notifies_admins(spawned):
      with patch('app.spawn_background', side_effect=spawned.append):
          ...
      assert [c.cr_code.co_name for c in spawned] == ['notify_admins']
  ```

  When you patch an async function whose result goes straight to such a scheduler, use `new=MagicMock()`.
  Otherwise `patch` creates an `AsyncMock`, and calling it creates yet another coroutine.
- **A fake response that is itself a mock.** Awaiting an `AsyncMock` method returns another mock, so
  `resp.get('messages')` in the code under test yields a coroutine. A surrounding `except` then takes the
  fallback path, and the test passes without testing what it claims to. Give awaited calls plain return values
  (`client.fetch.return_value = {'messages': []}`), and make the method the code actually calls be the one that
  fails — not some internal helper it may never reach.

**Finding them.** Python reports the warning when the coroutine is garbage-collected, so it appears under a
later, unrelated test. A throwaway plugin pins each warning on the test that caused it:

```python
# gc_each_test.py; run: PYTHONPATH=<its dir> pytest -p gc_each_test
import gc
import pytest

@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item):
    yield
    gc.collect()
```

Add `PYTHONTRACEMALLOC=25` to a run of just the flagged tests to see where each coroutine was created. Don't use
it on a full run — it can slow a suite by an order of magnitude.

Once the count is zero, consider `filterwarnings = ['error::RuntimeWarning']` to keep it there. Don't start with
it in a suite that already has these warnings: they fire during garbage collection, so the failure lands on the
wrong test.

## Native extensions (optional accelerators)

When a module has both a compiled accelerator and a pure-Python fallback:

- **Behaviour tests are unit tests** — parametrise over the import so the pure *and*
  compiled paths face the identical assertions. A divergence between them is a bug, and the
  pure path must run even where no toolchain exists.
- **Test the fallback itself** — force the C import to fail and assert the pure version
  answers identically and logs the degradation (no silent `except ImportError: pass`).
- **Building/importing the wheel across the platform × Python matrix is integration** —
  it needs real toolchains (`cibuildwheel`). Mark/segregate it; keep it out of the fast run.

See the `python-c` skill for the packaging and C-API side of this.

## Regression tests must have teeth
A test added with a bug fix must **fail without the fix**. A test that passes against
*both* the buggy and the fixed code proves nothing — it's false coverage. Confirm it
actually catches the regression: run it against the unpatched code (`git stash` the fix),
or construct the input so the old behaviour provably diverges. Real example: a "handles
odd paths" test using a path with *spaces* passed against both old and new code because
the underlying library tolerated spaces — only a path with the genuinely-mishandled
character (`?`) exercised the fix. Pick the input that breaks the old code, not merely a
plausible-looking one.

## Assertions, flakes and scope

- **Assert the contract, not the implementation.** Check what the caller depends on (inputs to outputs, state
  before to state after). A test that restates the code step by step passes for the same reason the code is wrong,
  and one that breaks on a rename without a behaviour change tests the wrong thing.
- **Check the request, not just the canned response.** When faking an outbound call, assert what was sent (body,
  params, headers); serialization bugs hide behind a mocked response.
- **Pin time and timezone.** Inject a clock or freeze time in any test that touches dates, and set `TZ=UTC` for the
  suite. A test that passes only in your timezone, or only before midnight, is a flake with a schedule.
- **A flaky test is a defect.** Report it and quarantine it visibly (a marked skip with a reason). Never rerun
  until green and call that a pass.
- **Name characterization tests.** A test that pins current behaviour before a refactor says so in its name or
  docstring, so nobody reads it as the specification.
- **No first suite as a side effect.** A repo with no tests doesn't get a runner, layout and CI step slipped into a
  bug fix. Propose it as its own task.
- **Optional: mutation testing for high-stakes code.** Where code handles auth, money or parsing, one `mutmut` run
  scoped to that module shows lines that execute but aren't really checked. Fix the surviving mutants; ignore the
  score.

## Checklist
- Default run is unit-only, offline, and deterministic.
- Every test that hits unowned code or a live service is `@pytest.mark.integration` and excluded by default.
- No mocking of third-party internals — own the boundary, ship a real in-memory alternative.
- HTTP code accepts an injected `AsyncClient`; tests use `MockTransport` / `pytest-httpx`.
- No "coroutine … was never awaited" warnings: scheduler mocks collect and close, and awaited fakes return plain values.
- No hidden dependence on wall-clock, randomness, or external state; control these via fixtures/injection.
- Optional native accelerators are tested against their pure-Python fallback (same assertions), and the matrix build is integration-only.
- Regression tests fail without the fix — verified, not assumed.
- Tests assert the caller's contract (and outbound requests), not implementation steps; dates use a fixed clock and `TZ=UTC`.
- Flaky tests are reported and visibly quarantined, never rerun until green.

## References
- `snippets/python.md` / `snippets/webapp.md` — preferred test tooling (`pytest`, `pytest-asyncio`, `pytest-httpx`, `pytest-mock`).
- `code-review` skill — reviews flag unmarked integration tests and unowned-interface mocking.
