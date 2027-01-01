"""The app's forms."""

import math
import re
from collections.abc import Mapping
from typing import Any, ClassVar, cast, override

from django import forms
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.forms import BoundField
from django.utils import timezone

from swactory.core import github, jobs
from swactory.core.models import DashboardSettings, Job, Portfolio, PortfolioRepository, Worker
from swactory.protocol import MAX_WORKER_JOBS, MIN_WORKER_JOBS

_OPTIONS = ("plan", "review")
_REPOUTILS = ("repoutils_source", "repoutils_ref")
_REPOSITORY = re.compile(
    r"(?:https://(?:www\.)?github\.com/)?([a-z0-9][a-z0-9-]*/(?!\.{1,2}(?:/|\Z))[a-z0-9._-]+?)(?:\.git)?/?",
    re.IGNORECASE | re.ASCII,
)


def clean_repository(text: str) -> str:
    """The name, in lower case, of the repository that text names or is the URL of."""
    match = _REPOSITORY.fullmatch(text)
    if match is None or len(match[1]) > 200:
        raise ValidationError(f"{text} isn't a GitHub repository, such as owner/repo.")
    return match[1].lower()


class JobForm(forms.ModelForm[Job]):
    """Asks for a job, which `submit` queues."""

    class Meta:
        model = Job
        fields = ["command", "url", "harness", "model", "effort", *_OPTIONS, *_REPOUTILS]
        labels = {"url": "GitHub URL", "harness": "Agent", "plan": "Plan first", "review": "Review afterwards"}
        widgets = {"url": forms.URLInput(attrs={"placeholder": "https://github.com/owner/repo/issues/7"})}

    def __init__(self, *args: Any, can_choose_repoutils_version: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if not can_choose_repoutils_version:
            for name in _REPOUTILS:
                del self.fields[name]

    def main_fields(self) -> list[BoundField]:
        return [field for field in self if field.name not in (*_OPTIONS, *_REPOUTILS)]

    def options(self) -> list[BoundField]:
        """The checkboxes that only implement-issue takes."""
        return [self[name] for name in _OPTIONS]

    def repoutils_fields(self) -> list[BoundField]:
        """The repoutils version fields, shown only to staff."""
        return [self[name] for name in _REPOUTILS if name in self.fields]

    def submit(self, user: User) -> Job | None:
        """Queue the job, or return None if the form has errors, which it then shows."""
        if not self.is_valid():
            return None
        fields: dict[str, Any] = self.cleaned_data
        try:
            return jobs.submit(requested_by=user, **fields)
        except ValidationError as e:
            self.add_error(None, e)
            return None


class PortfolioForm(forms.ModelForm[Portfolio]):
    """Names a portfolio, adds repositories to it and removes them.

    It can't change one repository into another, which is too easy to do by accident.
    """

    remove = forms.ModelMultipleChoiceField(
        PortfolioRepository.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Repositories to remove",
    )
    add = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 6, "placeholder": "owner/repo", "spellcheck": "false"}),
        label="Repositories to add",
        help_text="One on each line, as owner/repo or its GitHub URL. They can belong to different organisations.",
    )

    class Meta:
        model = Portfolio
        fields = ["name"]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        current = PortfolioRepository.objects.filter(portfolio=self.instance.pk)
        if current.exists():
            cast(forms.ModelMultipleChoiceField[PortfolioRepository], self.fields["remove"]).queryset = current
            self.fields["add"].required = False
        else:
            del self.fields["remove"]

    def clean_add(self) -> list[str]:
        names = [clean_repository(line) for line in self.cleaned_data["add"].split()]
        if problems := github.find_problems(names):
            raise ValidationError(list(problems.values()))
        return names

    @override
    def save(self, commit: bool = True) -> Portfolio:
        with transaction.atomic():
            portfolio = super().save(commit)
            for repository in self.cleaned_data.get("remove", ()):
                repository.delete()
            PortfolioRepository.objects.bulk_create(
                (PortfolioRepository(portfolio=portfolio, name=name) for name in self.cleaned_data["add"]),
                ignore_conflicts=True,
            )
        return portfolio


class PortfolioRepositoryForm(forms.ModelForm[PortfolioRepository]):
    """One of a portfolio's repositories, in the admin."""

    # What `github.find_problems` found, which the admin sets, as it validates forms in a transaction.
    problems: ClassVar[Mapping[str, str]] = {}

    class Meta:
        model = PortfolioRepository
        fields = ["name"]

    def clean_name(self) -> str:
        name = clean_repository(self.cleaned_data["name"])
        if name in self.problems:
            raise ValidationError(self.problems[name])
        return name


