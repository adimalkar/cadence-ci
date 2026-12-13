"""Audit orchestration: assemble context from stored history, run detectors, persist.

The join that makes this work is config ↔ observed timings, and it hinges on `name_base`
— the verbatim-vs-stripped job name split added by the Phase 0 audit. A workflow's job
*key* is not its runtime *name*, and matrix legs append a suffix at runtime, so matching
raw names would silently miss every matrix job.
"""

from __future__ import annotations

import structlog

from cadence.actions import ActionIndex, resolve_actions
from cadence.commitstore import load_changed_paths
from cadence.config import settings
from cadence.cost import CostContext, load_rate_card
from cadence.dag import aggregate_spans, critical_path, theoretical_floor
from cadence.detectors.billing import JobBillingRoundingDetector
from cadence.detectors.cache import (
    KNOWN_ACTIONS,
    DependencyCacheDetector,
    install_step,
    needs_root_package_json,
)
from cadence.detectors.cancellation import NoRunCancellationDetector
from cadence.detectors.context import (
    AuditContext,
    JobFailure,
    RootPackageJson,
    RunObservation,
    StepSeries,
    UnstartedFailure,
)
from cadence.detectors.failure import FirstFailingStepDetector
from cadence.detectors.longtail import LongTailStepDetector
from cadence.detectors.matrix import NonDiscriminatingMatrixLegDetector
from cadence.detectors.serialization import FalseNeedsEdgeDetector
from cadence.detectors.triggers import IrrelevantPathTriggerDetector
from cadence.detectors.unstarted import JobsNotStartedDetector, refusal_groups
from cadence.findings import persist_findings, resolve_missing
from cadence.workflow import Workflow, parse_workflow

log = structlog.get_logger(__name__)

DETECTORS = [
    NoRunCancellationDetector(),
    FalseNeedsEdgeDetector(),
    DependencyCacheDetector(),
    NonDiscriminatingMatrixLegDetector(),
    IrrelevantPathTriggerDetector(),
    LongTailStepDetector(),
    JobBillingRoundingDetector(),
    FirstFailingStepDetector(),
    JobsNotStartedDetector(),
]


