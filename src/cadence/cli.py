from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from cadence.audit import (
    build_context,
    enrich_changed_paths,
    fetch_action_index,
    fetch_root_package_json,
    run_audit,
    runs_with_steps,
    summarize_pipeline,
)
from cadence.commitstore import backfill_tree_shas, store_commits, unfetched_shas
from cadence.commitstore import coverage as commit_coverage
from cadence.config import settings
from cadence.configstore import store_snapshot
from cadence.corpus import CORPUS
from cadence.cost import render_saving
from cadence.db import apply_migrations, connect
from cadence.ingest import BackfillStats, backfill_window, ingest_repo
from cadence.logstore import LocalLogStore
from cadence.preview import preview_cache_fixes
from cadence.providers import GitHubProvider
from cadence.providers.base import RateLimited
from cadence.queue import enqueue
from cadence.report import (
    build_model,
    report_json,
)
from cadence.report import (
    write_report as write_html_report,
)
from cadence.source import CACHE_DIR, PreviewSource, capture_source
from cadence.suppress import (
    IGNORE_FILE,
    SuppressionError,
    collect,
    list_suppressed,
    suppress_one,
    unsuppress_one,
)
from cadence.suppress import apply as suppress_apply
from cadence.worker import run_worker
from cadence.workflow import parse_workflow

app = typer.Typer(no_args_is_help=True, help="Evidence-grounded CI intelligence.")
db_app = typer.Typer(no_args_is_help=True, help="Database management.")
worker_app = typer.Typer(no_args_is_help=True, help="The ingest queue's consumer side.")
queue_app = typer.Typer(no_args_is_help=True, help="Inspect the ingest queue.")
corpus_app = typer.Typer(no_args_is_help=True, help="The no-install evaluation corpus.")
webhook_app = typer.Typer(no_args_is_help=True, help="The webhook receiver.")
commits_app = typer.Typer(
    no_args_is_help=True, help="Fetch what each commit changed (paths + tree sha)."
)
app.add_typer(db_app, name="db")
app.add_typer(worker_app, name="worker")
app.add_typer(queue_app, name="queue")
app.add_typer(corpus_app, name="corpus")
app.add_typer(webhook_app, name="webhook")
app.add_typer(commits_app, name="commits")
fix_app = typer.Typer(no_args_is_help=True, help="Preview deterministic workflow fixes.")
app.add_typer(fix_app, name="fix")

console = Console()


@fix_app.command("preview")
def fix_preview(
    repo: str = typer.Argument(..., help="owner/name, already ingested"),
    ref: str | None = typer.Option(None, help="Branch, tag or commit; default: default branch."),
    workflow: str | None = typer.Option(None, help="Restrict to this workflow path."),
    job: str | None = typer.Option(None, help="Restrict to this YAML job key."),
    snapshot: Annotated[Path | None, typer.Option(
        help="Read a saved snapshot offline.", exists=True, dir_okay=False,
    )] = None,
    cache_dir: Annotated[Path, typer.Option(help="Where to save pinned snapshots.")] = CACHE_DIR,
    json_out: Annotated[Path | None, typer.Option("--json", help="Write preview JSON.")] = None,
    window: int = typer.Option(90, min=1, help="Days of stored history to analyse."),
    limit: int = typer.Option(500, min=1, help="Maximum stored runs to analyse."),
) -> None:
    """Preview npm/pip cache inputs using repository files and observed install timings."""
    parts = repo.split("/")
    if len(parts) != 2 or not all(parts):
        raise typer.BadParameter("repo must be owner/name")
    if snapshot and ref:
        raise typer.BadParameter("choose a saved snapshot or a live ref")
    owner, name = parts

    async def _run() -> None:
        if snapshot:
            source = PreviewSource.load(snapshot)
            source_path = snapshot
        else:
            provider = GitHubProvider(_require_token())
            try:
                remote_repo = await provider.get_repo(owner, name)
                source = await capture_source(
                    provider, remote_repo, ref=ref, workflow_path=workflow,
                )
                source_path = source.save(cache_dir)
            finally:
                await provider.aclose()
        if workflow:
            if workflow not in source.workflows:
                raise ValueError("workflow is not in the saved source snapshot")
            source.workflows = {workflow: source.workflows[workflow]}
        if job and not any(job in parse_workflow(p, text).jobs
                           for p, text in source.workflows.items()):
            raise ValueError("job key is not in the selected workflows")
        with connect() as conn:
            conn.execute("SET TRANSACTION READ ONLY")
            row = conn.execute("SELECT id FROM repo WHERE owner = %s AND name = %s",
                               (owner, name)).fetchone()
            if not row:
                raise ValueError(f"{repo} is not ingested; run cadence ingest first")
            ctx = build_context(
                conn, row["id"], source.workflows, window_days=window, limit_runs=limit,
                root_package_json=source.package_json, actions=source.actions,
            )
            if not ctx.runs:
                raise ValueError(f"no ingested runs in the last {window} days")
            suppressed = conn.execute(
                "SELECT kind, dedupe_key, suppress_scope, suppressed_reason FROM finding"
                " WHERE repo_id = %s AND status = 'suppressed'", (row["id"],),
            ).fetchall()
            previews = preview_cache_fixes(ctx, source, job_key=job, suppressed=list(suppressed))
        output = {
            "repo": source.repo, "ref": source.inventory.ref,
            "source_snapshot": str(source_path),
            "fixer": "cache.setup@1", "previews": [p.as_dict() for p in previews],
        }
        if json_out:
            json_out.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
        accepted = sum(p.result.ok for p in previews)
        typer.echo(f"{source.repo} @ {source.inventory.ref}: "
                   f"{accepted} cache preview(s), {len(previews) - accepted} declined")
        for preview in previews:
            if preview.result.diff:
                typer.echo(preview.result.diff.unified, nl=False)
                typer.echo(preview.result.diff.summary)
                if preview.finding.savings:
                    typer.echo(f"Saving: {preview.finding.savings.render()}")
            else:
                typer.echo(f"{preview.finding.dedupe_key}: {preview.result.declined}")

    try:
        asyncio.run(_run())
    except ValueError as exc:
        console.print(str(exc), style="red", markup=False)
        raise typer.Exit(1) from None


