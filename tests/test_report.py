from __future__ import annotations

from cadence.cost import CostContext, RateCard
from cadence.detectors.base import EvidenceDraft, FindingDraft
from cadence.detectors.context import AuditContext
from cadence.report import ReportModel, build_model, render_html, report_json
from cadence.simulate import Savings, SavingsBasis

RC = RateCard(version=2026, rates={"ubuntu-latest": 0.006},
              free_on_public={"ubuntu-latest": True})


def _draft(kind: str, basis: SavingsBasis | None, secs: float = 60.0) -> FindingDraft:
    savings = None
    if basis is not None:
        savings = Savings(seconds_per_run=secs, basis=basis, low=secs * 0.8,
                          high=secs * 1.2, n_runs=42, detail="detail text")
    return FindingDraft(
        kind=kind, module="waste", severity=3, confidence=0.9,
        dedupe_key=f"{kind}:k", title=f"title for {kind}", detector_version="v1",
        savings=savings, suggested_action="do the thing",
        evidence=[EvidenceDraft(kind="code_range", file_path="a/ci.yml", line_start=12),
                  EvidenceDraft(kind="run_history", run_ids=[1, 2, 3])],
    )


def _model(**over) -> ReportModel:
    base = dict(
        repo="acme/widget", is_private=False, runs=100,
        workflow=".github/workflows/ci.yml", coverage=1.0, wall_seconds=600.0,
        critical_path_seconds=500.0, floor_seconds=400.0, queue_bound=False,
        findings=[], replay_total=0.0, headline="",
    )
    base.update(over)
    return ReportModel(**base)


class TestBasisIsVisuallyDistinct:
    """PRODUCT.md section 6: a reader must tell replay from projection without reading
    the words. Same-looking output would undermine every number on the page."""

    def test_replay_renders_solid_swatch_and_point_value(self):
        html = render_html(_model(findings=[_draft("a", SavingsBasis.REPLAY)],
                                 replay_total=60.0))
        assert "sw--replay" in html
        assert "replay · measured" in html
        assert "–" not in html.split('class="save')[1][:80]  # point value, not a range

    def test_projection_renders_hatched_swatch_and_a_range(self):
        html = render_html(_model(findings=[_draft("b", SavingsBasis.PROJECTION_CORPUS)]))
        assert "sw--proj" in html
        assert "projection · estimated" in html
        assert "–" in html  # a range

    def test_both_bases_on_one_page_stay_distinguishable(self):
        html = render_html(_model(
            findings=[_draft("a", SavingsBasis.REPLAY),
                      _draft("b", SavingsBasis.PROJECTION_CORPUS)],
            replay_total=60.0))
        assert "sw--replay" in html and "sw--proj" in html


class TestHonestyGates:
    def test_abstaining_finding_is_not_labelled_a_config_bug(self):
        """savings=None means "no wall-clock claimed", not "config bug".

        Three detectors abstain deliberately -- long_tail_step (the fix is unspecified),
        job_billing_rounding (the waste is billed minutes, not wall clock) and
        first_failing_step (the minutes were really spent). Calling all three a config bug
        asserted something none of them claimed, and it did so in the replay swatch, which
        reads as a measured saving.
        """
        html = render_html(_model(findings=[_draft("c", None)]))
        assert "config bug" not in html
        assert "no time claimed" in html
        assert "measured · no saving" in html
        # Never the replay swatch: an abstention must not read as a measured saving.
        # Matched on the rendered span, since the class is always defined in the CSS.
        assert '<span class="sw sw--replay"></span>' not in html

    def test_waterfall_withheld_when_mapping_coverage_is_low(self):
        """The wall-clock-vs-floor gap would read as recoverable time when it is really
        jobs we could not place."""
        html = render_html(_model(coverage=0.18,
                                  findings=[_draft("a", SavingsBasis.REPLAY)],
                                  replay_total=60.0))
        assert "Partial analysis" in html
        assert 'class="hatch"' not in html

    def test_waterfall_shown_when_well_mapped(self):
        html = render_html(_model(findings=[_draft("a", SavingsBasis.REPLAY)],
                                  replay_total=60.0))
        assert 'class="hatch"' in html
        assert "Partial analysis" not in html

    def test_queue_bound_says_parallelism_would_hurt(self):
        html = render_html(_model(queue_bound=True))
        assert "Queue-bound" in html
        assert "slower, not faster" in html

    def test_only_replay_reaches_the_headline_total(self):
        m = _model(findings=[_draft("a", SavingsBasis.PROJECTION_CORPUS)], replay_total=0.0)
        assert m.recoverable_pct == 0.0