def build_context(
    conn,
    repo_id: int,
    workflow_files: dict[str, str],
    *,
    window_days: int = 90,
    # 500, not 200. Measured 2026-09-06: the corpus holds a median of 545 runs per repo
    # inside the same 90-day window, so a 200-run cap discarded ~63% of history we already
    # held locally, at no saving -- the query reads Postgres, not the API.
    #
    # It starved the detectors. Their guards assume real history (MIN_RUNS = 20 per stream,
    # matrix wants 150), while 200 runs *across all workflows* leaves most streams below
    # threshold. PHASE_1_WASTE_AUDIT tells detectors to "never recommend removal below ~200
    # runs" for one stream; the context was handing them 200 for the whole repo.
    #
    # Criterion 2's median findings by limit: 200 -> 2.0, 300 -> 3.0, 400 -> 3.0,
    # 600 -> 3.0, 1000 -> 3.0. A plateau from 300 up, not a cliff, so this is statistical
    # power rather than a threshold picked to pass. 500 covers the median repo's full
    # window without paying for the long tail.
    limit_runs: int = 500,
    root_package_json: RootPackageJson | None = None,
    actions: ActionIndex | None = None,
) -> AuditContext:
    from psycopg.rows import dict_row

    # Parsed first: resolving step timings to config jobs needs them.
    workflows = [parse_workflow(path, content) for path, content in workflow_files.items()]

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "SELECT owner, name, is_private FROM repo WHERE id = %s", (repo_id,)
        )
        repo = cur.fetchone()
        if repo is None:
            raise ValueError(f"repo {repo_id} not ingested")

        cur.execute(
            """
            SELECT id, head_branch, conclusion, workflow_path, head_sha,
                   extract(epoch FROM created_at) AS created_epoch
            FROM run
            WHERE repo_id = %s AND created_at > now() - make_interval(days => %s)
            ORDER BY created_at DESC
            LIMIT %s
            """,
            (repo_id, window_days, limit_runs),
        )
        run_rows = cur.fetchall()
        run_ids = [r["id"] for r in run_rows]

        jobs_by_run: dict[int, list[dict]] = {}
        if run_ids:
            cur.execute(
                """
                SELECT j.run_id, j.name, j.name_base,
                       extract(epoch FROM j.created_at) AS created_epoch,
                       extract(epoch FROM j.started_at) AS started_epoch,
                       extract(epoch FROM j.completed_at) AS completed_epoch
                FROM job j JOIN run r ON r.id = j.run_id
                WHERE j.run_id = ANY(%s)
                  AND j.started_at IS NOT NULL AND j.completed_at IS NOT NULL
                  -- Latest attempt only. Phase 0 deliberately ingests earlier attempts
                  -- because a re-run's failing jobs are Phase 3's gold labels, but a run
                  -- observation must describe ONE execution. Mixing attempts makes a
                  -- re-run days later share a row with its original: sveltejs/kit run
                  -- 33123664062 spans 2026-08-27 to 2026-08-31 -- 3.76 days for a run
                  -- that executed twice for about ten minutes each.
                  AND j.attempt = r.run_attempt
                """,
                (run_ids,),
            )
            for row in cur.fetchall():
                jobs_by_run.setdefault(row["run_id"], []).append(row)

        # Step duration history, keyed by (job name_base, step name), for cache analysis.
        step_series: dict[tuple[str, str], StepSeries] = {}
        step_series_resolved: dict[tuple[str, str, str], StepSeries] = {}
        if run_ids:
            cur.execute(
                """
                SELECT j.name_base, j.name AS job_name, r.workflow_path,
                       s.name AS step_name, j.run_id,
                       extract(epoch FROM (s.completed_at - s.started_at)) AS dur
                FROM step s JOIN job j ON j.id = s.job_id JOIN run r ON r.id = j.run_id
                WHERE j.run_id = ANY(%s)
                  AND s.started_at IS NOT NULL AND s.completed_at IS NOT NULL
                  AND s.conclusion = 'success'
                  -- Latest attempt only, matching the other job queries here: a re-run
                  -- must not count earlier attempts' steps as extra runs or skew step
                  -- duration statistics.
                  AND j.attempt = r.run_attempt
                """,
                (run_ids,),
            )
            step_series, step_series_resolved = index_step_rows(cur.fetchall(), workflows)

        # Where each failed job first went wrong. DISTINCT ON picks the lowest step
        # number with a failing conclusion, which is the cause -- later failing steps in
        # the same job are consequences or `if: always()` cleanup.
        failures: list[JobFailure] = []
        if run_ids:
            cur.execute(
                """
                SELECT DISTINCT ON (s.job_id)
                       j.run_id, j.name AS job_name, s.name AS step_name, s.number,
                       extract(epoch FROM (j.completed_at - j.started_at)) AS job_s
                FROM step s
                JOIN job j ON j.id = s.job_id
                JOIN run r ON r.id = j.run_id
                WHERE j.run_id = ANY(%s)
                  AND j.conclusion = 'failure'
                  AND s.conclusion IN ('failure', 'timed_out')
                  -- Same attempt rule as every other job query here: a re-run must not
                  -- contribute its predecessor's failures as if they were fresh.
                  AND j.attempt = r.run_attempt
                ORDER BY s.job_id, s.number
                """,
                (run_ids,),
            )
            for row in cur.fetchall():
                failures.append(
                    JobFailure(
                        run_id=row["run_id"],
                        job_name=row["job_name"],
                        step_name=row["step_name"],
                        step_number=row["number"],
                        job_seconds=float(row["job_s"] or 0.0),
                    )
                )

        # Failed job attempts that never ran a step: refused rather than broken. Every
        # attempt, since a refusal is usually retried and the retry refused again.
        unstarted: list[UnstartedFailure] = []
        if run_ids:
            cur.execute(
                """
                SELECT j.id, j.run_id, j.attempt, r.workflow_path, j.name, j.runner_labels,
                       extract(epoch FROM j.created_at) AS created_epoch
                FROM job j JOIN run r ON r.id = j.run_id
                WHERE j.run_id = ANY(%s) AND j.conclusion = 'failure'
                  AND NOT EXISTS (SELECT 1 FROM step s
                                  WHERE s.job_id = j.id AND s.started_at IS NOT NULL)
                  -- A reusable-workflow caller has no steps and no labels of its own, and
                  -- fails whenever its callee does: it ran, through someone else.
                  AND j.runner_labels <> '{}'
                  -- Refused jobs end in seconds (observed 3-20 s); one that ran for
                  -- minutes and recorded no steps lost them some other way.
                  AND j.completed_at - j.started_at <= interval '2 minutes'
                  -- GitHub drops step timings after ~120 days (CAVEATS 85), so "no steps"
                  -- is only evidence where jobs from the same day still have them.
                  AND EXISTS (SELECT 1 FROM job k JOIN step ks ON ks.job_id = k.id
                              WHERE k.repo_id = j.repo_id
                                AND k.created_at BETWEEN j.created_at - interval '1 day'
                                                     AND j.created_at + interval '1 day')
                """,
                (run_ids,),
            )
            unstarted = [
                UnstartedFailure(
                    job_id=row["id"], run_id=row["run_id"], attempt=row["attempt"],
                    workflow_path=row["workflow_path"], job_name=row["name"],
                    runner_labels=tuple(row["runner_labels"] or ()),
                    created_epoch=float(row["created_epoch"]),
                )
                for row in cur.fetchall()
            ]

        # Per-leg outcomes and durations for the matrix rule. Keyed on the verbatim
        # name, since that is exactly what distinguishes one leg from another.
        leg_outcomes: dict[str, dict[str, list[tuple[int, str | None]]]] = {}
        leg_durations: dict[tuple[str, str], list[float]] = {}
        if run_ids:
            cur.execute(
                """
                SELECT r.workflow_path, j.name, j.run_id, j.conclusion,
                       extract(epoch FROM (j.completed_at - j.started_at)) AS exec_s
                FROM job j JOIN run r ON r.id = j.run_id
                WHERE j.run_id = ANY(%s) AND r.workflow_path IS NOT NULL
                  -- Same reasoning as above: one attempt per leg, or a re-run counts its
                  -- legs twice in matrix and billing analysis.
                  AND j.attempt = r.run_attempt
                """,
                (run_ids,),
            )
            for row in cur.fetchall():
                wf_path, leg = row["workflow_path"], row["name"]
                leg_outcomes.setdefault(wf_path, {}).setdefault(leg, []).append(
                    (row["run_id"], row["conclusion"])
                )
                if row["exec_s"] is not None:
                    leg_durations.setdefault((wf_path, leg), []).append(float(row["exec_s"]))

    runs = _observations(run_rows, jobs_by_run, workflows)

    rate_card = load_rate_card(conn, settings.rate_card_version)
    span_days = max(1.0, float(window_days))
    cost = CostContext(
        is_private=repo["is_private"],
        runs_per_month=(len(run_rows) / span_days) * 30.0,
        rate_card=rate_card,
        dominant_labels=_dominant_labels(conn, repo_id),
    )

    return AuditContext(
        repo_id=repo_id,
        owner=repo["owner"],
        name=repo["name"],
        is_private=repo["is_private"],
        workflows=workflows,
        runs=runs,
        step_series=step_series,
        step_series_resolved=step_series_resolved,
        cost=cost,
        window_days=window_days,
        leg_outcomes=leg_outcomes,
        leg_durations=leg_durations,
        failures=failures,
        # From storage, not the API. Until migration 007 this was populated only by
        # `enrich_changed_paths` behind `--paths`, which is why irrelevant_path_trigger
        # fired on 0 of 51 corpus repos -- evalsweep never called it (CAVEATS 44, 45).
        # Empty is still a legitimate state: it means this repo's commits are unfetched.
        changed_paths=load_changed_paths(conn, repo_id, run_ids),
        root_package_json=root_package_json or RootPackageJson(),
        actions=actions or {},
        unstarted_failures=unstarted,
    )


