"""The app's forms."""

from typing import Any

from django import forms
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.forms import BoundField

from swactory.core import jobs
from swactory.core.models import Job

_OPTIONS = ("plan", "review")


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
