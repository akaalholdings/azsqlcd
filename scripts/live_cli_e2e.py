"""End-to-end live CLI verification for azsqlcd on a disposable Azure SQL Database.

Owner-run. This script runs the real ``azsqlcd`` CLI against an Azure SQL Database and writes to
it. It never runs in pytest or CI. Read docs/live-testing.md first.

    az login
    uv run --extra db python scripts/live_cli_e2e.py \\
        --server sql-contoso-disposable.database.windows.net \\
        --database contoso_disposable \\
        --confirm-disposable-database contoso_disposable \\
        --i-understand-this-drops-objects \\
        [--passes P0_preflight,P1_core_lifecycle] [--with-security] [--keep] [--out report.json]

    uv run python scripts/live_cli_e2e.py --list-passes

Safety fence (all required before any write):
  - ``--i-understand-this-drops-objects`` must be supplied;
  - ``--env`` must be exactly ``disposable``;
  - ``--confirm-disposable-database`` must repeat ``--database`` exactly;
  - the database name must not contain ``prod`` (case-insensitive);
  - ``azsqlcd.toml`` must confirm the target under ``[env.disposable]`` and never share it with
    any non-disposable environment;
  - live database check via ``live_spike.refuse_unless_disposable`` (``DB_NAME()``,
    ``EngineEdition = 5``, and ``azsqlcd.meta.environment`` absent or ``'disposable'``).

Structured passes:
  - ``P0_preflight``: ``setup-sql``, ``plan --connect-only`` (or read-only plan preflight),
    ``lint``, ``verify``.
  - ``P1_core_lifecycle``: ``gen``, ``verify``, ``build``, ``plan``, ``deploy``, ``drift``
    (clean), out-of-band drift detection (exit 30), ``resolve --accept-drift``, ``align``.
  - ``P2_partitions_and_external``: partition function, partition scheme, partitioned table with
    per-partition compression (``ON PARTITIONS``, ``REBUILD PARTITION = 2``), ``SWITCH``,
    ``SPLIT RANGE``, ``MERGE RANGE``, plus external data source (``[env.disposable.vars]``
    placeholder), external file format, and external table (skipped with reason if target Azure
    SQL tier lacks PolyBase/external table support).
  - ``P3_views_props_ct_state``: indexed view (``WITH SCHEMABINDING`` + ``UNIQUE CLUSTERED
    INDEX``), extended properties (``MS_Description``), table-level Change Tracking (skipped with
    reason if DB-level Change Tracking is disabled), constraint ``NOCHECK``/``CHECK``, trigger
    ``DISABLE``/``ENABLE``, index ``DISABLE``/``REBUILD``.
  - ``P4_escape_hatch_and_adopt``: ``-- azsqlcd:ddl`` escape hatch (``allow UNMODELLED_DDL``),
    ``fmt --check``, ``export``, ``baseline``, and ``adopt`` (unmanaged -> managed).
  - ``P5_optional_security``: opt-in ``--with-security`` pass testing ``setup-sql --security`` and
    role + grant deployment.

Cleanup removes all created E2E schemas, objects, partition/external objects, role/users, and
``[azsqlcd]`` state tables on completion unless ``--keep`` is supplied. Secrets, tokens,
passwords, connection strings, server/database/login names, and raw SQL error payloads are
redacted from all reports and console output.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import live_spike as live

from azsqlcd import __version__, catalog, chain, config, emit, gen, lex, lint, names, parse, release, state
from azsqlcd import session as db
from azsqlcd.config import Config, load_config
from azsqlcd.errors import ToolError, refused
from azsqlcd.session import Session
from azsqlcd.sqlerrors import SqlError
from azsqlcd.sqlerrors import redact as redact_sql_error

# ------------------------------------------------------------------ constants (public-safe names)
SCHEMA = "azsqlcd_e2e"
ADOPT_SCHEMA = "azsqlcd_e2e_adopt"
E2E_SCHEMAS: tuple[str, ...] = (SCHEMA, ADOPT_SCHEMA)
PROJECT = "e2etest"
ENV = "disposable"
TARGET = "disposable-e2e"
REPORT_NAME = "cli_e2e_report.json"

# Placeholder GUIDs only (non-existent principals; cannot sign in).
TENANT_ID = "00000000-0000-4000-8000-000000000001"
PLAN_CLIENT_ID = "00000000-0000-4000-8000-0000000000b1"
DEPLOY_CLIENT_ID = "00000000-0000-4000-8000-0000000000b2"
SECURITY_CLIENT_ID = "00000000-0000-4000-8000-0000000000b3"

DEFAULT_LAKE_URL = "https://contosodisposable.blob.core.windows.net/demo"
LOCK_TIMEOUT_MS = 10000
APPLOCK_WAIT_S = 5

PF_YEAR = f"PF_{SCHEMA}_year"
PS_YEAR = f"PS_{SCHEMA}_year"
EDS_LAKE = f"EDS_{SCHEMA}_lake"
EFF_CSV = f"EFF_{SCHEMA}_csv"
EXT_TABLE = "ExtOrderFeed"
SECURITY_ROLE = f"rl_{SCHEMA}_reader"

PASS = "pass"
FAIL = "fail"
SKIPPED = "skipped"
NOT_RUN = "not_run"
STATUSES: tuple[str, ...] = (PASS, FAIL, SKIPPED, NOT_RUN)

PASS_IDS: tuple[str, ...] = (
    "P0_preflight",
    "P1_core_lifecycle",
    "P2_partitions_and_external",
    "P3_views_props_ct_state",
    "P4_escape_hatch_and_adopt",
    "P5_optional_security",
)
DEFAULT_PASS_IDS: tuple[str, ...] = PASS_IDS[:-1]
PASS_ALIASES: dict[str, str] = {
    **{pid: pid for pid in PASS_IDS},
    **{pid.split("_", 1)[0]: pid for pid in PASS_IDS},
    **{pid.lower(): pid for pid in PASS_IDS},
    **{pid.split("_", 1)[0].lower(): pid for pid in PASS_IDS},
}
PASS_TITLES: dict[str, str] = {
    "P0_preflight": "setup-sql, plan --connect-only / dry preflight, lint, verify",
    "P1_core_lifecycle": "gen, verify, build, plan, deploy, drift, exit 30, resolve --accept-drift, align",
    "P2_partitions_and_external": (
        "partition function/scheme, per-partition compression, SWITCH/SPLIT/MERGE, external objects"
    ),
    "P3_views_props_ct_state": (
        "indexed view, MS_Description, Change Tracking, constraint/trigger/index state transitions"
    ),
    "P4_escape_hatch_and_adopt": "-- azsqlcd:ddl escape hatch, fmt --check, export, baseline, adopt",
    "P5_optional_security": "opt-in --with-security: setup-sql --security, role + grant deployment",
}

_SENSITIVE_ENV_VARS: tuple[str, ...] = (
    "AZSQLCD_SQL_PASSWORD",
    "AZURE_CLIENT_SECRET",
    "AZURE_FEDERATED_TOKEN",
    "MSSQL_SA_PASSWORD",
    "SQLCMDPASSWORD",
    "ACCESS_TOKEN",
)
_LOGIN_ENV_VARS: tuple[str, ...] = ("AZSQLCD_SQL_USER",)

_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_CONN_SECRET_RE = re.compile(
    r"(?i)\b(Password|Pwd|Secret|ClientSecret|AccountKey|SharedAccessSignature|AccessToken|Token)\s*=\s*[^;\s'\"`]+"
)
_SAS_PARAM_RE = re.compile(r"(?i)([?&](?:sig|se|sp|sv|token|key)=)[^&\s'\"`]+")
_SQL_SECRET_RE = re.compile(r"(?i)\b(PASSWORD|SECRET)\s*=\s*(?:N?'(?:''|[^'])*'|0x[0-9a-fA-F]+)")
_REASON_LINE_RE = re.compile(r"(?:^|\n)(?:[a-z0-9 _-]+:\s*)?([A-Z][A-Z0-9_]{2,}):\s", re.MULTILINE)
_DIGEST_RE = re.compile(r"(?m)^digest\s+([0-9a-f]{64})\s*$")
_SECRET_PLACEHOLDER = "[REDACTED]"


# ------------------------------------------------------------------ redaction
def build_redaction_map(
    server: str,
    database: str,
    logins: Sequence[str] = (),
    extra_secrets: Sequence[str] = (),
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a longest-first redaction mapping for servers, databases, logins, and secrets."""
    env = os.environ if environ is None else environ
    all_logins = [name for name in logins if name]
    for var in _LOGIN_ENV_VARS:
        val = env.get(var)
        if val:
            all_logins.append(val)
    found: dict[str, str] = dict(live.private_names(server, database, all_logins))
    for var in _SENSITIVE_ENV_VARS:
        val = env.get(var)
        if val:
            found[val] = _SECRET_PLACEHOLDER
    for secret in extra_secrets:
        if secret:
            found[secret] = _SECRET_PLACEHOLDER
    return {k: found[k] for k in sorted(found, key=len, reverse=True) if k}


def redact_text(text: str, redactions: Mapping[str, str] | None = None) -> str:
    """Scrub tokens, connection strings, passwords, and private server/database/login names."""
    out = _JWT_RE.sub("[REDACTED_TOKEN]", text)
    out = _BEARER_RE.sub("Bearer [REDACTED_TOKEN]", out)
    out = _CONN_SECRET_RE.sub(r"\1=[REDACTED]", out)
    out = _SAS_PARAM_RE.sub(r"\1[REDACTED]", out)
    out = _SQL_SECRET_RE.sub(r"\1 = '[REDACTED]'", out)
    if not redactions:
        return out
    for private, replacement in redactions.items():
        if not private:
            continue
        if replacement == _SECRET_PLACEHOLDER:
            out = out.replace(private, replacement)
        else:
            out = re.sub(
                rf"(?<![A-Za-z0-9_]){re.escape(private)}(?![A-Za-z0-9_])",
                replacement,
                out,
                flags=re.IGNORECASE,
            )
    return out


def redact_payload(value: Any, redactions: Mapping[str, str] | None = None) -> Any:
    """Recursively convert value to JSON-safe primitives with all secrets and private names scrubbed."""
    if isinstance(value, Mapping):
        return {str(k): redact_payload(v, redactions) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_payload(item, redactions) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (bytes, bytearray)):
        return "0x" + bytes(value).hex()
    return redact_text(str(value), redactions)


def safe_sql_error(error: SqlError, redactions: Mapping[str, str] | None = None) -> str:
    """Format a SqlError using redacted engine text only (never raw unredacted SQL error bodies)."""
    scrubbed = redact_text(redact_sql_error(error.raw_message), redactions)
    return f"SQL error {error.number} ({error.cls.name}): {scrubbed}"


# ------------------------------------------------------------------ safety fence
def validate_disposable_target(
    *,
    server: str,
    database: str,
    confirm_database: str,
    i_understand_this_drops_objects: bool,
    env: str = ENV,
    target: str = TARGET,
    config_obj: Config | None = None,
    config_text: str | None = None,
    config_path: Path | None = None,
) -> Config:
    """Verify all offline disposable-database safety fences before any connection is made.

    Raises ToolError (exit 22) unless:
      1. ``i_understand_this_drops_objects`` is True;
      2. ``env`` is exactly ``"disposable"``;
      3. ``confirm_database`` repeats ``database`` exactly and neither contains ``prod``;
      4. ``azsqlcd.toml`` (provided via ``config_obj``, ``config_path``, or ``config_text``)
         declares ``target`` under ``[env.disposable]`` pointing to ``(server, database)`` and
         does not list the same server+database under any non-disposable environment.
    """
    if not i_understand_this_drops_objects:
        raise refused(
            "LIVE_DROP_ACK_REQUIRED",
            "Pass --i-understand-this-drops-objects to confirm this script drops and recreates "
            "objects in the disposable database. No connection was made",
        )
    if env != ENV:
        raise refused(
            "LIVE_ENV_NOT_DISPOSABLE",
            f"target environment {env!r} is not {ENV!r}. Live CLI E2E runs only against "
            "environment 'disposable'. No connection was made",
            environment=env,
        )
    if not server or not server.strip():
        raise refused("LIVE_SERVER_MISSING", "--server is required. No connection was made")
    if not database or not database.strip():
        raise refused("LIVE_DATABASE_MISSING", "--database is required. No connection was made")
    live.refuse_unconfirmed(database, confirm_database)

    loaded: Config
    if config_obj is not None:
        loaded = config_obj
    elif config_path is not None:
        if not config_path.is_file():
            raise refused(
                "LIVE_CONFIG_MISSING",
                f"azsqlcd.toml not found at {config_path}. No connection was made",
            )
        loaded = load_config(config_path.read_text(encoding="utf-8"))
    elif config_text is not None:
        loaded = load_config(config_text)
    else:
        raise refused(
            "LIVE_CONFIG_MISSING",
            "azsqlcd.toml must confirm the disposable target before connecting. No connection was made",
        )

    disp_env = loaded.env.get(ENV)
    if disp_env is None:
        raise refused(
            "LIVE_CONFIG_NOT_DISPOSABLE",
            "azsqlcd.toml does not define [env.disposable]. No connection was made",
        )
    matched = next((t for t in disp_env.targets if t.id == target), None)
    if matched is None:
        raise refused(
            "LIVE_TARGET_NOT_DISPOSABLE",
            f"target {target!r} is not declared under [env.disposable] in azsqlcd.toml. "
            "No connection was made",
            target=target,
        )
    if matched.server.casefold() != server.casefold() or matched.database != database:
        raise refused(
            "LIVE_TARGET_MISMATCH",
            "azsqlcd.toml [env.disposable] target does not match the requested server and database. "
            "No connection was made",
            target=target,
        )
    requested_pair = (server.casefold(), database.casefold())
    for other_env_name, other_env in loaded.env.items():
        if other_env_name == ENV:
            continue
        for other_target in other_env.targets:
            if (other_target.server.casefold(), other_target.database.casefold()) == requested_pair:
                raise refused(
                    "LIVE_TARGET_SHARED_WITH_NON_DISPOSABLE",
                    f"the requested server/database is also configured under [env.{other_env_name}] "
                    "in azsqlcd.toml. Live CLI E2E never targets a shared non-disposable database. "
                    "No connection was made",
                    environment=other_env_name,
                )
    return loaded


