"""Opt-in declarative database security management for Azure SQL Database.

Security files live under ``schema/security/``:
  - ``schema/security/roles/<role>.sql``: one ``CREATE ROLE`` statement.
  - ``schema/security/users/<user>.sql``: one ``CREATE USER ... FROM EXTERNAL PROVIDER`` statement.
  - ``schema/security/grants/<name>.toml``: ``[[role_member]]``, ``[[grant]]``, ``[[deny]]``,
    ``[[revoke]]`` and ``[[drop]]`` declarations.

Non-bypassable guardrails apply both when reading/linting files and when planning batches:
  - SQL-login password syntax (``WITH PASSWORD``, ``SECRET``, ``WITHOUT LOGIN``, ``FOR LOGIN``)
    is hard-refused; only Entra ID / Managed Identity external users are allowed.
  - Fixed high-privilege roles (``db_owner``, ``db_securityadmin``, ``db_accessadmin``,
    ``db_ddladmin``, ``db_backupoperator``) and escalation permissions (``CONTROL``,
    ``CONTROL DATABASE``, ``ALTER ANY USER``, ``ALTER ANY ROLE``, ``ALTER ANY SCHEMA``,
    ``IMPERSONATE``, ``TAKE OWNERSHIP``, ``ALTER DATABASE``) are refused.
  - Tool-owned ``azsqlcd-*`` principals and built-in principals (``dbo``, ``guest``,
    ``INFORMATION_SCHEMA``, ``sys``, ``public``) cannot be managed.

Stdlib plus public APIs of other ``azsqlcd`` modules only.
"""

from __future__ import annotations

import hashlib
import re
import tomllib
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import batched
from types import MappingProxyType
from typing import Any

from azsqlcd import catalog, lex, names, state
from azsqlcd.config import ENVIRONMENTS
from azsqlcd.errors import ToolError, refused
from azsqlcd.lex import LexError, Tok
from azsqlcd.model import RESERVED_WORDS, fold
from azsqlcd.session import Session

ERROR = "error"
WARNING = "warning"

SECURITY_PREFIX = "schema/security/"
ROLES_DIR = "schema/security/roles/"
USERS_DIR = "schema/security/users/"
GRANTS_DIR = "schema/security/grants/"

AZSQLCD_PRINCIPAL_PREFIX = "azsqlcd-"
ENV_VAR_PREFIX = "AZSQLCD_VAR_"

# Non-bypassable privilege escalation guardrails.
FORBIDDEN_ROLES = frozenset(
    {
        "db_owner",
        "db_securityadmin",
        "db_accessadmin",
        "db_ddladmin",
        "db_backupoperator",
    }
)
BUILTIN_FIXED_ROLES = FORBIDDEN_ROLES | frozenset(
    {
        "db_datareader",
        "db_datawriter",
        "db_denydatareader",
        "db_denydatawriter",
    }
)
BUILTIN_PRINCIPALS = frozenset(
    {
        "dbo",
        "guest",
        "INFORMATION_SCHEMA",
        "sys",
        "public",
    }
)
FORBIDDEN_PERMISSIONS = frozenset(
    {
        "CONTROL",
        "CONTROL DATABASE",
        "ALTER ANY USER",
        "ALTER ANY ROLE",
        "ALTER ANY SCHEMA",
        "IMPERSONATE",
        "TAKE OWNERSHIP",
        "ALTER DATABASE",
    }
)

PERMISSION_ACTIONS = ("GRANT", "DENY", "REVOKE")
PERMISSION_SCOPES = ("database", "schema", "object")
DROP_KINDS = ("ROLE", "USER")

MODE_SEPARATE_IDENTITY = "separate_identity"
MODE_SHARED_DEPLOY_IDENTITY = "shared_deploy_identity"
SECURITY_MODES = (MODE_SEPARATE_IDENTITY, MODE_SHARED_DEPLOY_IDENTITY)

CODES: dict[str, str] = {
    "SEC000": ERROR,
    "SEC001": ERROR,
    "SEC002": ERROR,
    "FILE_INVALID": ERROR,
    "SECRET_LITERAL": ERROR,
    "SECURITY_PASSWORD_FORBIDDEN": ERROR,
    "SECURITY_ESCALATION_FORBIDDEN": ERROR,
    "ENV_VAR_MISSING": ERROR,
    "ENV_VAR_INVALID": ERROR,
    "ENV_VAR_MISMATCH": WARNING,
}

_FORBIDDEN_ROLES_FOLDED = frozenset(fold(r) for r in FORBIDDEN_ROLES)
_BUILTIN_FIXED_ROLES_FOLDED = frozenset(fold(r) for r in BUILTIN_FIXED_ROLES)
_BUILTIN_PRINCIPALS_FOLDED = frozenset(fold(p) for p in BUILTIN_PRINCIPALS)
_FORBIDDEN_PERMISSIONS_NORM = frozenset(" ".join(p.split()).upper() for p in FORBIDDEN_PERMISSIONS)
_EMPTY_ENV_VARS: Mapping[str, Mapping[str, str]] = MappingProxyType({})

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029]")
_ENV_VAR_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
_ENV_VAR_REF = re.compile(r"\$\{AZSQLCD_VAR_([A-Z][A-Z0-9_]*)\}")
_ANY_PLACEHOLDER = re.compile(r"\$\{([^}]*)\}")
_NONPROD_TOKEN = re.compile(r"(?:^|[^a-z0-9])(dev|test|sandbox|uat)(?:$|[^a-z0-9])", re.IGNORECASE)
_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_SECRET_KEY = re.compile(r"password|secret|key", re.IGNORECASE)
_SECRET_LITERAL_RAW = re.compile(r"(?<![\w@#$])(password|secret)\s*=\s*(?:N?'|0x[0-9a-f])", re.IGNORECASE)
_PERMISSION_WORDS = re.compile(r"^[A-Z]+(?: [A-Z]+)*$")
_PERMISSION_DISALLOWED_WORDS = frozenset(
    {"WITH", "OPTION", "CASCADE", "TO", "FROM", "ON", "AS", "GRANT", "DENY", "REVOKE"}
)
_TOML_ARRAY_HEADER = re.compile(r"^\s*\[\[\s*([A-Za-z0-9_]+)\s*\]\]\s*(?:#.*)?$")
_TOML_LINE = re.compile(r"at line (\d+)")
_EXACT = "COLLATE Latin1_General_100_BIN2"
_MAX_SYSNAME_UNITS = 128


# ------------------------------------------------------------------ data model
@dataclass(frozen=True)
class SecurityFinding:
    code: str
    severity: str  # error | warning
    path: str
    line: int
    message: str


@dataclass(frozen=True)
class SecurityRole:
    name: str
    authorization: str | None = None
    path: str = ""
    line: int = 1


@dataclass(frozen=True)
class SecurityUser:
    name: str
    default_schema: str | None = None
    path: str = ""
    line: int = 1


@dataclass(frozen=True)
class RoleMember:
    role: str
    member: str
    path: str = ""
    line: int = 1


@dataclass(frozen=True)
class PermissionRule:
    action: str  # GRANT | DENY | REVOKE
    permission: str
    scope: str  # database | schema | object
    target: str | None  # None for database, [schema] for schema, [schema].[obj] for object
    principal: str
    path: str = ""
    line: int = 1


@dataclass(frozen=True)
class SecurityDrop:
    kind: str  # ROLE | USER
    name: str
    reason: str = ""
    path: str = ""
    line: int = 1


@dataclass(frozen=True)
class SecuritySpec:
    roles: tuple[SecurityRole, ...] = ()
    users: tuple[SecurityUser, ...] = ()
    role_members: tuple[RoleMember, ...] = ()
    permissions: tuple[PermissionRule, ...] = ()
    drops: tuple[SecurityDrop, ...] = ()


@dataclass(frozen=True)
class LiveRole:
    name: str
    owner: str | None = None


@dataclass(frozen=True)
class LiveUser:
    name: str
    principal_type: str = "E"  # E (external user) | X (external group)
    default_schema: str | None = None


@dataclass(frozen=True)
class LiveSecurity:
    roles: tuple[LiveRole, ...] = ()
    users: tuple[LiveUser, ...] = ()
    role_members: tuple[RoleMember, ...] = ()
    permissions: tuple[PermissionRule, ...] = ()


@dataclass(frozen=True)
class SecurityBatch:
    # create_role | create_user | alter_user | add_member | drop_member
    # | revoke | grant | deny | drop_user | drop_role
    kind: str
    target: str
    sql: str


@dataclass(frozen=True)
class SecurityDriftItem:
    kind: str  # role | user | role_member | permission
    status: str  # missing | extra | changed
    name: str
    detail: str


# ------------------------------------------------------------------ path & guardrail helpers
def is_security_path(path: str) -> bool:
    """True when a repository-relative forward-slash path lives under ``schema/security/``."""
    return path.startswith(SECURITY_PREFIX)


def _utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _normalize_permission(permission: str) -> str:
    return " ".join(permission.split()).upper()


def _is_azsqlcd_principal(name: str) -> bool:
    return fold(name).startswith(AZSQLCD_PRINCIPAL_PREFIX)


def _is_builtin_principal(name: str) -> bool:
    return fold(name) in _BUILTIN_PRINCIPALS_FOLDED


def _is_forbidden_role(name: str) -> bool:
    return fold(name) in _FORBIDDEN_ROLES_FOLDED


def _is_builtin_fixed_role(name: str) -> bool:
    return fold(name) in _BUILTIN_FIXED_ROLES_FOLDED


def _is_forbidden_permission(permission: str) -> bool:
    return _normalize_permission(permission) in _FORBIDDEN_PERMISSIONS_NORM


def _finding(
    code: str, path: str, line: int, message: str, *, severity: str | None = None
) -> SecurityFinding:
    return SecurityFinding(
        code=code,
        severity=severity if severity is not None else CODES.get(code, ERROR),
        path=path,
        line=max(1, line),
        message=message,
    )


def _sort_findings(findings: Iterable[SecurityFinding]) -> list[SecurityFinding]:
    return sorted(findings, key=lambda f: (f.path, f.line, f.code, f.severity, f.message))


def _check_managed_principal(name: str, context: str) -> str | None:
    """Return a refusal message when ``name`` cannot be managed as a role/user/member/grantee."""
    if _is_azsqlcd_principal(name):
        return (
            f"{context}: principal {name!r} starts with {AZSQLCD_PRINCIPAL_PREFIX!r} "
            "and is reserved for azsqlcd"
        )
    if _is_builtin_principal(name):
        return f"{context}: built-in principal {name!r} cannot be managed"
    if _is_builtin_fixed_role(name):
        return f"{context}: built-in database role {name!r} cannot be managed"
    return None


def _check_role_target(role: str) -> str | None:
    """Return a refusal message when ``role`` cannot receive members in ``[[role_member]]``."""
    if _is_forbidden_role(role):
        return f"role {role!r} is a forbidden high-privilege database role"
    if _is_azsqlcd_principal(role):
        return f"role {role!r} starts with {AZSQLCD_PRINCIPAL_PREFIX!r} and is reserved for azsqlcd"
    if _is_builtin_principal(role):
        return f"built-in principal {role!r} cannot be used as a role"
    return None


def _check_role_owner(owner: str) -> str | None:
    """Return a refusal message when ``owner`` cannot be used in ``CREATE ROLE ... AUTHORIZATION``."""
    if fold(owner) == "dbo":
        return None
    if _is_azsqlcd_principal(owner):
        return (
            f"AUTHORIZATION principal {owner!r} starts with {AZSQLCD_PRINCIPAL_PREFIX!r} "
            "and is reserved for azsqlcd"
        )
    if _is_builtin_principal(owner) or _is_builtin_fixed_role(owner):
        return f"AUTHORIZATION principal {owner!r} is a built-in principal and cannot own a managed role"
    return None


def _check_sysname(value: str, label: str) -> str | None:
    if not value:
        return f"{label} must not be empty"
    if not value.isprintable() or "\x00" in value or _CONTROL.search(value):
        return f"{label} must be printable text without control characters"
    if _utf16_units(value) > _MAX_SYSNAME_UNITS:
        return f"{label} exceeds {_MAX_SYSNAME_UNITS} UTF-16 characters (sysname limit)"
    return None


