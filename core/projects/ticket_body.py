"""Full ticket body for a task that is created without one (seed tasks, console "new task").

A task is a ticket (CONCEPT-0136): a reader must understand what it does, why it exists and when it is
done. ``render`` builds that body from what the creator actually knows - the title, the definition of
done and optionally a summary/context. Nothing is invented: what is not known is listed under
"Open questions" so the owner fills it in. The section layout is the task template of the knowledge base
(``docs/ticket-templates/task.md``), so ``lint_ticket.py`` accepts it.
"""
from __future__ import annotations


def render(title: str, dod: str, *, summary: str = "", context: str = "") -> str:
    title, dod = title.strip(), dod.strip()
    summary = summary.strip() or (f"{title}. This task is done when its definition of done holds: {dod}" if dod else title)
    ctx = context.strip() or ("Created together with its epic as part of the project's initial set of tasks. "
                              "The reason it matters is not recorded yet - see Open questions.")
    dod_line = f"- [ ] {dod}" if dod else "- [ ] (no definition of done was given - add one before starting)"
    return f"""## Summary
{summary}

## Context
{ctx}

## Scope
**In scope:** the work needed to satisfy the definition of done below.
**Out of scope:** anything not named by the definition of done; split it into its own task.

## Definition of Done
{dod_line}
- [ ] `kb check` reports `blocking: 0`.
- [ ] The task is closed with `kb task <id> done --dod "<what was verified>"`, never by editing the status by hand.

## Changes
- To be listed by whoever starts the task (the files or entities that change).

## Acceptance criteria
1. Given the task is open, when the work is finished, then the definition of done above holds (Measurement: the check named in the definition of done).
2. Given the work is finished, when `kb check` runs, then it reports `blocking: 0` (Measurement: `kb check`).

## Dependencies
None recorded. Add each dependency as a `depends_on` link.

## Estimate
size: S - not estimated yet; a task larger than a day is split before it starts.

## Ownership
suggested_actor: human; human_required: yes - not determinable from the task alone.

## Risk
None recorded - confirm before starting; name any compliance mechanism the work touches.

## Verification
The check named in the definition of done, plus `kb check` (expected: `blocking: 0`).

## Docs
None recorded - list the doc files updated, or state why none change.

## Open questions
- Why does this task exist and what depends on it? Not recorded when the task was created.
- Which files or entities does it change? Not recorded when the task was created.

## Notes
"""


def render_epic(title: str, *, initiative: str = "", goal: str = "") -> str:
    """Full body for an epic created without one. Nothing is invented; unknowns are open questions."""
    title = title.strip()
    parent = f" It belongs to initiative {initiative.strip()}." if initiative.strip() else ""
    return f"""## Goal
{goal.strip() or title}

## Context
This epic groups the tasks needed to reach its goal.{parent} The reason it matters is not recorded yet - see Open questions.

## Scope
**In scope:** the tasks that implement the goal above.
**Out of scope:** anything not covered by one of its tasks; give it its own task or epic.

## Tasks
The task files are authoritative (`kb find --type task`); list them here as they are created.

## Definition of Done
- [ ] Every task of the epic is done or cancelled.
- [ ] The proof of the epic below has been run.
- [ ] `kb check` reports `blocking: 0`.

## Acceptance criteria
1. Given all tasks of the epic are closed, when its proof is run, then it passes (Measurement: the proof named below).
2. Given the epic is finished, when `kb check` runs, then it reports `blocking: 0` (Measurement: `kb check`).

## Proof of the epic
Not recorded yet - name the one end-to-end test or measurement that shows the epic is done.

## Risks
None recorded - confirm before starting.

## References
None recorded yet.

## Open questions
- Why does this epic exist and what depends on it?
- What is the proof that it is done?
"""


def render_initiative(title: str, *, goal: str = "") -> str:
    """Full body for an initiative created without one. Nothing is invented; unknowns are open questions."""
    title = title.strip()
    return f"""## Goal
{goal.strip() or title}

## Context
This initiative groups epics under one outcome. Why it exists is not recorded yet - see Open questions.

## Scope
**In scope:** the epics listed below.
**Out of scope:** work no epic covers.

## Epics
Epic files are authoritative (`kb find --type epic`); list them here as they are created.

## Definition of Done
- [ ] Every epic of the initiative is done.
- [ ] `kb check` reports `blocking: 0`.

## Success criteria
1. Given all epics are done, when the initiative is reviewed, then its goal holds (Review: the owner confirms).
2. Given the initiative is finished, when `kb check` runs, then it reports `blocking: 0` (Measurement: `kb check`).

## Risks
None recorded - confirm before starting.

## References
None recorded yet.

## Open questions
- What outcome defines success for this initiative?
- Who owns it?
"""
