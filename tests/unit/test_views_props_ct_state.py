"""Phase 2.3 & 2.4: indexed views, extended properties, Change Tracking, and state-transition DDL."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from azsqlcd import (
    catalog,
    catalog_tables,
    config,
    diff,
    emit,
    lint,
    modules,
    onboard,
    parse,
    plan,
    release,
    replay,
    runner,
    state,
    tables,
)
from azsqlcd.chain import MigrationBatch
from azsqlcd.errors import ToolError
from azsqlcd.model import (
    AddExtendedProperty,
    AlterConstraintState,
    AlterIndexState,
    AlterTriggerState,
    ChangeTracking,
    DropExtendedProperty,
    ExtendedProperty,
    Model,
    Schema,
    SetChangeTracking,
    Table,
    UpdateExtendedProperty,
)
from azsqlcd.session import AccessToken
from support.fake_database import FakeDatabase
from unit.test_catalog_tables import extended_rows_from_model, rows_from_model, session_for


class _Tokens:
    def get(self) -> AccessToken:
        return AccessToken("fake-token", int((datetime.now(UTC) + timedelta(hours=1)).timestamp()))


_TOML = """
[project]
name = "sales"
tenant_id = "00000000-0000-0000-0000-000000000000"
table_model = true
min_token_minutes = 20

[identities]
plan_dev = "00000000-0000-0000-0000-000000000001"
deploy_dev = "00000000-0000-0000-0000-000000000002"

