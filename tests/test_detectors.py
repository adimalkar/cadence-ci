from __future__ import annotations

import pytest

from cadence.cost import CostContext, Currency, RateCard
from cadence.dag import NodeTiming
from cadence.detectors.base import EvidenceDraft, FindingDraft
from cadence.detectors.cache import DependencyCacheDetector
from cadence.detectors.cancellation import NoRunCancellationDetector
from cadence.detectors.context import AuditContext, RunObservation, StepSeries
from cadence.detectors.serialization import FalseNeedsEdgeDetector, independence_verdict
from cadence.workflow import parse_workflow

RATE_CARD = RateCard(
    version=2026,
    rates={"ubuntu-latest": 0.006, "ubuntu-latest-8-core": 0.024},
    free_on_public={"ubuntu-latest": True, "ubuntu-latest-8-core": False},
)


def make_ctx(workflow_yaml: str, *, runs=None, step_series=None, is_private=False,
             path="ci.yml", step_series_resolved=None) -> AuditContext:
    wf = parse_workflow(path, workflow_yaml)
    return AuditContext(
        repo_id=1, owner="acme", name="widget", is_private=is_private,
        workflows=[wf], runs=runs or [], step_series=step_series or {},
        step_series_resolved=step_series_resolved or {},
        cost=CostContext(is_private=is_private, runs_per_month=200.0, rate_card=RATE_CARD),
        window_days=90,
    )


def run_obs(run_id: int, branch: str, start: float, end: float, timings=None,
            workflow_path: str = "ci.yml", queue_seconds: float = 0.0,
            event: str | None = None) -> RunObservation:
    """`start` is queue entry; execution begins `queue_seconds` later.

    Defaulting the two to the same instant keeps every existing case unchanged while
    letting cancellation tests model a run that waited before it ran — which is the
    distinction that made a four-day queue wait read as four days of wasted compute.
    """
    return RunObservation(
        run_id=run_id, head_branch=branch, started_epoch=start,
        exec_started_epoch=start + queue_seconds, completed_epoch=end,
        conclusion="success", workflow_path=workflow_path, event=event,
        timings=timings or {"build": NodeTiming("build", 0, end - start)},
    )


# ───────────────────────────────────────────────────────── cancellation

NO_CONCURRENCY = """\
name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: make
"""

WITH_CONCURRENCY = """\
name: CI
on: push
concurrency:
  group: ${{ github.ref }}
  cancel-in-progress: true
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: make
"""