def index_step_rows(
    rows, workflows: list[Workflow]
) -> tuple[dict[tuple[str, str], StepSeries], dict[tuple[str, str, str], StepSeries]]:
    """Step durations two ways: by recorded display name, and resolved to config.

    Each row needs `name_base`, `job_name`, `workflow_path`, `step_name`, `run_id`, `dur`.
    The resolved index goes through `job_for_runtime_name` inside the row's own workflow,
    so a job is found under its config key and two workflows' `build` jobs stay apart.
    A job that does not resolve is left out of it rather than guessed.
    """
    by_name: dict[tuple[str, str], StepSeries] = {}
    resolved: dict[tuple[str, str, str], StepSeries] = {}
    by_path = {wf.path: wf for wf in workflows if not wf.parse_error}
    job_keys: dict[tuple[str, str | None, str | None], str | None] = {}
    for row in rows:
        key = (row["name_base"], row["step_name"])
        series = by_name.get(key)
        if series is None:
            series = by_name[key] = StepSeries(job_key=row["name_base"], step_name=row["step_name"])
        if row["dur"] is None:
            continue
        series.durations.append(float(row["dur"]))
        series.run_ids.append(row["run_id"])

        job_id = (row["workflow_path"], row["job_name"], row["name_base"])
        if job_id not in job_keys:
            wf = by_path.get(row["workflow_path"])
            job = wf.job_for_runtime_name(row["job_name"], row["name_base"]) if wf else None
            job_keys[job_id] = job.key if job else None
        job_key = job_keys[job_id]
        if job_key is None:
            continue
        rkey = (row["workflow_path"], job_key, row["step_name"])
        rseries = resolved.get(rkey)
        if rseries is None:
            rseries = resolved[rkey] = StepSeries(job_key=job_key, step_name=row["step_name"])
        rseries.durations.append(float(row["dur"]))
        rseries.run_ids.append(row["run_id"])
    return by_name, resolved


