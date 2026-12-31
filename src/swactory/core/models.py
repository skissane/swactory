"""The controller's queue: jobs, the workers that run them, and their logs.

`swactory.core.jobs` makes jobs and changes their status. Nothing else should.
"""

from dataclasses import dataclass
from datetime import timedelta
from typing import override

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.utils import timezone

from swactory.protocol import (
    LEASE_DURATION,
    MAX_REPOUTILS_REF_LENGTH,
    MAX_REPOUTILS_RESOLVED_LENGTH,
    REPOUTILS_REPOSITORY,
    REPOUTILS_SOURCES,
    is_full_sha,
    validate_repoutils,
)


class Worker(models.Model):
    """A machine that runs jobs."""

    name = models.CharField(max_length=100, unique=True)
    enabled = models.BooleanField(default=True, help_text="Whether it may take new jobs.")
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(null=True, blank=True, editable=False)
    # The SHA-256 of its API token (see `worker_tokens`), or null if it has none.
    token_hash = models.CharField(max_length=64, unique=True, null=True, editable=False)
    cf_access_client_id = models.CharField(
        "Cloudflare Access client ID",
        max_length=100,
        blank=True,
        default="",
        validators=[RegexValidator(r"\A[A-Za-z0-9._-]+\Z", "Enter a service token's client ID.")],
        help_text=(
            "The client ID of the Cloudflare Access service token that this worker may call the controller with,"
            " instead of its own token."
        ),
    )

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["cf_access_client_id"],
                condition=~models.Q(cf_access_client_id=""),
                name="worker_unique_cf_access_client_id",
                violation_error_message="Another worker has this client ID.",
            ),
        ]

    @override
    def __str__(self) -> str:
        return self.name

    @property
    def is_connected(self) -> bool:
        """Whether it called lately, as a worker does every few seconds."""
        return self.last_seen_at is not None and timezone.now() - self.last_seen_at < LEASE_DURATION


class Portfolio(models.Model):
    """A named collection of related repositories, whatever organisations they're in.

    Any worker may run jobs for any portfolio's repositories, and none for other repositories.
    """

    name = models.CharField(max_length=100, unique=True)

    class Meta:
        ordering = ["name"]

    @override
    def __str__(self) -> str:
        return self.name


class PortfolioRepository(models.Model):
    """A GitHub repository in a portfolio. It can be in others too."""

    portfolio = models.ForeignKey(Portfolio, on_delete=models.CASCADE, related_name="repositories")
    # As owner/name in lower case, as in Job.repository.
    name = models.CharField(max_length=200)

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["portfolio", "name"], name="unique_portfolio_repository")]

    @override
    def __str__(self) -> str:
        return self.name


