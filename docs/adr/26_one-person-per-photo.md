# ADR 26 — A person is proposed, and written, at most once per photo

**Status:** Accepted
**Applies to:** `cluster/crossref.py` (`_one_per_photo`, the cluster-path reassign, `_existing_identities`'s `photo_person`, `run_clustering`'s persist filter), `syno/writeback.py::apply_reviewed`'s reassign pre-check
**Builds on:** ADR 19, ADR 20, ADR 25

## Context

After about 5,500 applied suggestions, one library had four photos with the same person on two
faces (#209). Two faces in one photo cannot both be one person, but only the nearest-person step
knew that, through its own per-photo map. Everything else let the duplicate through:

- **Cluster mapping** proposed every untagged member of a mapped cluster, so two faces on one photo
  in the same cluster both got an assign for its person.
- **The cluster-path reassign** never asked whether the target already held another face on the
  photo. Synology has A = X and B = Y; our cluster thinks B is X; moving B leaves X on the photo
  twice. With siblings and parents this is the common case, not an edge.
- **The lists were concatenated** (cluster assigns, cluster reassigns, nearest-person proposals)
  with no check across them.
- **Dedup across runs is per face**, `(face_id, person_id)`, so a queued A → X did not stop B → X
  on the next run.
- **`apply`'s reassign pre-check** only looked at the face being moved. Its assign pre-check
  already skipped a photo that holds the person anywhere, which is why two assigns alone rarely
  reached the NAS; an applied assign followed by a reassign did.

## Decision

Enforce "one face per person per photo" at three layers, each catching what the one before cannot:

1. **Proposal.** The cluster-path reassign skips a photo where `person_photos` already has the target,
   as the nearest-person path always did. `_one_per_photo` then keeps the most confident proposal
   per `(space, photo, person)` across assigns and reassigns from both paths (ties to the lower face
   id). It replaces the nearest-person step's own per-photo map.
2. **Persistence.** `run_clustering` runs that contest itself (`_crossref_core(one_per_photo=False)`),
   *after* filtering out what is already queued, hidden or disabled. Contesting first would let a
   winner the filter then drops — a pair a human hid — block its runner-up on every run. It also
   skips a proposal whose `(space, photo, person)` a `pending`, `approved` or `applied` row already
   claims. `hidden` rows are left out: hiding A → X says A is not X, which leaves B → X open.
   `eval` keeps the contest inside `_crossref_core`, since it has no queue to filter against.
3. **Write.** `apply` refuses a reassign whose target already holds a different face on the photo,
   and marks the row `failed`. This is the layer that protects rows queued before this change.

### Rejected

- **Leaving a refused reassign `approved`**, like a reassign whose face has vanished. That one may
  resolve itself after a sync; this one needs a human to decide which of the two faces is the
  person, so it should show up as a failure, not re-run silently on every apply.
- **Counting a refusal towards the circuit breaker.** The breaker exists to stop on NAS errors; a
  refusal is Synopticon declining a write it can see is wrong.

## Consequences

- A photo where Synology swapped two people (A tagged Y, B tagged X) is no longer repaired by
  reassigns: each target is already on the photo. Fixing one tag by hand lets the next run propose
  the other.
- `predicted_person` still predicts the person for both faces; only the proposal is single.
- An assign that `apply` skips because the person is already on the photo is still marked
  `applied`, as before.
