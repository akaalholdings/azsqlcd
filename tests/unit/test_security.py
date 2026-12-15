"""Unit tests for opt-in declarative database security management (azsqlcd.security).

Covers declarative SQL/TOML parsing, non-bypassable privilege-escalation guardrails, env-var
placeholder resolution and cross-environment validation, FakeSession catalog reads (including
DROP_MODULE grant visibility), idempotent batch planning, drift detection, and setup-security-sql.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from azsqlcd import lex, names, security
from azsqlcd.errors import Exit, ToolError
from azsqlcd.security import (
    BUILTIN_PRINCIPALS,
    FORBIDDEN_PERMISSIONS,
    FORBIDDEN_ROLES,
    LiveRole,
    LiveSecurity,
    LiveUser,
    PermissionRule,
    RoleMember,
    SecurityDrop,
    SecurityRole,
    SecuritySpec,
    SecurityUser,
    is_security_path,
    lint_security,
    plan_security_batches,
    read_live_security,
    read_module_grants,
    read_security_files,
    resolve_env_vars,
    security_drift,
    setup_security_sql,
    validate_env_vars,
)
from support.fake_session import FakeSession

SECURITY_CLIENT_ID = "6F9619FF-8B86-D011-B42D-00C04FC964FF"
WRITES = frozenset("INSERT UPDATE DELETE MERGE EXEC EXECUTE CREATE ALTER DROP GRANT DENY REVOKE".split())


def _words(sql: str) -> list[str]:
    return [t.text.upper() for t in lex.significant(lex.tokenize(sql)) if t.kind == "word"]


def _batches(script: str) -> list[str]:
    return [b.text for b in lex.split_batches(script)]


# ------------------------------------------------------------------ path & layout
def test_is_security_path_identifies_security_tree_only():
    assert is_security_path("schema/security/roles/app_reader.sql")
    assert is_security_path("schema/security/users/entraid_analysts.sql")
    assert is_security_path("schema/security/grants/sales.toml")
    assert not is_security_path("schema/tables/sales.Orders.sql")
    assert not is_security_path("schema/procedures/sales.usp_list.sql")
    assert not is_security_path("azsqlcd.toml")


def test_invalid_security_paths_and_encoding_emit_findings():
    files = {
        "schema/security/other/bad.sql": b"CREATE ROLE [x];",
        "schema/security/roles/nested/app.sql": b"CREATE ROLE [x];",
        "schema/security/roles/wrong_ext.toml": b"",
        "schema/security/grants/wrong_ext.sql": b"",
        "schema/security/roles/CON.sql": b"CREATE ROLE [app_reader];",
        "schema/security/users/bad_utf8.sql": b"\xff\xfe",
        "schema/security/users/control_char.sql": b"CREATE USER [app]\x07 FROM EXTERNAL PROVIDER;",
    }
    spec, findings = read_security_files(files)
    by_path = {f.path: f.code for f in findings}
    assert by_path["schema/security/other/bad.sql"] == "SEC001"
    assert by_path["schema/security/roles/nested/app.sql"] == "SEC001"
    assert by_path["schema/security/roles/wrong_ext.toml"] == "SEC001"
    assert by_path["schema/security/grants/wrong_ext.sql"] == "SEC001"
    assert by_path["schema/security/roles/CON.sql"] == "FILE_INVALID"
    assert by_path["schema/security/users/bad_utf8.sql"] == "FILE_INVALID"
    assert by_path["schema/security/users/control_char.sql"] == "FILE_INVALID"
    assert spec.users == ()


# ------------------------------------------------------------------ valid parsing
def test_read_security_files_parses_valid_roles_users_grants_and_drops():
    files = {
        "schema/security/roles/app_reader.sql": (
            "\ufeff-- Read-only role for sales reporting\nCREATE ROLE [app_reader] AUTHORIZATION [dbo];\n"
        ).encode("utf-8"),
        "schema/security/roles/app_writer.sql": b"CREATE ROLE app_writer;",
        "schema/security/users/analysts.sql": (
            b"CREATE USER [${AZSQLCD_VAR_ANALYSTS_GROUP}] FROM EXTERNAL PROVIDER "
            b"WITH DEFAULT_SCHEMA = [sales];\n"
        ),
        "schema/security/users/service_mi.sql": (
            b"-- Comment mentioning WITH PASSWORD = 'ignored' is ignored by lexer\n"
            b"CREATE USER [mi-sales-worker] FROM EXTERNAL PROVIDER;\n"
        ),
        "schema/security/grants/sales.toml": b"""
[[role_member]]
role = "app_reader"
member = "${AZSQLCD_VAR_ANALYSTS_GROUP}"

[[role_member]]
role = "db_datareader"
member = "app_reader"

[[grant]]
permission = "select"
principal = "app_reader"
scope = "schema"
target = "sales"

[[grant]]
permission = "EXECUTE"
principal = "app_reader"
scope = "object"
target = "[sales].[usp_list_orders]"