class Job(models.Model):
    """A request to run one repoutils command, and what came of it."""

    class Command(models.TextChoices):
        PLAN_ISSUE = "plan-issue", "Plan an issue"
        IMPLEMENT_ISSUE = "implement-issue", "Implement an issue"
        REVIEW_PR = "review-pr", "Review a pull request"

    class Harness(models.TextChoices):
        """The agents that repoutils can run, by its names for them."""

        AGY = "agy", "Antigravity"
        CODEX = "codex", "Codex"
        CLAUDE = "claude", "Claude Code"

    class Effort(models.TextChoices):
        LOW = "low", "Low"
        MEDIUM = "medium", "Medium"
        HIGH = "high", "High"
        XHIGH = "xhigh", "Extra high"
        MAX = "max", "Max"

    class RepoutilsSource(models.TextChoices):
        BUNDLED = "bundled", "Bundled"
        LATEST = "latest", "Latest release"
        VERSION = "version", "Specific version"
        GIT = "git", "Git ref"

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        # Someone asked to cancel it, and its worker hasn't yet said that it stopped.
        CANCELLING = "cancelling", "Cancelling"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"
        # Its worker went quiet, so nobody knows how far it got. It goes on if the worker comes back.
        LOST = "lost", "Lost"

    command = models.CharField(max_length=20, choices=Command)
    url = models.URLField(help_text="The GitHub issue or pull request.")
    # From the URL, in lower case, as GitHub ignores case in names.
    repository = models.CharField(max_length=200, editable=False)

    # The command's options, each checked, as a worker runs a command made from them.
    harness = models.CharField(max_length=10, choices=Harness)
    model = models.CharField(
        max_length=100,
        blank=True,
        help_text="Leave blank for the agent's default.",
        # It can't start with "-", which would make it another option.
        validators=[RegexValidator(r"\A[A-Za-z0-9][A-Za-z0-9 ._:/@+()\[\]-]*\Z", "Enter a model's name.")],
    )
    effort = models.CharField(
        max_length=10, choices=Effort, blank=True, help_text="Leave blank for the agent's default."
    )
    plan = models.BooleanField(default=False, help_text="Plan the issue first, unless it has a current plan.")
    review = models.BooleanField(default=False, help_text="Review the pull request once its checks finish.")
    repoutils_source = models.CharField(
        "Repoutils version", max_length=10, choices=RepoutilsSource, default=RepoutilsSource.BUNDLED
    )
    repoutils_ref = models.CharField(
        "Version or git ref",
        max_length=MAX_REPOUTILS_REF_LENGTH,
        blank=True,
        default="",
        help_text=f"A PyPI version such as 0.7.0, or a branch, tag or commit of {REPOUTILS_REPOSITORY}.",
    )
    repoutils_resolved = models.CharField(
        max_length=MAX_REPOUTILS_RESOLVED_LENGTH, blank=True, default="", editable=False
    )

    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="jobs"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    status = models.CharField(max_length=20, choices=Status, default=Status.QUEUED, editable=False)
    worker = models.ForeignKey(
        Worker, on_delete=models.PROTECT, null=True, blank=True, editable=False, related_name="jobs"
    )
    # When someone asked to cancel it while it ran, which it remembers even while it's lost.
    cancel_requested_at = models.DateTimeField(null=True, blank=True, editable=False)
    # The secret that proves an update comes from the claim that's running the job.
    lease = models.CharField(max_length=64, blank=True, editable=False)
    lease_expires_at = models.DateTimeField(null=True, blank=True, editable=False)
    started_at = models.DateTimeField(null=True, blank=True, editable=False)
    finished_at = models.DateTimeField(null=True, blank=True, editable=False)
    # Negative if a signal ended the command, as in Python's subprocess.
    exit_code = models.IntegerField(null=True, blank=True, editable=False)
    result = models.TextField(blank=True, editable=False, help_text="What the command printed to standard output.")

    class Meta:
        ordering = ["-pk"]
        indexes = [
            models.Index(fields=["status", "id"], name="job_status_id"),
            models.Index(fields=["repository", "id"], name="job_repository_id"),
            models.Index(fields=["repository", "status", "id"], name="job_repository_status_id"),
        ]

    @override
    def __str__(self) -> str:
        return f"{self.command} {self.url}"

    @property
    def target(self) -> str:
        """The issue or pull request, as GitHub writes it in short."""
        return f"{self.repository}#{self.url.rpartition('/')[2]}"

    @property
    def is_in_portfolio(self) -> bool:
        """Whether a worker may run it."""
        return PortfolioRepository.objects.filter(name=self.repository).exists()

    @property
    def duration(self) -> timedelta | None:
        """How long it ran, or has run so far, in whole seconds."""
        if self.started_at is None:
            return None
        return timedelta(seconds=int(((self.finished_at or timezone.now()) - self.started_at).total_seconds()))

    @property
    def is_final(self) -> bool:
        return self.status in (self.Status.SUCCEEDED, self.Status.FAILED, self.Status.CANCELLED)

    @property
    def can_cancel(self) -> bool:
        """Whether there's any use in asking to cancel it."""
        return not self.is_final and self.cancel_requested_at is None

    @property
    def repoutils_commit_url(self) -> str | None:
        """The GitHub commit URL for a resolved git ref, or None."""
        if self.repoutils_source == self.RepoutilsSource.GIT and is_full_sha(self.repoutils_resolved):
            return f"https://github.com/{REPOUTILS_REPOSITORY}/commit/{self.repoutils_resolved}"
        return None

    @property
    def repoutils_short_resolved(self) -> str:
        """Abbreviated SHA for a full commit hash, or the resolved value as-is."""
        return self.repoutils_resolved[:12] if is_full_sha(self.repoutils_resolved) else self.repoutils_resolved

    @override
    def clean(self) -> None:
        super().clean()
        errors: dict[str, str] = {}
        if self.command != self.Command.IMPLEMENT_ISSUE:
            for field in ("plan", "review"):
                if getattr(self, field):
                    errors[field] = f"Only {self.Command.IMPLEMENT_ISSUE} takes this option."
        if self.harness == self.Harness.CODEX and self.effort == self.Effort.MAX:
            errors["effort"] = "Codex has no max effort."
        if self.repoutils_source in REPOUTILS_SOURCES and (
            error := validate_repoutils(self.repoutils_source, self.repoutils_ref)
        ):
            errors["repoutils_ref"] = error
        if errors:
            raise ValidationError(errors)


