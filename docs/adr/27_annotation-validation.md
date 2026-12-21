# ADR 27 — Check Synology face boxes before trusting their labels

**Status:** Proposed
**Applies to:** `[detection] validate_annotations`, `annotation-assessments`, face detection and cross-reference
**Builds on:** ADR 01, ADR 20, ADR 22, ADR 24

## Context

A library with frequent false detections can contain a person's name on a pet, a pattern or an empty patch of wall.
When our detector also finds something there, the match can cast a vote for that person and become a nearest-person reference.
A group can pass the cohesion check in ADR 24 even when its labels came from dubious boxes.

Conversely, an unmatched Synology box might contain a real face in profile or behind a hand.
Treating disagreement between detectors as proof of a false detection would lose those faces.
A library with good tags may get little benefit from the extra reads and fewer references, so validation is opt-in.

## Decision

Check synced boxes during Detect faces, while the original is available.
Use a strong, overlapping detection with landmarks when possible.
Otherwise run the existing detector on tight and padded crops, including for boxes only Synology found.
Reserve `high_confidence_non_face` for a nearly uniform interior with surrounding contrast and no overlapping detection evidence.
Textured objects and difficult faces can both yield `uncertain`.

Separate membership in a group from evidence about a person's identity.
Only a high-confidence non-face removes a matched detection from grouping.
An uncertain or unscanned match keeps its Synology box ID so it cannot become a fresh assignment.
Only a usable match with a corresponding original embedding can supply a label.
A photo-only tag cannot establish which box supplied the name, so validation disables that fallback.

Commit detections and embeddings first.
Save assessments in a separate transaction so an interrupted check can retry without renumbering faces.
Reuse evidence while the box, source image metadata, model manifest, detection settings and assessment algorithm version match.
Read the current person from sync because changing a name or tag leaves the pixels intact.
Grouping reads the local evidence and stays offline (ADR 01).

## Consequences

The first pass may fetch evicted originals for previously detected photos with synced annotations.
Grouping before that pass finishes can produce very few suggestions.
Even afterwards, genuine faces with weak evidence may supply fewer references.
The read-only report distinguishes missing checks from inconclusive ones, so users can tell when another detection pass will help.
Validation never changes Synology annotations or creates removal actions.