class TestEmptyState:
    def test_no_findings_is_a_real_outcome_not_a_failure(self):
        html = render_html(_model())
        assert "No recoverable waste found" in html
        assert "tight" in html


class TestEscaping:
    def test_titles_are_html_escaped(self):
        d = _draft("x", SavingsBasis.REPLAY)
        d.title = '<script>alert("xss")</script>'
        html = render_html(_model(findings=[d], replay_total=60.0))
        assert "<script>alert" not in html
        assert "&lt;script&gt;" in html


class TestJson:
    def test_json_twin_carries_basis_and_evidence_kinds(self):
        import json
        payload = json.loads(report_json(_model(
            findings=[_draft("a", SavingsBasis.REPLAY)], replay_total=60.0)))
        assert payload["repo"] == "acme/widget"
        f = payload["findings"][0]
        assert f["basis"] == "replay"
        assert set(f["evidence_kinds"]) == {"code_range", "run_history"}


class TestJobWaterfall:
    """Queue time splits out as a leading segment — the last unchecked Phase 1 F-item.

    It matters because a queue-bound job gets the opposite advice from a compute-bound
    one, and a single merged bar cannot show that.
    """

    def _model(self, **over):
        base = dict(
            job_timings={
                "build": {"queue": 60.0, "exec": 240.0, "legs": 1, "start": 0.0},
                "test": {"queue": 30.0, "exec": 120.0, "legs": 4, "start": 0.0},
            },
            critical_path=["build"],
            coverage=1.0,
            wall_seconds=600.0,
        )
        base.update(over)
        return _model(**base)

    def test_queue_leads_and_exec_follows(self):
        html = render_html(self._model())
        assert 'class="jq"' in html
        assert 'class="jx' in html
        # Queue starts at 0 and exec begins exactly where queue ends: 60/300 = 20%.
        assert 'class="jq" style="left:0;width:20.00%"' in html
        assert 'style="left:20.00%;width:80.00%"' in html

    def test_critical_path_jobs_are_marked(self):
        html = render_html(self._model())
        assert "is-cp" in html
        assert "on the critical path" in html

    def test_hover_detail_needs_no_javascript(self):
        """The report is one file with no scripts and no external requests."""
        html = render_html(self._model())
        assert 'class="jtip' in html
        assert "<script" not in html.lower()

    def test_matrix_legs_are_disclosed_not_summed(self):
        """Legs run in parallel, so the bar is the slowest leg. Saying so avoids reading
        it as total billed time."""
        html = render_html(self._model())
        assert "4 matrix legs (slowest shown)" in html

    def test_withheld_below_the_mapping_threshold(self):
        """Same rule as the run-level waterfall: most jobs missing means the chart lies."""
        html = render_html(self._model(coverage=0.5))
        assert 'class="jobs"' not in html

    def test_withheld_when_there_are_no_job_timings(self):
        html = render_html(self._model(job_timings={}))
        assert 'class="jobs"' not in html

    def test_long_job_lists_are_truncated_and_say_so(self):
        many = {
            f"job-{i}": {"queue": 1.0, "exec": float(100 - i), "legs": 1, "start": 0.0}
            for i in range(20)
        }
        html = render_html(self._model(job_timings=many, critical_path=[]))
        assert "6 shorter jobs not shown" in html


