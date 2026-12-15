"""Phase 2.5: -- azsqlcd:ddl escape hatch, azsqlcd fmt, azsqlcd adopt, and plan --connect-only."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from azsqlcd import chain, cli, config, gen, lint, plan, release, runner, state, tables
from azsqlcd.errors import ToolError
from azsqlcd.session import AccessToken
from support.fake_database import FakeDatabase


class _Tokens:
    def get(self) -> AccessToken:
        return AccessToken("fake-token", int((datetime.now(UTC) + timedelta(hours=1)).timestamp()))


_AUDIT = runner.Audit(triggering_actor="ci", ci_actor="ci", ci_run_url="https://ci.example/runs/1")


def _toml(
    *, allow_unmodelled_ddl: bool = False, data_batches: bool = False, unmanaged: tuple[str, ...] = ()
) -> str:
    extra_project = ""
    if allow_unmodelled_ddl:
        extra_project += "allow_unmodelled_ddl = true\n"
    if data_batches:
        extra_project += "data_batches = true\n"
    unmanaged_block = ""
    if unmanaged:
        items = ", ".join(f'"{u}"' for u in unmanaged)
        unmanaged_block = f"\n[unmanaged]\nobjects = [{items}]\n"
    return (
        "[project]\n"
        'name = "sales"\n'
        'tenant_id = "00000000-0000-0000-0000-000000000000"\n'
        "table_model = true\n"
        "min_token_minutes = 20\n"
        f"{extra_project}\n"
        "[identities]\n"
        'plan_dev = "00000000-0000-0000-0000-000000000001"\n'
        'deploy_dev = "00000000-0000-0000-0000-000000000002"\n\n'
        "[env.dev]\n"
        'plan_identity = "plan_dev"\n'
        'deploy_identity = "deploy_dev"\n'
        'drift = "report"\n'
        "lock_timeout_ms = 30000\n"
        "applock_wait_s = 600\n"
        "job_timeout_minutes = 120\n"
        "gated = false\n"
        'targets = [{ id = "sales-dev", server = "fake-server.database.windows.net", database = "sales" }]\n'
        f"{unmanaged_block}"
    )


def _bundle(files: dict[str, str], seq: int = 1, commit: str = "a" * 40) -> release.Bundle:
    raw = {k: v.encode("utf-8") for k, v in files.items()}
    added = {
        k.removeprefix("migrations/"): seq for k in raw if k.startswith("migrations/") and k.endswith(".sql")
    }
    manifest = release.Manifest(
        commit=commit,
        release_seq=seq,
        files=tuple((k, hashlib.sha256(v).hexdigest()) for k, v in sorted(raw.items())),
        chain_added_in=added,
    )
    return release.Bundle(manifest=manifest, files=raw)


def _sum(entries: list[tuple[str, str, str]]) -> str:
    lines = ["azsqlcd-sum 1"]
    for file, body, mode in entries:
        sha = chain.file_sha256(body.encode("utf-8"))
        lines.append(f"{file} sha256:{sha} {mode}")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------ 2.5a -- azsqlcd:ddl escape hatch
def test_ddl_batch_parsing_and_updates_directive():
    text = (
        "-- azsqlcd:migration 0001__custom_ddl\n"
        "-- azsqlcd:mode tx\n"
        "-- azsqlcd:ddl\n"
        "-- azsqlcd:updates [sales].[Order]\n"
        "-- azsqlcd:allow UNMODELLED_DDL batch reason: custom statistics and option\n"
        "CREATE STATISTICS [ST_Order_Status] ON [sales].[Order] ([Status]);\n"
    )
    mig = chain.parse_migration(text, "0001__custom_ddl.sql")
    assert len(mig.batches) == 1
    batch = mig.batches[0]
    assert batch.kind == "ddl"
    assert batch.updates == ("TABLE:[sales].[Order]",)

    # updates outside ddl batch is rejected
    with pytest.raises(ToolError) as err:
        chain.parse_migration(
            "-- azsqlcd:migration 0001__bad\n"
            "-- azsqlcd:mode tx\n"
            "-- azsqlcd:updates [sales].[Order]\n"
            "CREATE SCHEMA [sales];\n",
            "0001__bad.sql",
        )
    assert err.value.reason_code == "MIGRATION_INVALID"

    # ddl with trailing text is rejected
    with pytest.raises(ToolError) as err2:
        chain.parse_migration(
            "-- azsqlcd:migration 0001__bad\n"
            "-- azsqlcd:mode tx\n"
            "-- azsqlcd:ddl extra\n"
            "CREATE STATISTICS [ST] ON [sales].[Order] ([Status]);\n",
            "0001__bad.sql",
        )
    assert err2.value.reason_code == "MIGRATION_INVALID"


@pytest.mark.parametrize(
    ("sql", "expected_code"),
    [
        ("INSERT INTO [sales].[Order] ([OrderId]) VALUES (1);", "DDL_DML_FORBIDDEN"),
        ("UPDATE [sales].[Order] SET [Status] = 1 WHERE [OrderId] = 1;", "DDL_DML_FORBIDDEN"),
        ("DELETE FROM [sales].[Order] WHERE [OrderId] = 1;", "DDL_DML_FORBIDDEN"),
        (
            "MERGE [sales].[Order] AS t USING [sales].[Stage] AS s "
            "ON t.[OrderId] = s.[OrderId] WHEN MATCHED THEN DELETE;",
            "DDL_DML_FORBIDDEN",
        ),
        ("TRUNCATE TABLE [sales].[Order];", "DDL_DML_FORBIDDEN"),
        ("SELECT [OrderId] INTO [sales].[Copy] FROM [sales].[Order];", "DDL_DML_FORBIDDEN"),
        ("COMMIT TRANSACTION;", "FORBIDDEN_TOKEN"),
        ("SET XACT_ABORT OFF;", "FORBIDDEN_TOKEN"),
        ("GRANT SELECT ON [sales].[Order] TO [app_reader];", "SECURITY_STATEMENT"),
        ("CREATE STATISTICS [ST] ON [otherdb].[sales].[Order] ([Status]);", "THREE_PART_NAME"),
        ("CREATE STATISTICS [ST] ON [sales].[Order] ([Status];", "PAR001"),
    ],
)
def test_ddl_batch_rejects_dml_tx_sabotage_security_and_invalid_sql(sql: str, expected_code: str):
    mig_text = (
        "-- azsqlcd:migration 0001__bad_ddl\n"
        "-- azsqlcd:mode tx\n"
        "-- azsqlcd:ddl\n"
        "-- azsqlcd:allow UNMODELLED_DDL batch reason: test\n"
        f"{sql}\n"
    )
    files = {
        "azsqlcd.toml": _toml(allow_unmodelled_ddl=True).encode("utf-8"),
        "migrations/migrations.sum": _sum([("0001__bad_ddl.sql", mig_text, "tx")]).encode("utf-8"),
        "migrations/0001__bad_ddl.sql": mig_text.encode("utf-8"),
    }
    codes = {f.code for f in lint.lint_repo(files)}
    assert expected_code in codes


def test_ddl_batch_allows_update_statistics_and_blocks_secrets():
    ok_mig = (
        "-- azsqlcd:migration 0001__stats\n"
        "-- azsqlcd:mode tx\n"
        "-- azsqlcd:ddl\n"
        "-- azsqlcd:allow UNMODELLED_DDL batch reason: refresh filtered stats\n"
        "UPDATE STATISTICS [sales].[Order] WITH FULLSCAN;\n"
    )
    ok_files = {
        "azsqlcd.toml": _toml(allow_unmodelled_ddl=True).encode("utf-8"),
        "migrations/migrations.sum": _sum([("0001__stats.sql", ok_mig, "tx")]).encode("utf-8"),
        "migrations/0001__stats.sql": ok_mig.encode("utf-8"),
    }
    assert lint.lint_repo(ok_files) == []

    secret_mig = (
        "-- azsqlcd:migration 0001__sec\n"
        "-- azsqlcd:mode tx\n"
        "-- azsqlcd:ddl\n"
        "-- azsqlcd:allow UNMODELLED_DDL batch reason: secret test\n"
        "CREATE DATABASE SCOPED CREDENTIAL [c] WITH IDENTITY = 'u', SECRET = 'hunter2';\n"
    )
    sec_files = {
        "azsqlcd.toml": _toml(allow_unmodelled_ddl=True).encode("utf-8"),
        "migrations/migrations.sum": _sum([("0001__sec.sql", secret_mig, "tx")]).encode("utf-8"),
        "migrations/0001__sec.sql": secret_mig.encode("utf-8"),
    }
    assert "SECRET_LITERAL" in {f.code for f in lint.lint_repo(sec_files)}


def test_ddl_batch_updates_proves_table_change_and_plan_enforces_flag():
    schema_sql = "CREATE SCHEMA [sales];\n"
    table_v1 = (
        "CREATE TABLE [sales].[Order] (\n"
        "    [OrderId] int NOT NULL,\n"
        "    CONSTRAINT [PK_Order] PRIMARY KEY CLUSTERED ([OrderId])\n"
        ");\n"
    )
    table_v2 = (
        "CREATE TABLE [sales].[Order] (\n"
        "    [OrderId] int NOT NULL,\n"
        "    [Notes] nvarchar(100) NULL,\n"
        "    CONSTRAINT [PK_Order] PRIMARY KEY CLUSTERED ([OrderId])\n"
        ");\n"
    )
    mig1 = (
        "-- azsqlcd:migration 0001__init\n"
        "-- azsqlcd:mode tx\n"
        "CREATE SCHEMA [sales];\n"
        "GO\n"
        "CREATE TABLE [sales].[Order] (\n"
        "    [OrderId] int NOT NULL,\n"
        "    CONSTRAINT [PK_Order] PRIMARY KEY CLUSTERED ([OrderId])\n"
        ");\n"
    )
    mig2 = (
        "-- azsqlcd:migration 0002__hand_rebuild\n"
        "-- azsqlcd:mode tx\n"
        "-- azsqlcd:ddl\n"
        "-- azsqlcd:updates [sales].[Order]\n"
        "-- azsqlcd:allow UNMODELLED_DDL batch reason: hand-written table rebuild\n"
        "ALTER TABLE [sales].[Order] ADD [Notes] nvarchar(100) NULL;\n"
    )
    base_files = {
        "azsqlcd.toml": _toml(allow_unmodelled_ddl=True).encode("utf-8"),
        "schema/schemas/sales.sql": schema_sql.encode("utf-8"),
        "schema/tables/sales.Order.sql": table_v1.encode("utf-8"),
        "migrations/migrations.sum": _sum([("0001__init.sql", mig1, "tx")]).encode("utf-8"),
        "migrations/0001__init.sql": mig1.encode("utf-8"),
    }
    head_files = {
        "azsqlcd.toml": _toml(allow_unmodelled_ddl=True).encode("utf-8"),
        "schema/schemas/sales.sql": schema_sql.encode("utf-8"),
        "schema/tables/sales.Order.sql": table_v2.encode("utf-8"),
        "migrations/migrations.sum": _sum(
            [("0001__init.sql", mig1, "tx"), ("0002__hand_rebuild.sql", mig2, "tx")]
        ).encode("utf-8"),
        "migrations/0001__init.sql": mig1.encode("utf-8"),
        "migrations/0002__hand_rebuild.sql": mig2.encode("utf-8"),
    }
    # Proof passes when -- azsqlcd:updates [sales].[Order] is present
    assert gen.prove(base_files, head_files) == []

    # Plan refuses DDL_BATCH_FORBIDDEN when allow_unmodelled_ddl = false
    cfg_off = config.load_config(_toml(allow_unmodelled_ddl=False))
    db = FakeDatabase("sales", setup_sql=state.setup_sql(cfg_off, "dev", "sales-dev"))
    b_off = _bundle(
        {
            "azsqlcd.toml": _toml(allow_unmodelled_ddl=False),
            "schema/schemas/sales.sql": schema_sql,
            "schema/tables/sales.Order.sql": table_v2,
            "migrations/migrations.sum": _sum(
                [("0001__init.sql", mig1, "tx"), ("0002__hand_rebuild.sql", mig2, "tx")]
            ),
            "migrations/0001__init.sql": mig1,
            "migrations/0002__hand_rebuild.sql": mig2,
        }
    )
    with pytest.raises(ToolError) as err:
        plan.compute_plan(
            b_off,
            cfg_off,
            "dev",
            "sales-dev",
            db.session(),
            tool_version="0.3.0",
            tool_digest="0" * 64,
            open_second_session=db.session,
            table_hooks=tables.Hooks(b_off, cfg_off, env="dev"),
        )
    assert err.value.reason_code == "DDL_BATCH_FORBIDDEN"

    # Plan & deploy succeed when allow_unmodelled_ddl = true and read-back validates [sales].[Order]
    cfg_on = config.load_config(_toml(allow_unmodelled_ddl=True))
    b_on = _bundle(
        {
            "azsqlcd.toml": _toml(allow_unmodelled_ddl=True),
            "schema/schemas/sales.sql": schema_sql,
            "schema/tables/sales.Order.sql": table_v2,
            "migrations/migrations.sum": _sum(
                [("0001__init.sql", mig1, "tx"), ("0002__hand_rebuild.sql", mig2, "tx")]
            ),
            "migrations/0001__init.sql": mig1,
            "migrations/0002__hand_rebuild.sql": mig2,
        }
    )
    hooks = tables.Hooks(b_on, cfg_on, env="dev")
    p = plan.compute_plan(
        b_on,
        cfg_on,
        "dev",
        "sales-dev",
        db.session(),
        tool_version="0.3.0",
        tool_digest="0" * 64,
        open_second_session=db.session,
        table_hooks=hooks,
    )
    assert any(t.key == "TABLE:[sales].[Order]" for t in p.touched)
    rep = runner.deploy(
        b_on,
        cfg_on,
        "dev",
        "sales-dev",
        expect_plan=p,
        inline_plan=False,
        audit=_AUDIT,
        tool_version="0.3.0",
        tool_digest="0" * 64,
        session_factory=db.session,
        token_provider=_Tokens(),
        table_hooks=hooks,
    )
    assert rep.exit_code == 0
    assert db.model["TABLE:[sales].[Order]"].column("Notes") is not None


# ------------------------------------------------------------------ 2.5b azsqlcd fmt
def test_fmt_and_fmt_check_on_table_files(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    (tmp_path / "azsqlcd.toml").write_text(_toml(), encoding="utf-8")
    (tmp_path / "schema/schemas").mkdir(parents=True)
    (tmp_path / "schema/tables").mkdir(parents=True)
    (tmp_path / "schema/schemas/sales.sql").write_text("CREATE SCHEMA sales;\n", encoding="utf-8")
    unformatted = (
        "CREATE TABLE sales.[Order] (OrderId int NOT NULL, "
        "CONSTRAINT PK_Order PRIMARY KEY CLUSTERED (OrderId));\r\n"
    )
    table_file = tmp_path / "schema/tables/sales.Order.sql"
    table_file.write_bytes(b"\xef\xbb\xbf" + unformatted.encode("utf-8"))

    # --check fails with exit 22 FMT_CHECK_FAILED and does NOT modify files
    rc = cli.main(["fmt", "--check", "--root", str(tmp_path)])
    assert rc == 22
    assert "FMT_CHECK_FAILED" in capsys.readouterr().err
    assert table_file.read_bytes().startswith(b"\xef\xbb\xbf")

    # fmt rewrites to canonical NF000 LF form without BOM
    rc2 = cli.main(["fmt", "--root", str(tmp_path)])
    assert rc2 == 0
    out = capsys.readouterr().out
    assert "formatted schema/tables/sales.Order.sql" in out
    written = table_file.read_bytes()
    assert not written.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in written
    assert b"CREATE TABLE [sales].[Order]" in written

    # --check now passes cleanly
    rc3 = cli.main(["fmt", "--check", "--root", str(tmp_path)])
    assert rc3 == 0
    assert "all in canonical NF000 form" in capsys.readouterr().out


# ------------------------------------------------------------------ 2.5c plan --connect-only
def test_plan_connect_only_read_only_and_refusals(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    cfg_text = _toml()
    (tmp_path / "azsqlcd.toml").write_text(cfg_text, encoding="utf-8")
    cfg = config.load_config(cfg_text)
    db = FakeDatabase("sales", setup_sql=state.setup_sql(cfg, "dev", "sales-dev"))

    out_dir = tmp_path / "out"
    rc = cli.main(
        [
            "plan",
            "--connect-only",
            "--root",
            str(tmp_path),
            "--env",
            "dev",
            "--target",
            "sales-dev",
            "--out",
            str(out_dir),
        ],
        session_factory=db.session,
        token_provider=_Tokens(),
    )
    assert rc == 0
    stdout = capsys.readouterr().out
    assert "connect-only OK" in stdout
    assert "VIEW DEFINITION=yes" in stdout
    assert db.ddl == []
    assert (out_dir / "connect-check.json").is_file()
    payload = json.loads((out_dir / "connect-check.json").read_text(encoding="utf-8"))
    assert payload["has_view_definition"] is True
    assert payload["database"] == "sales"

    # Missing VIEW DEFINITION refuses with exit 22 NO_VIEW_DEFINITION
    db.has_view_definition = False
    rc_perm = cli.main(
        ["plan", "--connect-only", "--root", str(tmp_path), "--env", "dev", "--target", "sales-dev"],
        session_factory=db.session,
        token_provider=_Tokens(),
    )
    assert rc_perm == 22
    assert "NO_VIEW_DEFINITION" in capsys.readouterr().err

    # Uninitialised database refuses with STATE_MISSING
    empty_db = FakeDatabase("sales")
    rc_empty = cli.main(
        ["plan", "--connect-only", "--root", str(tmp_path), "--env", "dev", "--target", "sales-dev"],
        session_factory=empty_db.session,
        token_provider=_Tokens(),
    )
    assert rc_empty == 22
    assert "STATE_MISSING" in capsys.readouterr().err


# ------------------------------------------------------------------ 2.5d azsqlcd adopt
def test_adopt_module_and_table_and_refusals(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    cfg_text = _toml(unmanaged=("PROCEDURE:[sales].[usp_Legacy]",))
    (tmp_path / "azsqlcd.toml").write_text(cfg_text, encoding="utf-8")
    cfg = config.load_config(cfg_text)
    db = FakeDatabase("sales", setup_sql=state.setup_sql(cfg, "dev", "sales-dev"))
    db.out_of_band(
        "CREATE SCHEMA [sales];",
        "CREATE TABLE [sales].[Legacy] ([Id] int NOT NULL, "
        "CONSTRAINT [PK_Legacy] PRIMARY KEY CLUSTERED ([Id]));",
        "CREATE PROCEDURE [sales].[usp_Legacy] AS SELECT 1 AS [Legacy];",
    )

    # Adopt procedure
    rc = cli.main(
        [
            "adopt",
            "--root",
            str(tmp_path),
            "--env",
            "dev",
            "--target",
            "sales-dev",
            "--object",
            "PROCEDURE:[sales].[usp_Legacy]",
        ],
        session_factory=db.session,
        token_provider=_Tokens(),
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "schema/procedures/sales.usp_Legacy.sql" in out
    assert "[unmanaged] objects" in out
    assert (tmp_path / "schema/procedures/sales.usp_Legacy.sql").is_file()
    assert "CREATE OR ALTER PROCEDURE [sales].[usp_Legacy]" in (
        tmp_path / "schema/procedures/sales.usp_Legacy.sql"
    ).read_text(encoding="utf-8")

    # Second adopt without --overwrite refuses with ADOPT_FILE_EXISTS
    rc_dup = cli.main(
        [
            "adopt",
            "--root",
            str(tmp_path),
            "--env",
            "dev",
            "--target",
            "sales-dev",
            "--object",
            "PROCEDURE:[sales].[usp_Legacy]",
        ],
        session_factory=db.session,
        token_provider=_Tokens(),
    )
    assert rc_dup == 22
    assert "ADOPT_FILE_EXISTS" in capsys.readouterr().err

    # With --overwrite succeeds
    rc_over = cli.main(
        [
            "adopt",
            "--root",
            str(tmp_path),
            "--env",
            "dev",
            "--target",
            "sales-dev",
            "--object",
            "PROCEDURE:[sales].[usp_Legacy]",
            "--overwrite",
        ],
        session_factory=db.session,
        token_provider=_Tokens(),
    )
    assert rc_over == 0
    capsys.readouterr()

    # Adopt table
    rc_tbl = cli.main(
        [
            "adopt",
            "--root",
            str(tmp_path),
            "--env",
            "dev",
            "--target",
            "sales-dev",
            "--object",
            "TABLE:[sales].[Legacy]",
        ],
        session_factory=db.session,
        token_provider=_Tokens(),
    )
    assert rc_tbl == 0
    assert (tmp_path / "schema/tables/sales.Legacy.sql").is_file()
    assert "CREATE TABLE [sales].[Legacy]" in (tmp_path / "schema/tables/sales.Legacy.sql").read_text(
        encoding="utf-8"
    )
    capsys.readouterr()

    # Missing object -> ADOPT_NOT_FOUND
    rc_missing = cli.main(
        [
            "adopt",
            "--root",
            str(tmp_path),
            "--env",
            "dev",
            "--target",
            "sales-dev",
            "--object",
            "TABLE:[sales].[NoSuchTable]",
        ],
        session_factory=db.session,
        token_provider=_Tokens(),
    )
    assert rc_missing == 22
    assert "ADOPT_NOT_FOUND" in capsys.readouterr().err

    # Invalid key -> ADOPT_INVALID
    rc_bad = cli.main(
        [
            "adopt",
            "--root",
            str(tmp_path),
            "--env",
            "dev",
            "--target",
            "sales-dev",
            "--object",
            "not-a-key",
        ],
        session_factory=db.session,
        token_provider=_Tokens(),
    )
    assert rc_bad == 22
    assert "ADOPT_INVALID" in capsys.readouterr().err

    # Read-only guarantee: adopt sent zero DDL
    assert db.ddl == []
