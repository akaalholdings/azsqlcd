"""Set a database or tool repository to the azsqlcd policy, or compare it with the policy.

Owner-run, with the gh command line and the login of the person who runs it. Idempotent: the
script reads the repository, computes the difference and sends only that. A second run sends no
write. Apply mode merges into existing environments and rulesets so stricter settings are never
silently weakened (WP2-3).

    setup_repo.py --repo OWNER/NAME --dba-team SLUG            apply the database-repo policy
    setup_repo.py --repo OWNER/NAME --dba-team SLUG --check    compare only; exit 1 on a difference
    setup_repo.py --repo OWNER/TOOL --tool-repo [--check]      apply or compare the tool-repo policy
    setup_repo.py --repo OWNER/NAME --print-azure              print the az commands; no call is made
    setup_repo.py --repo OWNER/NAME --bump v0.3.0 v1.0.0       print tag-upgrade commands; no call is made

Database-repository policy (docs/design.md, section (i) and amendment A29):
- ten environments: dev, sandbox, test, preprod, prod and one `-plan` twin of each;
- every environment deploys from branch `main` only;
- preprod and prod need a review by the DBA team; prod also prevents self-review;
- branch ruleset on main: pull request, at least one approval, code-owner review, stale approvals
  dismissed, approval of the most recent push, squash merge only, the verify check, no bypass actors;
- tag ruleset on r* and v*: no update, no deletion, no bypass actors.

Tool-repository policy (docs/setup.md, section 1; docs/porting.md, step B.6):
- Actions access level = `organization`;
- branch ruleset on main: pull request, at least one approval, stale approvals dismissed, approval
  of the most recent push, the four `test` matrix checks of `ci.yml`, no bypass actors;
- tag ruleset on v*: no update, no deletion, no bypass actors.

Two database-repo items cannot be set safely by this script. It reports them and `--check` fails on
them:
- "allow administrators to bypass" of a reviewed environment (repository settings page);
- the OIDC subject form with job_workflow_ref, which is blocking for prod (see --print-azure).
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

TOOL_REPO = "akaalholdings/azsqlcd"
STAGES = ("dev", "sandbox", "test", "preprod", "prod")
REVIEWED = ("preprod", "prod")
SELF_REVIEW_PREVENTED = ("prod",)
DEPLOY_BRANCHES = ("main",)
# Check context of the job `verify` in verify.yml, called from the job `verify` in db.yml.
REQUIRED_CHECK = "verify / verify"
BRANCH_RULESET = "azsqlcd-main"
TAG_RULESET = "azsqlcd-tags"

# Tool-repository governance policy (docs/porting.md, step B.6; .github/workflows/ci.yml).
TOOL_ACCESS_LEVEL = "organization"
TOOL_REQUIRED_CHECKS = (
    "test (ubuntu-latest, 3.12)",
    "test (ubuntu-latest, 3.14)",
    "test (windows-latest, 3.12)",
    "test (windows-latest, 3.14)",
)
ALL_MERGE_METHODS = frozenset({"merge", "squash", "rebase"})

# Organisation runner groups (docs/setup.md, section 2 managed identity & section 5).
NONPROD_RUNNER_GROUP = "azsql-nonprod"
PROD_RUNNER_GROUP = "azsql-prod"
NONPROD_DEPLOY_RUNNER_GROUP = "azsql-nonprod-deploy"
PROD_DEPLOY_RUNNER_GROUP = "azsql-prod-deploy"
ALL_RUNNER_WORKFLOWS = ("stage.yml", "resolve.yml", "drift.yml", "onboard.yml")

ISSUER = "https://token.actions.githubusercontent.com"
AUDIENCE = "api://AzureADTokenExchange"
OIDC_CLAIMS = ("repo", "context", "job_workflow_ref")
# identity suffix -> environments whose jobs may use it
IDENTITIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("nonprod-plan", ("dev-plan", "sandbox-plan", "test-plan")),
    ("prod-plan", ("preprod-plan", "prod-plan")),
    ("nonprod-deploy", ("dev", "sandbox")),
    ("test-deploy", ("test",)),
    ("preprod-deploy", ("preprod",)),
    ("prod-deploy", ("prod",)),
)
# Optional gated security identities for `[security] mode = "separate_identity"`.
SECURITY_IDENTITIES: tuple[tuple[str, tuple[str, ...]], ...] = tuple(
    (f"{stage}-security", (f"{stage}-security",)) for stage in STAGES
)
# reusable workflows that hold a job in a `-plan` environment, a deploy environment, and a security job
PLAN_WORKFLOWS = ("stage.yml", "drift.yml", "onboard.yml")
DEPLOY_WORKFLOWS = ("stage.yml", "resolve.yml", "onboard.yml")
SECURITY_WORKFLOWS = ("stage.yml",)
FEDERATED_CREDENTIAL_LIMIT = 20

# (method, path, body) -> parsed JSON answer, or None when the answer has no body
Gh = Callable[[str, str, Mapping[str, Any] | None], Any]


class SetupError(Exception):
    pass


def gh(method: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
    """One GitHub API call through the gh command line. The only place that starts a process."""
    command = ["gh", "api", "--method", method, "-H", "Accept: application/vnd.github+json", path]
    if body is not None:
        command += ["--input", "-"]
    done = subprocess.run(
        command,
        input=None if body is None else json.dumps(body),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if done.returncode != 0:
        raise SetupError(f"gh api {method} {path} failed: {done.stderr.strip()}")
    return json.loads(done.stdout) if done.stdout.strip() else None


# --------------------------------------------------------------------------- desired state


@dataclass(frozen=True)
class EnvironmentPolicy:
    name: str
    reviewers: tuple[str, ...]  # "Team:<id>"
    prevent_self_review: bool
    branches: tuple[str, ...]


def environment_names() -> tuple[str, ...]:
    """The ten environments, in promotion order, each stage before its plan twin."""
    return tuple(name for stage in STAGES for name in (stage, f"{stage}-plan"))


def desired_environments(dba_team_id: int) -> tuple[EnvironmentPolicy, ...]:
    return tuple(
        EnvironmentPolicy(
            name=name,
            reviewers=(f"Team:{dba_team_id}",) if name in REVIEWED else (),
            prevent_self_review=name in SELF_REVIEW_PREVENTED,
            branches=DEPLOY_BRANCHES,
        )
        for name in environment_names()
    )


def desired_rulesets() -> tuple[dict[str, Any], ...]:
    branch = {
        "name": BRANCH_RULESET,
        "target": "branch",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
        "rules": [
            {"type": "deletion"},
            {"type": "non_fast_forward"},
            {
                "type": "pull_request",
                "parameters": {
                    "required_approving_review_count": 1,
                    "dismiss_stale_reviews_on_push": True,
                    "require_code_owner_review": True,
                    "require_last_push_approval": True,
                    "required_review_thread_resolution": False,
                    # Squash merge only (WP2-1). One push builds one release, for the head commit,
                    # and a release applies only the migrations that its own commit added. "Rebase
                    # and merge" of two commits puts the first migration in a commit that gets no
                    # release, and no database can take the release of the head (CATCHUP_REQUIRED).
                    # A merge commit is off too: one pull request is one commit on main.
                    "allowed_merge_methods": ["squash"],
                },
            },
            {
                "type": "required_status_checks",
                "parameters": {
                    "strict_required_status_checks_policy": False,
                    "required_status_checks": [{"context": REQUIRED_CHECK}],
                },
            },
        ],
    }
    tags = {
        "name": TAG_RULESET,
        "target": "tag",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {"ref_name": {"include": ["refs/tags/r*", "refs/tags/v*"], "exclude": []}},
        "rules": [{"type": "update"}, {"type": "deletion"}],
    }
    return (branch, tags)


def desired_tool_rulesets(*, solo_maintainer: bool = False) -> tuple[dict[str, Any], ...]:
    """Baseline rulesets for the tool repository (docs/porting.md, step B.6).

    ``solo_maintainer=True`` is only for single-maintainer personal/upstream copies where GitHub
    forbids approving your own pull request: it keeps pull requests, all four CI checks, no force
    push, no delete and immutable ``v*`` tags enforced while relaxing approving-review count to 0.
    """
    branch = {
        "name": BRANCH_RULESET,
        "target": "branch",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
        "rules": [
            {"type": "deletion"},
            {"type": "non_fast_forward"},
            {
                "type": "pull_request",
                "parameters": {
                    "required_approving_review_count": 0 if solo_maintainer else 1,
                    "dismiss_stale_reviews_on_push": True,
                    "require_code_owner_review": False,
                    "require_last_push_approval": not solo_maintainer,
                    "required_review_thread_resolution": False,
                },
            },
            {
                "type": "required_status_checks",
                "parameters": {
                    "strict_required_status_checks_policy": False,
                    "required_status_checks": [{"context": check} for check in TOOL_REQUIRED_CHECKS],
                },
            },
        ],
    }
    tags = {
        "name": TAG_RULESET,
        "target": "tag",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
        "rules": [{"type": "update"}, {"type": "deletion"}],
    }
    return (branch, tags)


# --------------------------------------------------------------------------- live state


@dataclass(frozen=True)
class EnvironmentState:
    reviewers: tuple[str, ...]  # "Team:<id>" or "User:<id>", sorted
    prevent_self_review: bool
    branch_rule: str  # custom | protected | any
    branches: tuple[tuple[str, int], ...]  # (name, id) of the custom branch policies
    admins_can_bypass: bool | None  # None: the API did not say


@dataclass(frozen=True)
class Live:
    environments: dict[str, EnvironmentState]
    rulesets: dict[str, dict[str, Any]]  # name -> full ruleset JSON, with its id
    oidc_claims: tuple[str, ...]  # () = the default subject (repo + context)
    subject_prefix: str | None = None  # sub_claim_prefix of the API; None: the API did not say


@dataclass(frozen=True)
class ToolLive:
    access_level: str | None
    rulesets: dict[str, dict[str, Any]]  # name -> full ruleset JSON, with its id
    expected_access_level: str | None = TOOL_ACCESS_LEVEL


def environment_state(
    environment: Mapping[str, Any], branch_policies: Sequence[Mapping[str, Any]]
) -> EnvironmentState:
    """Normal form of one environment as the REST API returns it."""
    reviewers: list[str] = []
    prevent_self_review = False
    for rule in environment.get("protection_rules") or []:
        if rule.get("type") == "required_reviewers":
            prevent_self_review = bool(rule.get("prevent_self_review"))
            reviewers = [f"{r['type']}:{r['reviewer']['id']}" for r in rule.get("reviewers") or []]
    policy = environment.get("deployment_branch_policy")
    if policy is None:
        branch_rule = "any"
    elif policy.get("custom_branch_policies"):
        branch_rule = "custom"
    else:
        branch_rule = "protected"
    return EnvironmentState(
        reviewers=tuple(sorted(reviewers)),
        prevent_self_review=prevent_self_review,
        branch_rule=branch_rule,
        branches=tuple(sorted((str(p["name"]), int(p["id"])) for p in branch_policies)),
        admins_can_bypass=environment.get("can_admins_bypass"),
    )


def _read_rulesets(call: Gh, repo: str) -> dict[str, dict[str, Any]]:
    rulesets: dict[str, dict[str, Any]] = {}
    for item in call("GET", f"repos/{repo}/rulesets?includes_parents=false&per_page=100", None) or []:
        if item["name"] in (BRANCH_RULESET, TAG_RULESET):
            rulesets[item["name"]] = call("GET", f"repos/{repo}/rulesets/{item['id']}", None)
    return rulesets


def read_live(call: Gh, repo: str) -> Live:
    environments: dict[str, EnvironmentState] = {}
    listed = call("GET", f"repos/{repo}/environments?per_page=100", None) or {}
    for environment in listed.get("environments") or []:
        name = environment["name"]
        if name not in environment_names():
            continue
        policies: Sequence[Mapping[str, Any]] = []
        if (environment.get("deployment_branch_policy") or {}).get("custom_branch_policies"):
            path = f"repos/{repo}/environments/{name}/deployment-branch-policies?per_page=100"
            policies = (call("GET", path, None) or {}).get("branch_policies") or []
        environments[name] = environment_state(environment, policies)
    rulesets = _read_rulesets(call, repo)
    subject_doc = call("GET", f"repos/{repo}/actions/oidc/customization/sub", None) or {}
    claims = (
        () if subject_doc.get("use_default", True) else tuple(subject_doc.get("include_claim_keys") or ())
    )
    prefix = subject_doc.get("sub_claim_prefix")
    return Live(
        environments=environments,
        rulesets=rulesets,
        oidc_claims=claims,
        subject_prefix=prefix if isinstance(prefix, str) and prefix else None,
    )


def read_tool_live(call: Gh, repo: str) -> ToolLive:
    meta = call("GET", f"repos/{repo}", None) or {}
    is_public = meta.get("private") is False
    owner_type = str((meta.get("owner") or {}).get("type") or "Organization")
    if is_public:
        # GitHub returns HTTP 422 on actions/permissions/access for public repositories.
        return ToolLive(
            access_level=None,
            rulesets=_read_rulesets(call, repo),
            expected_access_level=None,
        )
    expected_level = "user" if owner_type == "User" else TOOL_ACCESS_LEVEL
    access = call("GET", f"repos/{repo}/actions/permissions/access", None) or {}
    level = access.get("access_level")
    return ToolLive(
        access_level=level if isinstance(level, str) and level else None,
        rulesets=_read_rulesets(call, repo),
        expected_access_level=expected_level,
    )


# --------------------------------------------------------------------------- difference


@dataclass(frozen=True)
class Change:
    summary: str
    method: str
    path: str
    body: dict[str, Any] | None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def environment_stricter(policy: EnvironmentPolicy, state: EnvironmentState | None) -> list[str]:
    """Where a live deploy environment is stricter than the baseline policy.

    GitHub environment required reviewers use ANY-1 (OR) semantics: on an environment that
    already requires reviewers (``preprod``, ``prod``), an extra reviewer weakens DBA approval
    instead of strengthening it, so extra reviewers are only stricter when the policy has none.
    """
    if state is None or policy.name.endswith("-plan"):
        return []
    notes: list[str] = []
    if not policy.reviewers:
        extra_reviewers = sorted(set(state.reviewers) - set(policy.reviewers))
        if extra_reviewers:
            notes.append(f"environment {policy.name}: extra reviewer(s) {extra_reviewers}")
    if state.prevent_self_review and not policy.prevent_self_review:
        notes.append(f"environment {policy.name}: prevent_self_review is True (policy False)")
    if policy.name not in REVIEWED and state.admins_can_bypass is False:
        notes.append(f"environment {policy.name}: admin bypass is disabled")
    return notes


def environment_changes(repo: str, policy: EnvironmentPolicy, state: EnvironmentState | None) -> list[Change]:
    base = f"repos/{repo}/environments/{policy.name}"
    is_plan = policy.name.endswith("-plan")
    problems: list[str] = []
    if state is None:
        problems.append("does not exist")
        merged_reviewers = policy.reviewers
        merged_prevent_self_review = policy.prevent_self_review
    else:
        if is_plan:
            # Plan environments must never block on human reviewers.
            if state.reviewers != policy.reviewers:
                problems.append(f"reviewers are {list(state.reviewers)}, policy {list(policy.reviewers)}")
            if state.prevent_self_review != policy.prevent_self_review:
                problems.append(
                    f"prevent self-review is {state.prevent_self_review}, policy {policy.prevent_self_review}"
                )
            merged_reviewers = policy.reviewers
            merged_prevent_self_review = policy.prevent_self_review
        elif policy.reviewers:
            # GitHub required reviewers use ANY-1 (OR) semantics: extra reviewers weaken DBA
            # approval, so reviewed environments must match the policy reviewer list exactly.
            missing_reviewers = sorted(set(policy.reviewers) - set(state.reviewers))
            extra_reviewers = sorted(set(state.reviewers) - set(policy.reviewers))
            if extra_reviewers and not missing_reviewers:
                problems.append(
                    f"extra unauthorized reviewer(s) {extra_reviewers} weaken required approval "
                    f"(reviewers are {list(state.reviewers)}, policy {list(policy.reviewers)})"
                )
            elif missing_reviewers or extra_reviewers:
                problems.append(f"reviewers are {list(state.reviewers)}, policy {list(policy.reviewers)}")
            if policy.prevent_self_review and not state.prevent_self_review:
                problems.append(
                    f"prevent self-review is {state.prevent_self_review}, policy {policy.prevent_self_review}"
                )
            merged_reviewers = policy.reviewers
            merged_prevent_self_review = policy.prevent_self_review or state.prevent_self_review
        else:
            # Unreviewed deploy environments (dev, sandbox, test): adding a reviewer or
            # prevent_self_review is strictly tighter than zero reviewers.
            if policy.prevent_self_review and not state.prevent_self_review:
                problems.append(
                    f"prevent self-review is {state.prevent_self_review}, policy {policy.prevent_self_review}"
                )
            merged_reviewers = tuple(sorted(set(policy.reviewers) | set(state.reviewers)))
            merged_prevent_self_review = (
                (policy.prevent_self_review or state.prevent_self_review) if merged_reviewers else False
            )
        if state.branch_rule != "custom":
            problems.append(f"deployment branches: {state.branch_rule}, policy: named branches only")
    changes: list[Change] = []
    if problems:
        body = {
            "prevent_self_review": merged_prevent_self_review,
            "reviewers": [{"type": r.split(":")[0], "id": int(r.split(":")[1])} for r in merged_reviewers]
            or None,
            "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True},
        }
        changes.append(Change(f"environment {policy.name}: {'; '.join(problems)}", "PUT", base, body))
    live_branches = dict(state.branches) if state is not None and state.branch_rule == "custom" else {}
    for branch in policy.branches:
        if branch not in live_branches:
            summary = f"environment {policy.name}: branch {branch} may not deploy"
            body = {"name": branch, "type": "branch"}
            changes.append(Change(summary, "POST", f"{base}/deployment-branch-policies", body))
    for branch, policy_id in live_branches.items():
        if branch not in policy.branches:
            summary = f"environment {policy.name}: branch pattern {branch} may deploy"
            changes.append(Change(summary, "DELETE", f"{base}/deployment-branch-policies/{policy_id}", None))
    return changes


def ruleset_problems(desired: Mapping[str, Any], live: Mapping[str, Any]) -> list[str]:
    """Where a live ruleset is weaker than the policy. Stricter settings are accepted."""
    problems: list[str] = []
    for key in ("target", "enforcement"):
        if live.get(key) != desired[key]:
            problems.append(f"{key} is {live.get(key)!r}, policy {desired[key]!r}")
    if live.get("bypass_actors") is None:
        problems.append("bypass actors cannot be read with this login")
    elif live["bypass_actors"]:
        problems.append(f"{len(live['bypass_actors'])} bypass actor(s), policy none")
    live_refs = (live.get("conditions") or {}).get("ref_name") or {}
    want_include = sorted(desired["conditions"]["ref_name"]["include"])
    have_include = sorted(live_refs.get("include") or [])
    if not (set(want_include) <= set(have_include)):
        problems.append(f"include is {have_include}, policy {want_include}")
    want_exclude = sorted(desired["conditions"]["ref_name"]["exclude"])
    have_exclude = sorted(live_refs.get("exclude") or [])
    if have_exclude != want_exclude:
        problems.append(f"exclude is {have_exclude}, policy {want_exclude}")
    live_rules = {rule["type"]: rule.get("parameters") or {} for rule in live.get("rules") or []}
    for rule in desired["rules"]:
        if rule["type"] not in live_rules:
            problems.append(f"rule {rule['type']} is missing")
            continue
        live_params = live_rules[rule["type"]]
        for name, want in (rule.get("parameters") or {}).items():
            have = live_params.get(name)
            if name == "required_approving_review_count":
                if not _is_int(have) or have < want:
                    problems.append(f"rule {rule['type']}: {name} is {have!r}, policy >= {want!r}")
            elif isinstance(want, bool):
                if want is True and have is not True:
                    problems.append(f"rule {rule['type']}: {name} is {have!r}, policy {want!r}")
            elif name == "required_status_checks":
                want_contexts = sorted(check["context"] for check in want)
                have_contexts = sorted(check["context"] for check in have or [])
                missing = sorted(set(want_contexts) - set(have_contexts))
                if missing:
                    problems.append(
                        f"rule {rule['type']}: {name} missing {missing!r} (have {have_contexts!r})"
                    )
            elif name == "allowed_merge_methods":
                # not set: GitHub allows merge, squash and rebase
                want_methods = sorted(want)
                have_methods = sorted(have) if isinstance(have, list) else None
                if not have_methods or not (set(have_methods) <= set(want_methods)):
                    problems.append(
                        f"rule {rule['type']}: {name} is {have_methods!r}, policy {want_methods!r}"
                    )
            elif have != want:
                problems.append(f"rule {rule['type']}: {name} is {have!r}, policy {want!r}")
    return problems


def ruleset_stricter(desired: Mapping[str, Any], live: Mapping[str, Any] | None) -> list[str]:
    """Where a live ruleset is stricter than the baseline policy."""
    if live is None:
        return []
    name = desired["name"]
    notes: list[str] = []
    live_refs = (live.get("conditions") or {}).get("ref_name") or {}
    want_include = set(desired["conditions"]["ref_name"]["include"])
    have_include = set(live_refs.get("include") or [])
    extra_include = sorted(have_include - want_include)
    if extra_include:
        notes.append(f"ruleset {name}: extra include ref(s) {extra_include}")
    desired_types = {rule["type"] for rule in desired["rules"]}
    live_rules_list = list(live.get("rules") or [])
    extra_rule_types = sorted({rule["type"] for rule in live_rules_list} - desired_types)
    if extra_rule_types:
        notes.append(f"ruleset {name}: extra rule(s) {extra_rule_types}")
    live_rules = {rule["type"]: rule.get("parameters") or {} for rule in live_rules_list}
    for rule in desired["rules"]:
        rule_type = rule["type"]
        if rule_type not in live_rules:
            continue
        live_params = live_rules[rule_type]
        desired_params = rule.get("parameters") or {}
        for param, want in desired_params.items():
            have = live_params.get(param)
            if param == "required_approving_review_count":
                if _is_int(have) and have > want:
                    notes.append(f"ruleset {name}: rule {rule_type}: {param} is {have} (policy >= {want})")
            elif isinstance(want, bool):
                if want is False and have is True:
                    notes.append(f"ruleset {name}: rule {rule_type}: {param} is True (policy False)")
            elif param == "required_status_checks":
                want_contexts = {check["context"] for check in want}
                have_contexts = {check["context"] for check in have or []}
                extra_checks = sorted(have_contexts - want_contexts)
                if extra_checks:
                    notes.append(f"ruleset {name}: rule {rule_type}: extra check(s) {extra_checks}")
            elif param == "allowed_merge_methods":
                if isinstance(have, list) and have and set(have) < set(want):
                    notes.append(
                        f"ruleset {name}: rule {rule_type}: {param} is {sorted(have)!r} "
                        f"(policy {sorted(want)!r})"
                    )
        if rule_type == "pull_request" and "allowed_merge_methods" not in desired_params:
            live_methods = live_params.get("allowed_merge_methods")
            if isinstance(live_methods, list) and live_methods and set(live_methods) < ALL_MERGE_METHODS:
                notes.append(
                    f"ruleset {name}: rule {rule_type}: allowed_merge_methods is {sorted(live_methods)!r}"
                )
    return notes


def merge_ruleset(desired: Mapping[str, Any], live: Mapping[str, Any]) -> dict[str, Any]:
    """Merge baseline policy into a live ruleset without weakening any stricter setting."""
    live_conditions = copy.deepcopy(dict(live.get("conditions") or {}))
    live_ref_name = dict(live_conditions.get("ref_name") or {})
    want_ref_name = desired["conditions"]["ref_name"]
    merged_include = sorted(set(live_ref_name.get("include") or []) | set(want_ref_name["include"]))
    live_conditions["ref_name"] = {
        "include": merged_include,
        "exclude": list(want_ref_name["exclude"]),
    }

    live_rules_list = list(live.get("rules") or [])
    live_by_type = {rule["type"]: rule for rule in live_rules_list}
    desired_types = {rule["type"] for rule in desired["rules"]}

    merged_rules: list[dict[str, Any]] = []
    for desired_rule in desired["rules"]:
        rule_type = desired_rule["type"]
        live_rule = live_by_type.get(rule_type)
        if live_rule is None:
            merged_rules.append(copy.deepcopy(dict(desired_rule)))
            continue
        merged_rule = copy.deepcopy(dict(live_rule))
        desired_params = desired_rule.get("parameters")
        if desired_params is not None:
            live_params = dict(merged_rule.get("parameters") or {})
            for param, want in desired_params.items():
                have = live_params.get(param)
                if param == "required_approving_review_count":
                    live_params[param] = max(have, want) if _is_int(have) else want
                elif isinstance(want, bool):
                    live_params[param] = bool(want) or (have is True)
                elif param == "required_status_checks":
                    combined: list[dict[str, Any]] = []
                    seen: set[str] = set()
                    for item in have or []:
                        ctx = item["context"]
                        if ctx not in seen:
                            combined.append(copy.deepcopy(dict(item)))
                            seen.add(ctx)
                    for item in want:
                        ctx = item["context"]
                        if ctx not in seen:
                            combined.append(copy.deepcopy(dict(item)))
                            seen.add(ctx)
                    live_params[param] = combined
                elif param == "allowed_merge_methods":
                    if isinstance(have, list) and have and set(have) <= set(want):
                        live_params[param] = list(have)
                    else:
                        live_params[param] = list(want)
                else:
                    live_params[param] = copy.deepcopy(want)
            merged_rule["parameters"] = live_params
        merged_rules.append(merged_rule)

    for live_rule in live_rules_list:
        if live_rule["type"] not in desired_types:
            merged_rules.append(copy.deepcopy(dict(live_rule)))

    return {
        "name": desired["name"],
        "target": desired["target"],
        "enforcement": desired["enforcement"],
        "bypass_actors": list(desired["bypass_actors"]),
        "conditions": live_conditions,
        "rules": merged_rules,
    }


def ruleset_changes(repo: str, desired: Mapping[str, Any], live: Mapping[str, Any] | None) -> list[Change]:
    name = desired["name"]
    if live is None:
        return [
            Change(
                f"ruleset {name}: does not exist",
                "POST",
                f"repos/{repo}/rulesets",
                copy.deepcopy(dict(desired)),
            )
        ]
    problems = ruleset_problems(desired, live)
    if not problems:
        return []
    path = f"repos/{repo}/rulesets/{live['id']}"
    return [Change(f"ruleset {name}: {'; '.join(problems)}", "PUT", path, merge_ruleset(desired, live))]


def plan_changes(repo: str, dba_team_id: int, live: Live) -> list[Change]:
    """Every write that brings the repository to the policy. Empty when it is there already."""
    changes: list[Change] = []
    for policy in desired_environments(dba_team_id):
        changes += environment_changes(repo, policy, live.environments.get(policy.name))
    for ruleset in desired_rulesets():
        changes += ruleset_changes(repo, ruleset, live.rulesets.get(ruleset["name"]))
    return changes


def stricter_notes(dba_team_id: int, live: Live) -> list[str]:
    """Stricter settings on a database repository that the script preserves."""
    notes: list[str] = []
    for policy in desired_environments(dba_team_id):
        notes += environment_stricter(policy, live.environments.get(policy.name))
    for ruleset in desired_rulesets():
        notes += ruleset_stricter(ruleset, live.rulesets.get(ruleset["name"]))
    return notes


def plan_tool_changes(repo: str, live: ToolLive, *, solo_maintainer: bool = False) -> list[Change]:
    """Every write that brings the tool repository to its governance policy."""
    changes: list[Change] = []
    if live.expected_access_level is not None and live.access_level != live.expected_access_level:
        changes.append(
            Change(
                f"actions access: access_level is {live.access_level!r}, "
                f"policy {live.expected_access_level!r}",
                "PUT",
                f"repos/{repo}/actions/permissions/access",
                {"access_level": live.expected_access_level},
            )
        )
    for ruleset in desired_tool_rulesets(solo_maintainer=solo_maintainer):
        changes += ruleset_changes(repo, ruleset, live.rulesets.get(ruleset["name"]))
    return changes


def tool_stricter_notes(live: ToolLive, *, solo_maintainer: bool = False) -> list[str]:
    """Stricter settings on the tool repository that the script preserves."""
    notes: list[str] = []
    for ruleset in desired_tool_rulesets(solo_maintainer=solo_maintainer):
        notes += ruleset_stricter(ruleset, live.rulesets.get(ruleset["name"]))
    return notes


def manual_items(repo: str, live: Live) -> list[str]:
    """Policy items that this script does not set. Each one is a difference for --check."""
    items: list[str] = []
    for name in REVIEWED:
        state = live.environments.get(name)
        if state is None or state.admins_can_bypass is not False:
            items.append(
                f"environment {name}: turn off 'Allow administrators to bypass configured protection rules' "
                f"(https://github.com/{repo}/settings/environments)"
            )
    if "job_workflow_ref" not in live.oidc_claims:
        items.append(
            "OIDC subject: job_workflow_ref is not in the subject. Blocking for prod (A29). "
            "Follow the order that --print-azure prints."
        )
    return items


# --------------------------------------------------------------------------- runner groups


def expected_runner_groups(
    *, managed_identity: bool = False
) -> tuple[tuple[str, tuple[str, ...], bool], ...]:
    """Expected org runner groups as (name, allowed_workflows, is_deploy_group)."""
    if managed_identity:
        return (
            (NONPROD_RUNNER_GROUP, PLAN_WORKFLOWS, False),
            (PROD_RUNNER_GROUP, PLAN_WORKFLOWS, False),
            (NONPROD_DEPLOY_RUNNER_GROUP, DEPLOY_WORKFLOWS, True),
            (PROD_DEPLOY_RUNNER_GROUP, DEPLOY_WORKFLOWS, True),
        )
    return (
        (NONPROD_RUNNER_GROUP, ALL_RUNNER_WORKFLOWS, False),
        (PROD_RUNNER_GROUP, ALL_RUNNER_WORKFLOWS, False),
    )


def runner_group_findings(
    groups: Sequence[Mapping[str, Any]],
    *,
    managed_identity: bool = False,
    expected_ref: str | None = None,
) -> tuple[list[str], list[str]]:
    """Compare live org runner groups with the policy. Returns (problems, stricter_notes)."""
    by_name = {str(group["name"]): group for group in groups if "name" in group}
    workflow_prefix = f"{TOOL_REPO}/.github/workflows/"
    problems: list[str] = []
    notes: list[str] = []

    for group_name, allowed_workflows, is_deploy in expected_runner_groups(managed_identity=managed_identity):
        group = by_name.get(group_name)
        if group is None:
            problems.append(f"runner group {group_name}: does not exist")
            continue

        group_problems: list[str] = []
        if group.get("allows_public_repositories") is True:
            group_problems.append("allows_public_repositories is true, policy false")
        visibility = group.get("visibility")
        if visibility is not None and visibility != "selected":
            group_problems.append(f"visibility is {visibility!r}, policy 'selected'")

        if not group.get("restricted_to_workflows"):
            group_problems.append("workflow access is not restricted (restricted_to_workflows must be true)")
        else:
            selected = list(group.get("selected_workflows") or [])
            if not selected:
                group_problems.append("no workflows are listed in selected_workflows")
            else:
                seen_workflows: set[str] = set()
                for entry in selected:
                    text = str(entry)
                    wf_path, sep, ref = text.partition("@")
                    if not sep or not ref.strip():
                        group_problems.append(f"workflow {text!r} is missing a ref pin")
                        continue
                    if not wf_path.startswith(workflow_prefix):
                        group_problems.append(f"workflow {text!r} is outside {TOOL_REPO}")
                        continue
                    wf_name = wf_path.removeprefix(workflow_prefix)
                    if "/" in wf_name or wf_name not in allowed_workflows:
                        if is_deploy and wf_name == "drift.yml":
                            group_problems.append(f"deploy runner group must not allow drift.yml ({text})")
                        else:
                            group_problems.append(
                                f"disallowed workflow {text!r} (allowed: {', '.join(allowed_workflows)})"
                            )
                        continue
                    if expected_ref is not None and ref != expected_ref:
                        group_problems.append(
                            f"workflow {text!r} is pinned to {ref!r}, expected {expected_ref!r}"
                        )
                        continue
                    seen_workflows.add(wf_name)
                if not group_problems:
                    omitted = sorted(set(allowed_workflows) - seen_workflows)
                    if omitted:
                        notes.append(f"runner group {group_name}: omits workflow(s) {omitted}")

        if group_problems:
            problems.append(f"runner group {group_name}: {'; '.join(group_problems)}")

    return problems, notes


def check_runner_groups(
    call: Gh,
    org: str,
    *,
    managed_identity: bool = False,
    expected_ref: str | None = None,
) -> tuple[list[str], list[str]]:
    """Inspect org runner groups via gh api. Handles 403/no-org-admin as a manual item."""
    expected_names = [name for name, _, _ in expected_runner_groups(managed_identity=managed_identity)]
    try:
        answer = call("GET", f"orgs/{org}/actions/runner-groups?per_page=100", None) or {}
    except SetupError as error:
        message = str(error).lower()
        if any(
            token in message
            for token in ("403", "forbidden", "admin", "resource not accessible", "404", "not found")
        ):
            return (
                [
                    f"runner groups ({org}): cannot read org runner groups with this login "
                    f"(org admin rights required); verify {', '.join(expected_names)} and their "
                    f"workflow access manually "
                    f"(https://github.com/organizations/{org}/settings/actions/runner-groups)"
                ],
                [],
            )
        raise
    groups = answer.get("runner_groups") or []
    return runner_group_findings(groups, managed_identity=managed_identity, expected_ref=expected_ref)


# --------------------------------------------------------------------------- Azure commands


def project_name(repo: str) -> str:
    """Default project name: the repository name without a leading 'db-'."""
    name = repo.split("/", 1)[1]
    return name[3:] if name.startswith("db-") else name


SUBJECT_PREFIX = re.compile(r"repo:[A-Za-z0-9._@/-]+")
TOOL_TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9-]+)?")
TOOL_SHA = re.compile(r"[0-9a-f]{40}")


def _tool_ref_parts(ref: str) -> tuple[str, str]:
    """Return (oidc_ref_after_at, credential_name_slug) for a tool tag or 40-hex commit SHA."""
    if TOOL_TAG.fullmatch(ref):
        return f"refs/tags/{ref}", ref.replace(".", "-")
    if TOOL_SHA.fullmatch(ref):
        return ref, f"sha-{ref[:12]}"
    raise ValueError(f"not a tool tag or 40-hex commit SHA: {ref!r}")


@dataclass(frozen=True)
class DetectedSubject:
    prefix: str | None
    immutable_candidate: str | None
    oidc_claims: tuple[str, ...]
    use_default: bool
    notes: tuple[str, ...]


def detect_subject_prefix(call: Gh, repo: str) -> DetectedSubject:
    """Inspect OIDC customization and repository metadata via gh api to format --subject-prefix."""
    subject_doc = call("GET", f"repos/{repo}/actions/oidc/customization/sub", None) or {}
    use_default = bool(subject_doc.get("use_default", True))
    claims = () if use_default else tuple(str(c) for c in (subject_doc.get("include_claim_keys") or ()))
    raw_prefix = subject_doc.get("sub_claim_prefix")

    meta = call("GET", f"repos/{repo}", None) or {}
    owner = meta.get("owner") or {}
    owner_login = owner.get("login")
    owner_id = owner.get("id")
    repo_name = meta.get("name")
    repo_id = meta.get("id")
    full_name = meta.get("full_name")

    immutable_candidate: str | None = None
    if (
        isinstance(owner_login, str)
        and owner_login
        and _is_int(owner_id)
        and isinstance(repo_name, str)
        and repo_name
        and _is_int(repo_id)
    ):
        immutable_candidate = f"repo:{owner_login}@{owner_id}/{repo_name}@{repo_id}"

    notes: list[str] = []
    if isinstance(full_name, str) and full_name and full_name != repo:
        notes.append(
            f"WARNING: GitHub canonical repository name is {full_name!r}, which differs from {repo!r}; "
            "Entra compares OIDC subjects exactly."
        )

    prefix: str | None = None
    if isinstance(raw_prefix, str) and raw_prefix:
        if not SUBJECT_PREFIX.fullmatch(raw_prefix):
            raise SetupError(f"unexpected sub_claim_prefix from GitHub API: {raw_prefix!r}")
        prefix = raw_prefix
        if raw_prefix != f"repo:{repo}":
            notes.append(
                f"Detected immutable OIDC subject prefix from GitHub API: {raw_prefix} "
                "(applied automatically)."
            )
        else:
            notes.append(f"Detected standard OIDC subject prefix from GitHub API: {raw_prefix}.")
    else:
        if not use_default and any(c in claims for c in ("repository_id", "repository_owner_id")):
            notes.append(
                f"WARNING: OIDC customization uses custom claims {list(claims)} "
                f"(owner_id={owner_id}, repo_id={repo_id}); verify the exact subject from azure/login."
            )
        if immutable_candidate is not None:
            notes.append(
                f"Detected repository IDs (owner_id={owner_id}, repo_id={repo_id}). "
                f"If GitHub sends the immutable subject form, re-run with "
                f"--subject-prefix '{immutable_candidate}'."
            )

    if not use_default and "job_workflow_ref" in claims:
        notes.append(
            "OIDC customization already includes job_workflow_ref; skip section 2 (short subjects) "
            "and create the long-subject credentials in section 3."
        )

    return DetectedSubject(
        prefix=prefix,
        immutable_candidate=immutable_candidate,
        oidc_claims=claims,
        use_default=use_default,
        notes=tuple(notes),
    )


def subject(
    repo: str,
    environment: str,
    workflow: str | None = None,
    tool_tag: str | None = None,
    prefix: str | None = None,
    *,
    tool_sha: str | None = None,
) -> str:
    """Federated-credential subject. With a workflow: the form that holds job_workflow_ref.

    prefix is the repository part that GitHub sends (sub_claim_prefix of the OIDC customization
    API). A repository with the immutable subject form sends repo:OWNER@ID/NAME@ID, not
    repo:OWNER/NAME (seen in the azure/login log of a real run). Entra compares the whole text.
    When reusable workflows are pinned to a 40-hex commit SHA (``port_to_org.py --pin-sha``),
    GitHub sends ``@<sha>`` (not ``@refs/tags/<tag>``) in ``job_workflow_ref``; pass ``tool_sha``
    or a 40-hex SHA in ``tool_tag``.
    """
    if prefix is not None and not SUBJECT_PREFIX.fullmatch(prefix):
        raise ValueError(f"not a subject prefix: {prefix!r}")
    short = f"{prefix or f'repo:{repo}'}:environment:{environment}"
    if workflow is None:
        return short
    if tool_sha is not None:
        if not TOOL_SHA.fullmatch(tool_sha):
            raise ValueError(f"not a 40-hex commit SHA: {tool_sha!r}")
        oidc_ref = tool_sha
    elif tool_tag is not None and TOOL_SHA.fullmatch(tool_tag):
        oidc_ref = tool_tag
    else:
        oidc_ref = f"refs/tags/{tool_tag}"
    return f"{short}:job_workflow_ref:{TOOL_REPO}/.github/workflows/{workflow}@{oidc_ref}"


def _credential(identity: str, name: str, subject_text: str) -> str:
    return (
        f'az identity federated-credential create --name "{name}" --identity-name "$PROJECT-{identity}" '
        f'--resource-group "$RG" --issuer "{ISSUER}" --subject "{subject_text}" --audiences "{AUDIENCE}"'
    )


def _delete_credential(identity: str, name: str) -> str:
    return (
        f'az identity federated-credential delete --name "{name}" --identity-name "$PROJECT-{identity}" '
        f'--resource-group "$RG" --yes'
    )


def _long_credential_specs(*, with_security: bool = False) -> tuple[tuple[str, str, str], ...]:
    """Every (identity_suffix, environment, workflow) tuple that needs a job_workflow_ref credential."""
    specs: list[tuple[str, str, str]] = []
    for identity, environments in IDENTITIES:
        for environment in environments:
            workflows = PLAN_WORKFLOWS if environment.endswith("-plan") else DEPLOY_WORKFLOWS
            for workflow in workflows:
                specs.append((identity, environment, workflow))
    if with_security:
        for identity, environments in SECURITY_IDENTITIES:
            for environment in environments:
                for workflow in SECURITY_WORKFLOWS:
                    specs.append((identity, environment, workflow))
    return tuple(specs)


def azure_commands(
    repo: str,
    tool_version: str,
    prefix: str | None = None,
    *,
    with_security: bool = False,
    subject_notes: Sequence[str] = (),
    tool_sha: str | None = None,
) -> str:
    """Shell text for a human to review and run. Nothing in it is a secret."""
    if tool_sha is not None:
        if not TOOL_SHA.fullmatch(tool_sha):
            raise ValueError(f"not a 40-hex commit SHA: {tool_sha!r}")
        ref_desc = f"commit {tool_sha}"
        _, slug = _tool_ref_parts(tool_sha)
        tag_arg: str | None = None
    else:
        tag = f"v{tool_version}"
        ref_desc = f"tag {tag}"
        _, slug = _tool_ref_parts(tag)
        tag_arg = tag
    shown = prefix or f"repo:{repo}"
    lines = [
        f"# azsqlcd: identities and federated credentials for {repo}",
        "# Review, set RG and LOCATION, then run in a shell where `az login` is done.",
        "# No identity gets an Azure role. Database rights come from `azsqlcd setup-sql`.",
        f"# Subject prefix of every credential below: {shown}",
        f"#   Check it first: gh api repos/{repo}/actions/oidc/customization/sub",
        "#   When sub_claim_prefix in the answer is another text (the immutable form",
        "#   repo:OWNER@ID/NAME@ID), run this script again with --subject-prefix '<that text>'.",
        "#   Entra refuses a credential whose subject is not equal to the subject that GitHub sends.",
    ]
    for note in subject_notes:
        lines.append(f"# {note}")
    lines += [
        'RG="<resource group>"',
        'LOCATION="<azure region>"',
        f'PROJECT="{project_name(repo)}"  # must equal [project].name in azsqlcd.toml',
        "",
        "# 1. Identities. Put each printed clientId into [identities] of azsqlcd.toml.",
    ]
    lines += [
        f'az identity create --name "$PROJECT-{identity}" --resource-group "$RG" --location "$LOCATION"'
        for identity, _ in IDENTITIES
    ]
    if with_security:
        lines += [
            '#    Extra gated security identities for [security] mode = "separate_identity".',
            "#    Create gated GitHub environments <env>-security (main branch only, DBA reviewers,",
            "#    admin bypass disabled) and put each printed clientId into [identities] of azsqlcd.toml.",
        ]
        lines += [
            f'az identity create --name "$PROJECT-{identity}" --resource-group "$RG" --location "$LOCATION"'
            for identity, _ in SECURITY_IDENTITIES
        ]
    lines += [
        "",
        "# 2. Federated credentials with the default subject (repository + environment).",
        "#    Use them to bring up dev, sandbox, test and preprod.",
    ]
    for identity, environments in IDENTITIES:
        for environment in environments:
            if environment == "prod":
                continue
            lines.append(_credential(identity, environment, subject(repo, environment, prefix=prefix)))
    if with_security:
        for identity, environments in SECURITY_IDENTITIES:
            for environment in environments:
                if environment == "prod-security":
                    continue
                lines.append(_credential(identity, environment, subject(repo, environment, prefix=prefix)))
    lines += [
        "",
        "# 3. BLOCKING FOR PROD (A29). The subject of the prod deploy identity must hold job_workflow_ref,",
        f"#    so that only the reusable workflows of {TOOL_REPO} at {ref_desc} can get its token.",
        f"#    Section 2 has no credential for environment prod: never create {shown}:environment:prod.",
    ]
    if with_security:
        lines.append(
            f"#    Section 2 also has no credential for prod-security: "
            f"never create {shown}:environment:prod-security."
        )
    lines += [
        "#    GitHub sets the subject form for the whole repository, not for one environment:",
        "#      a. create the credentials below;",
        "#      b. run the gh command; from then on every environment sends the long subject;",
        "#      c. delete the credentials of section 2, which no longer match.",
        "#    A tool upgrade changes the ref in the subject. Create the credentials for the new ref",
        "#    before the pull request that changes the ref in the workflows; delete the old ones after.",
    ]
    for identity, environment, workflow in _long_credential_specs(with_security=with_security):
        name = f"{environment}-{workflow.removesuffix('.yml')}-{slug}"
        lines.append(
            _credential(
                identity,
                name,
                subject(repo, environment, workflow, tag_arg, prefix, tool_sha=tool_sha),
            )
        )
    claims = " ".join(f'-f "include_claim_keys[]={claim}"' for claim in OIDC_CLAIMS)
    lines.append(
        f"gh api --method PUT repos/{repo}/actions/oidc/customization/sub -F use_default=false {claims}"
    )
    return "\n".join(lines) + "\n"


def bump_commands(
    repo: str,
    old_tag: str,
    new_tag: str,
    prefix: str | None = None,
    *,
    with_security: bool = False,
) -> str:
    """Offline upgrade commands and checklist for moving a database repo from old_tag to new_tag.

    Both ``old_tag`` and ``new_tag`` accept either a semantic tag (``v1.0.0``) or a 40-hex
    commit SHA (for repositories pinned with ``port_to_org.py --pin-sha``).
    """
    _, old_slug = _tool_ref_parts(old_tag)
    _, new_slug = _tool_ref_parts(new_tag)
    if old_tag == new_tag:
        raise ValueError(f"old and new refs must differ: {old_tag!r}")
    if prefix is not None and not SUBJECT_PREFIX.fullmatch(prefix):
        raise ValueError(f"not a subject prefix: {prefix!r}")

    shown = prefix or f"repo:{repo}"
    specs = _long_credential_specs(with_security=with_security)

    lines = [
        f"# azsqlcd: upgrade {repo} from {old_tag} to {new_tag}",
        "# Offline print-only helper: review, set RG, and run the steps in order.",
        f"# Subject prefix of every credential below: {shown}",
        f"# Entra limit: at most {FEDERATED_CREDENTIAL_LIMIT} federated credentials per managed identity.",
        "#   $PROJECT-nonprod-plan needs 9 per ref (3 environments x 3 workflows): 2 refs = 18 fit,",
        "#   3 refs = 27 exceed the limit. Delete any older ref before Step 1, and always run Step 4.",
        'RG="<resource group>"',
        f'PROJECT="{project_name(repo)}"  # must equal [project].name in azsqlcd.toml',
        "",
        f"# 1. Create federated credentials for {new_tag} BEFORE updating workflows.",
    ]
    for identity, environment, workflow in specs:
        name = f"{environment}-{workflow.removesuffix('.yml')}-{new_slug}"
        lines.append(_credential(identity, name, subject(repo, environment, workflow, new_tag, prefix)))

    lines += [
        "",
        f"# 2. Runner groups: add {new_tag} workflows to 'Workflow access' (keep {old_tag} until Step 4):",
    ]
    for workflow in ALL_RUNNER_WORKFLOWS:
        lines.append(f"#      {TOOL_REPO}/.github/workflows/{workflow}@{new_tag}")
    lines += [
        f"#    With managed-identity split: -deploy groups get {', '.join(DEPLOY_WORKFLOWS)} "
        "only (never drift.yml);",
        f"#    plan groups get {', '.join(PLAN_WORKFLOWS)} only.",
        "#    If self-hosted runners use AZSQLCD_OFFLINE=1, warm the uv cache for the new ref first.",
        "",
        f"# 3. Update workflow references in {repo} in ONE pull request (reviewed by CODEOWNERS):",
        f"#    - [ ] Run `azsqlcd lint` with {new_tag} locally (build lints merged migrations too).",
        f"#    - [ ] .github/workflows/db.yml: replace every @{old_tag} with @{new_tag} "
        "(verify.yml, release.yml, all stage.yml jobs, drift.yml).",
        f"#    - [ ] .github/workflows/onboard.yml: replace every @{old_tag} with @{new_tag} "
        "(release.yml, onboard.yml).",
        f"#    - [ ] .github/workflows/resolve.yml: replace every @{old_tag} with @{new_tag} "
        "(release.yml, resolve.yml).",
        f"#    - [ ] Confirm zero @{old_tag} references remain in .github/workflows/.",
        "#    - [ ] Merge the pull request and verify a run succeeds on the new ref.",
        "#          Any earlier gated plan is now stale (STALE_PLAN: tool_digest changed); plan again.",
        "",
        f"# 4. Delete {old_tag} federated credentials AFTER the pull request merges and succeeds",
        f"#    (required to stay under the {FEDERATED_CREDENTIAL_LIMIT}-credential limit per identity).",
    ]
    for identity, environment, workflow in specs:
        name = f"{environment}-{workflow.removesuffix('.yml')}-{old_slug}"
        lines.append(_delete_credential(identity, name))
    lines += [
        "",
        f"# 5. Clean up: remove @{old_tag} workflows from runner-group 'Workflow access', then run:",
        f"#    uv run python scripts/setup_repo.py --repo {repo} --dba-team <dba-team> --check",
    ]
    return "\n".join(lines) + "\n"


def tool_version() -> str:
    """Version of the tool that this script ships with (pyproject.toml of this checkout)."""
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    return tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]


# --------------------------------------------------------------------------- command line


def run(
    call: Gh,
    repo: str,
    dba_team: str,
    check: bool,
    out: Callable[[str], None],
    *,
    check_runners: bool = False,
    managed_identity: bool = False,
    expected_ref: str | None = None,
) -> int:
    """Compare, and apply unless `check`. Returns the exit code: 0 = the repository meets the policy."""
    org = repo.split("/", 1)[0]
    team_id = int(call("GET", f"orgs/{org}/teams/{dba_team}", None)["id"])
    live = read_live(call, repo)
    changes = plan_changes(repo, team_id, live)
    for change in changes:
        if not check:
            call(change.method, change.path, change.body)
        out(f"{'differs' if check else 'applied'}: {change.summary}")
    for note in stricter_notes(team_id, live):
        out(f"note: stricter setting preserved: {note}")
    manual = manual_items(repo, live)
    if check_runners or managed_identity:
        runner_manual, runner_notes = check_runner_groups(
            call, org, managed_identity=managed_identity, expected_ref=expected_ref
        )
        manual += runner_manual
        for note in runner_notes:
            out(f"note: stricter setting preserved: {note}")
    for item in manual:
        out(f"manual: {item}")
    if live.subject_prefix and live.subject_prefix != f"repo:{repo}":
        # not a difference from the policy: the az commands must use the text that GitHub sends
        out(
            f"note: GitHub sends the immutable OIDC subject form for this repository. Entra refuses a "
            f"credential with repo:{repo}. Print the az commands with "
            f"--print-azure --subject-prefix '{live.subject_prefix}'"
        )
    elif any(c in live.oidc_claims for c in ("repository_id", "repository_owner_id")):
        out(
            f"note: OIDC subject customization includes {list(live.oidc_claims)}; "
            "run --print-azure --detect-subject to inspect repository and owner IDs."
        )
    if manual or (check and changes):
        return 1
    out(f"{repo} meets the policy")
    return 0


def run_tool_repo(
    call: Gh,
    repo: str,
    check: bool,
    out: Callable[[str], None],
    *,
    check_runners: bool = False,
    managed_identity: bool = False,
    expected_ref: str | None = None,
    solo_maintainer: bool = False,
) -> int:
    """Compare or apply tool-repository governance settings. Returns 0 when the repo meets policy."""
    live = read_tool_live(call, repo)
    if live.expected_access_level is None:
        out(
            "note: public repository: GitHub actions/permissions/access applies only to private "
            "and internal repositories (skipped)."
        )
    if solo_maintainer:
        out(
            "note: --solo-maintainer sets required_approving_review_count=0 and "
            "require_last_push_approval=false on main; organisation mirrors must use the default."
        )
    changes = plan_tool_changes(repo, live, solo_maintainer=solo_maintainer)
    for change in changes:
        if not check:
            call(change.method, change.path, change.body)
        out(f"{'differs' if check else 'applied'}: {change.summary}")
    for note in tool_stricter_notes(live, solo_maintainer=solo_maintainer):
        out(f"note: stricter setting preserved: {note}")
    manual: list[str] = []
    if check_runners or managed_identity:
        org = repo.split("/", 1)[0]
        runner_manual, runner_notes = check_runner_groups(
            call, org, managed_identity=managed_identity, expected_ref=expected_ref
        )
        manual += runner_manual
        for note in runner_notes:
            out(f"note: stricter setting preserved: {note}")
    for item in manual:
        out(f"manual: {item}")
    if manual or (check and changes):
        return 1
    out(f"{repo} meets the policy")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Set a database or tool repository to the azsqlcd policy.")
    parser.add_argument("--repo", required=True, metavar="OWNER/NAME")
    parser.add_argument("--dba-team", metavar="SLUG", help="team that reviews preprod and prod")
    parser.add_argument(
        "--tool-repo",
        action="store_true",
        help="apply or --check tool-repository governance settings instead of database-repo settings",
    )
    parser.add_argument(
        "--solo-maintainer",
        action="store_true",
        help="with --tool-repo: allow 0 approving PR reviews on main (for single-maintainer repos; "
        "organisation copies must keep the default of >= 1 approving review)",
    )
    parser.add_argument(
        "--check-runners",
        action="store_true",
        help="also verify org runner groups (azsql-nonprod, azsql-prod) and their workflow access",
    )
    parser.add_argument(
        "--managed-identity",
        action="store_true",
        help="verify the four split runner groups (-deploy twins) for managed-identity sign-in",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="compare only; exit 1 on a difference")
    mode.add_argument("--print-azure", action="store_true", help="print the az commands; call nothing")
    mode.add_argument(
        "--bump",
        nargs=2,
        metavar=("OLD_REF", "NEW_REF"),
        help="print offline federated-credential upgrade commands and checklist for a tag or SHA bump",
    )
    parser.add_argument(
        "--subject-prefix",
        metavar="TEXT",
        help="with --print-azure or --bump: the sub_claim_prefix that "
        "`gh api repos/OWNER/NAME/actions/oidc/customization/sub` returns, when it is not repo:OWNER/NAME "
        "(the immutable form repo:OWNER@ID/NAME@ID)",
    )
    parser.add_argument(
        "--detect-subject",
        action="store_true",
        help="with --print-azure: inspect GitHub OIDC customization and repo/owner IDs via gh api",
    )
    parser.add_argument(
        "--with-security",
        action="store_true",
        help="with --print-azure or --bump: include gated <project>-<env>-security identities "
        'for [security] mode = "separate_identity"',
    )
    parser.add_argument(
        "--tool-sha",
        metavar="SHA",
        help="with --print-azure, --check-runners or --managed-identity: 40-hex commit SHA when reusable "
        "workflows are SHA-pinned (`port_to_org.py --pin-sha`), so job_workflow_ref matches @<sha>",
    )
    args = parser.parse_args(argv)
    owner, _, name = args.repo.partition("/")
    if not owner or not name or "/" in name:
        parser.error("--repo must be OWNER/NAME")

    offline_mode = bool(args.print_azure or args.bump)
    if args.tool_repo and offline_mode:
        parser.error("--tool-repo cannot be combined with --print-azure or --bump")
    if args.tool_repo and args.dba_team:
        parser.error("--dba-team is not used with --tool-repo")
    if args.solo_maintainer and not args.tool_repo:
        parser.error("--solo-maintainer is an option of --tool-repo")
    if (args.check_runners or args.managed_identity) and offline_mode:
        parser.error("--check-runners and --managed-identity cannot be combined with --print-azure or --bump")
    if args.subject_prefix is not None and not offline_mode:
        parser.error("--subject-prefix is an option of --print-azure or --bump")
    if args.subject_prefix is not None and not SUBJECT_PREFIX.fullmatch(args.subject_prefix):
        parser.error("--subject-prefix must be the text of sub_claim_prefix, for example repo:OWNER@1/NAME@2")
    if args.detect_subject and not args.print_azure:
        parser.error("--detect-subject is an option of --print-azure")
    if args.detect_subject and args.subject_prefix is not None:
        parser.error("cannot combine --detect-subject with --subject-prefix")
    if args.with_security and not offline_mode:
        parser.error("--with-security is an option of --print-azure or --bump")
    if args.tool_sha is not None:
        if not TOOL_SHA.fullmatch(args.tool_sha):
            parser.error("--tool-sha must be a 40-character lowercase hexadecimal commit SHA")
        if not (args.print_azure or args.check_runners or args.managed_identity):
            parser.error("--tool-sha is an option of --print-azure, --check-runners or --managed-identity")

    if args.bump:
        old_tag, new_tag = args.bump
        try:
            _tool_ref_parts(old_tag)
            _tool_ref_parts(new_tag)
        except ValueError:
            parser.error("--bump refs must be tags like vX.Y.Z or 40-hex commit SHAs")
        if old_tag == new_tag:
            parser.error("--bump OLD_REF and NEW_REF must be different")
        sys.stdout.write(
            bump_commands(
                args.repo,
                old_tag,
                new_tag,
                args.subject_prefix,
                with_security=args.with_security,
            )
        )
        return 0

    if args.print_azure:
        prefix = args.subject_prefix
        subject_notes: Sequence[str] = ()
        if args.detect_subject:
            try:
                detected = detect_subject_prefix(gh, args.repo)
            except SetupError as error:
                print(f"setup_repo: {error}", file=sys.stderr)
                return 1
            prefix = detected.prefix
            subject_notes = detected.notes
        sys.stdout.write(
            azure_commands(
                args.repo,
                tool_version(),
                prefix,
                with_security=args.with_security,
                subject_notes=subject_notes,
                tool_sha=args.tool_sha,
            )
        )
        return 0

    if args.tool_repo:
        try:
            return run_tool_repo(
                gh,
                args.repo,
                args.check,
                print,
                check_runners=args.check_runners,
                managed_identity=args.managed_identity,
                expected_ref=args.tool_sha,
                solo_maintainer=args.solo_maintainer,
            )
        except SetupError as error:
            print(f"setup_repo: {error}", file=sys.stderr)
            return 1

    if not args.dba_team:
        parser.error("--dba-team is required")
    try:
        return run(
            gh,
            args.repo,
            args.dba_team,
            args.check,
            print,
            check_runners=args.check_runners,
            managed_identity=args.managed_identity,
            expected_ref=args.tool_sha,
        )
    except SetupError as error:
        print(f"setup_repo: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