def _observations(run_rows, jobs_by_run, workflows: list[Workflow]) -> list[RunObservation]:
    """Map observed jobs onto config job keys, collapsing matrix legs."""
    by_path = {wf.path: wf for wf in workflows if not wf.parse_error}
    out: list[RunObservation] = []
    for row in run_rows:
        job_rows = jobs_by_run.get(row["id"], [])
        if not job_rows:
            continue

        workflow_path = row.get("workflow_path")
        spans: list[tuple[str, float | None, float | None, float | None]] = []
        for jr in job_rows:
            key = _config_key_for(
                jr["name"],
                jr["name_base"],
                workflows,
                workflow_path=workflow_path,
                by_path=by_path,
            )
            if key is None:
                continue
            spans.append(
                (key, jr["created_epoch"], jr["started_epoch"], jr["completed_epoch"])
            )

        starts = [float(j["created_epoch"]) for j in job_rows if j["created_epoch"]]
        # Execution start, separate from queue entry. Needed by any rule that reasons
        # about compute rather than about what the developer waited for.
        exec_starts = [float(j["started_epoch"]) for j in job_rows if j["started_epoch"]]
        ends = [float(j["completed_epoch"]) for j in job_rows if j["completed_epoch"]]
        out.append(
            RunObservation(
                run_id=row["id"],
                head_branch=row["head_branch"],
                started_epoch=min(starts) if starts else None,
                exec_started_epoch=min(exec_starts) if exec_starts else None,
                completed_epoch=max(ends) if ends else None,
                conclusion=row["conclusion"],
                workflow_path=row["workflow_path"],
                head_sha=row["head_sha"],
                jobs_total=len(job_rows),
                jobs_mapped=len(spans),
                timings=aggregate_spans(spans),
            )
        )
    return out


def _config_key_for(
    name: str | None,
    name_base: str | None,
    workflows: list[Workflow],
    *,
    workflow_path: str | None = None,
    by_path: dict[str, Workflow] | None = None,
) -> str | None:
    """Resolve an observed job to a config job key, verbatim name first.

    When `workflow_path` is known, resolution stays inside that workflow (matching
    `index_step_rows`), so a dynamic-name job or shared display name in another workflow
    cannot hijack this run's timings or collapse its DAG.

    Ruff-style names like `cargo test (linux)` are hand-written but indistinguishable
    from a matrix suffix once stripped, so matching on `name_base` alone maps almost
    nothing -- which silently collapses the DAG to a single node and voids critical-path
    analysis.
    """
    if not name and not name_base:
        return None
    if workflow_path is not None:
        wf = (
            by_path.get(workflow_path)
            if by_path is not None
            else next(
                (w for w in workflows if w.path == workflow_path and not w.parse_error),
                None,
            )
        )
        if wf is None:
            return None
        job = wf.job_for_runtime_name(name, name_base)
        return job.key if job is not None else None
    for wf in workflows:
        if wf.parse_error:
            continue
        job = wf.job_for_runtime_name(name, name_base)
        if job is not None:
            return job.key
    return None