class TestCancellationDetector:
    def test_fires_when_runs_were_superseded(self):
        runs = [run_obs(1, "main", 0, 100), run_obs(2, "main", 40, 140)]
        ctx = make_ctx(NO_CONCURRENCY, runs=runs)
        drafts = NoRunCancellationDetector().run(ctx)
        assert len(drafts) == 1
        assert drafts[0].kind == "no_run_cancellation"
        assert drafts[0].savings.basis.is_replay

    def test_silent_when_concurrency_already_correct(self):
        runs = [run_obs(1, "main", 0, 100), run_obs(2, "main", 40, 140)]
        ctx = make_ctx(WITH_CONCURRENCY, runs=runs)
        assert NoRunCancellationDetector().run(ctx) == []

    def test_silent_when_nothing_was_superseded(self):
        runs = [run_obs(1, "main", 0, 50), run_obs(2, "main", 60, 100)]
        ctx = make_ctx(NO_CONCURRENCY, runs=runs)
        assert NoRunCancellationDetector().run(ctx) == []

    def test_carries_all_three_evidence_kinds(self):
        runs = [run_obs(1, "main", 0, 100), run_obs(2, "main", 40, 140)]
        drafts = NoRunCancellationDetector().run(make_ctx(NO_CONCURRENCY, runs=runs))
        kinds = {e.kind for e in drafts[0].evidence}
        assert kinds == {"code_range", "run_history", "counterfactual"}

    def test_waste_is_not_multiplied_across_workflows(self):
        """Regression: the detector once emitted the same repo-wide waste against every
        workflow file, so an 18-workflow repo reported ~18x the real figure and the
        replay total summed to nonsense. `concurrency` is per file, so each workflow may
        only be charged for its own runs."""
        ctx = AuditContext(
            repo_id=1, owner="acme", name="widget", is_private=False,
            workflows=[
                parse_workflow("ci.yml", NO_CONCURRENCY),
                parse_workflow("release.yml", NO_CONCURRENCY),
            ],
            # Only ci.yml ever had overlapping runs; release.yml ran cleanly.
            runs=[
                run_obs(1, "main", 0, 100, workflow_path="ci.yml"),
                run_obs(2, "main", 40, 140, workflow_path="ci.yml"),
                run_obs(3, "main", 500, 560, workflow_path="release.yml"),
            ],
            step_series={},
            cost=CostContext(is_private=False, runs_per_month=100.0, rate_card=RATE_CARD),
            window_days=90,
        )
        drafts = NoRunCancellationDetector().run(ctx)
        assert len(drafts) == 1
        assert "ci.yml" in drafts[0].title
        # 60s wasted over ci.yml's 2 runs -- not spread over all 3, and not doubled.
        assert drafts[0].savings.seconds_per_run == 30.0

    def test_workflow_with_no_runs_is_skipped(self):
        ctx = AuditContext(
            repo_id=1, owner="acme", name="widget", is_private=False,
            workflows=[parse_workflow("unused.yml", NO_CONCURRENCY)],
            runs=[run_obs(1, "main", 0, 100, workflow_path="other.yml"),
                  run_obs(2, "main", 40, 140, workflow_path="other.yml")],
            step_series={},
            cost=CostContext(is_private=False, runs_per_month=100.0, rate_card=RATE_CARD),
            window_days=90,
        )
        assert NoRunCancellationDetector().run(ctx) == []

    def test_billed_multiplier_reflects_concurrent_jobs(self):
        """A superseded run burns every job still executing, not one job's elapsed
        time -- so the dollar figure must scale with the run's job count."""
        timings = {k: NodeTiming(k, 0, 60) for k in ("a", "b", "c", "d")}
        runs = [run_obs(1, "main", 0, 100, timings), run_obs(2, "main", 40, 140, timings)]
        drafts = NoRunCancellationDetector().run(make_ctx(NO_CONCURRENCY, runs=runs))
        assert drafts[0].parallel_jobs == 4.0


# ───────────────────────────────────────────────────────── false needs edge

INDEPENDENT = """\
name: CI
on: push
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: ruff check .
  build:
    needs: [lint]
    runs-on: ubuntu-latest
    steps:
      - run: cargo build
"""


def _edge_runs(n=30, *, workflow_path: str = "ci.yml", start_id: int = 0):
    edges_timings = {"lint": NodeTiming("lint", 0, 30), "build": NodeTiming("build", 0, 200)}
    return [
        run_obs(start_id + i, "main", 0, 230, dict(edges_timings), workflow_path=workflow_path)
        for i in range(n)
    ]