def _require_token() -> str:
    if not settings.github_token:
        console.print(
            "[red]No GitHub token.[/red] Set CADENCE_GITHUB_TOKEN in .env — "
            "the gh CLI's works: [cyan]export CADENCE_GITHUB_TOKEN=$(gh auth token)[/cyan]"
        )
        raise typer.Exit(1)
    return settings.github_token


@db_app.command("init")
def db_init() -> None:
    """Apply pending migrations."""
    applied = apply_migrations()
    if applied:
        for name in applied:
            console.print(f"[green]applied[/green] {name}")
    else:
        console.print("[dim]schema up to date[/dim]")


@app.command()
def ingest(
    repo: str = typer.Argument(..., help="owner/name"),
    limit: int = typer.Option(100, help="How many recent runs to pull."),
    no_jobs: bool = typer.Option(False, "--no-jobs", help="Run metadata only, skip step timings."),
) -> None:
    """Ingest a repo's run history. Read-only; no App install required."""
    token = _require_token()
    try:
        owner, name = repo.split("/", 1)
    except ValueError:
        console.print("[red]repo must be owner/name[/red]")
        raise typer.Exit(1) from None

    async def _run() -> None:
        provider = GitHubProvider(token)
        try:
            with connect() as conn, console.status(f"ingesting {repo}…"):
                stats = await ingest_repo(
                    provider, conn, owner, name, limit=limit, fetch_jobs=not no_jobs
                )
            if stats.not_modified:
                console.print(f"[dim]{repo}: unchanged since last poll (304)[/dim]")
            else:
                console.print(f"[green]{repo}[/green]: {stats}")
        finally:
            await provider.aclose()

    asyncio.run(_run())


def _parse_instant(text: str) -> datetime:
    """A UTC instant from `YYYY-MM-DD` (its start) or an ISO timestamp."""
    try:
        if len(text) == 10:
            return datetime.combine(date.fromisoformat(text), datetime.min.time(), UTC)
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise typer.BadParameter(f"not a date or ISO timestamp: {text!r}") from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@app.command()
def backfill(
    repo: str = typer.Argument(..., help="owner/name"),
    since: str = typer.Option(..., help="First UTC day to fetch, YYYY-MM-DD."),
    until: str = typer.Option(None, help="Last UTC day to fetch, YYYY-MM-DD; default today."),
    no_jobs: bool = typer.Option(False, "--no-jobs", help="Run metadata only, skip step timings."),
    reserve: int = typer.Option(
        500, min=0,
        help="Requests to leave unspent for other users of the same token. Below this, "
             "wait for the rate-limit reset instead of spending into it.",
    ),
    day_timeout: int = typer.Option(
        900, min=60, help="Seconds before one day's fetch is abandoned and retried."
    ),
) -> None:
    """Fetch the runs created between two dates, oldest day first, for backtests.

    `ingest` walks newest-first to a run count and keeps a delta-poll cursor; this walks a
    date range one UTC day at a time and never touches that cursor. Each day commits on its
    own, and runs already stored with their jobs are skipped, so an interrupted backfill
    resumes by re-running it. GitHub drops step timings after roughly 120 days (observed
    2026-11-24), so older days yield job timings without steps.
    """
    token = _require_token()
    try:
        owner, name = repo.split("/", 1)
    except ValueError:
        console.print("[red]repo must be owner/name[/red]")
        raise typer.Exit(1) from None
    first = _parse_instant(since)
    last = _parse_instant(until) if until else datetime.now(UTC).replace(
        hour=0, minute=0, second=0, microsecond=0)
    if last < first:
        raise typer.BadParameter("--until is before --since")

    async def _run() -> None:
        provider = GitHubProvider(token)
        total = BackfillStats()
        try:
            gh_repo = await provider.get_repo(owner, name)
            day, failures = first, 0
            while day <= last:
                remaining, reset_in = await provider.rate_remaining()
                if remaining < reserve:
                    console.print(f"[dim]{remaining} requests left (reserve {reserve}); "
                                  f"waiting {reset_in:.0f}s for the reset[/dim]")
                    await asyncio.sleep(reset_in + 5)
                    continue
                end = day + timedelta(days=1) - timedelta(seconds=1)
                try:
                    # Bounded: an unexplained hang once held a worker for 19 hours
                    # (CAVEATS 34). A day is atomic, so abandoning one loses nothing.
                    with connect() as conn:
                        stats = await asyncio.wait_for(
                            backfill_window(provider, conn, gh_repo, day, end,
                                            fetch_jobs=not no_jobs),
                            timeout=day_timeout,
                        )
                except RateLimited as exc:
                    console.print(f"[yellow]rate limited; waiting "
                                  f"{exc.retry_after_seconds:.0f}s[/yellow]")
                    await asyncio.sleep(exc.retry_after_seconds + 5)
                    continue
                except TimeoutError:
                    failures += 1
                    console.print(f"[yellow]{day:%Y-%m-%d}: timed out after {day_timeout}s "
                                  f"(attempt {failures}/3)[/yellow]")
                    if failures >= 3:
                        console.print("[red]giving up; re-run to resume[/red]")
                        raise typer.Exit(1) from None
                    continue
                failures = 0
                for field in ("runs_seen", "runs_written", "jobs_written", "steps_written",
                              "pages_fetched", "runs_skipped_known", "windows_split"):
                    setattr(total, field, getattr(total, field) + getattr(stats, field))
                console.print(f"{day:%Y-%m-%d}: {stats} · {remaining} requests left")
                day += timedelta(days=1)
            console.print(f"[green]{repo}[/green]: {total}")
        finally:
            await provider.aclose()

    asyncio.run(_run())


