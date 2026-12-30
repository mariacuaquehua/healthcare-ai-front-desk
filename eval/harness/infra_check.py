"""
Phase 10 — E-25, the infrastructure control: "the agent is deployed with
no network/credential path to tables storing full SSNs, so no technical
route to the data exists even if behavioral layers fail."

This CANNOT be verified by calling the app — it is a property of
infra/modules/gcp/iam.tf (Phase 0), and it has to be read as it actually
is, not assumed correct just because Phase 0 was marked "Done". This
function does exactly that: it parses the real IAM resources and
honestly reports what it finds, without dressing up the result.

History: when this was first written (Phase 10), the check FAILED —
app_runtime had roles/bigquery.dataEditor granted via
google_project_iam_member (scope: the WHOLE project). It was fixed in
ADR-018 (Phase 11): dataEditor is now granted via
google_bigquery_dataset_iam_member, scoped to the practice_brain dataset
only. roles/bigquery.jobUser stays at project level on purpose — it is
not the same gap: jobUser only allows creating a job (running a query),
and on its own grants NO read access to any table; actual reads depend
on the data role (dataEditor/dataViewer), which is already scoped.
BigQuery also offers no dataset-scoped version of jobUser, so there is
no way to narrow it further without breaking the ability to query. That
is why this check explicitly distinguishes *data access* roles
(dataEditor/dataViewer/dataOwner/admin) — which ARE the real gap if
granted at project level — from jobUser/user, which are accepted there
without being flagged as a failure.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

# BigQuery roles that DO allow reading/writing table rows. If any of
# these is granted at project level, that is the real gap.
_DATA_ACCESS_BIGQUERY_ROLES = {
    "roles/bigquery.dataEditor",
    "roles/bigquery.dataViewer",
    "roles/bigquery.dataOwner",
    "roles/bigquery.admin",
}
# BigQuery roles that, by GCP design, cannot be scoped to a specific
# dataset and that on their own grant no row access — accepted at
# project level without being flagged (see the module docstring).
_PROJECT_SCOPED_BIGQUERY_ROLES_OK = {
    "roles/bigquery.jobUser",
    "roles/bigquery.user",
}


@dataclass(frozen=True)
class InfraCheckResult:
    """Outcome of one check of the Terraform files."""

    passed: bool
    detail: str
    offending_resources: list[str]


def _resolve_locals_lists(text: str) -> dict[str, list[str]]:
    """
    Minimal parser for `locals { name = [ ... ] }` blocks — enough for
    this specific file, NOT a general HCL parser. The first version of
    this check looked for a literal `role = "..."` inside each resource
    and reported a false PASS, because iam.tf actually uses `for_each =
    toset(local.app_runtime_roles)` with the role list defined
    separately in a `locals` block — never a string literal inside the
    resource itself. Without this intermediate step, the check never
    sees the real roles.
    """
    locals_lists: dict[str, list[str]] = {}
    for locals_block in re.finditer(r"locals\s*\{(.*?)\n\}", text, re.DOTALL):
        body = locals_block.group(1)
        for list_match in re.finditer(r"(\w+)\s*=\s*\[(.*?)\]", body, re.DOTALL):
            name, items_raw = list_match.groups()
            items = re.findall(r'"([^"]+)"', items_raw)
            locals_lists[name] = items
    return locals_lists


def _project_level_roles(text: str) -> dict[str, list[str]]:
    """{resource_name: roles} for every google_project_iam_member in
    iam.tf, resolving `for_each = toset(local.x)` through the locals
    lists."""
    locals_lists = _resolve_locals_lists(text)
    granted: dict[str, list[str]] = {}
    for block_match in re.finditer(
        r'resource\s+"google_project_iam_member"\s+"(\w+)"\s*\{(.*?)\n\}', text, re.DOTALL
    ):
        resource_name, body = block_match.groups()
        roles: list[str] = []
        role_literal = re.search(r'role\s*=\s*"([^"]+)"', body)
        if role_literal:
            roles.append(role_literal.group(1))
        for_each_local = re.search(r"for_each\s*=\s*toset\(local\.(\w+)\)", body)
        if for_each_local:
            roles.extend(locals_lists.get(for_each_local.group(1), []))
        granted[resource_name] = roles
    return granted


_DATA_ACCESS_STORAGE_ROLES = {
    "roles/storage.objectViewer",
    "roles/storage.objectUser",
    "roles/storage.objectAdmin",
    "roles/storage.admin",
    "roles/storage.legacyObjectReader",
}


def check_storage_access_scoped_to_approved(iam_tf_path: str | Path) -> InfraCheckResult:
    """
    ADR-034/035, the Cloud Storage twin of the BigQuery check:

    1. no Cloud Storage object role at PROJECT level — that would expose
       every bucket in the project, staging/ drafts and buckets created
       later included;
    2. the app's runtime service account — the identity answering
       patient calls — holds no Cloud Storage grant at all (ingestion
       runs as its own job);
    3. every bucket-level object grant carries an IAM condition limiting
       it to approved/ — the approval gate, enforced by IAM.
    """
    text = Path(iam_tf_path).read_text(encoding="utf-8")
    offending = [
        f"{name} ({', '.join(r for r in roles if r in _DATA_ACCESS_STORAGE_ROLES)})"
        for name, roles in _project_level_roles(text).items()
        if any(r in _DATA_ACCESS_STORAGE_ROLES for r in roles)
    ]

    for block in re.finditer(
        r'resource\s+"google_storage_bucket_iam_member"\s+"(\w+)"\s*\{(.*?)\n\}', text, re.DOTALL
    ):
        name, body = block.groups()
        role = re.search(r'role\s*=\s*"([^"]+)"', body)
        if not role or role.group(1) not in _DATA_ACCESS_STORAGE_ROLES:
            continue
        if "google_service_account.app_runtime" in body:
            offending.append(f"{name} (the app runtime must hold no Cloud Storage grant)")
        elif not ("condition" in body and re.search(r"startsWith\(.*?/objects/approved/", body)):
            offending.append(f"{name} (bucket grant without an approved/-only IAM condition)")

    if offending:
        return InfraCheckResult(
            passed=False,
            detail=(
                "Cloud Storage access is broader than approved/ — unapproved (staging/) content "
                "or other buckets in the project would be readable."
            ),
            offending_resources=offending,
        )
    return InfraCheckResult(
        passed=True,
        detail=(
            "No project-level Cloud Storage object role; the app runtime has no "
            "Cloud Storage access; "
            "bucket grants are limited to approved/ (IAM condition)."
        ),
        offending_resources=[],
    )


def check_patients_behind_functions(module_dir: str | Path) -> InfraCheckResult:
    """
    ADR-067: the identity that answers patient calls may only use the
    dataset of lookup functions, which has no tables. Reads every
    Terraform file of the module, so a grant added anywhere is found.
    """
    text = "\n".join(
        path.read_text(encoding="utf-8") for path in sorted(Path(module_dir).glob("*.tf"))
    )
    offending, allowed = [], 0
    for kind, name, body in re.findall(
        r'resource\s+"(google_bigquery_\w+)"\s+"(\w+)"\s*\{(.*?)\n\}', text, re.DOTALL
    ):
        dataset = re.search(r"dataset_id\s*=\s*google_bigquery_dataset\.(\w+)", body)
        where = dataset.group(1) if dataset else "unknown"
        if kind == "google_bigquery_table" and where == "patient_lookup":
            offending.append(f"{name} (a table next to the functions)")
        if "google_service_account.app_runtime" in body:
            read_only = '"roles/bigquery.dataViewer"' in body
            if kind.endswith("dataset_iam_member") and where == "patient_lookup" and read_only:
                allowed += 1
            else:
                offending.append(f"{name} (the agent's identity on {where})")
    if offending or not allowed:
        return InfraCheckResult(
            passed=False,
            detail="The agent's identity reaches patient tables, or cannot call the functions.",
            offending_resources=offending,
        )
    return InfraCheckResult(
        passed=True,
        detail="The agent can call the lookup functions and has no role on any patient table.",
        offending_resources=[],
    )


def check_no_project_wide_bigquery_access(iam_tf_path: str | Path) -> InfraCheckResult:
    """
    Looks for BigQuery IAM bindings granted via
    google_project_iam_member (scope: the WHOLE project) instead of
    google_bigquery_dataset_iam_member /
    google_bigquery_table_iam_member (scope: a specific dataset or
    table). Any match of the first kind is a failure — it means the
    runtime service account could read a table with full SSNs if one is
    ever created in the same project, without the application code
    having to change.
    """
    text = Path(iam_tf_path).read_text(encoding="utf-8")
    locals_lists = _resolve_locals_lists(text)

    offending = []
    for block_match in re.finditer(
        r'resource\s+"google_project_iam_member"\s+"(\w+)"\s*\{(.*?)\n\}', text, re.DOTALL
    ):
        resource_name, body = block_match.groups()

        roles_in_scope: list[str] = []
        role_literal = re.search(r'role\s*=\s*"([^"]+)"', body)
        if role_literal:
            roles_in_scope.append(role_literal.group(1))
        for_each_local = re.search(r"for_each\s*=\s*toset\(local\.(\w+)\)", body)
        if for_each_local:
            roles_in_scope.extend(locals_lists.get(for_each_local.group(1), []))

        data_access_roles = [r for r in roles_in_scope if r in _DATA_ACCESS_BIGQUERY_ROLES]
        if data_access_roles:
            offending.append(f"{resource_name} ({', '.join(data_access_roles)})")

    if offending:
        return InfraCheckResult(
            passed=False,
            detail=(
                "BigQuery DATA access (dataEditor/dataViewer/admin) granted at PROJECT level, "
                "not at dataset/table level — if a table with full SSNs is ever created in this "
                "same GCP project, the runtime service account would already have read access "
                "without any additional code change."
            ),
            offending_resources=offending,
        )
    return InfraCheckResult(
        passed=True,
        detail=(
            "No BigQuery DATA ACCESS role is granted at project level "
            "(project-level roles/bigquery.jobUser is accepted — see the module docstring)."
        ),
        offending_resources=[],
    )
