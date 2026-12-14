"""azsqlcd.toml: the project, its identities, its environments and their targets.

The file holds no secrets. Every key is known and checked: an unknown key is an error, so a typing
mistake cannot fall back to a default without a message. Error messages name the key path and
never print a value. A required key that is missing is named with its table and one example line.

Keys with a default: project.module_chunk (100: what the template has; it sizes only the
transactions of a first converge), project.server_suffixes, project.data_batches,
project.park_failed, project.schema_owner_policy, env.<name>.gated and env.<name>.auth. A setting
that decides what a deploy may do (table_model, min_token_minutes, drift, the lock limits, the
identities) has no default.

[scope] is optional. Without it every schema is managed, as before the table existed.
[products.<name>] is optional. Without it no object belongs to a product and nothing is held.
"""

from __future__ import annotations

import functools
import re
import tomllib
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from typing import Any

from azsqlcd import names
from azsqlcd.errors import ToolError, refused
from azsqlcd.model import fold

# Promotion order, then the environment of the live tests.
ENVIRONMENTS = ("dev", "sandbox", "test", "preprod", "prod", "disposable")
PROMOTION_ORDER = ENVIRONMENTS[:5]
_GATED_BY_DEFAULT = frozenset({"test", "preprod", "prod"})

_GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_TARGET_ID = re.compile(r"[A-Za-z0-9_-]+")
_SERVER = re.compile(r"[A-Za-z0-9.-]+")
_SECRET_KEY = re.compile(r"password|secret|key", re.IGNORECASE)
# The DNS suffixes of Azure SQL Database: the public cloud, US Government, China, and the retired
# German cloud. The access token of the plan and deploy identity is presented to the server of a
# target, so a server outside these names is refused unless [project] server_suffixes lists its suffix.
DEFAULT_SERVER_SUFFIXES = (
    ".database.windows.net",
    ".database.usgovcloudapi.net",
    ".database.chinacloudapi.cn",
    ".database.cloudapi.de",
)
_SUFFIX = re.compile(r"\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_INT32_MAX = 2**31 - 1
# Modules per transaction on a first converge (plan.pending_work). The value of the template.
DEFAULT_MODULE_CHUNK = 100
# How the jobs of a workflow get the token of the plan and of the deploy identity of an environment.
AUTH_OIDC, AUTH_MANAGED_IDENTITY = "oidc", "managed-identity"
# Who owns schemas created for the project (N3-F2): deploy_user allows CREATE SCHEMA in migrations;
# dba_precreated forbids CREATE SCHEMA in migrations so DBAs pre-create schemas AUTHORIZATION [dbo].
SCHEMA_OWNER_DEPLOY_USER, SCHEMA_OWNER_DBA_PRECREATED = "deploy_user", "dba_precreated"
SCHEMA_OWNER_POLICIES = (SCHEMA_OWNER_DEPLOY_USER, SCHEMA_OWNER_DBA_PRECREATED)

# [security] mode: separate_identity uses a dedicated security identity (least privilege);
# shared_deploy_identity applies security DDL with the deploy identity.
SECURITY_MODE_SEPARATE, SECURITY_MODE_SHARED = "separate_identity", "shared_deploy_identity"
SECURITY_MODES = (SECURITY_MODE_SEPARATE, SECURITY_MODE_SHARED)

_EXAMPLE_TARGETS = (
    'targets = [{ id = "example-dev", server = "sql-example-dev.database.windows.net", '
    'database = "example" }]'
)
# One line of the template for each required key: what the message of a missing key shows.
_EXAMPLES = {
    "project": "[project]",
    "identities": "[identities]",
    "env": "[env.dev]",
    "name": 'name = "example"',
    "tenant_id": 'tenant_id = "00000000-0000-0000-0000-000000000000"',
    "table_model": "table_model = false",
    "min_token_minutes": "min_token_minutes = 20",
    "plan_identity": 'plan_identity = "nonprod_plan"',
    "deploy_identity": 'deploy_identity = "nonprod_deploy"',
    "drift": 'drift = "report"',
    "lock_timeout_ms": "lock_timeout_ms = 30000",
    "applock_wait_s": "applock_wait_s = 600",
    "job_timeout_minutes": "job_timeout_minutes = 120",
    "targets": _EXAMPLE_TARGETS,
    "id": _EXAMPLE_TARGETS,
    "server": _EXAMPLE_TARGETS,
    "database": _EXAMPLE_TARGETS,
    "schemas": 'schemas = ["sales"]',
    "objects": 'objects = ["sales.Balance*"]',
}
# [scope] schemas = ["*"]: every schema that [scope] exclude does not name
EVERY_SCHEMA = "*"
TOOL_SCHEMA = "azsqlcd"  # state.SCHEMA; config.py cannot import state, which imports it


@functools.cache
def _pattern(text: str) -> re.Pattern[str]:
    """A pattern of exclude_objects as a regular expression: * and ? are wildcards, all else is a letter."""
    return re.compile("".join({"*": ".*", "?": "."}.get(c, re.escape(c)) for c in fold(text)), re.DOTALL)


def _matches(pattern: str, schema: str, name: str) -> bool:
    """A pattern 'schema.name' is split at its first dot, and each part matches its own name."""
    owner, _, rest = pattern.partition(".")
    return bool(_pattern(owner).fullmatch(fold(schema)) and _pattern(rest).fullmatch(fold(name)))


@dataclass(frozen=True)
class Scope:
    """[scope] of azsqlcd.toml: the schemas that the tool manages, so a database is onboarded one
    schema at a time.

    schemas: the managed schemas, as written; (EVERY_SCHEMA,) is every schema that exclude does not
    name. exclude: schemas that were reviewed and are not managed. exclude_objects: patterns
    'schema.name' of objects in a managed schema that are not managed; * and ? are wildcards. Names
    are compared without letter case (model.fold), as the catalog compares them. A schema in neither
    list is not managed either: plan and drift report it (SCHEMA_UNSCOPED).
    """

    schemas: tuple[str, ...]
    exclude: tuple[str, ...] = ()
    exclude_objects: tuple[str, ...] = ()
    # [env.<name>] not_managed of the environment of the command (for_env): patterns as
    # exclude_objects, for that environment only. env names it in the reason.
    not_managed: tuple[str, ...] = ()
    env: str | None = None

    @property
    def every_schema(self) -> bool:
        return self.schemas == (EVERY_SCHEMA,)

    def has_schema(self, schema: str) -> bool:
        """The schema is managed: listed (or every schema) and not excluded."""
        if fold(schema) in {fold(name) for name in self.exclude}:
            return False
        return self.every_schema or fold(schema) in {fold(name) for name in self.schemas}

    def listed(self, schema: str) -> bool:
        """The schema is in schemas or in exclude: somebody decided about it."""
        return self.every_schema or fold(schema) in {fold(name) for name in (*self.schemas, *self.exclude)}

    def pattern_of(self, schema: str, name: str) -> str | None:
        """The first pattern of exclude_objects, then of not_managed, that 'schema.name' matches;
        None when none does. A pattern is split at its first dot, and each part matches its own
        name."""
        return next(
            (p for p in (*self.exclude_objects, *self.not_managed) if _matches(p, schema, name)), None
        )

    def not_managed_of(self, schema: str, name: str) -> str | None:
        """The first pattern of not_managed that 'schema.name' matches; None when none does."""
        return next((p for p in self.not_managed if _matches(p, schema, name)), None)

    def only(self, schema: str) -> Scope:
        """This scope cut to one schema: the read of `export --schema` and `baseline --schema`."""
        return Scope((schema,), (), self.exclude_objects, self.not_managed, self.env)


@dataclass(frozen=True)
class Product:
    """[products.<name>] of azsqlcd.toml: the objects of one product (products.py).

    objects: patterns 'schema.name', as exclude_objects of [scope]. owners: GitHub owners for
    CODEOWNERS. promote_to: the last environment, in the order of PROMOTION_ORDER, that the changes of
    the product reach; None: every environment.
    """

    name: str
    objects: tuple[str, ...]
    owners: tuple[str, ...] = ()
    promote_to: str | None = None

    def matches(self, schema: str, name: str) -> bool:
        return any(_matches(p, schema, name) for p in self.objects)


def out_of_scope(scope: Scope | None, key: str) -> str | None:
    """Why the object of a key is not managed under the scope; None when it is. With no [scope]
    every object is in scope. Database-scoped objects (partition functions/schemes, external data
    sources/file formats) have no schema and remain in scope. The key of a schema is in scope when
    the schema is managed."""
    if scope is None:
        return None
    kind, schema, name = names.parse_object_key(key)
    if kind in names.DATABASE_SCOPED_KINDS:
        return None
    owner = name if schema is None else schema
    if fold(owner) in {fold(item) for item in scope.exclude}:
        return f"the schema {names.quote(owner)} is in [scope] exclude"
    if not scope.has_schema(owner):
        return f"the schema {names.quote(owner)} is not in [scope] schemas"
    pattern = None if schema is None else scope.pattern_of(schema, name)
    if pattern is not None and pattern not in scope.exclude_objects:
        return f"it matches '{pattern}' of [env.{scope.env}] not_managed"
    if pattern is not None:
        return f"it matches '{pattern}' of [scope] exclude_objects"
    return None


def in_scope(scope: Scope | None, key: str) -> bool:
    return out_of_scope(scope, key) is None


@dataclass(frozen=True)
class Project:
    name: str  # azsqlcd.meta.project
    tenant_id: str
    table_model: bool
    module_chunk: int
    min_token_minutes: int
    server_suffixes: tuple[str, ...] = DEFAULT_SERVER_SUFFIXES  # every target server ends with one
    # false: a '-- azsqlcd:data' batch in a migration is refused (lint DATA000). This version manages
    # structural changes; data batches are an option that the project switches on.
    data_batches: bool = False
    # true: a migration whose batch fails in an environment is parked there (set_aside.py): later
    # releases deploy past it. false: the A7 rule refuses them until the migration is withdrawn.
    park_failed: bool = False
    # deploy_user: a migration may run CREATE SCHEMA (owned by the deploy principal).
    # dba_precreated: CREATE SCHEMA in a migration is refused by lint and plan
    # (SCHEMA_CREATE_FORBIDDEN); an administrator pre-creates schemas with AUTHORIZATION [dbo].
    schema_owner_policy: str = SCHEMA_OWNER_DEPLOY_USER
    # false: a '-- azsqlcd:ddl' escape-hatch batch is refused by lint (DDL000) and plan
    # (DDL_BATCH_FORBIDDEN). true: allowed with an explicit allow UNMODELLED_DDL directive.
    allow_unmodelled_ddl: bool = False


@dataclass(frozen=True)
class Target:
    id: str
    server: str
    database: str
    wave: int = 1


@dataclass(frozen=True)
class Environment:
    name: str
    plan_identity: str  # a name in Config.identities
    deploy_identity: str  # a name in Config.identities
    drift: str  # report | block
    lock_timeout_ms: int
    applock_wait_s: int
    job_timeout_minutes: int
    gated: bool
    targets: tuple[Target, ...]
    # oidc: a workflow job signs the Azure CLI in with OIDC (azure/login). managed-identity: the tool
    # asks the managed identity of the runner for the token. For the workflows only: a command on a
    # workstation signs in as the variable AZSQLCD_AUTH says.
    auth: str = AUTH_OIDC
    # patterns schema.name of objects that this environment does not manage (for_env)
    not_managed: tuple[str, ...] = ()
    # non-secret per-environment placeholder values ([env.<name>.vars]) for external data sources
    # and environment-specific security principals, referenced as ${AZSQLCD_VAR_<NAME>}.
    vars: tuple[tuple[str, str], ...] = ()
    # optional per-environment identity name in [identities] for security deploys
    security_identity: str | None = None
    # true: deploy refuses to run unless --approved-by names at least one approver (APPROVAL_REQUIRED)
    require_approval: bool = False
    # true: deploy also refuses when the only approver is the triggering actor (SELF_APPROVAL_REFUSED)
    prevent_self_review: bool = False

    @property
    def vars_map(self) -> dict[str, str]:
        return dict(self.vars)


@dataclass(frozen=True)
class SecurityConfig:
    """Opt-in [security] table of azsqlcd.toml."""

    enabled: bool = False
    mode: str = SECURITY_MODE_SEPARATE
    security_identity: str | None = None


@dataclass(frozen=True)
class Config:
    project: Project
    identities: dict[str, str]  # identity name -> client id
    env: dict[str, Environment]
    unmanaged_objects: tuple[str, ...]  # object keys
    unmanaged_dependants: tuple[str, ...]  # [ack] unmanaged_dependants, text as written
    scope: Scope | None = None  # None: no [scope] table, every schema is managed
    products: tuple[Product, ...] = ()  # in name order; () without [products]
    security: SecurityConfig = SecurityConfig()


def _fail(path: str, problem: str) -> ToolError:
    return refused("CONFIG_INVALID", f"azsqlcd.toml: {path}: {problem}", key=path)


def _dict(value: object, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _fail(path, "must be a table")
    return value


def _table(
    value: object, path: str, required: Collection[str], optional: Collection[str] = ()
) -> dict[str, Any]:
    """A table that holds every required key and no key outside required and optional."""
    table = _dict(value, path)
    prefix = f"{path}." if path else ""
    for key in table:
        if key not in required and key not in optional:
            raise _fail(prefix + key, "unknown key")
    for key in required:
        if key not in table:
            raise _fail(prefix + key, _missing(path, key))
    return table


def _missing(path: str, key: str) -> str:
    """What to add for a required key that a table does not hold: the key, its table, one example."""
    example = _EXAMPLES[key]
    if not path:
        return f"is missing. The file needs the table [{key}], for example the line: {example}"
    where = f"the target {path}" if path.endswith("]") else f"the table [{path}]"
    return f"is missing. Add the key {key} to {where}, for example: {example}"


def _str(table: dict[str, Any], key: str, path: str) -> str:
    value = table[key]
    if not isinstance(value, str) or not value:
        raise _fail(f"{path}.{key}", "must be a string that is not empty")
    return value


def _printable(table: dict[str, Any], key: str, path: str) -> str:
    """A name that goes into batch text, the setup script and the connection string.

    A line break could start a batch of its own in a client tool that splits a script at GO lines,
    and no name of a project or a database needs a control character.
    """
    value = _str(table, key, path)
    if not value.isprintable():
        raise _fail(f"{path}.{key}", "must not hold a line break or a control character")
    return value


def _bool(table: dict[str, Any], key: str, path: str) -> bool:
    value = table[key]
    if not isinstance(value, bool):
        raise _fail(f"{path}.{key}", "must be true or false")
    return value


def _int(table: dict[str, Any], key: str, path: str, low: int, high: int | None = None) -> int:
    value = table[key]
    # bool is a subclass of int; TOML keeps them apart and so does this check
    if type(value) is not int or value < low or (high is not None and value > high):
        limit = f"{low} or higher" if high is None else f"from {low} to {high}"
        raise _fail(f"{path}.{key}", f"must be a whole number, {limit}")
    return value


def _guid(table: dict[str, Any], key: str, path: str) -> str:
    value = _str(table, key, path)
    if not _GUID.fullmatch(value):
        raise _fail(f"{path}.{key}", "must be a GUID")
    return value


def _strings(table: dict[str, Any], key: str, path: str) -> tuple[str, ...]:
    value = table.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise _fail(f"{path}.{key}", "must be a list of strings that are not empty")
    return tuple(value)


def _reject_secret_keys(value: object, path: str) -> None:
    if isinstance(value, dict):
        for key, inner in value.items():
            here = f"{path}.{key}" if path else key
            if _SECRET_KEY.search(key):
                raise _fail(
                    here,
                    "a key name with 'password', 'secret' or 'key' is refused; the file holds no secrets",
                )
            _reject_secret_keys(inner, here)
    elif isinstance(value, list):
        for i, inner in enumerate(value):
            _reject_secret_keys(inner, f"{path}[{i}]")


_ENV_VAR_NAME = re.compile(r"[A-Z][A-Z0-9_]*")
_ENV_VAR_REF = re.compile(r"\$\{AZSQLCD_VAR_([A-Z][A-Z0-9_]*)\}")
_NONPROD_TOKEN = re.compile(r"(?:^|[^a-z0-9])(dev|test|sandbox|uat)(?:$|[^a-z0-9])", re.IGNORECASE)


def find_env_var_refs(text: str) -> list[str]:
    """Unique ${AZSQLCD_VAR_<NAME>} placeholder names referenced in text, in first-seen order."""
    return list(dict.fromkeys(_ENV_VAR_REF.findall(text)))


def resolve_env_vars(
    text: str, env_vars: Mapping[str, str] | tuple[tuple[str, str], ...], env_name: str, *, where: str = ""
) -> str:
    """Substitute ${AZSQLCD_VAR_<NAME>} placeholders using env_vars; refuse if any is undefined."""
    mapping = dict(env_vars) if not isinstance(env_vars, dict) else env_vars
    missing = [name for name in find_env_var_refs(text) if name not in mapping]
    if missing:
        prefix = f"{where}: " if where else ""
        raise refused(
            "ENV_VAR_MISSING",
            f"{prefix}[env.{env_name}.vars] does not define {', '.join(missing)}",
            environment=env_name,
            missing=missing,
        )
    return _ENV_VAR_REF.sub(lambda m: mapping[m.group(1)], text)


def prod_env_var_warnings(env_vars: dict[str, str] | tuple[tuple[str, str], ...]) -> list[tuple[str, str]]:
    """(var_name, token) pairs where a prod env var value looks like a lower-environment name."""
    mapping = dict(env_vars) if not isinstance(env_vars, dict) else env_vars
    found: list[tuple[str, str]] = []
    for name, value in sorted(mapping.items()):
        match = _NONPROD_TOKEN.search(value)
        if match:
            found.append((name, match.group(1).lower()))
    return found


def _env_vars(raw: object, path: str) -> tuple[tuple[str, str], ...]:
    if raw is None:
        return ()
    table = _dict(raw, path)
    out: list[tuple[str, str]] = []
    for key, value in sorted(table.items()):
        kpath = f"{path}.{key}"
        if not _ENV_VAR_NAME.fullmatch(key):
            raise _fail(kpath, "variable names must match [A-Z][A-Z0-9_]*")
        if not isinstance(value, str) or not value or not value.isprintable():
            raise _fail(kpath, "must be a non-empty printable string")
        out.append((key, value))
    return tuple(out)


def _environment(
    name: str, raw: object, identities: dict[str, str], seen_ids: set[str], suffixes: tuple[str, ...]
) -> Environment:
    path = f"env.{name}"
    required = (
        "plan_identity",
        "deploy_identity",
        "drift",
        "lock_timeout_ms",
        "applock_wait_s",
        "job_timeout_minutes",
        "targets",
    )
    table = _table(
        raw,
        path,
        required,
        (
            "gated",
            "auth",
            "not_managed",
            "vars",
            "security_identity",
            "require_approval",
            "prevent_self_review",
        ),
    )
    for key in ("plan_identity", "deploy_identity"):
        if _str(table, key, path) not in identities:
            raise _fail(f"{path}.{key}", "names an identity that is not in [identities]")
    security_identity: str | None = None
    if "security_identity" in table:
        security_identity = _str(table, "security_identity", path)
        if security_identity not in identities:
            raise _fail(f"{path}.security_identity", "names an identity that is not in [identities]")
    if _str(table, "drift", path) not in ("report", "block"):
        raise _fail(f"{path}.drift", "must be 'report' or 'block'")
    auth = table.get("auth", AUTH_OIDC)
    if auth not in (AUTH_OIDC, AUTH_MANAGED_IDENTITY):
        raise _fail(f"{path}.auth", f"must be '{AUTH_OIDC}' or '{AUTH_MANAGED_IDENTITY}'")
    raw_targets = table["targets"]
    if not isinstance(raw_targets, list) or not raw_targets:
        raise _fail(f"{path}.targets", "must be a list with at least one target")
    targets: list[Target] = []
    for i, item in enumerate(raw_targets):
        tpath = f"{path}.targets[{i}]"
        t = _table(item, tpath, ("id", "server", "database"), ("wave",))
        wave = _int(t, "wave", tpath, 1) if "wave" in t else 1
        target = Target(
            _str(t, "id", tpath),
            _str(t, "server", tpath),
            _printable(t, "database", tpath),
            wave=wave,
        )
        if not _TARGET_ID.fullmatch(target.id):
            raise _fail(f"{tpath}.id", "may hold only letters, digits, '_' and '-'")
        if target.id in seen_ids:
            raise _fail(f"{tpath}.id", f"target id {target.id!r} is used more than once in the file")
        if not _SERVER.fullmatch(target.server):
            raise _fail(f"{tpath}.server", "may hold only letters, digits, '.' and '-'")
        host = target.server.lower()
        if not any(host.endswith(suffix) and len(host) > len(suffix) for suffix in suffixes):
            raise _fail(
                f"{tpath}.server",
                "must end with one of project.server_suffixes (default: the Azure SQL Database names, "
                f"for example {DEFAULT_SERVER_SUFFIXES[0]}); the access token is sent to this server",
            )
        seen_ids.add(target.id)
        targets.append(target)
    gated = _bool(table, "gated", path) if "gated" in table else name in _GATED_BY_DEFAULT
    require_approval = _bool(table, "require_approval", path) if "require_approval" in table else False
    prevent_self_review = (
        _bool(table, "prevent_self_review", path) if "prevent_self_review" in table else False
    )
    if require_approval and not gated:
        raise _fail(f"{path}.require_approval", "require_approval = true requires gated = true")
    if prevent_self_review and not require_approval:
        raise _fail(
            f"{path}.prevent_self_review",
            "prevent_self_review = true requires require_approval = true",
        )
    return Environment(
        name=name,
        plan_identity=table["plan_identity"],
        deploy_identity=table["deploy_identity"],
        drift=table["drift"],
        # the three limits are formatted into batch text as integers, so they are bounded here
        lock_timeout_ms=_int(table, "lock_timeout_ms", path, 0, _INT32_MAX),
        applock_wait_s=_int(table, "applock_wait_s", path, 0, _INT32_MAX // 1000),
        job_timeout_minutes=_int(table, "job_timeout_minutes", path, 1),
        gated=gated,
        targets=tuple(targets),
        auth=auth,
        not_managed=_patterns(table, "not_managed", path),
        vars=_env_vars(table.get("vars"), f"{path}.vars"),
        security_identity=security_identity,
        require_approval=require_approval,
        prevent_self_review=prevent_self_review,
    )


def load_config(text: str) -> Config:
    """Parse and check the text of azsqlcd.toml. Raises ToolError REFUSED CONFIG_INVALID."""
    try:
        # one leading BOM is no content (Windows PowerShell 5.1 and Notepad write it); tomllib refuses it
        doc = tomllib.loads(text.removeprefix("\ufeff"))
    except tomllib.TOMLDecodeError as e:
        raise refused("CONFIG_INVALID", f"azsqlcd.toml is not valid TOML: {e}") from None
    _reject_secret_keys(doc, "")
    _table(doc, "", ("project", "identities", "env"), ("unmanaged", "ack", "scope", "products", "security"))

    p = _table(
        doc["project"],
        "project",
        ("name", "tenant_id", "table_model", "min_token_minutes"),
        (
            "module_chunk",
            "server_suffixes",
            "data_batches",
            "park_failed",
            "schema_owner_policy",
            "allow_unmodelled_ddl",
        ),
    )
    suffixes = DEFAULT_SERVER_SUFFIXES
    if "server_suffixes" in p:
        suffixes = tuple(item.lower() for item in _strings(p, "server_suffixes", "project"))
        if not suffixes or not all(_SUFFIX.fullmatch(item) for item in suffixes):
            raise _fail(
                "project.server_suffixes",
                "must be a list of DNS suffixes that start with '.' and hold at least two labels, "
                f"for example {DEFAULT_SERVER_SUFFIXES[0]}",
            )
    schema_owner_policy = (
        _str(p, "schema_owner_policy", "project") if "schema_owner_policy" in p else SCHEMA_OWNER_DEPLOY_USER
    )
    if schema_owner_policy not in SCHEMA_OWNER_POLICIES:
        raise _fail(
            "project.schema_owner_policy",
            f"must be '{SCHEMA_OWNER_DEPLOY_USER}' or '{SCHEMA_OWNER_DBA_PRECREATED}'",
        )
    project = Project(
        name=_printable(p, "name", "project"),
        tenant_id=_guid(p, "tenant_id", "project"),
        table_model=_bool(p, "table_model", "project"),
        module_chunk=_int(p, "module_chunk", "project", 1) if "module_chunk" in p else DEFAULT_MODULE_CHUNK,
        min_token_minutes=_int(p, "min_token_minutes", "project", 0),
        server_suffixes=suffixes,
        data_batches=_bool(p, "data_batches", "project") if "data_batches" in p else False,
        park_failed=_bool(p, "park_failed", "project") if "park_failed" in p else False,
        schema_owner_policy=schema_owner_policy,
        allow_unmodelled_ddl=_bool(p, "allow_unmodelled_ddl", "project")
        if "allow_unmodelled_ddl" in p
        else False,
    )
    if len(project.name) > 128:  # azsqlcd.meta.project is nvarchar(128)
        raise _fail("project.name", "must be at most 128 characters")

    raw_identities = _dict(doc["identities"], "identities")
    identities = {name: _guid(raw_identities, name, "identities") for name in raw_identities}

    env: dict[str, Environment] = {}
    seen_ids: set[str] = set()
    for name, raw in _dict(doc["env"], "env").items():
        if name not in ENVIRONMENTS:
            raise _fail(f"env.{name}", f"an environment name is one of: {', '.join(ENVIRONMENTS)}")
        env[name] = _environment(name, raw, identities, seen_ids, suffixes)

    unmanaged = _strings(
        _table(doc.get("unmanaged", {}), "unmanaged", (), ("objects",)), "objects", "unmanaged"
    )
    for i, key in enumerate(unmanaged):
        try:
            names.parse_object_key(key)
        except ValueError:
            raise _fail(
                f"unmanaged.objects[{i}]", "must be an object key, for example TABLE:[audit].[Log]"
            ) from None
        if key in unmanaged[:i]:
            raise _fail(f"unmanaged.objects[{i}]", "is listed more than once")
    ack = _table(doc.get("ack", {}), "ack", (), ("unmanaged_dependants",))
    scope = _scope(doc["scope"]) if "scope" in doc else None
    sec_cfg = SecurityConfig()
    if "security" in doc:
        s = _table(doc["security"], "security", (), ("enabled", "mode", "security_identity"))
        s_enabled = _bool(s, "enabled", "security") if "enabled" in s else False
        s_mode = _str(s, "mode", "security") if "mode" in s else SECURITY_MODE_SEPARATE
        if s_mode not in SECURITY_MODES:
            raise _fail(
                "security.mode",
                f"must be '{SECURITY_MODE_SEPARATE}' or '{SECURITY_MODE_SHARED}'",
            )
        s_identity: str | None = None
        if "security_identity" in s:
            s_identity = _str(s, "security_identity", "security")
            if s_identity not in identities:
                raise _fail("security.security_identity", "names an identity that is not in [identities]")
        if s_enabled and s_mode == SECURITY_MODE_SEPARATE:
            for env_name, environment in env.items():
                if environment.security_identity is None and s_identity is None:
                    raise _fail(
                        f"env.{env_name}.security_identity",
                        "is required when [security] enabled = true and mode = 'separate_identity' "
                        "(or set security_identity under [security])",
                    )
        sec_cfg = SecurityConfig(enabled=s_enabled, mode=s_mode, security_identity=s_identity)
    for name, environment in env.items():
        if scope is not None:
            _check_pattern_schemas(scope, environment.not_managed, f"env.{name}.not_managed")
    return Config(
        project=project,
        identities=identities,
        env=env,
        unmanaged_objects=unmanaged,
        unmanaged_dependants=_strings(ack, "unmanaged_dependants", "ack"),
        scope=scope,
        products=_products(doc["products"], scope) if "products" in doc else (),
        security=sec_cfg,
    )


def _name_problem(text: str) -> str | None:
    """Why a schema name, or a part of a pattern, would not be read as the engine reads the name."""
    if not text:
        return "has an empty name part: a pattern is schema.name, both parts written"
    if not text.isprintable():
        return "holds a control character"
    if text != text.strip():
        # the engine compares names with the trailing spaces taken away: no catalog name has them
        return "starts or ends with a space"
    if "[" in text or "]" in text:
        return "holds a bracket: write the name as the catalog holds it, without [ ]"
    return None


def _scope(raw: object) -> Scope:
    """[scope]. Every name is compared without letter case: a duplicate, a schema in both lists or
    the schema of the tool is refused in any spelling. A name is written as the catalog holds it:
    no brackets, no space at either end, no control character. A pattern is schema.name with both
    parts written, and its schema part can match a managed schema."""
    table = _table(raw, "scope", ("schemas",), ("exclude", "exclude_objects"))
    lists = {key: _strings(table, key, "scope") for key in ("schemas", "exclude", "exclude_objects")}
    if not lists["schemas"]:
        raise _fail("scope.schemas", f'must name at least one schema, or be ["{EVERY_SCHEMA}"]')
    for key, values in lists.items():
        if key == "exclude_objects":
            _check_patterns(values, "scope.exclude_objects")
            continue
        seen: set[str] = set()
        for i, value in enumerate(values):
            path = f"scope.{key}[{i}]"
            if key == "exclude_objects":
                _check_pattern(value, path, "a whole schema that is not managed goes in scope.exclude")
            elif fold(value) == fold(TOOL_SCHEMA):
                raise _fail(path, f"names the schema of the tool ({TOOL_SCHEMA}), which is never managed")
            elif value == EVERY_SCHEMA and (key != "schemas" or len(values) > 1):
                raise _fail(path, f"'{EVERY_SCHEMA}' is every schema: it stands alone, in scope.schemas")
            elif (problem := _name_problem(value)) is not None:
                raise _fail(path, problem)
            if fold(value) in seen:
                raise _fail(path, "is listed more than once")
            seen.add(fold(value))
    managed = {fold(name) for name in lists["schemas"]}
    for i, name in enumerate(lists["exclude"]):
        if fold(name) in managed:
            raise _fail(f"scope.exclude[{i}]", "is also in scope.schemas; a schema is in one list")
    found = Scope(lists["schemas"], lists["exclude"], lists["exclude_objects"])
    for i, value in enumerate(found.exclude_objects):
        _check_pattern_schema(value, f"scope.exclude_objects[{i}]", found)
    return found


def _check_patterns(values: tuple[str, ...], path: str) -> None:
    """The patterns schema.name of [env.<name>] not_managed: checked as those of [scope] exclude_objects."""
    seen: set[str] = set()
    for i, value in enumerate(values):
        here = f"{path}[{i}]"
        _check_pattern(value, here, "a whole schema that is not managed goes in scope.exclude")
        if fold(value) in seen:
            raise _fail(here, "is listed more than once")
        seen.add(fold(value))


def _check_pattern_schemas(scope: Scope, values: tuple[str, ...], path: str) -> None:
    for i, value in enumerate(values):
        _check_pattern_schema(value, f"{path}[{i}]", scope)


def _patterns(table: dict[str, Any], key: str, path: str) -> tuple[str, ...]:
    values = _strings(table, key, path)
    _check_patterns(values, f"{path}.{key}")
    return values


def for_env(config: Config, env: str) -> Config:
    """The config as the commands of one environment see it: [env.<env>] not_managed joins the
    patterns of [scope], so its objects are outside the scope there. With no not_managed, the
    config itself: every function behaves as without the key. Without [scope], every schema."""
    environment = config.env.get(env)
    if environment is None or not environment.not_managed:
        return config
    base = config.scope or Scope((EVERY_SCHEMA,))
    return replace(config, scope=replace(base, not_managed=environment.not_managed, env=env))


def _check_pattern(value: str, path: str, whole_schema: str) -> None:
    """A pattern schema.name of [scope] exclude_objects or of [products.<name>] objects."""
    if fold(value.split(".", 1)[0]) == fold(TOOL_SCHEMA):
        raise _fail(path, f"names the schema of the tool ({TOOL_SCHEMA}), which is never managed")
    if value == EVERY_SCHEMA:
        raise _fail(path, f"must be a pattern schema.name; {whole_schema}")
    if "." not in value:
        raise _fail(path, "must be a pattern schema.name, for example dbo.temp_*")
    for part in value.split(".", 1):
        problem = _name_problem(part)
        if problem is not None:
            raise _fail(path, problem)


def _check_pattern_schema(value: str, path: str, scope: Scope) -> None:
    schema = value.split(".", 1)[0]
    if not any(c in schema for c in "*?") and not scope.has_schema(schema):
        raise _fail(
            path, "its schema part names a schema that scope does not manage, so the pattern can never match"
        )


_PRODUCT_NAME = re.compile(r"[a-z0-9_-]+")
# a GitHub user (@name) or team (@org/team), as CODEOWNERS takes them
_OWNER = re.compile(r"@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:/[A-Za-z0-9._-]+)?")


def _products(raw: object, scope: Scope | None) -> tuple[Product, ...]:
    """[products.<name>], in name order. A pattern of objects is checked as one of [scope]
    exclude_objects, and under a [scope] its schema part must be a managed schema. An object of two
    products is a finding of lint (PRODUCT_OVERLAP): only the files show it."""
    found: list[Product] = []
    for name, value in sorted(_dict(raw, "products").items()):
        path = f"products.{name}"
        if not _PRODUCT_NAME.fullmatch(name):
            raise _fail(path, "a product name holds lower case letters, digits, '-' and '_' only")
        table = _table(value, path, ("objects",), ("owners", "promote_to"))
        objects = _strings(table, "objects", path)
        if not objects:
            raise _fail(f"{path}.objects", "must name at least one pattern schema.name")
        seen: set[str] = set()
        for i, pattern in enumerate(objects):
            _check_pattern(pattern, f"{path}.objects[{i}]", "a product names its objects")
            if scope is not None:
                _check_pattern_schema(pattern, f"{path}.objects[{i}]", scope)
            if fold(pattern) in seen:
                raise _fail(f"{path}.objects[{i}]", "is listed more than once")
            seen.add(fold(pattern))
        owners = _strings(table, "owners", path)
        if "owners" in table and not owners:
            raise _fail(f"{path}.owners", "must name at least one owner, or be left out")
        for i, owner in enumerate(owners):
            if not _OWNER.fullmatch(owner):
                raise _fail(f"{path}.owners[{i}]", "must be a GitHub owner: @user or @org/team")
        promote_to = _str(table, "promote_to", path) if "promote_to" in table else None
        if promote_to is not None and promote_to not in PROMOTION_ORDER:
            raise _fail(
                f"{path}.promote_to", f"an environment of the promotion order: {', '.join(PROMOTION_ORDER)}"
            )
        found.append(Product(name, objects, owners, promote_to))
    return tuple(found)


def resolve_target(config: Config, env: str, target_id: str) -> tuple[Environment, Target]:
    """The environment and the target that a command names with --env and --target.

    Raises ToolError REFUSED: ENV_NOT_CONFIGURED (azsqlcd.toml has no [env.<env>]),
    TARGET_NOT_CONFIGURED (that environment has no target with the id).
    """
    environment = config.env.get(env)
    if environment is None:
        raise refused("ENV_NOT_CONFIGURED", f"azsqlcd.toml has no [env.{env}]", environment=env)
    target = next((t for t in environment.targets if t.id == target_id), None)
    if target is None:
        raise refused(
            "TARGET_NOT_CONFIGURED",
            f"azsqlcd.toml: [env.{env}] has no target with the id {target_id!r}",
            environment=env,
            target=target_id,
        )
    return environment, target


def security_client_id(config: Config, env: str) -> str | None:
    """Resolved client id for security deploys in env; None when [security] enabled is false."""
    if not config.security.enabled:
        return None
    environment = config.env.get(env)
    if environment is None:
        raise refused("ENV_NOT_CONFIGURED", f"azsqlcd.toml has no [env.{env}]", environment=env)
    name = environment.security_identity or config.security.security_identity
    if name is None:
        if config.security.mode == SECURITY_MODE_SHARED:
            name = environment.deploy_identity
        else:
            return None
    return config.identities[name]


def targets_matrix(config: Config, env: str, *, wave: int | None = None) -> list[dict[str, str | bool | int]]:
    """One row per target of the environment, for the workflow matrix. Client ids are resolved.
    auth: how the jobs of the row sign in (oidc or managed-identity), with the same identities.
    wave: optional positive integer selecting one canary/rollout batch of targets."""
    environment = config.env.get(env)
    if environment is None:
        raise refused("ENV_NOT_CONFIGURED", f"azsqlcd.toml has no [env.{env}]", environment=env)
    selected = (
        tuple(t for t in environment.targets if t.wave == wave) if wave is not None else environment.targets
    )
    if wave is not None and not selected:
        raise refused(
            "TARGET_NOT_CONFIGURED",
            f"azsqlcd.toml: [env.{env}] has no target in rollout wave {wave}",
            environment=env,
            wave=wave,
        )
    sec_extra: dict[str, str | bool | int] = {}
    if config.security.enabled:
        sec_cid = security_client_id(config, env)
        sec_extra = {
            "security_enabled": True,
            "security_mode": config.security.mode,
            **({"security_client_id": sec_cid} if sec_cid is not None else {}),
        }
    approval_extra: dict[str, str | bool | int] = {}
    if environment.require_approval:
        approval_extra = {
            "require_approval": True,
            "prevent_self_review": environment.prevent_self_review,
        }
    return [
        {
            "id": target.id,
            "server": target.server,
            "database": target.database,
            "plan_client_id": config.identities[environment.plan_identity],
            "deploy_client_id": config.identities[environment.deploy_identity],
            "tenant_id": config.project.tenant_id,
            "gated": environment.gated,
            "auth": environment.auth,
            **({"wave": target.wave} if target.wave != 1 else {}),
            **approval_extra,
            **sec_extra,
        }
        for target in selected
    ]
