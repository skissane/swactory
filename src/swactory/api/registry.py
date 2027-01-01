"""What the REST API exposes of each model, decided model by model, as netrecon does.

Every concrete model, Django's own included, is in ``MODELS``: either
``Exposed``, with its read schema and the fields that schema leaves out (each
with why), or ``Excluded``, with why. ``SENSITIVE_FIELDS`` names fields no
schema may ever include. ``tests/test_api_registry.py`` fails on a model or
field that's in neither (or in both), and on an exposed sensitive field, so a
new model or field needs a deliberate API decision in the pull request that adds it.

A schema's field matches a model field by its name, or for a foreign key also
its ``attname`` (``worker_id``).
"""

import dataclasses
from collections.abc import Mapping

from ninja import Schema

from swactory.api import v1


@dataclasses.dataclass(frozen=True)
class Exposed:
    schema: type[Schema]
    # Model fields the schema leaves out, each with why.
    excluded_fields: Mapping[str, str] = dataclasses.field(default_factory=dict)
    # Schema fields that aren't the model's own, such as computed ones.
    extra_fields: frozenset[str] = frozenset()


@dataclasses.dataclass(frozen=True)
class Excluded:
    reason: str


_DJANGO_INTERNAL = "Django's own bookkeeping, not the app's data."
_GITHUB_CACHE = "A cache of what GitHub's own API says about a repository."
_ACCOUNT = "An account; accounts are managed in the admin only."
_DIAGNOSTICS = "Diagnostics can contain credentials."

MODELS: Mapping[str, Exposed | Excluded] = {
    "admin.LogEntry": Excluded(_DJANGO_INTERNAL),
    "auth.Permission": Excluded(_DJANGO_INTERNAL),
    "auth.Group": Excluded(_DJANGO_INTERNAL),
    "auth.User": Excluded(_ACCOUNT),
    "contenttypes.ContentType": Excluded(_DJANGO_INTERNAL),
    "sessions.Session": Excluded("Session data is a credential."),
    "core.DashboardSettings": Excluded("Only how the dashboard behaves."),
    "core.GitHubLogin": Excluded("The controller's GitHub token is a credential."),
    "core.Job": Exposed(
        v1.JobOut,
        excluded_fields={
            "lease": "The secret that proves an update comes from the worker running the job.",
            "requested_by": _ACCOUNT,
        },
    ),
    "core.LogLine": Exposed(v1.LogLineOut),
    "core.Portfolio": Exposed(v1.PortfolioOut),
    "core.PortfolioRepository": Exposed(v1.PortfolioRepositoryOut),
    "core.RepositoryOpenItems": Excluded(_GITHUB_CACHE),
    "core.RepositorySnapshot": Excluded(_GITHUB_CACHE),
    "core.RepositoryWorkflows": Excluded(_GITHUB_CACHE),
    "core.UpdateCheck": Exposed(v1.UpdateCheckOut, excluded_fields={"error": _DIAGNOSTICS}),
    "core.UpgradeRecord": Exposed(v1.UpgradeRecordOut, excluded_fields={"requested_by": "Who asked: an account."}),
    "core.Worker": Exposed(
        v1.WorkerOut,
        excluded_fields={
            "token_hash": "Derived from the worker's token, a credential.",
            "cf_access_client_id": "Names the service token the worker calls with; shown in the admin only.",
            "upgrade_error": _DIAGNOSTICS,
        },
        extra_fields=frozenset({"is_connected"}),
    ),
}

# Fields that must never be in a schema, whatever their model's entry says.
SENSITIVE_FIELDS: Mapping[str, frozenset[str]] = {
    "auth.User": frozenset({"password"}),
    "sessions.Session": frozenset({"session_key", "session_data"}),
    "core.GitHubLogin": frozenset({"token"}),
    "core.Job": frozenset({"lease"}),
    "core.Worker": frozenset({"token_hash"}),
}
