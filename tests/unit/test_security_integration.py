"""Phase 2.6 integration: [security] config, lint, setup-sql, plan, deploy, drift, and DROP_MODULE grants."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from azsqlcd import cli, config, lint, onboard, plan, release, runner, state
from azsqlcd.errors import ToolError
from azsqlcd.session import AccessToken
from support.fake_database import FakeDatabase


class _Tokens:
    def get(self) -> AccessToken:
        return AccessToken("fake-token", int((datetime.now(UTC) + timedelta(hours=1)).timestamp()))


_AUDIT = runner.Audit(triggering_actor="ci", ci_actor="ci", ci_run_url="https://ci.example/runs/1")


def _toml(*, enabled: bool = True, mode: str = "separate_identity", with_sec_identity: bool = True) -> str:
    sec_ident_def = 'sec_dev = "00000000-0000-0000-0000-000000000003"\n' if with_sec_identity else ""
    sec_env_line = 'security_identity = "sec_dev"\n' if with_sec_identity else ""
    sec_block = (
        f'\n[security]\nenabled = {"true" if enabled else "false"}\nmode = "{mode}"\n' if enabled else ""
    )
    return (
        "[project]\n"
        'name = "sales"\n'
        'tenant_id = "00000000-0000-0000-0000-000000000000"\n'
        "table_model = false\n"
        "min_token_minutes = 20\n\n"
        "[identities]\n"
        'plan_dev = "00000000-0000-0000-0000-000000000001"\n'
        'deploy_dev = "00000000-0000-0000-0000-000000000002"\n'
        f"{sec_ident_def}\n"
        "[env.dev]\n"
        'plan_identity = "plan_dev"\n'
        'deploy_identity = "deploy_dev"\n'
        f"{sec_env_line}"
        'drift = "report"\n'
        "lock_timeout_ms = 30000\n"
        "applock_wait_s = 600\n"
        "job_timeout_minutes = 120\n"
        "gated = false\n"
        'targets = [{ id = "sales-dev", server = "fake-server.database.windows.net", '
        'database = "sales" }]\n\n'
        "[env.dev.vars]\n"
        'APP_USER = "mi-sales-app-dev"\n'
        f"{sec_block}"
    )


def _bundle(files: dict[str, str], seq: int = 1, commit: str = "a" * 40) -> release.Bundle:
    raw = {k: v.encode("utf-8") for k, v in files.items()}
    manifest = release.Manifest(
        commit=commit,
        release_seq=seq,
        files=tuple((k, hashlib.sha256(v).hexdigest()) for k, v in sorted(raw.items())),
        chain_added_in={},
    )
    return release.Bundle(manifest=manifest, files=raw)


def _sec_files(toml_text: str) -> dict[str, str]:
    return {
        "azsqlcd.toml": toml_text,
        "migrations/migrations.sum": "azsqlcd-sum 1\n",
        "schema/security/roles/app_reader.sql": "CREATE ROLE [app_reader];\n",
        "schema/security/users/app_mi.sql": (
            "CREATE USER [${AZSQLCD_VAR_APP_USER}] FROM EXTERNAL PROVIDER WITH DEFAULT_SCHEMA = [dbo];\n"
        ),
        "schema/security/grants/app.toml": (
            '[[role_member]]\nrole = "app_reader"\nmember = "${AZSQLCD_VAR_APP_USER}"\n\n'
            '[[grant]]\npermission = "SELECT"\n'
            'scope = "schema"\ntarget = "[sales]"\nprincipal = "app_reader"\n'
        ),
    }


def test_security_config_validation_and_targets_matrix():
    cfg_sep = config.load_config(_toml(enabled=True, mode="separate_identity"))
    assert cfg_sep.security.enabled is True
    assert cfg_sep.security.mode == "separate_identity"
    matrix = config.targets_matrix(cfg_sep, "dev")
    assert matrix[0]["security_enabled"] is True
    assert matrix[0]["security_mode"] == "separate_identity"
    assert matrix[0]["security_client_id"] == "00000000-0000-0000-0000-000000000003"

    # separate_identity without security_identity is refused
    with pytest.raises(ToolError) as err:
        config.load_config(_toml(enabled=True, mode="separate_identity", with_sec_identity=False))
    assert err.value.reason_code == "CONFIG_INVALID"

    # shared_deploy_identity falls back to deploy_identity cleanly
    cfg_shared = config.load_config(
        _toml(enabled=True, mode="shared_deploy_identity", with_sec_identity=False)
    )
    assert config.security_client_id(cfg_shared, "dev") == "00000000-0000-0000-0000-000000000002"

    # disabled keeps legacy 8-key matrix without security keys
    cfg_off = config.load_config(_toml(enabled=False))
    assert "security_enabled" not in config.targets_matrix(cfg_off, "dev")[0]


def test_setup_sql_security_cli_and_disabled_refusal(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    (tmp_path / "azsqlcd.toml").write_text(_toml(enabled=False), encoding="utf-8")
    rc_off = cli.main(
        ["setup-sql", "--security", "--env", "dev", "--target", "sales-dev", "--root", str(tmp_path)]
    )
    assert rc_off == 22
    assert "SECURITY_DISABLED" in capsys.readouterr().err

    (tmp_path / "azsqlcd.toml").write_text(_toml(enabled=True, mode="separate_identity"), encoding="utf-8")
    rc_on = cli.main(
        ["setup-sql", "--security", "--env", "dev", "--target", "sales-dev", "--root", str(tmp_path)]
    )
    assert rc_on == 0
    script = capsys.readouterr().out
    assert "ALTER ROLE [db_securityadmin] ADD MEMBER [azsqlcd-sales-dev-security];" in script
    assert "GRANT ALTER ANY USER TO [azsqlcd-sales-dev-security];" in script
    non_comments = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("--"))
    assert "db_owner" not in non_comments.lower()
    assert "db_ddladmin" not in non_comments.lower()
    assert "control database" not in non_comments.lower()
    assert "with grant option" not in non_comments.lower()


def test_separate_identity_closed_loop_deploy_security_and_drift():
    toml_text = _toml(enabled=True, mode="separate_identity")
    cfg = config.load_config(toml_text)
    db = FakeDatabase("sales", setup_sql=state.setup_sql(cfg, "dev", "sales-dev"))
    db.out_of_band("CREATE SCHEMA [sales];")
    files = _sec_files(toml_text)
    assert lint.lint_repo({k: v.encode("utf-8") for k, v in files.items()}) == []

    b = _bundle(files, seq=1)
    # Normal plan surfaces SECURITY_PENDING note and creates no security unit in separate_identity mode
    computed = plan.compute_plan(
        b,
        cfg,
        "dev",
        "sales-dev",
        db.session(),
        tool_version="0.3.0",
        tool_digest="0" * 64,
        open_second_session=db.session,
    )
    assert any("SECURITY_PENDING" in n for n in computed.notes)
    assert all(u.kind != "security" for u in computed.units)

    # deploy --security applies roles, users, members, grants atomically with read-back
    rep = runner.deploy_security(
        b,
        cfg,
        "dev",
        "sales-dev",
        session_factory=db.session,
        token_provider=_Tokens(),
        audit=_AUDIT,
        tool_version="0.3.0",
        tool_digest="0" * 64,
    )
    assert rep.exit_code == 0
    assert len(rep.steps_applied) == 4
    assert "app_reader" in db.sec_roles
    assert "mi-sales-app-dev" in db.sec_users
    assert ("app_reader", "mi-sales-app-dev") in db.sec_members

    # Second deploy --security is idempotent NOOP
    rep2 = runner.deploy_security(
        b,
        cfg,
        "dev",
        "sales-dev",
        session_factory=db.session,
        token_provider=_Tokens(),
        audit=_AUDIT,
        tool_version="0.3.0",
        tool_digest="0" * 64,
    )
    assert rep2.exit_code == 0
    assert rep2.steps_applied == ()
    assert "already matches" in rep2.message

    # Drift is clean right after deploy --security
    dr_clean = onboard.drift(db.session(), b, cfg, "dev", "sales-dev")
    assert not dr_clean.has_drift

    # Out-of-band extra permission triggers drift on SECURITY:...
    db.out_of_band("GRANT INSERT ON SCHEMA::[sales] TO [app_reader];")
    dr_dirty = onboard.drift(db.session(), b, cfg, "dev", "sales-dev")
    assert dr_dirty.has_drift
    assert any(item.object_key.startswith("SECURITY:permission:") for item in dr_dirty.items)


def test_shared_deploy_identity_applies_security_in_normal_deploy():
    toml_text = _toml(enabled=True, mode="shared_deploy_identity", with_sec_identity=False)
    cfg = config.load_config(toml_text)
    db = FakeDatabase("sales", setup_sql=state.setup_sql(cfg, "dev", "sales-dev"))
    db.out_of_band("CREATE SCHEMA [sales];")
    b = _bundle(_sec_files(toml_text), seq=1)

    p = plan.compute_plan(
        b,
        cfg,
        "dev",
        "sales-dev",
        db.session(),
        tool_version="0.3.0",
        tool_digest="0" * 64,
        open_second_session=db.session,
    )
    assert p.outcome == plan.WORK
    assert any(u.kind == "security" for u in p.units)

    rep = runner.deploy(
        b,
        cfg,
        "dev",
        "sales-dev",
        expect_plan=p,
        inline_plan=False,
        audit=_AUDIT,
        tool_version="0.3.0",
        tool_digest="0" * 64,
        session_factory=db.session,
        token_provider=_Tokens(),
    )
    assert rep.exit_code == 0
    assert "app_reader" in db.sec_roles
    assert "mi-sales-app-dev" in db.sec_users

    # Re-plan is now NOOP
    p2 = plan.compute_plan(
        b,
        cfg,
        "dev",
        "sales-dev",
        db.session(),
        tool_version="0.3.0",
        tool_digest="0" * 64,
        open_second_session=db.session,
    )
    assert p2.outcome == plan.NOOP


def test_drop_module_surfaces_live_grants_even_when_security_disabled():
    toml_text = _toml(enabled=False)
    cfg = config.load_config(toml_text)
    db = FakeDatabase("sales", setup_sql=state.setup_sql(cfg, "dev", "sales-dev"))
    db.out_of_band("CREATE SCHEMA [sales];")

    # Release 1 deploys procedure
    b1 = _bundle(
        {
            "azsqlcd.toml": toml_text,
            "migrations/migrations.sum": "azsqlcd-sum 1\n",
            "schema/procedures/sales.usp_Report.sql": (
                "CREATE OR ALTER PROCEDURE [sales].[usp_Report] AS SELECT 1 AS [One];\n"
            ),
        },
        seq=1,
    )
    p1 = plan.compute_plan(
        b1, cfg, "dev", "sales-dev", db.session(), tool_version="0.3.0", tool_digest="0" * 64
    )
    runner.deploy(
        b1,
        cfg,
        "dev",
        "sales-dev",
        expect_plan=p1,
        inline_plan=False,
        audit=_AUDIT,
        tool_version="0.3.0",
        tool_digest="0" * 64,
        session_factory=db.session,
        token_provider=_Tokens(),
    )
    # Out-of-band DBA granted EXECUTE on the procedure
    db.out_of_band(
        "CREATE ROLE [reporting_role];",
        "GRANT EXECUTE ON OBJECT::[sales].[usp_Report] TO [reporting_role];",
    )

    # Release 2 tombstones the procedure: plan MUST emit DROPPED_MODULE_GRANTS note
    b2 = _bundle(
        {
            "azsqlcd.toml": toml_text,
            "migrations/migrations.sum": "azsqlcd-sum 1\n",
            "schema/_tombstones.toml": (
                '[[drop]]\nobject = "PROCEDURE:[sales].[usp_Report]"\nreason = "retired in r2"\n'
            ),
        },
        seq=2,
        commit="b" * 40,
    )
    p2 = plan.compute_plan(
        b2, cfg, "dev", "sales-dev", db.session(), tool_version="0.3.0", tool_digest="0" * 64
    )
    assert any("DROPPED_MODULE_GRANTS" in n and "reporting_role" in n and "EXECUTE" in n for n in p2.notes)


def test_security_escalation_blocked_even_if_bypassing_lint():
    toml_text = _toml(enabled=True, mode="separate_identity")
    cfg = config.load_config(toml_text)
    db = FakeDatabase("sales", setup_sql=state.setup_sql(cfg, "dev", "sales-dev"))
    evil = _bundle(
        {
            "azsqlcd.toml": toml_text,
            "migrations/migrations.sum": "azsqlcd-sum 1\n",
            "schema/security/grants/evil.toml": (
                '[[grant]]\npermission = "CONTROL DATABASE"\nscope = "database"\nprincipal = "app_reader"\n'
            ),
        }
    )
    with pytest.raises(ToolError) as err:
        runner.deploy_security(
            evil,
            cfg,
            "dev",
            "sales-dev",
            session_factory=db.session,
            token_provider=_Tokens(),
            audit=_AUDIT,
            tool_version="0.3.0",
            tool_digest="0" * 64,
        )
    assert err.value.reason_code == "SECURITY_ESCALATION_FORBIDDEN"
    assert db.ddl == []
