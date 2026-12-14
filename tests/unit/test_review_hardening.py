"""End-to-end review hardening regression tests (P0-1 through P1-8).

Covers every defect identified in the independent end-to-end review:
- P0-1: Silent omission of stored procedures above module_chunk with table_model = true.
- P0-2: ALREADY_PAST promotion proof requiring exact (release_seq, manifest_sha256, tool_digest) ok run.
- P0-3: Fail-closed approval and self-review enforcement in config, runner, and stage.yml audit.
- P1-2: External-table catalog query column names against Microsoft SQL Server / Azure SQL metadata.
- P1-3: Separate-identity security deploy release binding and approved security_plan_sha256 verification.
- P1-5 & P1-6: Immutable-release-safe evidence modes (artifact, branch, release) and multi-target retry
  completeness across attempts without dropping or relabelling earlier-attempt reports.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from azsqlcd import (
    catalog_tables,
    config,
    onboard,
    plan,
    release,
    runner,
    state,
    tables,
)
from azsqlcd.errors import Exit, ToolError
from azsqlcd.session import AccessToken
from support.fake_database import FakeDatabase


class _Tokens:
    def get(self) -> AccessToken:
        return AccessToken("fake-token", int((datetime.now(UTC) + timedelta(hours=1)).timestamp()))


REPO = Path(__file__).resolve().parents[2]
STAGE_YML = REPO / ".github" / "workflows" / "stage.yml"
TOOL_DIGEST_A = "1" * 64
TOOL_DIGEST_B = "2" * 64
AUDIT_UNAPPROVED = runner.Audit(triggering_actor="dev-1", ci_actor="ci", ci_run_url="https://ci.example/1")
AUDIT_APPROVED = runner.Audit(
    approved_by="dba-1",
    triggering_actor="dev-1",
    ci_actor="ci",
    ci_run_url="https://ci.example/1",
)
AUDIT_SELF = runner.Audit(
    approved_by="dev-1",
    triggering_actor="DEV-1",
    ci_actor="ci",
    ci_run_url="https://ci.example/1",
)
AUDIT_SELF_PLUS_DBA = runner.Audit(
    approved_by="dev-1,dba-2",
    triggering_actor="dev-1",
    ci_actor="ci",
    ci_run_url="https://ci.example/1",
)

needs_bash = pytest.mark.skipif(sys.platform == "win32", reason="workflow shell steps need bash")
needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="jq is not installed")


def _toml(
    *,
    table_model: bool = True,
    module_chunk: int = 100,
    gated: bool = False,
    require_approval: bool = False,
    prevent_self_review: bool = False,
    security_mode: str | None = None,
) -> str:
    sec_ident = 'sec_dev = "00000000-0000-0000-0000-000000000003"\n' if security_mode else ""
    sec_env = 'security_identity = "sec_dev"\n' if security_mode else ""
    sec_block = f'\n[security]\nenabled = true\nmode = "{security_mode}"\n' if security_mode else ""
    req_line = f"require_approval = {'true' if require_approval else 'false'}\n" if require_approval else ""
    self_line = (
        f"prevent_self_review = {'true' if prevent_self_review else 'false'}\n" if prevent_self_review else ""
    )
    return (
        "[project]\n"
        'name = "sales"\n'
        'tenant_id = "00000000-0000-0000-0000-000000000000"\n'
        f"table_model = {'true' if table_model else 'false'}\n"
        f"module_chunk = {module_chunk}\n"
        "min_token_minutes = 20\n\n"
        "[identities]\n"
        'plan_id = "00000000-0000-0000-0000-000000000001"\n'
        'deploy_id = "00000000-0000-0000-0000-000000000002"\n'
        f"{sec_ident}\n"
        "[env.prod]\n"
        'plan_identity = "plan_id"\n'
        'deploy_identity = "deploy_id"\n'
        f"{sec_env}"
        'drift = "block"\n'
        "lock_timeout_ms = 30000\n"
        "applock_wait_s = 600\n"
        "job_timeout_minutes = 120\n"
        f"gated = {'true' if gated else 'false'}\n"
        f"{req_line}{self_line}"
        'targets = [{ id = "sales-prod", server = "fake-server.database.windows.net", '
        'database = "sales" }]\n'
        f"{sec_block}"
    )


def _bundle(
    files: dict[str, str],
    *,
    seq: int = 1,
    commit: str | None = None,
    chain_added_in: dict[str, int] | None = None,
) -> release.Bundle:
    raw = {k: v.encode("utf-8") for k, v in files.items()}
    sha = commit or f"{seq:040x}"
    manifest = release.Manifest(
        commit=sha,
        release_seq=seq,
        files=tuple((k, hashlib.sha256(v).hexdigest()) for k, v in sorted(raw.items())),
        chain_added_in=dict(chain_added_in or {}),
    )
    return release.Bundle(manifest=manifest, files=raw)


def _stage_step(job_id: str, step_id: str) -> str:
    doc = yaml.safe_load(STAGE_YML.read_text(encoding="utf-8"))
    (step,) = [s for s in doc["jobs"][job_id]["steps"] if s.get("id") == step_id]
    return str(step["run"])


def _run_bash(
    script: str,
    tmp_path: Path,
    env: dict[str, str],
    fakes: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (fakes or {}).items():
        tool = bin_dir / name
        tool.write_text(body, encoding="utf-8")
        tool.chmod(0o755)
    script_path = tmp_path / "step.sh"
    script_path.write_text(script, encoding="utf-8")
    full_env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "LOG": str(tmp_path / "log.txt"),
        "GITHUB_OUTPUT": str(tmp_path / "output.txt"),
        "GITHUB_REPOSITORY": "akaalholdings/db-sales",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_RUN_ID": "900",
        "GITHUB_RUN_ATTEMPT": "2",
        "RUNNER_TEMP": str(tmp_path),
        **env,
    }
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", str(script_path)],
        cwd=tmp_path,
        env=full_env,
        capture_output=True,
        text=True,
        check=False,
    )


# --------------------------------------------------------------------------- P0-1: Silent module drop


@pytest.mark.parametrize("proc_count, expected_units", [(100, 1), (101, 2), (201, 3)])
def test_p0_1_first_converge_with_table_model_preserves_every_module_chunk(
    proc_count: int, expected_units: int
):
    """Exact reproduction of the review P0: 100, 101 and 201 procedures with table_model = true
    and module_chunk = 100 during initial baseline overwrite converge."""
    toml_text = _toml(table_model=True, module_chunk=100, gated=False)
    cfg = config.load_config(toml_text)
    db = FakeDatabase("sales", setup_sql=state.setup_sql(cfg, "prod", "sales-prod"))
    db.out_of_band("CREATE SCHEMA [sales];")

    files: dict[str, str] = {
        "azsqlcd.toml": toml_text,
        "migrations/migrations.sum": "azsqlcd-sum 1\n",
        "schema/schemas/sales.sql": "CREATE SCHEMA [sales];\n",
    }
    ack_keys: list[str] = []
    for i in range(1, proc_count + 1):
        name = f"usp_item_{i:03d}"
        # Existing procedure in DB differs from repo text so initial converge must overwrite all of them.
        db.out_of_band(f"CREATE PROCEDURE [sales].[{name}] AS BEGIN SELECT {i}; END;\n")
        files[f"schema/procedures/sales.{name}.sql"] = (
            f"CREATE OR ALTER PROCEDURE [sales].[{name}] AS BEGIN SELECT {i + 1000}; END;\n"
        )
        ack_keys.append(f"PROCEDURE:[sales].[{name}]")

    files["onboarding/prod/overwrite-ack.toml"] = (
        "modules = [\n" + "".join(f'  "{k}",\n' for k in sorted(ack_keys)) + "]\n"
    )
    b = _bundle(files, seq=1)
    hooks = tables.Hooks(b, cfg, env="prod")

    # Baseline the existing database (table_model = true).
    with contextlib.closing(db.session()) as session:
        onboard.baseline(
            session,
            b,
            cfg,
            "prod",
            "sales-prod",
            report_only=False,
            confirm_database="sales",
            tool_version="1.0.0",
            tool_digest=TOOL_DIGEST_A,
            table_hooks=hooks,
        )

    # Compute plan: EVERY procedure must be scheduled across ceil(proc_count / 100) units.
    with contextlib.closing(db.session()) as session:
        computed = plan.compute_plan(
            b,
            cfg,
            "prod",
            "sales-prod",
            session,
            tool_version="1.0.0",
            tool_digest=TOOL_DIGEST_A,
            table_hooks=hooks,
        )
    scheduled_keys = [
        step.object_key
        for unit in computed.units
        for step in unit.steps
        if step.kind == "deploy_module" and step.object_key is not None
    ]
    assert len(computed.units) == expected_units
    assert len(scheduled_keys) == proc_count
    assert set(scheduled_keys) == set(ack_keys)

    # Deploy all chunks on FakeDatabase.
    report = runner.deploy(
        b,
        cfg,
        "prod",
        "sales-prod",
        session_factory=db.session,
        token_provider=_Tokens(),
        expect_plan=None,
        inline_plan=True,
        tool_version="1.0.0",
        tool_digest=TOOL_DIGEST_A,
        audit=AUDIT_UNAPPROVED,
        table_hooks=hooks,
    )
    assert report.exit_code == 0
    assert len(report.modules_deployed) == proc_count
    assert db.unknown == []

    # Every procedure in the database must now hold the new body (i + 1000).
    for i in range(1, proc_count + 1):
        mod = db.module(f"PROCEDURE:[sales].[usp_item_{i:03d}]")
        assert mod is not None
        assert f"SELECT {i + 1000};" in mod.definition

    # Subsequent plan MUST be a clean NOOP with zero pending work.
    with contextlib.closing(db.session()) as session:
        after = plan.compute_plan(
            b,
            cfg,
            "prod",
            "sales-prod",
            session,
            tool_version="1.0.0",
            tool_digest=TOOL_DIGEST_A,
            table_hooks=hooks,
        )
    assert after.outcome == plan.NOOP
    assert after.pending is False
    assert after.units == ()


def test_p0_1_plan_completeness_invariant_raises_tool_defect():
    """Defense-in-depth: omitting a planned module from units raises TOOL_DEFECT (exit 22)."""
    change = plan.ModuleChange(
        key="PROCEDURE:[dbo].[usp_missing]",
        path="schema/procedures/dbo.usp_missing.sql",
        checksum="a" * 64,
        action="create",
    )
    work = plan.Work(
        outcome=plan.WORK,
        pending=(),
        applied=(),
        module_changes=(change,),
        drops=(),
        warnings=(),
    )
    with pytest.raises(ToolError) as err:
        plan.verify_plan_completeness(work, ())
    assert err.value.exit_code == Exit.REFUSED
    assert err.value.reason_code == "TOOL_DEFECT"


# --------------------------------------------------------------------------- P0-2: ALREADY_PAST proof


def test_p0_2_already_past_requires_exact_release_and_tool_digest_for_promotion(tmp_path: Path):
    """If r8 reached preprod without r7 ever running there, planning r7 marks exact_release_applied=False
    and both stage.yml gate and ungated verify_promotion block promotion. Once r7 itself ran ok with the
    exact manifest digest and tool digest before r8, exact_release_applied=True and promotion passes."""
    toml_text = _toml(table_model=False, gated=False)
    cfg = config.load_config(toml_text)
    base_files = {"azsqlcd.toml": toml_text, "migrations/migrations.sum": "azsqlcd-sum 1\n"}

    b7 = _bundle(
        {
            **base_files,
            "schema/procedures/dbo.usp_a.sql": "CREATE OR ALTER PROCEDURE [dbo].[usp_a] AS SELECT 7;\n",
        },
        seq=7,
    )
    b8 = _bundle(
        {
            **base_files,
            "schema/procedures/dbo.usp_a.sql": "CREATE OR ALTER PROCEDURE [dbo].[usp_a] AS SELECT 8;\n",
        },
        seq=8,
    )

    # Case 1: r8 deployed directly to target WITHOUT r7 ever running there.
    db_skipped = FakeDatabase("sales", setup_sql=state.setup_sql(cfg, "prod", "sales-prod"))
    runner.deploy(
        b8,
        cfg,
        "prod",
        "sales-prod",
        session_factory=db_skipped.session,
        token_provider=_Tokens(),
        expect_plan=None,
        inline_plan=True,
        tool_version="1.0.0",
        tool_digest=TOOL_DIGEST_A,
        audit=AUDIT_UNAPPROVED,
    )
    with contextlib.closing(db_skipped.session()) as s:
        plan_unproven = plan.compute_plan(
            b7, cfg, "prod", "sales-prod", s, tool_version="1.0.0", tool_digest=TOOL_DIGEST_A
        )
    assert plan_unproven.outcome == plan.ALREADY_PAST
    assert plan_unproven.pending is False
    assert plan_unproven.exact_release_applied is False
    assert any("EXACT_RELEASE_NOT_PROVEN" in note for note in plan_unproven.notes)

    # Case 2: r7 deployed ok with TOOL_DIGEST_A, THEN r8 deployed ok.
    db_proven = FakeDatabase("sales", setup_sql=state.setup_sql(cfg, "prod", "sales-prod"))
    for b in (b7, b8):
        runner.deploy(
            b,
            cfg,
            "prod",
            "sales-prod",
            session_factory=db_proven.session,
            token_provider=_Tokens(),
            expect_plan=None,
            inline_plan=True,
            tool_version="1.0.0",
            tool_digest=TOOL_DIGEST_A,
            audit=AUDIT_UNAPPROVED,
        )
    with contextlib.closing(db_proven.session()) as s:
        plan_proven = plan.compute_plan(
            b7, cfg, "prod", "sales-prod", s, tool_version="1.0.0", tool_digest=TOOL_DIGEST_A
        )
    assert plan_proven.outcome == plan.ALREADY_PAST
    assert plan_proven.exact_release_applied is True
    assert not any("EXACT_RELEASE_NOT_PROVEN" in note for note in plan_proven.notes)

    # Case 3: r7 ran ok under TOOL_DIGEST_A, but promotion runs under a DIFFERENT tool revision TOOL_DIGEST_B.
    with contextlib.closing(db_proven.session()) as s:
        plan_wrong_tool = plan.compute_plan(
            b7, cfg, "prod", "sales-prod", s, tool_version="1.0.0", tool_digest=TOOL_DIGEST_B
        )
    assert plan_wrong_tool.outcome == plan.ALREADY_PAST
    assert plan_wrong_tool.exact_release_applied is False

    # Case 4: Verify stage.yml gate and ungated verify_promotion enforce exact_release_applied.
    if sys.platform != "win32" and shutil.which("jq") is not None:
        gate_script = _stage_step("gate", "gate")
        verify_script = _stage_step("deploy", "verify_promotion")

        # Unproven ALREADY_PAST fails gate on both check-only=true and check-only=false.
        for check_only in ("false", "true"):
            d = tmp_path / f"unproven-{check_only}"
            pdir = d / "plans" / "plan-preprod-sales-preprod"
            pdir.mkdir(parents=True)
            (pdir / "plan.json").write_text(plan_unproven.to_json(), encoding="utf-8")
            (pdir / "outcome.txt").write_text(
                "job=plan\ntarget=sales-preprod\noutcome=success\npending=false\n"
                "plan_outcome=already_past\nexact_release_applied=false\n",
                encoding="utf-8",
            )
            res = _run_bash(gate_script, d, {"ENVIRONMENT": "preprod", "CHECK_ONLY": check_only})
            assert res.returncode != 0
            assert "ALREADY_PAST" in res.stdout

        # Proven ALREADY_PAST passes gate on both check-only=true and check-only=false.
        for check_only in ("false", "true"):
            d = tmp_path / f"proven-{check_only}"
            pdir = d / "plans" / "plan-preprod-sales-preprod"
            pdir.mkdir(parents=True)
            (pdir / "plan.json").write_text(plan_proven.to_json(), encoding="utf-8")
            (pdir / "outcome.txt").write_text(
                "job=plan\ntarget=sales-preprod\noutcome=success\npending=false\n"
                "plan_outcome=already_past\nexact_release_applied=true\n",
                encoding="utf-8",
            )
            res = _run_bash(gate_script, d, {"ENVIRONMENT": "preprod", "CHECK_ONLY": check_only})
            assert res.returncode == 0, res.stdout + res.stderr

        # Ungated deploy verify_promotion blocks unproven ALREADY_PAST and allows proven ALREADY_PAST.
        v_fail = _run_bash(
            verify_script,
            tmp_path,
            {
                "ENVIRONMENT": "dev",
                "TARGET": "sales-dev",
                "PLAN_OUTCOME": "already_past",
                "EXACT_RELEASE_APPLIED": "false",
            },
        )
        assert v_fail.returncode != 0 and "ALREADY_PAST" in v_fail.stdout
        v_ok = _run_bash(
            verify_script,
            tmp_path,
            {
                "ENVIRONMENT": "dev",
                "TARGET": "sales-dev",
                "PLAN_OUTCOME": "already_past",
                "EXACT_RELEASE_APPLIED": "true",
            },
        )
        assert v_ok.returncode == 0, v_ok.stderr


# --------------------------------------------------------------------------- P0-3: Fail-closed approvals


def test_p0_3_config_rejects_invalid_approval_combinations():
    with pytest.raises(ToolError) as err1:
        config.load_config(_toml(gated=False, require_approval=True))
    assert err1.value.reason_code == "CONFIG_INVALID"

    with pytest.raises(ToolError) as err2:
        config.load_config(_toml(gated=True, require_approval=False, prevent_self_review=True))
    assert err2.value.reason_code == "CONFIG_INVALID"

    valid = config.load_config(_toml(gated=True, require_approval=True, prevent_self_review=True))
    row = config.targets_matrix(valid, "prod")[0]
    assert row["require_approval"] is True
    assert row["prevent_self_review"] is True


def test_p0_3_runner_deploy_and_security_fail_closed_without_valid_approval():
    toml_text = _toml(
        table_model=False,
        gated=True,
        require_approval=True,
        prevent_self_review=True,
        security_mode="separate_identity",
    )
    cfg = config.load_config(toml_text)
    db = FakeDatabase("sales", setup_sql=state.setup_sql(cfg, "prod", "sales-prod"))
    files = {
        "azsqlcd.toml": toml_text,
        "migrations/migrations.sum": "azsqlcd-sum 1\n",
        "schema/procedures/dbo.usp_x.sql": "CREATE OR ALTER PROCEDURE [dbo].[usp_x] AS SELECT 1;\n",
        "schema/security/roles/app_reader.sql": "CREATE ROLE [app_reader];\n",
    }
    b = _bundle(files, seq=1)
    with contextlib.closing(db.session()) as s:
        approved_plan = plan.compute_plan(
            b, cfg, "prod", "sales-prod", s, tool_version="1.0.0", tool_digest=TOOL_DIGEST_A
        )

    # Empty approver -> APPROVAL_REQUIRED (zero writes).
    with pytest.raises(runner.RunError) as r1:
        runner.deploy(
            b,
            cfg,
            "prod",
            "sales-prod",
            session_factory=db.session,
            token_provider=_Tokens(),
            expect_plan=approved_plan,
            inline_plan=False,
            tool_version="1.0.0",
            tool_digest=TOOL_DIGEST_A,
            audit=AUDIT_UNAPPROVED,
        )
    assert r1.value.exit_code == Exit.REFUSED and r1.value.reason_code == "APPROVAL_REQUIRED"
    assert db.ddl == []

    # Sole approver == triggering_actor (case-insensitive) -> SELF_APPROVAL_REFUSED.
    with pytest.raises(runner.RunError) as r2:
        runner.deploy(
            b,
            cfg,
            "prod",
            "sales-prod",
            session_factory=db.session,
            token_provider=_Tokens(),
            expect_plan=approved_plan,
            inline_plan=False,
            tool_version="1.0.0",
            tool_digest=TOOL_DIGEST_A,
            audit=AUDIT_SELF,
        )
    assert r2.value.exit_code == Exit.REFUSED and r2.value.reason_code == "SELF_APPROVAL_REFUSED"
    assert db.ddl == []

    # Independent approver present -> succeeds.
    r3 = runner.deploy(
        b,
        cfg,
        "prod",
        "sales-prod",
        session_factory=db.session,
        token_provider=_Tokens(),
        expect_plan=approved_plan,
        inline_plan=False,
        tool_version="1.0.0",
        tool_digest=TOOL_DIGEST_A,
        audit=AUDIT_SELF_PLUS_DBA,
    )
    assert r3.exit_code == 0

    # Same approval enforcement applies to deploy_security.
    with pytest.raises(runner.RunError) as rs1:
        runner.deploy_security(
            b,
            cfg,
            "prod",
            "sales-prod",
            session_factory=db.session,
            token_provider=_Tokens(),
            expect_plan=approved_plan,
            tool_version="1.0.0",
            tool_digest=TOOL_DIGEST_A,
            audit=AUDIT_UNAPPROVED,
        )
    assert rs1.value.exit_code == Exit.REFUSED and rs1.value.reason_code == "APPROVAL_REQUIRED"

    with pytest.raises(runner.RunError) as rs2:
        runner.deploy_security(
            b,
            cfg,
            "prod",
            "sales-prod",
            session_factory=db.session,
            token_provider=_Tokens(),
            expect_plan=approved_plan,
            tool_version="1.0.0",
            tool_digest=TOOL_DIGEST_A,
            audit=AUDIT_SELF,
        )
    assert rs2.value.exit_code == Exit.REFUSED and rs2.value.reason_code == "SELF_APPROVAL_REFUSED"


@needs_bash
@needs_jq
@pytest.mark.parametrize("job_id, env_name", [("deploy", "prod"), ("security", "prod-security")])
def test_p0_3_stage_audit_fails_closed_before_azure_login(tmp_path: Path, job_id: str, env_name: str):
    fake_gh = (
        "#!/bin/bash\n"
        'filter=""; prev=""\n'
        'for a in "$@"; do [ "$prev" = "--jq" ] && filter="$a"; prev="$a"; done\n'
        'jq -r "$filter" "$FAKE_API"\n'
    )
    script = _stage_step(job_id, "audit")

    # 1. No approvals + REQUIRE_APPROVAL=true -> fail.
    d1 = tmp_path / "empty"
    d1.mkdir()
    (d1 / "api.json").write_text("[]", encoding="utf-8")
    r1 = _run_bash(
        script,
        d1,
        {
            "ENVIRONMENT": env_name,
            "REQUIRE_APPROVAL": "true",
            "PREVENT_SELF_REVIEW": "false",
            "TRIGGERING_ACTOR": "dev-1",
            "FAKE_API": str(d1 / "api.json"),
        },
        {"gh": fake_gh},
    )
    assert r1.returncode != 0 and "require-approval=true" in r1.stdout

    # 2. Only triggering_actor approved (different case) + PREVENT_SELF_REVIEW=true -> fail.
    d2 = tmp_path / "self"
    d2.mkdir()
    (d2 / "api.json").write_text(
        json.dumps([{"state": "approved", "user": {"login": "Dev-1"}, "environments": [{"name": env_name}]}]),
        encoding="utf-8",
    )
    r2 = _run_bash(
        script,
        d2,
        {
            "ENVIRONMENT": env_name,
            "REQUIRE_APPROVAL": "true",
            "PREVENT_SELF_REVIEW": "true",
            "TRIGGERING_ACTOR": "dev-1",
            "FAKE_API": str(d2 / "api.json"),
        },
        {"gh": fake_gh},
    )
    assert r2.returncode != 0 and "refuses self-approval" in r2.stdout

    # 3. Triggering actor + independent DBA approved -> pass.
    d3 = tmp_path / "independent"
    d3.mkdir()
    (d3 / "api.json").write_text(
        json.dumps(
            [
                {"state": "approved", "user": {"login": "dev-1"}, "environments": [{"name": env_name}]},
                {"state": "approved", "user": {"login": "dba-2"}, "environments": [{"name": env_name}]},
            ]
        ),
        encoding="utf-8",
    )
    r3 = _run_bash(
        script,
        d3,
        {
            "ENVIRONMENT": env_name,
            "REQUIRE_APPROVAL": "true",
            "PREVENT_SELF_REVIEW": "true",
            "TRIGGERING_ACTOR": "dev-1",
            "FAKE_API": str(d3 / "api.json"),
        },
        {"gh": fake_gh},
    )
    assert r3.returncode == 0, r3.stdout + r3.stderr


@needs_bash
@needs_jq
def test_p0_3_stage_targets_agree_enforces_approval_and_evidence_mode(tmp_path: Path):
    script = _stage_step("targets", "agree")
    matrix = json.dumps(
        [
            {
                "id": "sales-prod",
                "gated": True,
                "require_approval": True,
                "prevent_self_review": True,
            }
        ]
    )
    # Matching inputs pass.
    ok = _run_bash(
        script,
        tmp_path,
        {
            "MATRIX": matrix,
            "GATED": "true",
            "REQUIRE_APPROVAL": "true",
            "PREVENT_SELF_REVIEW": "true",
            "EVIDENCE_MODE": "artifact",
        },
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr

    # Mismatched require-approval fails.
    bad_req = _run_bash(
        script,
        tmp_path,
        {
            "MATRIX": matrix,
            "GATED": "true",
            "REQUIRE_APPROVAL": "false",
            "PREVENT_SELF_REVIEW": "true",
            "EVIDENCE_MODE": "artifact",
        },
    )
    assert bad_req.returncode != 0 and "require-approval" in bad_req.stdout

    # Mismatched prevent-self-review fails.
    bad_self = _run_bash(
        script,
        tmp_path,
        {
            "MATRIX": matrix,
            "GATED": "true",
            "REQUIRE_APPROVAL": "true",
            "PREVENT_SELF_REVIEW": "false",
            "EVIDENCE_MODE": "artifact",
        },
    )
    assert bad_self.returncode != 0 and "prevent-self-review" in bad_self.stdout

    # Invalid evidence-mode fails.
    bad_ev = _run_bash(
        script,
        tmp_path,
        {
            "MATRIX": matrix,
            "GATED": "true",
            "REQUIRE_APPROVAL": "true",
            "PREVENT_SELF_REVIEW": "true",
            "EVIDENCE_MODE": "s3",
        },
    )
    assert bad_ev.returncode != 0 and "evidence-mode" in bad_ev.stdout


# --------------------------------------------------------------------------- P1-2: External-table catalog SQL


def test_p1_2_external_tables_sql_uses_valid_azure_sql_catalog_columns():
    """Verify sys.external_tables and sys.external_data_sources column names against Microsoft SQL docs."""
    full_scope = catalog_tables._Scope(True, include_extended=True)  # pyright: ignore[reportPrivateUsage]
    keyed_scope = catalog_tables._Scope(  # pyright: ignore[reportPrivateUsage]
        False, external_tables=("OBJECT_ID(N'[dbo].[ext_t]')",)
    )
    for scope in (full_scope, keyed_scope):
        sql = catalog_tables._external_tables_sql(scope)  # pyright: ignore[reportPrivateUsage]
        assert sql is not None
        assert "et.[remote_schema_name]" in sql
        assert "et.[remote_object_name]" in sql
        assert "eds.[data_source_id]" in sql
        assert "et.[schema_name]" not in sql
        assert "et.[object_name]" not in sql
        assert "eds.[data_space_id]" not in sql


# --------------------------------------------------------------------------- P1-3: Security release binding


def test_p1_3_separate_security_deploy_binds_release_order_and_approved_plan_hash():
    toml_text = _toml(
        table_model=False,
        gated=True,
        require_approval=True,
        security_mode="separate_identity",
    )
    cfg = config.load_config(toml_text)
    db = FakeDatabase("sales", setup_sql=state.setup_sql(cfg, "prod", "sales-prod"))

    files_r1 = {
        "azsqlcd.toml": toml_text,
        "migrations/migrations.sum": "azsqlcd-sum 1\n",
        "schema/procedures/dbo.usp_a.sql": "CREATE OR ALTER PROCEDURE [dbo].[usp_a] AS SELECT 1;\n",
        "schema/security/roles/app_reader.sql": "CREATE ROLE [app_reader];\n",
    }
    b1 = _bundle(files_r1, seq=1)

    with contextlib.closing(db.session()) as s:
        p1 = plan.compute_plan(
            b1, cfg, "prod", "sales-prod", s, tool_version="1.0.0", tool_digest=TOOL_DIGEST_A
        )
    assert p1.security_plan_sha256 is not None and len(p1.security_plan_sha256) == 64

    # 1. Gated security deploy without expect_plan -> SECURITY_PLAN_REQUIRED.
    with pytest.raises(runner.RunError) as r_no_plan:
        runner.deploy_security(
            b1,
            cfg,
            "prod",
            "sales-prod",
            session_factory=db.session,
            token_provider=_Tokens(),
            tool_version="1.0.0",
            tool_digest=TOOL_DIGEST_A,
            audit=AUDIT_APPROVED,
        )
    assert (
        r_no_plan.value.exit_code == Exit.REFUSED and r_no_plan.value.reason_code == "SECURITY_PLAN_REQUIRED"
    )

    # 2. Gated security deploy with inline_plan=True -> INLINE_PLAN_GATED.
    with pytest.raises(runner.RunError) as r_inline:
        runner.deploy_security(
            b1,
            cfg,
            "prod",
            "sales-prod",
            session_factory=db.session,
            token_provider=_Tokens(),
            inline_plan=True,
            tool_version="1.0.0",
            tool_digest=TOOL_DIGEST_A,
            audit=AUDIT_APPROVED,
        )
    assert r_inline.value.exit_code == Exit.REFUSED and r_inline.value.reason_code == "INLINE_PLAN_GATED"

    # 3. Ahead-of-schema security deploy (r1 schema not deployed yet) -> SECURITY_SCHEMA_PENDING.
    with pytest.raises(runner.RunError) as r_ahead:
        runner.deploy_security(
            b1,
            cfg,
            "prod",
            "sales-prod",
            session_factory=db.session,
            token_provider=_Tokens(),
            expect_plan=p1,
            tool_version="1.0.0",
            tool_digest=TOOL_DIGEST_A,
            audit=AUDIT_APPROVED,
        )
    assert r_ahead.value.exit_code == Exit.REFUSED and r_ahead.value.reason_code == "SECURITY_SCHEMA_PENDING"

    # 4. Deploy r1 schema first, then r1 security with matching expect_plan -> succeeds.
    r_schema = runner.deploy(
        b1,
        cfg,
        "prod",
        "sales-prod",
        session_factory=db.session,
        token_provider=_Tokens(),
        expect_plan=p1,
        inline_plan=False,
        tool_version="1.0.0",
        tool_digest=TOOL_DIGEST_A,
        audit=AUDIT_APPROVED,
    )
    assert r_schema.exit_code == 0

    r_sec_ok = runner.deploy_security(
        b1,
        cfg,
        "prod",
        "sales-prod",
        session_factory=db.session,
        token_provider=_Tokens(),
        expect_plan=p1,
        tool_version="1.0.0",
        tool_digest=TOOL_DIGEST_A,
        audit=AUDIT_APPROVED,
    )
    assert r_sec_ok.exit_code == 0
    assert "app_reader" in db.sec_roles

    # 5. Security-only r2 (no schema changes) with matching plan succeeds;
    #    r1 security afterwards fails with SECURITY_STALE_RELEASE.
    files_r2 = {
        **files_r1,
        "schema/security/roles/app_writer.sql": "CREATE ROLE [app_writer];\n",
    }
    b2 = _bundle(files_r2, seq=2)
    with contextlib.closing(db.session()) as s:
        p2 = plan.compute_plan(
            b2, cfg, "prod", "sales-prod", s, tool_version="1.0.0", tool_digest=TOOL_DIGEST_A
        )
    assert p2.outcome == plan.RECORD and p2.units == ()
    assert p2.security_plan_sha256 is not None

    # Out-of-band security drift between plan and deploy_security -> STALE_PLAN.
    db.out_of_band("CREATE ROLE [app_writer];")
    with pytest.raises(runner.RunError) as r_stale_plan:
        runner.deploy_security(
            b2,
            cfg,
            "prod",
            "sales-prod",
            session_factory=db.session,
            token_provider=_Tokens(),
            expect_plan=p2,
            tool_version="1.0.0",
            tool_digest=TOOL_DIGEST_A,
            audit=AUDIT_APPROVED,
        )
    assert r_stale_plan.value.exit_code == Exit.REFUSED and r_stale_plan.value.reason_code == "STALE_PLAN"

    # Drop out-of-band role, deploy r2 cleanly (security-only r2 allowed while recorded=1
    # because 0 schema work is pending).
    db.out_of_band("DROP ROLE [app_writer];")
    r_sec2 = runner.deploy_security(
        b2,
        cfg,
        "prod",
        "sales-prod",
        session_factory=db.session,
        token_provider=_Tokens(),
        expect_plan=p2,
        tool_version="1.0.0",
        tool_digest=TOOL_DIGEST_A,
        audit=AUDIT_APPROVED,
    )
    assert r_sec2.exit_code == 0 and "app_writer" in db.sec_roles

    # Advance schema recorded_release_seq to 2, then attempt r1 security -> SECURITY_STALE_RELEASE.
    with contextlib.closing(db.session()) as s:
        p2_after = plan.compute_plan(
            b2, cfg, "prod", "sales-prod", s, tool_version="1.0.0", tool_digest=TOOL_DIGEST_A
        )
    r_rec2 = runner.deploy(
        b2,
        cfg,
        "prod",
        "sales-prod",
        session_factory=db.session,
        token_provider=_Tokens(),
        expect_plan=dataclasses.replace(p2_after),
        inline_plan=False,
        tool_version="1.0.0",
        tool_digest=TOOL_DIGEST_A,
        audit=AUDIT_APPROVED,
    )
    assert r_rec2.exit_code == 0
    with pytest.raises(runner.RunError) as r_stale_rel:
        runner.deploy_security(
            b1,
            cfg,
            "prod",
            "sales-prod",
            session_factory=db.session,
            token_provider=_Tokens(),
            expect_plan=p1,
            tool_version="1.0.0",
            tool_digest=TOOL_DIGEST_A,
            audit=AUDIT_APPROVED,
        )
    assert (
        r_stale_rel.value.exit_code == Exit.REFUSED
        and r_stale_rel.value.reason_code == "SECURITY_STALE_RELEASE"
    )


# --------------------------------------------------------------------------- P1-5 & P1-6: Evidence modes


@needs_bash
@needs_jq
def test_p1_5_and_p1_6_record_branch_and_release_modes_preserve_multi_target_retries(tmp_path: Path):
    """Test evidence-mode=branch (real local bare git remote) and evidence-mode=release (dedup against
    existing release assets) across a two-target partial retry."""
    script = _stage_step("record", "attach")

    def seed_out(root: Path) -> None:
        files = {
            "out/plan-prod-uk/plan.json": '{"target":"uk"}',
            "out/plan-prod-uk/outcome.txt": "job=plan\ntarget=uk\nattempt=1\n",
            "out/report-prod-uk-a1/report.json": '{"target":"uk","attempt":1}',
            "out/report-prod-uk-a1/outcome.txt": "job=deploy\ntarget=uk\nattempt=1\n",
            "out/report-prod-eu-a1/report.json": '{"target":"eu","attempt":1}',
            "out/report-prod-eu-a1/outcome.txt": "job=deploy\ntarget=eu\nattempt=1\n",
            "out/report-prod-eu-a2/report.json": '{"target":"eu","attempt":2}',
            "out/report-prod-eu-a2/outcome.txt": "job=deploy\ntarget=eu\nattempt=2\n",
        }
        for rel_path, content in files.items():
            p = root / rel_path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")

    # 1. Branch mode against a real local bare git repo.
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    bdir = tmp_path / "branch-run"
    seed_out(bdir)
    res1 = _run_bash(
        script,
        bdir,
        {
            "RELEASE": "r57",
            "ENVIRONMENT": "prod",
            "EVIDENCE_MODE": "branch",
            "EVIDENCE_GIT_REMOTE": str(bare),
            "GH_TOKEN": "unused",
        },
    )
    assert res1.returncode == 0, res1.stdout + res1.stderr
    tree = subprocess.run(
        ["git", "--git-dir", str(bare), "ls-tree", "-r", "--name-only", "refs/heads/azsqlcd-evidence"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert sorted(tree) == [
        "evidence/r57/prod/evidence-manifest-900-2.json",
        "evidence/r57/prod/plan-prod-uk-900-1.json",
        "evidence/r57/prod/report-prod-eu-900-2.json",
        "evidence/r57/prod/report-prod-uk-900-1.json",
    ]
    # Re-running the same attempt is idempotent and makes no duplicate commit.
    rev_before = subprocess.run(
        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/azsqlcd-evidence"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    res2 = _run_bash(
        script,
        bdir,
        {
            "RELEASE": "r57",
            "ENVIRONMENT": "prod",
            "EVIDENCE_MODE": "branch",
            "EVIDENCE_GIT_REMOTE": str(bare),
            "GH_TOKEN": "unused",
        },
    )
    assert res2.returncode == 0 and "already recorded" in res2.stdout
    rev_after = subprocess.run(
        ["git", "--git-dir", str(bare), "rev-parse", "refs/heads/azsqlcd-evidence"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert rev_before == rev_after

    # 2. Release mode skips assets already attached on attempt 1 and uploads only attempt 2's new asset.
    rdir = tmp_path / "release-run"
    seed_out(rdir)
    fake_gh = (
        "#!/bin/bash\n"
        'printf \'%s\\n\' "gh $*" >> "$LOG"\n'
        'if [ "$1" = "release" ] && [ "$2" = "view" ]; then\n'
        '  printf \'%s\\n\' "plan-prod-uk-900-1.json" "report-prod-uk-900-1.json"\n'
        "  exit 0\n"
        "fi\n"
    )
    res_rel = _run_bash(
        script,
        rdir,
        {
            "RELEASE": "r57",
            "ENVIRONMENT": "prod",
            "EVIDENCE_MODE": "release",
            "GH_TOKEN": "unused",
        },
        {"gh": fake_gh},
    )
    assert res_rel.returncode == 0, res_rel.stdout + res_rel.stderr
    uploads = [
        line
        for line in (rdir / "log.txt").read_text(encoding="utf-8").splitlines()
        if line.startswith("gh release upload")
    ]
    assert uploads == ["gh release upload r57 -R akaalholdings/db-sales assets/report-prod-eu-900-2.json"]