class TestFalseNeedsEdge:
    def test_fires_on_a_genuinely_independent_edge(self):
        ctx = make_ctx(INDEPENDENT, runs=_edge_runs())
        drafts = FalseNeedsEdgeDetector().run(ctx)
        assert len(drafts) == 1
        assert drafts[0].kind == "false_needs_edge"
        assert drafts[0].savings.basis.is_replay

    def test_requires_a_minimum_run_count(self):
        """Below the threshold the replay median is noise from a handful of runs."""
        ctx = make_ctx(INDEPENDENT, runs=_edge_runs(5))
        assert FalseNeedsEdgeDetector().run(ctx) == []

    def test_runs_for_workflow_filters_by_workflow_path_and_timings(self):
        ci_run = run_obs(1, "main", 0, 100, {"build": NodeTiming("build", 0, 100)}, "ci.yml")
        other_run = run_obs(
            2, "main", 0, 100, {"build": NodeTiming("build", 0, 100)}, "release.yml"
        )
        empty_timings = RunObservation(
            run_id=3,
            head_branch="main",
            started_epoch=0.0,
            exec_started_epoch=0.0,
            completed_epoch=10.0,
            conclusion="success",
            workflow_path="ci.yml",
            timings={},
        )
        ctx = make_ctx(INDEPENDENT, runs=[ci_run, other_run, empty_timings])
        assert [r.run_id for r in ctx.runs_for_workflow("ci.yml")] == [1]
        assert [r.run_id for r in ctx.runs_for_workflow("release.yml")] == [2]
        assert ctx.runs_for_workflow("missing.yml") == []

    def test_does_not_borrow_runs_from_other_workflows(self):
        """An under-sampled workflow must not fire by borrowing runs from another workflow
        that happens to share the same job keys."""
        independent_ci = """\
name: CI
on: push
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: ruff check .
  build:
    runs-on: ubuntu-latest
    steps:
      - run: cargo build
"""
        ctx = AuditContext(
            repo_id=1, owner="acme", name="widget", is_private=False,
            workflows=[
                parse_workflow("ci.yml", independent_ci),
                parse_workflow("release.yml", INDEPENDENT),
            ],
            runs=_edge_runs(30, workflow_path="ci.yml", start_id=0)
            + _edge_runs(3, workflow_path="release.yml", start_id=100),
            step_series={},
            cost=CostContext(is_private=False, runs_per_month=200.0, rate_card=RATE_CARD),
            window_days=90,
        )
        assert FalseNeedsEdgeDetector().run(ctx) == []

    def test_unrelated_workflow_runs_do_not_dilute_savings_or_pollute_evidence(self):
        """Runs from other workflows must neither drag the median delta to zero nor appear
        in the finding's run_history evidence."""
        other_wf = """\
name: Docs
on: push
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - run: echo check
  deploy:
    runs-on: ubuntu-latest
    steps:
      - run: echo deploy
"""
        other_timings = {"check": NodeTiming("check", 0, 10), "deploy": NodeTiming("deploy", 0, 20)}
        other_runs = [
            run_obs(1000 + i, "main", 0, 30, dict(other_timings), workflow_path="docs.yml")
            for i in range(60)
        ]
        ci_runs = _edge_runs(25, workflow_path="ci.yml", start_id=2000)
        ctx = AuditContext(
            repo_id=1, owner="acme", name="widget", is_private=False,
            workflows=[
                parse_workflow("ci.yml", INDEPENDENT),
                parse_workflow("docs.yml", other_wf),
            ],
            runs=other_runs + ci_runs,
            step_series={},
            cost=CostContext(is_private=False, runs_per_month=200.0, rate_card=RATE_CARD),
            window_days=90,
        )
        drafts = FalseNeedsEdgeDetector().run(ctx)
        assert len(drafts) == 1
        d = drafts[0]
        assert d.savings is not None
        assert d.savings.n_runs == 25
        assert d.savings.seconds_per_run == 30.0
        history = next(e for e in d.evidence if e.kind == "run_history")
        assert history.run_ids == [2000 + i for i in range(25)]


class TestIndependenceVerdict:
    """The safety property: require positive evidence of independence. Anything
    unreadable must suppress the finding, because a wrong removal breaks a build."""

    @staticmethod
    def _jobs(yaml_text: str):
        wf = parse_workflow("ci.yml", yaml_text)
        return wf.jobs

    def test_output_reference_blocks(self):
        jobs = self._jobs("""\
jobs:
  a:
    outputs:
      v: ${{ steps.x.outputs.v }}
    steps: []
  b:
    needs: [a]
    env:
      VERSION: ${{ needs.a.outputs.v }}
    steps: []
""")
        assert independence_verdict(jobs["b"], jobs["a"], "a").independent is False

    def test_declared_outputs_block_even_without_a_visible_reference(self):
        """The reference may live in a composite action we cannot read."""
        jobs = self._jobs("""\
jobs:
  a:
    outputs:
      v: "1"
    steps: []
  b:
    needs: [a]
    steps: []
""")
        assert independence_verdict(jobs["b"], jobs["a"], "a").independent is False

    def test_artifact_flow_blocks(self):
        jobs = self._jobs("""\
jobs:
  a:
    steps:
      - uses: actions/upload-artifact@v4
  b:
    needs: [a]
    steps:
      - uses: actions/download-artifact@v4
""")
        assert independence_verdict(jobs["b"], jobs["a"], "a").independent is False

    def test_shared_service_container_blocks(self):
        jobs = self._jobs("""\
jobs:
  a:
    services:
      pg:
        image: postgres
    steps: []
  b:
    needs: [a]
    steps: []
""")
        assert independence_verdict(jobs["b"], jobs["a"], "a").independent is False

    def test_deployment_environment_blocks(self):
        jobs = self._jobs("""\
jobs:
  a:
    environment: production
    steps: []
  b:
    needs: [a]
    steps: []
""")
        assert independence_verdict(jobs["b"], jobs["a"], "a").independent is False

    def test_needs_reference_in_an_if_condition_blocks(self):
        jobs = self._jobs("""\
jobs:
  a:
    steps: []
  b:
    needs: [a]
    if: ${{ needs.a.result == 'success' }}
    steps: []
""")
        assert independence_verdict(jobs["b"], jobs["a"], "a").independent is False

    def test_upload_without_download_is_still_independent(self):
        jobs = self._jobs("""\
jobs:
  a:
    steps:
      - uses: actions/upload-artifact@v4
  b:
    needs: [a]
    steps:
      - run: make
""")
        v = independence_verdict(jobs["b"], jobs["a"], "a")
        assert v.independent is True

    def test_cheap_gate_lowers_confidence(self):
        """Removing a fail-fast guard trades safety for speed -- that is a policy call,
        so it must not be presented with the same confidence as a pure win."""
        jobs = self._jobs("""\
jobs:
  lint:
    steps:
      - run: ruff check .
  build:
    needs: [lint]
    steps:
      - run: make
""")
        v = independence_verdict(jobs["build"], jobs["lint"], "lint")
        assert v.independent is True
        assert v.confidence < 0.75