# ------------------------------------------------------------------ argument parsing & pass selection
def select_passes(
    passes_arg: str | Sequence[str] | None,
    *,
    with_security: bool = False,
) -> tuple[str, ...]:
    """Resolve and validate the ordered tuple of pass IDs to run.

    Raises ValueError on any unknown pass ID.
    """
    if passes_arg is None:
        return PASS_IDS if with_security else DEFAULT_PASS_IDS
    raw_items: list[str]
    if isinstance(passes_arg, str):
        raw_items = [part.strip() for part in passes_arg.split(",") if part.strip()]
    else:
        raw_items = [str(part).strip() for part in passes_arg if str(part).strip()]
    if not raw_items:
        raise ValueError("at least one pass id must be provided")
    selected: list[str] = []
    unknown: list[str] = []
    for item in raw_items:
        resolved = PASS_ALIASES.get(item) or PASS_ALIASES.get(item.lower())
        if resolved is None:
            unknown.append(item)
        elif resolved not in selected:
            selected.append(resolved)
    if unknown:
        raise ValueError(f"unknown pass id(s): {', '.join(unknown)}. Valid passes: {', '.join(PASS_IDS)}")
    return tuple(selected)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for live_cli_e2e.py without connecting to any database."""
    parser = argparse.ArgumentParser(
        description=(
            "Disposable-database end-to-end live CLI verification for azsqlcd. "
            "Requires --env disposable, matching --confirm-disposable-database, "
            "and --i-understand-this-drops-objects."
        )
    )
    parser.add_argument(
        "--server", default=None, help="Azure SQL server host (e.g. name.database.windows.net)"
    )
    parser.add_argument("--database", default=None, help="Disposable Azure SQL database name")
    parser.add_argument(
        "--confirm-disposable-database",
        dest="confirm_database",
        default="",
        help="Repeat --database exactly to confirm it is disposable",
    )
    parser.add_argument(
        "--i-understand-this-drops-objects",
        action="store_true",
        default=False,
        help="Required acknowledgement that this script drops and recreates objects",
    )
    parser.add_argument(
        "--env",
        default=ENV,
        help="Target environment name (must be 'disposable'; any other value is refused)",
    )
    parser.add_argument(
        "--target",
        default=TARGET,
        help=f"Target id in azsqlcd.toml under [env.disposable] (default: {TARGET})",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional existing azsqlcd.toml to validate against the disposable target",
    )
    parser.add_argument(
        "--passes",
        default=None,
        help="Comma-separated pass IDs (e.g. P0_preflight,P1_core_lifecycle or P0,P1); default: P0..P4",
    )
    parser.add_argument(
        "--with-security",
        action="store_true",
        default=False,
        help="Opt-in to include P5_optional_security (setup-sql --security + role/grant deploy)",
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        default=False,
        help="Keep created database objects and temp workspace after completion",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Write sanitized JSON report to this .json file or directory",
    )
    parser.add_argument(
        "--lake-url",
        default=DEFAULT_LAKE_URL,
        help="Non-secret placeholder URL for [env.disposable.vars] LAKE_URL",
    )
    parser.add_argument(
        "--list-passes",
        action="store_true",
        default=False,
        help="List available pass IDs and exit without connecting",
    )
    args = parser.parse_args(argv)
    if args.list_passes:
        args.selected_passes = PASS_IDS
        return args
    try:
        args.selected_passes = select_passes(args.passes, with_security=args.with_security)
    except ValueError as error:
        parser.error(str(error))
    if not args.server:
        parser.error("--server is required unless --list-passes is given")
    if not args.database:
        parser.error("--database is required unless --list-passes is given")
    return args


# ------------------------------------------------------------------ SQL definitions & repo builder
def canonical(path: str, text: str) -> str:
    """Return canonical table-class object file text (lint NF000 clean)."""
    (obj,) = parse.parse_object_file(text, path)
    return emit.emit_object_file(obj)


def config_toml(
    server: str,
    database: str,
    *,
    env: str = ENV,
    target: str = TARGET,
    lake_url: str = DEFAULT_LAKE_URL,
    schemas: Sequence[str] = (SCHEMA,),
    allow_unmodelled_ddl: bool = False,
    with_security: bool = False,
) -> str:
    """Render an azsqlcd.toml targeting a disposable Azure SQL Database."""
    schema_list = ", ".join(json.dumps(s) for s in schemas)
    ddl_line = "allow_unmodelled_ddl = true\n" if allow_unmodelled_ddl else ""
    security_ident = f'security = "{SECURITY_CLIENT_ID}"\n' if with_security else ""
    security_block = (
        '\n[security]\nenabled = true\nmode = "separate_identity"\nsecurity_identity = "security"\n'
        if with_security
        else ""
    )
    return (
        f"[project]\n"
        f'name = "{PROJECT}"\n'
        f'tenant_id = "{TENANT_ID}"\n'
        f"table_model = true\n"
        f"module_chunk = 50\n"
        f"min_token_minutes = 5\n"
        f"{ddl_line}\n"
        f"[identities]\n"
        f'plan = "{PLAN_CLIENT_ID}"\n'
        f'deploy = "{DEPLOY_CLIENT_ID}"\n'
        f"{security_ident}\n"
        f"[env.{env}]\n"
        f'plan_identity = "plan"\n'
        f'deploy_identity = "deploy"\n'
        f'drift = "report"\n'
        f"lock_timeout_ms = {LOCK_TIMEOUT_MS}\n"
        f"applock_wait_s = {APPLOCK_WAIT_S}\n"
        f"job_timeout_minutes = 30\n"
        f"gated = false\n"
        f'targets = [{{ id = "{target}", server = "{server}", database = "{database}" }}]\n\n'
        f"[env.{env}.vars]\n"
        f'LAKE_URL = "{lake_url}"\n\n'
        f"[scope]\n"
        f"schemas = [{schema_list}]\n\n"
        f"[unmanaged]\n"
        f"objects = []\n\n"
        f"[ack]\n"
        f"unmanaged_dependants = []\n"
        f"{security_block}"
    )


def schema_sql(name: str = SCHEMA) -> str:
    return f"CREATE SCHEMA {names.quote(name)};\n"


def customer_table_sql(schema: str = SCHEMA) -> str:
    q = names.qualified(schema, "Customer")
    return (
        f"CREATE TABLE {q} (\n"
        "    [CustomerId] int NOT NULL,\n"
        "    [Name] nvarchar(100) NOT NULL,\n"
        "    [Email] varchar(200) NULL,\n"
        "    [CreatedUtc] datetime2(3) NOT NULL "
        "CONSTRAINT [DF_Customer_CreatedUtc] DEFAULT (sysutcdatetime()),\n"
        "    CONSTRAINT [PK_Customer] PRIMARY KEY CLUSTERED ([CustomerId]),\n"
        "    CONSTRAINT [UQ_Customer_Email] UNIQUE NONCLUSTERED ([Email])\n"
        ");\n"
    )


def customer_view_sql(schema: str = SCHEMA) -> str:
    return (
        f"CREATE OR ALTER VIEW {names.qualified(schema, 'vw_Customers')} AS\n"
        f"SELECT [CustomerId], [Name] FROM {names.qualified(schema, 'Customer')};\n"
    )


def order_table_sql(
    schema: str = SCHEMA,
    *,
    description: str | None = None,
    change_tracking: bool = False,
) -> str:
    q_order = names.qualified(schema, "Order")
    q_cust = names.qualified(schema, "Customer")
    parts = [
        f"CREATE TABLE {q_order} (\n"
        "    [OrderId] int NOT NULL,\n"
        "    [CustomerId] int NOT NULL,\n"
        "    [Status] tinyint NOT NULL CONSTRAINT [DF_Order_Status] DEFAULT ((0)),\n"
        "    [Amount] decimal(18, 2) NOT NULL,\n"
        "    [Total] AS ([Amount] * (2)),\n"
        "    CONSTRAINT [PK_Order] PRIMARY KEY CLUSTERED ([OrderId]),\n"
        "    CONSTRAINT [CK_Order_Status] CHECK ([Status] < (9)),\n"
        "    CONSTRAINT [FK_Order_Customer] FOREIGN KEY ([CustomerId])\n"
        f"        REFERENCES {q_cust} ([CustomerId]) ON DELETE CASCADE\n"
        ");\n",
        f"CREATE NONCLUSTERED INDEX [IX_Order_Customer] ON {q_order} ([CustomerId])\n"
        "    INCLUDE ([Status]);\n",
    ]
    if change_tracking:
        parts.append(f"ALTER TABLE {q_order} ENABLE CHANGE_TRACKING WITH (TRACK_COLUMNS_UPDATED = ON);\n")
    if description is not None:
        parts.append(
            "EXEC sys.sp_addextendedproperty "
            f"@name = N'MS_Description', @value = {names.sql_literal(description)}, "
            f"@level0type = N'SCHEMA', @level0name = {names.sql_literal(schema)}, "
            "@level1type = N'TABLE', @level1name = N'Order';\n"
        )
    return "GO\n".join(parts)


def open_orders_view_sql(schema: str = SCHEMA) -> str:
    return (
        f"CREATE OR ALTER VIEW {names.qualified(schema, 'vw_OpenOrders')} AS\n"
        f"SELECT [OrderId], [CustomerId], [Amount] FROM {names.qualified(schema, 'Order')} "
        "WHERE [Status] = 0;\n"
    )


def order_count_proc_sql(schema: str = SCHEMA) -> str:
    return (
        f"CREATE OR ALTER PROCEDURE {names.qualified(schema, 'usp_OrderCount')} AS\n"
        f"SELECT COUNT(*) AS [OrderCount] FROM {names.qualified(schema, 'vw_OpenOrders')};\n"
    )


def partition_function_sql(boundaries: Sequence[str] = ("'2025-01-01'", "'2026-01-01'")) -> str:
    joined = ", ".join(boundaries)
    return f"CREATE PARTITION FUNCTION {names.quote(PF_YEAR)} (date)\nAS RANGE RIGHT FOR VALUES ({joined});\n"


def partition_scheme_sql() -> str:
    return (
        f"CREATE PARTITION SCHEME {names.quote(PS_YEAR)}\n"
        f"AS PARTITION {names.quote(PF_YEAR)}\n"
        "ALL TO ([PRIMARY]);\n"
    )


def partitioned_events_sql(
    table_name: str,
    *,
    schema: str = SCHEMA,
    compression_clause: str = (
        "WITH (DATA_COMPRESSION = ROW ON PARTITIONS (1), DATA_COMPRESSION = PAGE ON PARTITIONS (2 TO 3))"
    ),
) -> str:
    q = names.qualified(schema, table_name)
    return (
        f"CREATE TABLE {q} (\n"
        "    [EventId] bigint NOT NULL,\n"
        "    [EventDate] date NOT NULL\n"
        ")\n"
        f"ON {names.quote(PS_YEAR)}([EventDate])\n"
        f"{compression_clause};\n"
    )


def external_data_source_sql() -> str:
    return (
        f"CREATE EXTERNAL DATA SOURCE {names.quote(EDS_LAKE)}\n"
        "WITH (TYPE = BLOB_STORAGE, LOCATION = N'${AZSQLCD_VAR_LAKE_URL}');\n"
    )


def external_file_format_sql() -> str:
    return (
        f"CREATE EXTERNAL FILE FORMAT {names.quote(EFF_CSV)}\n"
        "WITH (FORMAT_TYPE = DELIMITEDTEXT, "
        "FORMAT_OPTIONS (FIELD_TERMINATOR = N',', USE_TYPE_DEFAULT = TRUE));\n"
    )


def external_table_sql(schema: str = SCHEMA) -> str:
    q = names.qualified(schema, EXT_TABLE)
    return (
        f"CREATE EXTERNAL TABLE {q} (\n"
        "    [OrderId] int NOT NULL,\n"
        "    [Amount] decimal(18, 2) NULL\n"
        ")\n"
        f"WITH (DATA_SOURCE = {names.quote(EDS_LAKE)}, LOCATION = N'/demo/', "
        f"FILE_FORMAT = {names.quote(EFF_CSV)});\n"
    )


def indexed_view_sql(schema: str = SCHEMA, *, extra_col: bool = False) -> str:
    extra = ", SUM([Amount]) AS [TotalAmount]" if extra_col else ""
    return (
        f"CREATE OR ALTER VIEW {names.qualified(schema, 'vw_OrderTotals')}\n"
        "WITH SCHEMABINDING\n"
        "AS\n"
        f"SELECT [CustomerId], COUNT_BIG(*) AS [OrderCount]{extra}\n"
        f"FROM {names.qualified(schema, 'Order')}\n"
        "GROUP BY [CustomerId];\n"
        "GO\n"
        f"CREATE UNIQUE CLUSTERED INDEX [UCIX_vw_OrderTotals_CustomerId]\n"
        f"    ON {names.qualified(schema, 'vw_OrderTotals')} ([CustomerId]);\n"
    )


def order_trigger_sql(schema: str = SCHEMA) -> str:
    return (
        f"CREATE OR ALTER TRIGGER {names.qualified(schema, 'tr_Order_Audit')}\n"
        f"ON {names.qualified(schema, 'Order')}\n"
        "AFTER INSERT\n"
        "AS\n"
        "BEGIN\n"
        "    SET NOCOUNT ON;\n"
        "    SELECT COUNT(*) FROM inserted WHERE 1 = 0;\n"
        "END;\n"
    )


@dataclass
class E2ERepo:
    """Temporary git repository evolved across the CLI E2E passes."""

    root: Path
    server: str
    database: str
    target: str
    base_commit: str
    head_commit: str
    lake_url: str = DEFAULT_LAKE_URL
    _git_env: dict[str, str] = field(default_factory=dict, repr=False)

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", *args],
            cwd=self.root,
            env=self._git_env,
            capture_output=True,
            check=True,
        )
        return done.stdout.decode("utf-8").strip()

    def write(self, rel_path: str, text: str) -> Path:
        target = self.root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
        return target

    def write_object(self, kind: str, schema: str | None, name: str, text: str) -> Path:
        rel_path = names.path_for(kind, schema, name)
        return self.write(rel_path, canonical(rel_path, text))

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        sha = self.git("rev-parse", "HEAD")
        self.git("update-ref", "refs/remotes/origin/main", sha)
        self.head_commit = sha
        return sha


def build_e2e_repo(
    root: Path,
    *,
    server: str = "sql-contoso-disposable.database.windows.net",
    database: str = "contoso_disposable",
    target: str = TARGET,
    lake_url: str = DEFAULT_LAKE_URL,
    with_seed_objects: bool = True,
    with_partitions_and_external: bool = False,
) -> E2ERepo:
    """Create a canonical, lint-clean disposable E2E git repository on disk (no DB connection)."""
    git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    git_env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    root.mkdir(parents=True, exist_ok=True)

    repo = E2ERepo(
        root=root,
        server=server,
        database=database,
        target=target,
        base_commit="",
        head_commit="",
        lake_url=lake_url,
        _git_env=git_env,
    )
    repo.git("-c", "init.defaultBranch=main", "init", "-q")
    for key, val in {
        "user.name": "azsqlcd live cli e2e",
        "user.email": "cli-e2e@example.invalid",
        "core.autocrlf": "false",
        "commit.gpgsign": "false",
    }.items():
        repo.git("config", key, val)

    repo.write(".gitignore", ".azsqlcd/\n")
    repo.write(
        release.CONFIG_PATH,
        config_toml(server, database, env=ENV, target=target, lake_url=lake_url),
    )
    repo.write(chain.SUM_PATH, chain.format_sum(chain.Chain(False, ())))
    repo.write(chain.TOMBSTONES_PATH, "# no module is dropped yet\n")
    base_sha = repo.commit("r1: base disposable repository")
    repo.base_commit = base_sha

    if with_seed_objects:
        repo.write_object("SCHEMA", None, SCHEMA, schema_sql(SCHEMA))
        repo.write_object("TABLE", SCHEMA, "Customer", customer_table_sql(SCHEMA))
        repo.write(names.path_for("VIEW", SCHEMA, "vw_Customers"), customer_view_sql(SCHEMA))
        if with_partitions_and_external:
            repo.write_object("PARTITION_FUNCTION", None, PF_YEAR, partition_function_sql())
            repo.write_object("PARTITION_SCHEME", None, PS_YEAR, partition_scheme_sql())
            repo.write_object("TABLE", SCHEMA, "Events", partitioned_events_sql("Events"))
            repo.write_object("TABLE", SCHEMA, "EventsStage", partitioned_events_sql("EventsStage"))
            repo.write_object("EXTERNAL_DATA_SOURCE", None, EDS_LAKE, external_data_source_sql())
            repo.write_object("EXTERNAL_FILE_FORMAT", None, EFF_CSV, external_file_format_sql())
            repo.write_object("EXTERNAL_TABLE", SCHEMA, EXT_TABLE, external_table_sql(SCHEMA))
        result = gen.generate(repo.root, base_sha, "seed_e2e")
        gen.write_result(repo.root, result)
        if result.file and result.text and "reason: TODO" in result.text:
            updated = result.text.replace("reason: TODO", "reason: seed disposable e2e repository")
            (repo.root / "migrations" / result.file).write_bytes(updated.encode("utf-8"))
            gen.write_resum(repo.root, gen.resum(repo.root, base_sha))
        repo.commit("r2: seed disposable objects")

    return repo


# ------------------------------------------------------------------ CLI subprocess execution
@dataclass(frozen=True)
class CliResult:
    argv: tuple[str, ...]
    exit_code: int
    stdout: str
    stderr: str
    reason_code: str
    duration_s: float


type CliRunner = Callable[[Sequence[str], Path | None], CliResult]


def _extract_reason_code(exit_code: int, stderr: str) -> str:
    if exit_code == 0:
        return "OK"
    match = _REASON_LINE_RE.search(stderr)
    return match.group(1) if match else f"EXIT_{exit_code}"


def run_cli(
    argv: Sequence[str],
    cwd: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    timeout_s: float = 300.0,
) -> CliResult:
    """Invoke the real ``azsqlcd`` CLI via ``sys.executable -m azsqlcd``."""
    started = time.monotonic()
    cmd = [sys.executable, "-m", "azsqlcd", *argv]
    done = subprocess.run(
        cmd,
        cwd=cwd,
        env=dict(env) if env is not None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
    )
    elapsed = round(time.monotonic() - started, 3)
    return CliResult(
        argv=tuple(argv),
        exit_code=done.returncode,
        stdout=done.stdout,
        stderr=done.stderr,
        reason_code=_extract_reason_code(done.returncode, done.stderr),
        duration_s=elapsed,
    )


def cli_supports_subcommand(cli: CliRunner, subcommand: str, cwd: Path | None = None) -> bool:
    """Probe whether the installed ``azsqlcd`` CLI exposes ``subcommand``."""
    res = cli([subcommand, "--help"], cwd)
    return res.exit_code == 0


def cli_supports_flag(cli: CliRunner, subcommand: str, flag: str, cwd: Path | None = None) -> bool:
    """Probe whether ``azsqlcd <subcommand> --help`` advertises ``flag``."""
    res = cli([subcommand, "--help"], cwd)
    return res.exit_code == 0 and flag in res.stdout


# ------------------------------------------------------------------ results & summary
@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str  # pass | fail | skipped | not_run
    command: str = ""
    exit_code: int | None = None
    reason_code: str = ""
    detail: str = ""
    duration_s: float = 0.0


@dataclass(frozen=True)
class PassResult:
    pass_id: str
    status: str  # pass | fail | skipped | not_run
    checks: tuple[CheckResult, ...] = ()
    detail: str = ""
    duration_s: float = 0.0


def _pass_status(checks: Sequence[CheckResult]) -> str:
    if any(c.status == FAIL for c in checks):
        return FAIL
    if any(c.status == NOT_RUN for c in checks):
        return NOT_RUN
    if checks and all(c.status == SKIPPED for c in checks):
        return SKIPPED
    return PASS


def summarize_results(
    pass_results: Sequence[PassResult],
    *,
    redactions: Mapping[str, str] | None = None,
    tool_version: str = __version__,
    selected_passes: Sequence[str] | None = None,
    with_security: bool = False,
    kept_objects: bool = False,
) -> dict[str, Any]:
    """Produce a sanitized, JSON-serializable summary of all pass and check results."""
    pass_totals = {s: sum(1 for p in pass_results if p.status == s) for s in STATUSES}
    all_checks = [c for p in pass_results for c in p.checks]
    check_totals = {s: sum(1 for c in all_checks if c.status == s) for s in STATUSES}
    overall_ok = (
        pass_totals[FAIL] == 0
        and pass_totals[NOT_RUN] == 0
        and check_totals[FAIL] == 0
        and check_totals[NOT_RUN] == 0
    )
    payload: dict[str, Any] = {
        "tool_version": tool_version,
        "environment": ENV,
        "with_security": with_security,
        "kept_objects": kept_objects,
        "selected_passes": list(selected_passes)
        if selected_passes is not None
        else [p.pass_id for p in pass_results],
        "overall": PASS if overall_ok else FAIL,
        "exit_code": 0 if overall_ok else 1,
        "pass_totals": pass_totals,
        "check_totals": check_totals,
        "passes": [
            {
                "pass_id": p.pass_id,
                "status": p.status,
                "detail": p.detail,
                "duration_s": p.duration_s,
                "checks": [dataclasses.asdict(c) for c in p.checks],
            }
            for p in pass_results
        ],
    }
    return redact_payload(payload, redactions)


def resolve_report_path(out: Path) -> Path:
    """Accept either an explicit .json file path or a directory for --out."""
    return out if out.suffix.lower() == ".json" else out / REPORT_NAME


def write_report(out: Path, summary: Mapping[str, Any]) -> Path:
    """Write a sanitized JSON summary to disk (LF line endings, ASCII-safe)."""
    path = resolve_report_path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary, indent=2, ensure_ascii=True) + "\n", encoding="utf-8", newline="\n")
    return path


# ------------------------------------------------------------------ database cleanup
def _drop_external_tables_in_schema(session: Session, schema: str) -> list[str]:
    """Drop external tables (type = 'ET') strictly inside ``schema``."""
    lit = names.sql_literal(schema)
    query = (
        "/* azsqlcd:live_e2e_ext_tables */ SELECT s.[name], o.[name] "
        "FROM sys.objects AS o JOIN sys.schemas AS s ON s.[schema_id] = o.[schema_id] "
        f"WHERE s.[name] = {lit} AND RTRIM(o.[type]) = N'ET' AND o.[is_ms_shipped] = 0;"
    )
    found = state.rows(session, query)
    foreign = [row for row in found if str(row[0]) != schema]
    if foreign:
        raise RuntimeError(
            f"external-table cleanup query for schema {schema!r} returned foreign schema {foreign[0][0]!r}"
        )
    sent: list[str] = []
    for _, table_name in found:
        stmt = f"DROP EXTERNAL TABLE {names.qualified(schema, str(table_name))};"
        sent.append(stmt)
        session.execute(stmt)
    return sent


def cleanup_disposable_database(session: Session) -> list[str]:
    """Remove all objects created by live_cli_e2e.py in safe dependency order.

    Call ONLY after ``validate_disposable_target`` and ``live_spike.refuse_unless_disposable``
    have passed. Never touches any schema outside ``E2E_SCHEMAS`` or ``[azsqlcd]`` state tables.
    """
    sent: list[str] = []
    for schema in E2E_SCHEMAS:
        sent += _drop_external_tables_in_schema(session, schema)
        sent += live.drop_schema_objects(session, schema)

    db_scoped_drops = (
        (
            f"IF EXISTS (SELECT 1 FROM sys.partition_schemes WHERE [name] = {names.sql_literal(PS_YEAR)}) "
            f"DROP PARTITION SCHEME {names.quote(PS_YEAR)};"
        ),
        (
            f"IF EXISTS (SELECT 1 FROM sys.partition_functions WHERE [name] = {names.sql_literal(PF_YEAR)}) "
            f"DROP PARTITION FUNCTION {names.quote(PF_YEAR)};"
        ),
        (
            "IF OBJECT_ID(N'sys.external_file_formats') IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM sys.external_file_formats "
            f"WHERE [name] = {names.sql_literal(EFF_CSV)}) "
            f"DROP EXTERNAL FILE FORMAT {names.quote(EFF_CSV)};"
        ),
        (
            "IF OBJECT_ID(N'sys.external_data_sources') IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM sys.external_data_sources "
            f"WHERE [name] = {names.sql_literal(EDS_LAKE)}) "
            f"DROP EXTERNAL DATA SOURCE {names.quote(EDS_LAKE)};"
        ),
        (
            f"IF DATABASE_PRINCIPAL_ID({names.sql_literal(SECURITY_ROLE)}) IS NOT NULL "
            f"DROP ROLE {names.quote(SECURITY_ROLE)};"
        ),
    )
    for stmt in db_scoped_drops:
        sent.append(stmt)
        session.execute(stmt)

    for suffix in ("security", "deploy", "plan"):
        principal = f"azsqlcd-{PROJECT}-{ENV}-{suffix}"
        stmt = (
            f"IF DATABASE_PRINCIPAL_ID({names.sql_literal(principal)}) IS NOT NULL "
            f"DROP USER {names.quote(principal)};"
        )
        sent.append(stmt)
        session.execute(stmt)

    for table in ("object", "step", "run", "meta"):
        qualified = names.qualified(state.SCHEMA, table)
        stmt = f"IF OBJECT_ID({names.sql_literal(qualified)}, N'U') IS NOT NULL DROP TABLE {qualified};"
        sent.append(stmt)
        session.execute(stmt)

    return sent


# ------------------------------------------------------------------ run context & CLI helpers
class _Halt(Exception):
    """Stop remaining passes when a foundational preflight step fails."""

    def __init__(self, message: str, checks: Sequence[CheckResult] = ()) -> None:
        super().__init__(message)
        self.checks = tuple(checks)


@dataclass
class RunContext:
    repo: E2ERepo
    work_dir: Path
    inspector: Session
    cli: CliRunner
    server: str
    database: str
    target: str = TARGET
    with_security: bool = False
    redactions: dict[str, str] = field(default_factory=dict)
    release_counter: int = 0
    last_bundle_dir: Path | None = None
    last_digest: str | None = None

    def next_dir(self, label: str) -> Path:
        self.release_counter += 1
        path = self.work_dir / f"{self.release_counter:03d}_{label}"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def exec_cli(self, argv: Sequence[str], *, cwd: Path | None = None) -> CliResult:
        return self.cli(argv, cwd or self.repo.root)

    def scrub(self, text: str, *, limit: int = 300) -> str:
        cleaned = redact_text(text, self.redactions).strip()
        return cleaned if len(cleaned) <= limit else cleaned[:limit] + "..."

    def scalar(self, query: str) -> Any:
        return catalog.one_row(self.inspector, query)[0]

    def check_cli(
        self,
        checks: list[CheckResult],
        name: str,
        argv: Sequence[str],
        *,
        expected_exit: int = 0,
        expected_reason: str | None = None,
        extra_ok: Callable[[CliResult], tuple[bool, str]] | None = None,
        cwd: Path | None = None,
    ) -> CliResult:
        res = self.exec_cli(argv, cwd=cwd)
        cmd_label = "azsqlcd " + " ".join(argv[:3])
        problems: list[str] = []
        if res.exit_code != expected_exit:
            problems.append(f"expected exit {expected_exit}, saw {res.exit_code} ({res.reason_code})")
        if expected_reason is not None and res.reason_code != expected_reason:
            problems.append(f"expected reason {expected_reason}, saw {res.reason_code}")
        note = ""
        if not problems and extra_ok is not None:
            ok, msg = extra_ok(res)
            note = msg
            if not ok:
                problems.append(msg or "post-condition failed")
        if problems:
            err_excerpt = self.scrub(res.stderr or res.stdout)
            detail = "; ".join(problems) + (f" | {err_excerpt}" if err_excerpt else "")
            status = FAIL
        else:
            detail = self.scrub(note) if note else ""
            status = PASS
        checks.append(
            CheckResult(
                name=name,
                status=status,
                command=cmd_label,
                exit_code=res.exit_code,
                reason_code=res.reason_code,
                detail=detail,
                duration_s=res.duration_s,
            )
        )
        return res

    def gen_verify_build_deploy(
        self,
        checks: list[CheckResult],
        *,
        label: str,
        base_sha: str,
        migration_name: str | None,
        commit_message: str,
        allow_reason: str = "live cli e2e verification",
        prepend_batches: Sequence[str] = (),
        use_expect_plan: bool = True,
    ) -> tuple[bool, Path | None, str | None]:
        """Run the full CLI pipeline: gen (+ resum), verify, commit, build, plan, and deploy."""
        root_args = ["--root", str(self.repo.root)]
        if migration_name is not None:
            gen_res = self.check_cli(
                checks,
                f"{label}: azsqlcd gen ({migration_name})",
                ["gen", "--base", base_sha, "--name", migration_name, *root_args],
            )
            if gen_res.exit_code != 0:
                return False, None, None
            mig_dir = self.repo.root / "migrations"
            matches = sorted(mig_dir.glob(f"*__{migration_name}.sql"))
            if matches:
                mig_file = matches[-1]
                text = mig_file.read_text(encoding="utf-8")
                changed = False
                if prepend_batches:
                    lines = text.splitlines(keepends=True)
                    header_end = 0
                    while header_end < len(lines) and (
                        lines[header_end].startswith("-- azsqlcd:migration ")
                        or lines[header_end].startswith("-- azsqlcd:mode ")
                    ):
                        header_end += 1
                    injected = "".join(f"{batch}\nGO\n" for batch in prepend_batches)
                    text = "".join(lines[:header_end]) + injected + "".join(lines[header_end:])
                    changed = True
                if "reason: TODO" in text:
                    text = text.replace("reason: TODO", f"reason: {allow_reason}")
                    changed = True
                if changed:
                    mig_file.write_bytes(text.encode("utf-8"))
                    resum_res = self.check_cli(
                        checks,
                        f"{label}: azsqlcd gen --resum",
                        ["gen", "--base", base_sha, "--resum", *root_args],
                    )
                    if resum_res.exit_code != 0:
                        return False, None, None

        verify_res = self.check_cli(
            checks,
            f"{label}: azsqlcd verify",
            ["verify", "--base", base_sha, *root_args],
        )
        if verify_res.exit_code != 0:
            return False, None, None

        self.repo.commit(commit_message)
        dist_dir = self.next_dir(f"dist_{label}")
        build_res = self.check_cli(
            checks,
            f"{label}: azsqlcd build",
            ["build", "--commit", "HEAD", "--out", str(dist_dir), *root_args],
        )
        if build_res.exit_code != 0:
            return False, None, None

        digest = _extract_digest(build_res.stdout, dist_dir)
        if not digest:
            checks.append(
                CheckResult(
                    name=f"{label}: extract release digest",
                    status=FAIL,
                    detail="could not read release digest from build output or manifest.json",
                )
            )
            return False, None, None

        self.last_bundle_dir = dist_dir
        self.last_digest = digest

        plan_dir = self.next_dir(f"plan_{label}")
        plan_res = self.check_cli(
            checks,
            f"{label}: azsqlcd plan",
            [
                "plan",
                "--bundle",
                str(dist_dir),
                "--digest",
                digest,
                "--env",
                ENV,
                "--target",
                self.target,
                "--out",
                str(plan_dir),
            ],
        )
        if plan_res.exit_code != 0:
            return False, dist_dir, digest

        deploy_dir = self.next_dir(f"deploy_{label}")
        deploy_args = [
            "deploy",
            "--bundle",
            str(dist_dir),
            "--digest",
            digest,
            "--env",
            ENV,
            "--target",
            self.target,
            "--out",
            str(deploy_dir),
        ]
        if use_expect_plan:
            deploy_args += ["--expect-plan-file", str(plan_dir / "plan.json")]
        else:
            deploy_args.append("--inline-plan")
        deploy_args.append("--verify-clean")

        deploy_res = self.check_cli(checks, f"{label}: azsqlcd deploy", deploy_args)
        return deploy_res.exit_code == 0, dist_dir, digest


def _extract_digest(stdout: str, dist_dir: Path) -> str | None:
    match = _DIGEST_RE.search(stdout)
    if match:
        return match.group(1)
    manifest_path = dist_dir / "manifest.json"
    if manifest_path.is_file():
        return hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    return None


# ------------------------------------------------------------------ passes P0..P5
def pass_p0_preflight(ctx: RunContext) -> PassResult:
    """P0: setup-sql (idempotent), plan --connect-only / dry preflight, lint, verify."""
    started = time.monotonic()
    checks: list[CheckResult] = []
    root_args = ["--root", str(ctx.repo.root)]

    setup_res = ctx.check_cli(
        checks,
        "setup-sql generates state bootstrap script",
        ["setup-sql", "--env", ENV, "--target", ctx.target, *root_args],
        extra_ok=lambda r: (bool(r.stdout.strip()), "setup-sql output empty" if not r.stdout.strip() else ""),
    )
    if setup_res.exit_code != 0 or not setup_res.stdout.strip():
        raise _Halt("setup-sql failed", checks)

    # Apply setup-sql twice to verify idempotency on the live disposable database.
    try:
        for _ in range(2):
            for batch in lex.split_batches(setup_res.stdout):
                ctx.inspector.execute(batch.text)
        ctx.inspector.execute(live.SESSION_OPTIONS)
        meta = state.read_state(ctx.inspector).meta
        ok = (meta.project, meta.environment) == (PROJECT, ENV)
        checks.append(
            CheckResult(
                name="setup-sql applies idempotently and binds meta to disposable",
                status=PASS if ok else FAIL,
                detail="" if ok else f"unexpected meta binding: ({meta.project!r}, {meta.environment!r})",
            )
        )
        if not ok:
            raise _Halt("azsqlcd.meta did not bind to disposable", checks)
    except SqlError as error:
        checks.append(
            CheckResult(
                name="setup-sql applies idempotently and binds meta to disposable",
                status=FAIL,
                detail=safe_sql_error(error, ctx.redactions),
            )
        )
        raise _Halt("setup-sql execution failed", checks) from None

    ctx.check_cli(checks, "azsqlcd lint on seed repo", ["lint", *root_args])
    ctx.check_cli(
        checks,
        "azsqlcd verify on seed repo",
        ["verify", "--base", ctx.repo.base_commit, *root_args],
    )

    dist_dir = ctx.next_dir("dist_p0")
    build_res = ctx.check_cli(
        checks,
        "azsqlcd build seed release for preflight plan",
        ["build", "--commit", "HEAD", "--out", str(dist_dir), *root_args],
    )
    digest = _extract_digest(build_res.stdout, dist_dir) if build_res.exit_code == 0 else None
    if digest is not None:
        ctx.last_bundle_dir = dist_dir
        ctx.last_digest = digest
        plan_dir = ctx.next_dir("plan_p0")
        plan_argv = [
            "plan",
            "--bundle",
            str(dist_dir),
            "--digest",
            digest,
            "--env",
            ENV,
            "--target",
            ctx.target,
            "--out",
            str(plan_dir),
        ]
        if cli_supports_flag(ctx.cli, "plan", "--connect-only", ctx.repo.root):
            ctx.check_cli(checks, "azsqlcd plan --connect-only preflight", [*plan_argv, "--connect-only"])
        else:
            ctx.check_cli(
                checks,
                "azsqlcd plan dry preflight (--connect-only unavailable; verified read-only plan)",
                plan_argv,
            )

    return PassResult(
        pass_id="P0_preflight",
        status=_pass_status(checks),
        checks=tuple(checks),
        duration_s=round(time.monotonic() - started, 3),
    )


def pass_p1_core_lifecycle(ctx: RunContext) -> PassResult:
    """P1: gen, verify, build, plan, deploy, drift clean, exit 30 drift, resolve --accept-drift, align."""
    started = time.monotonic()
    checks: list[CheckResult] = []
    base_sha = ctx.repo.head_commit

    ctx.repo.write_object("TABLE", SCHEMA, "Order", order_table_sql(SCHEMA))
    ctx.repo.write(names.path_for("VIEW", SCHEMA, "vw_OpenOrders"), open_orders_view_sql(SCHEMA))
    ctx.repo.write(names.path_for("PROCEDURE", SCHEMA, "usp_OrderCount"), order_count_proc_sql(SCHEMA))

    ok, dist_dir, digest = ctx.gen_verify_build_deploy(
        checks,
        label="p1_core",
        base_sha=base_sha,
        migration_name="core_orders",
        commit_message="r3: core Order table, view, and procedure",
    )
    if not ok or dist_dir is None or digest is None:
        return PassResult(
            "P1_core_lifecycle", FAIL, tuple(checks), duration_s=round(time.monotonic() - started, 3)
        )

    target_args = [
        "--bundle",
        str(dist_dir),
        "--digest",
        digest,
        "--env",
        ENV,
        "--target",
        ctx.target,
    ]
    ctx.check_cli(checks, "p1_core: azsqlcd drift (clean)", ["drift", *target_args], expected_exit=0)

    # Induce out-of-band drift on the managed view via inspector session.
    view_key = names.object_key("VIEW", SCHEMA, "vw_OpenOrders")
    ctx.inspector.execute(
        f"ALTER VIEW {names.qualified(SCHEMA, 'vw_OpenOrders')} AS "
        f"SELECT [OrderId], [CustomerId], [Amount], 1 AS [OutOfBand] "
        f"FROM {names.qualified(SCHEMA, 'Order')} WHERE [Status] = 0;"
    )

    ctx.check_cli(
        checks,
        "p1_core: out-of-band drift detected (exit 30)",
        ["drift", *target_args],
        expected_exit=30,
        expected_reason="DRIFT_FOUND",
    )

    align_dir = ctx.next_dir("align_p1")
    ctx.check_cli(
        checks,
        "p1_core: azsqlcd align writes remediation script",
        [
            "align",
            "--root",
            str(ctx.repo.root),
            "--env",
            ENV,
            "--target",
            ctx.target,
            "--schema",
            SCHEMA,
            "--out",
            str(align_dir),
        ],
        extra_ok=lambda _: (
            (align_dir / "onboarding" / ENV / "align.sql").is_file()
            and (align_dir / "onboarding" / ENV / "align.md").is_file(),
            "align.sql and align.md written",
        ),
    )

    resolve_dir = ctx.next_dir("resolve_p1")
    ctx.check_cli(
        checks,
        "p1_core: azsqlcd resolve --accept-drift",
        [
            "resolve",
            *target_args,
            "--confirm-database",
            ctx.database,
            "--reason",
            "live cli e2e accept drift",
            "--accept-drift",
            view_key,
            "--out",
            str(resolve_dir),
        ],
    )
    ctx.check_cli(
        checks,
        "p1_core: azsqlcd drift clean after --accept-drift",
        ["drift", *target_args],
        expected_exit=0,
    )

    # Re-converge the view cleanly back to the git definition so later passes start clean.
    redeploy_dir = ctx.next_dir("redeploy_p1")
    ctx.check_cli(
        checks,
        "p1_core: re-deploy restores accepted view to git definition",
        ["deploy", *target_args, "--inline-plan", "--out", str(redeploy_dir)],
    )

    return PassResult(
        pass_id="P1_core_lifecycle",
        status=_pass_status(checks),
        checks=tuple(checks),
        duration_s=round(time.monotonic() - started, 3),
    )


def _table_partition_compressions(session: Session, schema: str, table: str) -> list[int]:
    rows_found = state.rows(
        session,
        "SELECT pt.[data_compression] FROM sys.indexes AS i "
        "JOIN sys.partitions AS pt ON pt.[object_id] = i.[object_id] AND pt.[index_id] = i.[index_id] "
        f"WHERE i.[object_id] = OBJECT_ID({names.sql_literal(names.qualified(schema, table))}) "
        "AND i.[index_id] IN (0, 1) ORDER BY pt.[partition_number];",
    )
    return [int(val) for (val,) in rows_found]


def _probe_external_file_format_support(
    session: Session,
    redactions: Mapping[str, str],
    *,
    eds_name: str | None = None,
    schema: str = SCHEMA,
) -> tuple[bool, str]:
    """Probe whether target Azure SQL tier supports external file formats and external tables."""
    probe_ff = f"EFF_{SCHEMA}_probe"
    probe_et = names.qualified(schema, "ExtProbeFeed")
    try:
        session.execute("BEGIN TRANSACTION;")
        try:
            session.execute(
                f"CREATE EXTERNAL FILE FORMAT {names.quote(probe_ff)} "
                "WITH (FORMAT_TYPE = DELIMITEDTEXT, FORMAT_OPTIONS (FIELD_TERMINATOR = N','));"
            )
            if eds_name is not None:
                session.execute(
                    f"CREATE EXTERNAL TABLE {probe_et} ([Id] int NOT NULL) "
                    f"WITH (DATA_SOURCE = {names.quote(eds_name)}, LOCATION = N'/demo/', "
                    f"FILE_FORMAT = {names.quote(probe_ff)});"
                )
        finally:
            session.execute("IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION;")
        return True, ""
    except SqlError as error:
        with contextlib.suppress(SqlError):
            session.execute("IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION;")
        err_text = safe_sql_error(error, redactions)
        return (
            False,
            f"target Azure SQL tier lacks external file format / PolyBase support ({err_text})",
        )


def pass_p2_partitions_and_external(ctx: RunContext) -> PassResult:
    """P2: partitions, per-partition compression, REBUILD PARTITION=2, SWITCH, SPLIT/MERGE, external."""
    started = time.monotonic()
    checks: list[CheckResult] = []

    # 2a. Partition function, scheme, Events + EventsStage with per-partition compression.
    base_sha = ctx.repo.head_commit
    ctx.repo.write_object("PARTITION_FUNCTION", None, PF_YEAR, partition_function_sql())
    ctx.repo.write_object("PARTITION_SCHEME", None, PS_YEAR, partition_scheme_sql())
    ctx.repo.write_object("TABLE", SCHEMA, "Events", partitioned_events_sql("Events"))
    ctx.repo.write_object("TABLE", SCHEMA, "EventsStage", partitioned_events_sql("EventsStage"))
    ok, dist_dir, digest = ctx.gen_verify_build_deploy(
        checks,
        label="p2_part_create",
        base_sha=base_sha,
        migration_name="partitioned_events",
        commit_message="r4: partition function, scheme, and per-partition compressed tables",
    )
    if not ok:
        return PassResult(
            "P2_partitions_and_external", FAIL, tuple(checks), duration_s=round(time.monotonic() - started, 3)
        )

    # 2b. Change partition 2 compression PAGE -> ROW (generates REBUILD PARTITION = 2).
    base_sha = ctx.repo.head_commit
    ctx.repo.write_object(
        "TABLE",
        SCHEMA,
        "Events",
        partitioned_events_sql(
            "Events",
            compression_clause=(
                "WITH (DATA_COMPRESSION = ROW ON PARTITIONS (1 TO 2), "
                "DATA_COMPRESSION = PAGE ON PARTITIONS (3))"
            ),
        ),
    )
    ok, _, _ = ctx.gen_verify_build_deploy(
        checks,
        label="p2_rebuild_p2",
        base_sha=base_sha,
        migration_name="rebuild_partition_2",
        commit_message="r5: rebuild partition 2 to ROW compression",
    )
    if ok:
        mig_matches = sorted((ctx.repo.root / "migrations").glob("*__rebuild_partition_2.sql"))
        mig_text = mig_matches[-1].read_text(encoding="utf-8") if mig_matches else ""
        has_rebuild = "REBUILD PARTITION = 2 WITH (DATA_COMPRESSION = ROW)" in mig_text
        checks.append(
            CheckResult(
                name="p2_rebuild_p2: generated migration uses REBUILD PARTITION = 2",
                status=PASS if has_rebuild else FAIL,
                detail="matched REBUILD PARTITION = 2 WITH (DATA_COMPRESSION = ROW)"
                if has_rebuild
                else "expected REBUILD PARTITION = 2 statement not found in migration",
            )
        )
        comp = _table_partition_compressions(ctx.inspector, SCHEMA, "Events")
        checks.append(
            CheckResult(
                name="p2_rebuild_p2: sys.partitions reflects [ROW, ROW, PAGE]",
                status=PASS if comp == [1, 1, 2] else FAIL,
                detail=f"observed data_compression={comp}",
            )
        )

    # 2c. SWITCH partition 1 from EventsStage -> Events.
    base_sha = ctx.repo.head_commit
    ctx.inspector.execute(
        f"INSERT INTO {names.qualified(SCHEMA, 'EventsStage')} ([EventId], [EventDate]) "
        "VALUES (1001, '2024-06-01');"
    )
    next_num = len(list((ctx.repo.root / "migrations").glob("[0-9][0-9][0-9][0-9]__*.sql"))) + 1
    switch_file = f"{next_num:04d}__switch_partition_1.sql"
    stage_q = names.qualified(SCHEMA, "EventsStage")
    switch_sql = (
        f"-- azsqlcd:migration {switch_file.removesuffix('.sql')}\n"
        "-- azsqlcd:mode tx\n"
        f"-- azsqlcd:allow LONG_LOCK {stage_q} reason: live cli e2e partition switch\n"
        f"ALTER TABLE {stage_q} SWITCH PARTITION 1 "
        f"TO {names.qualified(SCHEMA, 'Events')} PARTITION 1;\n"
        "GO\n"
    )
    ctx.repo.write(f"migrations/{switch_file}", switch_sql)
    resum_res = ctx.check_cli(
        checks,
        "p2_switch: azsqlcd gen --resum",
        ["gen", "--base", base_sha, "--resum", "--root", str(ctx.repo.root)],
    )
    if resum_res.exit_code == 0:
        ok, _, _ = ctx.gen_verify_build_deploy(
            checks,
            label="p2_switch",
            base_sha=base_sha,
            migration_name=None,
            commit_message="r6: switch partition 1 from EventsStage to Events",
        )
        if ok:
            switched_rows = int(ctx.scalar(f"SELECT COUNT(*) FROM {names.qualified(SCHEMA, 'Events')};"))
            checks.append(
                CheckResult(
                    name="p2_switch: row moved into Events via SWITCH PARTITION 1",
                    status=PASS if switched_rows == 1 else FAIL,
                    detail=f"Events row count={switched_rows}",
                )
            )

    # 2d. Normalize compression before SPLIT/MERGE so catalog read-back stays uniform across partitions.
    base_sha = ctx.repo.head_commit
    uniform = "WITH (DATA_COMPRESSION = PAGE)"
    ctx.repo.write_object(
        "TABLE", SCHEMA, "Events", partitioned_events_sql("Events", compression_clause=uniform)
    )
    ctx.repo.write_object(
        "TABLE", SCHEMA, "EventsStage", partitioned_events_sql("EventsStage", compression_clause=uniform)
    )
    ok, _, _ = ctx.gen_verify_build_deploy(
        checks,
        label="p2_uniform_comp",
        base_sha=base_sha,
        migration_name="uniform_partition_compression",
        commit_message="r7: normalize Events/EventsStage to PAGE compression",
    )

    # 2e. SPLIT RANGE ('2027-01-01').
    if ok:
        base_sha = ctx.repo.head_commit
        ctx.repo.write_object(
            "PARTITION_FUNCTION",
            None,
            PF_YEAR,
            partition_function_sql(("'2025-01-01'", "'2026-01-01'", "'2027-01-01'")),
        )
        ok, _, _ = ctx.gen_verify_build_deploy(
            checks,
            label="p2_split_range",
            base_sha=base_sha,
            migration_name="split_partition_2027",
            commit_message="r8: SPLIT RANGE 2027-01-01",
            prepend_batches=(f"ALTER PARTITION SCHEME {names.quote(PS_YEAR)} NEXT USED [PRIMARY];",),
        )
        if ok:
            count_after_split = len(_table_partition_compressions(ctx.inspector, SCHEMA, "Events"))
            checks.append(
                CheckResult(
                    name="p2_split_range: Events has 4 partitions after SPLIT RANGE",
                    status=PASS if count_after_split == 4 else FAIL,
                    detail=f"partition count={count_after_split}",
                )
            )

    # 2f. MERGE RANGE ('2027-01-01').
    if ok:
        base_sha = ctx.repo.head_commit
        ctx.repo.write_object("PARTITION_FUNCTION", None, PF_YEAR, partition_function_sql())
        ok, _, _ = ctx.gen_verify_build_deploy(
            checks,
            label="p2_merge_range",
            base_sha=base_sha,
            migration_name="merge_partition_2027",
            commit_message="r9: MERGE RANGE 2027-01-01",
        )
        if ok:
            count_after_merge = len(_table_partition_compressions(ctx.inspector, SCHEMA, "Events"))
            checks.append(
                CheckResult(
                    name="p2_merge_range: Events returns to 3 partitions after MERGE RANGE",
                    status=PASS if count_after_merge == 3 else FAIL,
                    detail=f"partition count={count_after_merge}",
                )
            )

    # 2g. External data source using [env.disposable.vars] placeholder ${AZSQLCD_VAR_LAKE_URL}.
    base_sha = ctx.repo.head_commit
    ctx.repo.write_object("EXTERNAL_DATA_SOURCE", None, EDS_LAKE, external_data_source_sql())
    eds_ok, _, _ = ctx.gen_verify_build_deploy(
        checks,
        label="p2_external_data_source",
        base_sha=base_sha,
        migration_name="external_data_source",
        commit_message="r10: external data source with env var placeholder",
    )
    if eds_ok:
        live_loc = ctx.scalar(
            f"SELECT [location] FROM sys.external_data_sources WHERE [name] = {names.sql_literal(EDS_LAKE)};"
        )
        checks.append(
            CheckResult(
                name="p2_external_data_source: placeholder resolved in sys.external_data_sources",
                status=PASS if str(live_loc) == ctx.repo.lake_url else FAIL,
                detail="location matched [env.disposable.vars] LAKE_URL"
                if str(live_loc) == ctx.repo.lake_url
                else "location mismatch",
            )
        )

    # 2h. External file format + external table (skip cleanly with reason if tier lacks PolyBase).
    polybase_ok, skip_reason = _probe_external_file_format_support(
        ctx.inspector,
        ctx.redactions,
        eds_name=EDS_LAKE if eds_ok else None,
        schema=SCHEMA,
    )
    if not polybase_ok:
        checks.append(
            CheckResult(
                name="p2_external_table: external file format and external table",
                status=SKIPPED,
                detail=skip_reason,
            )
        )
    else:
        base_sha = ctx.repo.head_commit
        ctx.repo.write_object("EXTERNAL_FILE_FORMAT", None, EFF_CSV, external_file_format_sql())
        ctx.repo.write_object("EXTERNAL_TABLE", SCHEMA, EXT_TABLE, external_table_sql(SCHEMA))
        ctx.gen_verify_build_deploy(
            checks,
            label="p2_external_table",
            base_sha=base_sha,
            migration_name="external_format_and_table",
            commit_message="r11: external file format and external table",
        )

    return PassResult(
        pass_id="P2_partitions_and_external",
        status=_pass_status(checks),
        checks=tuple(checks),
        duration_s=round(time.monotonic() - started, 3),
    )


def _probe_lint_supports_migration_stmt(
    ctx: RunContext,
    stmt: str,
    *,
    extra_header: str = "",
) -> bool:
    """Check offline whether the installed CLI's linter accepts a migration statement."""
    probe_dir = ctx.next_dir("probe_lint")
    probe_repo = build_e2e_repo(
        probe_dir / "repo",
        server=ctx.server,
        database=ctx.database,
        target=ctx.target,
        lake_url=ctx.repo.lake_url,
        with_seed_objects=False,
    )
    mig_text = f"-- azsqlcd:migration 0001__probe\n-- azsqlcd:mode tx\n{extra_header}{stmt}\nGO\n"
    probe_repo.write("migrations/0001__probe.sql", mig_text)
    probe_repo.write(
        chain.SUM_PATH,
        chain.format_sum(
            chain.Chain(
                False, (chain.ChainEntry("0001__probe.sql", chain.file_sha256(mig_text.encode()), "tx"),)
            )
        ),
    )
    res = ctx.exec_cli(["lint", "--root", str(probe_repo.root)], cwd=probe_repo.root)
    return res.exit_code == 0