@app.command()
def stats(repo: str = typer.Argument(..., help="owner/name")) -> None:
    """What we hold for a repo, and whether the timings hang together."""
    try:
        owner, name = repo.split("/", 1)
    except ValueError:
        console.print("[red]repo must be owner/name[/red]")
        raise typer.Exit(1) from None

    with connect() as conn:
        row = conn.execute(
            "SELECT id, is_private, first_ingested_at, last_polled_at"
            " FROM repo WHERE owner = %s AND name = %s",
            (owner, name),
        ).fetchone()
        if not row:
            console.print(f"[yellow]{repo} not ingested yet[/yellow]")
            raise typer.Exit(1)

        repo_id = row["id"]
        counts = conn.execute(
            """
            SELECT
              (SELECT count(*) FROM run WHERE repo_id = %(r)s) AS runs,
              (SELECT count(*) FROM job WHERE repo_id = %(r)s) AS jobs,
              (SELECT count(*) FROM step s JOIN job j ON j.id = s.job_id
                WHERE j.repo_id = %(r)s) AS steps,
              (SELECT count(*) FROM run WHERE repo_id = %(r)s AND run_attempt > 1) AS reruns,
              (SELECT count(*) FROM run
                WHERE repo_id = %(r)s AND conclusion = 'failure') AS failures,
              (SELECT min(created_at) FROM run WHERE repo_id = %(r)s) AS oldest,
              (SELECT max(created_at) FROM run WHERE repo_id = %(r)s) AS newest
            """,
            {"r": repo_id},
        ).fetchone()

        table = Table(title=f"{repo}  ({'private' if row['is_private'] else 'public'})")
        table.add_column("metric", style="cyan")
        table.add_column("value", justify="right")
        table.add_row("runs", f"{counts['runs']:,}")
        table.add_row("jobs", f"{counts['jobs']:,}")
        table.add_row("steps", f"{counts['steps']:,}")
        table.add_row("failures", f"{counts['failures']:,}")

        # The rerun rate is the leading indicator for Phase 3: published research puts it
        # near 3.2% of builds, of which ~68% are genuinely flaky. If the corpus comes in
        # far below that, the flaky classifier will not have enough gold labels to train
        # and ingest breadth has to increase before week 14.
        rerun_pct = (counts["reruns"] / counts["runs"] * 100) if counts["runs"] else 0.0
        table.add_row("reruns (gold-label source)", f"{counts['reruns']:,} ({rerun_pct:.1f}%)")

        if counts["oldest"]:
            span = counts["newest"] - counts["oldest"]
            table.add_row("history span", f"{span.days} days")
        console.print(table)

        # Phase 0 ship criterion, stated correctly.
        #
        # A job is NOT just its steps. Measured against real data, it decomposes as:
        #
        #   job.started_at ──[provisioning]── step1..stepN ──[cleanup]── job.completed_at
        #
        # Provisioning is runner allocation — real time, billed and felt, but not step
        # time and not optimizable by editing steps. Comparing step sums to *job* span
        # therefore measures provisioning overhead, not ingest fidelity.
        #
        # Fidelity is whether steps tile their own span. That is what the simulator
        # replays, and it is the number that must hold.
        fidelity = conn.execute(
            """
            SELECT count(*) AS n,
                   avg(err) AS mean_err,
                   count(*) FILTER (WHERE err > 0.02) AS over_2pct
            FROM (
              SELECT abs(
                       sum(extract(epoch FROM (s.completed_at - s.started_at)))
                       - extract(epoch FROM (max(s.completed_at) - min(s.started_at)))
                     ) / nullif(
                       extract(epoch FROM (max(s.completed_at) - min(s.started_at))), 0
                     ) AS err
              FROM job j JOIN step s ON s.job_id = j.id
              WHERE j.repo_id = %s
                AND j.started_at IS NOT NULL AND j.completed_at IS NOT NULL
                AND s.started_at IS NOT NULL AND s.completed_at IS NOT NULL
              GROUP BY j.id
              HAVING extract(epoch FROM (max(s.completed_at) - min(s.started_at))) > 5
            ) t WHERE err IS NOT NULL
            """,
            (repo_id,),
        ).fetchone()

        if fidelity and fidelity["n"]:
            pct = fidelity["over_2pct"] / fidelity["n"] * 100
            ok = pct < 5
            console.print(
                f"\n[bold]step-timing fidelity[/bold] ({fidelity['n']:,} jobs ≥5s): "
                f"mean error [{'green' if ok else 'red'}]{fidelity['mean_err'] * 100:.2f}%"
                f"[/{'green' if ok else 'red'}], "
                f"{fidelity['over_2pct']} ({pct:.1f}%) exceed 2%  "
                f"{'[green]✓ ship criterion met[/green]' if ok else '[red]✗ FAILING[/red]'}"
            )

        # Per-job provisioning overhead. This is a fixed tax on every job, which means
        # adding a parallel job is never free -- and the universal CI advice
        # ("parallelize more") has a floor we can actually quantify. No competing tool
        # separates this from execution time.
        prov = conn.execute(
            """
            SELECT count(*) AS n,
                   avg(lead) AS mean_lead,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY lead) AS p50_lead,
                   percentile_cont(0.9) WITHIN GROUP (ORDER BY lead) AS p90_lead,
                   avg(lead / nullif(job_secs, 0)) AS frac
            FROM (
              SELECT extract(epoch FROM (min(s.started_at) - j.started_at)) AS lead,
                     extract(epoch FROM (j.completed_at - j.started_at)) AS job_secs
              FROM job j JOIN step s ON s.job_id = j.id
              WHERE j.repo_id = %s
                AND j.started_at IS NOT NULL AND j.completed_at IS NOT NULL
                AND s.started_at IS NOT NULL
              GROUP BY j.id, j.started_at, j.completed_at
              HAVING extract(epoch FROM (j.completed_at - j.started_at)) > 5
            ) t
            -- negative lead == clock skew between the runner and GitHub; drop, don't model
            WHERE lead >= 0
            """,
            (repo_id,),
        ).fetchone()

        if prov and prov["n"]:
            # psycopg returns numeric aggregates as Decimal; normalize before arithmetic.
            mean_lead = float(prov["mean_lead"])
            p50_lead, p90_lead = float(prov["p50_lead"]), float(prov["p90_lead"])
            frac = float(prov["frac"])
            jobs_per_run = counts["jobs"] / counts["runs"] if counts["runs"] else 0
            per_run = mean_lead * jobs_per_run
            console.print(
                f"[bold]runner provisioning[/bold]: "
                f"p50 {p50_lead:.0f}s · p90 {p90_lead:.0f}s · "
                f"[cyan]{frac * 100:.1f}%[/cyan] of job wall-clock\n"
                f"  [dim]{jobs_per_run:.1f} jobs/run ⇒ ~{per_run / 60:.1f} min/run of "
                f"fixed overhead. Each added parallel job costs "
                f"~{mean_lead:.0f}s before it runs anything.[/dim]"
            )