def _check_permission_name(permission: str) -> str | None:
    norm = _normalize_permission(permission)
    if not norm:
        return "permission must not be empty"
    if not _PERMISSION_WORDS.fullmatch(norm):
        return f"permission {permission!r} must contain ASCII letters and single spaces only"
    if any(word in _PERMISSION_DISALLOWED_WORDS for word in norm.split()):
        return f"permission {permission!r} holds a disallowed SQL clause keyword"
    return None


def _canonical_target(scope: str, target: str | None) -> tuple[str | None, str | None]:
    """Validate and canonicalize ``target`` for ``scope``. Returns ``(canonical, error_message)``."""
    if scope == "database":
        if target is not None:
            return None, "target must be omitted when scope is 'database'"
        return None, None
    if target is None or not target.strip():
        return None, f"target is required when scope is {scope!r}"
    if not target.isprintable() or _CONTROL.search(target):
        return None, "target must not hold control characters or line breaks"
    try:
        sig = lex.significant(lex.tokens(target))
    except LexError as exc:
        return None, f"target {target!r} is not valid SQL identifier syntax: {exc}"
    if scope == "schema":
        if len(sig) != 1 or sig[0].kind not in ("word", "bident", "qident"):
            return None, f"schema target {target!r} must be a single schema name, for example '[sales]'"
        if sig[0].kind == "word" and sig[0].text.upper() in RESERVED_WORDS:
            return None, f"schema target {target!r} is a reserved SQL keyword; quote it in brackets"
        schema_name = sig[0].value
        problem = _check_sysname(schema_name, "schema target")
        if problem:
            return None, problem
        return names.quote(schema_name), None
    if scope == "object":
        if (
            len(sig) != 3
            or sig[0].kind not in ("word", "bident", "qident")
            or sig[1].kind != "op"
            or sig[1].text != "."
            or sig[2].kind not in ("word", "bident", "qident")
        ):
            return (
                None,
                f"object target {target!r} must be a two-part name '[schema].[object]'",
            )
        for part in (sig[0], sig[2]):
            if part.kind == "word" and part.text.upper() in RESERVED_WORDS:
                return None, f"object target {target!r} holds a reserved keyword; quote it in brackets"
        schema_name, obj_name = sig[0].value, sig[2].value
        for label, part_val in (("schema part of target", schema_name), ("object part of target", obj_name)):
            problem = _check_sysname(part_val, label)
            if problem:
                return None, problem
        return names.qualified(schema_name, obj_name), None
    return None, f"scope must be one of: {', '.join(PERMISSION_SCOPES)}"


def _target_schema_name(scope: str, canonical_target: str | None) -> str | None:
    if canonical_target is None or scope == "database":
        return None
    sig = lex.significant(lex.tokens(canonical_target))
    return sig[0].value if sig else None


# ------------------------------------------------------------------ env-var placeholders
def _lookup_env_var(env_vars: Mapping[str, str], name: str) -> str | None:
    """Resolve ``<NAME>`` from either bare ``<NAME>`` or ``AZSQLCD_VAR_<NAME>``."""
    if name in env_vars:
        return env_vars[name]
    prefixed = f"{ENV_VAR_PREFIX}{name}"
    if prefixed in env_vars:
        return env_vars[prefixed]
    return None


def _scan_placeholders(text: str) -> tuple[list[str], list[str]]:
    """Return ``(valid_var_names, invalid_placeholders)`` in first-seen order."""
    valid: list[str] = []
    invalid: list[str] = []
    seen_valid: set[str] = set()
    seen_invalid: set[str] = set()
    for match in _ANY_PLACEHOLDER.finditer(text):
        inner = match.group(1)
        if inner.startswith(ENV_VAR_PREFIX):
            var_name = inner[len(ENV_VAR_PREFIX) :]
            if _ENV_VAR_NAME.fullmatch(var_name):
                if var_name not in seen_valid:
                    seen_valid.add(var_name)
                    valid.append(var_name)
            else:
                raw = match.group(0)
                if raw not in seen_invalid:
                    seen_invalid.add(raw)
                    invalid.append(raw)
        else:
            raw = match.group(0)
            if raw not in seen_invalid:
                seen_invalid.add(raw)
                invalid.append(raw)
    return valid, invalid


def _invalid_placeholder_message(raw: str) -> str:
    return (
        f"invalid placeholder {raw!r}; expected ${{AZSQLCD_VAR_<NAME>}} where <NAME> matches [A-Z][A-Z0-9_]*"
    )


def resolve_env_vars(text: str, env_vars: Mapping[str, str], env_name: str) -> str:
    """Substitute ``${AZSQLCD_VAR_<NAME>}`` placeholders in ``text``.

    Raises ``ToolError`` REFUSED:
      - ``ENV_VAR_INVALID`` when a placeholder does not match ``${AZSQLCD_VAR_[A-Z][A-Z0-9_]*}``
        or resolves to a non-printable value.
      - ``ENV_VAR_MISSING`` when any referenced variable is absent or empty in ``env_vars``.
    """
    valid, invalid = _scan_placeholders(text)
    if invalid:
        raise refused(
            "ENV_VAR_INVALID",
            _invalid_placeholder_message(invalid[0])
            if len(invalid) == 1
            else f"invalid placeholders: {', '.join(invalid)}; expected ${{AZSQLCD_VAR_<NAME>}} "
            "where <NAME> matches [A-Z][A-Z0-9_]*",
            environment=env_name,
            invalid=invalid,
        )
    missing: list[str] = []
    resolved_values: dict[str, str] = {}
    for var_name in valid:
        val = _lookup_env_var(env_vars, var_name)
        if val is None or not val:
            missing.append(var_name)
        elif not val.isprintable() or _CONTROL.search(val):
            raise refused(
                "ENV_VAR_INVALID",
                f"environment {env_name!r}: variable {var_name} holds a control character or line break",
                environment=env_name,
                variable=var_name,
            )
        else:
            resolved_values[var_name] = val
    if missing:
        raise refused(
            "ENV_VAR_MISSING",
            f"environment {env_name!r} does not define {', '.join(f'{ENV_VAR_PREFIX}{n}' for n in missing)}",
            environment=env_name,
            missing=missing,
        )
    return _ENV_VAR_REF.sub(lambda m: resolved_values[m.group(1)], text)


def _extract_file_placeholders(path: str, text: str) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
    """Return ``(valid_refs, invalid_refs)`` as ``(name_or_raw, line)`` pairs, ignoring comments."""
    valid_refs: list[tuple[str, int]] = []
    invalid_refs: list[tuple[str, int]] = []

    def record_from(chunk: str, line: int) -> None:
        valid, invalid = _scan_placeholders(chunk)
        for v in valid:
            valid_refs.append((v, line))
        for inv in invalid:
            invalid_refs.append((inv, line))

    if path.endswith(".sql"):
        try:
            sig = lex.significant(lex.tokens(text))
        except LexError:
            for line_no, raw_line in enumerate(text.splitlines(), start=1):
                record_from(raw_line, line_no)
            return valid_refs, invalid_refs
        i = 0
        while i < len(sig):
            tok = sig[i]
            if tok.kind in ("bident", "qident", "string", "nstring"):
                record_from(tok.value, tok.line)
                i += 1
                continue
            if (
                tok.kind == "op"
                and tok.text == "$"
                and i + 1 < len(sig)
                and sig[i + 1].kind == "op"
                and sig[i + 1].text == "{"
            ):
                end = i + 2
                parts: list[str] = []
                while end < len(sig) and not (sig[end].kind == "op" and sig[end].text == "}"):
                    if sig[end].line != tok.line:
                        break
                    parts.append(sig[end].text)
                    end += 1
                if end < len(sig) and sig[end].kind == "op" and sig[end].text == "}":
                    record_from("${" + "".join(parts) + "}", tok.line)
                    i = end + 1
                    continue
            i += 1
        return valid_refs, invalid_refs

    if path.endswith(".toml"):
        # Parse TOML to ignore # comments; locate line numbers via non-comment text search.
        try:
            doc = tomllib.loads(text.removeprefix("\ufeff"))
        except tomllib.TOMLDecodeError:
            for line_no, raw_line in enumerate(text.splitlines(), start=1):
                stripped = raw_line.split("#", 1)[0]
                record_from(stripped, line_no)
            return valid_refs, invalid_refs

        lines = text.splitlines()

        def find_line(needle: str) -> int:
            for idx, raw_line in enumerate(lines, start=1):
                if needle in raw_line.split("#", 1)[0]:
                    return idx
            return 1

        def walk(obj: object) -> None:
            if isinstance(obj, str):
                valid, invalid = _scan_placeholders(obj)
                for v in valid:
                    valid_refs.append((v, find_line(f"${{{ENV_VAR_PREFIX}{v}}}")))
                for inv in invalid:
                    invalid_refs.append((inv, find_line(inv)))
            elif isinstance(obj, dict):
                for val in obj.values():
                    walk(val)
            elif isinstance(obj, list):
                for item in obj:
                    walk(item)

        walk(doc)
        return valid_refs, invalid_refs

    return valid_refs, invalid_refs


def validate_env_vars(
    files: Mapping[str, bytes],
    env_vars_by_env: Mapping[str, Mapping[str, str]],
) -> list[SecurityFinding]:
    """Validate ``${AZSQLCD_VAR_<NAME>}`` references across all ``schema/security/`` files.

    Emits:
      - ``ENV_VAR_INVALID`` when a placeholder name does not match ``[A-Z][A-Z0-9_]*`` or its
        configured value contains control characters.
      - ``ENV_VAR_MISSING`` when a referenced variable is missing or empty in any configured env.
      - ``ENV_VAR_MISMATCH`` (warning) when a ``prod`` variable value contains a lower-environment
        token (``dev``, ``test``, ``sandbox``, ``uat``).
    """
    findings: list[SecurityFinding] = []
    first_ref: dict[str, tuple[str, int]] = {}  # var_name -> (path, line)

    for path in sorted(p for p in files if is_security_path(p)):
        try:
            text = files[path].decode("utf-8").removeprefix("\ufeff")
        except UnicodeDecodeError:
            findings.append(_finding("FILE_INVALID", path, 1, "file is not valid UTF-8"))
            continue
        valid_refs, invalid_refs = _extract_file_placeholders(path, text)
        seen_invalid: set[tuple[str, int]] = set()
        for raw, line in invalid_refs:
            key = (raw, line)
            if key not in seen_invalid:
                seen_invalid.add(key)
                findings.append(_finding("ENV_VAR_INVALID", path, line, _invalid_placeholder_message(raw)))
        seen_valid: set[str] = set()
        for var_name, line in valid_refs:
            first_ref.setdefault(var_name, (path, line))
            if var_name in seen_valid:
                continue
            seen_valid.add(var_name)
            for env_name, env_vars in sorted(env_vars_by_env.items()):
                val = _lookup_env_var(env_vars, var_name)
                if val is None or not val:
                    findings.append(
                        _finding(
                            "ENV_VAR_MISSING",
                            path,
                            line,
                            f"placeholder ${{{ENV_VAR_PREFIX}{var_name}}} is not defined for "
                            f"environment {env_name!r}",
                        )
                    )
                elif not val.isprintable() or _CONTROL.search(val):
                    findings.append(
                        _finding(
                            "ENV_VAR_INVALID",
                            path,
                            line,
                            f"variable {var_name} in environment {env_name!r} holds a control character "
                            "or line break",
                        )
                    )

    # Check prod env-var mismatch warnings once per prod variable.
    for env_name, env_vars in sorted(env_vars_by_env.items()):
        if fold(env_name) != "prod":
            continue
        checked: set[str] = set()
        for raw_key, value in sorted(env_vars.items()):
            norm_key = raw_key[len(ENV_VAR_PREFIX) :] if raw_key.startswith(ENV_VAR_PREFIX) else raw_key
            if norm_key in checked:
                continue
            checked.add(norm_key)
            if not isinstance(value, str):
                continue
            match = _NONPROD_TOKEN.search(value)
            if match:
                ref_path, ref_line = first_ref.get(norm_key, ("azsqlcd.toml", 1))
                findings.append(
                    _finding(
                        "ENV_VAR_MISMATCH",
                        ref_path,
                        ref_line,
                        f"prod environment variable {norm_key} value contains non-prod token "
                        f"{match.group(1).lower()!r}; verify this is not a lower-environment principal",
                    )
                )

    return _sort_findings(findings)