def _probe_lint_supports_view_file(ctx: RunContext, view_text: str) -> bool:
    probe_dir = ctx.next_dir("probe_view")
    probe_repo = build_e2e_repo(
        probe_dir / "repo",
        server=ctx.server,
        database=ctx.database,
        target=ctx.target,
        lake_url=ctx.repo.lake_url,
        with_seed_objects=False,
    )
    probe_repo.write(names.path_for("VIEW", SCHEMA, "vw_OrderTotals"), view_text)
    res = ctx.exec_cli(["lint", "--root", str(probe_repo.root)], cwd=probe_repo.root)
    return res.exit_code == 0


def pass_p3_views_props_ct_state(ctx: RunContext) -> PassResult:
    """P3: indexed view, MS_Description, Change Tracking, constraint/trigger/index state transitions."""
    started = time.monotonic()
    checks: list[CheckResult] = []
    q_order = names.qualified(SCHEMA, "Order")

    # 3a. Indexed view (WITH SCHEMABINDING + UNIQUE CLUSTERED INDEX).
    iv_sql = indexed_view_sql(SCHEMA)
    if not _probe_lint_supports_view_file(ctx, iv_sql):
        checks.append(
            CheckResult(
                name="p3_indexed_view: WITH SCHEMABINDING + UNIQUE CLUSTERED INDEX",
                status=SKIPPED,
                detail="installed CLI does not yet accept indexed view files in lint",
            )
        )
    else:
        base_sha = ctx.repo.head_commit
        ctx.repo.write(names.path_for("VIEW", SCHEMA, "vw_OrderTotals"), iv_sql)
        ok, _, _ = ctx.gen_verify_build_deploy(
            checks,
            label="p3_indexed_view",
            base_sha=base_sha,
            migration_name=None,
            commit_message="p3: add indexed view vw_OrderTotals",
        )
        if ok:
            iv_lit = names.sql_literal(names.qualified(SCHEMA, "vw_OrderTotals"))
            idx_count = int(
                ctx.scalar(
                    "SELECT COUNT(*) FROM sys.indexes "
                    f"WHERE [object_id] = OBJECT_ID({iv_lit}) "
                    "AND [name] = N'UCIX_vw_OrderTotals_CustomerId';"
                )
            )
            checks.append(
                CheckResult(
                    name="p3_indexed_view: UNIQUE CLUSTERED INDEX present on view",
                    status=PASS if idx_count == 1 else FAIL,
                    detail=f"index count={idx_count}",
                )
            )

    # 3b. Extended properties (MS_Description) — modelled in Order table file and generated via gen.
    ep_description = "Live CLI E2E order table"
    ep_stmt = (
        "EXEC sys.sp_addextendedproperty "
        f"@name = N'MS_Description', @value = {names.sql_literal(ep_description)}, "
        f"@level0type = N'SCHEMA', @level0name = {names.sql_literal(SCHEMA)}, "
        "@level1type = N'TABLE', @level1name = N'Order';"
    )
    has_description = False
    if not _probe_lint_supports_migration_stmt(ctx, ep_stmt):
        checks.append(
            CheckResult(
                name="p3_extended_props: MS_Description extended property",
                status=SKIPPED,
                detail="installed CLI does not yet model sp_addextendedproperty / MS_Description",
            )
        )
    else:
        base_sha = ctx.repo.head_commit
        ctx.repo.write_object("TABLE", SCHEMA, "Order", order_table_sql(SCHEMA, description=ep_description))
        ok, _, _ = ctx.gen_verify_build_deploy(
            checks,
            label="p3_extended_props",
            base_sha=base_sha,
            migration_name="order_description",
            commit_message="p3: add MS_Description extended property",
        )
        if ok:
            has_description = True
            ep_count = int(
                ctx.scalar(
                    "SELECT COUNT(*) FROM sys.extended_properties "
                    f"WHERE [major_id] = OBJECT_ID({names.sql_literal(q_order)}) "
                    "AND [minor_id] = 0 AND [name] = N'MS_Description';"
                )
            )
            checks.append(
                CheckResult(
                    name="p3_extended_props: MS_Description recorded in sys.extended_properties",
                    status=PASS if ep_count == 1 else FAIL,
                    detail=f"extended property count={ep_count}",
                )
            )

    # 3c. Table-level Change Tracking (skip cleanly if DB-level Change Tracking is disabled).
    ct_db_enabled = int(
        ctx.scalar("SELECT COUNT(*) FROM sys.change_tracking_databases WHERE [database_id] = DB_ID();")
    )
    ct_stmt = f"ALTER TABLE {q_order} ENABLE CHANGE_TRACKING WITH (TRACK_COLUMNS_UPDATED = ON);"
    if ct_db_enabled == 0:
        checks.append(
            CheckResult(
                name="p3_change_tracking: table-level Change Tracking",
                status=SKIPPED,
                detail="database-level Change Tracking is disabled on target database",
            )
        )
    elif not _probe_lint_supports_migration_stmt(ctx, ct_stmt):
        checks.append(
            CheckResult(
                name="p3_change_tracking: table-level Change Tracking",
                status=SKIPPED,
                detail="installed CLI does not yet model ENABLE/DISABLE CHANGE_TRACKING",
            )
        )
    else:
        base_sha = ctx.repo.head_commit
        ctx.repo.write_object(
            "TABLE",
            SCHEMA,
            "Order",
            order_table_sql(
                SCHEMA,
                description=ep_description if has_description else None,
                change_tracking=True,
            ),
        )
        ok, _, _ = ctx.gen_verify_build_deploy(
            checks,
            label="p3_change_tracking",
            base_sha=base_sha,
            migration_name="enable_change_tracking",
            commit_message="p3: enable table-level Change Tracking",
        )
        if ok:
            ct_tbl = int(
                ctx.scalar(
                    "SELECT COUNT(*) FROM sys.change_tracking_tables "
                    f"WHERE [object_id] = OBJECT_ID({names.sql_literal(q_order)});"
                )
            )
            checks.append(
                CheckResult(
                    name="p3_change_tracking: sys.change_tracking_tables enabled for Order",
                    status=PASS if ct_tbl == 1 else FAIL,
                    detail=f"change_tracking_tables count={ct_tbl}",
                )
            )

    # 3d. Constraint NOCHECK / CHECK.
    nocheck_stmt = f"ALTER TABLE {q_order} NOCHECK CONSTRAINT [CK_Order_Status];"
    check_stmt = f"ALTER TABLE {q_order} WITH CHECK CHECK CONSTRAINT [CK_Order_Status];"
    if not _probe_lint_supports_migration_stmt(ctx, nocheck_stmt):
        checks.append(
            CheckResult(
                name="p3_constraint_state: NOCHECK / CHECK constraint transitions",
                status=SKIPPED,
                detail="installed CLI does not yet model NOCHECK/CHECK CONSTRAINT state transitions",
            )
        )
    else:
        for step_label, stmt, allow_hdr, expected_disabled in (
            ("p3_constraint_nocheck", nocheck_stmt, "", 1),
            (
                "p3_constraint_check",
                check_stmt,
                f"-- azsqlcd:allow LONG_LOCK {q_order} reason: live cli e2e check constraint\n",
                0,
            ),
        ):
            base_sha = ctx.repo.head_commit
            next_num = len(list((ctx.repo.root / "migrations").glob("[0-9][0-9][0-9][0-9]__*.sql"))) + 1
            mig_file = f"{next_num:04d}__{step_label}.sql"
            ctx.repo.write(
                f"migrations/{mig_file}",
                f"-- azsqlcd:migration {mig_file.removesuffix('.sql')}\n"
                f"-- azsqlcd:mode tx\n{allow_hdr}{stmt}\nGO\n",
            )
            ctx.check_cli(
                checks,
                f"{step_label}: azsqlcd gen --resum",
                ["gen", "--base", base_sha, "--resum", "--root", str(ctx.repo.root)],
            )
            ok, _, _ = ctx.gen_verify_build_deploy(
                checks,
                label=step_label,
                base_sha=base_sha,
                migration_name=None,
                commit_message=f"p3: {step_label}",
            )
            if ok:
                is_disabled = int(
                    ctx.scalar(
                        "SELECT CAST([is_disabled] AS int) FROM sys.check_constraints "
                        f"WHERE [parent_object_id] = OBJECT_ID({names.sql_literal(q_order)}) "
                        "AND [name] = N'CK_Order_Status';"
                    )
                )
                checks.append(
                    CheckResult(
                        name=f"{step_label}: is_disabled == {expected_disabled}",
                        status=PASS if is_disabled == expected_disabled else FAIL,
                        detail=f"is_disabled={is_disabled}",
                    )
                )

    # 3e. Trigger DISABLE / ENABLE.
    disable_tr_stmt = f"DISABLE TRIGGER {names.qualified(SCHEMA, 'tr_Order_Audit')} ON {q_order};"
    enable_tr_stmt = f"ENABLE TRIGGER {names.qualified(SCHEMA, 'tr_Order_Audit')} ON {q_order};"
    if not _probe_lint_supports_migration_stmt(ctx, disable_tr_stmt):
        checks.append(
            CheckResult(
                name="p3_trigger_state: DISABLE / ENABLE trigger transitions",
                status=SKIPPED,
                detail="installed CLI does not yet model DISABLE/ENABLE TRIGGER state transitions",
            )
        )
    else:
        base_sha = ctx.repo.head_commit
        ctx.repo.write(names.path_for("TRIGGER", SCHEMA, "tr_Order_Audit"), order_trigger_sql(SCHEMA))
        tr_ok, _, _ = ctx.gen_verify_build_deploy(
            checks,
            label="p3_trigger_create",
            base_sha=base_sha,
            migration_name=None,
            commit_message="p3: deploy trigger tr_Order_Audit",
        )
        if tr_ok:
            for step_label, stmt, expected_disabled in (
                ("p3_trigger_disable", disable_tr_stmt, 1),
                ("p3_trigger_enable", enable_tr_stmt, 0),
            ):
                base_sha = ctx.repo.head_commit
                next_num = len(list((ctx.repo.root / "migrations").glob("[0-9][0-9][0-9][0-9]__*.sql"))) + 1
                mig_file = f"{next_num:04d}__{step_label}.sql"
                ctx.repo.write(
                    f"migrations/{mig_file}",
                    f"-- azsqlcd:migration {mig_file.removesuffix('.sql')}\n-- azsqlcd:mode tx\n{stmt}\nGO\n",
                )
                ctx.check_cli(
                    checks,
                    f"{step_label}: azsqlcd gen --resum",
                    ["gen", "--base", base_sha, "--resum", "--root", str(ctx.repo.root)],
                )
                ok, _, _ = ctx.gen_verify_build_deploy(
                    checks,
                    label=step_label,
                    base_sha=base_sha,
                    migration_name=None,
                    commit_message=f"p3: {step_label}",
                )
                if ok:
                    is_disabled = int(
                        ctx.scalar(
                            "SELECT CAST([is_disabled] AS int) FROM sys.triggers "
                            f"WHERE [parent_id] = OBJECT_ID({names.sql_literal(q_order)}) "
                            "AND [name] = N'tr_Order_Audit';"
                        )
                    )
                    checks.append(
                        CheckResult(
                            name=f"{step_label}: trigger is_disabled == {expected_disabled}",
                            status=PASS if is_disabled == expected_disabled else FAIL,
                            detail=f"is_disabled={is_disabled}",
                        )
                    )

    # 3f. Index DISABLE / REBUILD.
    disable_ix_stmt = f"ALTER INDEX [IX_Order_Customer] ON {q_order} DISABLE;"
    rebuild_ix_stmt = f"ALTER INDEX [IX_Order_Customer] ON {q_order} REBUILD;"
    if not _probe_lint_supports_migration_stmt(ctx, disable_ix_stmt):
        checks.append(
            CheckResult(
                name="p3_index_state: DISABLE / REBUILD index transitions",
                status=SKIPPED,
                detail="installed CLI does not yet model ALTER INDEX DISABLE/REBUILD transitions",
            )
        )
    else:
        for step_label, stmt, allow_hdr, expected_disabled in (
            ("p3_index_disable", disable_ix_stmt, "", 1),
            (
                "p3_index_rebuild",
                rebuild_ix_stmt,
                f"-- azsqlcd:allow LONG_LOCK {q_order} reason: live cli e2e rebuild index\n",
                0,
            ),
        ):
            base_sha = ctx.repo.head_commit
            next_num = len(list((ctx.repo.root / "migrations").glob("[0-9][0-9][0-9][0-9]__*.sql"))) + 1
            mig_file = f"{next_num:04d}__{step_label}.sql"
            ctx.repo.write(
                f"migrations/{mig_file}",
                f"-- azsqlcd:migration {mig_file.removesuffix('.sql')}\n"
                f"-- azsqlcd:mode tx\n{allow_hdr}{stmt}\nGO\n",
            )
            ctx.check_cli(
                checks,
                f"{step_label}: azsqlcd gen --resum",
                ["gen", "--base", base_sha, "--resum", "--root", str(ctx.repo.root)],
            )
            ok, _, _ = ctx.gen_verify_build_deploy(
                checks,
                label=step_label,
                base_sha=base_sha,
                migration_name=None,
                commit_message=f"p3: {step_label}",
            )
            if ok:
                is_disabled = int(
                    ctx.scalar(
                        "SELECT CAST([is_disabled] AS int) FROM sys.indexes "
                        f"WHERE [object_id] = OBJECT_ID({names.sql_literal(q_order)}) "
                        "AND [name] = N'IX_Order_Customer';"
                    )
                )
                checks.append(
                    CheckResult(
                        name=f"{step_label}: index is_disabled == {expected_disabled}",
                        status=PASS if is_disabled == expected_disabled else FAIL,
                        detail=f"is_disabled={is_disabled}",
                    )
                )

    return PassResult(
        pass_id="P3_views_props_ct_state",
        status=_pass_status(checks),
        checks=tuple(checks),
        duration_s=round(time.monotonic() - started, 3),
    )


