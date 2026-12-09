from __future__ import annotations

from cadence.workflow import parse_workflow

CI = """\
name: CI
on:
  push:
    branches: [main]
concurrency:
  group: ${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: true
jobs:
  setup:
    runs-on: ubuntu-latest
    outputs:
      version: ${{ steps.v.outputs.version }}
    steps:
      - uses: actions/checkout@v4
      - id: v
        run: echo "version=1" >> $GITHUB_OUTPUT
  test:
    name: Test Suite
    needs: [setup]
    runs-on: ubuntu-latest
    strategy:
      matrix:
        node: [18, 20, 22]
        os: [ubuntu-latest, macos-latest]
        include:
          - node: 18
            experimental: true
    steps:
      - uses: actions/checkout@v4
      - uses: actions/cache@v4
        with:
          path: ~/.npm
          key: ${{ runner.os }}-${{ hashFiles('**/package-lock.json') }}
      - run: npm ci
"""


class TestParsing:
    def test_extracts_jobs_and_needs(self):
        wf = parse_workflow(".github/workflows/ci.yml", CI)
        assert wf.parse_error is None
        assert set(wf.jobs) == {"setup", "test"}
        assert wf.jobs["test"].needs == ["setup"]

    def test_cancel_in_progress_detected(self):
        wf = parse_workflow("ci.yml", CI)
        assert wf.cancel_in_progress is True

    def test_cancel_in_progress_false_when_absent(self):
        wf = parse_workflow("ci.yml", CI.replace("  cancel-in-progress: true\n", ""))
        assert wf.cancel_in_progress is False

    def test_expression_cancel_in_progress_is_not_trusted(self):
        """We cannot evaluate an expression, and claiming a saving we cannot verify is
        worse than staying quiet."""
        wf = parse_workflow(
            "ci.yml",
            CI.replace("cancel-in-progress: true", "cancel-in-progress: ${{ !inputs.keep }}"),
        )
        assert wf.cancel_in_progress is False

    def test_line_numbers_are_captured_for_evidence(self):
        wf = parse_workflow("ci.yml", CI)
        # Every finding cites a code_range; without real lines it points nowhere.
        assert wf.jobs["setup"].line > 0
        assert wf.jobs["test"].line > wf.jobs["setup"].line
        cache_step = next(s for s in wf.jobs["test"].steps if s.action == "actions/cache")
        assert cache_step.line > 0

    def test_action_identity_strips_version(self):
        wf = parse_workflow("ci.yml", CI)
        actions = {s.action for s in wf.jobs["test"].steps if s.action}
        assert "actions/cache" in actions  # not actions/cache@v4

    def test_matrix_dimensions_exclude_include_and_exclude(self):
        """include/exclude are modifiers, not dimensions -- counting them inflates the
        leg count that the matrix rules depend on."""
        wf = parse_workflow("ci.yml", CI)
        matrix = wf.jobs["test"].matrix
        assert set(matrix) == {"node", "os"}
        assert wf.jobs["test"].matrix_leg_count == 6  # 3 node x 2 os

    def test_runtime_names_cover_key_and_display_name(self):
        """Observed jobs record name_base, which may be either -- matching only the key
        would miss every job that sets `name:`."""
        wf = parse_workflow("ci.yml", CI)
        assert wf.jobs["test"].runtime_names == {"test", "Test Suite"}
        assert wf.job_for_runtime_name("Test Suite") is wf.jobs["test"]
        assert wf.job_for_runtime_name("setup") is wf.jobs["setup"]


HAND_WRITTEN_PARENS = """\
jobs:
  cargo-test-linux:
    name: "cargo test (linux)"
    steps: []
  cargo-test-linux-release:
    name: "cargo test (linux, release)"
    steps: []
  build:
    steps: []
"""


