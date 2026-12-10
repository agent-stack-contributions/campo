# Tests

Automated unit, contract, and integration test suites for Campo's control plane,
deployment configuration, and stack components.

- `tests/test_*.py`: unit and contract tests across `control_plane/`, `config/`, and
  `deploy/`.
- `tests/forgejo/`: Forgejo policy, delivery, runner, and access integration tests.
- `tests/native_hermes_hire/`: managed Hermes profile hiring and isolation tests.
- `tests/fixtures/`: synthetic test fixtures (including advisory trace samples and
  routing failure logs).

Run the default suite with `mise exec -- pytest -q`. Tests requiring Docker, KVM, or
network access declare explicit pytest markers in `pyproject.toml`.