def _supports_unmodelled_ddl() -> bool:
    return "UNMODELLED_DDL" in lint.ALLOW_CODES


def pass_p4_escape_hatch_and_adopt(ctx: RunContext) -> PassResult:
    """P4: -- azsqlcd:ddl escape hatch, fmt --check, export, baseline, and adopt."""
    started = time.monotonic()
    checks: list[CheckResult] = []
    root_args = ["--root", str(ctx.repo.root)]

    # 4a. -- azsqlcd:ddl escape hatch (allow UNMODELLED_DDL).
    if not _supports_unmodelled_ddl():
        checks.append(
            CheckResult(
                name="p4_escape_hatch: -- azsqlcd:ddl (allow UNMODELLED_DDL)",
                status=SKIPPED,
                detail="installed CLI does not yet support -- azsqlcd:ddl / UNMODELLED_DDL",
            )
        )
    else:
        base_sha = ctx.repo.head_commit
        ctx.repo.write(
            release.CONFIG_PATH,
            config_toml(
                ctx.server,
                ctx.database,
                env=ENV,
                target=ctx.target,
                lake_url=ctx.repo.lake_url,
                allow_unmodelled_ddl=True,
            ),
        )
        next_num = len(list((ctx.repo.root / "migrations").glob("[0-9][0-9][0-9][0-9]__*.sql"))) + 1
        mig_file = f"{next_num:04d}__escape_hatch_stats.sql"
        stat_name = f"ST_{SCHEMA}_Order_Status"
        ctx.repo.write(
            f"migrations/{mig_file}",
            (
                f"-- azsqlcd:migration {mig_file.removesuffix('.sql')}\n"
                "-- azsqlcd:mode tx\n"
                "-- azsqlcd:ddl\n"
                "-- azsqlcd:allow UNMODELLED_DDL batch reason: live cli e2e escape hatch check\n"
                f"CREATE STATISTICS {names.quote(stat_name)} "
                f"ON {names.qualified(SCHEMA, 'Order')} ([Status]);\n"
                "GO\n"
            ),
        )
        ctx.check_cli(
            checks,
            "p4_escape_hatch: azsqlcd gen --resum",
            ["gen", "--base", base_sha, "--resum", *root_args],
        )
        ok, _, _ = ctx.gen_verify_build_deploy(
            checks,
            label="p4_escape_hatch",
            base_sha=base_sha,
            migration_name=None,
            commit_message="p4: test -- azsqlcd:ddl escape hatch",
        )
        if ok:
            stat_count = int(
                ctx.scalar(
                    "SELECT COUNT(*) FROM sys.stats "
                    f"WHERE [object_id] = OBJECT_ID({names.sql_literal(names.qualified(SCHEMA, 'Order'))}) "
                    f"AND [name] = {names.sql_literal(stat_name)};"
                )
            )
            checks.append(
                CheckResult(
                    name="p4_escape_hatch: statistics object created via -- azsqlcd:ddl",
                    status=PASS if stat_count == 1 else FAIL,
                    detail=f"stat count={stat_count}",
                )
            )

    # 4b. azsqlcd fmt --check.
    if not cli_supports_subcommand(ctx.cli, "fmt", ctx.repo.root):
        checks.append(
            CheckResult(
                name="p4_fmt: azsqlcd fmt --check",
                status=SKIPPED,
                detail="installed CLI does not yet expose 'azsqlcd fmt'",
            )
        )
    else:
        ctx.check_cli(checks, "p4_fmt: azsqlcd fmt --check on canonical repo", ["fmt", "--check", *root_args])

    # 4c. azsqlcd export.
    export_dir = ctx.next_dir("export_p4")
    ctx.check_cli(
        checks,
        "p4_export: azsqlcd export writes canonical object files and snapshot",
        [
            "export",
            "--env",
            ENV,
            "--target",
            ctx.target,
            "--schema",
            SCHEMA,
            "--out",
            str(export_dir),
            *root_args,
        ],
        extra_ok=lambda _: (
            (export_dir / "onboarding" / ENV / "export.md").is_file()
            and (export_dir / "onboarding" / ENV / "snapshot.json").is_file(),
            "export.md and snapshot.json created",
        ),
    )

    # 4d. azsqlcd baseline on a newly created pre-existing schema [azsqlcd_e2e_adopt].
    ctx.inspector.execute(f"CREATE SCHEMA {names.quote(ADOPT_SCHEMA)};")
    ctx.inspector.execute(
        f"CREATE TABLE {names.qualified(ADOPT_SCHEMA, 'Note')} ("
        "[NoteId] int NOT NULL CONSTRAINT [PK_Note] PRIMARY KEY CLUSTERED, "
        "[Body] nvarchar(200) NOT NULL);"
    )
    ctx.inspector.execute(
        f"CREATE VIEW {names.qualified(ADOPT_SCHEMA, 'vw_Notes')} AS "
        f"SELECT [NoteId], [Body] FROM {names.qualified(ADOPT_SCHEMA, 'Note')};"
    )
    ctx.repo.write(
        release.CONFIG_PATH,
        config_toml(
            ctx.server,
            ctx.database,
            env=ENV,
            target=ctx.target,
            lake_url=ctx.repo.lake_url,
            schemas=E2E_SCHEMAS,
            allow_unmodelled_ddl=_supports_unmodelled_ddl(),
        ),
    )
    exp_adopt_res = ctx.check_cli(
        checks,
        "p4_baseline: export pre-existing schema azsqlcd_e2e_adopt into repo",
        [
            "export",
            "--env",
            ENV,
            "--target",
            ctx.target,
            "--schema",
            ADOPT_SCHEMA,
            "--out",
            str(ctx.repo.root),
            *root_args,
        ],
    )
    if exp_adopt_res.exit_code == 0:
        ctx.repo.commit("p4: onboard schema azsqlcd_e2e_adopt")
        dist_dir = ctx.next_dir("dist_p4_baseline")
        build_res = ctx.check_cli(
            checks,
            "p4_baseline: azsqlcd build",
            ["build", "--commit", "HEAD", "--out", str(dist_dir), *root_args],
        )
        digest = _extract_digest(build_res.stdout, dist_dir) if build_res.exit_code == 0 else None
        if digest is not None:
            ctx.last_bundle_dir = dist_dir
            ctx.last_digest = digest
            base_args = [
                "baseline",
                "--bundle",
                str(dist_dir),
                "--digest",
                digest,
                "--env",
                ENV,
                "--target",
                ctx.target,
                "--confirm-database",
                ctx.database,
                "--schema",
                ADOPT_SCHEMA,
            ]
            ctx.check_cli(
                checks,
                "p4_baseline: azsqlcd baseline --report-only",
                [*base_args, "--report-only"],
            )
            base_out = ctx.next_dir("baseline_p4")
            ctx.check_cli(
                checks,
                "p4_baseline: azsqlcd baseline records schema as managed",
                [*base_args, "--out", str(base_out)],
            )
            ctx.check_cli(
                checks,
                "p4_baseline: azsqlcd drift clean after baseline",
                [
                    "drift",
                    "--bundle",
                    str(dist_dir),
                    "--digest",
                    digest,
                    "--env",
                    ENV,
                    "--target",
                    ctx.target,
                ],
            )

    # 4e. azsqlcd adopt (unmanaged -> managed).
    legacy_proc = names.qualified(SCHEMA, "usp_LegacyAdopt")
    legacy_key = names.object_key("PROCEDURE", SCHEMA, "usp_LegacyAdopt")
    ctx.inspector.execute(f"CREATE PROCEDURE {legacy_proc} AS SELECT 1 AS [Legacy];")
    if cli_supports_subcommand(ctx.cli, "adopt", ctx.repo.root):
        adopt_res = ctx.check_cli(
            checks,
            "p4_adopt: azsqlcd adopt brings unmanaged object under management",
            [
                "adopt",
                "--root",
                str(ctx.repo.root),
                "--env",
                ENV,
                "--target",
                ctx.target,
                "--object",
                legacy_key,
            ],
        )
        if adopt_res.exit_code == 0:
            ctx.repo.commit("p4: adopt usp_LegacyAdopt")
            adopt_dist = ctx.next_dir("dist_p4_adopt")
            adopt_build = ctx.check_cli(
                checks,
                "p4_adopt: azsqlcd build after adopt",
                ["build", "--commit", "HEAD", "--out", str(adopt_dist), *root_args],
            )
            adopt_digest = (
                _extract_digest(adopt_build.stdout, adopt_dist) if adopt_build.exit_code == 0 else None
            )
            if adopt_digest is not None:
                ctx.last_bundle_dir = adopt_dist
                ctx.last_digest = adopt_digest
                adopt_out = ctx.next_dir("adopt_module_p4")
                ctx.check_cli(
                    checks,
                    "p4_adopt: azsqlcd resolve --adopt-module records adopted module",
                    [
                        "resolve",
                        "--bundle",
                        str(adopt_dist),
                        "--digest",
                        adopt_digest,
                        "--env",
                        ENV,
                        "--target",
                        ctx.target,
                        "--confirm-database",
                        ctx.database,
                        "--reason",
                        "live cli e2e adopt module",
                        "--adopt-module",
                        legacy_key,
                        "--out",
                        str(adopt_out),
                    ],
                )
    else:
        # Exercise existing resolve --adopt-module while explicitly recording top-level adopt as skipped.
        if ctx.last_bundle_dir is not None and ctx.last_digest is not None:
            adopt_out = ctx.next_dir("adopt_module_p4")
            ctx.check_cli(
                checks,
                "p4_adopt: azsqlcd resolve --adopt-module records unmanaged module",
                [
                    "resolve",
                    "--bundle",
                    str(ctx.last_bundle_dir),
                    "--digest",
                    ctx.last_digest,
                    "--env",
                    ENV,
                    "--target",
                    ctx.target,
                    "--confirm-database",
                    ctx.database,
                    "--reason",
                    "live cli e2e adopt module",
                    "--adopt-module",
                    legacy_key,
                    "--out",
                    str(adopt_out),
                ],
            )
        checks.append(
            CheckResult(
                name="p4_adopt: top-level azsqlcd adopt subcommand",
                status=SKIPPED,
                detail="installed CLI does not yet expose top-level 'azsqlcd adopt'",
            )
        )

    return PassResult(
        pass_id="P4_escape_hatch_and_adopt",
        status=_pass_status(checks),
        checks=tuple(checks),
        duration_s=round(time.monotonic() - started, 3),
    )


