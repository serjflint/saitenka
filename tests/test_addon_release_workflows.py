import json
import re
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
CACHE_ACTION = "actions/cache@27d5ce7f107fe9357f9df03efb73ab90386fccae"  # v5.0.5


def _named_step(workflow: dict, job: str, name: str) -> dict:
    return next(step for step in workflow["jobs"][job]["steps"] if step.get("name") == name)


@pytest.mark.parametrize(
    ("job", "provider", "gil"), [("tests", "system", "1"), ("tests-ft", "bundle", "0")]
)
def test_native_test_matrix_provisions_and_checks_selected_runtime(job, provider, gil):
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    matrix = workflow["jobs"][job]
    steps = matrix["steps"]
    preflight = _named_step(workflow, job, "Native render preflight")
    preflight_index = steps.index(preflight)
    setup = "\n".join(step.get("run", "") for step in steps[:preflight_index])

    assert matrix["env"]["LIBASSLITE_BUNDLE"] == ("0" if provider == "system" else "1")
    assert (
        "install -y libmecab-dev libass9"
        if provider == "system"
        else "--only-binary libasslite-bundle"
    ) in setup
    assert "uv sync --locked --extra full --no-default-groups --group test" in setup
    assert (
        preflight["run"]
        == f"uv run --no-sync python tools/preflight_libass.py --provider {provider}"
    )
    assert preflight["env"]["PYTHON_GIL"] == gil
    assert not preflight.get("continue-on-error", False)
    assert not preflight.get("if")
    assert any("pytest" in step.get("run", "") for step in steps[preflight_index + 1 :])


def test_libasslite_release_versions_stay_coherent() -> None:
    wrapper = tomllib.loads((ROOT / "libasslite" / "pyproject.toml").read_text(encoding="utf-8"))
    bundle = tomllib.loads(
        (ROOT / "libasslite-bundle" / "pyproject.toml").read_text(encoding="utf-8")
    )
    root = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    vcpkg = json.loads((ROOT / "libasslite-bundle" / "vcpkg.json").read_text(encoding="utf-8"))
    wrapper_version = wrapper["project"]["version"]
    bundle_version = bundle["project"]["version"]

    assert bundle["project"]["dependencies"] == [f"libasslite=={wrapper_version}"]
    assert vcpkg["version-string"] == bundle_version
    assert root["project"]["optional-dependencies"]["subtitle-geometry"] == [
        f"libasslite=={wrapper_version}"
    ]
    assert root["project"]["optional-dependencies"]["subtitle-geometry-bundle"] == [
        "saitenka[subtitle-geometry]",
        f"libasslite-bundle=={bundle_version}",
    ]


@pytest.mark.parametrize(
    ("workflow_name", "project", "tag_prefix", "artifact"),
    [
        (
            "ankiconnect-client-release.yml",
            "ankiconnect-client",
            "ankiconnect-client-v",
            "ankiconnect-client-dist",
        ),
    ],
)
def test_addon_manual_release_is_testpypi_only(
    workflow_name: str,
    project: str,
    tag_prefix: str,
    artifact: str,
) -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / workflow_name).read_text(encoding="utf-8")
    )
    triggers = workflow[True]  # PyYAML 1.1 parses the unquoted Actions key ``on`` as true.
    jobs = workflow["jobs"]
    testpypi = jobs["testpypi"]
    production = jobs["pypi"]
    publish = testpypi["steps"][-1]

    assert triggers["workflow_dispatch"] is None
    assert testpypi["if"] == "github.event_name == 'workflow_dispatch'"
    assert testpypi["environment"]["name"] == "testpypi"
    assert testpypi["environment"]["url"] == f"https://test.pypi.org/p/{project}"
    assert testpypi["steps"][0]["with"]["name"] == artifact
    assert publish["with"]["repository-url"] == "https://test.pypi.org/legacy/"
    assert publish["with"]["skip-existing"] is True
    assert production["if"] == (
        f"github.event_name == 'push' && startsWith(github.ref, 'refs/tags/{tag_prefix}')"
    )
    assert production["environment"]["name"] == "pypi"
    assert "repository-url" not in production["steps"][-1].get("with", {})


def test_libasslite_bundle_manual_release_is_testpypi_only() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "libasslite-bundle-release.yml").read_text(
            encoding="utf-8"
        )
    )
    triggers = workflow[True]
    jobs = workflow["jobs"]
    testpypi = jobs["testpypi"]
    production = jobs["pypi"]
    upload = testpypi["steps"][-1]["with"]

    assert triggers["workflow_dispatch"] is None
    assert testpypi["if"] == "github.event_name == 'workflow_dispatch'"
    assert testpypi["environment"] == {
        "name": "testpypi",
        "url": "https://test.pypi.org/p/libasslite-bundle",
    }
    assert upload["repository-url"] == "https://test.pypi.org/legacy/"
    assert upload["skip-existing"] is True
    assert production["if"] == (
        "github.event_name == 'push' && startsWith(github.ref, 'refs/tags/libasslite-bundle-v')"
    )
    assert production["environment"] == {
        "name": "pypi",
        "url": "https://pypi.org/p/libasslite-bundle",
    }
    assert "repository-url" not in production["steps"][-1]["with"]