def _dominant_labels(conn, repo_id: int) -> list[str]:
    from psycopg.rows import dict_row

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT unnest(runner_labels) AS label, count(*) AS n
            FROM job WHERE repo_id = %s AND runner_labels <> '{}'
            GROUP BY 1 ORDER BY n DESC LIMIT 1
            """,
            (repo_id,),
        )
        row = cur.fetchone()
    return [row["label"]] if row else ["ubuntu-latest"]


async def enrich_changed_paths(provider, repo, ctx: AuditContext, *, max_runs: int = 150) -> int:
    """Populate `ctx.changed_paths` for the path-trigger rule.

    One API request per distinct commit, so it is capped and opt-in. Without this the
    trigger rule has no data and stays silent -- which is correct behaviour, but means the
    rule only ever fires when a caller has paid for the enrichment.
    """
    seen: dict[str, list[str]] = {}
    ordered = [r for r in ctx.runs if r.head_sha][:max_runs]
    for run in ordered:
        sha = run.head_sha
        if sha not in seen:
            try:
                seen[sha] = await provider.fetch_commit_paths(repo, sha)
            except Exception:  # enrichment is best-effort; never fail the audit for it
                seen[sha] = []
        if seen[sha]:
            ctx.changed_paths[run.run_id] = seen[sha]
    return len(ctx.changed_paths)


async def enrich_refusal_reasons(provider, repo, ctx: AuditContext, *, max_lookups: int = 3) -> int:
    """Fetch GitHub's stated reason for the newest refused job in each runner group.

    One request per group, at most `max_lookups`, and best-effort: a failure leaves the
    reason unknown, which the rule reports as unknown rather than guessing.
    """
    looked = 0
    for group in refusal_groups(ctx.unstarted_failures)[:max_lookups]:
        newest = max(group, key=lambda u: (u.created_epoch, u.job_id))
        try:
            notes = await provider.fetch_job_annotations(repo, newest.job_id)
        except Exception:  # never fail an audit over an explanation
            continue
        looked += 1
        ctx.job_annotations[newest.job_id] = [msg for level, msg in notes if level == "failure"]
    return looked


async def fetch_root_package_json(
    provider, repo, workflow_files: dict[str, str]
) -> RootPackageJson:
    """The root `package.json`, fetched only when a setup-node step's caching depends on it.

    One request, and best-effort: a failure leaves it unfetched, which is the conservative
    state, rather than "absent", which would turn every setup-node job into a candidate.
    """
    workflows = [parse_workflow(path, content) for path, content in workflow_files.items()]
    if not needs_root_package_json(workflows):
        return RootPackageJson()
    try:
        text = await provider.fetch_text_file(repo, "package.json")
    except Exception:  # never fail an audit over a file that only refines one rule
        return RootPackageJson()
    return RootPackageJson.from_text(text)


async def fetch_action_index(provider, repo, workflow_files: dict[str, str]) -> ActionIndex:
    """Manifests for the actions that run ahead of a dependency install.

    Only those can decide whether the install is cached, so only those are fetched --
    bounded by `actions.MAX_LOOKUPS`, following composites into what they use. Best-effort:
    whatever is not fetched stays unknown, and the cache rule declines those jobs.
    """
    workflows = [parse_workflow(path, content) for path, content in workflow_files.items()]
    wanted: dict[str, None] = {}
    for wf in workflows:
        if wf.parse_error:
            continue
        for job in wf.jobs.values():
            install = install_step(job)
            if install is None:
                continue
            for step in job.steps:
                if step.index < install.index and step.uses and step.action not in KNOWN_ACTIONS:
                    wanted.setdefault(step.uses, None)
    if not wanted:
        return {}
    return await resolve_actions(provider, repo, list(wanted), known=KNOWN_ACTIONS)


def run_audit(conn, ctx: AuditContext, *, commit_sha: str, persist: bool = True) -> dict:
    drafts = []
    failed: list[tuple[str, str]] = []
    for detector in DETECTORS:
        try:
            found = detector.run(ctx)
            drafts.extend(found)
        except Exception as exc:  # one bad detector must not void the whole audit
            # Reported to the caller, not just logged: a silently disabled rule looks
            # identical to a repo with nothing to find, which is how a broken detector
            # survives a whole corpus sweep unnoticed.
            failed.append((detector.id, str(exc)[:200]))
            log.warning("audit.detector_failed", detector=detector.id, error=str(exc))

    drafts.sort(
        key=lambda d: (d.savings.seconds_per_run if d.savings else 0.0), reverse=True
    )

    result = {"drafts": drafts, "persisted": None, "resolved": 0, "failed": failed}
    if persist:
        if drafts:
            result["persisted"] = persist_findings(
                conn, ctx.repo_id, drafts, commit_sha=commit_sha, cost=ctx.cost
            )
        # Never resolve missing findings after an incomplete run: a crashed detector
        # emits no drafts, so its existing findings would be marked fixed by mistake.
        if not failed:
            result["resolved"] = resolve_missing(
                conn, ctx.repo_id, {d.dedupe_key for d in drafts}, commit_sha=commit_sha
            )
    return result


def summarize_pipeline(ctx: AuditContext) -> dict | None:
    """Wall-clock vs critical path vs floor — the frame every finding is read against.

    Scoped to a **single workflow**, deliberately. A repo's runs span many workflows with
    wildly different shapes (ruff: 37.7 jobs on ci.yaml, 1.0 on typing_conformance), so a
    median across all of them describes no real pipeline. The workflow reported is the one
    that dominates elapsed time — the thing a contributor actually waits on.
    """
    scored = [r for r in ctx.runs if r.timings and r.wall_seconds > 0]
    if not scored:
        return None

    by_workflow: dict[str | None, list] = {}
    for run in scored:
        by_workflow.setdefault(run.workflow_path, []).append(run)

    path = max(by_workflow, key=lambda p: sum(r.wall_seconds for r in by_workflow[p]))
    runs = sorted(by_workflow[path], key=lambda r: r.wall_seconds)
    median = runs[len(runs) // 2]

    wf = next((w for w in ctx.workflows if w.path == path and not w.parse_error), None)
    cp = critical_path(ctx.edges_for(wf), median.timings) if wf and wf.jobs else None

    total_queue = sum(t.queue_seconds for t in median.timings.values())
    total_exec = sum(t.exec_seconds for t in median.timings.values())

    coverage = (
        sum(r.jobs_mapped for r in runs) / sum(r.jobs_total for r in runs)
        if sum(r.jobs_total for r in runs) else 0.0
    )

    return {
        "workflow": path,
        "runs": len(runs),
        "coverage": coverage,
        "wall_seconds": median.wall_seconds,
        "critical_path_seconds": cp.total_seconds if cp else None,
        "critical_path": cp.path if cp else [],
        "floor_seconds": theoretical_floor(median.timings),
        "jobs": len(median.timings),
        "queue_seconds": total_queue,
        # What share of nodes had an observable queue. Below 1.0 the queue figures are
        # computed from a subset, because a re-run's carried-forward jobs report a start
        # before their creation and get clamped (see `aggregate_spans`). Published so a
        # consumer withholds rather than quoting a partial number -- the same discipline
        # the critical path applies below 80% mapping.
        "queue_coverage": (
            sum(1 for t in median.timings.values() if not t.queue_unknown)
            / len(median.timings)
        ) if median.timings else 0.0,
        "exec_seconds": total_exec,
        # More parallelism makes a queue-bound pipeline slower, not faster. Every other
        # tool's advice is "parallelise more"; saying the opposite requires measuring it.
        # More parallelism makes a queue-bound pipeline slower, not faster -- and buying
        # faster runners helps only a pipeline that is waiting for them. Every runner
        # vendor sells speed; none of them will tell you speed is the wrong lever, because
        # they sell it. Saying so requires measuring it, and measuring it requires knowing
        # the queue for most of the pipeline -- hence the coverage gate.
        "queue_bound": (
            total_queue > total_exec
            and all(not t.queue_unknown for t in median.timings.values())
        ),
        # Per-job queue/exec for the report's job waterfall. Queue is kept separate all
        # the way to the markup: a queue-bound job gets the opposite advice from a
        # compute-bound one, and collapsing them into a single bar hides that.
        "job_timings": {
            k: {
                "queue": t.queue_seconds,
                "exec": t.exec_seconds,
                "legs": t.leg_count,
                "start": (cp.node_finish.get(k, 0.0) - t.total_seconds) if cp else 0.0,
            }
            for k, t in median.timings.items()
        },
    }
