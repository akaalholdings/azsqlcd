"""Unit and closed-loop tests for Phase 2.1 (partitions, per-partition compression)
and Phase 2.2 (external data sources, external file formats, external tables, env vars)."""

from __future__ import annotations

import hashlib
import time

import pytest

from azsqlcd import (
    catalog_tables,
    chain,
    config,
    diff,
    emit,
    lint,
    plan,
    release,
    replay,
    runner,
    state,
    tables,
)
from azsqlcd.errors import ToolError
from azsqlcd.model import (
    ExternalDataSource,
    ExternalFileFormat,
    ExternalTable,
    Index,
    Model,
    Partition,
    PartitionFunction,
    PartitionScheme,
    PrimaryKey,
    RebuildTable,
    Schema,
    Table,
)
from azsqlcd.parse import ParseError, parse_object_file, parse_statement
from azsqlcd.session import AccessToken
from support.fake_database import FakeDatabase
from unit.test_catalog_tables import extended_rows_from_model, rows_from_model, session_for

TOML_VARS = """
[project]
name = "sales"
tenant_id = "11111111-1111-1111-1111-111111111111"
table_model = true
module_chunk = 100
min_token_minutes = 20

[identities]
plan = "22222222-2222-2222-2222-222222222222"
deploy = "33333333-3333-3333-3333-333333333333"

[env.dev]
plan_identity = "plan"
deploy_identity = "deploy"
drift = "report"
lock_timeout_ms = 30000
applock_wait_s = 600
job_timeout_minutes = 120
gated = false
targets = [{ id = "sales-dev", server = "sql-sales-dev.database.windows.net", database = "sales" }]

[env.dev.vars]
LAKE_URL = "https://devlake.blob.core.windows.net"

[env.prod]
plan_identity = "plan"
deploy_identity = "deploy"
drift = "block"
lock_timeout_ms = 30000
applock_wait_s = 600
job_timeout_minutes = 120
gated = true
targets = [{ id = "sales-prod", server = "sql-sales-prod.database.windows.net", database = "sales" }]

[env.prod.vars]
LAKE_URL = "https://prodlake.blob.core.windows.net"
"""


class _Tokens:
    def get(self) -> AccessToken:
        return AccessToken("t" * 40, int(time.time()) + 3600)


def _make_bundle(cfg_text: str, files: dict[str, bytes], migrations: list[tuple[str, str]]) -> release.Bundle:
    all_files: dict[str, bytes] = {release.CONFIG_PATH: cfg_text.encode("utf-8"), **files}
    entries = []
    for fname, mtext in migrations:
        raw = mtext.encode("utf-8")
        all_files[f"migrations/{fname}"] = raw
        entries.append(chain.ChainEntry(fname, chain.file_sha256(raw), "tx"))
    all_files[chain.SUM_PATH] = chain.format_sum(chain.Chain(False, tuple(entries))).encode("utf-8")
    listed = tuple(sorted((p, hashlib.sha256(d).hexdigest()) for p, d in all_files.items()))
    manifest = release.Manifest("a" * 40, 1, listed, {fname: 1 for fname, _ in migrations})
    return release.Bundle(manifest, all_files)


# ------------------------------------------------------------------ partitions & per-partition compression
def test_partition_function_and_scheme_roundtrip_and_catalog_readback():
    pf_sql = (
        "CREATE PARTITION FUNCTION [PF_OrderYear] (date)\n"
        "AS RANGE RIGHT FOR VALUES ('2025-01-01', '2026-01-01');\n"
    )
    ps_sql = "CREATE PARTITION SCHEME [PS_OrderYear]\nAS PARTITION [PF_OrderYear]\nALL TO ([PRIMARY]);\n"

    (pf,) = parse_object_file(pf_sql, "schema/partition_functions/PF_OrderYear.sql")
    (ps,) = parse_object_file(ps_sql, "schema/partition_schemes/PS_OrderYear.sql")
    assert isinstance(pf, PartitionFunction) and isinstance(ps, PartitionScheme)

    assert emit.emit_object_file(pf) == pf_sql
    assert emit.emit_object_file(ps) == ps_sql
    assert emit.token_roundtrip_differences(pf_sql, "schema/partition_functions/PF_OrderYear.sql") == []
    assert emit.token_roundtrip_differences(ps_sql, "schema/partition_schemes/PS_OrderYear.sql") == []

    m = Model([pf, ps])
    rows = rows_from_model(m) | extended_rows_from_model(m)
    read = catalog_tables.read_model(session_for(rows), include_extended=True)
    assert read.unsupported == ()
    assert read.model == m