def test_libasslite_bundle_source_release_has_explicit_repository_context() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "libasslite-bundle-release.yml").read_text(
            encoding="utf-8"
        )
    )

    assert workflow["jobs"]["sources"]["env"]["GH_REPO"] == "${{ github.repository }}"


def test_libasslite_macos_smoke_uses_runner_homebrew_prefix() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "libasslite-release.yml").read_text(encoding="utf-8")
    )
    install = next(
        step
        for step in workflow["jobs"]["smoke"]["steps"]
        if step.get("name") == "Install libass (macOS)"
    )

    assert install["run"].splitlines() == [
        "brew install libass",
        'echo "LIBASSLITE_LIBRARY=$(brew --prefix libass)/lib/libass.dylib" >> "$GITHUB_ENV"',
    ]


def test_libasslite_releases_allow_only_supported_macos_arm64() -> None:
    wrapper = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "libasslite-release.yml").read_text(encoding="utf-8")
    )
    bundle = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "libasslite-bundle-release.yml").read_text(
            encoding="utf-8"
        )
    )

    assert wrapper["jobs"]["native"]["strategy"]["matrix"]["os"] == [
        "macos-latest",
        "windows-latest",
    ]
    assert [
        row
        for row in wrapper["jobs"]["smoke"]["strategy"]["matrix"]["include"]
        if row["os"].startswith("macos-")
    ] == [
        {"os": "macos-latest", "py": "3.13", "artifact": "wheels-macos-latest-3.13"},
        {"os": "macos-latest", "py": "3.14t", "artifact": "wheels-macos-latest-3.14t"},
        {"os": "macos-latest", "py": "3.15t", "artifact": "wheels-macos-latest-3.15t"},
    ]
    assert [
        row
        for row in bundle["jobs"]["build"]["strategy"]["matrix"]["include"]
        if row["name"].startswith("macos-")
    ] == [
        {
            "name": "macos-arm64",
            "runner": "macos-latest",
            "triplet": "arm64-osx-saitenka",
            "tag": "macosx_11_0_arm64",
            "repair": "delocate",
            "target": "11.0",
        }
    ]


def test_bundle_release_caches_only_pinned_source_downloads() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "libasslite-bundle-release.yml").read_text(
            encoding="utf-8"
        )
    )

    cache = _named_step(workflow, "build", "Cache vcpkg source downloads")

    assert cache["uses"] == CACHE_ACTION
    assert cache["with"] == {
        "path": ".vcpkg/downloads",
        "key": (
            "bundle-vcpkg-downloads-${{ runner.os }}-${{ matrix.triplet }}-"
            "${{ env.VCPKG_REF }}-${{ hashFiles('libasslite-bundle/vcpkg.json', "
            "'libasslite-bundle/ports/**', 'libasslite-bundle/triplets/**') }}"
        ),
    }


#: Contexts GitHub allows in `jobs.<id>.env`. `runner` is NOT among them — it only exists once a
#: runner is assigned, i.e. from the steps down.
_JOB_ENV_CONTEXTS = ("github", "needs", "strategy", "matrix", "vars", "inputs")


def _job_env_context_uses() -> list[tuple[str, str, str, str]]:
    """Every `(workflow, job, var, expression)` whose job-level env reads an unavailable context."""
    return [
        (path.name, job_name, var, context)
        for path in sorted((ROOT / ".github" / "workflows").glob("*.yml"))
        for job_name, job in (
            yaml.safe_load(path.read_text(encoding="utf-8")).get("jobs") or {}
        ).items()
        for var, value in ((job or {}).get("env") or {}).items()
        for context in re.findall(r"\$\{\{\s*([a-zA-Z_]+)\.", str(value))
        if context not in _JOB_ENV_CONTEXTS
    ]


def test_no_job_level_env_uses_the_runner_context() -> None:
    """A context GitHub does not offer in `jobs.<id>.env` is a workflow VALIDATION error: the run
    fails at startup with zero jobs, carries no error of its own, and the workflow is listed under
    its filename instead of its `name:`. `ci.yml` and `libasslite-release.yml` both carried
    `${{ runner.temp }}` there from 2026-08-16 until 2026-08-22 — six days in which the main gate
    silently did not run at all, and a release tag could not build.

    Checked across every workflow, not the two that broke: the failure is invisible in review and
    the cost of finding it again is a dead CI nobody notices.
    """
    assert _job_env_context_uses() == []