# ------------------------------------------------------------------ file parsers
def _decode_security_file(path: str, data: bytes) -> tuple[str | None, list[SecurityFinding]]:
    findings: list[SecurityFinding] = []
    problem = names.path_problem(path)
    if problem is not None:
        findings.append(_finding("FILE_INVALID", path, 1, f"unsafe repository path: {problem}"))
    try:
        text = data.decode("utf-8").removeprefix("\ufeff")
    except UnicodeDecodeError:
        findings.append(_finding("FILE_INVALID", path, 1, "file is not valid UTF-8"))
        return None, findings
    ctrl = _CONTROL.search(text)
    if ctrl:
        line = 1 + text.count("\n", 0, ctrl.start())
        findings.append(
            _finding(
                "FILE_INVALID",
                path,
                line,
                f"disallowed control character U+{ord(ctrl.group(0)):04X}",
            )
        )
        return None, findings
    return text, findings


def _parse_sql_ident(toks: list[Tok], index: int) -> tuple[str | None, int, int]:
    """Read one T-SQL identifier (or bare ``${...}`` placeholder) at ``toks[index]``.

    Returns ``(value_or_None, next_index, line)``.
    """
    if index >= len(toks):
        return None, index, toks[-1].line if toks else 1
    tok = toks[index]
    if tok.kind in ("bident", "qident"):
        return (tok.value or None), index + 1, tok.line
    if tok.kind == "word":
        if tok.text.upper() in RESERVED_WORDS:
            return None, index, tok.line
        return tok.value, index + 1, tok.line
    if (
        tok.kind == "op"
        and tok.text == "$"
        and index + 3 < len(toks)
        and toks[index + 1].kind == "op"
        and toks[index + 1].text == "{"
        and toks[index + 2].kind == "word"
        and toks[index + 3].kind == "op"
        and toks[index + 3].text == "}"
    ):
        # Contiguous ${NAME} without embedded whitespace.
        if (
            toks[index + 1].pos == tok.pos + 1
            and toks[index + 2].pos == toks[index + 1].pos + 1
            and toks[index + 3].pos == toks[index + 2].pos + len(toks[index + 2].text)
        ):
            return f"${{{toks[index + 2].text}}}", index + 4, tok.line
    return None, index, tok.line


def _scan_password_syntax(path: str, sig: list[Tok]) -> list[SecurityFinding]:
    """Detect forbidden SQL-login / password / secret / WITHOUT LOGIN syntax in SQL tokens."""
    findings: list[SecurityFinding] = []
    for i, tok in enumerate(sig):
        if tok.kind != "word":
            continue
        upper = tok.text.upper()
        if upper == "PASSWORD":
            findings.append(
                _finding(
                    "SECURITY_PASSWORD_FORBIDDEN",
                    path,
                    tok.line,
                    "SQL password syntax is forbidden; declare Entra ID / Managed Identity users with "
                    "FROM EXTERNAL PROVIDER",
                )
            )
            return findings
        if upper == "SECRET":
            findings.append(
                _finding(
                    "SECURITY_PASSWORD_FORBIDDEN",
                    path,
                    tok.line,
                    "SECRET syntax is forbidden in declarative security files",
                )
            )
            return findings
        nxt = sig[i + 1].text.upper() if i + 1 < len(sig) and sig[i + 1].kind == "word" else ""
        if upper == "WITHOUT" and nxt == "LOGIN":
            findings.append(
                _finding(
                    "SECURITY_PASSWORD_FORBIDDEN",
                    path,
                    tok.line,
                    "WITHOUT LOGIN users are forbidden; declare Entra ID / Managed Identity users with "
                    "FROM EXTERNAL PROVIDER",
                )
            )
            return findings
        if upper in ("FOR", "FROM") and nxt == "LOGIN":
            findings.append(
                _finding(
                    "SECURITY_PASSWORD_FORBIDDEN",
                    path,
                    tok.line,
                    "SQL LOGIN users are forbidden; declare Entra ID / Managed Identity users with "
                    "FROM EXTERNAL PROVIDER",
                )
            )
            return findings
    return findings


def _resolve_or_validate_value(
    value: str,
    path: str,
    line: int,
    env_vars: Mapping[str, str] | None,
    env_name: str,
) -> tuple[str | None, list[SecurityFinding]]:
    """Validate placeholders in ``value`` and resolve them when ``env_vars`` is provided."""
    valid, invalid = _scan_placeholders(value)
    if invalid:
        return None, [
            _finding("ENV_VAR_INVALID", path, line, _invalid_placeholder_message(raw)) for raw in invalid
        ]
    if not valid or env_vars is None:
        return value, []
    try:
        return resolve_env_vars(value, env_vars, env_name or "<env>"), []
    except ToolError as exc:
        return None, [_finding(exc.reason_code, path, line, exc.message)]


def _parse_role_file(
    path: str,
    data: bytes,
    env_vars: Mapping[str, str] | None,
    env_name: str,
) -> tuple[SecurityRole | None, list[SecurityFinding]]:
    text, findings = _decode_security_file(path, data)
    if text is None:
        return None, findings
    try:
        batches = lex.split_batches(text)
    except LexError as exc:
        raw_secret = _SECRET_LITERAL_RAW.search(text)
        if raw_secret:
            sline = 1 + text.count("\n", 0, raw_secret.start())
            findings.append(
                _finding(
                    "SECURITY_PASSWORD_FORBIDDEN",
                    path,
                    sline,
                    "password or secret literal is forbidden in declarative security files",
                )
            )
        findings.append(_finding("SEC001", path, exc.line or 1, f"unreadable SQL: {exc}"))
        return None, findings
    if len(batches) != 1 or batches[0].repeat != 1:
        findings.append(_finding("SEC001", path, 1, "a role file must contain exactly one CREATE ROLE batch"))
        return None, findings
    batch = batches[0]
    line_offset = batch.first_line - 1
    sig = lex.significant(lex.tokens(batch.text))
    if not sig:
        findings.append(_finding("SEC001", path, 1, "role file has no SQL statement"))
        return None, findings

    pwd_findings = _scan_password_syntax(path, sig)
    if pwd_findings:
        findings.extend(_finding(f.code, f.path, f.line + line_offset, f.message) for f in pwd_findings)
        return None, findings

    def is_word(idx: int, expected: str) -> bool:
        return idx < len(sig) and sig[idx].kind == "word" and sig[idx].text.upper() == expected

    stmt_line = sig[0].line + line_offset
    if not (is_word(0, "CREATE") and is_word(1, "ROLE")):
        findings.append(
            _finding("SEC001", path, stmt_line, "role file must hold a single CREATE ROLE [name] statement")
        )
        return None, findings

    raw_name, pos, name_line = _parse_sql_ident(sig, 2)
    if raw_name is None:
        findings.append(
            _finding("SEC001", path, name_line + line_offset, "expected role name after CREATE ROLE")
        )
        return None, findings

    raw_owner: str | None = None
    owner_line = stmt_line
    if is_word(pos, "AUTHORIZATION"):
        raw_owner, pos, owner_line = _parse_sql_ident(sig, pos + 1)
        if raw_owner is None:
            findings.append(
                _finding("SEC001", path, owner_line + line_offset, "expected owner name after AUTHORIZATION")
            )
            return None, findings

    if pos < len(sig) and sig[pos].kind == "op" and sig[pos].text == ";":
        pos += 1
    if pos != len(sig):
        findings.append(
            _finding(
                "SEC001",
                path,
                sig[pos].line + line_offset,
                "unexpected tokens after CREATE ROLE statement; expected one statement only",
            )
        )
        return None, findings

    role_name, name_findings = _resolve_or_validate_value(
        raw_name, path, name_line + line_offset, env_vars, env_name
    )
    findings.extend(name_findings)
    if role_name is None:
        return None, findings

    owner: str | None = None
    if raw_owner is not None:
        owner, owner_findings = _resolve_or_validate_value(
            raw_owner, path, owner_line + line_offset, env_vars, env_name
        )
        findings.extend(owner_findings)
        if owner is None:
            return None, findings

    if not _ANY_PLACEHOLDER.search(role_name):
        sysname_problem = _check_sysname(role_name, "role name")
        if sysname_problem:
            findings.append(_finding("SEC001", path, name_line + line_offset, sysname_problem))
            return None, findings
    guard_problem = _check_managed_principal(role_name, "CREATE ROLE")
    if guard_problem:
        findings.append(
            _finding("SECURITY_ESCALATION_FORBIDDEN", path, name_line + line_offset, guard_problem)
        )
        return None, findings

    if owner is not None:
        if not _ANY_PLACEHOLDER.search(owner):
            owner_sysname = _check_sysname(owner, "AUTHORIZATION owner")
            if owner_sysname:
                findings.append(_finding("SEC001", path, owner_line + line_offset, owner_sysname))
                return None, findings
        owner_guard = _check_role_owner(owner)
        if owner_guard:
            findings.append(
                _finding("SECURITY_ESCALATION_FORBIDDEN", path, owner_line + line_offset, owner_guard)
            )
            return None, findings

    return SecurityRole(name=role_name, authorization=owner, path=path, line=stmt_line), findings


def _parse_user_file(
    path: str,
    data: bytes,
    env_vars: Mapping[str, str] | None,
    env_name: str,
) -> tuple[SecurityUser | None, list[SecurityFinding]]:
    text, findings = _decode_security_file(path, data)
    if text is None:
        return None, findings
    try:
        batches = lex.split_batches(text)
    except LexError as exc:
        raw_secret = _SECRET_LITERAL_RAW.search(text)
        if raw_secret:
            sline = 1 + text.count("\n", 0, raw_secret.start())
            findings.append(
                _finding(
                    "SECURITY_PASSWORD_FORBIDDEN",
                    path,
                    sline,
                    "password or secret literal is forbidden; use FROM EXTERNAL PROVIDER",
                )
            )
        findings.append(_finding("SEC001", path, exc.line or 1, f"unreadable SQL: {exc}"))
        return None, findings
    if len(batches) != 1 or batches[0].repeat != 1:
        findings.append(_finding("SEC001", path, 1, "a user file must contain exactly one CREATE USER batch"))
        return None, findings
    batch = batches[0]
    line_offset = batch.first_line - 1
    sig = lex.significant(lex.tokens(batch.text))
    if not sig:
        findings.append(_finding("SEC001", path, 1, "user file has no SQL statement"))
        return None, findings

    pwd_findings = _scan_password_syntax(path, sig)
    if pwd_findings:
        findings.extend(_finding(f.code, f.path, f.line + line_offset, f.message) for f in pwd_findings)
        return None, findings

    def is_word(idx: int, expected: str) -> bool:
        return idx < len(sig) and sig[idx].kind == "word" and sig[idx].text.upper() == expected

    stmt_line = sig[0].line + line_offset
    if not (is_word(0, "CREATE") and is_word(1, "USER")):
        findings.append(
            _finding(
                "SEC001",
                path,
                stmt_line,
                "user file must hold a single CREATE USER [name] FROM EXTERNAL PROVIDER statement",
            )
        )
        return None, findings

    raw_name, pos, name_line = _parse_sql_ident(sig, 2)
    if raw_name is None:
        findings.append(
            _finding("SEC001", path, name_line + line_offset, "expected principal name after CREATE USER")
        )
        return None, findings

    if not (is_word(pos, "FROM") and is_word(pos + 1, "EXTERNAL") and is_word(pos + 2, "PROVIDER")):
        err_line = (sig[pos].line if pos < len(sig) else sig[-1].line) + line_offset
        findings.append(
            _finding(
                "SEC001",
                path,
                err_line,
                "declarative user must use CREATE USER [name] FROM EXTERNAL PROVIDER "
                "[WITH DEFAULT_SCHEMA = [schema]]",
            )
        )
        return None, findings
    pos += 3

    raw_schema: str | None = None
    schema_line = stmt_line
    if is_word(pos, "WITH"):
        if not (
            is_word(pos + 1, "DEFAULT_SCHEMA")
            and pos + 2 < len(sig)
            and sig[pos + 2].kind == "op"
            and sig[pos + 2].text == "="
        ):
            findings.append(
                _finding(
                    "SEC001",
                    path,
                    sig[pos].line + line_offset,
                    "only WITH DEFAULT_SCHEMA = [schema] is allowed after FROM EXTERNAL PROVIDER",
                )
            )
            return None, findings
        raw_schema, pos, schema_line = _parse_sql_ident(sig, pos + 3)
        if raw_schema is None:
            findings.append(
                _finding(
                    "SEC001", path, schema_line + line_offset, "expected schema name after DEFAULT_SCHEMA ="
                )
            )
            return None, findings

    if pos < len(sig) and sig[pos].kind == "op" and sig[pos].text == ";":
        pos += 1
    if pos != len(sig):
        findings.append(
            _finding(
                "SEC001",
                path,
                sig[pos].line + line_offset,
                "unexpected tokens after CREATE USER statement; expected one statement only",
            )
        )
        return None, findings

    user_name, name_findings = _resolve_or_validate_value(
        raw_name, path, name_line + line_offset, env_vars, env_name
    )
    findings.extend(name_findings)
    if user_name is None:
        return None, findings

    default_schema: str | None = None
    if raw_schema is not None:
        default_schema, schema_findings = _resolve_or_validate_value(
            raw_schema, path, schema_line + line_offset, env_vars, env_name
        )
        findings.extend(schema_findings)
        if default_schema is None:
            return None, findings

    if not _ANY_PLACEHOLDER.search(user_name):
        sysname_problem = _check_sysname(user_name, "user name")
        if sysname_problem:
            findings.append(_finding("SEC001", path, name_line + line_offset, sysname_problem))
            return None, findings
    guard_problem = _check_managed_principal(user_name, "CREATE USER")
    if guard_problem:
        findings.append(
            _finding("SECURITY_ESCALATION_FORBIDDEN", path, name_line + line_offset, guard_problem)
        )
        return None, findings

    if default_schema is not None and not _ANY_PLACEHOLDER.search(default_schema):
        schema_sysname = _check_sysname(default_schema, "DEFAULT_SCHEMA")
        if schema_sysname:
            findings.append(_finding("SEC001", path, schema_line + line_offset, schema_sysname))
            return None, findings

    return SecurityUser(name=user_name, default_schema=default_schema, path=path, line=stmt_line), findings