def test_per_partition_compression_parse_emit_diff_replay_and_catalog():
    t_sql = (
        "CREATE TABLE [sales].[Events] (\n"
        "    [EventId] bigint NOT NULL,\n"
        "    [EventDate] date NOT NULL\n"
        ")\n"
        "ON [PS_OrderYear]([EventDate])\n"
        "WITH (DATA_COMPRESSION = ROW ON PARTITIONS (1), DATA_COMPRESSION = PAGE ON PARTITIONS (2 TO 3));\n"
    )
    (tbl,) = parse_object_file(t_sql, "schema/tables/sales.Events.sql")
    assert isinstance(tbl, Table)
    assert tbl.partition_compressions == ((1, "ROW"), (2, "PAGE"), (3, "PAGE"))

    emitted = emit.emit_object_file(tbl)
    assert emit.token_roundtrip_differences(emitted, "schema/tables/sales.Events.sql") == []
    (reparsed,) = parse_object_file(emitted, "schema/tables/sales.Events.sql")
    assert reparsed == tbl

    # Catalog read-back with mixed partition_compressions succeeds without rejection
    base_model = Model([Schema("sales"), tbl])
    rows = rows_from_model(base_model) | extended_rows_from_model(base_model)
    read = catalog_tables.read_model(session_for(rows), include_extended=True)
    assert read.unsupported == ()
    assert read.model[tbl.key] == tbl

    # Changing partition 2 compression from PAGE -> ROW generates REBUILD PARTITION = 2
    t2 = Table(
        "sales",
        "Events",
        tbl.columns,
        on=tbl.on,
        partition_compressions=((1, "ROW"), (2, "ROW"), (3, "PAGE")),
    )
    ops = diff.diff(base_model, Model([Schema("sales"), t2]))
    assert ops == [RebuildTable("sales", "Events", "ROW", partition_number=2)]
    stmt = emit.emit_operation(ops[0])
    assert stmt == "ALTER TABLE [sales].[Events] REBUILD PARTITION = 2 WITH (DATA_COMPRESSION = ROW);"
    assert parse_statement(stmt) == ops[0]
    assert replay.replay(base_model, ops) == Model([Schema("sales"), t2])


def test_per_partition_compression_on_index_and_primary_key():
    t_sql = (
        "CREATE TABLE [sales].[Fact] (\n"
        "    [Id] bigint NOT NULL,\n"
        "    [D] date NOT NULL,\n"
        "    CONSTRAINT [PK_Fact] PRIMARY KEY CLUSTERED ([D], [Id])\n"
        "        WITH (DATA_COMPRESSION = ROW ON PARTITIONS (1), DATA_COMPRESSION = PAGE ON PARTITIONS (2))\n"
        "        ON [PS_OrderYear]([D])\n"
        ")\n"
        "ON [PS_OrderYear]([D]);\n"
        "GO\n"
        "CREATE NONCLUSTERED INDEX [IX_Fact_Id] ON [sales].[Fact] ([Id])\n"
        "    WITH (DATA_COMPRESSION = NONE ON PARTITIONS (1), DATA_COMPRESSION = PAGE ON PARTITIONS (2))\n"
        "    ON [PS_OrderYear]([D]);\n"
    )
    (tbl,) = parse_object_file(t_sql, "schema/tables/sales.Fact.sql")
    assert isinstance(tbl, Table)
    pk = tbl.constraint("PK_Fact")
    assert isinstance(pk, PrimaryKey)
    assert pk.partition_compressions == ((1, "ROW"), (2, "PAGE"))
    ix = tbl.index("IX_Fact_Id")
    assert isinstance(ix, Index)
    assert ix.partition_compressions == ((1, "NONE"), (2, "PAGE"))

    m = Model([Schema("sales"), tbl])
    rows = rows_from_model(m) | extended_rows_from_model(m)
    read = catalog_tables.read_model(session_for(rows), include_extended=True)
    assert read.unsupported == ()
    assert read.model[tbl.key] == tbl