def test_the_job_env_context_check_can_fail(tmp_path: Path, monkeypatch) -> None:
    """Negative control: the scan above is worthless if it cannot see the exact defect it exists
    for, and a glob that silently matches nothing looks identical to a clean tree."""
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "broken.yml").write_text(
        "name: broken\non: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n"
        "    env:\n      TMP: ${{ runner.temp }}/x\n    steps:\n      - run: 'true'\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)

    assert _job_env_context_uses() == [("broken.yml", "build", "TMP", "runner")]


def test_every_evidence_file_a_libasslite_step_writes_is_uploaded() -> None:
    """An artifact list is exact paths, not a glob, so a tool that starts writing a new evidence
    file just stops being collected — silently, and only noticed when a failure needs it. The
    shadow-prototype benchmark writes `<output>-libass.log`, which is where a native abort's
    message lands: the `finally` that would echo it never runs when the process is killed.
    """
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    )
    steps = workflow["jobs"]["libasslite"]["steps"]
    uploaded = {
        line.strip()
        for step in steps
        if "upload-artifact" in str(step.get("uses", ""))
        for line in str(step["with"]["path"]).splitlines()
        if line.strip()
    }

    assert "libasslite/native-subtitle-integration-libass.log" in uploaded, (
        "the benchmark redirects fd 2 here; unlisted, a native abort's message is never collected"
    )
    assert "libasslite/native-subtitle-integration.json" in uploaded, (
        "the console prints a verdict now — the samples behind it live only in this artifact"
    )


def test_windows_libass_jobs_cache_downloads_by_allowlisted_vcpkg_revision() -> None:
    observed = []
    for workflow_name, job in [("ci.yml", "libasslite"), ("libasslite-release.yml", "smoke")]:
        workflow = yaml.safe_load(
            (ROOT / ".github" / "workflows" / workflow_name).read_text(encoding="utf-8")
        )
        revision = _named_step(workflow, job, "Resolve hosted vcpkg revision")
        cache = _named_step(workflow, job, "Cache vcpkg source downloads")
        observed.append(
            {
                "workflow": workflow_name,
                # Exported from the step, not declared in the job's `env` — see
                # `test_no_job_level_env_uses_the_runner_context` for why that is not optional.
                "downloads_exported": 'VCPKG_DOWNLOADS=$downloads" | Out-File $env:GITHUB_ENV'
                in revision["run"],
                "downloads_from_runner_temp": "$env:RUNNER_TEMP/vcpkg-downloads" in revision["run"],
                "downloads_initialized": "New-Item -ItemType Directory -Force" in revision["run"],
                "revision_if": revision["if"],
                "revision_allowlisted": "^[0-9a-f]{40}$" in revision["run"],
                "cache_if": cache["if"],
                "cache_action": cache["uses"],
                "cache_inputs": cache["with"],
            }
        )

    expected = {
        "downloads_exported": True,
        "downloads_from_runner_temp": True,
        "downloads_initialized": True,
        "revision_if": "runner.os == 'Windows'",
        "revision_allowlisted": True,
        "cache_if": "runner.os == 'Windows'",
        "cache_action": CACHE_ACTION,
        "cache_inputs": {
            "path": "${{ runner.temp }}/vcpkg-downloads",
            "key": (
                "vcpkg-downloads-${{ runner.os }}-${{ runner.arch }}-"
                "${{ steps.vcpkg-revision.outputs.revision }}"
            ),
        },
    }
    assert observed == [
        {"workflow": "ci.yml", **expected},
        {"workflow": "libasslite-release.yml", **expected},
    ]


@pytest.mark.parametrize(
    "project", ["", "deinflect", "taffylite", "resvglite", "libasslite-bundle"]
)
def test_production_effects_require_a_push_of_the_package_tag(project):
    prefix = f"{project}-" if project else ""
    workflow = yaml.safe_load((ROOT / ".github/workflows" / f"{prefix}release.yml").read_text())
    jobs = workflow["jobs"]
    tag = f"{prefix}v"
    assert workflow[True]["push"]["tags"] == [f"{tag}*"]
    required = f"github.event_name == 'push' && startsWith(github.ref, 'refs/tags/{tag}')"
    assert jobs["pypi"]["if"] == required
    assert jobs["testpypi"]["if"] == "github.event_name == 'workflow_dispatch'"
    if not project:
        assert jobs["github-release"]["if"] == required
        assert jobs["github-release"]["needs"] == jobs["pypi"]["needs"] == "build"
    if project == "libasslite-bundle":
        assert jobs["sources"]["steps"][-1]["if"] == required
        assert "sources" in jobs["pypi"]["needs"]
        assert "sources" in jobs["testpypi"]["needs"]