def pass_p5_optional_security(ctx: RunContext) -> PassResult:
    """P5: opt-in --with-security pass (setup-sql --security + role & grant deployment)."""
    started = time.monotonic()
    checks: list[CheckResult] = []

    if not ctx.with_security:
        checks.append(
            CheckResult(
                name="p5_security: opt-in security pass",
                status=SKIPPED,
                detail="opt-in pass: supply --with-security to run",
            )
        )
        return PassResult(
            "P5_optional_security", SKIPPED, tuple(checks), duration_s=round(time.monotonic() - started, 3)
        )

    if not cli_supports_flag(ctx.cli, "setup-sql", "--security", ctx.repo.root):
        checks.append(
            CheckResult(
                name="p5_security: azsqlcd setup-sql --security",
                status=SKIPPED,
                detail="installed CLI does not yet expose 'azsqlcd setup-sql --security'",
            )
        )
        return PassResult(
            "P5_optional_security", SKIPPED, tuple(checks), duration_s=round(time.monotonic() - started, 3)
        )

    root_args = ["--root", str(ctx.repo.root)]
    ctx.repo.write(
        release.CONFIG_PATH,
        config_toml(
            ctx.server,
            ctx.database,
            env=ENV,
            target=ctx.target,
            lake_url=ctx.repo.lake_url,
            schemas=E2E_SCHEMAS,
            allow_unmodelled_ddl=_supports_unmodelled_ddl(),
            with_security=True,
        ),
    )
    ctx.repo.write(
        f"schema/security/roles/{SECURITY_ROLE}.sql", f"CREATE ROLE {names.quote(SECURITY_ROLE)};\n"
    )
    ctx.repo.write(
        "schema/security/grants/e2e_reader.toml",
        (
            "[[grant]]\n"
            'permission = "SELECT"\n'
            'scope = "schema"\n'
            f'target = "{names.quote(SCHEMA)}"\n'
            f'principal = "{SECURITY_ROLE}"\n'
        ),
    )

    sec_setup = ctx.check_cli(
        checks,
        "p5_security: azsqlcd setup-sql --security",
        ["setup-sql", "--security", "--env", ENV, "--target", ctx.target, *root_args],
        extra_ok=lambda r: (
            bool(r.stdout.strip()),
            "setup-sql --security output empty" if not r.stdout.strip() else "",
        ),
    )
    if sec_setup.exit_code == 0 and sec_setup.stdout.strip():
        try:
            for _ in range(2):
                for batch in lex.split_batches(sec_setup.stdout):
                    ctx.inspector.execute(batch.text)
            checks.append(
                CheckResult(
                    name="p5_security: setup-sql --security applies idempotently",
                    status=PASS,
                )
            )
        except SqlError as error:
            checks.append(
                CheckResult(
                    name="p5_security: setup-sql --security applies idempotently",
                    status=FAIL,
                    detail=safe_sql_error(error, ctx.redactions),
                )
            )
            return PassResult(
                "P5_optional_security", FAIL, tuple(checks), duration_s=round(time.monotonic() - started, 3)
            )

    base_sha = ctx.repo.head_commit
    ok, dist_dir, digest = ctx.gen_verify_build_deploy(
        checks,
        label="p5_security",
        base_sha=base_sha,
        migration_name=None,
        commit_message="p5: declarative security role and schema grant",
    )
    if ok and dist_dir is not None and digest is not None:
        sec_out = ctx.next_dir("p5_security_deploy")
        sec_deploy = ctx.check_cli(
            checks,
            "p5_security: azsqlcd deploy --security",
            [
                "deploy",
                "--security",
                "--bundle",
                str(dist_dir),
                "--digest",
                digest,
                "--env",
                ENV,
                "--target",
                ctx.target,
                "--inline-plan",
                "--out",
                str(sec_out),
            ],
        )
        if sec_deploy.exit_code == 0:
            role_exists = int(
                ctx.scalar(
                    "SELECT COUNT(*) FROM sys.database_principals "
                    f"WHERE [name] = {names.sql_literal(SECURITY_ROLE)} AND [type] = N'R';"
                )
            )
            checks.append(
                CheckResult(
                    name="p5_security: custom role exists in sys.database_principals",
                    status=PASS if role_exists == 1 else FAIL,
                    detail=f"role count={role_exists}",
                )
            )
            sec_user = f"azsqlcd-{PROJECT}-{ENV}-security"
            sec_user_lit = names.sql_literal(sec_user)
            q_schema = names.quote(SCHEMA)
            q_role = names.quote(SECURITY_ROLE)
            q_table = names.qualified(SCHEMA, "Customer")
            impersonate_sql = (
                "BEGIN TRANSACTION;\n"
                "BEGIN TRY\n"
                f"    EXECUTE AS USER = {sec_user_lit};\n"
                "    IF IS_MEMBER(N'db_owner') = 1 OR IS_MEMBER(N'db_ddladmin') = 1\n"
                "        THROW 51001, N'security user unexpectedly holds db_owner or db_ddladmin', 1;\n"
                f"    GRANT SELECT ON SCHEMA::{q_schema} TO {q_role};\n"
                f"    DENY DELETE ON SCHEMA::{q_schema} TO {q_role};\n"
                f"    GRANT VIEW DEFINITION TO {q_role};\n"
                f"    IF OBJECT_ID({names.sql_literal(q_table)}, N'U') IS NOT NULL\n"
                "    BEGIN\n"
                f"        GRANT SELECT ON OBJECT::{q_table} TO {q_role};\n"
                f"        REVOKE SELECT ON OBJECT::{q_table} FROM {q_role};\n"
                "    END\n"
                "    REVERT;\n"
                "    ROLLBACK TRANSACTION;\n"
                "END TRY\n"
                "BEGIN CATCH\n"
                f"    IF USER_NAME() = {sec_user_lit} REVERT;\n"
                "    IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION;\n"
                "    THROW;\n"
                "END CATCH;"
            )
            try:
                ctx.inspector.execute(impersonate_sql)
                checks.append(
                    CheckResult(
                        name="p5_security: security principal impersonation GRANT/DENY/REVOKE check",
                        status=PASS,
                    )
                )
            except SqlError as error:
                checks.append(
                    CheckResult(
                        name="p5_security: security principal impersonation GRANT/DENY/REVOKE check",
                        status=FAIL,
                        detail=safe_sql_error(error, ctx.redactions),
                    )
                )

    return PassResult(
        pass_id="P5_optional_security",
        status=_pass_status(checks),
        checks=tuple(checks),
        duration_s=round(time.monotonic() - started, 3),
    )