[[grant]]
permission = "SHOWPLAN"
principal = "app_reader"

[[deny]]
permission = "DELETE"
principal = "app_reader"
scope = "schema"
target = "[sales]"

[[revoke]]
permission = "INSERT"
principal = "mi-sales-worker"
scope = "object"
target = "sales.Orders"

[[drop]]
kind = "user"
name = "legacy_reader"
reason = "Replaced by Entra ID group"

[[drop]]
kind = "ROLE"
name = "legacy_role"
reason = "Retired in v2"
""",
        # Non-security files are ignored.
        "schema/tables/sales.Orders.sql": b"CREATE TABLE [sales].[Orders] ([Id] int NOT NULL);",
    }
    # Without env_vars: validates placeholder syntax without failing unresolved vars.
    unresolved_spec, unresolved_findings = read_security_files(files, env_vars=None)
    assert unresolved_findings == []
    assert [r.name for r in unresolved_spec.roles] == ["app_reader", "app_writer"]
    assert unresolved_spec.roles[0].authorization == "dbo"
    assert [u.name for u in unresolved_spec.users] == ["${AZSQLCD_VAR_ANALYSTS_GROUP}", "mi-sales-worker"]

    # With env_vars: resolves placeholders cleanly.
    spec, findings = read_security_files(
        files,
        env_vars={"ANALYSTS_GROUP": "entraid_analysts_prod"},
        env_name="prod",
    )
    assert findings == []
    assert [u.name for u in spec.users] == ["entraid_analysts_prod", "mi-sales-worker"]
    assert spec.users[0].default_schema == "sales"
    assert len(spec.role_members) == 2
    assert (
        RoleMember(
            role="app_reader",
            member="entraid_analysts_prod",
            path="schema/security/grants/sales.toml",
            line=2,
        )
        in spec.role_members
    )
    assert any(
        p.action == "GRANT" and p.permission == "SELECT" and p.scope == "schema" and p.target == "[sales]"
        for p in spec.permissions
    )
    assert any(
        p.action == "GRANT"
        and p.permission == "EXECUTE"
        and p.scope == "object"
        and p.target == "[sales].[usp_list_orders]"
        for p in spec.permissions
    )
    assert any(
        p.action == "GRANT" and p.permission == "SHOWPLAN" and p.scope == "database" and p.target is None
        for p in spec.permissions
    )
    assert any(p.action == "DENY" and p.permission == "DELETE" for p in spec.permissions)
    assert any(
        p.action == "REVOKE" and p.permission == "INSERT" and p.target == "[sales].[Orders]"
        for p in spec.permissions
    )
    assert [(d.kind, d.name) for d in spec.drops] == [("ROLE", "legacy_role"), ("USER", "legacy_reader")]


def test_invalid_role_user_and_grants_syntax_reported():
    files = {
        "schema/security/roles/empty.sql": b"   -- only comment\n",
        "schema/security/roles/two_batches.sql": b"CREATE ROLE [r1];\nGO\nCREATE ROLE [r2];\n",
        "schema/security/roles/extra_stmt.sql": b"CREATE ROLE [r3]; GRANT SELECT TO [r3];",
        "schema/security/users/wrong_provider.sql": b"CREATE USER [u1] WITH SID = 0x01, TYPE = S;",
        "schema/security/grants/bad.toml": b"""
[[grant]]
permission = "SELECT"
principal = "app_reader"
scope = "database"
target = "[sales]"

[[grant]]
permission = "SELECT"
principal = "app_reader"
scope = "object"
target = "[Orders]"

[[grant]]
permission = "SELECT WITH GRANT OPTION"
principal = "app_reader"

[[role_member]]
role = "app_reader"
member = "app_reader"

[[drop]]
kind = "USER"
name = "old_user"
reason = "   "
""",
    }
    _, findings = read_security_files(files)
    codes_by_path: dict[str, list[str]] = {}
    for f in findings:
        codes_by_path.setdefault(f.path, []).append(f.code)
    assert codes_by_path["schema/security/roles/empty.sql"] == ["SEC001"]
    assert codes_by_path["schema/security/roles/two_batches.sql"] == ["SEC001"]
    assert codes_by_path["schema/security/roles/extra_stmt.sql"] == ["SEC001"]
    assert codes_by_path["schema/security/users/wrong_provider.sql"] == ["SEC001"]
    assert len(codes_by_path["schema/security/grants/bad.toml"]) == 5
    assert set(codes_by_path["schema/security/grants/bad.toml"]) == {"SEC001"}


# ------------------------------------------------------------------ negative security tests
@pytest.mark.parametrize(
    "sql",
    [
        "CREATE USER [app_sql] WITH PASSWORD = 'NotARealPassword123!';",
        "CREATE USER [app_sql] WITH SECRET = 'NotARealSecret123!';",
        "CREATE USER [app_nologin] WITHOUT LOGIN;",
        "CREATE USER [app_login] FOR LOGIN [sql_app];",
        "CREATE USER [app_login] FROM LOGIN [sql_app];",
        "CREATE USER [app_sql] WITH PASSWORD = 'unterminated",
    ],
)
def test_password_and_sql_login_user_syntax_hard_refused(sql: str):
    files = {"schema/security/users/bad.sql": sql.encode("utf-8")}
    findings = lint_security(files, enabled=True)
    assert any(f.code == "SECURITY_PASSWORD_FORBIDDEN" and f.severity == "error" for f in findings)
    # Secret value itself must never appear in any finding message.
    for f in findings:
        assert "NotARealPassword123!" not in f.message
        assert "NotARealSecret123!" not in f.message


def test_secret_key_in_grants_toml_refused():
    files = {
        "schema/security/grants/bad.toml": b"""