def _toml_section_lines(text: str) -> dict[str, list[int]]:
    section_lines: dict[str, list[int]] = {}
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        match = _TOML_ARRAY_HEADER.match(raw_line)
        if match:
            section_lines.setdefault(match.group(1), []).append(line_no)
    return section_lines


def _check_toml_secret_keys(
    obj: object, path: str, findings: list[SecurityFinding], prefix: str = ""
) -> None:
    if isinstance(obj, dict):
        for key, val in obj.items():
            here = f"{prefix}.{key}" if prefix else str(key)
            if _SECRET_KEY.search(str(key)):
                findings.append(
                    _finding(
                        "SECRET_LITERAL",
                        path,
                        1,
                        f"key {here!r} looks like a secret or password; security files hold no secrets",
                    )
                )
            _check_toml_secret_keys(val, path, findings, here)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _check_toml_secret_keys(item, path, findings, f"{prefix}[{idx}]")


def _parse_grants_file(
    path: str,
    data: bytes,
    env_vars: Mapping[str, str] | None,
    env_name: str,
) -> tuple[
    list[RoleMember],
    list[PermissionRule],
    list[SecurityDrop],
    list[SecurityFinding],
]:
    members: list[RoleMember] = []
    perms: list[PermissionRule] = []
    drops: list[SecurityDrop] = []

    text, findings = _decode_security_file(path, data)
    if text is None:
        return members, perms, drops, findings

    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raw_secret = _SECRET_LITERAL_RAW.search(text)
        if raw_secret:
            sline = 1 + text.count("\n", 0, raw_secret.start())
            findings.append(
                _finding("SECRET_LITERAL", path, sline, "a password or secret literal is forbidden")
            )
        m = _TOML_LINE.search(str(exc))
        line = int(m.group(1)) if m else 1
        findings.append(_finding("SEC001", path, line, f"invalid TOML: {exc}"))
        return members, perms, drops, findings

    secret_findings: list[SecurityFinding] = []
    _check_toml_secret_keys(doc, path, secret_findings)
    if secret_findings:
        findings.extend(secret_findings)
        return members, perms, drops, findings

    allowed_sections = {"role_member", "grant", "deny", "revoke", "drop"}
    for key in sorted(doc):
        if key not in allowed_sections:
            findings.append(
                _finding(
                    "SEC001",
                    path,
                    1,
                    f"unknown table {key!r}; expected only role_member, grant, deny, revoke or drop",
                )
            )

    section_lines = _toml_section_lines(text)

    def entry_line(section: str, idx: int) -> int:
        lines_for_section = section_lines.get(section, [])
        return lines_for_section[idx] if idx < len(lines_for_section) else 1

    def get_entries(section: str) -> list[tuple[int, dict[str, Any]]]:
        if section not in doc:
            return []
        raw = doc[section]
        if not isinstance(raw, list):
            findings.append(
                _finding("SEC001", path, 1, f"{section!r} must be an array of tables [[{section}]]")
            )
            return []
        out: list[tuple[int, dict[str, Any]]] = []
        for idx, item in enumerate(raw):
            line = entry_line(section, idx)
            if not isinstance(item, dict):
                findings.append(_finding("SEC001", path, line, f"[[{section}]] entry must be a table"))
                continue
            out.append((line, item))
        return out

    def req_str(
        entry: dict[str, Any], key: str, section: str, line: int, *, allow_tabs: bool = False
    ) -> str | None:
        val = entry.get(key)
        if not isinstance(val, str) or not val.strip():
            findings.append(
                _finding("SEC001", path, line, f"[[{section}]] requires non-empty string {key!r}")
            )
            return None
        check_val = val.replace("\t", " ") if allow_tabs else val
        if not check_val.isprintable() or _CONTROL.search(val):
            findings.append(_finding("SEC001", path, line, f"[[{section}]].{key} holds control characters"))
            return None
        return val

    # [[role_member]]
    for line, entry in get_entries("role_member"):
        unknown = sorted(set(entry) - {"role", "member"})
        if unknown:
            findings.append(
                _finding("SEC001", path, line, f"[[role_member]] has unknown key(s): {', '.join(unknown)}")
            )
            continue
        raw_role = req_str(entry, "role", "role_member", line)
        raw_member = req_str(entry, "member", "role_member", line)
        if raw_role is None or raw_member is None:
            continue
        role, rf = _resolve_or_validate_value(raw_role, path, line, env_vars, env_name)
        member, mf = _resolve_or_validate_value(raw_member, path, line, env_vars, env_name)
        findings.extend(rf)
        findings.extend(mf)
        if role is None or member is None:
            continue

        ok = True
        for label, val in (("role", role), ("member", member)):
            if not _ANY_PLACEHOLDER.search(val):
                sp = _check_sysname(val, label)
                if sp:
                    findings.append(_finding("SEC001", path, line, sp))
                    ok = False
        role_guard = _check_role_target(role)
        if role_guard:
            findings.append(_finding("SECURITY_ESCALATION_FORBIDDEN", path, line, role_guard))
            ok = False
        member_guard = _check_managed_principal(member, "role_member")
        if member_guard:
            findings.append(_finding("SECURITY_ESCALATION_FORBIDDEN", path, line, member_guard))
            ok = False
        if ok and fold(role) == fold(member):
            findings.append(
                _finding("SEC001", path, line, f"principal {role!r} cannot be a member of itself")
            )
            ok = False
        if ok:
            members.append(RoleMember(role=role, member=member, path=path, line=line))

    # [[grant]], [[deny]], [[revoke]]
    for section, action in (("grant", "GRANT"), ("deny", "DENY"), ("revoke", "REVOKE")):
        for line, entry in get_entries(section):
            unknown = sorted(set(entry) - {"permission", "principal", "scope", "target"})
            if unknown:
                findings.append(
                    _finding("SEC001", path, line, f"[[{section}]] has unknown key(s): {', '.join(unknown)}")
                )
                continue
            raw_perm = req_str(entry, "permission", section, line, allow_tabs=True)
            raw_principal = req_str(entry, "principal", section, line)
            if raw_perm is None or raw_principal is None:
                continue

            raw_scope = entry.get("scope", "database")
            if not isinstance(raw_scope, str) or fold(raw_scope) not in PERMISSION_SCOPES:
                findings.append(
                    _finding(
                        "SEC001",
                        path,
                        line,
                        f"[[{section}]].scope must be one of: {', '.join(PERMISSION_SCOPES)}",
                    )
                )
                continue
            scope = fold(raw_scope)

            raw_target = entry.get("target")
            if raw_target is not None and not isinstance(raw_target, str):
                findings.append(_finding("SEC001", path, line, f"[[{section}]].target must be a string"))
                continue

            perm_resolved, pf = _resolve_or_validate_value(raw_perm, path, line, env_vars, env_name)
            principal, prf = _resolve_or_validate_value(raw_principal, path, line, env_vars, env_name)
            findings.extend(pf)
            findings.extend(prf)
            target_resolved: str | None = None
            if raw_target is not None:
                target_resolved, tf = _resolve_or_validate_value(raw_target, path, line, env_vars, env_name)
                findings.extend(tf)
                if target_resolved is None:
                    continue
            if perm_resolved is None or principal is None:
                continue

            perm_norm = _normalize_permission(perm_resolved)
            perm_problem = _check_permission_name(perm_norm)
            if perm_problem:
                findings.append(_finding("SEC001", path, line, perm_problem))
                continue

            ok = True
            if action == "GRANT" and _is_forbidden_permission(perm_norm):
                findings.append(
                    _finding(
                        "SECURITY_ESCALATION_FORBIDDEN",
                        path,
                        line,
                        f"granting forbidden permission {perm_norm!r} is refused",
                    )
                )
                ok = False

            if not _ANY_PLACEHOLDER.search(principal):
                sp = _check_sysname(principal, "principal")
                if sp:
                    findings.append(_finding("SEC001", path, line, sp))
                    ok = False
            principal_guard = _check_managed_principal(principal, section)
            if principal_guard:
                findings.append(_finding("SECURITY_ESCALATION_FORBIDDEN", path, line, principal_guard))
                ok = False

            canonical_target: str | None = None
            if target_resolved is not None and _ANY_PLACEHOLDER.search(target_resolved):
                canonical_target = target_resolved
            else:
                canonical_target, target_err = _canonical_target(scope, target_resolved)
                if target_err:
                    findings.append(_finding("SEC001", path, line, target_err))
                    ok = False
                elif action == "GRANT":
                    target_schema = _target_schema_name(scope, canonical_target)
                    if target_schema is not None and fold(target_schema) == fold(state.SCHEMA):
                        findings.append(
                            _finding(
                                "SECURITY_ESCALATION_FORBIDDEN",
                                path,
                                line,
                                f"granting permissions on tool state schema {state.SCHEMA!r} is refused",
                            )
                        )
                        ok = False

            if ok:
                perms.append(
                    PermissionRule(
                        action=action,
                        permission=perm_norm,
                        scope=scope,
                        target=canonical_target,
                        principal=principal,
                        path=path,
                        line=line,
                    )
                )

    # [[drop]]
    for line, entry in get_entries("drop"):
        unknown = sorted(set(entry) - {"kind", "name", "reason"})
        if unknown:
            findings.append(
                _finding("SEC001", path, line, f"[[drop]] has unknown key(s): {', '.join(unknown)}")
            )
            continue
        raw_kind = req_str(entry, "kind", "drop", line)
        raw_name = req_str(entry, "name", "drop", line)
        reason = req_str(entry, "reason", "drop", line)
        if raw_kind is None or raw_name is None or reason is None:
            continue
        kind = raw_kind.strip().upper()
        if kind not in DROP_KINDS:
            findings.append(
                _finding("SEC001", path, line, f"[[drop]].kind must be one of: {', '.join(DROP_KINDS)}")
            )
            continue
        name, nf = _resolve_or_validate_value(raw_name, path, line, env_vars, env_name)
        findings.extend(nf)
        if name is None:
            continue

        ok = True
        if not _ANY_PLACEHOLDER.search(name):
            sp = _check_sysname(name, "drop name")
            if sp:
                findings.append(_finding("SEC001", path, line, sp))
                ok = False
        guard = _check_managed_principal(name, f"DROP {kind}")
        if guard:
            findings.append(_finding("SECURITY_ESCALATION_FORBIDDEN", path, line, guard))
            ok = False
        if ok:
            drops.append(SecurityDrop(kind=kind, name=name, reason=reason.strip(), path=path, line=line))

    return members, perms, drops, findings


