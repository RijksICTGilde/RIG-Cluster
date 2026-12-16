# Review

Lees eerst `workflow/regels.md`: de harde regels die elke ronde gelden.

Checklist for reviewing a PR on this repo. Most of these are strong expectations, not absolute gates: apply judgement, but if you skip one, say why in the review. The one **hard, non-negotiable gate is mergeability** - see "The bar for approve" at the bottom. A branch that isn't green does not get approved, however good the rest is.

## Code quality

- UI components come from the NLDD Designsysteem (`<nldd-*>`, `@nldd/design-system`). A plain `<button>` where `<nldd-button>` belongs is a finding, and so is a new `<c-*>` tag: Lord of the Components is legacy. Existing `<c-*>` in markup the change touches anyway may be replaced by the NLDD equivalent; it is not a finding when it stays.
- No duplicated logic. Look for similarly named patterns elsewhere before accepting a new helper; prefer reuse (DRY).
- Methods live in the file/class where they belong (connectors for external calls, managers for orchestration, services for business logic, forms for wizard/edit behaviour).
- Python imports are at the top of the file, never inline or local. Verify with `ruff check --select I`.
- **Post-dev validation is the merge gate, not a checklist suggestion.** `uv run ruff check .`, `uv run ruff format --check .`, and `task typecheck` must ALL be clean. A single lint error or type error means the branch is not mergeable → verdict **rework**, never approve.

## Test coverage

The goal: a reviewer should be able to see that every behaviour the PR changes is exercised by a test. Match the test type to what changed.

- **API endpoints.** Any added or changed endpoint should have a test. The current surface is dynamic - read it from the OpenAPI spec of a running instance (`https://zad.sandbox.rijksapp.dev/openapi.json`, or `http://localhost:9595/openapi.json` under skaffold) rather than a hand-kept list. Cover the auth mode (per-project `X-API-Key`, admin/master key, or session), the success path, and at least the obvious failure (missing/invalid key, unknown project, validation error). Router/unit tests live at `tests/test_*_router.py`; cross-cutting API behaviour in `tests/integration/`.

- **Project-file changes.** If the change creates, updates, or deletes a project file, verify the *file*, not just the HTTP response. In unit tests, assert against the `save_and_commit_project` / `get_contents` path in `project_manager.py`. In sandbox E2E, read the resulting YAML back from the Forgejo `zad-projects` repo with `ForgejoClient` (the pattern in `tests/e2e/test_sandbox_flows.py`). A green 200 that did not actually write the file is the classic silent failure here.

- **UI and wizard flows.** Any change to the create wizard, the edit wizard, a modal mini-wizard (identity, team/member management, services/add-service, backup/restore, the "webadres wijzigen" domain edit), or the self-service portal should have a Playwright test in `tests/e2e/`. Use `WizardHelper` / `EditModalHelper`. Cover the happy path plus the validation/error rendering the change touches - modal-edit wizards have historically swallowed failures silently, so assert that errors are actually shown.

- **Lifecycle-affecting changes.** If the change alters how a project is provisioned, deployed, or torn down, prefer a live-sandbox test (`-m "e2e and sandbox"`) that drives it through the real UI/API and verifies the outcome against Forgejo and/or the cluster.

- **Run what you touched.** Only run tests for changed files - `task test-changed`, or `uv run pytest tests/<file> -x -q --tb=short` for the files you name yourself; never the whole suite. Not the fast layer either (`task test`) and not the broad layer (`task test-wide`): both run on `main` after the merges (`merge.md`), bundled. The live groups belong to the phase before the merge, not to every review round; `docs/development/toetsen.md` has the layers. Coverage floor is 71% (`fail_under` in `pyproject.toml`).

## When something is missing

If a PR changes an endpoint, a project-file write, or a UI/wizard flow without a corresponding test, call it out and, where practical, add the test. New components that don't exist yet go on a card on the ZAD project board with a detailed request rather than a raw `<button>` workaround.

## The bar for approve

**Approve means the branch is mergeable.** That is a hard gate, not a judgement call:

- `uv run ruff check .` clean, `uv run ruff format --check .` clean, `task typecheck` clean.
- The tests for what the PR touched pass (`task test-changed`, or `uv run pytest tests/<file> -x -q --tb=short`). You do not need to run the broad layer, the live groups or the e2e suite yourself - the broad layer runs in CI on the PR and on `main` after the merges (`merge.md`), the others need a live sandbox - but everything you *can* run for the changed code must pass.
- **No violation of `workflow/regels.md` in an added or changed line.** One is rework, like a lint error: the rules are hard, and a branch that breaks one is not mergeable.
- **Every point of the plan is delivered, or the deviation is on the PR with its reason.** Walk the plan point by point and write per point whether it was delivered; a point that is silently missing is rework.

A single lint error, type error, or failing touched-test is **red → rework**, never approve. Do not wave red checks through as "non-blocking" or "minor": if it isn't green, it isn't mergeable.

Genuine improvements that are **not** defects (nice-to-haves, future refactors, follow-up ideas) may be left as suggestions on the PR without blocking - that is the *only* thing "non-blocking" covers. It never covers something that is actually broken or red.

- **Wachten is geen werk.** Zie de regel in `build.md`: wacht op de voorwaarde, niet op de klok. Een `sleep 300` kost vijf minuten ook als het na tien seconden klaar was. Gebruik `until <check>; do sleep 5; done`, of de wachtfuncties die er al zijn (`kubectl wait`, `kubectl rollout status`, `wait_for_task()`). Een time-out is een vangnet en geen wachtmethode: eindigt jouw wachten altijd op de time-out, dan wacht je niet maar gok je.