def test_switch_partition_and_next_used_parse_emit_lint():
    sw = "ALTER TABLE [sales].[Stage] SWITCH PARTITION 1 TO [sales].[Live] PARTITION 3;"
    op = parse_statement(sw)
    assert emit.emit_operation(op) == sw

    nu = "ALTER PARTITION SCHEME [PS_OrderYear] NEXT USED [PRIMARY];"
    op2 = parse_statement(nu)
    assert emit.emit_operation(op2) == nu

    batch = chain.MigrationBatch("model", sw, 3, ())
    facts = lint.classify_batch(batch, "tx")
    assert [i.code for i in facts.needs_allow] == ["LONG_LOCK"]
    assert facts.findings == ()


# ------------------------------------------------------------------ external objects
def test_external_data_source_file_format_and_table_roundtrip_and_export():
    eds_sql = (
        "CREATE EXTERNAL DATA SOURCE [EDS_Lake]\n"
        "WITH (TYPE = BLOB_STORAGE, LOCATION = N'https://lake.blob.core.windows.net', "
        "CREDENTIAL = [LakeCred]);\n"
    )
    eff_sql = (
        "CREATE EXTERNAL FILE FORMAT [EFF_Csv]\n"
        "WITH (FORMAT_TYPE = DELIMITEDTEXT, "
        "FORMAT_OPTIONS (FIELD_TERMINATOR = N',', USE_TYPE_DEFAULT = TRUE), "
        "DATA_COMPRESSION = N'org.apache.hadoop.io.compress.GzipCodec');\n"
    )
    et_sql = (
        "CREATE EXTERNAL TABLE [sales].[ExtOrders] (\n"
        "    [OrderId] int NOT NULL,\n"
        "    [Amount] decimal(18, 2) NULL\n"
        ")\n"
        "WITH (DATA_SOURCE = [EDS_Lake], LOCATION = N'/orders/', FILE_FORMAT = [EFF_Csv], "
        "REJECT_TYPE = VALUE, REJECT_VALUE = 0);\n"
    )
    (eds,) = parse_object_file(eds_sql, "schema/external_data_sources/EDS_Lake.sql")
    (eff,) = parse_object_file(eff_sql, "schema/external_file_formats/EFF_Csv.sql")
    (et,) = parse_object_file(et_sql, "schema/external_tables/sales.ExtOrders.sql")
    assert isinstance(eds, ExternalDataSource)
    assert isinstance(eff, ExternalFileFormat)
    assert isinstance(et, ExternalTable)

    m = Model([Schema("sales"), eds, eff, et])
    db = FakeDatabase("sales")
    db.model = m
    cfg = config.load_config(TOML_VARS)
    exported = tables.export_tables(db.session(), cfg)
    assert exported.unmanaged == ()
    assert "schema/external_data_sources/EDS_Lake.sql" in exported.files
    assert "schema/external_file_formats/EFF_Csv.sql" in exported.files
    assert "schema/external_tables/sales.ExtOrders.sql" in exported.files
    assert tables.head_model(exported.files) == m


def test_alter_external_data_source_forbids_type_clause():
    with pytest.raises(ParseError) as caught:
        parse_statement("ALTER EXTERNAL DATA SOURCE [EDS_Lake] SET TYPE = RDBMS, LOCATION = N'x';")
    assert caught.value.code == "SYNTAX"
    assert "TYPE cannot be changed" in caught.value.message