# ───────────────────────────────────────────────────────── cache

NO_CACHE = """\
name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: npm ci
"""

RUN_ID_KEY = """\
name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/cache@v4
        with:
          path: ~/.npm
          key: npm-${{ github.run_id }}
      - run: npm ci
"""

WITH_SETUP_CACHE = """\
name: CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-node@v4
        with:
          cache: npm
      - run: npm ci
"""


class TestCacheDetector:
    def test_flags_a_key_that_can_never_hit(self):
        drafts = DependencyCacheDetector().run(make_ctx(RUN_ID_KEY))
        kinds = [d.kind for d in drafts]
        assert "cache_key_never_hits" in kinds
        never = next(d for d in drafts if d.kind == "cache_key_never_hits")
        # 0.9, not 0.98: "nothing restores it" is a claim about the files we can see,
        # and the rule was 0 for 9 on the corpus before it checked (CAVEATS 58).
        assert never.confidence == pytest.approx(0.9)

    def test_missing_cache_flagged_when_install_duration_is_flat(self):
        series = {("ci.yml", "build", "Run npm ci"):
                  StepSeries("build", "Run npm ci", [90.0] * 20, list(range(20)))}
        ctx = make_ctx(NO_CACHE, step_series_resolved=series)
        drafts = DependencyCacheDetector().run(ctx)
        found = [d for d in drafts if d.kind == "no_dependency_cache"]
        assert len(found) == 1
        assert found[0].savings.is_range  # projection, never a point estimate

    def test_bimodal_duration_suppresses_the_finding(self):
        """Wide spread means something is already being restored -- flagging it would be
        a false positive."""
        series = {("ci.yml", "build", "Run npm ci"): StepSeries(
            "build", "Run npm ci", [90.0, 5.0] * 10, list(range(20)))}
        ctx = make_ctx(NO_CACHE, step_series_resolved=series)
        drafts = [d for d in DependencyCacheDetector().run(ctx)
                  if d.kind == "no_dependency_cache"]
        assert drafts == []

    def test_setup_action_cache_counts_as_cached(self):
        series = {("ci.yml", "build", "Run npm ci"):
                  StepSeries("build", "Run npm ci", [90.0] * 20, list(range(20)))}
        ctx = make_ctx(WITH_SETUP_CACHE, step_series_resolved=series)
        drafts = [d for d in DependencyCacheDetector().run(ctx)
                  if d.kind == "no_dependency_cache"]
        assert drafts == []



def _cache_wf(steps: str, *, jobs: str = "") -> str:
    return (
        "on: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n"
        + steps + jobs
    )


def _never_hits(*workflows: tuple[str, str]) -> list[FindingDraft]:
    ctx = AuditContext(
        repo_id=1, owner="acme", name="widget", is_private=False,
        workflows=[parse_workflow(path, text) for path, text in workflows],
        runs=[], step_series={},
        cost=CostContext(is_private=False, runs_per_month=200.0, rate_card=RATE_CARD),
        window_days=90,
    )
    return [d for d in DependencyCacheDetector().run(ctx) if d.kind == "cache_key_never_hits"]