[[grant]]
permission = "SELECT"
principal = "app_reader"
password = "NeverCommitPasswords"
""",
    }
    findings = lint_security(files, enabled=True)
    assert any(f.code == "SECRET_LITERAL" and f.severity == "error" for f in findings)
    assert all("NeverCommitPasswords" not in f.message for f in findings)


@pytest.mark.parametrize("role", sorted(FORBIDDEN_ROLES))
def test_forbidden_roles_refused_in_lint_and_planner(role: str):
    # Case-insensitive check in role_member, CREATE ROLE, and drop.
    mixed = role.upper() if role == "db_owner" else role.title()
    files = {
        "schema/security/roles/bad.sql": f"CREATE ROLE [{mixed}];".encode(),
        "schema/security/grants/bad.toml": (
            f'[[role_member]]\nrole = "{mixed}"\nmember = "app_reader"\n\n'
            f'[[drop]]\nkind = "ROLE"\nname = "{mixed}"\nreason = "test"\n'
        ).encode(),
    }
    findings = lint_security(files, enabled=True)
    esc = [f for f in findings if f.code == "SECURITY_ESCALATION_FORBIDDEN"]
    assert len(esc) == 3

    # Non-bypassable in plan_security_batches even when SecuritySpec is constructed directly.
    with pytest.raises(ToolError) as exc_info:
        plan_security_batches(SecuritySpec(role_members=(RoleMember(mixed, "app_reader"),)), LiveSecurity())
    assert exc_info.value.exit_code is Exit.REFUSED
    assert exc_info.value.reason_code == "SECURITY_ESCALATION_FORBIDDEN"


def test_builtin_datareader_cannot_be_created_or_dropped_but_accepts_members():
    bad_files = {
        "schema/security/roles/bad.sql": b"CREATE ROLE [db_datareader];",
        "schema/security/grants/drop.toml": (
            b'[[drop]]\nkind = "ROLE"\nname = "db_datawriter"\nreason = "nope"\n'
        ),
    }
    findings = lint_security(bad_files, enabled=True)
    assert [f.code for f in findings] == ["SECURITY_ESCALATION_FORBIDDEN", "SECURITY_ESCALATION_FORBIDDEN"]

    ok_files = {
        "schema/security/grants/ok.toml": (
            b'[[role_member]]\nrole = "db_datareader"\nmember = "app_reader"\n'
        ),
    }
    assert lint_security(ok_files, enabled=True) == []


@pytest.mark.parametrize("perm", sorted(FORBIDDEN_PERMISSIONS))
def test_forbidden_permissions_refused_case_and_whitespace_normalized(perm: str):
    # Inject mixed case and extra spaces/tabs.
    mangled = "  " + " \t ".join(part.lower() for part in perm.split()) + "  "
    files = {
        "schema/security/grants/escalate.toml": (
            f'[[grant]]\npermission = "{mangled}"\nprincipal = "app_reader"\n'
        ).encode(),
    }
    findings = lint_security(files, enabled=True)
    assert [f.code for f in findings] == ["SECURITY_ESCALATION_FORBIDDEN"]

    # Non-bypassable in planner as well.
    with pytest.raises(ToolError) as exc_info:
        plan_security_batches(
            SecuritySpec(permissions=(PermissionRule("GRANT", mangled, "database", None, "app_reader"),)),
            LiveSecurity(),
        )
    assert exc_info.value.exit_code is Exit.REFUSED
    assert exc_info.value.reason_code == "SECURITY_ESCALATION_FORBIDDEN"


def test_grant_on_azsqlcd_state_schema_refused():
    files = {
        "schema/security/grants/state_tamper.toml": b"""