@app.command()
def logs(
    repo: str = typer.Argument(..., help="owner/name"),
    limit: int = typer.Option(200, help="Max jobs to queue for log fetch."),
    failures_only: bool = typer.Option(
        False, "--failures-only", help="Only queue jobs that failed."
    ),
) -> None:
    """Queue job logs for fetch-and-store. Run `cadence worker run --until-empty` after
    -- this only enqueues; a worker does the downloading, since log fetch is the
    single biggest consumer of rate-limit budget and should never happen silently."""
    try:
        owner, name = repo.split("/", 1)
    except ValueError:
        console.print("[red]repo must be owner/name[/red]")
        raise typer.Exit(1) from None

    with connect() as conn:
        row = conn.execute(
            "SELECT id FROM repo WHERE owner = %s AND name = %s", (owner, name)
        ).fetchone()
        if not row:
            console.print(f"[yellow]{repo} not ingested yet[/yellow]")
            raise typer.Exit(1)
        repo_id = row["id"]

        cond = "AND j.conclusion = 'failure'" if failures_only else ""
        rows = conn.execute(
            f"""
            SELECT j.id FROM job j
            LEFT JOIN log_chunk lc ON lc.job_id = j.id
            WHERE j.repo_id = %s AND lc.job_id IS NULL {cond}
            ORDER BY j.completed_at DESC NULLS LAST
            LIMIT %s
            """,
            (repo_id, limit),
        ).fetchall()

        for r in rows:
            enqueue(conn, "fetch_log", {"repo_id": repo_id, "job_id": r["id"]})
        conn.commit()

    console.print(f"[green]queued[/green] {len(rows)} log fetches for {repo}")