# ------------------------------------------------------------------ conflict checks & read/lint
def _check_spec_conflicts(
    roles: list[SecurityRole],
    users: list[SecurityUser],
    members: list[RoleMember],
    perms: list[PermissionRule],
    drops: list[SecurityDrop],
) -> list[SecurityFinding]:
    findings: list[SecurityFinding] = []

    seen_roles: dict[str, SecurityRole] = {}
    for role in roles:
        key = fold(role.name)
        if key in seen_roles:
            findings.append(
                _finding(
                    "SEC002",
                    role.path,
                    role.line,
                    f"duplicate role declaration {role.name!r} (already declared in {seen_roles[key].path})",
                )
            )
        else:
            seen_roles[key] = role

    seen_users: dict[str, SecurityUser] = {}
    for user in users:
        key = fold(user.name)
        if key in seen_users:
            findings.append(
                _finding(
                    "SEC002",
                    user.path,
                    user.line,
                    f"duplicate user declaration {user.name!r} (already declared in {seen_users[key].path})",
                )
            )
        elif key in seen_roles:
            findings.append(
                _finding(
                    "SEC002",
                    user.path,
                    user.line,
                    f"principal {user.name!r} is declared as both a user and a role "
                    f"(role in {seen_roles[key].path})",
                )
            )
        else:
            seen_users[key] = user

    seen_drops: dict[tuple[str, str], SecurityDrop] = {}
    dropped_names: set[str] = set()
    for drop in drops:
        dkey = (drop.kind, fold(drop.name))
        if dkey in seen_drops:
            findings.append(
                _finding(
                    "SEC002",
                    drop.path,
                    drop.line,
                    f"duplicate drop tombstone for {drop.kind} {drop.name!r}",
                )
            )
        else:
            seen_drops[dkey] = drop
        dropped_names.add(fold(drop.name))
        if drop.kind == "ROLE" and fold(drop.name) in seen_roles:
            findings.append(
                _finding(
                    "SEC002",
                    drop.path,
                    drop.line,
                    f"role {drop.name!r} is both declared in {seen_roles[fold(drop.name)].path} "
                    "and listed in [[drop]]",
                )
            )
        if drop.kind == "USER" and fold(drop.name) in seen_users:
            findings.append(
                _finding(
                    "SEC002",
                    drop.path,
                    drop.line,
                    f"user {drop.name!r} is both declared in {seen_users[fold(drop.name)].path} "
                    "and listed in [[drop]]",
                )
            )

    seen_members: dict[tuple[str, str], RoleMember] = {}
    for rm in members:
        mkey = (fold(rm.role), fold(rm.member))
        if mkey in seen_members:
            findings.append(
                _finding(
                    "SEC002",
                    rm.path,
                    rm.line,
                    f"duplicate role membership {rm.member!r} in {rm.role!r}",
                )
            )
        else:
            seen_members[mkey] = rm
        if fold(rm.role) in dropped_names:
            findings.append(
                _finding(
                    "SEC002",
                    rm.path,
                    rm.line,
                    f"cannot add member {rm.member!r} to tombstoned role {rm.role!r}",
                )
            )
        if fold(rm.member) in dropped_names:
            findings.append(
                _finding(
                    "SEC002",
                    rm.path,
                    rm.line,
                    f"cannot add tombstoned principal {rm.member!r} to role {rm.role!r}",
                )
            )

    seen_perms: dict[tuple[str, str, str, str], PermissionRule] = {}
    for rule in perms:
        pkey = (
            fold(rule.principal),
            rule.scope,
            fold(rule.target or ""),
            _normalize_permission(rule.permission),
        )
        prev = seen_perms.get(pkey)
        if prev is not None:
            if prev.action == rule.action:
                findings.append(
                    _finding(
                        "SEC002",
                        rule.path,
                        rule.line,
                        f"duplicate {rule.action} {rule.permission} rule for principal {rule.principal!r}",
                    )
                )
            else:
                findings.append(
                    _finding(
                        "SEC002",
                        rule.path,
                        rule.line,
                        f"conflicting {prev.action} and {rule.action} rules for {rule.permission} "
                        f"on {rule.target or 'database'} for principal {rule.principal!r}",
                    )
                )
        else:
            seen_perms[pkey] = rule
        if rule.action in ("GRANT", "DENY") and fold(rule.principal) in dropped_names:
            findings.append(
                _finding(
                    "SEC002",
                    rule.path,
                    rule.line,
                    f"cannot {rule.action} {rule.permission} to tombstoned principal {rule.principal!r}",
                )
            )

    return findings


def read_security_files(
    files: Mapping[str, bytes],
    env_vars: Mapping[str, str] | None = None,
    *,
    env_name: str = "",
) -> tuple[SecuritySpec, list[SecurityFinding]]:
    """Parse and validate all ``schema/security/`` files in ``files``.

    When ``env_vars`` is None, placeholder names are validated against ``[A-Z][A-Z0-9_]*`` without
    failing unresolved references. When ``env_vars`` is provided, placeholders are substituted and
    resolved principal names are checked against all guardrails and conflict rules.
    """
    roles: list[SecurityRole] = []
    users: list[SecurityUser] = []
    members: list[RoleMember] = []
    perms: list[PermissionRule] = []
    drops: list[SecurityDrop] = []
    findings: list[SecurityFinding] = []

    for path in sorted(p for p in files if is_security_path(p)):
        parts = path.split("/")
        if len(parts) != 4 or parts[0] != "schema" or parts[1] != "security":
            findings.append(
                _finding(
                    "SEC001",
                    path,
                    1,
                    "security files must live under schema/security/roles/*.sql, "
                    "schema/security/users/*.sql or schema/security/grants/*.toml",
                )
            )
            continue
        subdir, filename = parts[2], parts[3]
        if subdir == "roles" and filename.endswith(".sql"):
            role, rf = _parse_role_file(path, files[path], env_vars, env_name)
            findings.extend(rf)
            if role is not None:
                roles.append(role)
        elif subdir == "users" and filename.endswith(".sql"):
            user, uf = _parse_user_file(path, files[path], env_vars, env_name)
            findings.extend(uf)
            if user is not None:
                users.append(user)
        elif subdir == "grants" and filename.endswith(".toml"):
            ms, ps, ds, gf = _parse_grants_file(path, files[path], env_vars, env_name)
            findings.extend(gf)
            members.extend(ms)
            perms.extend(ps)
            drops.extend(ds)
        else:
            findings.append(
                _finding(
                    "SEC001",
                    path,
                    1,
                    "unexpected security file location or extension; expected roles/*.sql, "
                    "users/*.sql or grants/*.toml",
                )
            )

    findings.extend(_check_spec_conflicts(roles, users, members, perms, drops))
    spec = SecuritySpec(
        roles=tuple(sorted(roles, key=lambda r: fold(r.name))),
        users=tuple(sorted(users, key=lambda u: fold(u.name))),
        role_members=tuple(sorted(members, key=lambda m: (fold(m.role), fold(m.member)))),
        permissions=tuple(
            sorted(
                perms,
                key=lambda p: (fold(p.principal), p.scope, fold(p.target or ""), p.action, p.permission),
            )
        ),
        drops=tuple(sorted(drops, key=lambda d: (d.kind, fold(d.name)))),
    )
    return spec, _sort_findings(findings)


def lint_security(
    files: Mapping[str, bytes],
    *,
    enabled: bool,
    env_vars_by_env: Mapping[str, Mapping[str, str]] | None = _EMPTY_ENV_VARS,
) -> list[SecurityFinding]:
    """Lint declarative security files under ``schema/security/``.

    - When ``enabled`` is False and any ``schema/security/`` file exists, emits ``SEC000``.
    - When ``enabled`` is True, validates syntax, guardrails, duplicate/conflicting rules
      (``SEC002``), env-var completeness across every configured environment (``ENV_VAR_MISSING``),
      post-resolution guardrails/conflicts, and ``prod`` env-var mismatch warnings
      (``ENV_VAR_MISMATCH``).
    """
    security_files = {p: b for p, b in files.items() if is_security_path(p)}
    if not enabled:
        return [
            _finding("SEC000", path, 1, "security files exist while [security] enabled is false")
            for path in sorted(security_files)
        ]

    envs = _EMPTY_ENV_VARS if env_vars_by_env is None else env_vars_by_env
    _, static_findings = read_security_files(security_files, env_vars=None)
    env_findings = validate_env_vars(security_files, envs)

    findings: list[SecurityFinding] = [*static_findings, *env_findings]
    static_keys = {(f.path, f.line, f.code) for f in findings}

    # Re-evaluate each environment after placeholder substitution to catch resolved-value
    # privilege escalations (e.g. a prod var resolving to 'dbo' or 'azsqlcd-*') or conflicts.
    for env_name, env_vars in sorted(envs.items()):
        _, resolved_findings = read_security_files(security_files, env_vars=env_vars, env_name=env_name)
        for item in resolved_findings:
            if item.code in ("ENV_VAR_MISSING", "ENV_VAR_INVALID"):
                continue  # already emitted by validate_env_vars
            if (item.path, item.line, item.code) in static_keys:
                continue  # already reported statically
            findings.append(
                _finding(
                    item.code,
                    item.path,
                    item.line,
                    f"in environment {env_name!r}: {item.message}",
                    severity=item.severity,
                )
            )

    deduped = list(dict.fromkeys(_sort_findings(findings)))
    return deduped


# ------------------------------------------------------------------ live catalog reads
_READ_SECURITY_ROLES = (
    "/* azsqlcd:read_security_roles */ SELECT r.[name], o.[name] "
    "FROM sys.database_principals AS r "
    "LEFT JOIN sys.database_principals AS o ON o.[principal_id] = r.[owning_principal_id] "
    "WHERE r.[type] = N'R' AND r.[is_fixed_role] = 0 AND r.[principal_id] > 0 "
    "AND r.[name] NOT IN (N'public', N'dbo', N'guest', N'INFORMATION_SCHEMA', N'sys') "
    "AND LOWER(r.[name]) NOT LIKE N'azsqlcd-%' "
    "ORDER BY r.[name];"
)

_READ_SECURITY_USERS = (
    "/* azsqlcd:read_security_users */ SELECT u.[name], RTRIM(u.[type]), u.[default_schema_name] "
    "FROM sys.database_principals AS u "
    "WHERE u.[type] IN (N'E', N'X') "
    "AND u.[name] NOT IN (N'dbo', N'guest', N'INFORMATION_SCHEMA', N'sys', N'public') "
    "AND LOWER(u.[name]) NOT LIKE N'azsqlcd-%' "
    "ORDER BY u.[name];"
)

_FORBIDDEN_ROLES_SQL = ", ".join(names.sql_literal(r) for r in sorted(FORBIDDEN_ROLES))
_READ_SECURITY_MEMBERS = (
    "/* azsqlcd:read_security_members */ SELECT r.[name], m.[name] "
    "FROM sys.database_role_members AS drm "
    "JOIN sys.database_principals AS r ON r.[principal_id] = drm.[role_principal_id] "
    "JOIN sys.database_principals AS m ON m.[principal_id] = drm.[member_principal_id] "
    f"WHERE r.[name] NOT IN ({_FORBIDDEN_ROLES_SQL}, "
    "N'public', N'dbo', N'guest', N'INFORMATION_SCHEMA', N'sys') "
    "AND m.[name] NOT IN (N'dbo', N'guest', N'INFORMATION_SCHEMA', N'sys', N'public') "
    "AND LOWER(r.[name]) NOT LIKE N'azsqlcd-%' "
    "AND LOWER(m.[name]) NOT LIKE N'azsqlcd-%' "
    "ORDER BY r.[name], m.[name];"
)