class LogLine(models.Model):
    """A line that a job's command printed to standard error."""

    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="log_lines")
    # Numbered by the worker, so that sending a line twice stores it once.
    sequence = models.PositiveIntegerField()
    time = models.DateTimeField(help_text="When the worker read it.")
    text = models.TextField(blank=True)

    class Meta:
        ordering = ["job", "sequence"]
        constraints = [models.UniqueConstraint(fields=["job", "sequence"], name="unique_log_line")]

    @override
    def __str__(self) -> str:
        return self.text


class GitHubLogin(models.Model):
    """The token that staff signed the controller in to GitHub with, of which there's only ever one.

    A token in the SWACTORY_GITHUB_TOKEN setting comes first, as an explicit setting should.
    """

    # GitHub's OAuth tokens are 40 characters now, but GitHub says to allow for up to 255.
    token = models.CharField(max_length=255)
    signed_in_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    signed_in_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(pk=1), name="one_github_login")]

    @override
    def __str__(self) -> str:
        return "The controller's GitHub login"


class UpdateCheck(models.Model):
    """The last check of main and its container image, shared by staff, for the commit that was running."""

    checked_at = models.DateTimeField()
    running_sha = models.CharField(max_length=40, blank=True)
    latest_sha = models.CharField(max_length=40, blank=True)
    # Commits main is ahead of running_sha by: 0 if it's the same, behind or diverged.
    ahead_by = models.PositiveIntegerField(default=0)
    image_published = models.BooleanField(default=False)
    error = models.TextField(blank=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(pk=1), name="one_update_check")]


class UpgradeRecord(models.Model):
    """A completed service run, retained when the host overwrites status.json."""

    class Outcome(models.TextChoices):
        OK = "ok", "Succeeded"
        FAILED = "failed", "Failed"

    started_at = models.DateTimeField(unique=True)
    finished_at = models.DateTimeField(null=True)
    outcome = models.CharField(max_length=16, choices=Outcome)
    from_sha = models.CharField(max_length=40, blank=True)
    to_sha = models.CharField(max_length=40, blank=True)
    exit_code = models.IntegerField(null=True)
    duration_seconds = models.PositiveIntegerField(null=True)
    requested_by = models.CharField(max_length=150, blank=True)

    class Meta:
        ordering = ["-started_at"]


@dataclass(frozen=True)
class CheckCounts:
    """Counts of commit checks in each status bucket."""

    passed: int = 0
    failed: int = 0
    pending: int = 0
    neutral: int = 0


class RepositorySnapshot(models.Model):
    """Cached GitHub metadata for one repository, shared across workers and portfolios."""

    # Normalized lower-case owner/name, matching PortfolioRepository.name and Job.repository.
    repository = models.CharField(max_length=200, unique=True)
    is_archived = models.BooleanField(default=False)

    default_branch = models.CharField(max_length=255, blank=True, default="")
    # 0 for empty repositories; None if never successfully fetched.
    commit_count = models.PositiveIntegerField(null=True, blank=True)
    latest_commit_sha = models.CharField(max_length=40, blank=True, default="")
    latest_commit_url = models.URLField(max_length=500, blank=True, default="")
    latest_commit_at = models.DateTimeField(null=True, blank=True)

    checks_state = models.CharField(max_length=20, blank=True, default="")
    checks = models.JSONField(default=list, blank=True)
    checks_total_count = models.PositiveIntegerField(default=0)

    open_prs = models.PositiveIntegerField(null=True, blank=True)
    open_issues = models.PositiveIntegerField(null=True, blank=True)

    has_repoutils = models.BooleanField(default=False)
    repoutils_version = models.CharField(max_length=100, blank=True, default="")

    fetched_at = models.DateTimeField(null=True, blank=True)
    # Cross-worker lease timestamp while a refresh is in flight.
    refreshing_since = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["repository"]

    @override
    def __str__(self) -> str:
        return self.repository

    @property
    def check_counts(self) -> CheckCounts:
        """Counts of normalized check entries grouped by bucket."""
        passed = failed = pending = neutral = 0
        if isinstance(self.checks, list):
            for entry in self.checks:
                if not isinstance(entry, dict):
                    continue
                match entry.get("bucket"):
                    case "passed":
                        passed += 1
                    case "failed":
                        failed += 1
                    case "pending":
                        pending += 1
                    case "neutral":
                        neutral += 1
        return CheckCounts(passed=passed, failed=failed, pending=pending, neutral=neutral)

    def is_stale(self, ttl: timedelta) -> bool:
        """Whether the snapshot has never been fetched or is older than ttl."""
        return self.fetched_at is None or timezone.now() - self.fetched_at >= ttl