[env.dev]
plan_identity = "plan_dev"
deploy_identity = "deploy_dev"
drift = "report"
lock_timeout_ms = 30000
applock_wait_s = 600
job_timeout_minutes = 120
gated = false
targets = [{ id = "sales-dev", server = "fake-server.database.windows.net", database = "sales" }]
"""


def _setup_db() -> tuple[config.Config, FakeDatabase]:
    cfg = config.load_config(_TOML)
    script = state.setup_sql(cfg, "dev", "sales-dev")
    return cfg, FakeDatabase("sales", setup_sql=script)


def _bundle(files: dict[str, str], seq: int = 1, commit: str = "a" * 40) -> release.Bundle:
    raw = {k: v.encode("utf-8") for k, v in files.items()}
    raw.setdefault("azsqlcd.toml", _TOML.encode("utf-8"))
    manifest = release.Manifest(
        commit=commit,
        release_seq=seq,
        files=tuple((k, hashlib.sha256(v).hexdigest()) for k, v in sorted(raw.items())),
        chain_added_in={},
    )
    return release.Bundle(manifest=manifest, files=raw)


_AUDIT = runner.Audit(triggering_actor="ci", ci_actor="ci", ci_run_url="https://ci.example/runs/1")


def _deploy(
    db: FakeDatabase,
    cfg: config.Config,
    bundle: release.Bundle,
) -> runner.Report:
    hooks = tables.Hooks(bundle, cfg, env="dev")
    computed = plan.compute_plan(
        bundle,
        cfg,
        "dev",
        "sales-dev",
        db.session(),
        tool_version="0.3.0",
        tool_digest="0" * 64,
        open_second_session=db.session,
        table_hooks=hooks,
    )
    return runner.deploy(
        bundle,
        cfg,
        "dev",
        "sales-dev",
        expect_plan=computed,
        inline_plan=False,
        audit=_AUDIT,
        tool_version="0.3.0",
        tool_digest="0" * 64,
        session_factory=db.session,
        token_provider=_Tokens(),
        table_hooks=hooks,
    )


# ------------------------------------------------------------------ 2.3 Indexed views
def test_indexed_view_parses_and_rejects_invalid_trailing_batches():
    view_sql = (
        "CREATE OR ALTER VIEW [sales].[vw_OrderTotals]\n"
        "WITH SCHEMABINDING AS\n"
        "SELECT [CustomerId], COUNT_BIG(*) AS [Cnt] FROM [sales].[Order] GROUP BY [CustomerId];\n"
        "GO\n"
        "CREATE UNIQUE CLUSTERED INDEX [IX_vw_OrderTotals] ON [sales].[vw_OrderTotals] ([CustomerId]);\n"
        "GO\n"
        "CREATE NONCLUSTERED INDEX [IX_vw_OrderTotals_Cnt] ON [sales].[vw_OrderTotals] ([Cnt]);\n"
        "GO\n"
        "EXEC sys.sp_addextendedproperty @name = N'MS_Description', @value = N'Order counts per customer', "
        "@level0type = N'SCHEMA', @level0name = N'sales', "
        "@level1type = N'VIEW', @level1name = N'vw_OrderTotals';\n"
    )
    mod = modules.read_module("schema/views/sales.vw_OrderTotals.sql", view_sql.encode("utf-8"))
    assert mod.schema_bound is True
    assert mod.view_index_names == ("IX_vw_OrderTotals", "IX_vw_OrderTotals_Cnt")
    assert len(mod.view_indexes) == 2
    assert len(mod.extended_properties) == 1
    assert len(mod.all_batches) == 4
    assert "CREATE UNIQUE CLUSTERED INDEX" not in mod.definition_text

    # Non-schemabound view cannot declare an index
    plain_view = (
        "CREATE OR ALTER VIEW [sales].[vw_Plain] AS SELECT 1 AS [A];\n"
        "GO\n"
        "CREATE UNIQUE CLUSTERED INDEX [IX_Plain] ON [sales].[vw_Plain] ([A]);\n"
    )
    with pytest.raises(ToolError) as exc:
        modules.read_module("schema/views/sales.vw_Plain.sql", plain_view.encode("utf-8"))
    assert exc.value.reason_code == "MODULE_INVALID"

    # First index must be UNIQUE CLUSTERED
    non_unique = (
        "CREATE OR ALTER VIEW [sales].[vw_Bad] WITH SCHEMABINDING AS SELECT 1 AS [A];\n"
        "GO\n"
        "CREATE NONCLUSTERED INDEX [IX_Bad] ON [sales].[vw_Bad] ([A]);\n"
    )
    with pytest.raises(ToolError) as exc:
        modules.read_module("schema/views/sales.vw_Bad.sql", non_unique.encode("utf-8"))
    assert exc.value.reason_code == "MODULE_INVALID"
    assert "UNIQUE CLUSTERED" in exc.value.message


def test_indexed_view_closed_loop_create_alter_rebuild_and_drift():
    cfg, db = _setup_db()
    db.out_of_band(
        "CREATE SCHEMA [sales];",
        "CREATE TABLE [sales].[Order] ([OrderId] int NOT NULL, [CustomerId] int NOT NULL, "
        "CONSTRAINT [PK_Order] PRIMARY KEY CLUSTERED ([OrderId]));",
    )
    schema_sql = "CREATE SCHEMA [sales];\n"
    table_sql = (
        "CREATE TABLE [sales].[Order] (\n"
        "    [OrderId] int NOT NULL,\n"
        "    [CustomerId] int NOT NULL,\n"
        "    CONSTRAINT [PK_Order] PRIMARY KEY CLUSTERED ([OrderId])\n"
        ");\n"
    )
    view_v1 = (
        "CREATE OR ALTER VIEW [sales].[vw_OrderTotals]\n"
        "WITH SCHEMABINDING AS\n"
        "SELECT [CustomerId], COUNT_BIG(*) AS [Cnt] FROM [sales].[Order] GROUP BY [CustomerId];\n"
        "GO\n"
        "CREATE UNIQUE CLUSTERED INDEX [IX_vw_OrderTotals] ON [sales].[vw_OrderTotals] ([CustomerId]);\n"
    )
    b1 = _bundle(
        {
            "schema/schemas/sales.sql": schema_sql,
            "schema/tables/sales.Order.sql": table_sql,
            "schema/views/sales.vw_OrderTotals.sql": view_v1,
        },
        seq=1,
    )
    # Baseline the schema and table first, then deploy release 1 creating the indexed view
    hooks1 = tables.Hooks(b1, cfg, env="dev")
    onboard.baseline(
        db.session(),
        b1,
        cfg,
        "dev",
        "sales-dev",
        report_only=False,
        confirm_database="sales",
        tool_version="0.3.0",
        tool_digest="0" * 64,
        table_hooks=hooks1,
    )
    rep1 = _deploy(db, cfg, b1)
    assert rep1.exit_code == 0
    assert db.unknown == []
    assert catalog.view_indexes(db.session(), ["VIEW:[sales].[vw_OrderTotals]"]) == {
        "VIEW:[sales].[vw_OrderTotals]": [{"name": "IX_vw_OrderTotals", "unique": True, "clustered": True}]
    }
    # No drift immediately after deploy
    dr0 = onboard.drift(db.session(), b1, cfg, "dev", "sales-dev", hooks1)
    assert not dr0.has_drift

    # Release 2 alters the indexed view body AND adds a second nonclustered index
    view_v2 = (
        "CREATE OR ALTER VIEW [sales].[vw_OrderTotals]\n"
        "WITH SCHEMABINDING AS\n"
        "SELECT [CustomerId], COUNT_BIG(*) AS [Cnt], SUM(ISNULL([OrderId], 0)) AS [SumId] "
        "FROM [sales].[Order] GROUP BY [CustomerId];\n"
        "GO\n"
        "CREATE UNIQUE CLUSTERED INDEX [IX_vw_OrderTotals] ON [sales].[vw_OrderTotals] ([CustomerId]);\n"
        "GO\n"
        "CREATE NONCLUSTERED INDEX [IX_vw_OrderTotals_Cnt] ON [sales].[vw_OrderTotals] ([Cnt]);\n"
    )
    b2 = _bundle(
        {
            "schema/schemas/sales.sql": schema_sql,
            "schema/tables/sales.Order.sql": table_sql,
            "schema/views/sales.vw_OrderTotals.sql": view_v2,
        },
        seq=2,
        commit="b" * 40,
    )
    hooks2 = tables.Hooks(b2, cfg, env="dev")
    p2 = plan.compute_plan(
        b2,
        cfg,
        "dev",
        "sales-dev",
        db.session(),
        tool_version="0.3.0",
        tool_digest="0" * 64,
        open_second_session=db.session,
        table_hooks=hooks2,
    )
    assert any("REBUILD_INDEXED_VIEW" in n for n in p2.notes)
    rep2 = runner.deploy(
        b2,
        cfg,
        "dev",
        "sales-dev",
        expect_plan=p2,
        inline_plan=False,
        audit=_AUDIT,
        tool_version="0.3.0",
        tool_digest="0" * 64,
        session_factory=db.session,
        token_provider=_Tokens(),
        table_hooks=hooks2,
    )
    assert rep2.exit_code == 0
    assert [
        ix["name"]
        for ix in catalog.view_indexes(db.session(), ["VIEW:[sales].[vw_OrderTotals]"])[
            "VIEW:[sales].[vw_OrderTotals]"
        ]
    ] == [
        "IX_vw_OrderTotals",
        "IX_vw_OrderTotals_Cnt",
    ]
    assert not onboard.drift(db.session(), b2, cfg, "dev", "sales-dev", hooks2).has_drift

    # Out-of-band index added to the indexed view -> drift + refused INDEXED_VIEW on next alter
    db.out_of_band("CREATE NONCLUSTERED INDEX [IX_Sneaky] ON [sales].[vw_OrderTotals] ([SumId]);")
    dr1 = onboard.drift(db.session(), b2, cfg, "dev", "sales-dev", hooks2)
    assert dr1.has_drift
    assert any(item.property == "view_indexes" for item in dr1.items)


def test_undeclared_index_on_indexed_view_is_still_refused():
    cfg, db = _setup_db()
    db.out_of_band(
        "CREATE SCHEMA [sales];",
        "CREATE TABLE [sales].[Order] ([OrderId] int NOT NULL, [CustomerId] int NOT NULL, "
        "CONSTRAINT [PK_Order] PRIMARY KEY CLUSTERED ([OrderId]));",
    )
    schema_sql = "CREATE SCHEMA [sales];\n"
    table_sql = (
        "CREATE TABLE [sales].[Order] (\n"
        "    [OrderId] int NOT NULL,\n"
        "    [CustomerId] int NOT NULL,\n"
        "    CONSTRAINT [PK_Order] PRIMARY KEY CLUSTERED ([OrderId])\n"
        ");\n"
    )
    view_v1 = (
        "CREATE OR ALTER VIEW [sales].[vw_OrderTotals]\n"
        "WITH SCHEMABINDING AS\n"
        "SELECT [CustomerId], COUNT_BIG(*) AS [Cnt] FROM [sales].[Order] GROUP BY [CustomerId];\n"
        "GO\n"
        "CREATE UNIQUE CLUSTERED INDEX [IX_vw_OrderTotals] ON [sales].[vw_OrderTotals] ([CustomerId]);\n"
    )
    b1 = _bundle(
        {
            "schema/schemas/sales.sql": schema_sql,
            "schema/tables/sales.Order.sql": table_sql,
            "schema/views/sales.vw_OrderTotals.sql": view_v1,
        },
        seq=1,
    )
    hooks1 = tables.Hooks(b1, cfg, env="dev")
    onboard.baseline(
        db.session(),
        b1,
        cfg,
        "dev",
        "sales-dev",
        report_only=False,
        confirm_database="sales",
        tool_version="0.3.0",
        tool_digest="0" * 64,
        table_hooks=hooks1,
    )
    assert _deploy(db, cfg, b1).exit_code == 0
    # Drop declared index from the file while live still has it -> refused INDEXED_VIEW!
    view_v2_no_ix = (
        "CREATE OR ALTER VIEW [sales].[vw_OrderTotals]\n"
        "WITH SCHEMABINDING AS\n"
        "SELECT [CustomerId], COUNT_BIG(*) AS [Cnt] FROM [sales].[Order] GROUP BY [CustomerId];\n"
    )
    b2 = _bundle(
        {
            "schema/schemas/sales.sql": schema_sql,
            "schema/tables/sales.Order.sql": table_sql,
            "schema/views/sales.vw_OrderTotals.sql": view_v2_no_ix,
        },
        seq=2,
        commit="c" * 40,
    )
    with pytest.raises(ToolError) as exc:
        plan.compute_plan(
            b2,
            cfg,
            "dev",
            "sales-dev",
            db.session(),
            tool_version="0.3.0",
            tool_digest="0" * 64,
            table_hooks=tables.Hooks(b2, cfg, env="dev"),
        )
    assert exc.value.reason_code == "INDEXED_VIEW"


# ------------------------------------------------------------------ 2.4 Extended properties & Change Tracking
def test_change_tracking_and_extended_properties_roundtrip_and_catalog():
    table_sql = (
        "CREATE TABLE [sales].[Order] (\n"
        "    [OrderId] int NOT NULL,\n"
        "    [Status] tinyint NOT NULL,\n"
        "    CONSTRAINT [PK_Order] PRIMARY KEY CLUSTERED ([OrderId])\n"
        ");\n"
        "GO\n"
        "ALTER TABLE [sales].[Order] ENABLE CHANGE_TRACKING WITH (TRACK_COLUMNS_UPDATED = ON);\n"
        "GO\n"
        "EXEC sys.sp_addextendedproperty @name = N'MS_Description', @value = N'Customer orders', "
        "@level0type = N'SCHEMA', @level0name = N'sales', @level1type = N'TABLE', @level1name = N'Order';\n"
        "GO\n"
        "EXEC sys.sp_addextendedproperty @name = N'MS_Description', @value = N'Primary key', "
        "@level0type = N'SCHEMA', @level0name = N'sales', @level1type = N'TABLE', @level1name = N'Order', "
        "@level2type = N'COLUMN', @level2name = N'OrderId';\n"
    )
    (obj,) = parse.parse_object_file(table_sql, "schema/tables/sales.Order.sql")
    assert isinstance(obj, Table)
    assert obj.change_tracking == ChangeTracking(True)
    assert len(obj.extended_properties) == 2
    assert emit.token_roundtrip_differences(table_sql, "schema/tables/sales.Order.sql") == []
    assert emit.emit_object_file(obj) == table_sql

    # Catalog round-trip via read_model(include_extended=True)
    model = Model([Schema("sales"), obj])
    rows = rows_from_model(model) | extended_rows_from_model(model)
    read = catalog_tables.read_model(session_for(rows), include_extended=True)
    assert read.model == model
    assert read.captures["TABLE:[sales].[Order]"]["change_tracking"] == {"track_columns_updated": True}
    assert len(read.captures["TABLE:[sales].[Order]"]["extended_properties"]) == 2


def test_change_tracking_requires_pk_and_diff_replays_cleanly():
    no_pk = parse.parse_object_file(
        "CREATE TABLE [sales].[Heap] ([Id] int NOT NULL);\n", "schema/tables/sales.Heap.sql"
    )[0]
    with pytest.raises(replay.ReplayError, match="requires a PRIMARY KEY"):
        replay.apply(Model([Schema("sales"), no_pk]), SetChangeTracking("sales", "Heap", True, False))

    # Schema-only extended property edit does NOT trigger SCHEMA_OWNER_CHANGE
    base = Model([Schema("sales", extended_properties=(ExtendedProperty("MS_Description", "Old"),))])
    head = Model([Schema("sales", extended_properties=(ExtendedProperty("MS_Description", "New"),))])
    ops = diff.diff(base, head)
    assert ops == [UpdateExtendedProperty("sales", "MS_Description", "New")]
    assert replay.replay(base, ops) == head


# ------------------------------------------------------------------ 2.4 State-transition DDL
@pytest.mark.parametrize(
    ("sql", "expected_cls", "expected_allow"),
    [
        (
            "ALTER TABLE [sales].[Order] WITH CHECK CHECK CONSTRAINT [CK_Order_Status];",
            AlterConstraintState,
            ["LONG_LOCK"],
        ),
        (
            "ALTER TABLE [sales].[Order] WITH NOCHECK CHECK CONSTRAINT [CK_Order_Status];",
            AlterConstraintState,
            [],
        ),
        (
            "ALTER TABLE [sales].[Order] NOCHECK CONSTRAINT ALL;",
            AlterConstraintState,
            [],
        ),
        (
            "ENABLE TRIGGER [sales].[tr_Order_Audit] ON [sales].[Order];",
            AlterTriggerState,
            [],
        ),
        (
            "DISABLE TRIGGER ALL ON [sales].[Order];",
            AlterTriggerState,
            [],
        ),
        (
            "ALTER TABLE [sales].[Order] DISABLE TRIGGER [tr_Order_Audit];",
            AlterTriggerState,
            [],
        ),
        (
            "ALTER INDEX [IX_Order_Status] ON [sales].[Order] DISABLE;",
            AlterIndexState,
            [],
        ),
        (
            "ALTER INDEX [IX_Order_Status] ON [sales].[Order] "
            "REBUILD WITH (DATA_COMPRESSION = PAGE, ONLINE = ON);",
            AlterIndexState,
            ["LONG_LOCK"],
        ),
        (
            "ALTER INDEX ALL ON [sales].[Order] REBUILD PARTITION = ALL;",
            AlterIndexState,
            ["LONG_LOCK"],
        ),
        (
            "ALTER TABLE [sales].[Order] ENABLE CHANGE_TRACKING WITH (TRACK_COLUMNS_UPDATED = ON);",
            SetChangeTracking,
            [],
        ),
        (
            "ALTER TABLE [sales].[Order] DISABLE CHANGE_TRACKING;",
            SetChangeTracking,
            [],
        ),
        (
            "EXEC sys.sp_addextendedproperty @name = N'MS_Description', @value = N'Desc', "
            "@level0type = N'SCHEMA', @level0name = N'sales', "
            "@level1type = N'TABLE', @level1name = N'Order';",
            AddExtendedProperty,
            [],
        ),
        (
            "EXEC sys.sp_updateextendedproperty @name = N'MS_Description', @value = N'Desc2', "
            "@level0type = N'SCHEMA', @level0name = N'sales', "
            "@level1type = N'TABLE', @level1name = N'Order';",
            UpdateExtendedProperty,
            [],
        ),
        (
            "EXEC sys.sp_dropextendedproperty @name = N'MS_Description', "
            "@level0type = N'SCHEMA', @level0name = N'sales', "
            "@level1type = N'TABLE', @level1name = N'Order';",
            DropExtendedProperty,
            [],
        ),
    ],
)
def test_state_transition_and_property_ddl_parse_emit_lint_roundtrip(
    sql: str, expected_cls: type[Any], expected_allow: list[str]
):
    op = parse.parse_statement(sql)
    assert isinstance(op, expected_cls)
    emitted = emit.emit_operation(op)
    assert parse.parse_statement(emitted) == op

    batch = MigrationBatch(kind="model", first_line=1, text=sql, directives=())
    facts = lint.classify_batch(batch, "tx")
    assert facts.findings == (), facts.findings
    assert [item.code for item in facts.needs_allow] == expected_allow