_READ_SECURITY_PERMISSIONS = (
    "/* azsqlcd:read_security_permissions */ SELECT "
    "CASE WHEN dp.[state] = N'D' THEN N'DENY' ELSE N'GRANT' END, "
    "dp.[permission_name], "
    "CASE dp.[class] WHEN 0 THEN N'database' WHEN 3 THEN N'schema' ELSE N'object' END, "
    "CASE dp.[class] WHEN 3 THEN sc.[name] WHEN 1 THEN os.[name] ELSE NULL END, "
    "CASE dp.[class] WHEN 1 THEN o.[name] ELSE NULL END, "
    "p.[name] "
    "FROM sys.database_permissions AS dp "
    "JOIN sys.database_principals AS p ON p.[principal_id] = dp.[grantee_principal_id] "
    "LEFT JOIN sys.schemas AS sc ON dp.[class] = 3 AND sc.[schema_id] = dp.[major_id] "
    "LEFT JOIN sys.objects AS o ON dp.[class] = 1 AND o.[object_id] = dp.[major_id] "
    "LEFT JOIN sys.schemas AS os ON os.[schema_id] = o.[schema_id] "
    "WHERE dp.[state] IN (N'G', N'W', N'D') "
    "AND dp.[class] IN (0, 1, 3) "
    "AND dp.[minor_id] = 0 "
    f"AND (dp.[class] <> 3 OR (sc.[name] IS NOT NULL AND sc.[name] <> {names.sql_literal(state.SCHEMA)})) "
    f"AND (dp.[class] <> 1 OR (o.[object_id] IS NOT NULL AND o.[is_ms_shipped] = 0 "
    f"AND os.[name] <> {names.sql_literal(state.SCHEMA)})) "
    "AND p.[name] NOT IN (N'dbo', N'guest', N'INFORMATION_SCHEMA', N'sys', N'public') "
    "AND p.[is_fixed_role] = 0 "
    "AND LOWER(p.[name]) NOT LIKE N'azsqlcd-%' "
    "ORDER BY p.[name], dp.[class], dp.[permission_name];"
)


def _normalize_live_action(raw: object) -> str:
    text = str(raw).strip().upper()
    return "DENY" if text in ("D", "DENY") else "GRANT"


def read_live_security(session: Session) -> LiveSecurity:
    """Read non-system, non-``azsqlcd-`` roles, external users, memberships and permissions."""
    live_roles: list[LiveRole] = []
    for row in state.rows(session, _READ_SECURITY_ROLES):
        name = str(row[0])
        owner = None if len(row) < 2 or row[1] is None else str(row[1])
        if _check_managed_principal(name, "live role") is not None:
            continue
        live_roles.append(LiveRole(name=name, owner=owner))

    live_users: list[LiveUser] = []
    for row in state.rows(session, _READ_SECURITY_USERS):
        name = str(row[0])
        ptype = str(row[1]).strip().upper() if len(row) >= 2 and row[1] is not None else "E"
        default_schema = None if len(row) < 3 or row[2] is None else str(row[2])
        if ptype not in ("E", "X"):
            continue
        if _check_managed_principal(name, "live user") is not None:
            continue
        live_users.append(LiveUser(name=name, principal_type=ptype, default_schema=default_schema))

    live_members: list[RoleMember] = []
    for role_raw, member_raw in state.rows(session, _READ_SECURITY_MEMBERS):
        role_name, member_name = str(role_raw), str(member_raw)
        if _check_role_target(role_name) is not None:
            continue
        if _check_managed_principal(member_name, "live member") is not None:
            continue
        live_members.append(RoleMember(role=role_name, member=member_name))

    live_perms: list[PermissionRule] = []
    for action_raw, perm_raw, scope_raw, schema_raw, obj_raw, principal_raw in state.rows(
        session, _READ_SECURITY_PERMISSIONS
    ):
        principal = str(principal_raw)
        if _check_managed_principal(principal, "live permission") is not None:
            continue
        action = _normalize_live_action(action_raw)
        permission = _normalize_permission(str(perm_raw))
        scope = fold(str(scope_raw).strip())
        if scope == "database":
            target: str | None = None
        elif scope == "schema":
            if schema_raw is None:
                continue
            target = names.quote(str(schema_raw))
        elif scope == "object":
            if schema_raw is None or obj_raw is None:
                continue
            target = names.qualified(str(schema_raw), str(obj_raw))
        else:
            continue
        live_perms.append(
            PermissionRule(
                action=action,
                permission=permission,
                scope=scope,
                target=target,
                principal=principal,
            )
        )

    return LiveSecurity(
        roles=tuple(sorted(live_roles, key=lambda r: fold(r.name))),
        users=tuple(sorted(live_users, key=lambda u: fold(u.name))),
        role_members=tuple(sorted(live_members, key=lambda m: (fold(m.role), fold(m.member)))),
        permissions=tuple(
            sorted(
                live_perms,
                key=lambda p: (fold(p.principal), p.scope, fold(p.target or ""), p.action, p.permission),
            )
        ),
    )


def read_module_grants(session: Session, module_keys: Iterable[str]) -> dict[str, list[dict[str, str]]]:
    """Read explicit ``GRANT``/``DENY`` permissions on modules about to be dropped (``DROP_MODULE``).

    Returns ``{module_key: [{"action": ..., "permission": ..., "principal": ...}, ...]}`` only for
    keys that currently carry at least one explicit permission. Sends no batch when ``module_keys``
    is empty.
    """
    unique_keys = sorted(set(module_keys))
    if not unique_keys:
        return {}
    found: dict[str, list[dict[str, str]]] = {}
    for chunk in batched(unique_keys, catalog.KEY_CHUNK):
        batch = (
            "/* azsqlcd:read_module_grants */ SELECT k.[requested_key], "
            "CASE WHEN dp.[state] = N'D' THEN N'DENY' ELSE N'GRANT' END, "
            "dp.[permission_name], p.[name] "
            f"FROM {catalog.object_source(list(chunk))} "
            "JOIN sys.database_permissions AS dp "
            "ON dp.[class] = 1 AND dp.[major_id] = k.[object_id] AND dp.[minor_id] = 0 "
            "JOIN sys.database_principals AS p ON p.[principal_id] = dp.[grantee_principal_id] "
            "WHERE dp.[state] IN (N'G', N'W', N'D') "
            "AND p.[name] NOT IN (N'dbo', N'sys', N'INFORMATION_SCHEMA') "
            "AND LOWER(p.[name]) NOT LIKE N'azsqlcd-%' "
            "ORDER BY k.[requested_key], p.[name], dp.[permission_name];"
        )
        for req_key, action_raw, perm_raw, principal_raw in state.rows(session, batch):
            principal = str(principal_raw)
            if _is_azsqlcd_principal(principal):
                continue
            found.setdefault(str(req_key), []).append(
                {
                    "action": _normalize_live_action(action_raw),
                    "permission": _normalize_permission(str(perm_raw)),
                    "principal": principal,
                }
            )
    return {
        key: sorted(items, key=lambda item: (fold(item["principal"]), item["action"], item["permission"]))
        for key, items in sorted(found.items())
    }


# ------------------------------------------------------------------ plan & emit
def _require_resolved(value: str, context: str) -> None:
    if _ANY_PLACEHOLDER.search(value):
        raise refused(
            "ENV_VAR_MISSING",
            f"{context}: unresolved placeholder in {value!r}; resolve environment variables before planning",
            value=value,
        )


def _enforce_spec_guardrails(spec: SecuritySpec) -> None:
    """Non-bypassable guardrail enforcement before emitting any security DDL."""
    for role in spec.roles:
        _require_resolved(role.name, "CREATE ROLE")
        sp = _check_sysname(role.name, "role name")
        if sp:
            raise refused("SEC001", f"CREATE ROLE: {sp}")
        guard = _check_managed_principal(role.name, "CREATE ROLE")
        if guard:
            raise refused("SECURITY_ESCALATION_FORBIDDEN", guard, principal=role.name)
        if role.authorization is not None:
            _require_resolved(role.authorization, "CREATE ROLE AUTHORIZATION")
            osp = _check_sysname(role.authorization, "AUTHORIZATION owner")
            if osp:
                raise refused("SEC001", f"CREATE ROLE AUTHORIZATION: {osp}")
            oguard = _check_role_owner(role.authorization)
            if oguard:
                raise refused("SECURITY_ESCALATION_FORBIDDEN", oguard, principal=role.authorization)

    for user in spec.users:
        _require_resolved(user.name, "CREATE USER")
        sp = _check_sysname(user.name, "user name")
        if sp:
            raise refused("SEC001", f"CREATE USER: {sp}")
        guard = _check_managed_principal(user.name, "CREATE USER")
        if guard:
            raise refused("SECURITY_ESCALATION_FORBIDDEN", guard, principal=user.name)
        if user.default_schema is not None:
            _require_resolved(user.default_schema, "CREATE USER DEFAULT_SCHEMA")
            ssp = _check_sysname(user.default_schema, "DEFAULT_SCHEMA")
            if ssp:
                raise refused("SEC001", f"CREATE USER DEFAULT_SCHEMA: {ssp}")

    for rm in spec.role_members:
        _require_resolved(rm.role, "ALTER ROLE")
        _require_resolved(rm.member, "ALTER ROLE MEMBER")
        for label, val in (("role", rm.role), ("member", rm.member)):
            sp = _check_sysname(val, label)
            if sp:
                raise refused("SEC001", f"role_member: {sp}")
        rguard = _check_role_target(rm.role)
        if rguard:
            raise refused("SECURITY_ESCALATION_FORBIDDEN", rguard, role=rm.role)
        mguard = _check_managed_principal(rm.member, "role_member")
        if mguard:
            raise refused("SECURITY_ESCALATION_FORBIDDEN", mguard, principal=rm.member)
        if fold(rm.role) == fold(rm.member):
            raise refused("SEC001", f"principal {rm.role!r} cannot be a member of itself")

    for rule in spec.permissions:
        if rule.action not in PERMISSION_ACTIONS:
            raise refused("SEC001", f"unknown permission action {rule.action!r}")
        if rule.scope not in PERMISSION_SCOPES:
            raise refused("SEC001", f"unknown permission scope {rule.scope!r}")
        _require_resolved(rule.permission, rule.action)
        _require_resolved(rule.principal, rule.action)
        if rule.target is not None:
            _require_resolved(rule.target, rule.action)
        perm_norm = _normalize_permission(rule.permission)
        pprob = _check_permission_name(perm_norm)
        if pprob:
            raise refused("SEC001", pprob)
        if rule.action == "GRANT" and _is_forbidden_permission(perm_norm):
            raise refused(
                "SECURITY_ESCALATION_FORBIDDEN",
                f"granting forbidden permission {perm_norm!r} is refused",
                permission=perm_norm,
            )
        sp = _check_sysname(rule.principal, "principal")
        if sp:
            raise refused("SEC001", f"{rule.action}: {sp}")
        pguard = _check_managed_principal(rule.principal, rule.action)
        if pguard:
            raise refused("SECURITY_ESCALATION_FORBIDDEN", pguard, principal=rule.principal)
        canonical_target, terr = _canonical_target(rule.scope, rule.target)
        if terr:
            raise refused("SEC001", terr)
        if rule.action == "GRANT":
            tschema = _target_schema_name(rule.scope, canonical_target)
            if tschema is not None and fold(tschema) == fold(state.SCHEMA):
                raise refused(
                    "SECURITY_ESCALATION_FORBIDDEN",
                    f"granting permissions on tool state schema {state.SCHEMA!r} is refused",
                )

    for drop in spec.drops:
        if drop.kind not in DROP_KINDS:
            raise refused("SEC001", f"unknown drop kind {drop.kind!r}")
        _require_resolved(drop.name, f"DROP {drop.kind}")
        sp = _check_sysname(drop.name, "drop name")
        if sp:
            raise refused("SEC001", f"DROP {drop.kind}: {sp}")
        dguard = _check_managed_principal(drop.name, f"DROP {drop.kind}")
        if dguard:
            raise refused("SECURITY_ESCALATION_FORBIDDEN", dguard, principal=drop.name)