class TestCacheKeyNeverHitsOnlyWhenNothingRestores:
    """CAVEATS 58: on the corpus, 9 of 9 flagged steps were working caches. Each shape
    below is one that was flagged, taken from the repository it was found in."""

    def test_restore_keys_prefix_is_a_working_cache(self):
        """pytest-dev/pytest: restore the newest entry by prefix, save a fresh one."""
        wf = _cache_wf(
            "      - uses: actions/cache@v4\n        with:\n          path: ~/.cache\n"
            "          key: plugins-http-cache-${{ github.run_id }}\n"
            "          restore-keys: plugins-http-cache-\n"
        )
        assert _never_hits(("a.yml", wf)) == []

    def test_multiline_restore_keys_with_sha(self):
        """webpack/webpack: per-commit key, two fallback prefixes."""
        wf = _cache_wf(
            "      - uses: actions/cache@v4\n        with:\n          path: .jest-cache\n"
            "          key: jest-${{ runner.os }}-${{ hashFiles('yarn.lock') }}-${{ github.sha }}\n"
            "          restore-keys: |\n"
            "            jest-${{ runner.os }}-${{ hashFiles('yarn.lock') }}-\n"
            "            jest-${{ runner.os }}-\n"
        )
        assert _never_hits(("a.yml", wf)) == []

    def test_a_later_job_restoring_the_same_key_is_a_handoff(self):
        """moby/moby: build-dev saves `dev-image-<arch>-<run_id>`, validate restores
        `dev-image-amd64-<run_id>` in the same run. The key hits every time."""
        wf = (
            "on: push\njobs:\n"
            "  build-dev:\n    runs-on: ubuntu-latest\n"
            "    strategy:\n      matrix:\n        arch: [amd64, arm64]\n    steps:\n"
            "      - uses: actions/cache@v4\n        with:\n          path: /tmp/img\n"
            "          key: dev-image-${{ matrix.arch }}-${{ github.run_id }}\n"
            "  validate:\n    runs-on: ubuntu-latest\n    needs: build-dev\n    steps:\n"
            "      - uses: actions/cache@v4\n        with:\n          path: /tmp/img\n"
            "          key: dev-image-amd64-${{ github.run_id }}\n"
        )
        assert _never_hits(("test.yml", wf)) == []

    def test_a_restore_only_step_counts_as_a_restorer(self):
        wf = _cache_wf(
            "      - uses: actions/cache@v4\n        with:\n          path: out\n"
            "          key: out-${{ github.run_id }}\n",
            jobs=(
                "  use:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - uses: actions/cache/restore@v4\n        with:\n"
                "          path: out\n          key: out-${{ github.run_id }}\n"
            ),
        )
        assert _never_hits(("a.yml", wf)) == []

    def test_another_workflows_restore_keys_can_restore_it(self):
        saver = _cache_wf(
            "      - uses: actions/cache@v4\n        with:\n          path: out\n"
            "          key: out-${{ github.run_id }}\n"
        )
        reader = _cache_wf(
            "      - uses: actions/cache/restore@v4\n        with:\n          path: out\n"
            "          key: out-${{ github.event.workflow_run.id }}\n"
            "          restore-keys: out-\n"
        )
        assert _never_hits(("save.yml", saver), ("read.yml", reader)) == []

    def test_head_ref_or_run_id_is_not_per_run(self):
        """python/cpython: per-branch on a pull request. Mentioning run_id is not
        being keyed on it."""
        wf = _cache_wf(
            "      - uses: actions/cache@v4\n        with:\n          path: .hypothesis\n"
            "          key: hypothesis-${{ github.head_ref || github.run_id }}\n"
        )
        assert _never_hits(("a.yml", wf)) == []

    def test_a_dead_key_still_fires_and_says_which_scope(self):
        found = _never_hits(("a.yml", RUN_ID_KEY))
        assert len(found) == 1
        assert "unique per run" in found[0].title
        assert "never restores" in found[0].title
        assert found[0].evidence[0].payload["unique_per"] == "run"

    def test_an_unrelated_cache_does_not_count_as_a_restorer(self):
        wf = _cache_wf(
            "      - uses: actions/cache@v4\n        with:\n          path: ~/.npm\n"
            "          key: npm-${{ github.run_id }}\n"
            "      - uses: actions/cache@v4\n        with:\n          path: ~/.cargo\n"
            "          key: cargo-${{ hashFiles('Cargo.lock') }}\n"
            "          restore-keys: cargo-\n"
        )
        found = _never_hits(("a.yml", wf))
        assert [d.evidence[0].payload["key"] for d in found] == ["npm-${{ github.run_id }}"]

    def test_empty_restore_keys_restores_nothing(self):
        wf = _cache_wf(
            "      - uses: actions/cache@v4\n        with:\n          path: x\n"
            "          key: x-${{ github.run_id }}\n          restore-keys: ''\n"
        )
        assert len(_never_hits(("a.yml", wf))) == 1

    @pytest.mark.parametrize(("expr", "scope", "words"), [
        ("github.run_attempt", "attempt", "not even on a re-run"),
        ("github.sha", "commit", "that commit is rebuilt"),
        ("github.run_number", "run", "a fresh run never"),
    ])
    def test_title_names_the_scope_the_key_is_unique_at(self, expr, scope, words):
        wf = _cache_wf(
            "      - uses: actions/cache@v4\n        with:\n          path: x\n"
            f"          key: x-${{{{ {expr} }}}}\n"
        )
        (found,) = _never_hits(("a.yml", wf))
        assert found.evidence[0].payload["unique_per"] == scope
        assert words in found.title

    def test_the_narrowest_scope_wins(self):
        wf = _cache_wf(
            "      - uses: actions/cache@v4\n        with:\n          path: x\n"
            "          key: x-${{ github.sha }}-${{ github.run_attempt }}\n"
        )
        (found,) = _never_hits(("a.yml", wf))
        assert found.evidence[0].payload["unique_per"] == "attempt"


