"""Synopticon CLI: sync -> extract -> cluster -> report -> review -> apply."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import typer

from synopticon.config import Settings, load_settings
from synopticon.db import Connection, Row, store
from synopticon.progress import get_emitter, install_log_bridge

app = typer.Typer(help=__doc__, no_args_is_help=True)
models_app = typer.Typer(help="Model weight management.", no_args_is_help=True)
eval_app = typer.Typer(help="Evaluate face-grouping quality against held-out labels.", no_args_is_help=True)
app.add_typer(models_app, name="models")
app.add_typer(eval_app, name="eval")


@app.callback()
def _main(ctx: typer.Context) -> None:
    """Wire the structured progress stream up before any command runs.

    Under `SYNOPTICON_PROGRESS_FILE` (i.e. as a web-GUI job) this bridges the
    whole `synopticon` logger tree into the event stream and announces which
    command started; with the variable unset it is a no-op and terminal output is
    unchanged.
    """
    if install_log_bridge():
        get_emitter().log("info", f"starting: synopticon {ctx.invoked_subcommand or ''}".strip())
    _record_run(ctx)


#: Long-lived (`web`) or moving the database itself (`db-migrate`): no ledger row.
_UNRECORDED_COMMANDS = {"web", "db-migrate"}


def _run_status() -> str:
    """Status of the command now closing, read from the exception in flight."""
    exc = sys.exc_info()[1]
    if exc is None:
        return "ok"
    if isinstance(exc, (typer.Abort, KeyboardInterrupt)):
        return "cancelled"
    if isinstance(exc, typer.Exit):
        return "ok" if not exc.exit_code else "failed"
    if isinstance(exc, SystemExit):
        return "ok" if not exc.code else "failed"
    return "failed"


def _record_run(ctx: typer.Context) -> None:
    """Write this invocation into the run ledger; never let a failure show."""
    import logging

    log = logging.getLogger(__name__)
    command = ctx.invoked_subcommand
    if (
        not command
        or command in _UNRECORDED_COMMANDS
        or ctx.resilient_parsing
        or {"--help", "-h"} & set(sys.argv[1:])
    ):
        return
    try:
        from synopticon import runlog

        origin, job_id = runlog.origin_from_env()
        settings = load_settings()
        conn = store.connect(settings)
        try:
            run_id = runlog.start(conn, command, origin, job_id)
        finally:
            conn.close()
    except Exception:
        log.debug("run ledger: could not record start", exc_info=True)
        return

    def _finish() -> None:
        try:
            status = _run_status()
            conn = store.connect(settings)
            try:
                runlog.finish(conn, run_id, status, get_emitter().last_result)
            finally:
                conn.close()
        except Exception:
            log.debug("run ledger: could not record finish", exc_info=True)

    ctx.call_on_close(_finish)


def _settings() -> Settings:
    return load_settings()


def _conn(settings: Settings) -> Connection:
    return store.connect(settings)


def _spaces(settings: Settings, space: str | None) -> list[str]:
    return [space] if space else list(settings.nas.spaces)


def _apply_overrides(settings: Settings, overrides: list[str]) -> Settings:
    """Apply `section.key=value` overrides, e.g. clustering.edge_threshold=0.47."""
    s = settings.model_copy(deep=True)
    for item in overrides:
        path, _, raw = item.partition("=")
        if not _ or "." not in path:
            raise typer.BadParameter(f"expected section.key=value, got {item!r}")
        section, key = path.split(".", 1)
        target = getattr(s, section)
        getattr(target, key)  # raises AttributeError on typos
        try:
            value = json.loads(raw)  # numbers, bools, lists
        except json.JSONDecodeError:
            value = raw  # bare strings, e.g. algorithm=hdbscan
        setattr(target, key, value)
    return s


@models_app.command("download")
def models_download(
    only: list[str] = typer.Option(None, "--only", help="Subset of model keys."),
    allow_record_hash: bool = typer.Option(False, help="Record sha256 of not-yet-pinned models."),
):
    """Download + verify model weights into storage.models_dir."""
    settings = _settings()
    script = Path(__file__).resolve().parents[2] / "scripts" / "download_models.py"
    if not script.is_file():
        typer.echo(f"error: {script} not found (run from a source checkout or the Docker image)", err=True)
        raise typer.Exit(1)
    cmd = [sys.executable, str(script), "--models-dir", str(settings.storage.models_dir)]
    if only:
        cmd += ["--only", *only]
    if allow_record_hash:
        cmd.append("--allow-record-hash")
    raise typer.Exit(subprocess.call(cmd))


@app.command()
def check():
    """Verify NAS connectivity and credentials (read-only, fast)."""
    from synopticon.syno.probe import probe

    settings = _settings()
    conn = _conn(settings)
    emitter = get_emitter()
    typer.echo(f"NAS url:  {settings.nas.url or '<not set>'}")
    typer.echo(f"account:  {settings.nas.account or '<not set>'}")
    result = probe(settings, conn)
    # Render each step that completed, in order — on failure this reproduces the
    # partial progress the inline version used to print before raising.
    passed = {step.name for step in result.steps if step.ok}
    if "reachable" in passed:
        typer.echo(f"reachable: yes ({result.api_count} APIs discovered)")
    if "login" in passed:
        typer.echo(
            f"login:     OK (synotoken={'yes' if result.synotoken else 'no'}, "
            f"2FA device token "
            f"{'stored' if result.device_token else 'not needed/absent'})"
        )
    if "photos" in passed:
        typer.echo(f"photos:    {result.person_api} available at v{result.person_api_version}")
    if not result.ok:
        emitter.error(result.error or "")
        emitter.result(ok=False)
        typer.echo(f"\nFAILED: {result.error}", err=True)
        raise typer.Exit(1)
    emitter.result(
        stats={
            "apis": result.api_count,
            "person_api": result.person_api,
            "person_api_version": result.person_api_version,
        }
    )
    typer.echo("all good — you can run: synopticon sync")


def _progress(space: str, label: str, phase: str | None = None):
    """Render a sync progress callback: a live line on a tty, periodic lines otherwise.

    Also emits a structured progress event for `phase` (default `sync.<label>`)
    when the progress protocol is enabled (SYNOPTICON_PROGRESS_FILE set); a no-op
    otherwise, so terminal output is unchanged. `phase` must match the name the
    caller passed to `emitter.phase()`, or a consumer sees the one phase twice
    under two names.

    When the protocol *is* enabled the plain-text echo is suppressed: a job
    consumer already renders the structured event as a live bar (plus a periodic
    log heartbeat), and the console mirror would add hundreds of superseded
    "3400/38861" lines to the same log for no extra information.
    """
    is_tty = sys.stdout.isatty()
    emitter = get_emitter()
    echo = not emitter.enabled
    phase_name = phase or f"sync.{label}"

    def cb(done: int, total: int | None):
        emitter.progress(phase_name, done, total, space=space)
        if not echo:
            return
        suffix = f"{done}/{total}" if total is not None else str(done)
        if is_tty:
            typer.echo(f"\r[{space}] {label}: {suffix}", nl=False)
        else:
            typer.echo(f"[{space}] {label}: {suffix}")

    return cb


def _finish_line():
    """Terminate the in-place progress line so the summary lands on its own line."""
    if sys.stdout.isatty():
        typer.echo("")


def _skip_logger(space: str, label: str):
    """Render a per-item skip as a standalone console line, without clobbering progress."""

    def cb(photo_id: int, code, url):
        _finish_line()  # end any in-place progress line first
        link = f" -> {url}" if url else ""
        typer.secho(
            f"[{space}] {label}: skipped photo {photo_id} (error code {code}){link}",
            fg="yellow",
            err=True,
        )

    return cb


def _human_bytes(n: int | None) -> str:
    size = float(int(n or 0))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"  # unreachable; keeps type-checkers happy


def _item_web_url(settings: Settings, space: str, photo_id: int) -> str | None:
    """Synology Photos deep link to one timeline item, or None if no base URL set."""
    from synopticon.links import item_url, syno_web_base

    return item_url(syno_web_base(settings), space, photo_id)


@app.command()
def hwinfo():
    """Print hardware/environment stats relevant to face detection & grouping (for bug reports)."""
    from synopticon import diagnostics

    typer.echo(diagnostics.render(_settings()), nl=False)


@app.command()
def sync(
    space: str = typer.Option(None, help="Limit to one space (default: all configured)."),
    skip_faces: bool = typer.Option(False, help="Skip the per-photo face-level ground-truth pass."),
    all_faces: bool = typer.Option(False, help="Fetch list_face for ALL photos, not just tagged ones."),
    resume: bool = typer.Option(
        True, "--resume/--no-resume", help="Resume the faces pass from its saved cursor (default: resume)."
    ),
    hash_: bool = typer.Option(
        False, "--hash",
        help="Also download each image and store its sha256 + perceptual hash on the photos table.",
    ),
):
    """Pull photos, persons, and ground-truth labels from the NAS (read-only)."""
    from synopticon.sync import downloads, hashes, items, persons
    from synopticon.syno.client import SynoApiError, SynoClient

    settings = _settings()
    conn = _conn(settings)
    emitter = get_emitter()
    result_stats: dict[str, dict] = {}
    with SynoClient(settings, conn) as client:
        fetch = downloads.BudgetedFetch(conn, client, settings)
        for sp in _spaces(settings, space):
            emitter.phase("sync.items", space=sp)
            stats = items.sync_items(conn, client, sp, progress=_progress(sp, "items"))
            _finish_line()
            typer.echo(f"[{sp}] items: {stats}")
            result_stats[f"{sp}.items"] = dict(stats)
            emitter.phase("sync.persons", space=sp)
            stats = persons.sync_persons(conn, client, sp, progress=_progress(sp, "persons"))
            _finish_line()
            typer.echo(f"[{sp}] persons: {stats}")
            result_stats[f"{sp}.persons"] = dict(stats)
            emitter.phase("sync.similar", space=sp)
            try:
                stats = items.sync_similar(conn, client, sp, progress=_progress(sp, "similar"))
                _finish_line()
                typer.echo(f"[{sp}] similar: {stats}")
                result_stats[f"{sp}.similar"] = dict(stats)
            except SynoApiError as exc:
                _finish_line()
                typer.secho(
                    f"[{sp}] similar: skipped (feature may be unavailable on this space: {exc})",
                    fg="yellow",
                    err=True,
                )
            if not skip_faces:
                emitter.phase("sync.faces", space=sp)
                stats = persons.sync_faces(
                    conn, client, sp, only_tagged=not all_faces, resume=resume,
                    progress=_progress(sp, "faces"),
                    on_skip=_skip_logger(sp, "faces"),
                )
                _finish_line()
                typer.echo(f"[{sp}] faces: {stats}")
                result_stats[f"{sp}.faces"] = dict(stats)
            if hash_:
                emitter.phase("sync.hashes", space=sp)
                stats = hashes.sync_hashes(conn, fetch, sp, progress=_progress(sp, "hashes"))
                _finish_line()
                typer.echo(f"[{sp}] hashes: {stats}")
                result_stats[f"{sp}.hashes"] = dict(stats)
    if hash_ and not settings.storage.keep_originals:
        evicted = fetch.finish()
        typer.echo(f"evicted: {evicted}")
    emitter.result(stats=result_stats)


@app.command()
def extract(
    limit: int = typer.Option(None, help="Process at most N photos."),
    photo_id: int = typer.Option(None, help="Process a single photo id."),
    space: str = typer.Option(None, help="Limit to one space (default: all configured)."),
    retry_skipped: bool = typer.Option(
        False, help="Also retry photos an earlier run could not read (left out by default)."
    ),
):
    """Detect faces: scan synced photos and record every face found (resumable)."""
    from dataclasses import asdict

    from synopticon.pipeline.runner import run_extract
    from synopticon.sync import downloads
    from synopticon.syno.client import SynoClient

    settings = _settings()
    conn = _conn(settings)
    emitter = get_emitter()
    result_stats: dict[str, dict] = {}
    with SynoClient(settings, conn) as client:
        fetch = downloads.BudgetedFetch(conn, client, settings)
        for sp in _spaces(settings, space):
            emitter.phase("extract", space=sp)
            stats = run_extract(
                conn, settings, fetch, limit=limit, photo_id=photo_id, space=sp,
                retry_skipped=retry_skipped,
            )
            typer.echo(f"[{sp}] {stats}")
            result_stats[sp] = asdict(stats)
    if not settings.storage.keep_originals:
        evicted = fetch.finish()
        typer.echo(f"evicted: {evicted}")
    emitter.result(stats=result_stats)


@app.command()
def person_rescan(space: str = typer.Option(...), person_id: int = typer.Option(..., min=1)):
    """Rescan the synced photos of one person and report possible assignment mistakes."""
    from synopticon.pipeline.person_scan import save_report, scan_person
    from synopticon.sync.downloads import BudgetedFetch
    from synopticon.syno.client import SynoClient

    settings = _settings()
    if space not in settings.nas.spaces:
        raise typer.BadParameter("Choose a configured library space.")
    conn = _conn(settings)
    try:
        if not conn.execute(
            "SELECT 1 FROM persons WHERE space=? AND id=? AND deleted=0", (space, person_id)
        ).fetchone():
            raise typer.BadParameter("Person is missing from this space. Sync the library first.")
        with SynoClient(settings, conn) as client:
            fetch = BudgetedFetch(conn, client, settings)
            try:
                report = scan_person(conn, settings, space, person_id, fetch)
            finally:
                if not settings.storage.keep_originals:
                    fetch.finish()
        path = save_report(settings.storage.data_dir / "person-scans", report)
        typer.echo(f"Scanned {report['photos']} photos; {report['flagged']} flagged. Report: {path}")
        get_emitter().result(stats={k: report[k] for k in ("photos", "matched", "flagged")})
    finally:
        conn.close()


@app.command()
def benchmark(
    limit: int = typer.Option(25, help="Number of photos to time (default: 25)."),
    photo_id: int = typer.Option(None, help="Benchmark a single photo id."),
    space: str = typer.Option("personal", help="Space to pull benchmark photos from."),
    warmup: int = typer.Option(2, help="Photos to process before timing (absorbs ONNX startup cost)."),
):
    """Measure face-detection throughput without writing anything.

    Read-only: reuses the extract pipeline but persists no faces/embeddings/crops.
    Originals are downloaded (and cached) exactly as `extract` would.
    """
    from dataclasses import asdict

    from synopticon.pipeline.benchmark import run_benchmark
    from synopticon.sync import downloads
    from synopticon.syno.client import SynoClient

    settings = _settings()
    conn = _conn(settings)
    emitter = get_emitter()
    emitter.phase("benchmark", space=space)
    with SynoClient(settings, conn) as client:
        def fetch(row: Row) -> Path:
            return downloads.ensure_original(conn, client, settings, row)

        stats = run_benchmark(
            conn, settings, fetch, limit=limit, photo_id=photo_id, space=space,
            warmup=warmup, progress=typer.echo,
        )
    typer.echo(str(stats))
    emitter.result(stats=asdict(stats))


@app.command()
def cluster():
    """Group faces by person and cross-reference against Synology persons."""
    from synopticon.cluster.crossref import run_clustering

    settings = _settings()
    conn = _conn(settings)
    run_id = run_clustering(conn, settings)
    typer.echo(f"grouping run {run_id} complete; next: synopticon report")


@app.command()
def recluster(
    set_: list[str] = typer.Option(
        [], "--set", help="Override, e.g. --set clustering.edge_threshold=0.47 (repeatable)."
    ),
):
    """Group faces again from stored data with parameter overrides. Never hits the NAS."""
    from synopticon.cluster.crossref import run_clustering

    settings = _apply_overrides(_settings(), set_)
    conn = _conn(settings)
    if set_:
        typer.echo(f"overrides: {', '.join(set_)}")
    run_id = run_clustering(conn, settings)
    typer.echo(f"grouping run {run_id} complete")


# Tables produced by the local pipeline (safe to wipe and rebuild). Ordered
# children-first so the deletes hold with foreign keys enforced.
_DERIVED_TABLES = (
    "review_queue",
    "cluster_members",
    "clusters",
    "cluster_runs",
    "embeddings",
    "faces",
    "extract_log",
    "extract_skips",
)
# Metadata mirrored from the NAS; only cleared with --all (forces a re-sync).
_SYNCED_TABLES = ("syno_faces", "person_photos", "persons", "photos", "sync_state")


@app.command()
def reset(
    all_: bool = typer.Option(
        False,
        "--all",
        help="Also drop synced NAS metadata (photos/persons/ground truth); forces a full re-sync.",
    ),
    keep_crops: bool = typer.Option(
        False, help="Leave crop images on disk (default: delete them along with the faces)."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
):
    """Clear locally-computed data so the pipeline can rebuild from scratch.

    Removes faces, embeddings, clusters and the review queue (and their crop
    images) — useful after tweaking detection/clustering settings, since the
    review UI pools items from every run and stale items would otherwise linger.
    Synced NAS metadata is kept unless --all is given. Never touches the NAS.
    """
    settings = _settings()
    conn = _conn(settings)

    tables = list(_DERIVED_TABLES) + (list(_SYNCED_TABLES) if all_ else [])
    counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
    total = sum(counts.values())

    scope = "ALL data (including synced NAS metadata)" if all_ else "pipeline-derived data"
    typer.echo(f"Reset {scope} in {store.describe(settings)}:")
    for t in tables:
        if counts[t]:
            typer.echo(f"  {t}: {counts[t]} rows")
    if not keep_crops:
        typer.echo(f"  crop images under {settings.storage.crops_dir}")

    if total == 0 and keep_crops:
        typer.echo("nothing to reset")
        return
    if not yes:
        typer.confirm("Proceed?", abort=True)

    emitter = get_emitter()
    emitter.phase("reset", all=all_)

    # audit_log.review_item_id references review_queue with no cascade; null it
    # first so clearing the queue can't trip the constraint. This keeps the
    # NAS-write history, dropping only the now-stale local linkage.
    conn.execute("UPDATE audit_log SET review_item_id = NULL WHERE review_item_id IS NOT NULL")
    for i, t in enumerate(tables):
        typer.echo(f"clearing {t} ({counts[t]} rows)")
        conn.execute(f"DELETE FROM {t}")
        emitter.progress("reset", i + 1, len(tables))
    conn.commit()

    if not keep_crops:
        typer.echo(f"deleting crop images under {settings.storage.crops_dir}")
        shutil.rmtree(settings.storage.crops_dir, ignore_errors=True)
        settings.storage.crops_dir.mkdir(parents=True, exist_ok=True)
    # Drop cached kNN graphs (keyed by face_ids, now stale).
    graphs = 0
    for npz in Path(settings.storage.data_dir).glob("graph_*.npz"):
        npz.unlink()
        graphs += 1

    nxt = "synopticon sync && synopticon extract" if all_ else "synopticon extract"
    typer.echo(f"reset complete — next: {nxt}")
    emitter.result(
        stats={"rows_deleted": total, "tables": counts, "graphs_dropped": graphs}
    )


@app.command("clear-queue")
def clear_queue(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
):
    """Delete only the PENDING review-queue items so `cluster` can re-generate them.

    Pending rows regenerate cleanly on the next `cluster` run (crossref re-inserts
    them fresh, picking up any person names synced since the last run). Approved,
    applied and rejected rows are left untouched: they are the ledger crossref uses
    to avoid re-surfacing work you have already handled, so this command refuses to
    touch them. Never contacts the NAS.
    """
    settings = _settings()
    conn = _conn(settings)

    n = conn.execute(
        "SELECT COUNT(*) FROM review_queue WHERE status = 'pending'"
    ).fetchone()[0]
    if n == 0:
        typer.echo("no pending items to clear")
        return

    typer.echo(f"Clear {n} pending review-queue item(s) in {store.describe(settings)}")
    if not yes:
        typer.confirm("Proceed?", abort=True)

    # audit_log.review_item_id references review_queue with no cascade; null any
    # links to the rows we're about to drop so the delete can't trip the FK.
    conn.execute(
        "UPDATE audit_log SET review_item_id = NULL WHERE review_item_id IN "
        "(SELECT item_id FROM review_queue WHERE status = 'pending')"
    )
    conn.execute("DELETE FROM review_queue WHERE status = 'pending'")
    conn.commit()

    typer.echo(f"cleared {n} pending item(s) — next: synopticon cluster")
    get_emitter().result(stats={"cleared": n})


@app.command("prune-queue")
def prune_queue(
    include_approved: bool = typer.Option(
        False, "--include-approved",
        help="Also drop orphans at the decided statuses (approved, hidden, applied, failed).",
    ),
    check: bool = typer.Option(
        False, "--check", help="Report the counts and exit without deleting anything."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
):
    """Delete review items whose faces no longer exist, so they stop cluttering review.

    `review_queue` stores face ids inside its JSON payload with no foreign key, while
    re-detecting a photo deletes and re-inserts its faces under fresh ids. An item
    proposed before a pipeline-version bump therefore points at ids that are gone: its
    card shows no face at all, and `regen-crops` cannot bring it back, because the
    bounding box it would be rebuilt from went with the old rows.

    Only items where *every* referenced face is unrecoverable are removed. Pending and
    rejected ones go by default — the next `cluster` run re-proposes both from the
    current faces. `--include-approved` widens it to the statuses holding a human
    decision, which is worth doing for approved rows in particular: `apply` writes
    those to the NAS from the stored payload alone, i.e. a correction nobody could
    actually see. Never contacts the NAS.
    """
    from synopticon.review import queries

    settings = _settings()
    conn = _conn(settings)

    everything = queries.orphan_counts(conn)
    if not everything:
        typer.echo("no orphaned review items")
        get_emitter().result(stats={"pruned": 0, "orphans": {}})
        return

    statuses = (
        queries.ALL_STATUSES if include_approved else queries.DEFAULT_PRUNE_STATUSES
    )
    targets = queries.orphaned_items(conn, statuses)
    item_ids = [i for ids in targets.values() for i in ids]

    typer.echo(f"Orphaned review items in {store.describe(settings)}:")
    for status, n in sorted(everything.items(), key=lambda kv: -kv[1]):
        mark = "  <- will be removed" if status in statuses else ""
        typer.echo(f"  {status}: {n}{mark}")

    if not item_ids:
        typer.echo("nothing to remove at the selected statuses (see --include-approved)")
        get_emitter().result(stats={"pruned": 0, "orphans": everything})
        return
    if check:
        typer.echo(f"--check: {len(item_ids)} item(s) would be removed")
        get_emitter().result(stats={"pruned": 0, "orphans": everything})
        return

    typer.echo(f"Remove {len(item_ids)} orphaned item(s)")
    if not yes:
        typer.confirm("Proceed?", abort=True)

    pruned = queries.delete_items(conn, item_ids)
    typer.echo(f"pruned {pruned} item(s) — next: synopticon cluster")
    get_emitter().result(stats={"pruned": pruned, "orphans": everything})


@app.command("clear-applies")
def clear_applies(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
):
    """Send queued-but-unwritten decisions back to PENDING so you can review them again.

    Targets the two statuses that sit between a decision and the NAS: `approved`
    (waiting for `apply`) and `failed` (an apply attempt that errored and is no
    longer eligible for retry). Both revert to `pending` with `decided_at`/
    `decided_by` cleared — the bulk form of the review UI's per-item undo. Rows
    are kept, so crossref still sees them and will not re-surface duplicates.
    `applied` and `rejected` are left untouched. Never contacts the NAS.
    """
    settings = _settings()
    conn = _conn(settings)

    rows = conn.execute(
        "SELECT status, COUNT(*) AS n FROM review_queue "
        "WHERE status IN ('approved', 'failed') GROUP BY status"
    ).fetchall()
    counts = {row["status"]: int(row["n"]) for row in rows}
    n = sum(counts.values())
    if n == 0:
        typer.echo("no queued applies to clear")
        return

    breakdown = ", ".join(f"{counts[s]} {s}" for s in sorted(counts))
    typer.echo(
        f"Return {n} item(s) ({breakdown}) to pending in {store.describe(settings)}"
    )
    typer.echo("Nothing is deleted; they reappear in the review queue.")
    if not yes:
        typer.confirm("Proceed?", abort=True)

    conn.execute(
        "UPDATE review_queue SET status = 'pending', decided_at = NULL, "
        "decided_by = NULL WHERE status IN ('approved', 'failed')"
    )
    conn.commit()

    typer.echo(f"returned {n} item(s) to pending — next: synopticon review")
    get_emitter().result(stats={"cleared": n, "by_status": counts})


@app.command("regen-crops")
def regen_crops_cmd(
    space: str = typer.Option(None, help="Limit to one space (default: all configured)."),
    only_missing: bool = typer.Option(
        True, "--only-missing/--all",
        help="Only rebuild crops whose files are missing (default); --all rewrites every face's crops.",
    ),
    limit: int = typer.Option(None, help="Process at most N photos."),
):
    """Rebuild face crop images from stored bboxes + originals (fetched from the NAS).

    Crops are a derived artifact — the faces table keeps every bbox/landmark, so
    this reconstructs them without re-running detection or embedding. Use it after
    `delete-crops`, or to repair a partial wipe. Resumable: it commits per photo.
    """
    from synopticon.pipeline.crops import regen_crops
    from synopticon.sync import downloads
    from synopticon.syno.client import SynoClient

    settings = _settings()
    conn = _conn(settings)
    emitter = get_emitter()
    result_stats: dict[str, dict] = {}
    with SynoClient(settings, conn) as client:
        fetch = downloads.BudgetedFetch(conn, client, settings)
        for sp in _spaces(settings, space):
            emitter.phase("crops.regen", space=sp)
            stats = regen_crops(
                conn, settings, fetch, space=sp, only_missing=only_missing,
                limit=limit, progress=_progress(sp, "regen", phase="crops.regen"),
            )
            _finish_line()
            typer.echo(f"[{sp}] {stats}")
            result_stats[sp] = dict(stats)
    if not settings.storage.keep_originals:
        evicted = fetch.finish()
        typer.echo(f"evicted: {evicted}")
    emitter.result(stats=result_stats)


@app.command("delete-crops")
def delete_crops_cmd(
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
):
    """Delete all crop images from disk to reclaim space (the DB is untouched).

    Crops can dominate on-disk size across intermittent runs; since they're a pure
    derived artifact, wiping them between passes is safe — rebuild on demand with
    `regen-crops`. Never touches the NAS or the faces table.
    """
    from synopticon.pipeline.crops import crops_disk_usage, delete_crops

    settings = _settings()
    crops_dir = settings.storage.crops_dir
    files, nbytes = crops_disk_usage(crops_dir)
    if files == 0:
        typer.echo(f"no crops on disk under {crops_dir}")
        return

    typer.echo(f"Delete {files} crop files ({_human_bytes(nbytes)}) under {crops_dir}")
    typer.echo("The faces table is untouched; rebuild later with `synopticon regen-crops`.")
    if not yes:
        typer.confirm("Proceed?", abort=True)

    get_emitter().phase("crops.delete")
    delete_crops(crops_dir)
    typer.echo("crops deleted")
    get_emitter().result(stats={"files": files, "bytes": nbytes})


@app.command()
def report(run_id: int = typer.Option(None, help="Grouping run to report on (default: latest).")):
    """Generate the static HTML review report."""
    from synopticon.review.report import generate

    settings = _settings()
    conn = _conn(settings)
    if run_id is None:
        row = conn.execute("SELECT MAX(run_id) AS r FROM cluster_runs").fetchone()
        if row["r"] is None:
            typer.echo("faces have not been grouped yet — run: synopticon cluster", err=True)
            raise typer.Exit(1)
        run_id = row["r"]
    get_emitter().phase("report", run_id=run_id)
    typer.echo(f"rendering report for grouping run {run_id}")
    path = generate(conn, settings, run_id)
    typer.echo(f"report: {path}")
    get_emitter().result(stats={"run_id": run_id, "path": str(path)})


@app.command()
def web(
    host: str = typer.Option("127.0.0.1", help="Interface to bind (default: localhost)."),
    port: int = typer.Option(8686, help="Port to listen on."),
):
    """Serve the full web GUI: setup wizard, pipeline jobs, review, apply, maintenance.

    Requires the [review] extra (fastapi/uvicorn). Login is mandatory; the first
    boot walks you through creating an admin account. Put a reverse proxy in
    front for TLS.
    """
    from synopticon.web.app import serve

    serve(_settings(), host=host, port=port)


@app.command()
def review(
    host: str = typer.Option("127.0.0.1"),
    port: int = typer.Option(8686),
):
    """[deprecated] Alias for `web` — opens the same server at its /review page."""
    from synopticon.web.app import serve

    typer.secho(
        "note: `synopticon review` is deprecated; use `synopticon web`.",
        fg="yellow",
        err=True,
    )
    typer.echo(f"review UI: http://{host}:{port}/review")
    serve(_settings(), host=host, port=port)


@app.command("reset-password")
def reset_password(
    username: str = typer.Argument(None, help="Account to reset (default: the only account)."),
    password: str = typer.Option(
        None, "--password", help="New password (prompted for, hidden, if omitted)."
    ),
    keep_sessions: bool = typer.Option(
        False, "--keep-sessions", help="Leave that account's existing logins valid."
    ),
):
    """Reset a web GUI account's password from the shell (local DB only, no NAS).

    The recovery path when the admin password is lost: it rewrites the scrypt hash
    in data/synopticon.db directly, so it needs filesystem access to the DB but no
    login. All of that account's sessions are revoked unless --keep-sessions, so a
    stolen cookie can't outlive the credential it was issued against. Deliberately
    CLI-only — never exposed as a web job.
    """
    from synopticon.web import auth

    settings = _settings()
    conn = _conn(settings)
    users = auth.list_users(conn)
    if not users:
        typer.echo(
            "no web accounts exist yet — start the GUI (`synopticon web`) and create "
            "one in the setup wizard",
            err=True,
        )
        raise typer.Exit(1)

    names = [u["username"] for u in users]
    if username is None:
        if len(users) > 1:
            typer.echo(
                f"several accounts exist ({', '.join(names)}) — name the one to reset",
                err=True,
            )
            raise typer.Exit(1)
        user = users[0]
    else:
        user = next((u for u in users if u["username"] == username), None)
        if user is None:
            typer.echo(
                f"no such account: {username!r} (known: {', '.join(names)})", err=True
            )
            raise typer.Exit(1)

    if password is None:
        password = typer.prompt(
            f"New password for {user['username']}", hide_input=True, confirmation_prompt=True
        )
    if not password:
        typer.echo("password must not be empty", err=True)
        raise typer.Exit(1)

    auth.change_password(conn, user["id"], password)
    revoked = 0 if keep_sessions else auth.delete_user_sessions(conn, user["id"])
    typer.echo(f"password reset for {user['username']}")
    if revoked:
        typer.echo(f"revoked {revoked} active session(s) — log in again")
    get_emitter().result(stats={"username": user["username"], "sessions_revoked": revoked})


@app.command("web-access")
def web_access(
    clear: bool = typer.Option(False, "--clear", help="Empty the allowed-address list."),
    allow: list[str] = typer.Option(
        [], "--allow", help="Address or CIDR range to allow (repeatable)."
    ),
    allow_private: bool = typer.Option(
        None,
        "--allow-private/--no-allow-private",
        help="Always allow local networks alongside the list above.",
    ),
):
    """Report or repair who may reach the web interface -- from the server.

    With no options, reports what is currently configured and which file it
    came from. `--clear` is the recovery path an address list locks itself out
    with: run this over SSH or a console on the box, then restart Synopticon.
    Deliberately CLI-only -- never a web job, because a job would let an
    already-open session loosen the very list that is about to lock it out on
    the next restart.
    """
    from synopticon.config import _config_file
    from synopticon.web import clientip, configio

    settings = _settings()
    target = configio.config_target(settings)
    writing = clear or allow or allow_private is not None

    if not writing:
        sec = settings.security
        typer.echo(f"config file: {target}")
        typer.echo(
            f"allow_from: {sec.allow_from or '(empty -- every address is allowed)'}"
        )
        typer.echo(f"allow_private_networks: {sec.allow_private_networks}")
        typer.echo(f"trusted_proxies: {sec.trusted_proxies or '(empty)'}")
        return

    # Guard 0's refusal at the CLI surface (F7): a TOML edit to a key the
    # environment already sets has no effect, and pretending otherwise trains
    # an operator to keep editing a file nobody reads.
    shadowed = [k for k in configio._env_overrides(settings) if k.startswith("security.")]
    if shadowed:
        clauses = "; ".join(
            f"{key} is set by the environment variable {configio._env_var_name(key)}, "
            "which overrides config.toml"
            for key in shadowed
        )
        typer.echo(
            f"{clauses}. Editing the file will not help. Unset it (docker "
            "compose: remove the line from `environment:`) and restart Synopticon.",
            err=True,
        )
        raise typer.Exit(1)

    if _config_file() is None:
        typer.echo(
            "Warning: no existing config file was found from this directory. "
            "Synopticon looks for ./config.toml, ./data/config.toml and "
            "/data/config.toml, and the first two are relative to where you run "
            "the command. If the running install reads a different file, this "
            "write will have no effect on it -- run this from the install "
            "directory, or set SYNOPTICON_CONFIG to the file's path.",
            err=True,
        )

    partial: dict = {"security": {}}
    if clear:
        partial["security"]["allow_from"] = []
    elif allow:
        partial["security"]["allow_from"] = list(allow)
    if allow_private is not None:
        partial["security"]["allow_private_networks"] = allow_private

    try:
        errors = configio.write_config(settings, partial)
    except ImportError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1)
    if errors:
        for err in errors:
            typer.echo(f"{err['loc']}: {err['msg']}", err=True)
        raise typer.Exit(2)

    if allow:
        trusted = settings.security.trusted_proxies
        if not trusted:
            typer.echo(
                "Warning: [security] trusted_proxies is empty, so every visitor "
                "behind a reverse proxy arrives as the proxy's own address and "
                "this list cannot tell them apart. If you run a proxy, list it "
                "and configure it to overwrite X-Forwarded-For (nginx: "
                "proxy_set_header X-Forwarded-For $remote_addr;).",
                err=True,
            )
        elif all(
            clientip.is_loopback(str(net.network_address))
            for net in clientip.parse_networks(trusted)
        ):
            typer.echo(
                "Warning: [security] trusted_proxies only lists loopback "
                "addresses, so a same-host proxy that does not overwrite "
                "X-Forwarded-For lets any visitor claim any address. Configure "
                "it to overwrite the header (nginx: proxy_set_header "
                "X-Forwarded-For $remote_addr;).",
                err=True,
            )

    typer.echo(f"Wrote {target}.")
    if clear:
        typer.echo("Cleared. ", nl=False)
    typer.echo(
        "Restart Synopticon for it to take effect (docker compose restart synopticon)."
    )
    get_emitter().result(
        stats={
            "path": str(target),
            "allow_from": partial["security"].get("allow_from"),
            "allow_private_networks": partial["security"].get("allow_private_networks"),
        }
    )


@app.command("disable-2fa")
def disable_2fa(
    username: str = typer.Argument(None, help="Account to change (default: the only account)."),
):
    """Turn off two-step sign-in for an account, from the server.

    The recovery path when a device with the authenticator app is lost: it
    drops the confirmed factor and its backup codes, discards any half-finished
    sign-in that was waiting on a code, and revokes every session of that
    account -- turning off a second factor from the server is something you do
    when you have lost control of a device. Idempotent: run against an account
    with no factor, it reports that and exits 0. Deliberately CLI-only — never
    exposed as a web job.
    """
    from synopticon.web import auth

    settings = _settings()
    conn = _conn(settings)
    users = auth.list_users(conn)
    if not users:
        typer.echo(
            "no web accounts exist yet — start the GUI (`synopticon web`) and create "
            "one in the setup wizard",
            err=True,
        )
        raise typer.Exit(1)

    names = [u["username"] for u in users]
    if username is None:
        if len(users) > 1:
            typer.echo(
                f"several accounts exist ({', '.join(names)}) — name the one to change",
                err=True,
            )
            raise typer.Exit(1)
        user = users[0]
    else:
        user = next((u for u in users if u["username"] == username), None)
        if user is None:
            typer.echo(
                f"no such account: {username!r} (known: {', '.join(names)})", err=True
            )
            raise typer.Exit(1)

    was_enrolled = auth.totp_enabled(conn, user["id"])
    auth.disable_totp(conn, user["id"])
    challenges_dropped = auth.purge_user_challenges(conn, user["id"])
    sessions_revoked = auth.delete_user_sessions(conn, user["id"])
    auth.record_attempt(
        conn,
        event="security_change",
        outcome="success",
        reason="totp_disabled",
        username=user["username"],
        user_id=user["id"],
        ip=None,
        user_agent=None,
    )
    if was_enrolled:
        typer.echo(f"two-step sign-in turned off for {user['username']}")
    else:
        typer.echo(f"{user['username']} did not have two-step sign-in on")
    if sessions_revoked:
        typer.echo(f"revoked {sessions_revoked} active session(s) — log in again")
    typer.echo("This takes effect immediately; no restart needed.")
    get_emitter().result(
        stats={
            "user": user["username"],
            "was_enrolled": bool(was_enrolled),
            "sessions_revoked": int(sessions_revoked),
            "challenges_dropped": int(challenges_dropped),
        }
    )


@app.command("session-pin")
def session_pin(
    mode: str = typer.Argument(
        "off", help="One of off, device, device+network."
    ),
    username: str = typer.Argument(None, help="Account to change (default: the only account)."),
):
    """Change an account's session-pinning setting from the shell.

    Only `off` can be set from here: `device` and `device+network` pin a session
    to the browser that requests them, and the server has no way to know which
    one to pin to. `off` clears the setting AND unpins every existing session in
    place (it does not sign anyone out) -- the recovery path out of a pin loop
    that keeps signing a legitimate browser out. Deliberately CLI-only.
    """
    from synopticon.web import auth

    if mode not in auth.PIN_MODES:
        typer.echo(f"unknown mode {mode!r} (known: {', '.join(auth.PIN_MODES)})", err=True)
        raise typer.Exit(2)
    if mode != auth.PIN_OFF:
        typer.echo(
            "Turn this on from Settings -> Access in the browser you want to keep "
            "signed in -- the server has no way to know which device to pin to.",
            err=True,
        )
        raise typer.Exit(2)

    settings = _settings()
    conn = _conn(settings)
    users = auth.list_users(conn)
    if not users:
        typer.echo(
            "no web accounts exist yet — start the GUI (`synopticon web`) and create "
            "one in the setup wizard",
            err=True,
        )
        raise typer.Exit(1)

    names = [u["username"] for u in users]
    if username is None:
        if len(users) > 1:
            typer.echo(
                f"several accounts exist ({', '.join(names)}) — name the one to change",
                err=True,
            )
            raise typer.Exit(1)
        user = users[0]
    else:
        user = next((u for u in users if u["username"] == username), None)
        if user is None:
            typer.echo(
                f"no such account: {username!r} (known: {', '.join(names)})", err=True
            )
            raise typer.Exit(1)

    pinned_before = conn.execute(
        "SELECT COUNT(*) AS n FROM web_sessions WHERE user_id = ? AND pin_mode IS NOT NULL",
        (user["id"],),
    ).fetchone()["n"]
    auth.set_pin_mode(conn, user["id"], auth.PIN_OFF, keep_token=None, client=None)
    auth.record_attempt(
        conn,
        event="security_change",
        outcome="success",
        reason="session_pin_changed",
        username=user["username"],
        user_id=user["id"],
        ip=None,
        user_agent=None,
    )
    typer.echo(f"session pinning turned off for {user['username']}")
    typer.echo("This takes effect immediately; no restart needed.")
    get_emitter().result(
        stats={"user": user["username"], "mode": "off", "sessions_unpinned": int(pinned_before)}
    )


@app.command("db-migrate")
def db_migrate(
    source: str = typer.Option(
        None,
        "--from",
        help="Database to copy out of (default: the SQLite file under data_dir).",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
):
    """Copy an existing library into the configured database backend.

    Switching `[database] backend` to postgres points Synopticon at an empty
    database — this copies a library across so the switch does not cost a fresh
    sync and a multi-hour re-extract. Run it once, with nothing else touching
    either database, after the new backend is configured.

    The destination is whatever `[database]` currently selects; the source
    defaults to the SQLite file that backend replaced. Refuses to run if the
    destination already holds data.
    """
    from synopticon.db import copy as db_copy

    settings = _settings()
    target_desc = store.describe(settings)
    source_target = source or settings.storage.db_path
    if str(source_target) == target_desc:
        typer.echo(
            "source and destination are the same database — set [database] to the "
            "backend you want to copy *into* first",
            err=True,
        )
        raise typer.Exit(1)

    src = store.connect(source_target)
    dst = store.connect(settings)
    try:
        existing = db_copy.non_empty_tables(dst)
        if existing:
            typer.echo(f"destination {target_desc} is not empty:", err=True)
            for table, n in sorted(existing.items()):
                typer.echo(f"  {table}: {n} rows", err=True)
            typer.echo("refusing to copy into a populated database", err=True)
            raise typer.Exit(1)

        counts = db_copy.non_empty_tables(src)
        total = sum(counts.values())
        typer.echo(f"Copy {total} rows from {source_target} to {target_desc}:")
        for table, n in sorted(counts.items()):
            typer.echo(f"  {table}: {n} rows")
        if not total:
            typer.echo("nothing to copy")
            return
        if not yes:
            typer.confirm("Proceed?", abort=True)

        emitter = get_emitter()
        emitter.phase("db.copy")

        def on_progress(table: str, done: int, total: int | None) -> None:
            emitter.progress("db.copy", done, total, space=table)
            if not emitter.enabled and total and done == total:
                typer.echo(f"  {table}: {done} rows copied")

        copied = db_copy.copy_database(src, dst, progress=on_progress)
        moved = sum(copied.values())
        typer.echo(f"copied {moved} rows into {target_desc}")
        emitter.result(stats={"rows": moved, "tables": copied})
    finally:
        src.close()
        dst.close()


@app.command()
def apply(
    kinds: str = typer.Option(
        "assign,low_confidence",
        help="Comma-separated kinds: assign,low_confidence,reassign,merge,merge_named,new_person. "
        "assign and low_confidence are both approved face assignments and apply by default.",
    ),
    person_id: int = typer.Option(None, help="Scope to a single person id."),
    apply_: bool = typer.Option(False, "--apply", help="Actually write to the NAS (default: dry-run)."),
    apply_merges: bool = typer.Option(
        False, help="Extra gate required to apply merges (unnamed side involved)."
    ),
    apply_merges_named: bool = typer.Option(
        False,
        help="Extra gate required to apply merge_named items — joining two "
        "already-named people, irreversible and destroys a human label.",
    ),
    apply_reassigns: bool = typer.Option(
        False, help="Extra gate required to apply reassigns (moves an existing Synology face label to a different person)."
    ),
    space: str = typer.Option(None, help="Limit to items in one space (default: all)."),
    show_audit: bool = typer.Option(False, "--report", help="Print the audit trail afterwards."),
):
    """Apply approved review items to the NAS. Dry-run unless --apply is given."""
    from synopticon import audit
    from synopticon.syno.client import SynoClient
    from synopticon.syno.writeback import (
        DryRunWriter,
        SynoWriter,
        apply_reviewed,
        configure_apply_logging,
    )

    settings = _settings()
    conn = _conn(settings)
    kind_set = {k.strip() for k in kinds.split(",") if k.strip()}

    # Per-operation apply log lives at the project root (alongside dry-runs too).
    logfile = configure_apply_logging(Path(__file__).resolve().parents[2] / "apply.log")
    typer.echo(f"logging apply operations to {logfile}")

    get_emitter().phase("apply")
    if apply_:
        with SynoClient(settings, conn) as client:
            writer = SynoWriter(client, conn)
            stats = apply_reviewed(
                conn, writer, kind_set, person_id=person_id,
                apply_merges=apply_merges, apply_merges_named=apply_merges_named,
                apply_reassigns=apply_reassigns, space=space,
            )
    else:
        typer.echo("DRY RUN (pass --apply to write to the NAS)")
        stats = apply_reviewed(
            conn, DryRunWriter(conn), kind_set, person_id=person_id,
            apply_merges=apply_merges, apply_merges_named=apply_merges_named,
            apply_reassigns=apply_reassigns, space=space,
        )
    typer.echo(f"{stats}")
    if show_audit:
        for row in audit.tail(conn, limit=50):
            typer.echo(dict(row))


@app.command("apply-all")
def apply_all(
    yes: bool = typer.Option(
        False, "--yes", "-Y", help="Skip the confirmation prompt."
    ),
    apply_merges_named: bool = typer.Option(
        False,
        help="Also apply named->named merges (required to include them with -Y; "
        "interactively they get a separate confirmation instead).",
    ),
    person_id: int = typer.Option(None, help="Scope to a single person id."),
    space: str = typer.Option(None, help="Limit to items in one space (default: all)."),
    show_audit: bool = typer.Option(False, "--report", help="Print the audit trail afterwards."),
):
    """Apply ALL approved review items — assigns, reassigns, and merges — to the NAS.

    Unlike `apply` there is no dry-run stage and the merge/reassign gates are
    implicitly lifted; the confirmation prompt (or --yes/-Y) is the only gate.
    The exception is `merge_named` (joining two already-named people): it is
    always listed with a loud warning and requires a *separate* confirmation,
    or --apply-merges-named when running non-interactively with -Y.
    """
    from synopticon import audit
    from synopticon.syno.client import SynoClient
    from synopticon.syno.writeback import (
        ASSIGN_KINDS,
        MERGE_KIND,
        MERGE_NAMED_KIND,
        REASSIGN_KIND,
        SynoWriter,
        apply_reviewed,
        configure_apply_logging,
        item_space,
    )

    settings = _settings()
    conn = _conn(settings)
    kind_set = set(ASSIGN_KINDS) | {REASSIGN_KIND, MERGE_KIND, MERGE_NAMED_KIND}

    placeholders = ",".join("?" for _ in kind_set)
    in_scope = [
        (row["kind"], json.loads(row["payload_json"]))
        for row in conn.execute(
            f"SELECT kind, payload_json FROM review_queue "
            f"WHERE status = 'approved' AND kind IN ({placeholders}) ORDER BY item_id",
            sorted(kind_set),
        )
    ]
    if space is not None:
        in_scope = [(k, p) for k, p in in_scope if item_space(k, p) == space]
    counts: dict[str, int] = {}
    for kind, _ in in_scope:
        counts[kind] = counts.get(kind, 0) + 1
    total = sum(counts.values())
    if not total:
        typer.echo("nothing to do: no approved review items")
        raise typer.Exit()

    summary = ", ".join(f"{n} {kind}" for kind, n in sorted(counts.items()))
    typer.echo(f"approved items: {summary}")
    if counts.get(MERGE_KIND):
        typer.echo("note: merges are irreversible — consider a NAS snapshot first")

    # Named->named merges are the one dangerous class: list every pair and gate
    # them behind their own confirmation, separate from the bulk prompt.
    named_count = counts.get(MERGE_NAMED_KIND, 0)
    include_named = False
    if named_count:
        typer.secho(
            f"WARNING: {named_count} approved merge(s) join two already-named "
            "people — irreversible and each destroys a human-assigned label:",
            fg="red",
        )
        for kind, payload in in_scope:
            if kind != MERGE_NAMED_KIND:
                continue
            a, b = payload.get("person_a") or {}, payload.get("person_b") or {}
            la = a.get("name") or a.get("person_id")
            lb = b.get("name") or b.get("person_id")
            typer.echo(f"  - {la} (id {a.get('person_id')}) ↔ {lb} (id {b.get('person_id')})")
        if apply_merges_named:
            include_named = True
        elif not yes:
            include_named = typer.confirm(
                "also apply these named->named merges?", default=False
            )
        else:
            typer.echo(
                "skipping named->named merges "
                "(pass --apply-merges-named to include them with -Y)"
            )

    write_total = total - (0 if include_named else named_count)
    if not yes:
        typer.confirm(f"write {write_total} item(s) to the NAS?", abort=True)

    logfile = configure_apply_logging(Path(__file__).resolve().parents[2] / "apply.log")
    typer.echo(f"logging apply operations to {logfile}")

    get_emitter().phase("apply")
    with SynoClient(settings, conn) as client:
        writer = SynoWriter(client, conn)
        stats = apply_reviewed(
            conn, writer, kind_set, person_id=person_id,
            apply_merges=True, apply_merges_named=include_named, apply_reassigns=True,
            space=space,
        )
    typer.echo(f"{stats}")
    if show_audit:
        for row in audit.tail(conn, limit=50):
            typer.echo(dict(row))


@app.command()
def dedupe(
    exact: bool = typer.Option(False, "--exact", help="Delete byte-identical (sha256) duplicates."),
    visual: bool = typer.Option(False, "--visual", help="Delete near-identical (phash) duplicates."),
    threshold: int = typer.Option(
        5, help="Max phash hamming distance (0-64) for --visual matches; lower is stricter."
    ),
    apply_: bool = typer.Option(False, "--apply", help="Actually delete from the NAS (default: dry-run)."),
    space: str = typer.Option(None, help="Limit to one space (default: all configured)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt when deleting."),
):
    """Delete duplicate photos from the NAS using synced content hashes.

    --exact removes byte-identical copies (grouped by sha256); --visual removes
    visually near-identical copies (phash within --threshold bits). The
    highest-resolution photo in each group is kept, the rest deleted. Hashes are
    trusted, so there is no review step — but this is dry-run unless --apply is
    given, and it prints a Synology Photos link per photo first.
    """
    from synopticon import dedupe as dd
    from synopticon.dedupe_writeback import delete_items
    from synopticon.syno.client import SynoClient
    from synopticon.syno.writeback import configure_apply_logging

    if not exact and not visual:
        typer.echo("nothing to do: pass --exact and/or --visual", err=True)
        raise typer.Exit(1)

    settings = _settings()
    conn = _conn(settings)
    spaces = _spaces(settings, space)

    emitter = get_emitter()
    drop_ids_by_space: dict[str, list[int]] = {}
    total_groups = total_drop = total_bytes = 0
    for sp in spaces:
        emitter.phase("dedupe.scan", space=sp)
        groups = []
        if exact:
            typer.echo(f"[{sp}] scanning for byte-identical (sha256) duplicates")
            groups += dd.find_exact(conn, sp)
        if visual:
            typer.echo(
                f"[{sp}] scanning for near-identical (phash within {threshold} bits) duplicates"
            )
            groups += dd.find_visual(conn, sp, threshold)
        if not groups:
            typer.echo(f"[{sp}] no duplicate groups")
            continue
        typer.echo(f"\n[{sp}] {len(groups)} duplicate group(s):")
        unique_drop: dict[int, Row] = {}
        for grp in groups:
            keep = grp.keep
            kurl = _item_web_url(settings, sp, store.link_photo_id(conn, sp, keep["id"]))
            typer.echo(
                f"  {grp.kind}: keep {keep['id']} ({keep['filename']}, "
                f"{keep['width']}x{keep['height']}){' -> ' + kurl if kurl else ''}"
            )
            for d in grp.drop:
                unique_drop.setdefault(d["id"], d)
                url = _item_web_url(settings, sp, store.link_photo_id(conn, sp, d["id"]))
                typer.echo(
                    f"      drop {d['id']} ({d['filename']}, {_human_bytes(d['filesize'])})"
                    f"{' -> ' + url if url else ''}"
                )
        drop_ids_by_space[sp] = dd.collect_drop_ids(groups)
        total_groups += len(groups)
        total_drop += len(unique_drop)
        total_bytes += sum(int(r["filesize"] or 0) for r in unique_drop.values())

    if total_drop == 0:
        typer.echo("no duplicates found")
        return

    typer.echo(
        f"\ntotal: {total_groups} group(s), {total_drop} photo(s), "
        f"{_human_bytes(total_bytes)} reclaimable"
    )

    logfile = configure_apply_logging(Path(__file__).resolve().parents[2] / "apply.log")

    if not apply_:
        typer.echo("\nDRY RUN — pass --apply to delete these photos from the NAS")
        emitter.phase("dedupe.delete", dry_run=True)
        for sp, ids in drop_ids_by_space.items():
            delete_items(conn, None, sp, ids, dry_run=True)
        emitter.result(stats={"groups": total_groups, "drop": total_drop}, dry_run=True)
        return

    if not yes:
        typer.confirm(f"delete {total_drop} photo(s) from the NAS?", abort=True)
    typer.echo(f"logging delete operations to {logfile}")
    emitter.phase("dedupe.delete")
    agg = {"deleted": 0, "skipped": 0, "failed": 0}
    with SynoClient(settings, conn) as client:
        for sp, ids in drop_ids_by_space.items():
            stats = delete_items(conn, client, sp, ids, dry_run=False)
            for k in agg:
                agg[k] += stats[k]
    typer.echo(f"{agg}")
    emitter.result(stats=agg)


@eval_app.command("holdout")
def eval_holdout(
    mask_fraction: float = typer.Option(0.2),
    seed: int = typer.Option(42),
):
    """Mask a fraction of known labels, recluster, and measure recovery."""
    from synopticon.eval.holdout import run_holdout

    settings = _settings()
    conn = _conn(settings)
    metrics = run_holdout(conn, settings, mask_fraction=mask_fraction, seed=seed)
    typer.echo(json.dumps(metrics, indent=2))


@eval_app.command("corrupt")
def eval_corrupt(
    fraction: float = typer.Option(0.05, help="Share of correct tags to move to the wrong person."),
    seed: int = typer.Option(42),
    mode: str = typer.Option(
        "both",
        help="Who the wrong person is: random, lookalike (closest other person) or both.",
    ),
):
    """Tag a sample of faces as the wrong person, group the faces again, and measure how many
    come back as reassigns. Never touches the NAS."""
    from synopticon.eval.corruption import MODES, run_corruption

    modes = MODES if mode == "both" else (mode,)
    if any(m not in MODES for m in modes):
        raise typer.BadParameter(f"choose one of {', '.join(MODES)} or both", param_hint="--mode")
    settings = _settings()
    conn = _conn(settings)
    metrics = run_corruption(conn, settings, fraction=fraction, seed=seed, modes=modes)
    typer.echo(json.dumps(metrics, indent=2))


@eval_app.command("grid")
def eval_grid(
    grid_json: str = typer.Argument(..., help='e.g. \'{"edge_threshold": [0.45, 0.5, 0.55]}\''),
    mask_fraction: float = typer.Option(0.2),
    seed: int = typer.Option(42),
):
    """Grid-search tunables; writes eval_grid.csv under data_dir."""
    from synopticon.eval.holdout import grid_search

    settings = _settings()
    conn = _conn(settings)
    rows = grid_search(conn, settings, json.loads(grid_json), mask_fraction=mask_fraction, seed=seed)
    typer.echo(f"{len(rows)} combinations evaluated -> {settings.storage.data_dir / 'eval_grid.csv'}")


if __name__ == "__main__":
    app()
