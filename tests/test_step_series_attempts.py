"""Step timing series in build_context must only include the run's latest attempt."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.rows import dict_row

from cadence.audit import build_context
from cadence.db.conn import apply_migrations
from cadence.detectors.cache import DependencyCacheDetector
from cadence.detectors.longtail import LongTailStepDetector
from cadence.ingest import upsert_job, upsert_repo, upsert_run
from cadence.models import Job, Repo, Run, Step

TEST_DB = os.environ.get("CADENCE_TEST_DATABASE_URL", "postgresql://localhost/cadence_test")
REPO_ID = 900_401
RUN_BASE = 900_401_000
JOB_BASE = 900_401_000_000
CI_PATH = ".github/workflows/ci.yml"

CI_YAML = """\
name: CI
on: [push, pull_request]
jobs:
  build:
    name: Build
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Install dependencies
        run: npm ci
      - name: Run suite
        run: npm test
"""


def _db_available() -> bool:
    try:
        with psycopg.connect(TEST_DB, connect_timeout=2):
            return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _db_available(), reason="no test database")


@pytest.fixture
def conn():
    apply_migrations(TEST_DB)
    with psycopg.connect(TEST_DB, row_factory=dict_row) as c:
        c.execute("DELETE FROM repo WHERE id = %s", (REPO_ID,))
        upsert_repo(
            c,
            Repo(
                id=REPO_ID,
                owner="acme",
                name="step-attempts",
                is_private=False,
                default_branch="main",
            ),
        )
        c.commit()
        yield c
        c.execute("DELETE FROM repo WHERE id = %s", (REPO_ID,))
        c.commit()


def _insert_attempt(
    conn: psycopg.Connection,
    *,
    run_id: int,
    job_id: int,
    attempt: int,
    steps: list[tuple[int, str, str, float]],
    base_time: datetime,
    conclusion: str = "success",
) -> None:
    cursor = base_time + timedelta(seconds=10)
    built_steps: list[Step] = []
    for number, name, step_conclusion, dur_s in steps:
        started = cursor
        completed = started + timedelta(seconds=dur_s)
        built_steps.append(
            Step(
                number=number,
                name=name,
                status="completed",
                conclusion=step_conclusion,
                started_at=started,
                completed_at=completed,
            )
        )
        cursor = completed
    upsert_job(
        conn,
        Job(
            id=job_id,
            run_id=run_id,
            name="Build",
            name_base="Build",
            status="completed",
            conclusion=conclusion,
            runner_labels=["ubuntu-latest"],
            runner_group=None,
            created_at=base_time,
            started_at=base_time + timedelta(seconds=5),
            completed_at=cursor + timedelta(seconds=2),
            attempt=attempt,
            steps=built_steps,
        ),
        REPO_ID,
    )


def _insert_run(
    conn: psycopg.Connection,
    *,
    run_id: int,
    run_attempt: int,
    base_time: datetime,
    conclusion: str = "success",
) -> None:
    upsert_run(
        conn,
        Run(
            id=run_id,
            repo_id=REPO_ID,
            workflow_id=7,
            workflow_path=CI_PATH,
            workflow_name="CI",
            run_number=run_id - RUN_BASE,
            run_attempt=run_attempt,
            event="push",
            status="completed",
            conclusion=conclusion,
            head_sha=f"{run_id:040x}",
            head_branch="main",
            created_at=base_time,
            started_at=base_time + timedelta(seconds=5),
            updated_at=base_time + timedelta(minutes=5),
        ),
    )


class TestStepSeriesLatestAttempt:
    def test_excludes_prior_attempts_from_step_series_and_resolved_series(self, conn):
        t0 = datetime.now(UTC) - timedelta(days=1)
        run_id = RUN_BASE + 1
        _insert_run(conn, run_id=run_id, run_attempt=2, base_time=t0)
        _insert_attempt(
            conn,
            run_id=run_id,
            job_id=JOB_BASE + 1,
            attempt=1,
            steps=[
                (1, "Install dependencies", "success", 120.0),
                (2, "Run suite", "failure", 30.0),
            ],
            base_time=t0,
            conclusion="failure",
        )
        _insert_attempt(
            conn,
            run_id=run_id,
            job_id=JOB_BASE + 2,
            attempt=2,
            steps=[
                (1, "Install dependencies", "success", 45.0),
                (2, "Run suite", "success", 60.0),
            ],
            base_time=t0 + timedelta(minutes=10),
        )
        conn.commit()

        ctx = build_context(conn, REPO_ID, {CI_PATH: CI_YAML})

        legacy_install = ctx.step_series[("Build", "Install dependencies")]
        assert legacy_install.durations == [45.0]
        assert legacy_install.run_ids == [run_id]

        resolved_install = ctx.step_series_resolved[(CI_PATH, "build", "Install dependencies")]
        assert resolved_install.durations == [45.0]
        assert resolved_install.run_ids == [run_id]

        resolved_suite = ctx.step_series_resolved[(CI_PATH, "build", "Run suite")]
        assert resolved_suite.durations == [60.0]
        assert resolved_suite.run_ids == [run_id]

    def test_reruns_cannot_inflate_observation_count_for_cache_detector(self, conn):
        # 3 distinct runs, each with 2 attempts -> 6 step rows in DB, only 3 latest.
        # MIN_RUNS for DependencyCacheDetector is 5; prior attempts must not clear it.
        now = datetime.now(UTC) - timedelta(days=2)
        for i in range(3):
            t = now + timedelta(hours=i)
            run_id = RUN_BASE + 10 + i
            _insert_run(conn, run_id=run_id, run_attempt=2, base_time=t)
            _insert_attempt(
                conn,
                run_id=run_id,
                job_id=JOB_BASE + 100 + i * 2,
                attempt=1,
                steps=[(1, "Install dependencies", "success", 60.0)],
                base_time=t,
                conclusion="failure",
            )
            _insert_attempt(
                conn,
                run_id=run_id,
                job_id=JOB_BASE + 100 + i * 2 + 1,
                attempt=2,
                steps=[(1, "Install dependencies", "success", 60.0)],
                base_time=t + timedelta(minutes=5),
            )
        conn.commit()

        ctx = build_context(conn, REPO_ID, {CI_PATH: CI_YAML})
        series = ctx.step_series_resolved[(CI_PATH, "build", "Install dependencies")]
        assert len(series.durations) == 3
        assert DependencyCacheDetector().run(ctx) == []

    def test_reruns_cannot_inflate_observation_count_for_long_tail_detector(self, conn):
        # 10 distinct runs, each with 2 attempts -> 20 step rows in DB, only 10 latest.
        # MIN_OBSERVATIONS for LongTailStepDetector is 20; prior attempts must not clear it.
        now = datetime.now(UTC) - timedelta(days=3)
        for i in range(10):
            t = now + timedelta(hours=i)
            run_id = RUN_BASE + 100 + i
            _insert_run(conn, run_id=run_id, run_attempt=2, base_time=t)
            _insert_attempt(
                conn,
                run_id=run_id,
                job_id=JOB_BASE + 200 + i * 2,
                attempt=1,
                steps=[(1, "Run suite", "success", 120.0)],
                base_time=t,
                conclusion="failure",
            )
            _insert_attempt(
                conn,
                run_id=run_id,
                job_id=JOB_BASE + 200 + i * 2 + 1,
                attempt=2,
                steps=[(1, "Run suite", "success", 120.0)],
                base_time=t + timedelta(minutes=5),
            )
        conn.commit()

        ctx = build_context(conn, REPO_ID, {CI_PATH: CI_YAML})
        series = ctx.step_series_resolved[(CI_PATH, "build", "Run suite")]
        assert len(series.durations) == 10
        assert LongTailStepDetector().run(ctx) == []

    def test_long_tail_uses_latest_attempt_durations_and_unique_run_ids(self, conn):
        # 20 distinct runs; 5 of them were re-run with a much slower attempt 1.
        # Latest attempt durations should drive p50 and run_ids must not duplicate.
        now = datetime.now(UTC) - timedelta(days=4)
        for i in range(20):
            t = now + timedelta(hours=i)
            run_id = RUN_BASE + 200 + i
            is_rerun = i < 5
            _insert_run(conn, run_id=run_id, run_attempt=2 if is_rerun else 1, base_time=t)
            if is_rerun:
                _insert_attempt(
                    conn,
                    run_id=run_id,
                    job_id=JOB_BASE + 300 + i * 2,
                    attempt=1,
                    steps=[(1, "Run suite", "success", 500.0)],
                    base_time=t,
                    conclusion="failure",
                )
            _insert_attempt(
                conn,
                run_id=run_id,
                job_id=JOB_BASE + 300 + i * 2 + 1,
                attempt=2 if is_rerun else 1,
                steps=[(1, "Run suite", "success", 90.0)],
                base_time=t + timedelta(minutes=5),
            )
        conn.commit()

        ctx = build_context(conn, REPO_ID, {CI_PATH: CI_YAML})
        found = LongTailStepDetector().run(ctx)
        assert len(found) == 1
        timing_ev, history_ev = found[0].evidence
        assert timing_ev.payload["observations"] == 20
        assert timing_ev.payload["p50_seconds"] == 90.0
        assert timing_ev.payload["p95_seconds"] == 90.0
        assert len(history_ev.run_ids) == 20
        assert len(set(history_ev.run_ids)) == 20