# ───────────────────────────────────────────────────────── drafts + cost

class TestFindingDraftInvariants:
    def test_a_finding_without_evidence_is_rejected_at_construction(self):
        """The DB enforces this at commit; the dataclass enforces it before a detector
        can even return one."""
        with pytest.raises(ValueError, match="no evidence"):
            FindingDraft(
                kind="x", module="waste", severity=3, confidence=0.9, dedupe_key="k",
                title="t", detector_version="v", evidence=[],
            )

    def test_out_of_range_confidence_rejected(self):
        with pytest.raises(ValueError, match="confidence"):
            FindingDraft(
                kind="x", module="waste", severity=3, confidence=1.5, dedupe_key="k",
                title="t", detector_version="v",
                evidence=[EvidenceDraft(kind="run_history", run_ids=[1])],
            )


class TestCostCurrency:
    def test_public_repo_on_standard_runners_leads_with_hours(self):
        ctx = CostContext(is_private=False, runs_per_month=100, rate_card=RATE_CARD)
        assert ctx.headline_currency is Currency.HOURS
        assert ctx.dollars_per_month(60) == 0.0

    def test_public_repo_on_larger_runners_is_billed(self):
        """Larger runners are billed even on public repos, so the test is the effective
        rate rather than the visibility flag."""
        ctx = CostContext(is_private=False, runs_per_month=100, rate_card=RATE_CARD,
                          dominant_labels=["ubuntu-latest-8-core"])
        assert ctx.headline_currency is Currency.DOLLARS
        assert ctx.dollars_per_month(60) > 0

    def test_private_repo_leads_with_dollars(self):
        ctx = CostContext(is_private=True, runs_per_month=100, rate_card=RATE_CARD)
        assert ctx.headline_currency is Currency.DOLLARS
        assert ctx.dollars_per_month(60) == pytest.approx(0.6)  # 1 min * 100 runs * $0.006

    def test_hypothetical_dollars_offered_for_public_repos(self):
        ctx = CostContext(is_private=False, runs_per_month=100, rate_card=RATE_CARD)
        assert ctx.hypothetical_dollars_per_month(60) > 0

    def test_unknown_runner_label_bills_nothing_rather_than_guessing(self):
        ctx = CostContext(is_private=True, runs_per_month=100, rate_card=RATE_CARD,
                          dominant_labels=["self-hosted-gpu"])
        assert ctx.dollars_per_month(60) == 0.0