class TestJobMatching:
    """Regression: matching on `name_base` alone mapped almost nothing on real repos.

    Ruff writes `name: "cargo test (linux)"` — a hand-written name GitHub renders
    identically to a matrix suffix, so ingest strips it to `cargo test`. With only the
    stripped form to match on, the DAG collapsed to one node and critical-path analysis
    silently produced nonsense.
    """

    def test_verbatim_name_matches_exactly(self):
        wf = parse_workflow("ci.yml", HAND_WRITTEN_PARENS)
        job = wf.job_for_runtime_name("cargo test (linux)", "cargo test")
        assert job is not None
        assert job.key == "cargo-test-linux"

    def test_verbatim_match_distinguishes_jobs_sharing_a_stripped_name(self):
        wf = parse_workflow("ci.yml", HAND_WRITTEN_PARENS)
        a = wf.job_for_runtime_name("cargo test (linux)", "cargo test")
        b = wf.job_for_runtime_name("cargo test (linux, release)", "cargo test")
        assert a.key == "cargo-test-linux"
        assert b.key == "cargo-test-linux-release"

    def test_ambiguous_stripped_name_refuses_to_guess(self):
        """Two config jobs share the stripped name `cargo test`. Without a verbatim
        match we cannot tell them apart, and guessing would attribute one job's timings
        to another."""
        wf = parse_workflow("ci.yml", HAND_WRITTEN_PARENS)
        assert wf.job_for_runtime_name(None, "cargo test") is None

    def test_stripped_fallback_works_for_a_genuine_matrix_leg(self):
        wf = parse_workflow("ci.yml", """\
jobs:
  test:
    steps: []
""")
        # Runtime leg "test (ubuntu-latest, 20)" -> name_base "test"
        assert wf.job_for_runtime_name("test (ubuntu-latest, 20)", "test").key == "test"

    def test_unmatched_name_returns_none(self):
        wf = parse_workflow("ci.yml", HAND_WRITTEN_PARENS)
        assert wf.job_for_runtime_name("totally-unknown", "totally-unknown") is None


REUSABLE = """\
jobs:
  build:
    name: Build
    uses: ./.github/workflows/_build.yml
  test:
    needs: [build]
    steps:
      - run: pytest
"""


class TestReusableWorkflows:
    """A reusable-workflow call is ONE node in the calling graph -- the called
    workflow's own jobs are its internal structure, not siblings. GitHub renders them
    `<caller> / <inner>`, which is 25.7% of all observed jobs corpus-wide and matched
    nothing before this.
    """

    def test_uses_marks_the_job_as_a_reusable_call(self):
        wf = parse_workflow("ci.yml", REUSABLE)
        assert wf.jobs["build"].is_reusable_call
        assert wf.jobs["build"].uses == "./.github/workflows/_build.yml"
        assert not wf.jobs["test"].is_reusable_call

    def test_inner_jobs_resolve_to_the_calling_job(self):
        wf = parse_workflow("ci.yml", REUSABLE)
        for observed in ("Build / Build", "Build / lint", "Build / test (3.12)"):
            job = wf.job_for_runtime_name(observed, observed.split(" (")[0])
            assert job is not None, observed
            assert job.key == "build"

    def test_matches_on_the_caller_key_too(self):
        wf = parse_workflow("ci.yml", "jobs:\n  build:\n    uses: ./x.yml\n")
        assert wf.job_for_runtime_name("build / inner", "build / inner").key == "build"

    def test_unrelated_slash_name_still_unmatched(self):
        wf = parse_workflow("ci.yml", REUSABLE)
        assert wf.job_for_runtime_name("Other / thing", "Other / thing") is None


class TestRobustness:
    def test_malformed_yaml_yields_parse_error_not_exception(self):
        """One unparseable workflow must not abort a repo's whole audit."""
        wf = parse_workflow("bad.yml", "jobs:\n  build:\n   - [unclosed\n")
        assert wf.parse_error is not None
        assert wf.jobs == {}

    def test_non_mapping_root_handled(self):
        wf = parse_workflow("bad.yml", "- just\n- a list\n")
        assert wf.parse_error is not None

    def test_on_key_parsed_despite_yaml_boolean_quirk(self):
        """YAML 1.1 turns `on:` into True. Workflows in the wild rely on it parsing as
        the trigger key."""
        wf = parse_workflow("ci.yml", CI)
        assert wf.on is not None

    def test_concurrency_shorthand_string(self):
        wf = parse_workflow("ci.yml", "concurrency: mygroup\njobs:\n  a:\n    steps: []\n")
        assert wf.concurrency == {"group": "mygroup"}
        assert wf.cancel_in_progress is False

    def test_empty_workflow_is_not_an_error(self):
        wf = parse_workflow("empty.yml", "name: nothing\non: push\n")
        assert wf.parse_error is None
        assert wf.jobs == {}


DYNAMIC_NAME = """\
jobs:
  tests:
    name: ${{ matrix.name || matrix.python }}
    strategy:
      matrix:
        include:
          - {python: '3.12'}
          - {name: Windows, python: '3.12'}
    steps: []
"""

TWO_DYNAMIC = """\
jobs:
  a:
    name: ${{ matrix.x }}
    steps: []
  b:
    name: ${{ matrix.y }}
    steps: []
"""