type PassFn = Callable[[RunContext], PassResult]

PASS_HANDLERS: dict[str, PassFn] = {
    "P0_preflight": pass_p0_preflight,
    "P1_core_lifecycle": pass_p1_core_lifecycle,
    "P2_partitions_and_external": pass_p2_partitions_and_external,
    "P3_views_props_ct_state": pass_p3_views_props_ct_state,
    "P4_escape_hatch_and_adopt": pass_p4_escape_hatch_and_adopt,
    "P5_optional_security": pass_p5_optional_security,
}


def run_passes(
    ctx: RunContext,
    selected_passes: Sequence[str],
    *,
    pass_registry: Mapping[str, PassFn] | None = None,
    stop_on_failure: bool = False,
) -> list[PassResult]:
    """Execute the selected passes in order, catching unexpected errors so cleanup always runs."""
    handlers = PASS_HANDLERS if pass_registry is None else pass_registry
    for pid in selected_passes:
        if pid not in handlers:
            raise ValueError(f"unknown pass id: {pid!r}")
    results: list[PassResult] = []
    stopped = False
    stop_reason = ""
    for pid in selected_passes:
        if stopped:
            results.append(
                PassResult(
                    pass_id=pid,
                    status=NOT_RUN,
                    checks=(CheckResult(name=pid, status=NOT_RUN, detail=stop_reason),),
                    detail=stop_reason,
                )
            )
            continue
        print(f"-- {pid}: {PASS_TITLES.get(pid, pid)}", flush=True)
        try:
            result = handlers[pid](ctx)
        except _Halt as halt:
            stopped = True
            stop_reason = f"stopped after {pid}: {ctx.scrub(str(halt))}"
            kept_checks = halt.checks or (CheckResult(name=pid, status=FAIL, detail=stop_reason),)
            result = PassResult(
                pass_id=pid,
                status=FAIL,
                checks=kept_checks,
                detail=stop_reason,
            )
        except SqlError as error:
            detail = safe_sql_error(error, ctx.redactions)
            result = PassResult(
                pass_id=pid,
                status=FAIL,
                checks=(CheckResult(name=pid, status=FAIL, detail=detail),),
                detail=detail,
            )
            if stop_on_failure:
                stopped = True
                stop_reason = f"stopped after {pid} failed"
        except Exception as error:
            detail = f"{type(error).__name__}: {ctx.scrub(str(error))}"
            result = PassResult(
                pass_id=pid,
                status=FAIL,
                checks=(CheckResult(name=pid, status=FAIL, detail=detail),),
                detail=detail,
            )
            if stop_on_failure:
                stopped = True
                stop_reason = f"stopped after {pid} failed"
        results.append(result)
        print(f"   {result.status.upper():7} {pid} ({len(result.checks)} check(s))", flush=True)
        if result.status == FAIL and (stop_on_failure or pid == "P0_preflight"):
            stopped = True
            stop_reason = f"stopped after {pid} failed"
    return results


