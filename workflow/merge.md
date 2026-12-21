# Merge

What must be true before a PR lands on `main`. `review.md` covers the branch; this covers the **merge result**, which is a different thing and the reason this file exists.

## Why this is separate from review

A green review says the branch is sound. It says nothing about the branch combined with everything that landed on `main` since the branch started. Two changes can each be correct and still be wrong together, and `git merge` will not notice when they touch different lines.

This is not hypothetical. On RC-211, `main` and the task branch had both added `set_connection_limit` to the same fake class in `tests/test_clone_attempt_flag.py`, on different lines:

- `git merge` reported no conflict;
- the full unit suite on the merge result gave 11538 passed, 0 failed;
- `uv run ruff check .` gave F811, "Redefinition of unused `set_connection_limit` from line 84".

The second definition silently shadowed the first, and the two behaved differently: one always returned `unchanged`, the other tracked the limit per user and distinguished `updated` from `unchanged`. Both branches were green on their own gates. The defect existed only in the combination, and nothing ran the combination.

Four times in one day two tasks solved the same thing independently. Three announced themselves with a hard conflict. This one did not. That is the dangerous shape, and the only place it is visible is the merge result.

## The gate

Build the merge result first (merge `main` into the branch, no rebase and no force-push), then run **on that result**:

```
uv run ruff check .
uv run ruff format --check .
task typecheck
task lint-imports
task code-conventions
```

All clean. These take minutes at most and they are exactly what catches this class: a duplicate definition or an unused import does not survive a linter, however green the tests are.

**No test suite on the merge.** The task ran its own selection in the test phase (`test.md`), and running the fast layer again for every merge made each merge take a quarter of an hour, strictly one after another. The fast layer and the broad layer run on `main` instead, after the merges (see "After the merge" below). If the merge introduces risk the static gates cannot see (a changed lifecycle path, a project-file write), run the relevant tests or sandbox test as `review.md` describes and say so on the PR.

## After the merge: the fast and the broad layer on `main`

The orchestrator runs these on `main` after merges land, bundled over several merges when they come together:

```
task test
task test-wide
```

The broad layer needs a Postgres in Docker for its database half. The session starts its own on 127.0.0.1, so there is no hand work, but the docker guard refuses a container whenever the host has less than 3072 MB free, whatever the container asks for, and that refusal shows up as some 380 errors out of the same database fixture. Report it with `orch basis rood -m ...` and say in the message that it is the check that failed and not `main`. **That pauses the project's merge queue all the same**: `orch basis` has no separate state for a red of the check, so until someone lifts it with `orch basis vrij -m "<reason>"` nothing merges. Do not leave it standing.

Red on `main` pauses the merge queue until `main` is green again, and the report names the merges since the last green run. Nobody reverts automatically: finding which merge broke it and fixing it is a task of its own.

## When the gate is red

**First check whether it is red on `main` already.** Run the same gate on a clean checkout of `origin/main`. Same failures there: the red is not this merge's doing. Report it to orch and merge anyway; only failures that are new on the merge result send the task back.

**Do not fix it as part of the merge.** A red gate on a clean merge means two changes are doing the same job in different ways, and choosing which one survives is a decision about behaviour. Whoever is merging is the wrong person to make it: they did not write either side and did not review either intent.

Instead:

1. `git merge --abort`
2. Put the gate output on the PR, plus which two changes collide and what each was trying to achieve. `git log main -- <file>` usually finds the other task.
3. State the options you can see, one line each, and ask for a decision.
4. Send it back for rework.

Say explicitly that both sides were green before the merge and red after. That is the evidence it is the combination and not the branch, and it saves the builder the search.

## When the base has not moved

If `main` is still on the exact commit the task branched from, nothing can have interfered: the branch's gates *are* the merge result's gates and the merge can go straight through. The orchestrator checks this and only routes a merge through a session when the base has actually moved.

## What a merge never includes

Nothing beyond resolving the merge itself. No tidied import, no typo fixed in passing, no better name. Every line changed outside a conflict resolution is a change nobody reviewed, arriving on `main` under a commit message that says "merge".