class TestDynamicJobNames:
    """`name: ${{ matrix.python }}` yields runtime names like `3.10` that no static
    analysis can predict. Matching by elimination is safe only when unambiguous."""

    def test_pure_expression_name_is_flagged_dynamic(self):
        wf = parse_workflow("ci.yml", DYNAMIC_NAME)
        assert wf.jobs["tests"].has_dynamic_name

    def test_partially_static_name_is_not_dynamic(self):
        wf = parse_workflow("ci.yml",
                            'jobs:\n  t:\n    name: test ${{ matrix.os }}\n    steps: []\n')
        assert not wf.jobs["t"].has_dynamic_name

    def test_sole_dynamic_job_absorbs_unmatched_observations(self):
        wf = parse_workflow("ci.yml", DYNAMIC_NAME)
        for observed in ("3.12", "Windows", "PyPy", "Minimum Versions"):
            assert wf.job_for_runtime_name(observed, observed).key == "tests"

    def test_two_dynamic_jobs_refuse_to_guess(self):
        """Attributing one job's timings to another would corrupt the DAG silently."""
        wf = parse_workflow("ci.yml", TWO_DYNAMIC)
        assert wf.job_for_runtime_name("3.12", "3.12") is None

    def test_exact_match_still_wins_over_the_dynamic_fallback(self):
        wf = parse_workflow("ci.yml", DYNAMIC_NAME + "  lint:\n    steps: []\n")
        assert wf.job_for_runtime_name("lint", "lint").key == "lint"


class TestScalarAndMalformedFieldCoercion:
    """YAML parses unquoted numbers/booleans as non-str scalars, and malformed files
    can pass non-mapping `with:` blocks; neither may crash parsing or detectors."""

    def test_scalar_job_and_step_names_coerce_to_strings(self):
        yml = (
            "name: 2026\n"
            "on: push\n"
            "jobs:\n"
            "  py:\n"
            "    name: 3.12\n"
            "    steps:\n"
            "      - name: 1\n"
            "        run: true\n"
            "  dep:\n"
            "    name: false\n"
            "    needs: [py]\n"
            "    steps:\n"
            "      - run: pytest\n"
        )
        from cadence.detectors.cache import install_step
        from cadence.detectors.context import step_runtime_name
        from cadence.detectors.serialization import independence_verdict

        wf = parse_workflow("ci.yml", yml)
        assert wf.parse_error is None
        assert wf.name == "2026"
        assert wf.jobs["py"].name == "3.12"
        assert wf.jobs["dep"].name == "false"
        assert not wf.jobs["py"].has_dynamic_name
        assert wf.job_for_runtime_name("3.12", "3.12") is wf.jobs["py"]
        assert wf.job_for_runtime_name("false", "false") is wf.jobs["dep"]

        s0 = wf.jobs["py"].steps[0]
        assert s0.name == "1"
        assert s0.run == "true"
        assert step_runtime_name(s0) == "1"
        assert install_step(wf.jobs["py"]) is None
        assert independence_verdict(wf.jobs["dep"], wf.jobs["py"], "py").independent

    def test_non_mapping_with_and_invalid_uses_do_not_crash_workflow_or_composite(self):
        from cadence.actions import ActionManifest
        from cadence.detectors.context import step_runtime_name

        yml = (
            "on: true\n"
            "jobs:\n"
            "  build:\n"
            "    name: [a, b]\n"
            "    uses: true\n"
            "    services:\n"
            "      5432:\n"
            "        image: postgres\n"
            "    steps:\n"
            "      - uses: actions/checkout@v4\n"
            "        with: bad\n"
            "      - uses: [not, a, string]\n"
            "        with: [1, 2]\n"
            "      - run: {bad: 1}\n"
            "        with:\n"
            "          1: true\n"
        )
        wf = parse_workflow("ci.yml", yml)
        assert wf.parse_error is None
        assert wf.on is None
        job = wf.jobs["build"]
        assert job.name is None
        assert job.uses is None
        assert job.services == ["5432"]
        assert job.steps[0].with_ == {}
        assert job.steps[1].uses is None
        assert job.steps[1].action is None
        assert job.steps[1].with_ == {}
        assert job.steps[2].run is None
        assert job.steps[2].with_ == {"1": True}
        assert step_runtime_name(job.steps[2]) is None

        manifest = ActionManifest.from_text(
            "runs:\n  using: composite\n  steps:\n    - uses: true\n      with: bad\n"
        )
        assert manifest.is_composite
        assert len(manifest.steps) == 1
        assert manifest.steps[0].uses is None
        assert manifest.steps[0].with_ == {}

