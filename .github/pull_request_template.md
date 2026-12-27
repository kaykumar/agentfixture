## What this changes

<!-- One or two sentences, and the issue it closes if there is one (Closes #123). -->

## Checklist

- [ ] Tests cover the change, and `pytest` passes locally (Python 3.10+).
- [ ] `ruff check src tests examples` is clean.
- [ ] Coverage stays at or above 90% (`pytest --cov=agentfixture`).
- [ ] Docs are updated (README, `docs/`), if behaviour or options changed.
- [ ] No real credentials, customer data or calls to real services, in code or tests.
- [ ] New components or adapters pass `agentfixture.testkit.conformance`.
- [ ] The core still depends only on pydantic; anything else is behind an extra.