# ------------------------------------------------------------------ top-level run & main
def _print_pass_list() -> None:
    rows = [("pass_id", "default", "description")]
    for pid in PASS_IDS:
        default_flag = "yes" if pid in DEFAULT_PASS_IDS else "opt-in (--with-security)"
        rows.append((pid, default_flag, PASS_TITLES[pid]))
    live.print_table(rows)


def run(
    args: argparse.Namespace,
    *,
    connect: live.Connect | None = None,
    cli_runner: CliRunner | None = None,
) -> int:
    """Validate safety fences, run selected live CLI E2E passes, clean up, and report."""
    if getattr(args, "list_passes", False):
        _print_pass_list()
        return 0

    selected = tuple(
        getattr(args, "selected_passes", select_passes(args.passes, with_security=args.with_security))
    )
    cfg_text: str | None = None
    cfg_path: Path | None = args.config
    if cfg_path is None:
        cfg_text = config_toml(
            args.server,
            args.database,
            env=args.env if args.env in config.ENVIRONMENTS else ENV,
            target=args.target,
            lake_url=args.lake_url,
        )

    validate_disposable_target(
        server=args.server,
        database=args.database,
        confirm_database=args.confirm_database,
        i_understand_this_drops_objects=args.i_understand_this_drops_objects,
        env=args.env,
        target=args.target,
        config_text=cfg_text,
        config_path=cfg_path,
    )

    provider = live.live_credential() if connect is None else live.live_credential({})
    if connect is None:
        connect = partial(db.connect, args.server, args.database, provider, live.APP_NAME)
    cli_fn: CliRunner = run_cli if cli_runner is None else cli_runner

    inspector = connect()
    redactions = build_redaction_map(args.server, args.database)
    pass_results: list[PassResult] = []
    try:
        live.refuse_unless_disposable(inspector, args.database, args.confirm_database)
        logins = catalog.one_row(
            inspector, "/* azsqlcd:live_logins */ SELECT ORIGINAL_LOGIN(), USER_NAME(), SUSER_SNAME();"
        )
        redactions = build_redaction_map(
            args.server,
            args.database,
            [str(name) for name in logins if name],
        )
        inspector.execute(live.SESSION_OPTIONS)
        cleanup_disposable_database(inspector)

        tmp_ctx: contextlib.AbstractContextManager[str]
        if args.keep:
            kept_dir = Path(tempfile.mkdtemp(prefix="azsqlcd-cli-e2e-"))
            tmp_ctx = contextlib.nullcontext(str(kept_dir))
        else:
            tmp_ctx = tempfile.TemporaryDirectory(prefix="azsqlcd-cli-e2e-", ignore_cleanup_errors=True)

        with tmp_ctx as work_str:
            work_path = Path(work_str)
            repo = build_e2e_repo(
                work_path / "repo",
                server=args.server,
                database=args.database,
                target=args.target,
                lake_url=args.lake_url,
                with_seed_objects=True,
            )
            ctx = RunContext(
                repo=repo,
                work_dir=work_path / "artifacts",
                inspector=inspector,
                cli=cli_fn,
                server=args.server,
                database=args.database,
                target=args.target,
                with_security=args.with_security,
                redactions=redactions,
            )
            try:
                pass_results = run_passes(ctx, selected)
            finally:
                if not args.keep:
                    with contextlib.suppress(Exception):
                        cleanup_disposable_database(inspector)
    finally:
        inspector.close()

    summary = summarize_results(
        pass_results,
        redactions=redactions,
        selected_passes=selected,
        with_security=args.with_security,
        kept_objects=args.keep,
    )
    if args.out is not None:
        report_path = write_report(args.out, summary)
        print(f"\nreport: {report_path}")

    table_rows = [("status", "pass", "checks")]
    for p in summary["passes"]:
        table_rows.append((str(p["status"]), str(p["pass_id"]), str(len(p["checks"]))))
    print()
    live.print_table(table_rows)
    pt = summary["pass_totals"]
    print(
        f"\n{pt[PASS]} pass, {pt[FAIL]} fail, {pt[SKIPPED]} skipped, {pt[NOT_RUN]} not_run "
        f"(overall: {summary['overall']})."
    )
    return int(summary["exit_code"])


def main(
    argv: Sequence[str] | None = None,
    *,
    connect: live.Connect | None = None,
    cli_runner: CliRunner | None = None,
) -> int:
    try:
        return run(parse_args(argv), connect=connect, cli_runner=cli_runner)
    except ToolError as error:
        print(f"azsqlcd live cli e2e: {error}", file=sys.stderr)
        return int(error.exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