@corpus_app.command("seed")
def corpus_seed(
    limit: int = typer.Option(40, help="Runs to pull per repo on the first poll."),
) -> None:
    """Queue a poll_repo job for every repo in the no-install corpus (docs/HELDOUT.md
    repos are never in this list)."""
    with connect() as conn:
        for owner, name in CORPUS:
            enqueue(conn, "poll_repo", {"owner": owner, "name": name, "limit": limit})
        conn.commit()
    console.print(f"[green]queued[/green] {len(CORPUS)} repos")


@queue_app.command("status")
def queue_status() -> None:
    """What the ingest queue is holding, by kind and status."""
    with connect() as conn:
        rows = conn.execute(
            "SELECT kind, status, count(*) AS n FROM ingest_job"
            " GROUP BY kind, status ORDER BY kind, status"
        ).fetchall()
    table = Table(title="ingest queue")
    table.add_column("kind", style="cyan")
    table.add_column("status")
    table.add_column("n", justify="right")
    for r in rows:
        table.add_row(r["kind"], r["status"], f"{r['n']:,}")
    console.print(table)


@worker_app.command("run")
def worker_run(
    concurrency: int = typer.Option(4, help="Concurrent claim-loops."),
    until_empty: bool = typer.Option(
        False, "--until-empty", help="Drain the current backlog, then exit."
    ),
    max_idle: int = typer.Option(
        0, help="Exit after N idle polls found nothing claimable. 0 = run forever."
    ),
) -> None:
    """Drain the ingest queue. Without a flag, runs forever -- this is the process a
    real deployment keeps alive so corpus repos keep re-polling every 30 minutes."""
    token = _require_token()

    async def _run() -> None:
        provider = GitHubProvider(token)
        log_store = LocalLogStore(settings.log_store)
        try:
            await run_worker(
                provider,
                log_store,
                concurrency=concurrency,
                until_empty=until_empty,
                max_idle_iterations=max_idle or None,
            )
        finally:
            await provider.aclose()

    asyncio.run(_run())


@commits_app.command("backfill")
def commits_backfill(
    repo: str = typer.Argument(..., help="owner/name"),
    window: int = typer.Option(90, help="Days of run history to cover."),
    limit: int = typer.Option(300, help="Max commits to fetch this pass."),
) -> None:
    """Populate the commit store: one request per commit, newest first.

    A separate verb rather than part of `audit`, because it costs one API request per
    distinct commit and a caller has to choose to spend that. Resumable: a second pass
    fetches only what the first did not reach.

    The same responses fill `run.tree_sha`, NULL on every row since migration 001 despite
    carrying an index built for it.
    """
    token = _require_token()
    try:
        owner, name = repo.split("/", 1)
    except ValueError:
        console.print("[red]repo must be owner/name[/red]")
        raise typer.Exit(1) from None

    async def _run() -> None:
        provider = GitHubProvider(token=token)
        try:
            gh_repo = await provider.get_repo(owner, name)
            with connect() as conn:
                todo = unfetched_shas(conn, gh_repo.id, window_days=window, limit=limit)
                fetched, seen = commit_coverage(conn, gh_repo.id, window_days=window)

            if not todo:
                console.print(
                    f"[green]{repo}: nothing to fetch[/green] "
                    f"[dim]({fetched}/{seen} commits already stored)[/dim]"
                )
                return

            records = []
            with console.status(f"fetching {len(todo)} commits for {repo}…"):
                for sha in todo:
                    rec = await provider.fetch_commit(gh_repo, sha)
                    if rec is not None:
                        records.append(rec)

            with connect() as conn:
                stored = store_commits(conn, gh_repo.id, records)
                trees = backfill_tree_shas(conn, gh_repo.id)
                fetched, seen = commit_coverage(conn, gh_repo.id, window_days=window)

            missed = len(todo) - len(records)
            truncated = sum(1 for r in records if r.truncated)
            console.print(
                f"[green]{repo}[/green]: stored {stored} commits"
                + (f", {missed} unavailable" if missed else "")
                + (
                    f", [yellow]{truncated} truncated at 300 files[/yellow]"
                    if truncated
                    else ""
                )
                + f"; filled {trees} tree shas"
            )
            console.print(f"[dim]commit coverage: {fetched}/{seen} in {window}d[/dim]")
        finally:
            await provider.aclose()

    asyncio.run(_run())


async def _fetch_ignore_file(provider, repo) -> str | None:
    """Best-effort read of `.cadenceignore`. One request; absence is normal."""
    try:
        return await provider.fetch_text_file(repo, IGNORE_FILE)
    except Exception:  # never fail an audit because a convenience file could not be read
        return None


suppress_app = typer.Typer(no_args_is_help=True, help="Silence a finding, with a reason.")
app.add_typer(suppress_app, name="suppress")


