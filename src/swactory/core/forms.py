"""The app's forms."""

import re
from collections.abc import Mapping
from typing import Any, ClassVar, cast, override

from django import forms
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.forms import BoundField

from swactory.core import github, jobs
from swactory.core.models import DashboardSettings, Job, Portfolio, PortfolioRepository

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