@pytest.mark.parametrize(
    "project", ["", "deinflect", "resvglite", "taffylite", "ankiconnect-client"]
)
def test_release_checks_built_version_before_upload(project):
    prefix = f"{project}-" if project else ""
    workflow = yaml.safe_load((ROOT / ".github/workflows" / f"{prefix}release.yml").read_text())
    job = "build" if project in {"", "deinflect", "ankiconnect-client"} else "pypi"
    steps = workflow["jobs"][job]["steps"]
    check = _named_step(workflow, job, "Verify release artifacts")
    assert check["run"] == f"uv run tools/verify_release.py {project or '.'}"
    assert "if" not in check
    if job == "pypi":
        assert _named_step(workflow, "testpypi", "Verify release artifacts") == check
    assert steps[-2] == check
    assert "uses" in steps[-1]


@pytest.mark.parametrize(
    ("project", "producers", "consumers"),
    [
        ("libasslite", {"linux", "native", "sdist"}, ["publish"]),
        ("libasslite-bundle", {"build", "sdist"}, ["pypi", "sources"]),
    ],
)
def test_native_release_verifies_the_published_distributions(project, producers, consumers):
    workflow = yaml.safe_load((ROOT / ".github/workflows" / f"{project}-release.yml").read_text())
    jobs = workflow["jobs"]
    verify = jobs["verify-tag"]
    assert set(verify["needs"]) == producers
    for consumer in consumers:
        assert "verify-tag" in jobs[consumer]["needs"]
    check = _named_step(workflow, "verify-tag", "Verify release artifacts")
    assert check["run"] == f"uv run tools/verify_release.py {project}"
    assert check.get("if") == (
        "github.event_name != 'pull_request'" if project == "libasslite-bundle" else None
    )
    steps = verify["steps"]
    download = steps[steps.index(check) - 1]
    assert download["uses"].startswith("actions/download-artifact@")
    assert download.get("if") == check.get("if")
    published = jobs[consumers[0]]["steps"][0]["with"]
    assert download["with"] == {**published, "path": "dist-pypi"}


@pytest.mark.parametrize(
    "mismatch", [None, "tag", "wheel", "sdist", "crate", "package", "branch", "branch-wheel"]
)
def test_release_accepts_equivalent_rc_versions_but_rejects_mixed_artifacts(
    tmp_path, monkeypatch, mismatch
):
    import runpy

    monkeypatch.chdir(tmp_path)
    project = tmp_path / "resvglite"
    project.mkdir()
    dist = tmp_path / "dist-pypi"
    dist.mkdir()

    def version(source):
        return "2.0.0" if source == (mismatch or "").removeprefix("branch-") else "1.0.0rc1"

    (project / "pyproject.toml").write_text('[project]\nname="resvglite"\nversion="1.0.0rc1"')
    (project / "Cargo.toml").write_text(f'[package]\nversion="{version("crate")}"')
    name = "other" if mismatch == "package" else "resvglite"
    (dist / f"{name}-{version('wheel')}-py3-none-any.whl").touch()
    (dist / f"resvglite-{version('sdist')}.tar.gz").touch()
    monkeypatch.setenv(
        "GITHUB_REF_NAME", "resvglite-v2.0.0" if mismatch == "tag" else "resvglite-v1.0.0-rc1"
    )
    if mismatch in {"branch", "branch-wheel"}:
        monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
        monkeypatch.setenv("GITHUB_REF_TYPE", "branch")
        monkeypatch.setenv("GITHUB_REF_NAME", "main")
    else:
        monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
        monkeypatch.setenv("GITHUB_REF_TYPE", "tag")
    script = str(ROOT / "tools/verify_release.py")
    monkeypatch.setattr(sys, "argv", [script, "resvglite"])
    if mismatch and mismatch != "branch":
        with pytest.raises(ValueError, match="resvglite-v"):
            runpy.run_path(script, run_name="__main__")
    else:
        runpy.run_path(script, run_name="__main__")


@pytest.mark.parametrize("tag", ["v1.0.0rc1", "vv1.0.0-rc1", "v1.0.0.0-rc1"])
def test_core_release_requires_hyphenated_candidate_tag(tmp_path, monkeypatch, tag):
    import runpy

    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project]\nname="saitenka"\nversion="1.0.0rc1"')
    monkeypatch.setenv("GITHUB_REF_NAME", tag)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    script = str(ROOT / "tools/verify_release.py")
    monkeypatch.setattr(sys, "argv", [script, "."])
    with pytest.raises(ValueError, match=r"disagrees with v1\.0\.0-rc1"):
        runpy.run_path(script, run_name="__main__")