@suppress_app.command("add")
def suppress_add(
    finding_id: str = typer.Argument(..., help="Finding id (uuid)."),
    reason: str = typer.Option(
        ..., "--reason", "-r",
        help="Why. Required -- a suppression without one becomes a permanent mystery.",
    ),
    scope: str = typer.Option(
        "finding", "--scope",
        help="finding | rule_path | rule_repo. There is deliberately no global scope.",
    ),
) -> None:
    """Suppress one finding by id."""
    if scope not in ("finding", "rule_path", "rule_repo"):
        console.print("[red]scope must be finding, rule_path or rule_repo[/red]")
        raise typer.Exit(1)
    with connect() as conn:
        try:
            ok = suppress_one(conn, finding_id, reason=reason, scope=scope)  # type: ignore[arg-type]
        except SuppressionError as exc:
            console.print(f"[red]{exc}[/red]")
            raise typer.Exit(1) from None
    if not ok:
        console.print(f"[yellow]no finding {finding_id}[/yellow]")
        raise typer.Exit(1)
    console.print(f"[green]suppressed[/green] {finding_id} ({scope}) — {reason}")


@suppress_app.command("remove")
def suppress_remove(
    finding_id: str = typer.Argument(..., help="Finding id (uuid)."),
) -> None:
    """Un-suppress a finding. It returns to `new` and argues for itself again."""
    with connect() as conn:
        ok = unsuppress_one(conn, finding_id)
    if not ok:
        console.print(f"[yellow]{finding_id} is not suppressed[/yellow]")
        raise typer.Exit(1)
    console.print(f"[green]un-suppressed[/green] {finding_id}")


@suppress_app.command("list")
def suppress_list(repo: str = typer.Argument(..., help="owner/name")) -> None:
    """What is silenced in this repo, and why."""
    try:
        owner, name = repo.split("/", 1)
    except ValueError:
        console.print("[red]repo must be owner/name[/red]")
        raise typer.Exit(1) from None
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM repo WHERE owner = %s AND name = %s", (owner, name)
            )
            row = cur.fetchone()
        if row is None:
            console.print(f"[yellow]{repo} not ingested[/yellow]")
            raise typer.Exit(1)
        rows = list_suppressed(conn, row["id"])

    if not rows:
        console.print(f"[dim]nothing suppressed in {repo}[/dim]")
        return
    table = Table(title=f"suppressed in {repo}", box=None)
    for col in ("finding", "kind", "scope", "source", "reason"):
        table.add_column(col)
    for r in rows:
        table.add_row(
            str(r["id"])[:8], r["kind"], r["suppress_scope"] or "",
            r["suppress_source"] or "", r["suppressed_reason"] or "",
        )
    console.print(table)


