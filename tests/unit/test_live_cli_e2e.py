"""Offline unit tests for scripts/live_cli_e2e.py.

No test connects to a live database. Verifies:
  - strict disposable-database safety fences (refusing prod/dev/missing ack/config mismatch);
  - argument parsing and pass selection (including opt-in --with-security);
  - canonical repository generation passing real ``azsqlcd lint``, ``verify``, and ``build``;
  - partition/per-partition compression/SWITCH/SPLIT/MERGE/external DDL generation and verification;
  - pass execution, skip semantics (PolyBase, Change Tracking, opt-in security), and halt handling;
  - JSON summary structure, redaction of tokens/passwords/connection strings/hostnames, and cleanup.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from azsqlcd import cli, names
from azsqlcd.errors import ToolError
from azsqlcd.sqlerrors import sql_error
from support.fake_session import FakeSession
from unit.test_live_scripts import LOGIN, Sessions, _load, writes

live_spike = _load("live_spike")
live_cli_e2e = _load("live_cli_e2e")

SERVER = "sql-contoso-disposable.database.windows.net"
DATABASE = "contoso_disposable"
TARGET = live_cli_e2e.TARGET


def never_connect() -> FakeSession:
    raise AssertionError("the script connected before its safety fences passed")


def base_argv(
    *,
    server: str = SERVER,
    database: str = DATABASE,
    confirm: str | None = DATABASE,
    drop_ack: bool = True,
    env: str = "disposable",
    extra: list[str] | None = None,
) -> list[str]:
    argv = ["--server", server, "--database", database, "--env", env]
    if confirm is not None:
        argv += ["--confirm-disposable-database", confirm]
    if drop_ack:
        argv.append("--i-understand-this-drops-objects")
    if extra:
        argv += extra
    return argv


# ------------------------------------------------------------------ safety fences (offline)
def test_validate_refuses_when_drop_acknowledgement_flag_is_missing():
    cfg_text = live_cli_e2e.config_toml(SERVER, DATABASE)
    with pytest.raises(ToolError) as exc:
        live_cli_e2e.validate_disposable_target(
            server=SERVER,
            database=DATABASE,
            confirm_database=DATABASE,
            i_understand_this_drops_objects=False,
            config_text=cfg_text,
        )
    assert exc.value.exit_code == 22
    assert exc.value.reason_code == "LIVE_DROP_ACK_REQUIRED"


def test_main_refuses_missing_drop_acknowledgement_before_connecting(capsys):
    code = live_cli_e2e.main(base_argv(drop_ack=False), connect=never_connect)
    assert code == 22
    assert "LIVE_DROP_ACK_REQUIRED" in capsys.readouterr().err


@pytest.mark.parametrize("env_name", ["prod", "dev", "sandbox", "test", "preprod", "Disposable", "PROD"])
def test_validate_and_main_refuse_non_disposable_environment_before_connecting(env_name: str, capsys):
    cfg_text = live_cli_e2e.config_toml(SERVER, DATABASE)
    with pytest.raises(ToolError) as exc:
        live_cli_e2e.validate_disposable_target(
            server=SERVER,
            database=DATABASE,
            confirm_database=DATABASE,
            i_understand_this_drops_objects=True,
            env=env_name,
            config_text=cfg_text,
        )
    assert exc.value.exit_code == 22
    assert exc.value.reason_code == "LIVE_ENV_NOT_DISPOSABLE"

    code = live_cli_e2e.main(base_argv(env=env_name), connect=never_connect)
    assert code == 22
    assert "LIVE_ENV_NOT_DISPOSABLE" in capsys.readouterr().err


@pytest.mark.parametrize("confirm", [None, "", "Contoso_Disposable", "other_db"])
def test_main_refuses_missing_or_mismatched_confirm_database_before_connecting(confirm: str | None, capsys):
    code = live_cli_e2e.main(base_argv(confirm=confirm), connect=never_connect)
    assert code == 22
    assert "LIVE_NOT_CONFIRMED" in capsys.readouterr().err


@pytest.mark.parametrize("bad_db", ["sales-prod", "PRODUCTION", "reproduction", "contoso_prod_01"])
def test_main_refuses_database_name_containing_prod_before_connecting(bad_db: str, capsys):
    code = live_cli_e2e.main(base_argv(database=bad_db, confirm=bad_db), connect=never_connect)
    assert code == 22
    assert "LIVE_PROD_NAME" in capsys.readouterr().err


def test_validate_refuses_missing_or_non_disposable_azsqlcd_toml(tmp_path: Path, capsys):
    # No config supplied at all.
    with pytest.raises(ToolError) as exc:
        live_cli_e2e.validate_disposable_target(
            server=SERVER,
            database=DATABASE,
            confirm_database=DATABASE,
            i_understand_this_drops_objects=True,
        )
    assert exc.value.reason_code == "LIVE_CONFIG_MISSING"

    # Config file with only [env.dev] (no [env.disposable]).
    dev_only = live_cli_e2e.config_toml(SERVER, DATABASE, env="dev", target="dev-target")
    dev_cfg = tmp_path / "dev_only.toml"
    dev_cfg.write_text(dev_only, encoding="utf-8")
    code = live_cli_e2e.main(
        base_argv(extra=["--config", str(dev_cfg), "--target", "dev-target"]),
        connect=never_connect,
    )
    assert code == 22
    assert "LIVE_CONFIG_NOT_DISPOSABLE" in capsys.readouterr().err


def test_validate_refuses_target_mismatch_and_shared_non_disposable_target(tmp_path: Path):
    # Target id does not exist in [env.disposable].
    cfg_text = live_cli_e2e.config_toml(SERVER, DATABASE, target="other-id")
    with pytest.raises(ToolError) as exc:
        live_cli_e2e.validate_disposable_target(
            server=SERVER,
            database=DATABASE,
            confirm_database=DATABASE,
            i_understand_this_drops_objects=True,
            target=TARGET,
            config_text=cfg_text,
        )
    assert exc.value.reason_code == "LIVE_TARGET_NOT_DISPOSABLE"

    # Target points to a different database.
    wrong_db_cfg = live_cli_e2e.config_toml(SERVER, "different_db", target=TARGET)
    with pytest.raises(ToolError) as exc2:
        live_cli_e2e.validate_disposable_target(
            server=SERVER,
            database=DATABASE,
            confirm_database=DATABASE,
            i_understand_this_drops_objects=True,
            target=TARGET,
            config_text=wrong_db_cfg,
        )
    assert exc2.value.reason_code == "LIVE_TARGET_MISMATCH"

    # Same server + database also listed under [env.prod] in the same azsqlcd.toml.
    shared = (
        live_cli_e2e.config_toml(SERVER, DATABASE, target=TARGET) + "\n[env.prod]\n"
        'plan_identity = "plan"\n'
        'deploy_identity = "deploy"\n'
        'drift = "block"\n'
        "lock_timeout_ms = 10000\n"
        "applock_wait_s = 60\n"
        "job_timeout_minutes = 30\n"
        "gated = true\n"
        f'targets = [{{ id = "shared-prod", server = "{SERVER}", database = "{DATABASE}" }}]\n'
    )
    shared_path = tmp_path / "shared.toml"
    shared_path.write_text(shared, encoding="utf-8")
    with pytest.raises(ToolError) as exc3:
        live_cli_e2e.validate_disposable_target(
            server=SERVER,
            database=DATABASE,
            confirm_database=DATABASE,
            i_understand_this_drops_objects=True,
            target=TARGET,
            config_path=shared_path,
        )
    assert exc3.value.reason_code == "LIVE_TARGET_SHARED_WITH_NON_DISPOSABLE"


def test_validate_accepts_valid_disposable_target_and_config(tmp_path: Path):
    cfg_path = tmp_path / "azsqlcd.toml"
    cfg_path.write_text(live_cli_e2e.config_toml(SERVER, DATABASE, target=TARGET), encoding="utf-8")
    loaded = live_cli_e2e.validate_disposable_target(
        server=SERVER,
        database=DATABASE,
        confirm_database=DATABASE,
        i_understand_this_drops_objects=True,
        target=TARGET,
        config_path=cfg_path,
    )
    assert "disposable" in loaded.env
    assert loaded.env["disposable"].targets[0].database == DATABASE


# ------------------------------------------------------------------ safety fences (live guard)
@pytest.mark.parametrize("bound_env", ["dev", "sandbox", "test", "preprod", "prod", "Disposable"])
def test_live_guard_refuses_non_disposable_meta_binding_with_zero_writes(bound_env: str, capsys):
    sessions = Sessions(db_name=DATABASE, environment=bound_env)
    code = live_cli_e2e.main(base_argv(), connect=sessions)
    assert code == 22
    assert "LIVE_BOUND_ENVIRONMENT" in capsys.readouterr().err
    assert writes(sessions.batches) == []


def test_live_guard_refuses_wrong_db_name_and_wrong_engine_edition_with_zero_writes(capsys):
    wrong_db = Sessions(db_name="other_database", environment="disposable")
    assert live_cli_e2e.main(base_argv(), connect=wrong_db) == 22
    assert "LIVE_DB_NAME" in capsys.readouterr().err
    assert writes(wrong_db.batches) == []

    wrong_edition = Sessions(edition=3, db_name=DATABASE, environment="disposable")
    assert live_cli_e2e.main(base_argv(), connect=wrong_edition) == 22
    assert "LIVE_ENGINE_EDITION" in capsys.readouterr().err
    assert writes(wrong_edition.batches) == []


# ------------------------------------------------------------------ argument parsing & pass selection
def test_parse_args_defaults_and_pass_selection(capsys):
    args = live_cli_e2e.parse_args(base_argv())
    assert args.env == "disposable"
    assert args.i_understand_this_drops_objects is True
    assert args.with_security is False
    assert args.keep is False
    assert args.selected_passes == live_cli_e2e.DEFAULT_PASS_IDS
    assert "P5_optional_security" not in args.selected_passes

    sec_args = live_cli_e2e.parse_args(base_argv(extra=["--with-security", "--keep", "--out", "out.json"]))
    assert sec_args.with_security is True
    assert sec_args.keep is True
    assert sec_args.out == Path("out.json")
    assert sec_args.selected_passes == live_cli_e2e.PASS_IDS

    subset = live_cli_e2e.parse_args(base_argv(extra=["--passes", "P0,P2_partitions_and_external,p0"]))
    assert subset.selected_passes == ("P0_preflight", "P2_partitions_and_external")

    assert live_cli_e2e.main(["--list-passes"], connect=never_connect) == 0
    listed = capsys.readouterr().out
    for pid in live_cli_e2e.PASS_IDS:
        assert pid in listed


def test_parse_args_rejects_unknown_pass_id():
    with pytest.raises(SystemExit) as stop:
        live_cli_e2e.parse_args(base_argv(extra=["--passes", "P0,P99_unknown"]))
    assert stop.value.code == 2

    with pytest.raises(ValueError, match="P99_unknown"):
        live_cli_e2e.select_passes("P0,P99_unknown")


# ------------------------------------------------------------------ repo generation & CLI lint/verify/build
def test_build_e2e_repo_passes_azsqlcd_lint_verify_and_build(tmp_path: Path):
    repo = live_cli_e2e.build_e2e_repo(tmp_path / "repo", server=SERVER, database=DATABASE)
    root_args = ["--root", str(repo.root)]

    assert cli.main(["lint", *root_args]) == 0
    assert cli.main(["verify", "--base", repo.base_commit, *root_args]) == 0
    dist = tmp_path / "dist"
    assert cli.main(["build", "--commit", "HEAD", "--out", str(dist), *root_args]) == 0
    assert (dist / "manifest.json").is_file()
    assert (dist / "bundle.tar").is_file()


def test_build_e2e_repo_with_partitions_and_external_passes_azsqlcd_lint_verify_and_build(tmp_path: Path):
    repo = live_cli_e2e.build_e2e_repo(
        tmp_path / "repo_full",
        server=SERVER,
        database=DATABASE,
        with_partitions_and_external=True,
    )
    root_args = ["--root", str(repo.root)]

    assert cli.main(["lint", *root_args]) == 0
    assert cli.main(["verify", "--base", repo.base_commit, *root_args]) == 0
    dist = tmp_path / "dist"
    assert cli.main(["build", "--commit", "HEAD", "--out", str(dist), *root_args]) == 0

    # Verify per-partition compression change emits REBUILD PARTITION = 2 and passes verify.
    base_sha = repo.head_commit
    repo.write_object(
        "TABLE",
        live_cli_e2e.SCHEMA,
        "Events",
        live_cli_e2e.partitioned_events_sql(
            "Events",
            compression_clause=(
                "WITH (DATA_COMPRESSION = ROW ON PARTITIONS (1 TO 2), "
                "DATA_COMPRESSION = PAGE ON PARTITIONS (3))"
            ),
        ),
    )
    assert cli.main(["gen", "--base", base_sha, "--name", "rebuild_p2", *root_args]) == 0
    mig = sorted((repo.root / "migrations").glob("*__rebuild_p2.sql"))[-1]
    mig_text = mig.read_text(encoding="utf-8")
    assert "REBUILD PARTITION = 2 WITH (DATA_COMPRESSION = ROW)" in mig_text
    if "reason: TODO" in mig_text:
        mig.write_text(mig_text.replace("reason: TODO", "reason: unit test rebuild p2"), encoding="utf-8")
        assert cli.main(["gen", "--base", base_sha, "--resum", *root_args]) == 0
    assert cli.main(["lint", *root_args]) == 0
    assert cli.main(["verify", "--base", base_sha, *root_args]) == 0


def test_p1_and_p2_switch_split_merge_migrations_pass_real_cli_verify(tmp_path: Path):
    repo = live_cli_e2e.build_e2e_repo(tmp_path / "repo_evo", server=SERVER, database=DATABASE)
    root_args = ["--root", str(repo.root)]

    # P1 objects
    base_sha = repo.head_commit
    repo.write_object("TABLE", live_cli_e2e.SCHEMA, "Order", live_cli_e2e.order_table_sql())
    repo.write(
        names.path_for("VIEW", live_cli_e2e.SCHEMA, "vw_OpenOrders"),
        live_cli_e2e.open_orders_view_sql(),
    )
    repo.write(
        names.path_for("PROCEDURE", live_cli_e2e.SCHEMA, "usp_OrderCount"),
        live_cli_e2e.order_count_proc_sql(),
    )
    assert cli.main(["gen", "--base", base_sha, "--name", "core_orders", *root_args]) == 0
    assert cli.main(["verify", "--base", base_sha, *root_args]) == 0
    repo.commit("p1: core orders")

    # P2 partition creation + SWITCH + uniform + SPLIT + MERGE + EDS
    base_sha = repo.head_commit
    repo.write_object("PARTITION_FUNCTION", None, live_cli_e2e.PF_YEAR, live_cli_e2e.partition_function_sql())
    repo.write_object("PARTITION_SCHEME", None, live_cli_e2e.PS_YEAR, live_cli_e2e.partition_scheme_sql())
    repo.write_object("TABLE", live_cli_e2e.SCHEMA, "Events", live_cli_e2e.partitioned_events_sql("Events"))
    repo.write_object(
        "TABLE", live_cli_e2e.SCHEMA, "EventsStage", live_cli_e2e.partitioned_events_sql("EventsStage")
    )
    assert cli.main(["gen", "--base", base_sha, "--name", "part_init", *root_args]) == 0
    assert cli.main(["verify", "--base", base_sha, *root_args]) == 0
    repo.commit("p2: partition init")

    # SWITCH migration passes lint & verify
    base_sha = repo.head_commit
    stage_q = names.qualified(live_cli_e2e.SCHEMA, "EventsStage")
    switch_sql = (
        "-- azsqlcd:migration 0004__switch_p1\n"
        "-- azsqlcd:mode tx\n"
        f"-- azsqlcd:allow LONG_LOCK {stage_q} reason: switch test\n"
        f"ALTER TABLE {stage_q} SWITCH PARTITION 1 "
        f"TO {names.qualified(live_cli_e2e.SCHEMA, 'Events')} PARTITION 1;\n"
        "GO\n"
    )
    repo.write("migrations/0004__switch_p1.sql", switch_sql)
    assert cli.main(["gen", "--base", base_sha, "--resum", *root_args]) == 0
    assert cli.main(["verify", "--base", base_sha, *root_args]) == 0
    repo.commit("p2: switch partition 1")

    # SPLIT RANGE + NEXT USED + MERGE RANGE
    base_sha = repo.head_commit
    repo.write_object(
        "PARTITION_FUNCTION",
        None,
        live_cli_e2e.PF_YEAR,
        live_cli_e2e.partition_function_sql(("'2025-01-01'", "'2026-01-01'", "'2027-01-01'")),
    )
    assert cli.main(["gen", "--base", base_sha, "--name", "split_2027", *root_args]) == 0
    split_mig = sorted((repo.root / "migrations").glob("*__split_2027.sql"))[-1]
    split_text = split_mig.read_text(encoding="utf-8").replace("reason: TODO", "reason: split test")
    split_mig.write_text(split_text, encoding="utf-8")
    assert cli.main(["gen", "--base", base_sha, "--resum", *root_args]) == 0
    assert "SPLIT RANGE ('2027-01-01')" in split_text
    assert cli.main(["verify", "--base", base_sha, *root_args]) == 0
    repo.commit("p2: split 2027")

    base_sha = repo.head_commit
    repo.write_object("PARTITION_FUNCTION", None, live_cli_e2e.PF_YEAR, live_cli_e2e.partition_function_sql())
    assert cli.main(["gen", "--base", base_sha, "--name", "merge_2027", *root_args]) == 0
    merge_mig = sorted((repo.root / "migrations").glob("*__merge_2027.sql"))[-1]
    merge_text = merge_mig.read_text(encoding="utf-8").replace("reason: TODO", "reason: merge test")
    merge_mig.write_text(merge_text, encoding="utf-8")
    assert cli.main(["gen", "--base", base_sha, "--resum", *root_args]) == 0
    assert "MERGE RANGE ('2027-01-01')" in merge_text
    assert cli.main(["verify", "--base", base_sha, *root_args]) == 0


def test_p3_views_props_ct_and_state_transitions_pass_real_cli_verify(tmp_path: Path):
    repo = live_cli_e2e.build_e2e_repo(tmp_path / "repo_p3", server=SERVER, database=DATABASE)
    root_args = ["--root", str(repo.root)]
    q_order = names.qualified(live_cli_e2e.SCHEMA, "Order")

    # Seed Order table + trigger
    base_sha = repo.head_commit
    repo.write_object("TABLE", live_cli_e2e.SCHEMA, "Order", live_cli_e2e.order_table_sql())
    repo.write(
        names.path_for("TRIGGER", live_cli_e2e.SCHEMA, "tr_Order_Audit"),
        live_cli_e2e.order_trigger_sql(),
    )
    assert cli.main(["gen", "--base", base_sha, "--name", "add_order", *root_args]) == 0
    assert cli.main(["verify", "--base", base_sha, *root_args]) == 0
    repo.commit("p3: base Order + trigger")

    # Indexed view (WITH SCHEMABINDING + UNIQUE CLUSTERED INDEX)
    base_sha = repo.head_commit
    repo.write(
        names.path_for("VIEW", live_cli_e2e.SCHEMA, "vw_OrderTotals"),
        live_cli_e2e.indexed_view_sql(),
    )
    assert cli.main(["lint", *root_args]) == 0
    assert cli.main(["verify", "--base", base_sha, *root_args]) == 0
    repo.commit("p3: indexed view")

    # MS_Description + Change Tracking generated from canonical Order table file
    base_sha = repo.head_commit
    repo.write_object(
        "TABLE",
        live_cli_e2e.SCHEMA,
        "Order",
        live_cli_e2e.order_table_sql(description="Live CLI E2E order table", change_tracking=True),
    )
    assert cli.main(["gen", "--base", base_sha, "--name", "order_props_ct", *root_args]) == 0
    assert cli.main(["verify", "--base", base_sha, *root_args]) == 0
    repo.commit("p3: MS_Description + Change Tracking")

    # Constraint NOCHECK/CHECK, Trigger DISABLE/ENABLE, Index DISABLE/REBUILD
    base_sha = repo.head_commit
    state_mig = (
        "-- azsqlcd:migration 0004__state_transitions\n"
        "-- azsqlcd:mode tx\n"
        f"ALTER TABLE {q_order} NOCHECK CONSTRAINT [CK_Order_Status];\n"
        "GO\n"
        f"-- azsqlcd:allow LONG_LOCK {q_order} reason: check constraint transition\n"
        f"ALTER TABLE {q_order} WITH CHECK CHECK CONSTRAINT [CK_Order_Status];\n"
        "GO\n"
        f"DISABLE TRIGGER {names.qualified(live_cli_e2e.SCHEMA, 'tr_Order_Audit')} ON {q_order};\n"
        "GO\n"
        f"ENABLE TRIGGER {names.qualified(live_cli_e2e.SCHEMA, 'tr_Order_Audit')} ON {q_order};\n"
        "GO\n"
        f"ALTER INDEX [IX_Order_Customer] ON {q_order} DISABLE;\n"
        "GO\n"
        f"-- azsqlcd:allow LONG_LOCK {q_order} reason: rebuild index transition\n"
        f"ALTER INDEX [IX_Order_Customer] ON {q_order} REBUILD;\n"
        "GO\n"
    )
    repo.write("migrations/0004__state_transitions.sql", state_mig)
    assert cli.main(["gen", "--base", base_sha, "--resum", *root_args]) == 0
    assert cli.main(["lint", *root_args]) == 0
    assert cli.main(["verify", "--base", base_sha, *root_args]) == 0


# ------------------------------------------------------------------ run_passes, skips & halts
def _make_ctx(
    tmp_path: Path, *, with_security: bool = False, inspector: Any = None, cli_fn: Any = None
) -> Any:
    repo = live_cli_e2e.build_e2e_repo(
        tmp_path / "repo", server=SERVER, database=DATABASE, with_seed_objects=False
    )
    return live_cli_e2e.RunContext(
        repo=repo,
        work_dir=tmp_path / "work",
        inspector=inspector or FakeSession(),
        cli=cli_fn
        or (
            lambda argv, cwd: live_cli_e2e.CliResult(
                argv=tuple(argv), exit_code=0, stdout="", stderr="", reason_code="OK", duration_s=0.01
            )
        ),
        server=SERVER,
        database=DATABASE,
        with_security=with_security,
        redactions=live_cli_e2e.build_redaction_map(SERVER, DATABASE, [LOGIN]),
    )


def test_run_passes_executes_selected_passes_and_handles_halt_and_errors(tmp_path: Path):
    ctx = _make_ctx(tmp_path)
    called: list[str] = []

    def ok_pass(_: Any) -> Any:
        called.append("P0")
        return live_cli_e2e.PassResult(
            "P0_preflight", live_cli_e2e.PASS, (live_cli_e2e.CheckResult("ok", live_cli_e2e.PASS),)
        )

    def sql_err_pass(_: Any) -> Any:
        called.append("P1")
        raise sql_error(
            f"Violation of UNIQUE KEY constraint 'UQ_X' on {DATABASE}. Duplicate key is ('secret')."
        )

    def third_pass(_: Any) -> Any:
        called.append("P2")
        return live_cli_e2e.PassResult(
            "P2_partitions_and_external",
            live_cli_e2e.SKIPPED,
            (live_cli_e2e.CheckResult("ext", live_cli_e2e.SKIPPED, detail="no PolyBase"),),
        )

    registry = {
        "P0_preflight": ok_pass,
        "P1_core_lifecycle": sql_err_pass,
        "P2_partitions_and_external": third_pass,
    }
    results = live_cli_e2e.run_passes(
        ctx,
        ("P0_preflight", "P1_core_lifecycle", "P2_partitions_and_external"),
        pass_registry=registry,
        stop_on_failure=False,
    )
    assert called == ["P0", "P1", "P2"]
    assert [r.status for r in results] == ["pass", "fail", "skipped"]
    # Raw SQL duplicate value and database name must be redacted from error detail.
    assert "secret" not in results[1].detail
    assert DATABASE not in results[1].detail

    # With stop_on_failure=True, remaining passes are marked not_run.
    called.clear()
    stopped = live_cli_e2e.run_passes(
        ctx,
        ("P0_preflight", "P1_core_lifecycle", "P2_partitions_and_external"),
        pass_registry=registry,
        stop_on_failure=True,
    )
    assert called == ["P0", "P1"]
    assert [r.status for r in stopped] == ["pass", "fail", "not_run"]


def test_run_passes_rejects_unknown_pass_id(tmp_path: Path):
    ctx = _make_ctx(tmp_path)
    with pytest.raises(ValueError, match="P9_bogus"):
        live_cli_e2e.run_passes(ctx, ("P9_bogus",))


def test_p5_optional_security_skips_cleanly_without_flag(tmp_path: Path):
    session = FakeSession()
    ctx = _make_ctx(tmp_path, with_security=False, inspector=session)
    res = live_cli_e2e.pass_p5_optional_security(ctx)
    assert res.status == live_cli_e2e.SKIPPED
    assert "with-security" in res.checks[0].detail
    assert session.batches == []


def test_p3_skips_change_tracking_cleanly_when_db_level_ct_is_disabled(tmp_path: Path):
    session = FakeSession()
    session.respond("sys.change_tracking_databases", [[(0,)]])

    def fail_lint(argv: Any, cwd: Any) -> Any:
        # Simulate CLI without Phase 2.3/2.4 support so the DB-level CT skip path is verified cleanly.
        return live_cli_e2e.CliResult(
            argv=tuple(argv),
            exit_code=22,
            stdout="",
            stderr="LINT_FAILED: unsupported",
            reason_code="LINT_FAILED",
            duration_s=0.01,
        )

    ctx = _make_ctx(tmp_path, inspector=session, cli_fn=fail_lint)
    res = live_cli_e2e.pass_p3_views_props_ct_state(ctx)
    ct_checks = [c for c in res.checks if "change_tracking" in c.name]
    assert len(ct_checks) == 1
    assert ct_checks[0].status == live_cli_e2e.SKIPPED
    assert "disabled" in ct_checks[0].detail


def test_polybase_probe_reports_skip_reason_on_sql_error():
    session = FakeSession()
    session.fail_on(
        "CREATE EXTERNAL FILE FORMAT",
        sql_error("CREATE EXTERNAL FILE FORMAT is not supported in this version of SQL Server."),
    )
    redactions = live_cli_e2e.build_redaction_map(SERVER, DATABASE)
    supported, reason = live_cli_e2e._probe_external_file_format_support(session, redactions)
    assert supported is False
    assert "PolyBase" in reason


# ------------------------------------------------------------------ summary JSON & redaction
def test_summarize_results_and_write_report_redact_secrets_and_compute_exit_code(tmp_path: Path):
    jwt = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1c2VyMTIzIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    pw = "SuperS3cr3t!Pass#99"
    redactions = live_cli_e2e.build_redaction_map(
        SERVER,
        DATABASE,
        [LOGIN],
        environ={"AZSQLCD_SQL_PASSWORD": pw, "AZSQLCD_SQL_USER": "sql_admin_demo"},
    )
    passes = [
        live_cli_e2e.PassResult(
            "P0_preflight",
            live_cli_e2e.PASS,
            (
                live_cli_e2e.CheckResult(
                    "connect",
                    live_cli_e2e.PASS,
                    detail=(
                        f"Server={SERVER};Database={DATABASE};Pwd={pw};"
                        f"Authorization: Bearer {jwt}; user {LOGIN} sql_admin_demo "
                        "https://demo.blob.core.windows.net/c?sig=abc123XYZ&se=2026-12-31"
                    ),
                ),
            ),
        ),
        live_cli_e2e.PassResult(
            "P5_optional_security",
            live_cli_e2e.SKIPPED,
            (live_cli_e2e.CheckResult("opt-in", live_cli_e2e.SKIPPED, detail="not requested"),),
        ),
    ]
    summary = live_cli_e2e.summarize_results(passes, redactions=redactions)
    assert summary["overall"] == "pass"
    assert summary["exit_code"] == 0
    assert summary["pass_totals"] == {"pass": 1, "fail": 0, "skipped": 1, "not_run": 0}

    # Write both explicit .json file path and directory path.
    explicit_file = live_cli_e2e.write_report(tmp_path / "custom.json", summary)
    dir_file = live_cli_e2e.write_report(tmp_path / "reports", summary)
    assert explicit_file == tmp_path / "custom.json"
    assert dir_file == tmp_path / "reports" / live_cli_e2e.REPORT_NAME

    raw = explicit_file.read_text(encoding="utf-8")
    for leaked in (SERVER, "sql-contoso-disposable", DATABASE, LOGIN, "sql_admin_demo", jwt, pw, "abc123XYZ"):
        assert leaked not in raw
    assert "SERVER_NAME" in raw
    assert "DATABASE_NAME" in raw
    assert "[REDACTED_TOKEN]" in raw
    assert json.loads(raw)["overall"] == "pass"

    # A failed check sets overall='fail' and exit_code=1.
    failed = live_cli_e2e.summarize_results(
        [
            live_cli_e2e.PassResult(
                "P1_core_lifecycle",
                live_cli_e2e.FAIL,
                (live_cli_e2e.CheckResult("drift", live_cli_e2e.FAIL, detail="expected exit 30"),),
            )
        ],
        redactions=redactions,
    )
    assert failed["overall"] == "fail"
    assert failed["exit_code"] == 1


# ------------------------------------------------------------------ cleanup & --keep
def test_cleanup_drops_in_safe_dependency_order_and_blocks_foreign_schema():
    session = FakeSession()
    ext_left = [[("azsqlcd_e2e", "ExtOrderFeed")], []]
    session.respond("azsqlcd:live_e2e_ext_tables */", lambda _: [ext_left.pop(0)] if ext_left else [[]])
    obj_left = [[("azsqlcd_e2e", "vw_OpenOrders", "V"), ("azsqlcd_e2e", "Order", "U")], [], [], []]
    session.respond("azsqlcd:live_objects */", lambda _: [obj_left.pop(0)] if obj_left else [[]])
    session.respond("azsqlcd:live_resumable */", [[]])

    sent = live_cli_e2e.cleanup_disposable_database(session)
    joined = "\n".join(sent)

    assert "DROP EXTERNAL TABLE [azsqlcd_e2e].[ExtOrderFeed];" in joined
    assert joined.index("DROP EXTERNAL TABLE [azsqlcd_e2e].[ExtOrderFeed];") < joined.index(
        "DROP SCHEMA [azsqlcd_e2e];"
    )
    assert joined.index("DROP SCHEMA [azsqlcd_e2e];") < joined.index(
        f"DROP PARTITION SCHEME [{live_cli_e2e.PS_YEAR}];"
    )
    assert joined.index(f"DROP PARTITION SCHEME [{live_cli_e2e.PS_YEAR}];") < joined.index(
        f"DROP PARTITION FUNCTION [{live_cli_e2e.PF_YEAR}];"
    )
    assert joined.index(f"DROP EXTERNAL FILE FORMAT [{live_cli_e2e.EFF_CSV}];") < joined.index(
        f"DROP EXTERNAL DATA SOURCE [{live_cli_e2e.EDS_LAKE}];"
    )
    assert joined.index("DROP TABLE [azsqlcd].[object];") < joined.index("DROP TABLE [azsqlcd].[step];")
    assert joined.index("DROP TABLE [azsqlcd].[step];") < joined.index("DROP TABLE [azsqlcd].[run];")
    assert joined.index("DROP TABLE [azsqlcd].[run];") < joined.index("DROP TABLE [azsqlcd].[meta];")

    # Foreign schema row in external table query must abort before any DROP.
    bad_session = FakeSession()
    bad_session.respond("azsqlcd:live_e2e_ext_tables */", [[("dbo", "Customer")]])
    with pytest.raises(RuntimeError, match="foreign schema 'dbo'"):
        live_cli_e2e.cleanup_disposable_database(bad_session)
    assert writes(bad_session.batches) == []


def test_main_runs_cleanup_by_default_and_skips_final_cleanup_with_keep(tmp_path: Path, monkeypatch):
    def stub_pass(ctx: Any) -> Any:
        return live_cli_e2e.PassResult(
            "P0_preflight", live_cli_e2e.PASS, (live_cli_e2e.CheckResult("stub", live_cli_e2e.PASS),)
        )

    monkeypatch.setattr(live_cli_e2e, "PASS_HANDLERS", {"P0_preflight": stub_pass})

    def make_sessions() -> Sessions:
        s = Sessions(db_name=DATABASE, environment="disposable")
        return s

    # Without --keep: cleanup runs twice (start reset + end cleanup).
    sessions_clean = make_sessions()
    orig_call = sessions_clean.__call__

    def patched_clean() -> FakeSession:
        sess = orig_call()
        sess.respond("azsqlcd:live_e2e_ext_tables */", [[]])
        sess.respond("azsqlcd:live_resumable */", [[]])
        return sess

    out_json = tmp_path / "e2e_out.json"
    code = live_cli_e2e.main(
        base_argv(extra=["--passes", "P0_preflight", "--out", str(out_json)]),
        connect=patched_clean,
    )
    assert code == 0
    assert out_json.is_file()
    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["overall"] == "pass" and report["kept_objects"] is False
    drop_meta_count = sum("DROP TABLE [azsqlcd].[meta];" in b for b in sessions_clean.batches)
    assert drop_meta_count == 2

    # With --keep: cleanup runs only once at start, NOT at end.
    sessions_keep = make_sessions()
    orig_keep = sessions_keep.__call__

    def patched_keep() -> FakeSession:
        sess = orig_keep()
        sess.respond("azsqlcd:live_e2e_ext_tables */", [[]])
        sess.respond("azsqlcd:live_resumable */", [[]])
        return sess

    out_keep = tmp_path / "e2e_keep.json"
    code_keep = live_cli_e2e.main(
        base_argv(extra=["--passes", "P0_preflight", "--keep", "--out", str(out_keep)]),
        connect=patched_keep,
    )
    assert code_keep == 0
    assert json.loads(out_keep.read_text(encoding="utf-8"))["kept_objects"] is True
    drop_meta_keep = sum("DROP TABLE [azsqlcd].[meta];" in b for b in sessions_keep.batches)
    assert drop_meta_keep == 1


# ------------------------------------------------------------------ zero real credentials / public hygiene
def test_script_contains_zero_real_credentials_or_non_placeholder_guids():
    source = Path(live_cli_e2e.__file__).read_text(encoding="utf-8")
    # Every GUID in scripts/live_cli_e2e.py must be an invented 00000000-0000-4000-8000-... placeholder.
    guids = re.findall(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", source)
    assert guids
    assert all(g.startswith("00000000-0000-4000-8000-") for g in guids), guids
    # No hardcoded SQL passwords or JWTs.
    assert not re.search(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.", source)
    assert not re.search(r"(?i)(password|secret)\s*=\s*['\"][^'\"\[\]]{4,}['\"]", source)


def test_p5_optional_security_generates_valid_files_and_invokes_deploy_security(tmp_path: Path):
    """Verify P5's generated security TOML/SQL pass real azsqlcd lint and P5 calls deploy --security."""
    session = FakeSession()
    session.respond("sys.database_principals", [[(1,)]])
    calls: list[list[str]] = []

    def fake_cli(argv: Any, cwd: Any) -> Any:
        args = [str(a) for a in argv]
        calls.append(args)
        if args == ["setup-sql", "--help"]:
            return live_cli_e2e.CliResult(
                tuple(args), 0, "usage: azsqlcd setup-sql [--security]\n", "", "OK", 0.01
            )
        if args[0] == "setup-sql":
            return live_cli_e2e.CliResult(tuple(args), 0, "PRINT N'ok';\nGO\n", "", "OK", 0.01)
        if args[0] == "verify":
            # Run REAL azsqlcd lint on the generated repository to prove schema/security/*.toml is valid!
            code = cli.main(["lint", "--root", str(cwd)])
            return live_cli_e2e.CliResult(
                tuple(args), code, "", "", "OK" if code == 0 else "LINT_FAILED", 0.01
            )
        if args[0] == "build":
            out_dir = Path(args[args.index("--out") + 1])
            out_dir.mkdir(parents=True, exist_ok=True)
            digest = "a" * 64
            (out_dir / "manifest.json").write_text(json.dumps({"digest": digest}), encoding="utf-8")
            return live_cli_e2e.CliResult(tuple(args), 0, f"digest {digest}\n", "", "OK", 0.01)
        return live_cli_e2e.CliResult(tuple(args), 0, "ok\n", "", "OK", 0.01)

    ctx = _make_ctx(tmp_path, with_security=True, inspector=session, cli_fn=fake_cli)
    res = live_cli_e2e.pass_p5_optional_security(ctx)
    assert res.status == live_cli_e2e.PASS, res.checks
    assert any(args[:2] == ["deploy", "--security"] for args in calls), calls
    expected_user = f"azsqlcd-{live_cli_e2e.PROJECT}-{live_cli_e2e.ENV}-security"
    assert any(f"EXECUTE AS USER = N'{expected_user}'" in b for b in session.batches)
