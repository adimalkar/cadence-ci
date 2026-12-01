"""Run observation mapping must stay scoped to the run's own workflow."""

from __future__ import annotations

from cadence.audit import _config_key_for, _observations, summarize_pipeline
from cadence.cost import CostContext, RateCard
from cadence.detectors.context import AuditContext
from cadence.workflow import parse_workflow

DEPLOY_PATH = ".github/workflows/deploy.yml"
CI_PATH = ".github/workflows/ci.yml"
RELEASE_PATH = ".github/workflows/release.yml"

DEPLOY_DYNAMIC = """\
name: Deploy
on: push
jobs:
  publish:
    name: ${{ matrix.target }}
    runs-on: ubuntu-latest
    strategy:
      matrix:
        target: [staging, prod]
    steps:
      - run: echo deploy
"""

CI_PIPELINE = """\
name: CI
on: [push, pull_request]
jobs:
  build:
    name: Run checks
    runs-on: ubuntu-latest
    steps:
      - run: echo build
  test:
    needs: [build]
    runs-on: ubuntu-latest
    steps:
      - run: pytest
"""

RELEASE_SHARED_NAME = """\
name: Release
on: release
jobs:
  release_check:
    name: Run checks
    runs-on: ubuntu-latest
    steps:
      - run: echo release
"""


def _run_row(run_id: int, workflow_path: str | None) -> dict:
    return {
        "id": run_id,
        "head_branch": "main",
        "conclusion": "success",
        "workflow_path": workflow_path,
        "head_sha": f"{run_id:040x}",
    }


def _job_row(
    name: str,
    *,
    name_base: str | None = None,
    created: float = 0.0,
    started: float = 10.0,
    completed: float = 70.0,
) -> dict:
    return {
        "name": name,
        "name_base": name_base or name,
        "created_epoch": created,
        "started_epoch": started,
        "completed_epoch": completed,
    }


class TestWorkflowScopedObservations:
    def test_dynamic_job_in_another_workflow_does_not_hijack_ci_jobs(self):
        # deploy.yml comes first and has a single dynamic-name job (`publish`).
        # Before the fix, every job in ci.yml fell through to deploy.yml's `publish`,
        # collapsing the CI DAG to one foreign key and breaking critical_path().
        workflows = [
            parse_workflow(DEPLOY_PATH, DEPLOY_DYNAMIC),
            parse_workflow(CI_PATH, CI_PIPELINE),
        ]
        run_rows = [_run_row(1, CI_PATH)]
        jobs_by_run = {
            1: [
                _job_row("Run checks", created=0.0, started=5.0, completed=45.0),
                _job_row("test", created=45.0, started=50.0, completed=150.0),
            ]
        }

        obs = _observations(run_rows, jobs_by_run, workflows)
        assert len(obs) == 1
        assert obs[0].jobs_mapped == 2
        assert set(obs[0].timings) == {"build", "test"}

        ctx = AuditContext(
            repo_id=1,
            owner="acme",
            name="widget",
            is_private=False,
            workflows=workflows,
            runs=obs,
            step_series={},
            cost=CostContext(
                is_private=False,
                runs_per_month=100.0,
                rate_card=RateCard(version=2026, rates={}, free_on_public={}),
            ),
            window_days=90,
        )
        summary = summarize_pipeline(ctx)
        assert summary is not None
        assert summary["workflow"] == CI_PATH
        assert summary["critical_path"] == ["build", "test"]
        assert summary["critical_path_seconds"] == 150.0

    def test_shared_display_name_resolves_within_runs_own_workflow_regardless_of_order(self):
        release = parse_workflow(RELEASE_PATH, RELEASE_SHARED_NAME)
        ci = parse_workflow(CI_PATH, CI_PIPELINE)
        run_rows = [_run_row(1, CI_PATH), _run_row(2, RELEASE_PATH)]
        jobs_by_run = {
            1: [_job_row("Run checks")],
            2: [_job_row("Run checks")],
        }

        for order in ([release, ci], [ci, release]):
            obs = {o.run_id: o for o in _observations(run_rows, jobs_by_run, order)}
            assert set(obs[1].timings) == {"build"}
            assert set(obs[2].timings) == {"release_check"}

    def test_deleted_or_unparseable_workflow_never_maps_to_another_workflows_jobs(self):
        broken_path = ".github/workflows/broken.yml"
        workflows = [
            parse_workflow(DEPLOY_PATH, DEPLOY_DYNAMIC),
            parse_workflow(broken_path, "name: [unclosed"),
        ]
        run_rows = [_run_row(1, ".github/workflows/deleted.yml"), _run_row(2, broken_path)]
        jobs_by_run = {
            1: [_job_row("lint")],
            2: [_job_row("lint")],
        }

        obs = {o.run_id: o for o in _observations(run_rows, jobs_by_run, workflows)}
        assert obs[1].jobs_total == 1
        assert obs[1].jobs_mapped == 0
        assert obs[1].timings == {}
        assert obs[2].jobs_total == 1
        assert obs[2].jobs_mapped == 0
        assert obs[2].timings == {}

    def test_missing_workflow_path_falls_back_to_valid_workflows(self):
        workflows = [
            parse_workflow(".github/workflows/broken.yml", "name: [unclosed"),
            parse_workflow(CI_PATH, CI_PIPELINE),
        ]
        obs = _observations([_run_row(1, None)], {1: [_job_row("test")]}, workflows)
        assert len(obs) == 1
        assert obs[0].jobs_mapped == 1
        assert set(obs[0].timings) == {"test"}

    def test_config_key_for_handles_empty_names_and_three_arg_calls(self):
        workflows = [parse_workflow(CI_PATH, CI_PIPELINE)]
        assert _config_key_for(None, None, workflows) is None
        assert _config_key_for("Run checks", "Run checks", workflows) == "build"
        assert (
            _config_key_for(
                "Run checks",
                "Run checks",
                workflows,
                workflow_path=".github/workflows/other.yml",
            )
            is None
        )