# ------------------------------------------------------------------ env vars end-to-end
def test_env_vars_resolve_in_plan_deploy_and_readback():
    cfg = config.load_config(TOML_VARS)
    eds_file = (
        "CREATE EXTERNAL DATA SOURCE [EDS_Lake]\n"
        "WITH (TYPE = BLOB_STORAGE, LOCATION = N'${AZSQLCD_VAR_LAKE_URL}');\n"
    )
    mig = (
        "-- azsqlcd:migration 0001__add_lake\n"
        "-- azsqlcd:mode tx\n"
        "CREATE EXTERNAL DATA SOURCE [EDS_Lake]\n"
        "WITH (TYPE = BLOB_STORAGE, LOCATION = N'${AZSQLCD_VAR_LAKE_URL}');\n"
    )
    b = _make_bundle(
        TOML_VARS,
        {"schema/external_data_sources/EDS_Lake.sql": eds_file.encode("utf-8")},
        [("0001__add_lake.sql", mig)],
    )

    # Lint passes because both dev and prod define LAKE_URL without mismatched tokens
    assert lint.lint_repo(b.files) == []

    # Set up FakeDatabase and deploy to dev
    setup = state.setup_sql(cfg, "dev", "sales-dev")
    db = FakeDatabase("sales", setup_sql=setup)
    hooks = tables.Hooks(b, cfg, env="dev")
    assert hooks.model["EXTERNAL_DATA_SOURCE:[EDS_Lake]"] == ExternalDataSource(
        name="EDS_Lake",
        source_type="BLOB_STORAGE",
        location="https://devlake.blob.core.windows.net",
    )

    report = runner.deploy(
        b,
        cfg,
        "dev",
        "sales-dev",
        expect_plan=None,
        inline_plan=True,
        session_factory=db.session,
        token_provider=_Tokens(),
        audit=runner.Audit(),
        tool_version="0.3.0",
        tool_digest="d" * 64,
        table_hooks=hooks,
    )
    assert report.exit_code == 0
    assert db.unknown == []
    live_eds = db.model["EXTERNAL_DATA_SOURCE:[EDS_Lake]"]
    assert isinstance(live_eds, ExternalDataSource)
    assert live_eds.location == "https://devlake.blob.core.windows.net"


def test_missing_env_var_refused_in_plan():
    cfg = config.load_config(TOML_VARS)
    eds_file = (
        "CREATE EXTERNAL DATA SOURCE [EDS_Lake]\n"
        "WITH (TYPE = BLOB_STORAGE, LOCATION = N'${AZSQLCD_VAR_UNSET_VAR}');\n"
    )
    b = _make_bundle(
        TOML_VARS,
        {"schema/external_data_sources/EDS_Lake.sql": eds_file.encode("utf-8")},
        [],
    )
    with pytest.raises(ToolError) as caught:
        tables.Hooks(b, cfg, env="dev")
    assert caught.value.reason_code == "ENV_VAR_MISSING"


def test_creating_partition_scheme_in_same_migration_satisfies_missing_partition_schemes():
    cfg = config.load_config(TOML_VARS)
    pf_sql = "CREATE PARTITION FUNCTION [PF_M] (date)\nAS RANGE RIGHT FOR VALUES ('2026-01-01');\n"
    ps_sql = "CREATE PARTITION SCHEME [PS_M]\nAS PARTITION [PF_M]\nALL TO ([PRIMARY]);\n"
    t_sql = "CREATE TABLE [dbo].[Fact] (\n    [D] date NOT NULL\n)\nON [PS_M]([D]);\n"
    mig = f"-- azsqlcd:migration 0001__add_part\n-- azsqlcd:mode tx\n{pf_sql}GO\n{ps_sql}GO\n{t_sql}"
    b = _make_bundle(
        TOML_VARS,
        {
            "schema/partition_functions/PF_M.sql": pf_sql.encode("utf-8"),
            "schema/partition_schemes/PS_M.sql": ps_sql.encode("utf-8"),
            "schema/tables/dbo.Fact.sql": t_sql.encode("utf-8"),
        },
        [("0001__add_part.sql", mig)],
    )
    setup = state.setup_sql(cfg, "dev", "sales-dev")
    db = FakeDatabase("sales", setup_sql=setup)
    hooks = tables.Hooks(b, cfg, env="dev")
    computed = plan.compute_plan(
        b,
        cfg,
        "dev",
        "sales-dev",
        db.session(),
        tool_version="0.3.0",
        tool_digest="d" * 64,
        table_hooks=hooks,
    )
    assert computed.outcome == plan.WORK
    report = runner.deploy(
        b,
        cfg,
        "dev",
        "sales-dev",
        expect_plan=None,
        inline_plan=True,
        session_factory=db.session,
        token_provider=_Tokens(),
        audit=runner.Audit(),
        tool_version="0.3.0",
        tool_digest="d" * 64,
        table_hooks=hooks,
    )
    assert report.exit_code == 0
    assert db.unknown == []
    assert isinstance(db.model["TABLE:[dbo].[Fact]"], Table)
    assert db.model["TABLE:[dbo].[Fact]"].on == Partition("PS_M", "D")