class DashboardSettingsForm(forms.ModelForm[DashboardSettings]):
    """Configures the portfolio dashboard's cache TTL and recent job history window."""

    class Meta:
        model = DashboardSettings
        fields = ["cache_ttl_minutes", "job_history_days"]
        widgets = {
            "cache_ttl_minutes": forms.NumberInput(
                attrs={
                    "min": DashboardSettings.MIN_CACHE_TTL_MINUTES,
                    "max": DashboardSettings.MAX_CACHE_TTL_MINUTES,
                }
            ),
            "job_history_days": forms.NumberInput(
                attrs={
                    "min": DashboardSettings.MIN_JOB_HISTORY_DAYS,
                    "max": DashboardSettings.MAX_JOB_HISTORY_DAYS,
                }
            ),
        }

    @override
    def save(self, commit: bool = True) -> DashboardSettings:
        """Save the one row with update_or_create, so that two first saves at once don't collide."""
        instance = super().save(commit=False)
        if commit:
            self.instance, _ = DashboardSettings.objects.update_or_create(
                pk=1,
                defaults={
                    "cache_ttl_minutes": instance.cache_ttl_minutes,
                    "job_history_days": instance.job_history_days,
                },
            )
        return self.instance


class WorkerSettingsForm(forms.ModelForm[Worker]):
    """Configures a worker's concurrency and agent isolation."""

    class Meta:
        model = Worker
        fields = ["max_jobs", "isolate"]
        widgets = {
            "max_jobs": forms.NumberInput(attrs={"min": MIN_WORKER_JOBS, "max": MAX_WORKER_JOBS}),
        }

    @override
    def save(self, commit: bool = True) -> Worker:
        instance = super().save(commit=False)
        instance.settings_updated_at = timezone.now()
        if any(field in self.changed_data for field in ("max_jobs", "isolate")):
            instance.settings_error = ""
        if commit:
            # Only these, so as not to undo what the worker's heartbeats save meanwhile, such as its versions.
            instance.save(update_fields=["max_jobs", "isolate", "settings_updated_at", "settings_error"])
        return instance


def _validate_number(value: str) -> None:
    """Refuse what GitHub wouldn't take as a number input, before asking it."""
    try:
        number = float(value)
    except ValueError:
        number = math.nan
    if not math.isfinite(number):
        raise ValidationError("Enter a number.")


class WorkflowDispatchForm(forms.Form):
    """Dynamic form built from a workflow's `workflow_dispatch.inputs` plus `ref`."""

    def __init__(
        self,
        *args: Any,
        default_branch: str,
        workflow_inputs: list[dict[str, Any]],
        environments: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._default_branch = default_branch
        self._input_map: list[tuple[str, str, str, Any]] = []
        self.fields["ref"] = forms.CharField(
            label="Branch or tag",
            required=not default_branch,
            initial=default_branch,
            help_text=f"Defaults to {default_branch}." if default_branch else "",
            widget=forms.TextInput(attrs={"placeholder": default_branch}),
        )
        for index, spec in enumerate(workflow_inputs):
            field_name = f"input_{index}"
            yaml_name = str(spec["name"])
            input_type = str(spec.get("type") or "string")
            required = bool(spec.get("required", False))
            description = str(spec.get("description") or "")
            default = spec.get("default")
            self._input_map.append((field_name, yaml_name, input_type, default))
            field: forms.Field
            if input_type == "boolean":
                field = forms.BooleanField(required=False, initial=bool(default))
            elif input_type in ("choice", "environment"):
                options = (
                    [str(opt) for opt in spec.get("options") or []] if input_type == "choice" else environments or []
                )
                choices = [(opt, opt) for opt in options]
                initial_val = str(default) if default is not None and str(default) in options else ""
                if not required or not initial_val:
                    choices.insert(0, ("", "—"))
                field = forms.ChoiceField(required=required, choices=choices, initial=initial_val)
            else:
                field = forms.CharField(
                    required=required,
                    initial="" if default is None else str(default),
                    validators=[_validate_number] if input_type == "number" else [],
                    widget=forms.TextInput(attrs={"inputmode": "decimal"} if input_type == "number" else {}),
                )
            field.label = yaml_name
            field.help_text = description
            self.fields[field_name] = field

    def input_fields(self) -> list[tuple[BoundField, bool]]:
        """Return (bound_field, is_boolean) pairs in workflow definition order."""
        return [(self[field_name], input_type == "boolean") for field_name, _, input_type, _ in self._input_map]

    def dispatch_payload(self) -> tuple[str, dict[str, str]]:
        """Return (ref, inputs) formatted for GitHub's workflow dispatch API."""
        ref = str(self.cleaned_data.get("ref") or "").strip() or self._default_branch
        inputs: dict[str, str] = {}
        for field_name, yaml_name, input_type, default in self._input_map:
            value = self.cleaned_data.get(field_name)
            if input_type == "boolean":
                # Left at its default, it's left out, as another ref's copy of the workflow may not have it.
                if bool(value) != bool(default):
                    inputs[yaml_name] = "true" if value else "false"
            elif value is not None and str(value) != "":
                inputs[yaml_name] = str(value)
        return ref, inputs
