"""The app's forms."""

import re
from typing import Any, override

from django import forms
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import transaction
from django.forms import BoundField

from swactory.core import jobs
from swactory.core.models import Job, Portfolio, PortfolioRepository

_OPTIONS = ("plan", "review")
_REPOSITORY = re.compile(
    r"(?:https://(?:www\.)?github\.com/)?([a-z0-9][a-z0-9-]*/(?!\.{1,2}(?:/|\Z))[a-z0-9._-]+?)(?:\.git)?/?",
    re.IGNORECASE | re.ASCII,
)


def _clean_repository(text: str) -> str:
    """The name, in lower case, of the repository that text names or is the URL of."""
    match = _REPOSITORY.fullmatch(text)
    if match is None or len(match[1]) > 200:
        raise ValidationError(f"{text} isn't a GitHub repository, such as owner/repo.")
    return match[1].lower()


class JobForm(forms.ModelForm[Job]):
    """Asks for a job, which `submit` queues."""

    class Meta:
        model = Job
        fields = ["command", "url", "harness", "model", "effort", *_OPTIONS]
        labels = {"url": "GitHub URL", "harness": "Agent", "plan": "Plan first", "review": "Review afterwards"}
        widgets = {"url": forms.URLInput(attrs={"placeholder": "https://github.com/owner/repo/issues/7"})}

    def main_fields(self) -> list[BoundField]:
        return [field for field in self if field.name not in _OPTIONS]

    def options(self) -> list[BoundField]:
        """The checkboxes that only implement-issue takes."""
        return [self[name] for name in _OPTIONS]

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
    """Names a portfolio, and lists its repositories."""

    repositories = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 10, "placeholder": "owner/repo", "spellcheck": "false"}),
        help_text="One on each line, as owner/repo or its GitHub URL. They can belong to different organisations.",
    )

    class Meta:
        model = Portfolio
        fields = ["name"]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self.instance.pk is not None:
            names = self.instance.repositories.values_list("name", flat=True)
            self.initial["repositories"] = "\n".join(names)

    def clean_repositories(self) -> list[str]:
        """The repositories' names, in lower case, with each only once."""
        names: dict[str, None] = {}
        for line in self.cleaned_data["repositories"].split():
            names[_clean_repository(line)] = None
        return list(names)

    @override
    def save(self, commit: bool = True) -> Portfolio:
        with transaction.atomic():
            portfolio = super().save(commit)
            names = self.cleaned_data["repositories"]
            portfolio.repositories.exclude(name__in=names).delete()
            PortfolioRepository.objects.bulk_create(
                (PortfolioRepository(portfolio=portfolio, name=name) for name in names), ignore_conflicts=True
            )
        return portfolio


class PortfolioRepositoryForm(forms.ModelForm[PortfolioRepository]):
    """One of a portfolio's repositories, in the admin."""

    class Meta:
        model = PortfolioRepository
        fields = ["name"]

    def clean_name(self) -> str:
        return _clean_repository(self.cleaned_data["name"])