[[grant]]
permission = "UPDATE"
principal = "app_reader"
scope = "schema"
target = "[azsqlcd]"
""",
    }
    findings = lint_security(files, enabled=True)
    assert [f.code for f in findings] == ["SECURITY_ESCALATION_FORBIDDEN"]


@pytest.mark.parametrize(
    "principal",
    [
        "azsqlcd-sales-prod-deploy",
        "AZSQLCD-sales-dev-plan",
        "azsqlcd-sales-prod-security",
        *sorted(BUILTIN_PRINCIPALS),
        "DBO",
        "Public",
    ],
)
def test_azsqlcd_and_builtin_principals_refused(principal: str):
    files = {
        "schema/security/users/bad.sql": f"CREATE USER [{principal}] FROM EXTERNAL PROVIDER;".encode(),
        "schema/security/grants/bad.toml": (
            f'[[grant]]\npermission = "SELECT"\nprincipal = "{principal}"\n'
            'scope = "schema"\ntarget = "[sales]"\n'
        ).encode(),
    }
    findings = lint_security(files, enabled=True)
    assert len(findings) >= 2
    assert all(f.code == "SECURITY_ESCALATION_FORBIDDEN" for f in findings)

    with pytest.raises(ToolError) as exc_info:
        plan_security_batches(SecuritySpec(users=(SecurityUser(principal),)), LiveSecurity())
    assert exc_info.value.reason_code == "SECURITY_ESCALATION_FORBIDDEN"


# ------------------------------------------------------------------ opt-in gate, conflicts & env vars
def test_lint_security_disabled_gate_emits_sec000():
    files = {
        "schema/tables/sales.Orders.sql": b"CREATE TABLE [sales].[Orders] ([Id] int NOT NULL);",
    }
    assert lint_security(files, enabled=False) == []

    files["schema/security/roles/app_reader.sql"] = b"CREATE ROLE [app_reader];"
    findings = lint_security(files, enabled=False)
    assert len(findings) == 1
    assert findings[0].code == "SEC000"
    assert findings[0].severity == "error"
    assert findings[0].path == "schema/security/roles/app_reader.sql"


def test_duplicate_and_conflicting_rules_emit_sec002():
    files = {
        "schema/security/roles/r1.sql": b"CREATE ROLE [app_reader];",
        "schema/security/roles/r2.sql": b"CREATE ROLE [APP_READER];",
        "schema/security/users/u1.sql": b"CREATE USER [entraid_analysts] FROM EXTERNAL PROVIDER;",
        "schema/security/grants/conflict.toml": b"""
[[grant]]
permission = "SELECT"
principal = "app_reader"
scope = "schema"
target = "[sales]"

[[deny]]
permission = "SELECT"
principal = "app_reader"
scope = "schema"
target = "sales"

[[grant]]
permission = "EXECUTE"
principal = "app_reader"
scope = "object"
target = "[sales].[usp_list]"

[[grant]]
permission = "EXECUTE"
principal = "APP_READER"
scope = "object"
target = "sales.usp_list"

