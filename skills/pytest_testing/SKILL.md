---
name: pytest_testing
description: Writing and running pytest tests - layout, fixtures, isolation, parametrization, testing web apps and DB code, coverage.
triggers: test, tests, pytest, unit test, unit tests, testing, coverage, fixture, fixtures, tdd
activate_cmd: \bpytest\b
activate_path: (^|/)(tests?/|test_[^/]*\.py$|conftest\.py$)
---
## Layout
- Tests in `tests/`, files `test_<module>.py`, functions `test_<expected_behavior>`.
- Make the package importable when running `python -m pytest` from the project root
  (`python -m` puts the CWD on sys.path); an empty root `conftest.py` also works.
- Shared fixtures in `tests/conftest.py`.

## What a good test looks like
- One behavior per test; Arrange / Act / Assert; assert on outputs AND side effects.
- Cover the happy path, invalid input, missing resources, boundaries (0, 1, max, empty),
  and every bug you fixed (a regression test that fails without the fix).
- Tables of cases -> `@pytest.mark.parametrize`, not copy-paste.
- Isolation: no shared mutable state, no dependence on test order, no network, no sleeps.
  Files and databases go to `tmp_path`; patch env/config with `monkeypatch`.

## Testing a web application
- Prefer the framework's in-process test client over starting a server.
- Build the app through a factory that takes its config (e.g. DB path) so every test can get
  a fresh instance; if the app has startup/lifespan hooks, use the client as a context manager
  so they run.
- Assert status codes and response bodies; test validation errors and not-found cases explicitly.

## Testing code that uses a database
- A fresh database per test (`tmp_path / "test.db"`), created through the real schema/migration
  code — that also tests the migrations.

## Running
- `run_pytest` tool (compact output) or `python -m pytest -q --tb=short`.
- One test: `python -m pytest -q path/test_x.py::test_name`; stop early: `-x`; failed only: `--lf`.
- Coverage if pytest-cov is installed: `python -m pytest --cov=<pkg> --cov-report=term-missing`.

## Fixing failures
Read the assertion diff, decide whether the code or the test contradicts the spec, fix that one.
Never delete or weaken a test just to make it pass.
