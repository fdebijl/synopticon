# ADR 25 — Suggestions for hidden persons are filtered at persistence, not in mapping

**Status:** Accepted
**Applies to:** `cluster/crossref.py` (`run_clustering`'s persist loops, `load_hidden_persons`), `[crossref] hidden_persons`, the review page's "Hide suggestions for hidden people" toggle
**Builds on:** ADR 19, ADR 24

## Context

Operators hide stranger and background groups in Synology Photos. Sync mirrors that as
`persons.show = 0`, and the review UI badges such a target as hidden, but Group faces still proposed
faces for them. On one library (#208), 778 of 1,124 pending items after a fresh run targeted 55
hidden, unnamed persons: 217 `assign`, 396 `low_confidence`, 165 `reassign`. The operator cleared
them with a script after every run. It approved the assigns and reassigns, since claiming a
stranger's faces still tidies the People view, and hid the low-confidence ones.

## Decision

`[crossref] hidden_persons` chooses what happens to an `assign`, `low_confidence` or `reassign`
whose **target** is hidden:

| Mode | Queued for a hidden target |
|---|---|
| `suggest` (default) | everything, as before |
| `confident_only` | `assign` and `reassign`; `low_confidence` is dropped |
| `skip` | nothing |

The filter runs in `run_clustering`'s persist loops, next to `proposal_kinds` and before the
identity is added to `existing`. A dropped suggestion is not recorded anywhere, so unhiding the
person or changing the mode proposes it on the next run. The rows already in the queue are left
alone. The review page has a matching client-side toggle on the existing `target_hidden` flag, which
covers rows queued before the setting changed.

Out of scope, in every mode:

- **Merges with a hidden side.** A merge is how a hidden group gets folded into a real person, which
  is the outcome the operator wants for those faces.
- **A reassign out of a hidden person.** Its target is visible; it moves a face away from the
  stranger group.

### Rejected

- **Removing hidden persons from `known_persons` or from mapping.** The person is real and their
  tagged faces are still evidence. Take them out of the vote and their cluster maps to the
  runner-up, or their faces become nearest-person probes for someone else, which proposes the wrong
  person. ADR 24 rejected excluding a person to fix a mapping for the same reason.
- **A `[review]` setting** (the issue's suggestion). The setting decides what Group faces writes to
  the queue, so it sits with `proposal_kinds` in `[crossref]`; the review page only has the toggle.

## Consequences

- Hidden-ness is read at the time of the run. A person hidden or unhidden on the NAS takes effect
  after the next `sync` and Group faces run.
- `run_clustering`'s result carries `hidden_skipped`, the number of suggestions the mode dropped.
- QuickMerger's Hide updates `persons.show` locally, so it counts immediately, before any sync.