def _norm_rule(rule: PermissionRule) -> tuple[str, str, str, str | None, str]:
    """Return ``(action, norm_permission, scope, canonical_target, principal)``."""
    canonical_target, err = _canonical_target(rule.scope, rule.target)
    if err is not None:
        raise refused("SEC001", err)
    return (
        rule.action,
        _normalize_permission(rule.permission),
        rule.scope,
        canonical_target,
        rule.principal,
    )


def _perm_key(
    scope: str, canonical_target: str | None, permission: str, principal: str
) -> tuple[str, str, str, str]:
    return (fold(principal), scope, fold(canonical_target or ""), _normalize_permission(permission))


def _perm_securable_sql(scope: str, canonical_target: str | None) -> str:
    if scope == "database":
        return ""
    if canonical_target is None:
        raise ValueError(f"permission scope {scope!r} requires a target")
    if scope == "schema":
        return f" ON SCHEMA::{canonical_target}"
    return f" ON OBJECT::{canonical_target}"


def _perm_label(rule: PermissionRule, canonical_target: str | None = None) -> str:
    target = rule.target if canonical_target is None else canonical_target
    scope_part = "DATABASE" if rule.scope == "database" else f"{rule.scope.upper()}::{target}"
    return f"{_normalize_permission(rule.permission)} ON {scope_part} -> {names.quote(rule.principal)}"


def security_plan_sha256(batches: Sequence[SecurityBatch]) -> str:
    """Deterministic 64-hex SHA-256 digest of a planned list of security batches."""
    payload = "\n".join(f"{b.kind}:{b.target}:{b.sql}" for b in batches)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def plan_security_batches(desired: SecuritySpec, live: LiveSecurity) -> list[SecurityBatch]:
    """Compute ordered, idempotent T-SQL batches to converge ``live`` toward ``desired``.

    Order:
      1. Create missing roles.
      2. Create missing external users (and update ``DEFAULT_SCHEMA`` if declared and changed).
      3. Add missing role members.
      4. Drop removed role members on managed/tombstoned roles and principals.
      5. Apply permissions: ``REVOKE``, then ``GRANT``, then ``DENY``.
      6. Drop tombstoned users.
      7. Drop tombstoned roles.

    Strictly idempotent: re-planning once ``live`` matches ``desired`` returns ``[]``.
    """
    _enforce_spec_guardrails(desired)

    live_roles = {fold(r.name): r for r in live.roles}
    live_users = {fold(u.name): u for u in live.users}
    live_members = {(fold(m.role), fold(m.member)): m for m in live.role_members}
    live_perms: dict[tuple[str, str, str, str], PermissionRule] = {}
    for lp in live.permissions:
        canonical_target, err = _canonical_target(lp.scope, lp.target)
        if err is not None:
            continue
        live_perms[_perm_key(lp.scope, canonical_target, lp.permission, lp.principal)] = PermissionRule(
            action=lp.action,
            permission=_normalize_permission(lp.permission),
            scope=lp.scope,
            target=canonical_target,
            principal=lp.principal,
        )

    batches: list[SecurityBatch] = []

    # 1. Create roles
    for role in sorted(desired.roles, key=lambda r: fold(r.name)):
        if fold(role.name) not in live_roles:
            auth_clause = f" AUTHORIZATION {names.quote(role.authorization)}" if role.authorization else ""
            sql = (
                f"IF DATABASE_PRINCIPAL_ID({names.sql_literal(role.name)}) IS NULL\n"
                f"    CREATE ROLE {names.quote(role.name)}{auth_clause};"
            )
            batches.append(SecurityBatch("create_role", role.name, sql))

    # 2. Create users (and converge explicit default_schema)
    for user in sorted(desired.users, key=lambda u: fold(u.name)):
        existing = live_users.get(fold(user.name))
        if existing is None:
            schema_clause = (
                f" WITH DEFAULT_SCHEMA = {names.quote(user.default_schema)}"
                if user.default_schema is not None
                else ""
            )
            sql = (
                f"IF DATABASE_PRINCIPAL_ID({names.sql_literal(user.name)}) IS NULL\n"
                f"    CREATE USER {names.quote(user.name)} FROM EXTERNAL PROVIDER{schema_clause};"
            )
            batches.append(SecurityBatch("create_user", user.name, sql))
        elif user.default_schema is not None and fold(existing.default_schema or "") != fold(
            user.default_schema
        ):
            sql = (
                f"ALTER USER {names.quote(user.name)} "
                f"WITH DEFAULT_SCHEMA = {names.quote(user.default_schema)};"
            )
            batches.append(SecurityBatch("alter_user", user.name, sql))

    # 3. Add role members
    desired_member_keys: set[tuple[str, str]] = set()
    for rm in sorted(desired.role_members, key=lambda m: (fold(m.role), fold(m.member))):
        mkey = (fold(rm.role), fold(rm.member))
        desired_member_keys.add(mkey)
        if mkey not in live_members:
            sql = (
                "IF NOT EXISTS (\n"
                "    SELECT 1 FROM sys.database_role_members\n"
                f"    WHERE [role_principal_id] = DATABASE_PRINCIPAL_ID({names.sql_literal(rm.role)})\n"
                f"      AND [member_principal_id] = DATABASE_PRINCIPAL_ID({names.sql_literal(rm.member)})\n"
                ")\n"
                f"    ALTER ROLE {names.quote(rm.role)} ADD MEMBER {names.quote(rm.member)};"
            )
            batches.append(SecurityBatch("add_member", f"{rm.role}:{rm.member}", sql))

    # 4. Drop removed role members on managed/tombstoned roles or principals
    managed_roles = {fold(r.name) for r in desired.roles}
    managed_users = {fold(u.name) for u in desired.users}
    dropped_roles = {fold(d.name) for d in desired.drops if d.kind == "ROLE"}
    dropped_users = {fold(d.name) for d in desired.drops if d.kind == "USER"}
    managed_or_dropped_roles = managed_roles | dropped_roles
    managed_or_dropped_principals = managed_roles | managed_users | dropped_roles | dropped_users

    for mkey in sorted(live_members):
        if mkey in desired_member_keys:
            continue
        rm = live_members[mkey]
        if (
            _check_role_target(rm.role) is not None
            or _check_managed_principal(rm.member, "drop_member") is not None
        ):
            continue
        if fold(rm.role) in managed_or_dropped_roles or fold(rm.member) in managed_or_dropped_principals:
            sql = (
                "IF EXISTS (\n"
                "    SELECT 1 FROM sys.database_role_members\n"
                f"    WHERE [role_principal_id] = DATABASE_PRINCIPAL_ID({names.sql_literal(rm.role)})\n"
                f"      AND [member_principal_id] = DATABASE_PRINCIPAL_ID({names.sql_literal(rm.member)})\n"
                ")\n"
                f"    ALTER ROLE {names.quote(rm.role)} DROP MEMBER {names.quote(rm.member)};"
            )
            batches.append(SecurityBatch("drop_member", f"{rm.role}:{rm.member}", sql))

    # 5. Revoke / Grant / Deny permissions
    normalized_rules = [_norm_rule(rule) for rule in desired.permissions]
    action_rank = {"REVOKE": 0, "GRANT": 1, "DENY": 2}
    normalized_rules.sort(key=lambda r: (action_rank[r[0]], fold(r[4]), r[2], fold(r[3] or ""), r[1]))
    for action, permission, scope, canonical_target, principal in normalized_rules:
        pkey = _perm_key(scope, canonical_target, permission, principal)
        current = live_perms.get(pkey)
        securable = _perm_securable_sql(scope, canonical_target)
        label = _perm_label(
            PermissionRule(action, permission, scope, canonical_target, principal),
            canonical_target,
        )
        if action == "REVOKE":
            if current is not None:
                sql = f"REVOKE {permission}{securable} FROM {names.quote(principal)};"
                batches.append(SecurityBatch("revoke", label, sql))
        elif action == "GRANT":
            if current is None or current.action != "GRANT":
                sql = f"GRANT {permission}{securable} TO {names.quote(principal)};"
                batches.append(SecurityBatch("grant", label, sql))
        elif action == "DENY":
            if current is None or current.action != "DENY":
                sql = f"DENY {permission}{securable} TO {names.quote(principal)};"
                batches.append(SecurityBatch("deny", label, sql))

    # 6. Drop tombstoned users
    for drop in sorted((d for d in desired.drops if d.kind == "USER"), key=lambda d: fold(d.name)):
        if fold(drop.name) in live_users:
            sql = (
                f"IF DATABASE_PRINCIPAL_ID({names.sql_literal(drop.name)}) IS NOT NULL\n"
                f"    DROP USER {names.quote(drop.name)};"
            )
            batches.append(SecurityBatch("drop_user", drop.name, sql))

    # 7. Drop tombstoned roles
    for drop in sorted((d for d in desired.drops if d.kind == "ROLE"), key=lambda d: fold(d.name)):
        if fold(drop.name) in live_roles:
            sql = (
                f"IF DATABASE_PRINCIPAL_ID({names.sql_literal(drop.name)}) IS NOT NULL\n"
                f"    DROP ROLE {names.quote(drop.name)};"
            )
            batches.append(SecurityBatch("drop_role", drop.name, sql))

    return batches