class TestCancellationIgnoresQueueTime:
    """Queue time is not consumed compute.

    Regression for sveltejs/kit run 33123664062: created 2026-08-27, started 2026-08-31,
    executed for 79 seconds. Measured from queue entry it appeared to span four days and
    overlap every other run in the window, contributing 323,357s of "waste" -- 98% of that
    repo's reported total -- and inflating its recoverable share to 5,132%.
    """

    @staticmethod
    def _findings(runs):
        ctx = make_ctx(NO_CONCURRENCY, runs=runs)
        return NoRunCancellationDetector().run(ctx)

    def test_a_long_queue_wait_is_not_counted_as_waste(self):
        # Two runs on one branch. The first waited four days to start, then ran 100s.
        # Overlap must be measured from execution, so these barely overlap at all.
        four_days = 4 * 24 * 3600
        runs = [
            run_obs(1, "main", 0.0, four_days + 100.0, queue_seconds=four_days),
            run_obs(2, "main", four_days + 50.0, four_days + 150.0, queue_seconds=0.0),
        ]
        found = self._findings(runs)
        if found:
            # Whatever is reported cannot exceed the time the run actually executed.
            assert found[0].savings.seconds_per_run <= 100.0

    def test_genuinely_overlapping_execution_is_still_caught(self):
        """The fix must not silence the rule it is correcting."""
        runs = [
            run_obs(1, "main", 0.0, 600.0),
            run_obs(2, "main", 100.0, 700.0),
        ]
        found = self._findings(runs)
        assert found, "an ordinary superseded run must still be reported"
        assert found[0].savings.seconds_per_run > 0

    def test_waste_never_exceeds_the_run_that_produced_it(self):
        """The invariant the old code broke: you cannot waste more than you ran."""
        runs = [
            run_obs(i, "main", float(i * 10), float(i * 10 + 300), queue_seconds=3600.0)
            for i in range(5)
        ]
        found = self._findings(runs)
        if found:
            assert found[0].savings.seconds_per_run <= 300.0


class TestCancellationWordingMatchesTheFile:
    """The finding must describe the concurrency config that is actually there.

    It used to title every finding "no cancel-in-progress in <file>". For 25 corpus
    workflows that was false — they cancel via an expression — and a maintainer can check
    it in ten seconds (CAVEATS 55). The parser still never evaluates an expression; what
    changed is that each state is named as what it is.
    """

    RUNS = [run_obs(1, "main", 0, 100), run_obs(2, "main", 40, 140)]

    def _draft(self, concurrency_block: str):
        wf = NO_CONCURRENCY.replace("jobs:", concurrency_block + "jobs:")
        (d,) = NoRunCancellationDetector().run(make_ctx(wf, runs=self.RUNS))
        return d

    def test_absent_keeps_the_original_wording(self):
        (d,) = NoRunCancellationDetector().run(make_ctx(NO_CONCURRENCY, runs=self.RUNS))
        assert "no cancel-in-progress" in d.title
        assert d.evidence[0].payload == {"missing": "concurrency.cancel-in-progress"}

    def test_a_conditional_expression_is_not_called_missing(self):
        """The CAVEATS 55 case, verbatim from astral-sh/ruff."""
        d = self._draft(
            "concurrency:\n  group: x\n"
            "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}\n"
        )
        assert "no cancel-in-progress" not in d.title
        assert "conditional" in d.title
        assert d.evidence[0].payload["cancel_in_progress"] == "conditional"
        assert "github.event_name" in d.evidence[0].payload["expression"]

    def test_the_conditional_advice_names_the_expression_and_offers_suppression(self):
        d = self._draft(
            "concurrency:\n  group: x\n"
            "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}\n"
        )
        assert "github.event_name" in d.suggested_action
        assert "suppress" in d.suggested_action

    def test_an_explicit_false_is_named_as_deliberate(self):
        """Someone wrote `false`. Calling it "missing" tells them we did not read their file."""
        d = self._draft("concurrency:\n  group: x\n  cancel-in-progress: false\n")
        assert "set to false" in d.title
        assert "no cancel-in-progress" not in d.title
        assert "deliberate" in d.suggested_action
        assert d.evidence[0].payload == {"cancel_in_progress": "false"}

    def test_a_group_only_block_is_described_as_queueing(self):
        d = self._draft("concurrency:\n  group: x\n")
        assert "does not cancel" in d.title
        assert "add `cancel-in-progress: true`" in d.suggested_action

    def test_the_shorthand_string_form_is_group_only(self):
        """`concurrency: name` is a group with no cancellation."""
        d = self._draft("concurrency: ci-${{ github.ref }}\n")
        assert "does not cancel" in d.title

    def test_a_quoted_true_is_unrecognised_not_guessed(self):
        """`"true"` is a string to YAML. We name it rather than assume GitHub coerces it."""
        d = self._draft('concurrency:\n  group: x\n  cancel-in-progress: "true"\n')
        assert "could not interpret" in d.title
        assert d.evidence[0].payload["cancel_in_progress"] == "unrecognised"

    def test_a_literal_true_still_stays_silent(self):
        runs = self.RUNS
        assert NoRunCancellationDetector().run(make_ctx(WITH_CONCURRENCY, runs=runs)) == []

    def test_the_detector_version_moved(self):
        """Persisted findings carry the old wording and must stay attributable to it."""
        (d,) = NoRunCancellationDetector().run(make_ctx(NO_CONCURRENCY, runs=self.RUNS))
        assert d.detector_version == "no_run_cancellation@3"