class TestTimingSeriesChips:
    """Every detector's timing_series evidence should render its real count, never `0 timings`."""

    @staticmethod
    def _finding_with_timing_series(*payloads: dict) -> FindingDraft:
        return FindingDraft(
            kind="job_billing_rounding",
            module="waste",
            severity=2,
            confidence=0.95,
            dedupe_key="job_billing_rounding:1",
            title="rounding",
            detector_version="v1",
            evidence=[EvidenceDraft(kind="timing_series", payload=p) for p in payloads],
        )

    def test_durations_list_renders_count(self):
        d = self._finding_with_timing_series({"durations": [12.0, 14.0, 13.0]})
        html = render_html(_model(findings=[d]))
        assert "3 timings" in html

    def test_observations_count_wins_when_durations_are_truncated(self):
        d = self._finding_with_timing_series(
            {"observations": 240, "durations": [10.0] * 100}
        )
        html = render_html(_model(findings=[d]))
        assert "240 timings" in html
        assert "100 timings" not in html

    def test_billing_rounding_payloads_render_jobs_and_offenders(self):
        d = self._finding_with_timing_series(
            {"jobs_observed": 120, "wasted_fraction": 0.4},
            {"worst_offenders": [{"job": "lint"}, {"job": "fmt"}]},
        )
        html = render_html(_model(findings=[d]))
        assert "120 jobs observed" in html
        assert "2 short jobs" in html
        assert "0 timings" not in html

    def test_single_offender_uses_singular_label(self):
        d = self._finding_with_timing_series({"worst_offenders": [{"job": "lint"}]})
        html = render_html(_model(findings=[d]))
        assert "1 short job<" in html

    def test_first_failing_step_payload_renders_failed_jobs(self):
        d = self._finding_with_timing_series({"failed_jobs": 42, "top_step": "Run pytest"})
        html = render_html(_model(findings=[d]))
        assert "42 failed jobs" in html
        assert "0 timings" not in html

    def test_unrecognised_timing_series_payload_uses_generic_chip(self):
        d = self._finding_with_timing_series({"custom_metric": 7})
        html = render_html(_model(findings=[d]))
        assert "timing series" in html
        assert "0 timings" not in html


class TestBuildModelHeadline:
    def _ctx(self, *, is_private: bool = True, runs_per_month: float = 1000.0) -> AuditContext:
        return AuditContext(
            repo_id=1,
            owner="acme",
            name="widget",
            is_private=is_private,
            workflows=[],
            runs=[],
            step_series={},
            cost=CostContext(
                is_private=is_private,
                runs_per_month=runs_per_month,
                rate_card=RC,
                dominant_labels=["ubuntu-latest"],
            ),
            window_days=90,
        )

    def test_headline_scales_dollars_by_parallel_jobs_not_wall_hours(self):
        # 60s/run * 1000 runs/month = 16.7 wall-clock hrs/month.
        # On 6 concurrent jobs at $0.006/min: 6 * 1000 * 0.006 = $36/month (not $6/month).
        d = _draft("no_run_cancellation", SavingsBasis.REPLAY, secs=60.0)
        d.parallel_jobs = 6.0
        m = build_model(self._ctx(is_private=True), {"wall_seconds": 600.0}, [d])
        assert m.replay_total == 60.0
        assert m.headline == "16.7 hrs/month · $36/month"

    def test_headline_weights_parallel_jobs_across_mixed_replay_findings(self):
        # Finding 1: 60s * 4 jobs = 240 job-s; Finding 2: 60s * 1 job = 60 job-s.
        # Total wall-clock: 120s/run -> 33.3 hrs/month; billable: 300 job-s/run -> $30/month.
        # Projection finding must be ignored in both totals.
        d1 = _draft("no_run_cancellation", SavingsBasis.REPLAY, secs=60.0)
        d1.parallel_jobs = 4.0
        d2 = _draft("false_needs_edge", SavingsBasis.REPLAY, secs=60.0)
        d2.parallel_jobs = 1.0
        proj = _draft("no_dependency_cache", SavingsBasis.PROJECTION_CORPUS, secs=300.0)
        proj.parallel_jobs = 10.0
        m = build_model(self._ctx(is_private=False), {"wall_seconds": 600.0}, [d1, d2, proj])
        assert m.replay_total == 120.0
        assert m.headline == "33.3 hrs/month (would be $30/month on a private repo)"