[[drop]]
kind = "USER"
name = "entraid_analysts"
reason = "Conflicting tombstone"
""",
    }
    findings = lint_security(files, enabled=True)
    sec002 = [f for f in findings if f.code == "SEC002"]
    assert len(sec002) == 4  # dup role, grant+deny conflict, dup grant, user declared+dropped


def test_resolve_env_vars_and_validate_env_vars_and_prod_mismatch():
    assert (
        resolve_env_vars("${AZSQLCD_VAR_ANALYSTS}", {"ANALYSTS": "entraid_sales_prod"}, "prod")
        == "entraid_sales_prod"
    )
    assert (
        resolve_env_vars(
            "grp-${AZSQLCD_VAR_TEAM}",
            {"AZSQLCD_VAR_TEAM": "sales_readers"},
            "dev",
        )
        == "grp-sales_readers"
    )

    with pytest.raises(ToolError) as exc_missing:
        resolve_env_vars("${AZSQLCD_VAR_MISSING_ONE}", {"OTHER": "x"}, "prod")
    assert exc_missing.value.exit_code is Exit.REFUSED
    assert exc_missing.value.reason_code == "ENV_VAR_MISSING"

    with pytest.raises(ToolError) as exc_invalid:
        resolve_env_vars("${AZSQLCD_VAR_bad_lower}", {}, "dev")
    assert exc_invalid.value.reason_code == "ENV_VAR_INVALID"

    files = {
        "schema/security/users/analysts.sql": (
            b"-- Comment placeholder ${AZSQLCD_VAR_COMMENT_ONLY} must be ignored\n"
            b"CREATE USER [${AZSQLCD_VAR_ANALYSTS}] FROM EXTERNAL PROVIDER;\n"
        ),
        "schema/security/grants/sales.toml": (
            b"# Comment ${AZSQLCD_VAR_TOML_COMMENT} must be ignored\n"
            b'[[role_member]]\nrole = "app_reader"\nmember = "${AZSQLCD_VAR_ANALYSTS}"\n'
        ),
    }
    # Missing in prod, present in dev.
    missing_findings = validate_env_vars(files, {"dev": {"ANALYSTS": "entraid-sales-dev"}, "prod": {}})
    assert any(f.code == "ENV_VAR_MISSING" and "prod" in f.message for f in missing_findings)
    assert all("COMMENT_ONLY" not in f.message and "TOML_COMMENT" not in f.message for f in missing_findings)

    # Prod var containing 'dev' / 'test' / 'sandbox' emits ENV_VAR_MISMATCH warning.
    mismatch_findings = lint_security(
        files,
        enabled=True,
        env_vars_by_env={
            "dev": {"ANALYSTS": "entraid-sales-dev"},
            "prod": {"ANALYSTS": "entraid-sales-dev-readers"},
        },
    )
    assert len(mismatch_findings) == 1
    assert mismatch_findings[0].code == "ENV_VAR_MISMATCH"
    assert mismatch_findings[0].severity == "warning"

    # Non-token substring ('devices') in prod does NOT warn.
    clean_findings = lint_security(
        files,
        enabled=True,
        env_vars_by_env={
            "dev": {"ANALYSTS": "entraid-sales-dev"},
            "prod": {"ANALYSTS": "entraid-devices-prod"},
        },
    )
    assert clean_findings == []

    # Post-resolution guardrail: var resolves to protected principal 'dbo' in prod.
    resolved_esc = lint_security(
        files,
        enabled=True,
        env_vars_by_env={
            "dev": {"ANALYSTS": "entraid-sales-dev"},
            "prod": {"ANALYSTS": "dbo"},
        },
    )
    assert any(f.code == "SECURITY_ESCALATION_FORBIDDEN" and "prod" in f.message for f in resolved_esc)


def test_invalid_placeholder_name_rejected_when_env_vars_none():
    files = {
        "schema/security/users/bad_var.sql": (
            b"CREATE USER [${AZSQLCD_VAR_lowercase}] FROM EXTERNAL PROVIDER;"
        ),
    }
    _, findings = read_security_files(files, env_vars=None)
    assert [f.code for f in findings] == ["ENV_VAR_INVALID"]


# ------------------------------------------------------------------ FakeSession catalog reads
def test_read_live_security_reads_four_tagged_batches_and_filters_system_principals():
    db = FakeSession()
    db.respond(
        "azsqlcd:read_security_roles",
        [[("app_reader", "dbo"), ("azsqlcd-sales-prod-deploy", "dbo"), ("db_owner", "dbo")]],
    )
    db.respond(
        "azsqlcd:read_security_users",
        [
            [
                ("entraid_analysts", "X", "sales"),
                ("mi-sales-worker", "E", "dbo"),
                ("sql_legacy", "S", "dbo"),
                ("azsqlcd-sales-prod-security", "E", "dbo"),
            ]
        ],
    )
    db.respond(
        "azsqlcd:read_security_members",
        [
            [
                ("app_reader", "entraid_analysts"),
                ("db_datareader", "app_reader"),
                ("db_owner", "entraid_analysts"),
                ("app_reader", "azsqlcd-sales-prod-deploy"),
            ]
        ],
    )
    db.respond(
        "azsqlcd:read_security_permissions",
        [
            [
                ("GRANT", "SELECT", "schema", "sales", None, "app_reader"),
                ("GRANT_WITH_GRANT_OPTION", "EXECUTE", "object", "sales", "usp_list", "app_reader"),
                ("DENY", "DELETE", "schema", "sales", None, "app_reader"),
                ("GRANT", "SHOWPLAN", "database", None, None, "mi-sales-worker"),
                ("GRANT", "SELECT", "schema", "sales", None, "dbo"),
            ]
        ],
    )

    live = read_live_security(db)
    assert len(db.batches) == 4
    db.assert_order(
        "azsqlcd:read_security_roles",
        "azsqlcd:read_security_users",
        "azsqlcd:read_security_members",
        "azsqlcd:read_security_permissions",
    )
    # Every batch is read-only SELECT.
    for batch in db.batches:
        batch_words = set(_words(batch))
        assert "SELECT" in batch_words
        assert not (batch_words & WRITES)

    assert live.roles == (LiveRole("app_reader", "dbo"),)
    assert live.users == (
        LiveUser("entraid_analysts", "X", "sales"),
        LiveUser("mi-sales-worker", "E", "dbo"),
    )
    assert live.role_members == (
        RoleMember("app_reader", "entraid_analysts"),
        RoleMember("db_datareader", "app_reader"),
    )
    assert live.permissions == (
        PermissionRule("GRANT", "EXECUTE", "object", "[sales].[usp_list]", "app_reader"),
        PermissionRule("DENY", "DELETE", "schema", "[sales]", "app_reader"),
        PermissionRule("GRANT", "SELECT", "schema", "[sales]", "app_reader"),
        PermissionRule("GRANT", "SHOWPLAN", "database", None, "mi-sales-worker"),
    )


def test_read_module_grants_visibility_for_drop_module():
    empty_db = FakeSession()
    assert read_module_grants(empty_db, []) == {}
    assert empty_db.batches == []

    proc = names.object_key("PROCEDURE", "sales", "usp_list_orders")
    view = names.object_key("VIEW", "sales", "vw_open_orders")
    db = FakeSession()
    db.respond(
        "azsqlcd:read_module_grants",
        [
            [
                (proc, "GRANT", "EXECUTE", "app_reader"),
                (proc, "DENY", "VIEW DEFINITION", "entraid_analysts"),
                (proc, "GRANT", "EXECUTE", "azsqlcd-sales-prod-deploy"),
            ]
        ],
    )
    grants = read_module_grants(db, [view, proc, proc])
    assert len(db.batches) == 1
    assert "azsqlcd:read_module_grants" in db.batches[0]
    assert not (set(_words(db.batches[0])) & WRITES)
    assert grants == {
        proc: [
            {"action": "GRANT", "permission": "EXECUTE", "principal": "app_reader"},
            {"action": "DENY", "permission": "VIEW DEFINITION", "principal": "entraid_analysts"},
        ]
    }
    assert view not in grants


# ------------------------------------------------------------------ plan_security_batches & idempotency
def test_plan_security_batches_ordering_and_strict_idempotency():
    desired = SecuritySpec(
        roles=(SecurityRole("app_reader", authorization="dbo"),),
        users=(
            SecurityUser("entraid_analysts", default_schema="sales"),
            SecurityUser("mi-sales-worker", default_schema="reporting"),
        ),
        role_members=(
            RoleMember("app_reader", "entraid_analysts"),
            RoleMember("db_datareader", "app_reader"),
        ),
        permissions=(
            PermissionRule("REVOKE", "INSERT", "object", "[sales].[Orders]", "mi-sales-worker"),
            PermissionRule("GRANT", "SELECT", "schema", "[sales]", "app_reader"),
            PermissionRule("DENY", "DELETE", "schema", "[sales]", "app_reader"),
        ),
        drops=(
            SecurityDrop("USER", "legacy_user", reason="Retired"),
            SecurityDrop("ROLE", "legacy_role", reason="Retired"),
        ),
    )
    live = LiveSecurity(
        roles=(LiveRole("legacy_role", "dbo"),),
        users=(
            LiveUser("mi-sales-worker", "E", "dbo"),  # default_schema differs -> alter_user
            LiveUser("legacy_user", "E", "dbo"),
        ),
        role_members=(
            RoleMember("legacy_role", "legacy_user"),  # dropped before DROP ROLE
            RoleMember("db_datareader", "unmanaged_dba"),  # unmanaged -> untouched!
        ),
        permissions=(
            PermissionRule("GRANT", "INSERT", "object", "[sales].[Orders]", "mi-sales-worker"),
            PermissionRule("GRANT", "DELETE", "schema", "[sales]", "app_reader"),  # flips to DENY
        ),
    )

    batches = plan_security_batches(desired, live)
    kinds = [b.kind for b in batches]
    assert kinds == [
        "create_role",
        "create_user",
        "alter_user",
        "add_member",
        "add_member",
        "drop_member",
        "revoke",
        "grant",
        "deny",
        "drop_user",
        "drop_role",
    ]

    # Verify exact SQL structure and that unmanaged_dba is never touched.
    all_sql = "\n".join(b.sql for b in batches)
    assert "unmanaged_dba" not in all_sql
    assert "CREATE ROLE [app_reader] AUTHORIZATION [dbo];" in batches[0].sql
    assert (
        "CREATE USER [entraid_analysts] FROM EXTERNAL PROVIDER WITH DEFAULT_SCHEMA = [sales];"
        in batches[1].sql
    )
    assert "ALTER USER [mi-sales-worker] WITH DEFAULT_SCHEMA = [reporting];" in batches[2].sql
    assert "ALTER ROLE [app_reader] ADD MEMBER [entraid_analysts];" in batches[3].sql
    assert "ALTER ROLE [db_datareader] ADD MEMBER [app_reader];" in batches[4].sql
    assert "ALTER ROLE [legacy_role] DROP MEMBER [legacy_user];" in batches[5].sql
    assert batches[6].sql == "REVOKE INSERT ON OBJECT::[sales].[Orders] FROM [mi-sales-worker];"
    assert batches[7].sql == "GRANT SELECT ON SCHEMA::[sales] TO [app_reader];"
    assert batches[8].sql == "DENY DELETE ON SCHEMA::[sales] TO [app_reader];"
    assert "DROP USER [legacy_user];" in batches[9].sql
    assert "DROP ROLE [legacy_role];" in batches[10].sql

    # Every emitted batch lexes cleanly with azsqlcd.lex.
    for batch in batches:
        assert lex.significant(lex.tokenize(batch.sql))

    # After applying all batches, live equals desired -> re-planning returns []!
    converged_live = LiveSecurity(
        roles=(LiveRole("App_Reader", "dbo"),),
        users=(
            LiveUser("ENTRAID_ANALYSTS", "X", "Sales"),
            LiveUser("mi-sales-worker", "E", "reporting"),
        ),
        role_members=(
            RoleMember("app_reader", "entraid_analysts"),
            RoleMember("db_datareader", "app_reader"),
            RoleMember("db_datareader", "unmanaged_dba"),
        ),
        permissions=(
            PermissionRule("GRANT", "SELECT", "schema", "[Sales]", "App_Reader"),
            PermissionRule("DENY", "DELETE", "schema", "[sales]", "app_reader"),
            PermissionRule("GRANT", "CONNECT", "database", None, "entraid_analysts"),
        ),
    )
    assert plan_security_batches(desired, converged_live) == []


def test_plan_security_batches_refuses_unresolved_placeholder_and_escapes_hostile_names():
    with pytest.raises(ToolError) as exc_info:
        plan_security_batches(
            SecuritySpec(users=(SecurityUser("${AZSQLCD_VAR_UNRESOLVED}"),)),
            LiveSecurity(),
        )
    assert exc_info.value.reason_code == "ENV_VAR_MISSING"

    hostile = "app']--name"
    batches = plan_security_batches(
        SecuritySpec(
            roles=(SecurityRole(hostile),),
            permissions=(PermissionRule("GRANT", "SELECT", "schema", "[sales]", hostile),),
        ),
        LiveSecurity(),
    )
    assert len(batches) == 2
    assert "[app']]--name]" in batches[0].sql
    assert "N'app'']--name'" in batches[0].sql
    assert batches[1].sql == "GRANT SELECT ON SCHEMA::[sales] TO [app']]--name];"
    for b in batches:
        assert lex.significant(lex.tokenize(b.sql))


# ------------------------------------------------------------------ drift detection
def test_security_drift_detects_all_categories_and_ignores_implicit_connect():
    desired = SecuritySpec(
        roles=(
            SecurityRole("app_reader", authorization="dbo"),
            SecurityRole("app_writer", authorization="dbo"),
        ),
        users=(
            SecurityUser("entraid_analysts", default_schema="sales"),
            SecurityUser("mi-sales-worker", default_schema="reporting"),
        ),
        role_members=(RoleMember("app_reader", "entraid_analysts"),),
        permissions=(
            PermissionRule("GRANT", "SELECT", "schema", "[sales]", "app_reader"),
            PermissionRule("DENY", "DELETE", "schema", "[sales]", "app_reader"),
            PermissionRule("REVOKE", "INSERT", "schema", "[sales]", "mi-sales-worker"),
        ),
    )
    # Fully converged (with implicit SQL Server GRANT CONNECT on DATABASE for users).
    converged = LiveSecurity(
        roles=(LiveRole("app_reader", "dbo"), LiveRole("app_writer", "dbo")),
        users=(
            LiveUser("entraid_analysts", "X", "sales"),
            LiveUser("mi-sales-worker", "E", "reporting"),
        ),
        role_members=(RoleMember("app_reader", "entraid_analysts"),),
        permissions=(
            PermissionRule("GRANT", "SELECT", "schema", "[sales]", "app_reader"),
            PermissionRule("DENY", "DELETE", "schema", "[sales]", "app_reader"),
            PermissionRule("GRANT", "CONNECT", "database", None, "entraid_analysts"),
            PermissionRule("GRANT", "CONNECT", "database", None, "mi-sales-worker"),
        ),
    )
    assert security_drift(desired, converged) == []

    # Introduce drift across every category.
    drifted = LiveSecurity(
        roles=(LiveRole("app_reader", "other_owner"), LiveRole("rogue_role", "dbo")),
        users=(LiveUser("mi-sales-worker", "E", "dbo"), LiveUser("rogue_user", "E", "dbo")),
        role_members=(RoleMember("app_reader", "rogue_user"),),
        permissions=(
            PermissionRule("GRANT", "DELETE", "schema", "[sales]", "app_reader"),  # expected DENY
            PermissionRule("GRANT", "INSERT", "schema", "[sales]", "mi-sales-worker"),  # expected REVOKE
            PermissionRule("GRANT", "UPDATE", "schema", "[sales]", "app_reader"),  # extra undeclared grant
        ),
    )
    drift = security_drift(desired, drifted)
    summary = {(d.kind, d.status, d.name) for d in drift}
    assert ("role", "missing", "app_writer") in summary
    assert ("role", "extra", "rogue_role") in summary
    assert ("role", "changed", "app_reader") in summary
    assert ("user", "missing", "entraid_analysts") in summary
    assert ("user", "extra", "rogue_user") in summary
    assert ("user", "changed", "mi-sales-worker") in summary
    assert ("role_member", "missing", "app_reader:entraid_analysts") in summary
    assert ("role_member", "extra", "app_reader:rogue_user") in summary
    assert ("permission", "missing", "SELECT ON SCHEMA::[sales] -> [app_reader]") in summary
    assert ("permission", "changed", "DELETE ON SCHEMA::[sales] -> [app_reader]") in summary
    assert ("permission", "extra", "INSERT ON SCHEMA::[sales] -> [mi-sales-worker]") in summary
    assert ("permission", "extra", "UPDATE ON SCHEMA::[sales] -> [app_reader]") in summary


# ------------------------------------------------------------------ setup_security_sql
def test_setup_security_sql_meta_guard_precedes_user_and_grants_least_privilege():
    script = setup_security_sql("sales", "prod", SECURITY_CLIENT_ID)
    script_batches = _batches(script)

    meta_exists_idx = next(i for i, b in enumerate(script_batches) if "OBJECT_ID(N'[azsqlcd].[meta]'" in b)
    project_guard_idx = next(i for i, b in enumerate(script_batches) if "[project] <> N'sales'" in b)
    env_guard_idx = next(i for i, b in enumerate(script_batches) if "[environment] <> N'prod'" in b)
    create_user_idx = next(
        i for i, b in enumerate(script_batches) if "CREATE USER [azsqlcd-sales-prod-security]" in b
    )
    first_grant_idx = next(
        i for i, b in enumerate(script_batches) if b.splitlines()[-1].startswith(("ALTER ROLE ", "GRANT "))
    )

    assert meta_exists_idx < project_guard_idx < env_guard_idx < create_user_idx < first_grant_idx
    assert script_batches[-1].endswith("SET NOEXEC OFF;")

    # Required rights: db_securityadmin for schema/object GRANT/DENY/REVOKE + roles,
    # ALTER ANY USER for Entra external users, metadata reads, and azsqlcd state writes.
    joined = "\n".join(script_batches)
    assert "ALTER ROLE [db_securityadmin] ADD MEMBER [azsqlcd-sales-prod-security];" in joined
    assert "GRANT ALTER ANY USER TO [azsqlcd-sales-prod-security];" in joined
    assert "GRANT VIEW DEFINITION TO [azsqlcd-sales-prod-security];" in joined
    assert "GRANT VIEW DATABASE STATE TO [azsqlcd-sales-prod-security];" in joined
    assert "GRANT SELECT, INSERT, UPDATE ON SCHEMA::[azsqlcd] TO [azsqlcd-sales-prod-security];" in joined
    # Database-level WITH GRANT OPTION both over-grants direct data access and fails with
    # Azure SQL error 15151 on schema/object GRANT/DENY/REVOKE.
    assert "WITH GRANT OPTION" not in "\n".join(
        line for line in joined.splitlines() if not line.lstrip().startswith("--")
    )

    # No db_owner, db_ddladmin, direct data roles, CONTROL, IMPERSONATE, or PASSWORD in executable SQL.
    for batch in script_batches:
        toks = lex.significant(lex.tokenize(batch))
        ident_and_words = {t.value.upper() for t in toks if t.kind in ("word", "bident", "qident")}
        assert not (
            ident_and_words
            & {
                "DB_OWNER",
                "DB_DDLADMIN",
                "DB_DATAREADER",
                "DB_DATAWRITER",
                "CONTROL",
                "IMPERSONATE",
                "PASSWORD",
            }
        )


def test_setup_security_sql_supports_display_name_and_shared_deploy_mode_and_validates_inputs():
    by_name = setup_security_sql("sales", "dev", "azsqlcd-sales-dev-security")
    assert "CREATE USER [azsqlcd-sales-dev-security] FROM EXTERNAL PROVIDER;" in by_name

    shared = setup_security_sql("sales", "dev", SECURITY_CLIENT_ID, mode="shared_deploy_identity")
    assert "CREATE USER [azsqlcd-sales-dev-deploy] WITH SID = 0x" in shared
    assert "ALTER ROLE [db_securityadmin] ADD MEMBER [azsqlcd-sales-dev-deploy];" in shared
    assert "GRANT ALTER ANY USER TO [azsqlcd-sales-dev-deploy];" in shared

    with pytest.raises(ToolError) as bad_mode:
        setup_security_sql("sales", "dev", SECURITY_CLIENT_ID, mode="invalid_mode")
    assert bad_mode.value.reason_code == "CONFIG_INVALID"

    with pytest.raises(ToolError) as bad_env:
        setup_security_sql("sales", "staging", SECURITY_CLIENT_ID)
    assert bad_env.value.reason_code == "CONFIG_INVALID"

    with pytest.raises(ToolError) as bad_builtin:
        setup_security_sql("sales", "dev", "dbo")
    assert bad_builtin.value.reason_code == "SECURITY_ESCALATION_FORBIDDEN"

    with pytest.raises(ToolError) as bad_ctrl:
        setup_security_sql("sales\nGO", "dev", SECURITY_CLIENT_ID)
    assert bad_ctrl.value.reason_code == "CONFIG_INVALID"


def test_security_module_uses_only_public_azsqlcd_apis():
    source_path = Path(security.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("azsqlcd"):
            for alias in node.names:
                assert not alias.name.startswith("_"), f"private import: {node.module}.{alias.name}"