@app.command()
def audit(
    repo: str = typer.Argument(..., help="owner/name"),
    window: int = typer.Option(90, help="Days of history to analyse."),
    limit: int = typer.Option(500, help="Max runs to analyse."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report without writing findings."),
    paths: bool = typer.Option(
        False, "--paths",
        help="Fetch changed files per commit to enable the path-trigger rule "
             "(1 API request per commit).",
    ),
    html_out: str = typer.Option(
        None, "--html", help="Write the shareable HTML report here (the cold-pitch artifact)."
    ),
    json_out: str = typer.Option(None, "--json", help="Write machine-readable results here."),
    as_of: str = typer.Option(
        None, "--as-of",
        help="Backtest: audit history as it stood at this UTC date (YYYY-MM-DD, meaning its "
             "start) or ISO instant, with the workflow files of the default branch's last "
             "commit before it. Writes nothing to the database.",
    ),
) -> None:
    """Audit a repo's CI for recoverable waste. Read-only against GitHub."""
    token = _require_token()
    try:
        owner, name = repo.split("/", 1)
    except ValueError:
        console.print("[red]repo must be owner/name[/red]")
        raise typer.Exit(1) from None

    when = _parse_instant(as_of) if as_of else None

    async def _run() -> None:
        provider2 = GitHubProvider(token)
        try:
            gh_repo = await provider2.get_repo(owner, name)
            ref = None
            if when is not None:
                ref = await provider2.commit_before(gh_repo, when)
                if ref is None:
                    console.print(f"[red]{repo}: no commit on the default branch before "
                                  f"{when:%Y-%m-%d %H:%M} UTC[/red]")
                    raise typer.Exit(1)
                console.print(f"[dim]as of {when:%Y-%m-%d %H:%M} UTC · workflow files at "
                              f"{ref[:12]}[/dim]")
            with console.status(f"reading {repo} workflows…"):
                workflow_files = await provider2.fetch_workflow_files(gh_repo, ref=ref)
            await _audit_body(provider2, gh_repo, repo, workflow_files, ref)
        finally:
            await provider2.aclose()

    async def _audit_body(provider2, gh_repo, repo, workflow_files, ref) -> None:

        if not workflow_files:
            console.print(f"[yellow]{repo}: no workflow files found[/yellow]")
            raise typer.Exit(1)

        with connect() as conn:
            # Persist the exact YAML this audit is about to analyse. Free -- these bytes
            # are already in memory -- and it is what makes the analysis reproducible
            # later, and what turns repeated audits into a config history. Never for a
            # backtest: the snapshot is stamped now, so storing August's YAML would make
            # it the "latest" config every offline re-analysis reads.
            changed = 0
            if when is None:
                _, changed = store_snapshot(conn, gh_repo.id, workflow_files)
                conn.commit()
            if changed:
                console.print(
                    f"[dim]config changed since last audit: {changed} "
                    f"workflow file{'s' if changed != 1 else ''}[/dim]"
                )

            ctx = build_context(
                conn, gh_repo.id, workflow_files, window_days=window, limit_runs=limit,
                as_of=when,
                root_package_json=await fetch_root_package_json(
                    provider2, gh_repo, workflow_files, ref=ref
                ),
                actions=await fetch_action_index(provider2, gh_repo, workflow_files,
                                                 ref=ref),
            )
            if not ctx.runs:
                console.print(
                    f"[yellow]{repo}: no ingested runs in the {window} days before "
                    f"{'now' if when is None else f'{when:%Y-%m-%d}'}. Run "
                    f"[cyan]cadence {'ingest' if when is None else 'backfill'} {repo}"
                    f"[/cyan] first.[/yellow]"
                )
                raise typer.Exit(1)

            if when is not None:
                with_steps = runs_with_steps(conn, [r.run_id for r in ctx.runs])
                # Ten percent, not any: a run or two always lacks steps (no job ran past
                # setup), and a warning on 495 of 496 trains people to ignore it.
                if with_steps < 0.9 * len(ctx.runs):
                    console.print(
                        f"[yellow]step timings for {with_steps} of {len(ctx.runs)} runs. "
                        f"GitHub drops them after about 120 days, so step-based rules "
                        f"(long tail, caching, first failing step) see only those runs; "
                        f"silence from them is not a clean result.[/yellow]"
                    )

            summary = summarize_pipeline(ctx)
            if paths:
                n = await enrich_changed_paths(provider2, gh_repo, ctx)
                console.print(f"[dim]changed-path data for {n} runs[/dim]")
            writes = not dry_run and when is None
            result = run_audit(conn, ctx, commit_sha="HEAD", persist=writes)

            # Suppressions the repository itself declares. Applied after persistence so
            # the ledger stays complete -- a silenced finding is recorded and explained,
            # never withheld, or "what is silenced here and why" becomes unanswerable.
            if writes:
                ignore_text = await _fetch_ignore_file(provider2, gh_repo)
                try:
                    rules = collect(workflow_files, ignore_text)
                except SuppressionError as exc:
                    console.print(f"[red]{exc}[/red]")
                    raise typer.Exit(1) from None
                if rules:
                    n = suppress_apply(conn, gh_repo.id, rules, commit_sha="HEAD")
                    console.print(
                        f"[dim]{len(rules)} suppression rule"
                        f"{'s' if len(rules) != 1 else ''} declared in the repo"
                        f"{f'; {n} finding(s) silenced' if n else ''}[/dim]"
                    )

        _render_audit(repo, ctx, summary, result, dry_run=dry_run, as_of=when)

        if html_out or json_out:
            model = build_model(ctx, summary, result["drafts"])
            if html_out:
                write_html_report(model, html_out)
                console.print(f"[green]report[/green] → {html_out}")
            if json_out:
                Path(json_out).write_text(report_json(model), encoding="utf-8")
                console.print(f"[green]json[/green] → {json_out}")

    asyncio.run(_run())


def _fmt(seconds: float | None) -> str:
    if not seconds:
        return "—"
    return f"{int(seconds // 60)}:{int(seconds % 60):02d}"


def _render_audit(repo, ctx, summary, result, *, dry_run: bool,
                  as_of: datetime | None = None) -> None:
    drafts = result["drafts"]

    # A detector that raised produced no findings, which is indistinguishable from a
    # detector that found nothing. Say which it was.
    for detector_id, error in result.get("failed", []):
        console.print(f"[red]detector failed[/red] {detector_id}: {error}")

    if summary:
        wall = summary["wall_seconds"]
        floor = summary["floor_seconds"]
        cp = summary["critical_path_seconds"]
        console.print(
            f"\n[bold]{repo}[/bold]  ·  {summary['workflow']}  ·  {summary['runs']} runs · "
            f"{summary['jobs']} jobs/run · {'private' if ctx.is_private else 'public'}"
        )
        coverage = summary.get("coverage", 0.0)
        well_mapped = coverage >= 0.8

        line = f"  median wall clock [bold]{_fmt(wall)}[/bold]"
        # Only present the critical path against wall clock when most jobs actually
        # mapped. Otherwise the gap between them is unmeasured work, not recoverable
        # time, and showing it would invent a saving that does not exist.
        if cp and well_mapped:
            line += f" · critical path {_fmt(cp)} · floor (slowest job) {_fmt(floor)}"
        console.print(line)

        if well_mapped and summary["critical_path"]:
            console.print(f"  [dim]critical path: {' → '.join(summary['critical_path'])}[/dim]")
        elif not well_mapped:
            console.print(
                f"  [yellow]partial analysis[/yellow]: only {coverage:.0%} of jobs map to "
                f"this workflow's config [dim](reusable workflows rename their jobs) — "
                f"critical path withheld[/dim]"
            )
        if summary["queue_bound"]:
            # The opposite of every other tool's advice, and only sayable because queue
            # and execution are measured separately.
            console.print(
                "  [yellow]queue-bound[/yellow]: runners wait longer than jobs run — "
                "[dim]more parallelism would make this slower, not faster[/dim]"
            )

    if not drafts:
        console.print("\n[green]No recoverable waste found.[/green] Pipeline is tight.\n")
        if not dry_run and result["resolved"]:
            console.print(f"[green]resolved[/green] {result['resolved']} finding(s)\n")
        return

    table = Table(title=f"\n{len(drafts)} findings · ranked by time recovered")
    table.add_column("finding", style="cyan", no_wrap=False)
    table.add_column("saving", justify="right")
    table.add_column("basis")
    table.add_column("conf", justify="right")

    total_replay = 0.0
    for d in drafts:
        s = d.savings
        if s is None:
            # savings=None means the detector deliberately claimed no wall-clock
            # saving -- long_tail_step, job_billing_rounding and first_failing_step all
            # do. It does NOT mean "config bug", which is what this used to say.
            saving, basis = "—", "no time claimed"
        else:
            saving = s.render().split(" (")[0]
            basis = "replay" if s.basis.is_replay else "projection"
            if s.basis.is_replay:
                total_replay += s.seconds_per_run
        table.add_row(d.title, saving, basis, f"{d.confidence:.0%}")
    console.print(table)

    if total_replay > 0:
        # Only replay figures are summed. Adding a projection into this total is the one
        # arithmetic mistake that would undermine every number the product prints.
        console.print(
            f"[bold]Measured (replay) total:[/bold] {_fmt(total_replay)}/run · "
            f"{render_saving(ctx.cost, total_replay)}"
        )
        console.print("[dim]Projection-based findings are excluded from this total.[/dim]")

    if as_of is not None:
        console.print(f"\n[dim]--as-of {as_of:%Y-%m-%d %H:%M} UTC: nothing written[/dim]")
    elif dry_run:
        console.print("\n[dim]--dry-run: nothing written[/dim]")
    elif result["persisted"]:
        p = result["persisted"]
        console.print(
            f"\n[green]persisted[/green] {p['new']} new · {p['updated']} updated · "
            f"{p['regressed']} regressed · {result['resolved']} resolved"
        )


@app.command()
def calibration(
    repo: str = typer.Option(None, help="Limit to one repo (owner/name)."),
) -> None:
    """Predicted vs realized savings, reported separately per basis.

    The public trust artifact from PRODUCT.md section 9. Replay and projection are never
    combined -- replay should be near-exact, and projection is where the error lives.
    """
    from cadence.calibration import collect, report

    repo_id = None
    with connect() as conn:
        if repo:
            try:
                owner, name = repo.split("/", 1)
            except ValueError:
                console.print("[red]repo must be owner/name[/red]")
                raise typer.Exit(1) from None
            row = conn.execute(
                "SELECT id FROM repo WHERE owner=%s AND name=%s", (owner, name)
            ).fetchone()
            if not row:
                console.print(f"[yellow]{repo} not ingested[/yellow]")
                raise typer.Exit(1)
            repo_id = row["id"]
        observations = collect(conn, repo_id=repo_id)

    if not observations:
        console.print("[yellow]no findings with a savings estimate yet[/yellow]")
        return

    rep = report(observations)
    table = Table(title="savings calibration (±25% band)")
    table.add_column("basis", style="cyan")
    table.add_column("measured", justify="right")
    table.add_column("pending", justify="right")
    table.add_column("within band", justify="right")
    table.add_column("over", justify="right")
    table.add_column("under", justify="right")
    table.add_column("median error", justify="right")

    for basis in sorted(rep):
        r = rep[basis]
        cal = r.calibration
        # None, not 0% -- "not yet checked" is a different claim from "checked and wrong".
        cal_s = f"{cal:.0%}" if cal is not None else "—"
        err_s = f"{r.median_signed_error:+.0%}" if r.median_signed_error is not None else "—"
        table.add_row(basis, str(r.measured), str(r.pending), cal_s,
                      str(r.overestimated), str(r.underestimated), err_s)
    console.print(table)

    total_pending = sum(r.pending for r in rep.values())
    if total_pending and not any(r.measured for r in rep.values()):
        console.print(
            f"[dim]{total_pending} findings awaiting a realized measurement. "
            f"Calibration needs applied fixes — Phase 2 writes them back after a "
            f"30-day post-merge window.[/dim]"
        )


@webhook_app.command("serve")
def webhook_serve(
    host: str = typer.Option("127.0.0.1"),
    port: int = typer.Option(8787),
) -> None:
    """Run the webhook receiver. Dev/local only -- a real deployment sits this behind
    a reverse proxy with TLS, since GitHub requires HTTPS for webhook delivery."""
    import uvicorn

    from cadence.webhook import app as webhook_asgi_app

    uvicorn.run(webhook_asgi_app, host=host, port=port)


if __name__ == "__main__":
    app()