class TestCancellationEvaluatesEventConditions:
    """A conditional `cancel-in-progress` is a statement of intent, not an omission.

    Field case (CAVEATS 81): a private repo keyed its group on the PR number, falling back
    to the sha, with `cancel-in-progress: ${{ github.event_name == 'pull_request' }}`,
    after an incident in which cancelled main runs hid a regression. Every "superseded"
    run was a push to main. The top-ranked finding told them to undo that fix.
    """

    PR_ONLY = (
        "concurrency:\n  group: ci-${{ github.event.pull_request.number || github.sha }}\n"
        "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}\n"
    )

    def _run(self, concurrency_block: str, runs):
        wf = NO_CONCURRENCY.replace("jobs:", concurrency_block + "jobs:")
        return NoRunCancellationDetector().run(make_ctx(wf, runs=runs))

    def test_main_pushes_the_condition_exempts_are_not_waste(self):
        runs = [
            run_obs(1, "main", 0, 100, event="push"),
            run_obs(2, "main", 40, 140, event="push"),
            run_obs(3, "main", 90, 190, event="push"),
        ]
        assert self._run(self.PR_ONLY, runs) == []

    def test_overlaps_the_condition_would_cancel_are_not_claimed_either(self):
        """The condition says cancel, yet the older run finished: they were in different
        groups, and editing cancel-in-progress cannot recover that."""
        runs = [
            run_obs(1, "feat", 0, 100, event="pull_request"),
            run_obs(2, "feat", 40, 140, event="pull_request"),
        ]
        assert self._run(self.PR_ONLY, runs) == []

    def test_unknown_events_stay_claimable_and_decided_ones_are_counted(self):
        runs = [
            run_obs(1, "main", 0, 100, event="push"),
            run_obs(2, "main", 40, 140, event="push"),      # decided: exempt
            run_obs(3, "dev", 0, 100),
            run_obs(4, "dev", 50, 150),                      # successor event unknown
        ]
        (d,) = self._run(self.PR_ONLY, runs)
        assert d.title.startswith("1 superseded runs")
        history = next(e for e in d.evidence if e.kind == "run_history")
        assert history.payload["superseded_count"] == 1
        assert history.payload["overlaps_decided_by_condition"] == 1
        assert history.run_ids == [3]

    def test_the_negated_form_is_evaluated(self):
        block = ("concurrency:\n  group: x\n"
                 "  cancel-in-progress: ${{ github.event_name != 'push' }}\n")
        runs = [run_obs(1, "main", 0, 100, event="push"), run_obs(2, "main", 40, 140, event="push")]
        assert self._run(block, runs) == []

    def test_comparison_ignores_case_as_github_does(self):
        block = ("concurrency:\n  group: x\n"
                 "  cancel-in-progress: ${{ github.event_name == 'Pull_Request' }}\n")
        runs = [run_obs(1, "main", 0, 100, event="push"), run_obs(2, "main", 40, 140, event="push")]
        assert self._run(block, runs) == []

    @pytest.mark.parametrize("expression", [
        "${{ github.ref != 'refs/heads/main' }}",
        "${{ github.event_name == 'pull_request' && github.ref != 'refs/heads/main' }}",
        "${{ 'pull_request' == github.event_name }}",
        "${{ !contains(github.ref, 'release') }}",
    ])
    def test_any_other_expression_is_left_unevaluated(self, expression):
        block = f"concurrency:\n  group: x\n  cancel-in-progress: {expression}\n"
        runs = [run_obs(1, "main", 0, 100, event="push"), run_obs(2, "main", 40, 140, event="push")]
        (d,) = self._run(block, runs)
        assert "conditional" in d.title
        history = next(e for e in d.evidence if e.kind == "run_history")
        assert history.payload["overlaps_decided_by_condition"] == 0

    def test_absent_concurrency_ignores_events_entirely(self):
        runs = [run_obs(1, "main", 0, 100, event="push"), run_obs(2, "main", 40, 140, event="push")]
        (d,) = NoRunCancellationDetector().run(make_ctx(NO_CONCURRENCY, runs=runs))
        assert "no cancel-in-progress" in d.title