# ------------------------------------------------------------------ drift detection
def security_drift(desired: SecuritySpec, live: LiveSecurity) -> list[SecurityDriftItem]:
    """Compare desired security state against live catalog state.

    Reports missing/extra/changed roles, external users, role memberships on managed/tombstoned
    roles or principals, and missing/changed/extra permissions on managed principals.
    Implicit database ``GRANT CONNECT`` on users is ignored unless ``CONNECT`` is explicitly
    declared in ``desired.permissions``.
    """
    items: list[SecurityDriftItem] = []

    desired_roles = {fold(r.name): r for r in desired.roles}
    live_roles = {fold(r.name): r for r in live.roles}
    dropped_roles = {fold(d.name) for d in desired.drops if d.kind == "ROLE"}

    for key, role in sorted(desired_roles.items()):
        live_role = live_roles.get(key)
        if live_role is None:
            items.append(
                SecurityDriftItem(
                    "role",
                    "missing",
                    role.name,
                    f"role {names.quote(role.name)} is declared in git but absent in the database",
                )
            )
        elif role.authorization is not None and fold(live_role.owner or "") != fold(role.authorization):
            items.append(
                SecurityDriftItem(
                    "role",
                    "changed",
                    role.name,
                    f"role {names.quote(role.name)} owner is {live_role.owner!r}, "
                    f"expected {role.authorization!r}",
                )
            )
    for key, live_role in sorted(live_roles.items()):
        if key not in desired_roles:
            detail = (
                f"tombstoned role {names.quote(live_role.name)} still exists in the database"
                if key in dropped_roles
                else f"role {names.quote(live_role.name)} exists in the database but is not declared in git"
            )
            items.append(SecurityDriftItem("role", "extra", live_role.name, detail))

    desired_users = {fold(u.name): u for u in desired.users}
    live_users = {fold(u.name): u for u in live.users}
    dropped_users = {fold(d.name) for d in desired.drops if d.kind == "USER"}

    for key, user in sorted(desired_users.items()):
        live_user = live_users.get(key)
        if live_user is None:
            items.append(
                SecurityDriftItem(
                    "user",
                    "missing",
                    user.name,
                    f"external user {names.quote(user.name)} is declared in git but absent in the database",
                )
            )
        elif user.default_schema is not None and fold(live_user.default_schema or "") != fold(
            user.default_schema
        ):
            items.append(
                SecurityDriftItem(
                    "user",
                    "changed",
                    user.name,
                    f"user {names.quote(user.name)} default_schema is {live_user.default_schema!r}, "
                    f"expected {user.default_schema!r}",
                )
            )
    for key, live_user in sorted(live_users.items()):
        if key not in desired_users:
            detail = (
                f"tombstoned user {names.quote(live_user.name)} still exists in the database"
                if key in dropped_users
                else f"external user {names.quote(live_user.name)} exists in the database "
                "but is not declared in git"
            )
            items.append(SecurityDriftItem("user", "extra", live_user.name, detail))

    desired_members = {(fold(m.role), fold(m.member)): m for m in desired.role_members}
    live_members = {(fold(m.role), fold(m.member)): m for m in live.role_members}
    managed_or_dropped_roles = set(desired_roles) | dropped_roles
    managed_or_dropped_principals = set(desired_roles) | set(desired_users) | dropped_roles | dropped_users

    for mkey, rm in sorted(desired_members.items()):
        if mkey not in live_members:
            items.append(
                SecurityDriftItem(
                    "role_member",
                    "missing",
                    f"{rm.role}:{rm.member}",
                    f"principal {names.quote(rm.member)} is missing from role {names.quote(rm.role)}",
                )
            )
    for mkey, rm in sorted(live_members.items()):
        if mkey in desired_members:
            continue
        if fold(rm.role) in managed_or_dropped_roles or fold(rm.member) in managed_or_dropped_principals:
            items.append(
                SecurityDriftItem(
                    "role_member",
                    "extra",
                    f"{rm.role}:{rm.member}",
                    f"principal {names.quote(rm.member)} is an undeclared member of role "
                    f"{names.quote(rm.role)}",
                )
            )

    desired_perms: dict[tuple[str, str, str, str], PermissionRule] = {}
    for rule in desired.permissions:
        canonical_target, err = _canonical_target(rule.scope, rule.target)
        if err is not None:
            continue
        norm_rule = PermissionRule(
            action=rule.action,
            permission=_normalize_permission(rule.permission),
            scope=rule.scope,
            target=canonical_target,
            principal=rule.principal,
        )
        desired_perms[_perm_key(rule.scope, canonical_target, rule.permission, rule.principal)] = norm_rule

    live_perms: dict[tuple[str, str, str, str], PermissionRule] = {}
    for lp in live.permissions:
        canonical_target, err = _canonical_target(lp.scope, lp.target)
        if err is not None:
            continue
        norm_lp = PermissionRule(
            action=lp.action,
            permission=_normalize_permission(lp.permission),
            scope=lp.scope,
            target=canonical_target,
            principal=lp.principal,
        )
        live_perms[_perm_key(lp.scope, canonical_target, lp.permission, lp.principal)] = norm_lp

    managed_perm_principals = (
        set(desired_roles) | set(desired_users) | {fold(r.principal) for r in desired.permissions}
    )

    for pkey, rule in sorted(desired_perms.items()):
        live_rule = live_perms.get(pkey)
        label = _perm_label(rule, rule.target)
        if rule.action == "REVOKE":
            if live_rule is not None:
                items.append(
                    SecurityDriftItem(
                        "permission",
                        "extra",
                        label,
                        f"expected REVOKE, live database still has {live_rule.action}",
                    )
                )
        elif live_rule is None:
            items.append(
                SecurityDriftItem(
                    "permission",
                    "missing",
                    label,
                    f"expected {rule.action}, permission is absent in live database",
                )
            )
        elif live_rule.action != rule.action:
            items.append(
                SecurityDriftItem(
                    "permission",
                    "changed",
                    label,
                    f"expected {rule.action}, live database has {live_rule.action}",
                )
            )

    for pkey, live_rule in sorted(live_perms.items()):
        if pkey in desired_perms:
            continue
        if fold(live_rule.principal) not in managed_perm_principals:
            continue
        # SQL Server creates GRANT CONNECT on DATABASE automatically for every user.
        if (
            live_rule.scope == "database"
            and live_rule.action == "GRANT"
            and live_rule.permission == "CONNECT"
            and fold(live_rule.principal) in live_users
        ):
            continue
        items.append(
            SecurityDriftItem(
                "permission",
                "extra",
                _perm_label(live_rule, live_rule.target),
                f"live database has undeclared {live_rule.action}",
            )
        )

    return sorted(items, key=lambda item: (item.kind, item.status, fold(item.name), item.detail))


# ------------------------------------------------------------------ administrator setup script
_SECURITY_SETUP_HEADER = """\
-- azsqlcd security setup script. An administrator runs it once in the target database after
-- `azsqlcd setup-sql` has created schema azsqlcd and bound azsqlcd.meta.
-- It is safe to run again: every CREATE is behind a check and no db_owner, db_ddladmin,
-- CONTROL or direct table data access (SELECT/INSERT/UPDATE/DELETE) is granted.
-- Uses db_securityadmin + ALTER ANY USER so schema- and object-level GRANT/DENY/REVOKE work
-- on Azure SQL Database (database-level WITH GRANT OPTION fails with error 15151 on schema
-- and object grants, denies and revokes). Keep separate_identity mode in production so the
-- schema deploy identity never holds db_securityadmin."""


def _stop_batch(message: str) -> str:
    return (
        "BEGIN\n"
        f"    RAISERROR({names.sql_literal(message)}, 16, 1);\n"
        "    SET NOEXEC ON;  -- RAISERROR does not stop batches after GO; NOEXEC does\n"
        "END"
    )


def setup_security_sql(
    project: str,
    env: str,
    security_principal: str,
    *,
    mode: str = MODE_SEPARATE_IDENTITY,
) -> str:
    """Emit idempotent T-SQL creating and granting least-privilege rights for security deploys.

    Checks ``[azsqlcd].[meta]`` (project, state_version and environment) BEFORE creating any user
    or granting any permission. Adds the dedicated security principal to ``db_securityadmin`` and
    grants ``ALTER ANY USER`` so database-, schema- and object-scoped ``GRANT``/``DENY``/``REVOKE``
    and Entra user management work on Azure SQL Database without granting ``db_owner``,
    ``db_ddladmin``, ``CONTROL`` or direct table data access.

    ``security_principal`` may be either:
      - an Entra ID client ID GUID, which creates ``azsqlcd-<project>-<env>-security`` (or
        ``-deploy`` in ``shared_deploy_identity`` mode) via ``WITH SID = 0x..., TYPE = E``; or
      - an Entra ID display name, which creates that user via ``FROM EXTERNAL PROVIDER``.
    """
    if mode not in SECURITY_MODES:
        raise refused(
            "CONFIG_INVALID",
            f"security.mode must be one of: {', '.join(SECURITY_MODES)}",
            key="security.mode",
        )
    if env not in ENVIRONMENTS:
        raise refused(
            "CONFIG_INVALID",
            f"env must be one of: {', '.join(ENVIRONMENTS)}",
            key="env",
        )
    for field_name, value in (("project", project), ("security_principal", security_principal)):
        problem = _check_sysname(value, field_name)
        if problem:
            raise refused("CONFIG_INVALID", f"{field_name}: {problem}", key=field_name)

    suffix = "security" if mode == MODE_SEPARATE_IDENTITY else "deploy"
    default_user = f"{AZSQLCD_PRINCIPAL_PREFIX}{project}-{env}-{suffix}"
    if _utf16_units(default_user) > _MAX_SYSNAME_UNITS:
        raise refused(
            "CONFIG_INVALID",
            "project name is too long for the azsqlcd security database user name",
            key="project",
        )

    is_guid = bool(_GUID.fullmatch(security_principal))
    if is_guid:
        user_name = default_user
        sid_hex = "0x" + uuid.UUID(security_principal).bytes_le.hex().upper()
    else:
        if _is_builtin_principal(security_principal) or _is_builtin_fixed_role(security_principal):
            raise refused(
                "SECURITY_ESCALATION_FORBIDDEN",
                f"security_principal cannot be a built-in principal or fixed role: {security_principal!r}",
            )
        user_name = security_principal
        sid_hex = None

    quoted_user = names.quote(user_name)
    user_lit = names.sql_literal(user_name)
    meta_table = names.qualified(state.SCHEMA, "meta")
    schema_quoted = names.quote(state.SCHEMA)

    batches: list[str] = []

    def add(why: str, sql: str) -> None:
        batches.append(f"-- Why: {why}\n{sql}")

    add(
        "standard session settings for Azure SQL Database administration.",
        "SET ANSI_NULLS, QUOTED_IDENTIFIER, ANSI_PADDING, ANSI_WARNINGS, ARITHABORT, "
        "CONCAT_NULL_YIELDS_NULL ON;",
    )
    add("keep arithmetic behaviour consistent with azsqlcd setup-sql.", "SET NUMERIC_ROUNDABORT OFF;")
    add(
        "this script runs only on Azure SQL Database; elsewhere it changes nothing.",
        "IF CAST(SERVERPROPERTY(N'EngineEdition') AS int) <> 5\n"
        + _stop_batch("azsqlcd security setup: target is not Azure SQL Database. Nothing was changed.")
        + ";",
    )
    add(
        "schema azsqlcd and its meta binding must exist before any security user or grant is created.",
        f"IF OBJECT_ID({names.sql_literal(meta_table)}, N'U') IS NULL\n"
        f"   OR NOT EXISTS (SELECT 1 FROM {meta_table} WHERE [id] = 1)\n"
        + _stop_batch(
            "azsqlcd security setup: azsqlcd.meta is missing. Run `azsqlcd setup-sql` first. "
            "No user was created and no right was granted."
        )
        + ";",
    )
    add(
        "state of another project or state version is never touched.",
        f"IF EXISTS (SELECT 1 FROM {meta_table}\n"
        f"           WHERE [project] <> {names.sql_literal(project)} {_EXACT} "
        f"OR [state_version] <> {state.STATE_VERSION})\n"
        + _stop_batch(
            "azsqlcd security setup: this database belongs to another project or state version. "
            "No user was created and no right was granted."
        )
        + ";",
    )
    add(
        "a database bound to another environment is never given the security principal of this one.",
        f"IF EXISTS (SELECT 1 FROM {meta_table}\n"
        f"           WHERE [environment] <> {names.sql_literal(env)} {_EXACT})\n"
        + _stop_batch(
            "azsqlcd security setup: this database is bound to another environment. "
            "No user was created and no right was granted."
        )
        + ";",
    )

    if sid_hex is not None:
        add(
            "create the external security principal bound to its exact client ID SID.",
            f"IF EXISTS (SELECT 1 FROM sys.database_principals\n"
            f"           WHERE [name] = {user_lit} AND ([sid] IS NULL OR [sid] <> {sid_hex}))\n"
            + _stop_batch(
                "azsqlcd security setup: the security principal name is taken by another SID. "
                "No right was granted."
            )
            + f"\nELSE IF DATABASE_PRINCIPAL_ID({user_lit}) IS NULL\n"
            f"    CREATE USER {quoted_user} WITH SID = {sid_hex}, TYPE = E;",
        )
    else:
        add(
            "create the external security principal from Microsoft Entra ID if absent.",
            f"IF DATABASE_PRINCIPAL_ID({user_lit}) IS NULL\n"
            f"    CREATE USER {quoted_user} FROM EXTERNAL PROVIDER;",
        )

    add(
        "manage custom database roles, role memberships, and GRANT/DENY/REVOKE across database, "
        "schema and object scopes without db_owner, db_ddladmin, CONTROL or direct table data access.",
        f"ALTER ROLE [db_securityadmin] ADD MEMBER {quoted_user};",
    )
    add(
        "manage Entra ID / Managed Identity database users without db_owner "
        "(db_securityadmin does not include ALTER ANY USER).",
        f"GRANT ALTER ANY USER TO {quoted_user};",
    )
    add(
        "read catalog metadata of principals, schemas and objects.",
        f"GRANT VIEW DEFINITION TO {quoted_user};",
    )
    add(
        "read database state views required by azsqlcd.",
        f"GRANT VIEW DATABASE STATE TO {quoted_user};",
    )
    add(
        "read and write azsqlcd run, step and object rows (no DELETE).",
        f"GRANT SELECT, INSERT, UPDATE ON SCHEMA::{schema_quoted} TO {quoted_user};",
    )
    add("restore normal execution after any earlier guard.", "SET NOEXEC OFF;")

    return _SECURITY_SETUP_HEADER + "\n" + "\nGO\n".join(batches) + "\nGO\n"
