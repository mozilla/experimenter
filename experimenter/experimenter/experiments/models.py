import copy
import datetime
import json
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from itertools import chain
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode, urljoin
from uuid import uuid4

import packaging
from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.postgres.aggregates import ArrayAgg
from django.contrib.postgres.fields import ArrayField
from django.core.files.base import ContentFile
from django.core.serializers.json import DjangoJSONEncoder
from django.core.validators import MaxValueValidator
from django.db import models
from django.db.models import Case, F, Prefetch, Q, QuerySet, When
from django.db.models.constraints import UniqueConstraint
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.text import slugify
from prose.fields import RichTextField

from experimenter.base.models import (
    Country,
    Language,
    Locale,
    SiteFlag,
    SiteFlagNameChoices,
)
from experimenter.experiments.constants import (
    ENROLLMENT_FUNNEL_STAGES,
    NIMBUS_TARGETING_CONTEXT_TABLE,
    NIMBUS_TARGETING_CONTEXT_TABLE_FENIX,
    NIMBUS_TARGETING_CONTEXT_TABLE_IOS,
    SIZING_FULL_SQL_TEMPLATE,
    SIZING_FULL_SQL_TEMPLATE_MOBILE,
    SIZING_SAMPLE_ID_MAX,
    SIZING_WINDOW_DAYS,
    BucketRandomizationUnit,
    ChangeEventType,
    NimbusConstants,
    TargetingMultipleKintoCollectionsError,
)
from experimenter.experiments.jexl_to_sql import (
    APP_NAME_TO_JEXL_APP,
    ensure_bool_sql,
    jexl_to_sql,
)
from experimenter.experiments.jexl_utils import format_jexl
from experimenter.experiments.monitoring_utils import (
    check_srm_mismatch,
    check_unenrollment_spike,
)
from experimenter.jetstream.results_manager import ExperimentResultsManager
from experimenter.metrics import NimbusMetrics
from experimenter.nimbus_ui.constants import NimbusUIConstants
from experimenter.projects.models import Project
from experimenter.targeting.constants import TargetingConstants


class FilterMixin:
    def has_filter(self, query_filter):
        return type(self).objects.filter(id=self.id).filter(query_filter).exists()


class NimbusExperimentManager(models.Manager["NimbusExperiment"]):
    def with_related(self):
        return (
            super()
            .get_queryset()
            .select_related(
                "reference_branch",
                "bucket_range",
                "bucket_range__isolation_group",
            )
            .prefetch_related(
                "locales",
                "languages",
                "countries",
                Prefetch(
                    "bucket_range__isolation_group__bucket_ranges",
                    queryset=NimbusBucketRange.objects.filter(
                        experiment__use_group_id=True,
                        experiment__application=NimbusExperiment.Application.DESKTOP,
                    ),
                    to_attr="desktop_group_id_ranges",
                ),
                "branches",
                "branches__feature_values",
                "branches__feature_values__feature_config",
                "branches__screenshots",
                "feature_configs",
                "documentation_links",
                "tags",
            )
        )

    def latest_changed(self):
        return super().get_queryset().order_by("-_updated_date_time")

    def for_collection(self, query, collection):
        return (e for e in query if e.kinto_collection == collection)

    def launch_queue(self, applications, collection):
        return self.for_collection(
            self.filter(
                NimbusExperiment.Filters.IS_LAUNCH_QUEUED,
                application__in=applications,
            ),
            collection,
        )

    def update_queue(self, applications, collection):
        return self.for_collection(
            self.filter(
                NimbusExperiment.Filters.IS_UPDATE_QUEUED,
                application__in=applications,
            ),
            collection,
        )

    def end_queue(self, applications, collection):
        return self.for_collection(
            self.filter(
                NimbusExperiment.Filters.IS_END_QUEUED,
                application__in=applications,
            ),
            collection,
        )

    def waiting(self, applications, collection):
        return self.for_collection(
            self.filter(
                publish_status=NimbusExperiment.PublishStatus.WAITING,
                application__in=applications,
            ),
            collection,
        )

    def waiting_to_launch_queue(self, applications, collection):
        return self.for_collection(
            self.filter(
                NimbusExperiment.Filters.IS_LAUNCHING, application__in=applications
            ),
            collection,
        )

    def waiting_to_update_queue(self, applications, collection):
        return self.for_collection(
            self.filter(
                NimbusExperiment.Filters.IS_UPDATING, application__in=applications
            ),
            collection,
        )

    def waiting_to_end_queue(self, applications, collection):
        return self.for_collection(
            self.filter(NimbusExperiment.Filters.IS_ENDING, application__in=applications),
            collection,
        )

    def with_merged_channel(self):
        return self.get_queryset().annotate(
            merged_channel=Case(
                When(Q(channel__isnull=False) & ~Q(channel=""), then=F("channel")),
                default=F("channels__0"),
                output_field=models.CharField(),
            )
        )


class NimbusExperimentBranchThrough(models.Model):
    parent_experiment = models.ForeignKey(
        "NimbusExperiment",
        on_delete=models.CASCADE,
        related_name="%(class)s_parent",
    )
    child_experiment = models.ForeignKey(
        "NimbusExperiment",
        on_delete=models.CASCADE,
        related_name="%(class)s_child",
    )
    branch_slug = models.SlugField(
        max_length=NimbusConstants.MAX_SLUG_LEN, null=True, blank=True
    )

    class Meta:
        abstract = True
        unique_together = ("parent_experiment", "child_experiment", "branch_slug")


class NimbusExperimentBranchThroughRequired(NimbusExperimentBranchThrough):  # noqa: DJ008
    pass


class NimbusExperimentBranchThroughExcluded(NimbusExperimentBranchThrough):  # noqa: DJ008
    pass


class Tag(models.Model):
    name = models.CharField(max_length=64, unique=True)
    color = models.CharField(max_length=16, default="#cccccc")

    def __str__(self):
        return self.name


class NimbusExperiment(NimbusConstants, TargetingConstants, FilterMixin, models.Model):
    parent = models.ForeignKey["NimbusExperiment"](
        "experiments.NimbusExperiment", models.SET_NULL, blank=True, null=True
    )
    is_rollout = models.BooleanField("Is Experiment a Rollout Flag", default=False)
    is_holdback = models.BooleanField("Is Experiment a Holdback Flag", default=False)
    is_archived = models.BooleanField("Is Experiment Archived Flag", default=False)
    do_rerun = models.BooleanField(default=False)
    do_rerun_timestamp = models.DateTimeField(null=True, blank=True)
    owner = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="owned_nimbusexperiments",
    )
    status = models.CharField(
        "Status",
        max_length=255,
        default=NimbusConstants.Status.DRAFT,
        choices=NimbusConstants.Status.choices,
    )
    status_next = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        choices=NimbusConstants.Status.choices,
    )
    publish_status = models.CharField(
        "Publish Status",
        max_length=255,
        default=NimbusConstants.PublishStatus.IDLE,
        choices=NimbusConstants.PublishStatus.choices,
    )
    name = models.CharField(max_length=255, unique=True)
    slug = models.SlugField(max_length=NimbusConstants.MAX_SLUG_LEN, unique=True)
    public_description = models.TextField("Description", default="")
    risk_mitigation_link = models.URLField(
        "Risk Mitigation Link", max_length=255, blank=True
    )
    is_paused = models.BooleanField("Is Enrollment Paused Flag", default=False)
    is_rollout_dirty = models.BooleanField(
        "Approved Changes Flag", blank=False, null=False, default=False
    )
    rollout_plan_name = models.CharField(
        "Selected Rollout Plan Name", max_length=255, blank=True, default=""
    )
    rollout_advance_observations = models.TextField(
        "Advance Rollout Phase Observations", blank=True, default=""
    )
    rollout_pause_observations = models.TextField(
        "Pause Rollout Observations", blank=True, default=""
    )
    rollout_phase = models.ForeignKey(
        "NimbusRolloutPhase",
        verbose_name="Current Rollout Phase",
        related_name="+",
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
    )
    rollout_phase_next = models.ForeignKey(
        "NimbusRolloutPhase",
        verbose_name="Next Rollout Phase",
        related_name="+",
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
    )
    proposed_duration = models.PositiveIntegerField(
        "Proposed Duration",
        default=NimbusConstants.DEFAULT_PROPOSED_DURATION,
        validators=[MaxValueValidator(NimbusConstants.MAX_DURATION)],
    )
    proposed_enrollment = models.PositiveIntegerField(
        "Proposed Enrollment Duration",
        default=NimbusConstants.DEFAULT_PROPOSED_ENROLLMENT,
        validators=[MaxValueValidator(NimbusConstants.MAX_DURATION)],
    )
    population_percent = models.DecimalField[Decimal](
        "Population Percent", max_digits=7, decimal_places=4, default=0.0
    )
    total_enrolled_clients = models.PositiveIntegerField(
        "Expected Number of Clients", default=0
    )
    firefox_min_version = models.CharField(
        "Minimum Firefox Version",
        max_length=255,
        default=NimbusConstants.Version.NO_VERSION,
        blank=True,
    )

    def default_firefox_version_parsed():
        return [0, 0, 0]

    _firefox_min_version_parsed = ArrayField(
        models.IntegerField(),
        size=3,
        default=default_firefox_version_parsed,
        verbose_name="Firefox Minimum Version (Parsed)",
        help_text="Parsed version as [major, minor, patch] for sorting",
    )
    firefox_max_version = models.CharField(
        "Maximum Firefox Version",
        max_length=255,
        default=NimbusConstants.Version.NO_VERSION,
        blank=True,
    )
    newtab_addon_min_version = models.CharField(
        "Minimum New Tab Addon Version",
        max_length=255,
        default="",
        blank=True,
    )
    application = models.CharField(
        "Application Type",
        max_length=255,
        choices=NimbusConstants.Application.choices,
    )
    channel = models.CharField(
        "Channel Type",
        max_length=255,
        choices=NimbusConstants.Channel.choices,
    )
    channels = ArrayField(
        models.CharField(max_length=255),
        default=list,
        verbose_name="Channels",
    )
    locales = models.ManyToManyField[Locale](
        Locale, blank=True, verbose_name="Supported Locales"
    )
    countries = models.ManyToManyField[Country](
        Country, blank=True, verbose_name="Supported Countries"
    )
    languages = models.ManyToManyField[Language](
        Language, blank=True, verbose_name="Supported Languages"
    )
    exclude_locales = models.BooleanField(
        "Exclude Locales",
        default=False,
        help_text="If True, exclude the selected locales instead of including them",
    )
    exclude_countries = models.BooleanField(
        "Exclude Countries",
        default=False,
        help_text="If True, exclude the selected countries instead of including them",
    )
    exclude_languages = models.BooleanField(
        "Exclude Languages",
        default=False,
        help_text="If True, exclude the selected languages instead of including them",
    )
    is_sticky = models.BooleanField("Sticky Enrollment Flag", default=False)
    projects = models.ManyToManyField[Project](
        Project, blank=True, verbose_name="Supported Projects"
    )
    hypothesis = models.TextField(
        "Hypothesis", default=NimbusConstants.HYPOTHESIS_DEFAULT
    )
    outcomes = ArrayField(
        models.CharField(max_length=255),
        default=list,
        verbose_name="Outcomes",
    )
    segments = ArrayField(
        models.CharField(max_length=255),
        default=list,
        verbose_name="Segments",
    )
    # The metrics picked one at a time, beside the ones an outcome brings with it.
    metrics = ArrayField(
        models.CharField(max_length=255),
        default=list,
        verbose_name="Metrics",
    )
    analysis_start_date = models.DateField("Analysis Start Date", blank=True, null=True)
    analysis_end_date = models.DateField("Analysis End Date", blank=True, null=True)
    feature_configs = models.ManyToManyField["NimbusFeatureConfig"](
        "NimbusFeatureConfig", blank=True, verbose_name="Feature configurations"
    )
    warn_feature_schema = models.BooleanField("Feature Schema Warning", default=False)
    targeting_config_slug = models.CharField(
        "Targeting Configuration Slug",
        max_length=255,
        default=TargetingConstants.TargetingConfig.NO_TARGETING,
    )
    reference_branch = models.OneToOneField["NimbusBranch"](
        "NimbusBranch",
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        verbose_name="Reference Branch",
    )
    published_dto = models.JSONField[dict[str, Any]](
        "Published DTO", encoder=DjangoJSONEncoder, blank=True, null=True
    )
    results_data = models.JSONField[dict[str, Any]](
        "Results Data", encoder=DjangoJSONEncoder, blank=True, null=True
    )
    analysis_data = models.JSONField[dict[str, Any]](
        "Analysis Data",
        encoder=DjangoJSONEncoder,
        blank=True,
        null=True,
        help_text=(
            "JSON data from Highwind analysis "
            "(metadata, segments, per-metric window results, errors)"
        ),
    )
    analysis_last_updated = models.DateTimeField(
        "Analysis Data Last Updated",
        blank=True,
        null=True,
    )
    monitoring_data = models.JSONField[dict[str, Any]](
        "Monitoring Data",
        encoder=DjangoJSONEncoder,
        blank=True,
        null=True,
        help_text=(
            "JSON data from ETL for monitoring "
            "(enrollment/unenrollment counts, reasons, branches)"
        ),
    )
    monitoring_data_updated_at = models.DateTimeField(
        "Monitoring Data Last Updated",
        blank=True,
        null=True,
    )
    sizing_data_updated_at = models.DateTimeField(
        "Sizing Data Last Updated",
        blank=True,
        null=True,
    )
    sizing_data = models.JSONField(
        "Population Sizing Data",
        blank=True,
        null=True,
    )
    risk_partner_related = models.BooleanField(
        "Is a Partner Related Risk Flag", default=None, blank=True, null=True
    )
    risk_revenue = models.BooleanField(
        "Is a Revenue Risk Flag", default=None, blank=True, null=True
    )
    risk_brand = models.BooleanField(
        "Is a Brand Risk Flag", default=None, blank=True, null=True
    )
    risk_message = models.BooleanField(
        "Is a Message Risk Flag", default=None, blank=True, null=True
    )
    risk_ai = models.BooleanField(
        "Is an AI Risk Flag", default=None, blank=True, null=True
    )
    conclusion_recommendations = models.JSONField(
        verbose_name="Conclusion Recommendations", blank=True, null=True, default=list
    )
    takeaways_metric_gain = models.BooleanField(
        "Takeaways Metric Gain Flag", default=False, blank=False, null=False
    )
    takeaways_gain_amount = models.TextField(
        "Takeaways Gain Amount", blank=True, null=True
    )
    takeaways_qbr_learning = models.BooleanField(
        "Takeaways QBR Learning", default=False, blank=False, null=False
    )
    takeaways_summary = RichTextField(blank=True, null=True)
    next_steps = RichTextField(blank=True, null=True)
    project_impact = models.CharField(
        "Project Impact",
        max_length=255,
        blank=True,
        null=True,
        default=None,
        choices=NimbusConstants.ProjectImpact.choices,
    )
    is_first_run = models.BooleanField("Is First Run Flag", default=False)
    is_client_schema_disabled = models.BooleanField(
        "Is Client Schema Disabled Flag", default=False
    )

    # Cached dates
    _updated_date_time = models.DateTimeField(auto_now=True)
    _start_date = models.DateField("Start Date", blank=True, null=True)
    _enrollment_end_date = models.DateField("Enrollment End Date", blank=True, null=True)
    _computed_end_date = models.DateField("Computed End Date", blank=True, null=True)
    _end_date = models.DateField("End Date", blank=True, null=True)

    prevent_pref_conflicts = models.BooleanField(
        "Prevent Preference Conflicts Flag", blank=True, null=True, default=False
    )
    proposed_release_date = models.DateField(
        "Expected Release Date", blank=True, null=True
    )

    is_localized = models.BooleanField("Is Localized Flag", default=False)
    localizations = models.TextField("Localizations", blank=True, null=True)
    published_date = models.DateTimeField("Date First Published", blank=True, null=True)

    required_experiments = models.ManyToManyField["NimbusExperiment"](
        "NimbusExperiment",
        related_name="required_by",
        blank=True,
        verbose_name="Required Experiments",
        through=NimbusExperimentBranchThroughRequired,
        through_fields=("parent_experiment", "child_experiment"),
    )
    excluded_experiments = models.ManyToManyField["NimbusExperiment"](
        "NimbusExperiment",
        related_name="excluded_by",
        blank=True,
        verbose_name="Excluded Experiments",
        through=NimbusExperimentBranchThroughExcluded,
        through_fields=("parent_experiment", "child_experiment"),
    )
    qa_status = models.CharField(
        "QA Status",
        max_length=255,
        default=NimbusConstants.QAStatus.NOT_SET,
        choices=NimbusConstants.QAStatus.choices,
    )
    qa_comment = models.TextField("QA Comment", blank=True, null=True)
    qa_signoff = models.BooleanField("QA Sign-off", default=False)
    vp_signoff = models.BooleanField("VP Sign-off", default=False)
    legal_signoff = models.BooleanField("Legal Sign-off", default=False)
    subscribers = models.ManyToManyField(
        User,
        related_name="subscribed_nimbusexperiments",
        blank=True,
        verbose_name="Subscribers",
    )
    enable_review_slack_notifications = models.BooleanField(
        "Enable Review Slack Notifications",
        default=True,
    )
    use_group_id = models.BooleanField(default=True)
    objects = NimbusExperimentManager()
    is_firefox_labs_opt_in = models.BooleanField(
        "Is Experiment a Firefox Labs Opt-In?", default=False
    )
    firefox_labs_title = models.TextField(
        "The title to display in Firefox Labs (Fluent ID)",
        blank=True,
        null=True,
    )
    firefox_labs_description = models.TextField(
        "The description to display in Firefox Labs (Fluent ID)",
        blank=True,
        null=True,
    )
    firefox_labs_description_links = models.TextField(
        "Firefox Labs Description Links",
        blank=True,
        null=True,
        default=None,
    )
    firefox_labs_group = models.CharField(
        "The group this should appear under in Firefox Labs",
        blank=True,
        null=True,
        max_length=255,
        choices=NimbusConstants.FirefoxLabs.Groups.choices,
    )
    requires_restart = models.BooleanField(
        (
            "Does this experiment require a restart to take effect? "
            "Only used by Firefox Labs."
        ),
        default=False,
    )
    equal_branch_ratio = models.BooleanField(default=True)
    tags = models.ManyToManyField(Tag, blank=True, related_name="experiments")
    qa_run_date = models.DateField("QA Run Date", blank=True, null=True, default=None)
    qa_run_test_plan_url = models.URLField(
        "QA Run Test Plan URL",
        max_length=500,
        blank=True,
        null=True,
        default=None,
    )
    qa_run_testrail_url = models.URLField(
        "QA Run TestRail URL",
        max_length=500,
        blank=True,
        null=True,
        default=None,
    )

    class Meta:
        verbose_name = "Nimbus Experiment"
        verbose_name_plural = "Nimbus Experiments"

    class Filters:
        IS_LAUNCH_QUEUED = Q(
            Q(
                status=NimbusConstants.Status.DRAFT,
                status_next=NimbusConstants.Status.LIVE,
            )
            | Q(
                is_rollout=True,
                status=NimbusConstants.Status.DISABLED,
                status_next=NimbusConstants.Status.LIVE,
            ),
            publish_status=NimbusConstants.PublishStatus.APPROVED,
        )
        IS_LAUNCHING = Q(
            Q(
                status=NimbusConstants.Status.DRAFT,
                status_next=NimbusConstants.Status.LIVE,
            )
            | Q(
                is_rollout=True,
                status=NimbusConstants.Status.DISABLED,
                status_next=NimbusConstants.Status.LIVE,
            ),
            publish_status=NimbusConstants.PublishStatus.WAITING,
        )
        IS_UPDATE_QUEUED = Q(
            status=NimbusConstants.Status.LIVE,
            status_next=NimbusConstants.Status.LIVE,
            publish_status=NimbusConstants.PublishStatus.APPROVED,
        )
        IS_UPDATING = Q(
            status=NimbusConstants.Status.LIVE,
            status_next=NimbusConstants.Status.LIVE,
            publish_status=NimbusConstants.PublishStatus.WAITING,
        )
        IS_END_QUEUED = Q(
            Q(
                status=NimbusConstants.Status.LIVE,
                status_next=NimbusConstants.Status.COMPLETE,
            )
            | Q(
                is_rollout=True,
                status=NimbusConstants.Status.LIVE,
                status_next=NimbusConstants.Status.DISABLED,
            ),
            publish_status=NimbusConstants.PublishStatus.APPROVED,
        )
        IS_ENDING = Q(
            Q(
                status=NimbusConstants.Status.LIVE,
                status_next=NimbusConstants.Status.COMPLETE,
            )
            | Q(
                is_rollout=True,
                status=NimbusConstants.Status.LIVE,
                status_next=NimbusConstants.Status.DISABLED,
            ),
            publish_status=NimbusConstants.PublishStatus.WAITING,
        )
        SHOULD_ALLOCATE_BUCKETS = Q(
            Q(status=NimbusConstants.Status.PREVIEW)
            | Q(
                status=NimbusConstants.Status.DRAFT,
                publish_status=NimbusConstants.PublishStatus.APPROVED,
            )
            | Q(
                is_rollout=True,
                status=NimbusConstants.Status.LIVE,
                status_next=NimbusConstants.Status.LIVE,
                publish_status=NimbusConstants.PublishStatus.APPROVED,
            )
        )

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if self.firefox_min_version:
            try:
                parsed = NimbusConstants.Version.parse(self.firefox_min_version)
                self._firefox_min_version_parsed = [
                    parsed.major,
                    parsed.minor,
                    parsed.micro,
                ]
            except Exception:
                pass

        super().save(*args, **kwargs)

    def apply_lifecycle_state(self, lifecycle_state):
        for name, value in lifecycle_state.value.items():
            setattr(self, name, value)

    def get_absolute_url(self):
        return reverse("nimbus-ui-detail", kwargs={"slug": self.slug})

    @cached_property
    def is_new_rollout_ui_enabled(self):
        return SiteFlag.objects.filter(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        ).exists()

    @property
    def uses_new_rollout_ui(self):
        return (
            self.is_rollout
            and not self.is_firefox_labs_opt_in
            and self.is_new_rollout_ui_enabled
        )

    def get_detail_url(self):
        if self.uses_new_rollout_ui:
            return reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": self.slug})

        return reverse("nimbus-ui-detail", kwargs={"slug": self.slug})

    def get_new_ui_detail_url(self):
        if self.is_rollout:
            url_name = "new-nimbus-ui-rollout-detail"
        else:
            url_name = "new-nimbus-ui-experiment-detail"

        return reverse(url_name, kwargs={"slug": self.slug})

    @property
    def uses_new_ui(self):
        if self.is_rollout:
            return self.uses_new_rollout_ui

        return not self.is_firefox_labs_opt_in

    def get_history_url(self):
        return reverse("nimbus-ui-history", kwargs={"slug": self.slug})

    def get_update_overview_url(self):
        return reverse("nimbus-ui-update-overview", kwargs={"slug": self.slug})

    def get_update_branches_url(self):
        return reverse("nimbus-ui-update-branches", kwargs={"slug": self.slug})

    def get_update_metrics_url(self):
        return reverse("nimbus-ui-update-metrics", kwargs={"slug": self.slug})

    def get_update_audience_url(self):
        return reverse("nimbus-ui-update-audience", kwargs={"slug": self.slug})

    def get_detail_preview_recipe_json_url(self):
        return f"{self.get_detail_url()}#preview-recipe-json"

    def get_results_url(self):
        return reverse("nimbus-ui-results", kwargs={"slug": self.slug})

    @property
    def latest_change(self):
        return self.changes.order_by("-changed_on").first()

    @property
    def experiment_url(self):
        return urljoin(f"https://{settings.HOSTNAME}", self.get_detail_url())

    @property
    def results_url(self):
        return urljoin(f"https://{settings.HOSTNAME}", self.get_results_url())

    def _get_targeting_min_version(self):
        expressions = []

        version_key = "version"
        if self.application != self.Application.DESKTOP:
            version_key = "app_version"

        min_version_supported = True
        if self.application in self.TARGETING_APPLICATION_SUPPORTED_VERSION:
            supported_version = self.TARGETING_APPLICATION_SUPPORTED_VERSION[
                self.application
            ]
            min_version_supported = NimbusExperiment.Version.parse(
                self.firefox_min_version
            ) >= NimbusExperiment.Version.parse(supported_version)

        if min_version_supported and self.firefox_min_version:
            expressions.append(
                f"{version_key}|versionCompare('{self.firefox_min_version}') >= 0"
            )

        return expressions

    def _get_targeting_max_version(self):
        expressions = []

        version_key = "version"
        if self.application != self.Application.DESKTOP:
            version_key = "app_version"

        max_version_supported = True
        if self.application in self.TARGETING_APPLICATION_SUPPORTED_VERSION:
            supported_version = self.TARGETING_APPLICATION_SUPPORTED_VERSION[
                self.application
            ]
            max_version_supported = NimbusExperiment.Version.parse(
                self.firefox_max_version
            ) >= NimbusExperiment.Version.parse(supported_version)

        if max_version_supported and self.firefox_max_version:
            # HACK: tweak the min version to better match max version pattern
            max_version = self.firefox_max_version.replace("!", "*")
            expressions.append(f"{version_key}|versionCompare('{max_version}') <= 0")

        return expressions

    def _get_targeting_newtab_addon_min_version(self):
        expressions = []

        if self.is_desktop and (min_version := self.newtab_addon_min_version):
            expressions.append(f"newtabAddonVersion|versionCompare('{min_version}') >= 0")

        return expressions

    def get_branch_feature_prefs(self):
        branch_prefs = set()

        for feature_config in self.feature_configs.all():
            feature_prefs = feature_config.schemas.get(version=None).set_pref_vars
            feature_values = NimbusBranchFeatureValue.objects.filter(
                branch__experiment=self, feature_config=feature_config
            ).values_list("value", flat=True)

            if feature_prefs and feature_values:
                try:
                    branch_variables = {
                        key for value in feature_values for key in json.loads(value)
                    }
                except json.JSONDecodeError:
                    continue

                branch_prefs.update(
                    (feature_config.slug, variable, feature_prefs[variable])
                    for variable in branch_variables
                    if variable in feature_prefs
                )

        return branch_prefs

    def get_branch_pref_flips_prefs(self):
        pref_flips_prefs = set()

        pref_flips_feature = self.feature_configs.filter(
            slug=self.DESKTOP_PREFFLIPS_SLUG
        ).first()

        if pref_flips_feature is not None:
            feature_values = NimbusBranchFeatureValue.objects.filter(
                branch__experiment=self, feature_config=pref_flips_feature
            ).values_list("value", flat=True)

            for value in feature_values:
                try:
                    parsed_value = json.loads(value)
                except json.JSONDecodeError:
                    continue

                if not isinstance(parsed_value, dict):
                    continue

                pref_names = parsed_value.get("prefs", {})
                if not isinstance(pref_names, dict):
                    continue

                pref_flips_prefs.update(
                    (pref_flips_feature.slug, pref) for pref in pref_names
                )

        return pref_flips_prefs

    def _get_targeting_pref_conflicts(self):
        if self.prevent_pref_conflicts:
            return list({pref for _, _, pref in self.get_branch_feature_prefs()})

        return []

    # This is the full JEXL expression processed by clients
    @property
    def targeting(self):
        if self.published_dto:
            return self.published_dto.get("targeting", self.PUBLISHED_TARGETING_MISSING)

        sticky_expressions = []
        expressions = []

        if self.targeting_config and self.targeting_config.targeting:
            sticky_expressions.append(self.targeting_config.targeting)

        if self.is_desktop and self.channels:
            channels = json.dumps(sorted(self.channels))
            expressions.append(f"browserSettings.update.channel in {channels}")

        sticky_expressions.extend(self._get_targeting_min_version())
        expressions.extend(self._get_targeting_max_version())
        sticky_expressions.extend(self._get_targeting_newtab_addon_min_version())

        if locales := self.locales.all():
            locales = [locale.code for locale in sorted(locales, key=lambda l: l.code)]
            locales_expression = f"locale in {locales}"
            if self.exclude_locales:
                locales_expression = f"({locales_expression}) != true"
            sticky_expressions.append(locales_expression)

        if languages := self.languages.all():
            languages = [
                language.code for language in sorted(languages, key=lambda l: l.code)
            ]
            languages_expression = f"language in {languages}"
            if self.exclude_languages:
                languages_expression = f"({languages_expression}) != true"
            sticky_expressions.append(languages_expression)

        if countries := self.countries.all():
            countries = [
                country.code for country in sorted(countries, key=lambda c: c.code)
            ]
            countries_expression = f"region in {countries}"
            if self.exclude_countries:
                countries_expression = f"({countries_expression}) != true"
            sticky_expressions.append(countries_expression)

        enrollments_map_key = "enrollments_map"
        if self.is_desktop:
            enrollments_map_key = "enrollmentsMap"

        if excluded_experiments := NimbusExperimentBranchThroughExcluded.objects.filter(
            parent_experiment=self
        ).order_by("id"):
            for excluded in excluded_experiments:
                if excluded.branch_slug:
                    sticky_expressions.append(
                        f"({enrollments_map_key}['{excluded.child_experiment.slug}'] "
                        f"== '{excluded.branch_slug}') == false"
                    )
                else:
                    sticky_expressions.append(
                        f"('{excluded.child_experiment.slug}' in enrollments) == false"
                    )

        if required_experiments := NimbusExperimentBranchThroughRequired.objects.filter(
            parent_experiment=self
        ).order_by("id"):
            required_expressions = []
            for required in required_experiments:
                if required.branch_slug:
                    required_expressions.append(
                        f"{enrollments_map_key}['{required.child_experiment.slug}'] "
                        f"== '{required.branch_slug}'"
                    )
                else:
                    required_expressions.append(
                        f"'{required.child_experiment.slug}' in enrollments"
                    )
            required_expression = " || ".join([f"({e})" for e in required_expressions])
            sticky_expressions.append(f"({required_expression})")

        if self.is_sticky and sticky_expressions:
            expressions.append(
                make_sticky_targeting_expression(
                    self.is_desktop, self.is_rollout, sticky_expressions, self.slug
                )
            )
        else:
            expressions.extend(sticky_expressions)

        if prefs := self._get_targeting_pref_conflicts():
            expressions.append(
                make_sticky_targeting_expression(
                    self.is_desktop,
                    self.is_rollout,
                    (f"!('{pref}'|preferenceIsUserSet)" for pref in sorted(prefs)),
                    self.slug,
                )
            )

        if self.risk_ai and self.is_desktop:
            expressions.append(
                "'browser.ai.control.default'|preferenceValue == 'available'"
            )

        if self.risk_ai and self.is_mobile:
            expressions.append("user_disabled_ai == false")

        #  If there is no targeting defined all clients should match, so we return "true"
        return (
            " && ".join(f"({expression})" for expression in expressions)
            if expressions
            else "true"
        )

    @property
    def targeting_formatted(self):
        return format_jexl(self.targeting)

    @property
    def application_config(self):
        if self.application:
            return self.APPLICATION_CONFIGS[self.application]

    @property
    def targeting_config(self):
        if (
            self.targeting_config_slug is not None
            and self.targeting_config_slug in self.TARGETING_CONFIGS
        ):
            return self.TARGETING_CONFIGS[self.targeting_config_slug]

    @property
    def treatment_branches(self):
        branches = self.branches.order_by("id")
        if self.reference_branch:
            branches = branches.exclude(id=self.reference_branch.id)
        return list(branches)

    @property
    def is_desktop(self):
        return self.application == self.Application.DESKTOP

    @property
    def is_mobile(self):
        return self.Application.is_mobile(self.application)

    @property
    def is_draft(self):
        return (
            self.status == self.Status.DRAFT
            and self.publish_status == self.PublishStatus.IDLE
        )

    @property
    def is_review(self):
        return (
            self.status == self.Status.DRAFT
            and self.publish_status == self.PublishStatus.REVIEW
        )

    @property
    def is_review_timeline(self):
        return self.status in {
            self.Status.DRAFT,
            self.Status.PREVIEW,
        } and self.publish_status in {
            self.PublishStatus.REVIEW,
            self.PublishStatus.APPROVED,
            self.PublishStatus.WAITING,
        }

    @property
    def is_preview(self):
        return self.status == self.Status.PREVIEW

    @property
    def is_enrolling(self):
        return self.status == self.Status.LIVE and not self.is_paused_published

    @property
    def is_complete(self):
        return self.status == self.Status.COMPLETE

    @property
    def is_observation(self):
        return self.status == self.Status.LIVE and self.is_paused_published

    @property
    def has_observed(self):
        return self.is_complete and bool(
            self.actual_enrollment_end_date or self.is_paused_published
        )

    @property
    def is_started(self):
        return self.status in (self.Status.LIVE, self.Status.COMPLETE)

    @property
    def can_draft_to_preview(self):
        return self.is_draft and not self.is_review and self.can_publish_to_preview

    @property
    def can_draft_to_review(self):
        return self.can_draft_to_preview

    @property
    def can_preview_to_draft(self):
        return self.is_preview

    @property
    def can_preview_to_review(self):
        return self.is_preview

    def should_show_remote_settings_pending(self, reviewer):
        return self.publish_status in (
            self.PublishStatus.APPROVED,
            self.PublishStatus.WAITING,
        ) and self.can_review(reviewer)

    @property
    def rejection_block(self):
        rejection = self.changes.latest_rejection()
        if not rejection:
            return None

        flow_key = None
        if self.is_rollout:
            if rejection.old_status == self.Status.DRAFT:
                flow_key = "LAUNCH_ROLLOUT"
            elif rejection.old_status == self.Status.LIVE:
                if rejection.old_status_next == self.Status.DISABLED:
                    flow_key = "DISABLE_ROLLOUT"
                elif self.is_rollout_with_phases:
                    flow_key = "ADVANCE_ROLLOUT_PHASE"
                elif rejection.old_status_next == self.Status.LIVE:
                    flow_key = "END_ENROLLMENT"
                else:
                    flow_key = "END_EXPERIMENT"
            elif (
                rejection.old_status == self.Status.DISABLED
                and self.is_rollout_with_phases
            ):
                flow_key = "START_ROLLOUT_PHASE"
        else:
            if rejection.old_status == self.Status.DRAFT:
                flow_key = "LAUNCH_EXPERIMENT"
            elif rejection.old_status == self.Status.LIVE:
                if rejection.old_status_next == self.Status.LIVE:
                    flow_key = "END_ENROLLMENT"
                else:
                    flow_key = "END_EXPERIMENT"

        if flow_key is None:
            return None

        return {
            "action": NimbusUIConstants.ReviewRequestMessages[flow_key].value,
            "email": rejection.changed_by.email,
            "date": rejection.changed_on,
            "message": rejection.message,
        }

    def review_messages(self):
        if self.status_next == self.Status.COMPLETE and self.is_rollout:
            return NimbusUIConstants.ReviewRequestMessages.END_ROLLOUT.value
        elif self.status_next == self.Status.COMPLETE:
            return NimbusUIConstants.ReviewRequestMessages.END_EXPERIMENT.value
        elif self.is_paused:
            return NimbusUIConstants.ReviewRequestMessages.END_ENROLLMENT.value
        elif self.is_rollout and self.is_rollout_dirty:
            return NimbusUIConstants.ReviewRequestMessages.UPDATE_ROLLOUT.value
        elif self.is_rollout:
            return NimbusUIConstants.ReviewRequestMessages.LAUNCH_ROLLOUT.value
        else:
            return NimbusUIConstants.ReviewRequestMessages.LAUNCH_EXPERIMENT.value

    @property
    def remote_settings_pending_message(self):
        if self.publish_status in (
            self.PublishStatus.APPROVED,
            self.PublishStatus.WAITING,
        ):
            return self.review_messages()

    @property
    def should_show_timeout_message(self):
        return self.changes.latest_timeout()

    @property
    def should_show_end_enrollment(self):
        # If these conditions change then you must update
        # `LiveToEndEnrollmentForm.clean`.
        return self.is_enrolling and (not self.is_rollout or self.is_firefox_labs_opt_in)

    @property
    def should_show_end_experiment(self):
        return (
            self.status == self.Status.LIVE
            and self.publish_status != self.PublishStatus.REVIEW
        )

    @property
    def should_show_rollout_request_update(self):
        return self.status == self.Status.LIVE and self.is_rollout

    @property
    def is_end_experiment_requested(self):
        return (
            self.status == self.Status.LIVE
            and self.status_next == self.Status.COMPLETE
            and self.publish_status == self.PublishStatus.REVIEW
        )

    @property
    def is_rollout_update_requested(self):
        return (
            self.status == self.Status.LIVE
            and self.status_next == self.Status.LIVE
            and self.publish_status == self.PublishStatus.REVIEW
            and self.is_rollout
            and self.is_rollout_dirty
        )

    @property
    def latest_review_requested_by(self):
        review_request = self.changes.latest_review_request()
        if review_request:
            return review_request.changed_by.email

    @cached_property
    def draft_date(self):
        if change := self.changes.all().order_by("changed_on").first():
            return change.changed_on.date()

    @cached_property
    def preview_date(self):
        if change := (
            self.changes.filter(new_status=self.Status.PREVIEW)
            .order_by("changed_on")
            .first()
        ):
            return change.changed_on.date()

    @cached_property
    def review_date(self):
        if change := (
            self.changes.filter(
                new_status=self.Status.DRAFT, new_publish_status=self.PublishStatus.REVIEW
            )
            .order_by("changed_on")
            .first()
        ):
            return change.changed_on.date()

    @property
    def start_date(self):
        if self._start_date is not None:
            return self._start_date

        if self.is_started:
            if (
                start_changelog := self.changes.all()
                .filter(
                    old_status=self.Status.DRAFT,
                    new_status=self.Status.LIVE,
                )
                .order_by("-changed_on")
                .first()
            ):
                return start_changelog.changed_on.date()

    @property
    def effective_analysis_start_date(self):
        # What Highwind analyses from: the override when an owner set one, otherwise
        # the day the experiment actually started.
        return self.analysis_start_date or self.start_date

    @property
    def effective_analysis_end_date(self):
        return self.analysis_end_date or self.end_date

    @property
    def resolved_metrics(self):
        # Everything Highwind computes for this experiment: the guardrails, which an
        # experiment cannot opt out of, whatever its outcomes bring, and the metrics
        # chosen one at a time. A metric named by two outcomes is computed once.
        # Sorted because nothing here reads an order, and a stable one keeps the API
        # from reporting a different list each time it is asked.
        catalog = NimbusMetrics.by_application(self.application)
        outcome_metrics = {outcome.slug: outcome.metrics for outcome in catalog.outcomes}

        resolved = set(catalog.guardrails)
        for outcome in self.outcomes:
            resolved.update(outcome_metrics.get(outcome, []))
        resolved.update(self.metrics)

        return sorted(resolved)

    @property
    def release_date(self):
        if self.is_first_run:
            return self.proposed_release_date

    @property
    def enrollment_start_date(self):
        return self.release_date or self.start_date

    @property
    def launch_month(self):
        if self.enrollment_start_date is not None:
            return self.enrollment_start_date.strftime("%B")

    @property
    def end_date(self):
        if self._end_date is not None:
            return self._end_date

        if self.status == self.Status.COMPLETE:
            if (
                end_changelog := self.changes.all()
                .filter(old_status=self.Status.LIVE, new_status=self.Status.COMPLETE)
                .order_by("-changed_on")
                .first()
            ):
                return end_changelog.changed_on.date()

    @property
    def is_setup_complete(self):
        return not self.is_draft

    @property
    def is_preview_complete(self):
        return self.has_launched

    @property
    def days_since_enrollment_start(self):
        if self.enrollment_start_date is not None:
            return (datetime.date.today() - self.enrollment_start_date).days

    @property
    def enrollment_percent_completion(self):
        if self.days_since_enrollment_start is not None and self.computed_enrollment_days:
            percent = (
                self.days_since_enrollment_start / self.computed_enrollment_days
            ) * 100
            return min(round(percent), 100.0)

    @property
    def days_since_observation_start(self):
        if (
            enrollment_end_date := (
                self.actual_enrollment_end_date or self.computed_enrollment_end_date
            )
        ) is not None:
            return (datetime.date.today() - enrollment_end_date).days

    @property
    def observation_percent_completion(self):
        if (
            self.days_since_observation_start is not None
            and self.computed_observations_days
        ):
            percent = (
                self.days_since_observation_start / self.computed_observations_days
            ) * 100
            return min(round(percent), 100.0)

    @property
    def proposed_enrollment_end_date(self):
        if (
            self.proposed_enrollment is not None
            and self.enrollment_start_date is not None
        ):
            return self.enrollment_start_date + datetime.timedelta(
                days=self.proposed_enrollment
            )

    @property
    def proposed_end_date(self):
        if self.proposed_duration is not None and self.enrollment_start_date is not None:
            proposed_observation_duration = (
                self.proposed_duration - self.proposed_enrollment
            )
            total_duration = self.computed_enrollment_days + proposed_observation_duration
            return self.enrollment_start_date + datetime.timedelta(days=total_duration)

    @property
    def computed_enrollment_days(self):
        enrollment_start = self.enrollment_start_date
        if self._enrollment_end_date is not None and enrollment_start is not None:
            return (self._enrollment_end_date - enrollment_start).days

        if self.is_paused:
            if last_changed_on := (
                self.changes.filter(
                    old_status=self.Status.LIVE,
                    new_status=self.Status.LIVE,
                    new_status_next=None,
                    new_publish_status=self.PublishStatus.IDLE,
                    experiment_data__isnull=False,
                    experiment_data__is_paused=True,
                )
                .order_by("changed_on")
                .values_list("changed_on")
                .last()
            ):
                return (last_changed_on[0].date() - enrollment_start).days

        if self.end_date:
            return self.computed_duration_days

        return self.proposed_enrollment

    @property
    def computed_enrollment_end_date(self):
        if (
            self.computed_enrollment_days is not None
            and self.enrollment_start_date is not None
        ):
            return self.enrollment_start_date + datetime.timedelta(
                days=self.computed_enrollment_days
            )

    @property
    def actual_enrollment_end_date(self):
        return self._enrollment_end_date or None

    def _get_computed_end_date(self):
        return self.end_date or self.proposed_end_date

    def update_computed_end_date(self, end_date=None):
        self._computed_end_date = end_date or self._get_computed_end_date()
        self.save(update_fields=["_computed_end_date"])

    @property
    def computed_end_date(self):
        if self.status == self.Status.DRAFT:
            return None

        if self._computed_end_date:
            if self.start_date is not None and self._computed_end_date >= self.start_date:
                return self._computed_end_date

        return self._get_computed_end_date()

    @property
    def computed_draft_days(self):
        if self.draft_date and self.preview_date is not None:
            return (self.preview_date - self.draft_date).days
        elif self.draft_date and self.review_date is not None:
            return (self.review_date - self.draft_date).days

    @property
    def computed_preview_days(self):
        if self.preview_date and self.review_date is not None:
            return (self.review_date - self.preview_date).days

    @property
    def computed_review_days(self):
        if self.review_date and self.enrollment_start_date is not None:
            return (self.enrollment_start_date - self.review_date).days

    @property
    def enrollment_duration(self):
        if self.computed_end_date and self.enrollment_start_date is not None:
            return (
                self.enrollment_start_date.strftime("%Y-%m-%d")
                + " to "
                + self.computed_end_date.strftime("%Y-%m-%d")
            )
        return self.proposed_duration

    @property
    def computed_duration_days(self):
        if self.computed_end_date and self.enrollment_start_date is not None:
            return (self.computed_end_date - self.enrollment_start_date).days
        return self.proposed_duration

    @property
    def computed_observations_days(self):
        if (
            enrollment_end_date := (
                self.actual_enrollment_end_date or self.computed_enrollment_end_date
            )
        ) and self.computed_end_date:
            return (self.computed_end_date - enrollment_end_date).days

    @property
    def is_live_rollout(self):
        return self.is_rollout and (self.is_enrolling or self.is_observation)

    @property
    def is_rollout_with_phases(self):
        return self.is_rollout and self.rollout_phases.exists()

    @property
    def is_disabled(self):
        return self.status == self.Status.DISABLED

    @property
    def is_rolling_out(self):
        return self.is_rollout and (self.is_live_rollout or self.is_disabled)

    @property
    def has_launched(self):
        return self.status not in (self.Status.DRAFT, self.Status.PREVIEW)

    @property
    def has_pending_rollout_transition(self):
        return self.is_rollout and self.publish_status != self.PublishStatus.IDLE

    @property
    def current_rollout_phase_display(self):
        for phase in self.annotated_rollout_phases():
            if phase.is_current:
                return phase
        return None

    @property
    def next_rollout_phase(self):
        if self.rollout_phase_next_id is not None:
            return self.rollout_phase_next

        phases = list(self.rollout_phases.all())
        if not phases:
            return None

        if self.rollout_phase_id is None:
            return phases[0]

        phase_ids = [phase.id for phase in phases]
        current_index = phase_ids.index(self.rollout_phase_id)
        next_index = current_index + 1
        return phases[next_index] if next_index < len(phases) else None

    @property
    def next_rollout_phase_number(self):
        next_phase = self.next_rollout_phase
        if next_phase is None:
            return None

        phase_ids = [phase.id for phase in self.rollout_phases.all()]
        return phase_ids.index(next_phase.id) + 1

    @property
    def should_advance_rollout_phase(self):
        if not self.is_rolling_out or self.has_pending_rollout_transition:
            return False

        if self.rollout_phase_next_id is not None:
            return False

        next_phase = self.next_rollout_phase
        if next_phase is None:
            return False

        if next_phase.start_date is None:
            return False

        return datetime.date.today() >= next_phase.start_date

    @property
    def rollout_review_controls(self):
        if self.publish_status != self.PublishStatus.REVIEW:
            return None

        transitions = {
            (self.Status.DRAFT, self.Status.LIVE): {
                "action_label": "Launch Rollout",
                "approve_url": "nimbus-ui-new-draft-review-to-approve-rollout",
                "reject_url": "nimbus-ui-new-draft-review-to-reject-rollout",
                "approval_blocked_by_setup_issues": True,
            },
            (self.Status.LIVE, self.Status.LIVE): {
                "action_label": "Advance to Next Phase",
                "approve_url": "nimbus-ui-new-approve-advance-phase-review-rollout",
                "reject_url": "nimbus-ui-new-reject-advance-phase-review-rollout",
                "approval_blocked_by_setup_issues": True,
            },
            (self.Status.LIVE, self.Status.DISABLED): {
                "action_label": "Disable Rollout",
                "approve_url": "nimbus-ui-new-live-to-disabled-review-approve-rollout",
                "reject_url": "nimbus-ui-new-live-to-disabled-review-reject-rollout",
                "approval_blocked_by_setup_issues": False,
            },
            (self.Status.DISABLED, self.Status.LIVE): {
                "action_label": "Start Next Phase",
                "approve_url": "nimbus-ui-new-disabled-to-live-review-approve-rollout",
                "reject_url": "nimbus-ui-new-disabled-to-live-review-reject-rollout",
                "approval_blocked_by_setup_issues": True,
            },
        }
        return transitions.get((self.status, self.status_next))

    @property
    def experiment_review_controls(self):
        if self.publish_status != self.PublishStatus.REVIEW:
            return None

        transitions = {
            (self.Status.DRAFT, self.Status.LIVE): {
                "action_label": "Launch Experiment",
                "approve_url": "nimbus-ui-new-review-to-approve",
                "reject_url": "nimbus-ui-new-review-to-draft",
                "approval_blocked_by_setup_issues": True,
            },
            (self.Status.LIVE, self.Status.LIVE): {
                "action_label": "Start Observation",
                "approve_url": "nimbus-ui-new-approve-end-enrollment",
                "reject_url": "nimbus-ui-new-cancel-end-enrollment",
                "approval_blocked_by_setup_issues": False,
            },
            (self.Status.LIVE, self.Status.COMPLETE): {
                "action_label": "End Experiment",
                "approve_url": "nimbus-ui-new-approve-end-experiment",
                "reject_url": "nimbus-ui-new-cancel-end-experiment",
                "approval_blocked_by_setup_issues": False,
            },
        }
        return transitions.get((self.status, self.status_next))

    @property
    def sidebar_review_controls(self):
        if self.is_rollout:
            return self.rollout_review_controls
        return self.experiment_review_controls

    def experiment_plan_phases(self):
        status = NimbusUIConstants.RolloutPhaseStatus
        enrollment_days = self.proposed_enrollment
        observation_days = max(self.proposed_duration - enrollment_days, 0)

        if self.is_complete or self.is_observation:
            enrollment_status = status.COMPLETE
        elif self.is_enrolling:
            enrollment_status = status.IN_PROGRESS
        else:
            enrollment_status = status.NOT_STARTED

        if self.is_complete:
            observation_status = status.COMPLETE
        elif self.is_observation:
            observation_status = status.IN_PROGRESS
        else:
            observation_status = status.NOT_STARTED

        enrollment_end_date = (
            self.actual_enrollment_end_date or self.proposed_enrollment_end_date
        )
        if self.end_date:
            observation_end_date = self.end_date
        elif enrollment_end_date:
            observation_end_date = enrollment_end_date + datetime.timedelta(
                days=observation_days
            )
        else:
            observation_end_date = None

        return [
            NimbusExperimentPlanPhase(
                name="Enrollment",
                planned_days=enrollment_days,
                card_status=enrollment_status,
                effective_start_date=self.enrollment_start_date,
                end_date=enrollment_end_date,
            ),
            NimbusExperimentPlanPhase(
                name="Observation",
                planned_days=observation_days,
                card_status=observation_status,
                effective_start_date=enrollment_end_date,
                end_date=observation_end_date,
            ),
        ]

    def annotated_rollout_phases(self):
        phases = list(self.rollout_phases.all())
        current_index = None
        if self.rollout_phase_id is not None:
            for i, phase in enumerate(phases):
                if phase.id == self.rollout_phase_id:
                    current_index = i
                    break
        for i, phase in enumerate(phases):
            if current_index is None or i > current_index:
                phase.card_status = NimbusUIConstants.RolloutPhaseStatus.NOT_STARTED
            elif i == current_index:
                if self.is_complete:
                    phase.card_status = NimbusUIConstants.RolloutPhaseStatus.COMPLETE
                elif self.is_disabled:
                    phase.card_status = NimbusUIConstants.RolloutPhaseStatus.DISABLED
                else:
                    phase.card_status = NimbusUIConstants.RolloutPhaseStatus.IN_PROGRESS
            else:
                phase.card_status = NimbusUIConstants.RolloutPhaseStatus.COMPLETE
            phase.card_status_display = NimbusUIConstants.ROLLOUT_PHASE_STATUS_DISPLAY[
                phase.card_status
            ]
            phase.is_current = (
                phase.card_status in NimbusUIConstants.RolloutPhaseStatus.CURRENT
            )
            phase.number = i + 1
        return phases

    def advance_rollout_phase(self):
        if not self.is_rollout_with_phases or self.rollout_phase_next_id is None:
            return

        today = timezone.now().date()
        current_phase = self.rollout_phase
        next_phase = self.next_rollout_phase

        if next_phase is None or (
            current_phase is None and not next_phase.population_percent
        ):
            return

        resuming = self.status == NimbusExperiment.Status.DISABLED
        if current_phase is not None and not resuming:
            current_phase.end_date = today
            if current_phase.actual_start_date:
                current_phase.start_date = current_phase.actual_start_date
            current_phase.save()

        next_phase.actual_start_date = today
        next_phase.save()
        self.rollout_phase = next_phase
        self.rollout_phase_next = None
        self.population_percent = next_phase.population_percent
        self.save(
            update_fields=["rollout_phase", "rollout_phase_next", "population_percent"]
        )

    def stage_rollout_phase_advance(self):
        if not self.is_rollout_with_phases:
            return None

        next_phase = self.next_rollout_phase

        if next_phase is None:
            return None

        if self.rollout_phase_id is None and not next_phase.population_percent:
            return None

        self.rollout_phase_next = next_phase
        self.population_percent = next_phase.population_percent
        self.save(update_fields=["rollout_phase_next", "population_percent"])
        return next_phase

    def revert_staged_rollout_phase_advance(self):
        if not self.is_rollout_with_phases or self.rollout_phase_next_id is None:
            return

        self.rollout_phase_next = None
        self.population_percent = (
            self.rollout_phase.population_percent if self.rollout_phase else 0
        )
        self.save(update_fields=["rollout_phase_next", "population_percent"])

    def end_current_rollout_phase(self):
        if not self.is_rollout_with_phases:
            return
        current_phase = self.rollout_phase
        if current_phase is None:
            return

        today = timezone.now().date()

        current_phase.end_date = today
        if current_phase.actual_start_date:
            current_phase.start_date = current_phase.actual_start_date
        current_phase.save()

    @property
    def is_missing_takeaway_info(self):
        return (
            self.is_complete
            and not (self.takeaways_summary and self.takeaways_summary.strip())
            and not self.conclusion_recommendations
        )

    def can_edit_overview(self):
        return self.is_draft

    def can_edit_branches(self):
        return self.is_draft

    def can_edit_metrics(self):
        return self.is_draft

    def can_edit_audience(self):
        return self.is_draft or (self.is_live_rollout and self.is_enrolling)

    def sidebar_links(self, current_path):
        return [
            {
                "title": "Summary",
                "link": self.get_detail_url(),
                "icon": "fa-regular fa-paper-plane",
                "active": current_path == self.get_detail_url(),
                "disabled": False,
            },
            {
                "title": "History",
                "link": self.get_history_url(),
                "icon": "fa-solid fa-network-wired",
                "active": current_path == self.get_history_url(),
                "disabled": False,
            },
            {
                "title": "Results",
                "link": self.get_results_url(),
                "icon": "fa-solid fa-chart-column",
                "active": current_path == self.get_results_url(),
                "disabled": self.disable_results_link,
                "results_url": self.get_results_url(),
                "subsections": self.results_sidebar_sections(),
            },
            {"title": "Edit", "is_header": True},
            {
                "title": "Overview",
                "link": self.get_update_overview_url(),
                "icon": "fa-solid fa-gear",
                "active": current_path == self.get_update_overview_url(),
                "disabled": not self.can_edit_overview(),
            },
            {
                "title": "Branches",
                "link": self.get_update_branches_url(),
                "icon": "fa-solid fa-layer-group",
                "active": current_path == self.get_update_branches_url(),
                "disabled": not self.can_edit_branches(),
            },
            {
                "title": "Metrics",
                "link": self.get_update_metrics_url(),
                "icon": "fa-solid fa-arrow-trend-up",
                "active": current_path == self.get_update_metrics_url(),
                "disabled": not self.can_edit_metrics(),
            },
            {
                "title": "Audience",
                "link": self.get_update_audience_url(),
                "icon": "fa-solid fa-user-group",
                "active": current_path == self.get_update_audience_url(),
                "disabled": not self.can_edit_audience(),
            },
        ]

    def results_sidebar_sections(self):
        return [
            {
                "title": "Overview",
                "subitems": [
                    {"title": "Hypothesis"},
                    {"title": "Branch overview"},
                    {"title": "Key takeaways"},
                    {"title": "Next steps"},
                    {"title": "Project Impact"},
                ],
            },
            *[
                {
                    "title": area,
                    "subitems": [
                        {"title": metric["friendly_name"], "slug": metric["slug"]}
                        for metric in metrics["metrics"]
                    ],
                }
                for area, metrics in ExperimentResultsManager(self)
                .get_metric_areas("enrollments", "all", self.reference_branch)
                .items()
                if metrics
            ],
        ]

    def timeline(self):
        timeline_entries = [
            {
                "step": NimbusUIConstants.EXPERIMENT_ORDERING["Draft"],
                "label": self.Status.DRAFT,
                "date": self.draft_date,
                "is_active": self.is_draft,
                "days": self.computed_draft_days,
                "tooltip": NimbusUIConstants.TIMELINE_TOOLTIPS["Draft"],
            },
            {
                "step": NimbusUIConstants.EXPERIMENT_ORDERING["Preview"],
                "label": self.Status.PREVIEW,
                "date": self.preview_date,
                "is_active": self.is_preview,
                "days": self.computed_preview_days,
                "tooltip": NimbusUIConstants.TIMELINE_TOOLTIPS["Preview"],
            },
            {
                "step": NimbusUIConstants.EXPERIMENT_ORDERING["Review"],
                "label": self.PublishStatus.REVIEW,
                "date": self.review_date,
                "is_active": self.is_review_timeline,
                "days": self.computed_review_days,
                "tooltip": NimbusUIConstants.TIMELINE_TOOLTIPS["Review"],
            },
            {
                "step": NimbusUIConstants.EXPERIMENT_ORDERING["Enrollment"],
                "label": NimbusConstants.ENROLLMENT,
                "date": self.start_date,
                "is_active": self.is_enrolling,
                "days": self.computed_enrollment_days,
                "tooltip": NimbusUIConstants.TIMELINE_TOOLTIPS["Enrollment"],
            },
            {
                "step": NimbusUIConstants.EXPERIMENT_ORDERING["Complete"],
                "label": self.Status.COMPLETE,
                "date": self.computed_end_date,
                "is_active": self.is_complete,
                "days": self.computed_duration_days,
                "tooltip": NimbusUIConstants.TIMELINE_TOOLTIPS["Complete"],
            },
        ]
        if not self.is_rollout:
            timeline_entries.insert(
                4,
                {
                    "step": NimbusUIConstants.EXPERIMENT_ORDERING["Observation"],
                    "label": NimbusConstants.OBSERVATION,
                    "date": self._enrollment_end_date,
                    "is_active": self.is_observation,
                    "days": self.computed_observations_days,
                    "tooltip": NimbusUIConstants.TIMELINE_TOOLTIPS["Observation"],
                },
            )

        return timeline_entries

    def get_sorted_branches(self):
        return (
            [
                self.reference_branch,
                *(
                    branch
                    for branch in self.branches.all()
                    if branch.id != self.reference_branch.id
                ),
            ]
            if self.reference_branch
            else []
            # reference branch is always defined for created experiments, the empty
            # list is just a fallback for a specific test
        )

    @property
    def experiment_active_status(self):
        timeline = self.timeline()
        for item in timeline:
            if item["is_active"]:
                return item["step"]

    @property
    def active_rollout_stage(self):
        if self.is_rolling_out:
            return "rollout"
        if self.is_preview:
            return "preview"
        if self.status == self.Status.DRAFT:
            return "setup"
        return None

    @property
    def should_end(self):
        if self.proposed_end_date:
            return datetime.date.today() >= self.proposed_end_date

    @property
    def should_end_enrollment(self):
        if self.proposed_enrollment_end_date:
            return datetime.date.today() >= self.proposed_enrollment_end_date

    @property
    def is_ready_for_attention(self):
        return (
            self.is_review
            or self.is_missing_takeaway_info
            or (not self.is_complete and (self.should_end_enrollment or self.should_end))
        )

    @property
    def is_paused_published(self):
        return bool(self.published_dto and self.published_dto.get("isEnrollmentPaused"))

    @property
    def is_enrollment_pause_pending(self):
        return self.is_paused and not self.is_paused_published

    @property
    def is_enrollment_pause_requested(self):
        return (
            self.status == self.Status.LIVE
            and self.status_next == self.Status.LIVE
            and self.is_enrollment_pause_pending
        )

    @property
    def enrollment_funnel_stages(self):
        funnel = (self.monitoring_data or {}).get("enrollment_funnel", [])
        if not funnel:
            return None

        by_key = defaultdict(
            lambda: {"client_count": 0, "conflict_slugs": set(), "apps": set()}
        )
        total = 0

        for row in funnel:
            total += row["client_count"]
            key = (row["status"], row.get("reason") or "")
            by_key[key]["client_count"] += row["client_count"]
            by_key[key]["apps"].add(row["app_name"])
            if conflict_slugs := row.get("conflict_slug"):
                by_key[key]["conflict_slugs"].update(
                    slug for slug in conflict_slugs.split(",") if slug
                )

        # Do a single query to get the set of all slugs mentioned that actually
        # exist.
        #
        # It is possible that a slug could get cut off in telemetry (or
        # corrupted or submitted by a malicious client), which would result in
        # referencing data that does not exist. Then, when we go to render the
        # list of slugs, we would attempt to generate links to these
        # non-existant recipes and cause a 500.
        conflict_urls = {
            conflict.slug: conflict.get_detail_url()
            for conflict in NimbusExperiment.objects.filter(
                slug__in={
                    slug for value in by_key.values() for slug in value["conflict_slugs"]
                }
            )
        }

        for value in by_key.values():
            value["conflict_slugs"] &= conflict_urls.keys()

        def _build_stage(key, data):
            status, reason = key
            stage_info = ENROLLMENT_FUNNEL_STAGES.get(key)
            return {
                "status": status,
                "reason": reason,
                "label": stage_info[0]
                if stage_info
                else (f"{status} — {reason}" if reason else status),
                "client_count": data["client_count"],
                "pct": (data["client_count"] / total * 100) if total else 0.0,
                "color": stage_info[1] if stage_info else "secondary",
                "text_color": stage_info[2] if stage_info else "dark",
                "conflicts": [
                    {"slug": slug, "detail_url": conflict_urls[slug]}
                    for slug in sorted(data["conflict_slugs"])
                ],
                "has_null_conflict": (
                    reason == NimbusConstants.FunnelReason.FEATURE_CONFLICT
                    and not data["conflict_slugs"]
                    and any(a in {"firefox_ios", "fenix"} for a in data["apps"])
                ),
            }

        ordered_keys = [k for k in ENROLLMENT_FUNNEL_STAGES if k in by_key]
        unknown_keys = [k for k in by_key if k not in ENROLLMENT_FUNNEL_STAGES]
        stages = [_build_stage(k, by_key[k]) for k in ordered_keys + unknown_keys]

        return {"total": total, "stages": stages}

    @property
    def monitoring_health_warnings(self):
        warnings = []
        if not self.monitoring_data:
            return warnings

        from experimenter.experiments.monitoring_utils import (
            check_feature_conflict,
            check_zero_enrollment,
        )

        days_live = (
            (datetime.date.today() - self.start_date).days if self.start_date else 0
        )

        conflict = check_feature_conflict(
            self.monitoring_data, NimbusConstants.FEATURE_CONFLICT_THRESHOLD
        )
        if conflict.is_conflict:
            warnings.append(
                {
                    "type": NimbusConstants.AlertType.FEATURE_CONFLICT,
                    "label": f"Feature Conflict {conflict.rate:.0%}",
                }
            )

        if check_zero_enrollment(
            self.monitoring_data,
            days_live,
            NimbusConstants.ZERO_ENROLLMENT_DAYS_THRESHOLD,
            NimbusConstants.ZERO_ENROLLMENT_CLIENT_THRESHOLD,
        ):
            total = self.monitoring_data.get("total_enrollments", 0)
            warnings.append(
                {
                    "type": NimbusConstants.AlertType.ZERO_ENROLLMENT,
                    "label": f"Low Enrollment ({total:,})",
                }
            )

        return warnings

    @property
    def monitoring_summary(self):
        if not self.monitoring_data:
            return None

        total_enrollments = self.monitoring_data.get("total_enrollments", 0)
        total_unenrollments = self.monitoring_data.get("total_unenrollments", 0)
        unenrollment_rate = (
            (total_unenrollments / total_enrollments) * 100 if total_enrollments else 0.0
        )

        reasons_by_branch = self.monitoring_data.get("reasons_by_branch", {})
        raw_branches = self.monitoring_data.get("branches", {})

        branch_ratios = {b.slug: b.ratio for b in self.branches.all()}
        total_ratio = sum(branch_ratios.values()) or 1
        total_branch_enrollments = sum(
            b.get("enrollments", 0) for b in raw_branches.values()
        )

        branches = []
        for branch_name, branch_data in raw_branches.items():
            branch_reasons = reasons_by_branch.get(branch_name, {})
            if branch_reasons:
                top_reason = max(
                    branch_reasons, key=lambda r: branch_reasons[r].get("1pct_count", 0)
                )
            else:
                top_reason = None
            enrollments = branch_data.get("enrollments", 0)
            actual_ratio = (
                (enrollments / total_branch_enrollments * 100)
                if total_branch_enrollments
                else 0.0
            )
            ratio = branch_ratios.get(branch_name, 1)
            expected_ratio = ratio / total_ratio * 100
            branches.append(
                {
                    "name": branch_name,
                    "enrollments": enrollments,
                    "unenrollments": branch_data.get("unenrollments", 0),
                    "top_reason": top_reason,
                    "expected_ratio": expected_ratio,
                    "actual_ratio": actual_ratio,
                }
            )

        is_unenrollment_spike, _ = check_unenrollment_spike(self.monitoring_data)
        is_srm, srm_p_value = check_srm_mismatch(self.monitoring_data, branch_ratios)

        return {
            "total_enrollments": total_enrollments,
            "total_unenrollments": total_unenrollments,
            "unenrollment_rate": unenrollment_rate,
            "is_unenrollment_spike": is_unenrollment_spike,
            "is_srm": is_srm,
            "srm_p_value": srm_p_value,
            "branches": branches,
        }

    @property
    def monitoring_dashboard_url(self):
        start_date = (self.start_date or datetime.date.today()) - datetime.timedelta(
            days=1
        )
        if self.end_date:
            end_date = self.end_date + datetime.timedelta(days=2)
        else:
            # add a day to account for Looker data being in UTC
            end_date = datetime.date.today() + datetime.timedelta(days=1)

        return settings.MONITORING_URL.format(
            slug=self.slug,
            from_date=start_date.strftime("%Y-%m-%d"),
            to_date=end_date.strftime("%Y-%m-%d"),
        )

    @property
    def rollout_monitoring_dashboard_url(self):
        if self.is_rollout and (
            self.status
            in (NimbusExperiment.Status.LIVE, NimbusExperiment.Status.COMPLETE)
            and (
                self.end_date is None
                or (
                    self.end_date
                    > datetime.date.today()
                    - datetime.timedelta(days=settings.ROLLOUT_MONITORING_EXPIRATION_DAYS)
                )
            )
        ):
            return settings.ROLLOUT_MONITORING_URL.format(
                slug=self.slug.replace("-", "_")
            )

    @property
    def required_experiments_branches(self):
        return NimbusExperimentBranchThroughRequired.objects.filter(
            parent_experiment=self
        )

    @property
    def excluded_experiments_branches(self):
        return NimbusExperimentBranchThroughExcluded.objects.filter(
            parent_experiment=self
        )

    @property
    def review_url(self):
        try:
            collection = self.kinto_collection
        except TargetingMultipleKintoCollectionsError:
            return None

        if collection:
            return "{base_url}{collection_path}/{collection}/{review_path}".format(
                base_url=settings.KINTO_ADMIN_URL,
                collection_path="#/buckets/main-workspace/collections",
                collection=collection,
                review_path="simple-review",
            )

    @property
    def audience_url(self):
        filters = [
            ("application", self.application),
        ]
        if self.channel:
            filters.append(("channel", self.channel))
        if self.countries.exists():
            filters.extend(
                [("countries", c.id) for c in self.countries.all().order_by("code")]
            )
        if self.locales.exists():
            filters.extend(
                [("locales", l.id) for l in self.locales.all().order_by("code")]
            )
        if self.languages.exists():
            filters.extend(
                [("languages", l.id) for l in self.languages.all().order_by("code")]
            )
        if self.targeting_config_slug:
            filters.append(("targeting_config_slug", self.targeting_config_slug))
        return f"{reverse('nimbus-list')}?{urlencode(filters)}"

    @property
    def can_publish_to_preview(self):
        if self.application_config:
            try:
                return (
                    self.kinto_collection
                    == self.application_config.default_kinto_collection
                )
            except TargetingMultipleKintoCollectionsError:
                return False

    @property
    def uses_secure_collection(self):
        try:
            return self.kinto_collection == settings.KINTO_COLLECTION_NIMBUS_SECURE
        except TargetingMultipleKintoCollectionsError:
            return False

    def delete_branches(self):
        self.reference_branch = None
        self.save()
        self.branches.all().delete()

    @property
    def bucket_namespace(self):
        keys = []
        if self.application_config:
            keys.append(self.application_config.slug)

        keys.extend(
            feature_config.slug
            for feature_config in self.feature_configs.all().order_by("slug")
        )

        if self.is_desktop and self.channels:
            keys.append("-".join(sorted(self.channels)))

        if self.channel:
            keys.append(self.channel)

        if self.is_rollout:
            if self.targeting_config_slug:
                keys.append(self.targeting_config_slug)
            keys.append("rollout")

        if self.is_desktop and self.use_group_id:
            keys.append(BucketRandomizationUnit.GROUP_ID)

        return "-".join(keys)

    def allocate_bucket_range(self):
        existing_bucket_range = NimbusBucketRange.objects.filter(experiment=self)
        if existing_bucket_range.exists():
            isolation_group = existing_bucket_range.get().isolation_group
            existing_bucket_range.delete()

            if not isolation_group.bucket_ranges.exists():
                NimbusIsolationGroup.objects.filter(id=isolation_group.id).delete()

        NimbusIsolationGroup.request_isolation_group_buckets(
            self.bucket_namespace,
            self,
            int(
                self.population_percent / Decimal("100.0") * NimbusExperiment.BUCKET_TOTAL
            ),
        )

    @staticmethod
    def audience_set_overlap(
        self_items: Iterable[Optional[str]] | None,
        self_exclude: bool,
        other_items: Iterable[Optional[str]] | None,
        other_exclude: bool,
    ) -> bool:
        self_set = set(self_items or ()) - {None}
        other_set = set(other_items or ()) - {None}
        if not self_set or not other_set:
            return True
        if not self_exclude and not other_exclude:
            return bool(self_set & other_set)
        if self_exclude and other_exclude:
            return True
        if self_exclude:
            return not other_set.issubset(self_set)
        return not self_set.issubset(other_set)

    def audience_overlap(self, candidates: "QuerySet[NimbusExperiment]") -> list[str]:
        self_locales = [locale.code for locale in self.locales.all()]
        self_countries = [country.code for country in self.countries.all()]
        self_languages = [language.code for language in self.languages.all()]
        candidates = candidates.annotate(
            locale_codes=ArrayAgg("locales__code", distinct=True),
            country_codes=ArrayAgg("countries__code", distinct=True),
            language_codes=ArrayAgg("languages__code", distinct=True),
        ).values(
            "slug",
            "exclude_locales",
            "exclude_countries",
            "exclude_languages",
            "locale_codes",
            "country_codes",
            "language_codes",
        )
        return [
            candidate["slug"]
            for candidate in candidates
            if self.audience_set_overlap(
                self_locales,
                self.exclude_locales,
                candidate["locale_codes"],
                candidate["exclude_locales"],
            )
            and self.audience_set_overlap(
                self_countries,
                self.exclude_countries,
                candidate["country_codes"],
                candidate["exclude_countries"],
            )
            and self.audience_set_overlap(
                self_languages,
                self.exclude_languages,
                candidate["language_codes"],
                candidate["exclude_languages"],
            )
        ]

    def channels_overlap(self, candidate):
        matches_all = {"", NimbusExperiment.Channel.NO_CHANNEL}
        if self.is_desktop:
            self_channels = set(self.channels) - matches_all
            candidate_channels = set(candidate.channels) - matches_all
        else:
            self_channels = {self.channel} - matches_all
            candidate_channels = {candidate.channel} - matches_all
        if not self_channels or not candidate_channels:
            return True
        return bool(self_channels & candidate_channels)

    def targeting_configs_overlap(self, candidate):
        matches_all = {"", NimbusExperiment.TargetingConfig.NO_TARGETING}
        return (
            self.targeting_config_slug in matches_all
            or candidate.targeting_config_slug in matches_all
            or self.targeting_config_slug == candidate.targeting_config_slug
        )

    @staticmethod
    def is_min_version_above_max(min_version, max_version):
        if not min_version or not max_version:
            return False
        parsed_min = NimbusExperiment.Version.parse(min_version)
        parsed_max = NimbusExperiment.Version.parse(max_version)
        if max_version.endswith("!"):
            # A max of "N.!" targets versionCompare("N.*") <= 0, which includes every
            # N.x release, so only the major version decides if the min is above it.
            return parsed_min.major > parsed_max.major
        return parsed_min > parsed_max

    def versions_overlap(self, candidate):
        return not (
            self.is_min_version_above_max(
                self.firefox_min_version, candidate.firefox_max_version
            )
            or self.is_min_version_above_max(
                candidate.firefox_min_version, self.firefox_max_version
            )
        )

    @property
    def excluded_live_deliveries(self):
        matching = []
        if self.excluded_experiments.exists():
            matching = (
                self.excluded_experiments.filter(
                    status=NimbusExperiment.Status.LIVE,
                    application=self.application,
                )
                .exclude(id=self.id)
                .values_list("slug", flat=True)
                .distinct()
                .order_by("slug")
            )
        return matching

    def feature_allows_coenrollment(self, feature_config):
        if not self.firefox_min_version:
            return False
        min_version = NimbusExperiment.Version.parse(self.firefox_min_version)
        max_version = (
            NimbusExperiment.Version.parse(self.firefox_max_version)
            if self.firefox_max_version
            else None
        )
        schemas = feature_config.get_versioned_schema_range(
            min_version, max_version
        ).schemas
        return bool(schemas) and all(schema.allow_coenrollment for schema in schemas)

    def slot_collisions(self):
        contesting_features = [
            fc
            for fc in self.feature_configs.all()
            if not self.feature_allows_coenrollment(fc)
        ]
        if not contesting_features:
            return []

        contesting_ids = [fc.id for fc in contesting_features]
        feature_by_id = {fc.id: fc for fc in contesting_features}

        # Same-polarity only: cross-polarity (rollout-vs-experiment) is a
        # value-override case at value-resolution time
        # (map_features_by_feature_id in enrollment.rs) and does not produce
        # a FeatureConflict — both deliveries still enroll. We only warn on
        # the case where one side fully refuses to enroll.
        candidates = (
            NimbusExperiment.objects.filter(
                status=self.Status.LIVE,
                application=self.application,
                is_rollout=self.is_rollout,
                feature_configs__id__in=contesting_ids,
            )
            .exclude(id=self.id)
            .distinct()
            .order_by("slug")
        )
        overlapping_slugs = set(self.audience_overlap(candidates))
        if not overlapping_slugs:
            return []

        self_namespace = self.bucket_namespace
        collisions = []
        for candidate in candidates.filter(slug__in=overlapping_slugs):
            if not self.channels_overlap(candidate):
                continue
            if not self.targeting_configs_overlap(candidate):
                continue
            if not self.versions_overlap(candidate):
                continue
            candidate_feature_ids = set(
                candidate.feature_configs.values_list("id", flat=True)
            )
            shared_ids = sorted(set(contesting_ids) & candidate_feature_ids)
            shared_features = [
                {"slug": feature_by_id[fid].slug, "id": fid} for fid in shared_ids
            ]

            same_namespace = candidate.bucket_namespace == self_namespace
            matching_configuration = bool(
                self.is_rollout
                and self.targeting_config_slug
                and candidate.targeting_config_slug == self.targeting_config_slug
                and candidate.channel == self.channel
                and same_namespace
            )

            collisions.append(
                {
                    "slug": candidate.slug,
                    "shared_features": shared_features,
                    "same_namespace": same_namespace,
                    "matching_configuration": matching_configuration,
                }
            )

        return collisions

    def pref_collision_slugs(self):
        if not (self.is_desktop and not self.is_rollout and self.prevent_pref_conflicts):
            return []
        pref_setting_feature_ids = (
            self.feature_configs.exclude(schemas__set_pref_vars={})
            .distinct()
            .values_list("id", flat=True)
        )
        if not pref_setting_feature_ids:
            return []
        return list(
            NimbusExperiment.objects.filter(
                status=self.Status.LIVE,
                application=self.application,
                channels__overlap=self.channels,
                feature_configs__id__in=pref_setting_feature_ids,
                is_rollout=True,
            )
            .exclude(id=self.id)
            .distinct()
            .order_by("slug")
            .values_list("slug", flat=True)
        )

    def excluded_collision_reasons(self):
        reason = {
            "label": (
                NimbusUIConstants.COLLISION_LABEL_EXCLUDED_BY_ROLLOUT
                if self.is_rollout
                else NimbusUIConstants.COLLISION_LABEL_EXCLUDED_BY_EXPERIMENT
            ),
            "detail": NimbusUIConstants.COLLISION_DETAIL_EXCLUDED,
            "learn_more_url": NimbusUIConstants.COLLISION_LEARN_MORE_EXCLUDED,
        }
        return [(slug, reason) for slug in self.excluded_live_deliveries]

    def slot_collision_reasons(self):
        features_url = reverse("nimbus-ui-features")

        def feature_link(feature):
            return {
                "slug": feature["slug"],
                "url": (
                    f"{features_url}?application={self.application}"
                    f"&feature_configs={feature['id']}"
                ),
            }

        pairs = []
        for collision in self.slot_collisions():
            slug = collision["slug"]
            pairs.append(
                (
                    slug,
                    {
                        "label_prefix": NimbusUIConstants.COLLISION_LABEL_SHARES_FEATURE,
                        "shared_features": [
                            feature_link(f) for f in collision["shared_features"]
                        ],
                        "detail": NimbusUIConstants.COLLISION_DETAIL_SHARES_FEATURE,
                        "learn_more_url": NimbusUIConstants.AUDIENCE_OVERLAP_WARNING,
                    },
                )
            )
            if collision["same_namespace"]:
                pairs.append(
                    (
                        slug,
                        {
                            "label": NimbusUIConstants.COLLISION_LABEL_SHARES_AUDIENCE,
                            "detail": NimbusUIConstants.COLLISION_DETAIL_SHARES_AUDIENCE,
                            "learn_more_url": NimbusUIConstants.AUDIENCE_OVERLAP_WARNING,
                        },
                    )
                )
            if collision["matching_configuration"]:
                pairs.append(
                    (
                        slug,
                        {
                            "label": (
                                NimbusUIConstants.COLLISION_LABEL_MATCHING_CONFIGURATION
                            ),
                            "detail": (
                                NimbusUIConstants.COLLISION_DETAIL_MATCHING_CONFIGURATION
                            ),
                            "learn_more_url": (
                                NimbusUIConstants.COLLISION_LEARN_MORE_MATCHING_CONFIGURATION
                            ),
                        },
                    )
                )
        return pairs

    def pref_collision_reasons(self):
        reason = {
            "label": NimbusUIConstants.COLLISION_LABEL_SETS_SAME_PREFERENCE,
            "detail": NimbusUIConstants.COLLISION_DETAIL_SETS_SAME_PREFERENCE,
            "learn_more_url": NimbusUIConstants.COLLISION_LEARN_MORE_SETS_SAME_PREFERENCE,
        }
        return [(slug, reason) for slug in self.pref_collision_slugs()]

    @property
    def collision_warnings(self):
        if self.status not in (self.Status.DRAFT, self.Status.PREVIEW):
            return {"deliveries": []}

        deliveries_by_slug = {}
        for slug, reason in (
            *self.excluded_collision_reasons(),
            *self.slot_collision_reasons(),
            *self.pref_collision_reasons(),
        ):
            entry = deliveries_by_slug.setdefault(slug, {"slug": slug, "reasons": []})
            entry["reasons"].append(reason)

        detail_urls = {
            delivery.slug: delivery.get_detail_url()
            for delivery in NimbusExperiment.objects.filter(
                slug__in=list(deliveries_by_slug)
            )
        }
        for slug, entry in deliveries_by_slug.items():
            entry["detail_url"] = detail_urls.get(slug)

        deliveries = sorted(deliveries_by_slug.values(), key=lambda d: d["slug"])
        return {"deliveries": deliveries}

    @property
    def can_edit(self):
        return (
            self.status == self.Status.DRAFT
            and self.publish_status == self.PublishStatus.IDLE
        ) or (
            (
                self.is_rollout
                and self.status == self.Status.LIVE
                and self.publish_status == self.PublishStatus.IDLE
            )
            and not self.is_archived
        )

    @property
    def can_archive(self):
        archivable_statuses = [
            NimbusExperiment.Status.DRAFT,
            NimbusExperiment.Status.COMPLETE,
        ]
        if self.is_rollout:
            archivable_statuses.append(NimbusExperiment.Status.DISABLED)
        return (
            self.status in archivable_statuses
            and self.publish_status == self.PublishStatus.IDLE
        )

    def can_review(self, reviewer):
        if (
            settings.SKIP_REVIEW_ACCESS_CONTROL_FOR_DEV_USER
            and reviewer.email == settings.DEV_USER_EMAIL
        ):
            return True

        if self.publish_status in (
            NimbusExperiment.PublishStatus.REVIEW,
            NimbusExperiment.PublishStatus.APPROVED,
            NimbusExperiment.PublishStatus.WAITING,
        ):
            review_request = self.changes.latest_review_request()
            return review_request and review_request.changed_by != reviewer
        return False

    # Results are available if enrollment is complete and
    # more than a week (DAYS_UNTIL_ANALYSIS) has passed after that.
    @property
    def results_ready_date(self):
        if self.actual_enrollment_end_date:
            return self.actual_enrollment_end_date + datetime.timedelta(
                days=NimbusConstants.DAYS_UNTIL_ANALYSIS
            )
        if self.computed_enrollment_end_date:
            return self.computed_enrollment_end_date + datetime.timedelta(
                days=NimbusConstants.DAYS_UNTIL_ANALYSIS
            )

    @property
    def results_ready(self):
        if self.results_ready_date:
            results_ready_date = self.results_ready_date
            return datetime.date.today() >= results_ready_date

    @property
    def sizing_needs_update(self):
        """
        True if bigquery-etl should re-run the population sizing query.

        - Never sized: only if the experiment was active in the last 7 days
        - Already sized: only if the experiment changed after the last sizing fetch
        """
        last_updated = self._updated_date_time
        last_sized = self.sizing_data_updated_at

        if last_sized is None:
            return last_updated >= timezone.now() - datetime.timedelta(days=7)
        return last_updated > last_sized

    @property
    def sizing_eligible_count(self):
        return (self.sizing_data or {}).get("eligible_count")

    @property
    def sizing_warnings(self):
        return (self.sizing_data or {}).get("warnings", [])

    @property
    def sizing_enrolled_count(self):
        """Projected enrolled count: eligible_count * population_percent / 100."""
        if self.sizing_eligible_count is not None and self.population_percent:
            return int(self.sizing_eligible_count * self.population_percent / 100)
        return None

    @property
    def sizing_sql_predicate(self):
        config = self.application_config
        app = APP_NAME_TO_JEXL_APP.get(config.app_name) if config else None
        sql = jexl_to_sql(self.targeting, app=app).sql
        if sql is None:
            return None
        return ensure_bool_sql(sql)

    @property
    def sizing_sql_display(self):
        sql = self.sizing_sql_predicate
        if sql:
            sql = sql.replace(" AND ", "\nAND ")
        return sql

    @property
    def sizing_full_sql(self):
        predicate = self.sizing_sql_display
        if not predicate:
            return None
        config = self.application_config
        app_name = config.app_name if config else None
        if app_name == "fenix":
            template = SIZING_FULL_SQL_TEMPLATE_MOBILE
            table = NIMBUS_TARGETING_CONTEXT_TABLE_FENIX
        elif app_name == "firefox_ios":
            template = SIZING_FULL_SQL_TEMPLATE_MOBILE
            table = NIMBUS_TARGETING_CONTEXT_TABLE_IOS
        else:
            template = SIZING_FULL_SQL_TEMPLATE
            table = NIMBUS_TARGETING_CONTEXT_TABLE
        return template.format(
            table=table,
            window_days=SIZING_WINDOW_DAYS,
            sample_id_max=SIZING_SAMPLE_ID_MAX,
            predicate=predicate.replace("\n", "\n    "),
        )

    @property
    def has_displayable_results(self):
        # True if self.results_data has weekly or overall results
        if self.results_data and "v3" in self.results_data:
            results_data = self.results_data["v3"]
            for window in ["overall", "weekly", "daily"]:
                if results_data.get(window):
                    for base in ["enrollments", "exposures"]:
                        base_results = results_data[window].get(base, {}).get("all")
                        if base_results is not None:
                            return True

        return False

    def has_results_for_window(self, window):
        if not self.results_data or "v3" not in self.results_data:
            return False

        window_data = self.results_data["v3"].get(window)
        if not window_data:
            return False

        for base in ["enrollments", "exposures"]:
            base_results = window_data.get(base, {}).get("all")
            if base_results is not None and len(base_results) > 0:
                return True

        return False

    @property
    def has_exposures(self):
        # Returns the enum corresponding to exposures state:
        # - VALID when exposures exist for all branches
        # - INVALID when exposures exist for some but not all branches
        # - NO_EXPOSURES when no exposures data is present

        if self.results_data and "v3" in self.results_data:
            results_data = self.results_data["v3"]
            for window in ["overall", "weekly", "daily"]:
                if results_data.get(window):
                    exposures_branch_data = (
                        results_data[window].get("exposures", {}).get("all", {})
                    )
                    branches_with_exposures = 0

                    for branch_data in exposures_branch_data.values():
                        client_count = (
                            branch_data.get("branch_data", {})
                            .get("other_metrics", {})
                            .get("identity", {})
                            .get("absolute", {})
                            .get("first", {})
                            .get("point", 0)
                        )

                        # Treat a branch as having meaningful exposures only when the
                        # client_count exceeds a set cutoff. Manual testing can produce
                        # tiny non-zero counts, so EXPOSURE_CLIENT_CUTOFF matches
                        # Jetstream's minimum reference-branch client count, below which
                        # Jetstream computes no statistics.
                        if client_count > NimbusConstants.EXPOSURE_CLIENT_CUTOFF:
                            branches_with_exposures += 1

                    if branches_with_exposures == self.branches.all().count():
                        return NimbusUIConstants.ExposuresStatus.VALID
                    # Handles the case where exposures were only implemented for some but
                    # not all branches.
                    elif branches_with_exposures > 0:
                        return NimbusUIConstants.ExposuresStatus.INVALID

        return NimbusUIConstants.ExposuresStatus.NO_EXPOSURES

    @property
    def show_results_url(self):
        # if there are results, show them! even if the dates are wrong
        # (the dates may have been overridden in metric-hub)
        return not self.is_rollout and self.has_displayable_results

    @property
    def disable_results_link(self):
        return not self.show_results_url

    @property
    def results_expected_date(self):
        if not self.is_rollout:
            if self._enrollment_end_date:
                return self._enrollment_end_date + datetime.timedelta(
                    days=NimbusConstants.DAYS_UNTIL_ANALYSIS
                )
            else:
                return self.results_ready_date

    @property
    def signoff_recommendations(self):
        return {
            # QA signoff is always recommended
            "qa_signoff": True,
            "vp_signoff": any(
                (
                    self.risk_brand,
                    self.risk_revenue,
                    self.risk_partner_related,
                    self.risk_ai,
                )
            ),
            "legal_signoff": any(
                (self.risk_revenue, self.risk_partner_related, self.risk_ai)
            ),
        }

    @property
    def home_type(self):
        if self.is_firefox_labs_opt_in:
            return NimbusConstants.HomeTypeChoices.LABS
        if self.is_rollout:
            return NimbusConstants.HomeTypeChoices.ROLLOUT
        return NimbusConstants.HomeTypeChoices.EXPERIMENT

    @property
    def home_type_choice(self):
        return self.home_type.label

    @property
    def type_icon_info(self):
        return NimbusConstants.HomeTypeChoices.get_icon_info(self.home_type)

    @property
    def qa_status_icon_info(self):
        return NimbusConstants.QAStatus.get_icon_info(self.qa_status)

    @property
    def should_timeout(self):
        review_expired = (
            timezone.now() - self.changes.latest_change().changed_on
        ) >= datetime.timedelta(seconds=settings.KINTO_REVIEW_TIMEOUT)
        return self.publish_status == self.PublishStatus.WAITING and review_expired

    @property
    def supports_rollout_reenable(self):
        if not self.is_rollout:
            return True

        min_required_version = NimbusConstants.ROLLOUT_REENABLE_MIN_SUPPORTED_VERSION.get(
            self.application
        )
        if min_required_version is None:
            return True

        if not self.firefox_min_version:
            return False

        return NimbusExperiment.Version.parse(
            self.firefox_min_version
        ) >= NimbusExperiment.Version.parse(min_required_version)

    @property
    def show_rollout_reenable_warning(self):
        return (
            bool(self.firefox_min_version)
            and not self.supports_rollout_reenable
            and self.status
            in (
                NimbusConstants.Status.DRAFT,
                NimbusConstants.Status.PREVIEW,
                NimbusConstants.Status.LIVE,
            )
        )

    def _validated_review_serializer(self, serializer_class):
        serializer = serializer_class(self, data=serializer_class(self).data)
        serializer.is_valid()
        return serializer

    @cached_property
    def _review_serializer(self):
        from experimenter.experiments.api.v5.serializers import NimbusReviewSerializer

        return self._validated_review_serializer(NimbusReviewSerializer)

    @cached_property
    def _rollout_review_serializer(self):
        from experimenter.experiments.api.v5.serializers import (
            NimbusRolloutReviewSerializer,
        )

        if not self.is_rollout:
            return self._review_serializer

        return self._validated_review_serializer(NimbusRolloutReviewSerializer)

    def _review_warnings(self, serializer):
        if self.status not in [
            NimbusConstants.Status.DRAFT,
            NimbusConstants.Status.PREVIEW,
        ]:
            return []

        issues = []
        for field, messages in serializer.flat_warnings.items():
            message_as_label = field in NimbusUIConstants.REVIEW_WARNING_MESSAGE_AS_LABEL
            label = NimbusUIConstants.REVIEW_WARNING_LABELS.get(
                field, field.replace("_", " ").title()
            )
            learn_more_url = NimbusUIConstants.REVIEW_WARNING_LEARN_MORE.get(field)
            issues.extend(
                {
                    "label": message if message_as_label else label,
                    "detail": None if message_as_label else message,
                    "learn_more_url": learn_more_url,
                }
                for message in messages
            )
        return issues

    @property
    def review_warnings(self):
        return self._review_warnings(self._review_serializer)

    @property
    def rollout_review_warnings(self):
        return self._review_warnings(self._rollout_review_serializer)

    def _audience_overlap_warnings(self, self_issues):
        if self.status not in [
            NimbusConstants.Status.DRAFT,
            NimbusConstants.Status.PREVIEW,
        ]:
            return []

        collisions = self.collision_warnings
        entries = [
            {
                "slug": d["slug"],
                "reasons": d["reasons"],
                "detail_url": d["detail_url"],
            }
            for d in collisions["deliveries"]
        ]

        if not entries and not self_issues:
            return []

        return [
            {
                "text": self.collision_card_header(entries, self_issues),
                "entries": entries,
                "self_issues": self_issues,
                "variant": "warning",
                "learn_more_link": (
                    NimbusUIConstants.AUDIENCE_OVERLAP_WARNING if entries else None
                ),
            }
        ]

    @property
    def audience_overlap_warnings(self):
        return self._audience_overlap_warnings(self.review_warnings)

    @property
    def rollout_audience_overlap_warnings(self):
        return self._audience_overlap_warnings(self.rollout_review_warnings)

    def collision_card_header(self, entries, self_issues):
        target = "rollout" if self.is_rollout else "experiment"
        if entries and self_issues:
            return NimbusUIConstants.COLLISION_CARD_HEADER_SELF_AND_COLLISIONS.format(
                target=target
            )
        if entries:
            return NimbusUIConstants.COLLISION_CARD_HEADER_COLLISIONS_ONLY.format(
                target=target
            )
        return NimbusUIConstants.COLLISION_CARD_HEADER_SELF_ONLY.format(target=target)

    @property
    def has_results_errors(self):
        if self.results_data:
            for error in self.results_data.get("v3", {}).get("errors", {}).values():
                if error:
                    return True
        return False

    @property
    def analysis_errors_by_key(self):
        counts = {}
        if self.results_data:
            errors = self.results_data.get("v3", {}).get("errors", {})
            for key, key_errors in errors.items():
                if key_errors:
                    counts[key] = len(key_errors)
        return counts

    @property
    def analysis_errors_count(self):
        return sum(self.analysis_errors_by_key.values())

    @property
    def results_errors_displayed_count(self):
        count = 0
        if self.results_data:
            errors = self.results_data.get("v3", {}).get("errors", {})
            for error_group, error_list in errors.items():
                if not error_list:
                    continue
                if error_group == "experiment":
                    count += len(error_list)
                else:
                    count += 1
        return count

    @property
    def reviewer_emails(self):
        return sorted(
            {
                change.changed_by.email
                for change in self.changes.all()
                if change.old_publish_status == self.PublishStatus.REVIEW
                and change.new_publish_status == self.PublishStatus.APPROVED
            }
        )

    @property
    def editor_emails(self):
        return sorted(
            {
                change.changed_by.email
                for change in self.changes.all()
                if change.changed_by.email != settings.KINTO_DEFAULT_CHANGELOG_USER
            }
        )

    def get_invalid_fields_errors(self, serializer_class=None):
        if serializer_class is None:
            serializer = self._review_serializer
        else:
            serializer = serializer_class(self, data=serializer_class(self).data)
            serializer.is_valid()

        errors = dict(serializer.errors)

        if "excluded_experiments" in errors:
            errors["excluded_experiments_branches"] = errors.pop("excluded_experiments")

        if "required_experiments" in errors:
            errors["required_experiments_branches"] = errors.pop("required_experiments")

        return errors

    def clone(self, name, user, rollout_branch_slug=None, changed_on=None):
        # Inline import to prevent circular import
        from experimenter.experiments.changelog_utils import generate_nimbus_changelog

        cloned = copy.copy(self)

        cloned.id = None
        cloned.name = name
        cloned.slug = slugify(cloned.name)
        cloned.status = self.Status.DRAFT
        cloned.status_next = None
        cloned.publish_status = self.PublishStatus.IDLE
        cloned.owner = user
        cloned.parent = self
        cloned.is_archived = False
        cloned.is_paused = False
        cloned.is_rollout_dirty = False
        cloned.rollout_phase = None
        cloned.rollout_phase_next = None
        cloned.reference_branch = None
        cloned.proposed_release_date = None
        cloned.published_dto = None
        cloned.published_date = None
        cloned.results_data = None
        cloned.analysis_data = None
        cloned.analysis_last_updated = None
        cloned.monitoring_data = None
        cloned.takeaways_summary = None
        cloned.next_steps = None
        cloned.project_impact = None
        cloned.conclusion_recommendations = []
        cloned.takeaways_metric_gain = False
        cloned.takeaways_gain_amount = None
        cloned.takeaways_qbr_learning = False
        cloned.use_group_id = True
        cloned._start_date = None
        cloned._end_date = None
        cloned._enrollment_end_date = None
        cloned._computed_end_date = None
        cloned.qa_status = NimbusExperiment.QAStatus.NOT_SET
        cloned.qa_comment = None
        cloned.enable_review_slack_notifications = True
        cloned.risk_ai = None
        cloned.risk_brand = None
        cloned.risk_message = None
        cloned.risk_partner_related = None
        cloned.risk_revenue = None
        cloned.save()

        if rollout_branch_slug:
            branch = self.branches.get(slug=rollout_branch_slug)
            cloned.reference_branch = branch.clone(cloned)
            cloned.is_rollout = True
            cloned.proposed_duration = NimbusExperiment.DEFAULT_PROPOSED_DURATION
            cloned.proposed_enrollment = NimbusExperiment.DEFAULT_PROPOSED_ENROLLMENT
            cloned.population_percent = 0
            cloned.total_enrolled_clients = 0
            cloned.save()
        else:
            for branch in self.branches.all():
                branch.clone(cloned)

            if self.reference_branch:
                cloned.reference_branch = cloned.branches.get(
                    slug=self.reference_branch.slug
                )
                cloned.save()

        for link in self.documentation_links.all():
            link.id = None
            link.experiment = cloned
            link.save()

        for phase in self.rollout_phases.all():
            phase.id = None
            phase.experiment = cloned
            phase.actual_start_date = None
            phase.save()

        for (
            required_experiment_branch
        ) in NimbusExperimentBranchThroughRequired.objects.filter(parent_experiment=self):
            NimbusExperimentBranchThroughRequired.objects.create(
                parent_experiment=cloned,
                child_experiment=required_experiment_branch.child_experiment,
                branch_slug=required_experiment_branch.branch_slug,
            )

        for (
            excluded_experiment_branch
        ) in NimbusExperimentBranchThroughExcluded.objects.filter(parent_experiment=self):
            NimbusExperimentBranchThroughExcluded.objects.create(
                parent_experiment=cloned,
                child_experiment=excluded_experiment_branch.child_experiment,
                branch_slug=excluded_experiment_branch.branch_slug,
            )

        cloned.feature_configs.add(*self.feature_configs.all())
        cloned.countries.add(*self.countries.all())
        if self.is_desktop:
            cloned.locales.add(*self.locales.all())
        cloned.languages.add(*self.languages.all())
        cloned.projects.add(*self.projects.all())
        cloned.subscribers.remove(*self.subscribers.all())

        if rollout_branch_slug:
            generate_nimbus_changelog(
                cloned,
                user,
                f"Cloned from {self} with rollout branch {rollout_branch_slug}",
                changed_on,
            )
        else:
            generate_nimbus_changelog(cloned, user, f"Cloned from {self}", changed_on)

        return cloned

    def get_changelogs_by_date(self):
        # Inline import to prevent circular import
        from experimenter.experiments.changelog_utils import get_formatted_change_object

        changes_by_date = defaultdict(list)
        date_option = "%I:%M %p %Z"
        date_option = "%I:%M %p %Z"
        changelogs = list(
            self.changes.order_by("-changed_on").prefetch_related("changed_by")
        )

        for index, changelog in enumerate(changelogs[:-1]):
            current_data = changelog.experiment_data
            previous_data = changelogs[index + 1].experiment_data
            local_timestamp = timezone.localtime(changelog.changed_on)
            timestamp = local_timestamp.strftime(date_option)
            local_timestamp = timezone.localtime(changelog.changed_on)
            timestamp = local_timestamp.strftime(date_option)

            diff_fields = {
                field: {
                    "old_value": previous_data.get(field),
                    "new_value": current_data.get(field),
                }
                for field in current_data
                if (
                    field != "_updated_date_time"
                    and field != "published_dto"
                    and field != "status_next"
                    and current_data[field] != previous_data.get(field)
                )
            }

            for field, field_diff in diff_fields.items():
                change = get_formatted_change_object(
                    field, field_diff, changelog, timestamp
                )

                changes_by_date[changelog.changed_on.date()].append(change)

        if changelogs:
            creation_log = changelogs[-1]
            first_local_timestamp = timezone.localtime(creation_log.changed_on)
            first_timestamp = first_local_timestamp.strftime(date_option)
            if self.parent:
                message = (
                    f"{creation_log.changed_by} "
                    f"cloned this experiment from {self.parent.name}"
                )
            else:
                message = f"{creation_log.changed_by} created this experiment"
            change = {
                "event": ChangeEventType.CREATION.name,
                "event_message": message,
                "changed_by": creation_log.changed_by,
                "timestamp": first_timestamp,
            }
            changes_by_date[creation_log.changed_on.date()].append(change)

        transformed_changelogs = [
            {"date": date, "changes": changes}
            for date, changes in changes_by_date.items()
        ]

        return transformed_changelogs

    @property
    def get_channel_display(self):
        if self.is_desktop and self.channels:
            return ", ".join(self.Channel(c).label for c in sorted(self.channels))
        elif self.channel:
            return self.Channel(self.channel).label

    @property
    def get_firefox_min_version_display(self):
        return self.firefox_min_version.replace("!", "0")

    @property
    def get_firefox_max_version_display(self):
        return self.firefox_max_version.replace("!", "0")

    @property
    def kinto_collection(self):
        # Note: this can throw if there are conflicting features targeting
        # different collections.
        if self.application_config:
            return self.application_config.get_kinto_collection_for_experiment(self)

    @property
    def conclusion_recommendation_labels(self):
        return [
            NimbusConstants.ConclusionRecommendation(rec).label
            for rec in self.conclusion_recommendations
        ]

    @property
    def recipe_json(self):
        from experimenter.experiments.api.v6.serializers import NimbusExperimentSerializer

        return json.dumps(
            self.published_dto or NimbusExperimentSerializer(self).data,
            indent=2,
            sort_keys=True,
        )

    @property
    def qa_status_badge_class(self):
        if self.qa_status == self.QAStatus.RED:
            return "badge rounded-pill bg-danger"
        elif self.qa_status == self.QAStatus.YELLOW:
            return "badge rounded-pill bg-warning text-dark"
        elif self.qa_status == self.QAStatus.GREEN:
            return "badge rounded-pill bg-success"
        else:
            return "badge rounded-pill bg-secondary"

    @property
    def notification_emails(self):
        emails = chain(
            [self.owner.email],
            self.subscribers.values_list("email", flat=True),
            self.feature_configs.values_list("subscribers__email", flat=True),
        )
        return list({email for email in emails if email})


class NimbusBranch(models.Model):
    experiment = models.ForeignKey(
        NimbusExperiment,
        related_name="branches",
        on_delete=models.CASCADE,
    )
    name = models.CharField(max_length=255, null=False)
    slug = models.SlugField(max_length=NimbusConstants.MAX_SLUG_LEN, null=False)
    description = models.TextField(blank=True, default="")
    ratio = models.PositiveIntegerField(default=1)
    firefox_labs_title = models.TextField(
        "An optional string containing the Fluent ID for the title of the opt-in",
        blank=True,
        null=True,
    )

    class Meta:
        verbose_name = "Nimbus Branch"
        verbose_name_plural = "Nimbus Branches"
        unique_together = (("slug", "experiment"),)
        ordering = ("slug",)

    def __str__(self):
        return f"{self.experiment}: {self.name}"

    def clone(self, to_experiment):
        cloned = copy.copy(self)
        cloned.id = None
        cloned.experiment = to_experiment
        cloned.save()

        screenshots = self.screenshots.all()
        for screenshot in screenshots:
            screenshot.clone(cloned)

        for feature_value in self.feature_values.all():
            feature_value.id = None
            feature_value.branch = cloned
            feature_value.save()

        return cloned


# Helper to ensure branch screenshot filenames have controlled unique paths
def nimbus_branch_screenshot_upload_to(screenshot, filename):
    screenshot_id = uuid4()
    ext = filename.split(".")[-1].lower()
    return Path(screenshot.branch.experiment.slug, f"{screenshot_id}.{ext}")


class NimbusBranchFeatureValue(models.Model):
    branch = models.ForeignKey(
        NimbusBranch, related_name="feature_values", on_delete=models.CASCADE
    )
    feature_config = models.ForeignKey["NimbusFeatureConfig"](
        "NimbusFeatureConfig", on_delete=models.CASCADE
    )
    value = models.TextField(blank=True, default="")

    class Meta:
        verbose_name = "Nimbus Branch Feature Value"
        verbose_name_plural = "Nimbus Branch Feature Values"
        constraints = (
            UniqueConstraint(
                fields=("branch", "feature_config"),
                name="unique_with_branch_and_feature",
                condition=Q(feature_config__isnull=False),
            ),
        )
        # Note: Feature values are serialized as an array of dicts
        # and the ordering must always match at serialization/deserialization
        # time for validation, so we introduce a stable ordering
        # by feature config slug
        ordering = ["feature_config__slug"]

    def __str__(self):  # pragma: no cover
        return f"{self.branch}: {self.feature_config}"

    @property
    def allow_coenrollment(self):
        min_version = NimbusExperiment.Version.parse(
            self.branch.experiment.firefox_min_version
        )
        max_version = None
        if self.branch.experiment.firefox_max_version:
            max_version = NimbusExperiment.Version.parse(
                self.branch.experiment.firefox_max_version
            )
        schemas = self.feature_config.get_versioned_schema_range(
            min_version,
            max_version,
        ).schemas
        return all(schema.allow_coenrollment for schema in schemas)

    @property
    def unversioned_schema(self):
        try:
            return self.feature_config.schemas.get(version=None).schema
        except NimbusVersionedSchema.DoesNotExist:
            return None


class NimbusBranchScreenshot(models.Model):
    branch = models.ForeignKey(
        NimbusBranch,
        related_name="screenshots",
        on_delete=models.CASCADE,
    )
    image = models.ImageField(
        upload_to=nimbus_branch_screenshot_upload_to,
    )
    description = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["id"]

    def __str__(self):  # pragma: no cover
        return f"{self.branch}: {self.description}"

    def delete(self, *args, **kwargs):
        old_image_name = self.image.name if self.image and self.image.name else None
        super().delete(*args, **kwargs)

        if old_image_name and self.image.storage.exists(old_image_name):
            self.image.storage.delete(self.image.name)

    def save(self, *args, **kwargs):
        old_image_name = None
        if self.id:
            model = apps.get_model(self._meta.app_label, self._meta.object_name)
            existing = model.objects.get(id=self.id)
            if existing.image and existing.image.name:
                old_image_name = existing.image.name

        super().save(*args, **kwargs)

        if (
            old_image_name
            and old_image_name != self.image.name
            and self.image.storage.exists(old_image_name)
        ):
            self.image.storage.delete(old_image_name)

    def clone(self, to_branch):
        if not self.image:
            return None

        image_copy = ContentFile(self.image.read())
        image_copy.name = self.image.name

        cloned = copy.copy(self)
        cloned.id = None
        cloned.branch = to_branch
        cloned.image = image_copy
        cloned.save()
        return cloned


class NimbusDocumentationLink(models.Model):
    experiment = models.ForeignKey(
        NimbusExperiment,
        related_name="documentation_links",
        on_delete=models.CASCADE,
    )
    title = models.CharField(
        max_length=255,
        null=False,
        choices=NimbusConstants.DocumentationLink.choices,
    )
    link = models.URLField(max_length=255, null=False)

    class Meta:
        verbose_name = "Nimbus Documentation Link"
        verbose_name_plural = "Nimbus Documentation Links"
        ordering = ("id",)

    def __str__(self):
        return f"{self.title} ({self.link})"


@dataclass
class NimbusExperimentPlanPhase:
    name: str
    planned_days: int
    card_status: str
    effective_start_date: datetime.date | None
    end_date: datetime.date | None

    @property
    def card_status_display(self):
        return NimbusUIConstants.ROLLOUT_PHASE_STATUS_DISPLAY[self.card_status]

    @property
    def is_current(self):
        return self.card_status in NimbusUIConstants.RolloutPhaseStatus.CURRENT

    @property
    def duration_days(self):
        if self.effective_start_date and self.end_date:
            return max(0, (self.end_date - self.effective_start_date).days)
        return self.planned_days

    @property
    def duration_display(self):
        days = self.duration_days
        return f"{days} day{'' if days == 1 else 's'}"

    @property
    def days_elapsed(self):
        if not self.effective_start_date:
            return 0
        return max(0, (timezone.now().date() - self.effective_start_date).days)

    @property
    def days_elapsed_capped(self):
        return min(self.days_elapsed, self.duration_days)


class NimbusRolloutPhase(models.Model):
    experiment = models.ForeignKey(
        NimbusExperiment,
        related_name="rollout_phases",
        on_delete=models.CASCADE,
    )
    start_date = models.DateField("Phase Start Date", null=True, blank=True)
    end_date = models.DateField("Phase End Date", null=True, blank=True)
    actual_start_date = models.DateField("Phase Actual Start Date", null=True, blank=True)
    population_percent = models.DecimalField[Decimal](
        "Phase Population Percent", max_digits=7, decimal_places=4, default=0.0
    )

    class Meta:
        verbose_name = "Nimbus Rollout Phase"
        verbose_name_plural = "Nimbus Rollout Phases"
        ordering = ("id",)

    def __str__(self):
        return f"Rollout phase ({self.population_percent}%)"

    @property
    def effective_start_date(self):
        return self.actual_start_date or self.start_date

    @property
    def duration_days(self):
        if self.effective_start_date and self.end_date:
            return max(0, (self.end_date - self.effective_start_date).days)
        return None

    @property
    def duration_display(self):
        days = self.duration_days
        if days is None:
            return None
        return f"{days} day{'' if days == 1 else 's'}"

    @property
    def days_elapsed(self):
        if not self.effective_start_date:
            return 0
        return max(0, (timezone.now().date() - self.effective_start_date).days)

    @property
    def days_elapsed_capped(self):
        duration = self.duration_days
        if duration is None:
            return self.days_elapsed
        return min(self.days_elapsed, duration)


class NimbusRolloutPlanTemplate(models.Model):
    name = models.CharField("Rollout Plan Name", max_length=255, unique=True)
    phases = models.JSONField("Rollout Plan Phases", default=list)

    class Meta:
        verbose_name = "Nimbus Rollout Plan Template"
        verbose_name_plural = "Nimbus Rollout Plan Templates"
        ordering = ("name",)

    def __str__(self):
        return self.name

    @staticmethod
    def summary(phases):
        formatted_phases = []

        for phase in phases:
            if phase == int(phase):
                formatted_phases.append(f"{int(phase)}%")
            else:
                formatted_phases.append(f"{phase}%")

        return " → ".join(formatted_phases)


class NimbusIsolationGroup(models.Model):
    application = models.CharField(
        max_length=255, choices=NimbusExperiment.Application.choices
    )
    name = models.CharField(max_length=2048)
    instance = models.PositiveIntegerField(default=1)
    total = models.PositiveIntegerField(default=NimbusConstants.BUCKET_TOTAL)

    class Meta:
        verbose_name = "Bucket IsolationGroup"
        verbose_name_plural = "Bucket IsolationGroups"
        unique_together = ("application", "name", "instance")
        ordering = ("name", "instance")

    def __str__(self):  # pragma: no cover
        return self.namespace

    @property
    def randomization_unit(self):
        prefetched = getattr(self, "desktop_group_id_ranges", None)
        if prefetched is not None:
            has_desktop_group_id = bool(prefetched)
        else:
            has_desktop_group_id = self.bucket_ranges.filter(
                experiment__use_group_id=True,
                experiment__application=NimbusExperiment.Application.DESKTOP,
            ).exists()
        if has_desktop_group_id:
            return BucketRandomizationUnit.GROUP_ID
        return NimbusExperiment.APPLICATION_CONFIGS[self.application].randomization_unit

    @property
    def namespace(self):
        return f"{self.name}-{self.instance}"

    @classmethod
    def request_isolation_group_buckets(cls, name, experiment, count):
        isolation_group = (
            cls.objects.filter(name=name, application=experiment.application)
            .order_by("-instance")
            .first()
        )
        if isolation_group is None:
            isolation_group = cls.objects.create(
                name=name, application=experiment.application
            )

        return isolation_group.request_buckets(experiment, count)

    def request_buckets(self, experiment, count):
        isolation_group = self
        start = 0

        if self.bucket_ranges.exists():
            highest_bucket = self.bucket_ranges.all().order_by("-start").first()
            if highest_bucket.end + count > self.total:
                isolation_group = NimbusIsolationGroup.objects.create(
                    name=self.name,
                    application=experiment.application,
                    instance=self.instance + 1,
                )
            else:
                start = highest_bucket.end + 1

        return NimbusBucketRange.objects.create(
            experiment=experiment,
            isolation_group=isolation_group,
            start=start,
            count=count,
        )


class NimbusBucketRange(models.Model):
    experiment = models.OneToOneField(
        NimbusExperiment, related_name="bucket_range", on_delete=models.CASCADE
    )
    isolation_group = models.ForeignKey(
        NimbusIsolationGroup,
        related_name="bucket_ranges",
        on_delete=models.CASCADE,
    )
    start = models.PositiveIntegerField()
    count = models.PositiveIntegerField()

    class Meta:
        verbose_name = "Bucket Range"
        verbose_name_plural = "Bucket Ranges"

    def __str__(self):  # pragma: no cover
        return (
            f"{self.isolation_group}: {self.start}-{self.end}"
            f"/{self.isolation_group.total}"
        )

    @property
    def end(self):
        return self.start + self.count - 1


class NimbusFeatureConfig(models.Model):
    id: int
    name = models.CharField(max_length=255, null=False)
    slug = models.SlugField(max_length=NimbusConstants.MAX_SLUG_LEN, null=False)
    description = models.TextField(blank=True, null=True)
    application = models.CharField(
        max_length=255,
        choices=NimbusConstants.Application.choices,
        blank=True,
        null=True,
    )
    owner_email = models.EmailField(blank=True, null=True)
    enabled = models.BooleanField(default=True)
    subscribers = models.ManyToManyField(
        User,
        related_name="subscribed_nimbus_features",
        blank=True,
        verbose_name="Subscribers",
    )

    class Meta:
        verbose_name = "Nimbus Feature Config"
        verbose_name_plural = "Nimbus Feature Configs"
        unique_together = ("application", "slug")

    def __str__(self):  # pragma: no cover
        return f"{self.name} ({self.application})"

    @property
    def feature_monitoring_url(self):
        application = (self.application or "").replace("-", "_")
        return settings.FEATURE_MONITORING_URL.format(
            slug=self.slug, application=application
        )

    @property
    def has_metric_hub_monitoring(self):
        from experimenter.jetstream.client import get_featmon_slugs

        return self.slug in get_featmon_slugs()

    def schemas_between_versions(
        self,
        min_version: packaging.version.Version,
        max_version: Optional[packaging.version.Version],
    ) -> QuerySet["NimbusVersionedSchema"]:
        return (
            self.schemas.filter(
                NimbusFeatureVersion.objects.between_versions_q(
                    min_version, max_version, prefix="version"
                )
            )
            .order_by("-version__major", "-version__minor", "-version__patch")
            .select_related("version")
        )

    @dataclass
    class VersionedSchemaRange:
        # The minimum version of the range.
        min_version: packaging.version.Version

        # The maximum version of the range.
        max_version: Optional[packaging.version.Version]

        # The versioned schemas in the requested range, or a single element list
        # with an unversioned schema.
        schemas: list["NimbusVersionedSchema"]

        # If true, then this feature is unsupported in the entire version range.
        unsupported_in_range: bool

        # Any versions in the requested range that do not support the schema.
        unsupported_versions: list["NimbusFeatureVersion"]

    def get_versioned_schema_range(
        self,
        min_version: packaging.version.Version,
        max_version: Optional[packaging.version.Version],
    ) -> VersionedSchemaRange:
        unsupported_versions: list[NimbusFeatureVersion] = []

        assume_unversioned = False
        if min_supported_version := NimbusConstants.MIN_VERSIONED_FEATURE_VERSION.get(
            self.application
        ):
            min_supported_version = NimbusExperiment.Version.parse(min_supported_version)

            if min_supported_version > min_version:
                if max_version is not None and min_supported_version > max_version:
                    # We will not have any NimbusVerionedSchemas in this
                    # version range. The best we can do is use the
                    # unversioned schema.
                    #
                    # TODO(#9869): warn the user that we don't have information
                    # about this interval.
                    assume_unversioned = True
                elif max_version is None or min_supported_version < max_version:
                    # If you're targeting a minimum version before we have
                    # versioned manifests without an upper bound, we'll use the
                    # min_supported_version as the minimum version for determing
                    # what NimbusVersionedSchemas to use.
                    #
                    # Using the unversioned schema in this case makes less
                    # sense, because we have *some* version information.
                    #
                    # TODO(#9869): warn the user that we don't have information
                    # about this interval.
                    min_version = min_supported_version
        else:
            # This application does not support versioned feature configurations.
            assume_unversioned = True

        if assume_unversioned:
            schemas = [self.schemas.get(version=None)]
        else:
            schemas = list(self.schemas_between_versions(min_version, max_version))

            if schemas:
                # Find all NimbusFeatureVersion objects between the min and max
                # version that are supported by *any* feature in the
                # application.
                #
                # If there is a version in this queryse that isn't present in
                # `schemas`, then we know that the feature is not supported in
                # that version.
                supported_versions = (
                    NimbusFeatureVersion.objects.filter(
                        NimbusFeatureVersion.objects.between_versions_q(
                            min_version, max_version
                        ),
                        schemas__feature_config__application=self.application,
                    )
                    .order_by("-major", "-minor", "-patch")
                    .distinct()
                )

                schemas_by_version = {schema.version: schema for schema in schemas}

                for application_version in supported_versions:
                    if application_version not in schemas_by_version:
                        unsupported_versions.append(application_version)
            elif self.schemas.filter(version__isnull=False).exists():
                # There are versioned schemas outside this range. This feature
                # is unsupported in this range.
                return NimbusFeatureConfig.VersionedSchemaRange(
                    min_version=min_version,
                    max_version=max_version,
                    schemas=[],
                    unsupported_in_range=True,
                    unsupported_versions=[],
                )
            else:
                # There are no verioned schemas for this feature. Fall back to
                # using unversioned schema.
                schemas = [self.schemas.get(version=None)]

        return NimbusFeatureConfig.VersionedSchemaRange(
            min_version=min_version,
            max_version=max_version,
            schemas=schemas,
            unsupported_in_range=False,
            unsupported_versions=unsupported_versions,
        )


class NimbusFeatureVersionManager(models.Manager["NimbusFeatureVersion"]):
    def between_versions_q(
        self,
        min_version: packaging.version.Version,
        max_version: Optional[packaging.version.Version],
        *,
        prefix: Optional[str] = None,
    ) -> Q:
        """Return a query object that can be used to select all versions between lower and
        upper bounds (inclusive).

        Args:
            min_version:
                The lower bound (inclusive).

            max_version:
                The upper bound (inclusive).

            prefix:
                An optional prefix to prepend to the field names. This allows the Q object
                to be used by related models.

        Returns:
            The query object.
        """
        if prefix is not None:

            def prefixed(**kwargs: dict[str, Any]):
                return {f"{prefix}__{k}": v for k, v in kwargs.items()}

        else:

            def prefixed(**kwargs: dict[str, Any]):
                return kwargs

        # (a, b, c) >= (d, e, f)
        # := (a > d) | (a == d & b > e) | (a == d & b == e & c >= f)
        # == (a > d) | (a == d & (b > e | (b == e & c >= f)

        # packaging.version.Version uses major.minor.micro, but
        # NimbusFeatureVersion uses major.minor.patch (semver).
        q = Q(**prefixed(major__gt=min_version.major)) | (
            Q(**prefixed(major=min_version.major))
            & (
                Q(**prefixed(minor__gt=min_version.minor))
                | Q(**prefixed(minor=min_version.minor, patch__gte=min_version.micro))
            )
        )

        if max_version is not None:
            # (a, b, c) <= (d, e, f)
            # := (a < d) | (a == d & b < e) | (a = d & b == e & c <= f)
            # == (a < d) | (a == d & (b < e | (b == e & c <= f)))
            q &= Q(**prefixed(major__lt=max_version.major)) | (
                Q(**prefixed(major=max_version.major))
                & (
                    Q(**prefixed(minor__lt=max_version.minor))
                    | Q(**prefixed(minor=max_version.minor, patch__lte=max_version.micro))
                )
            )

        return q


class NimbusFeatureVersion(models.Model):
    major = models.IntegerField(null=False)
    minor = models.IntegerField(null=False)
    patch = models.IntegerField(null=False)

    objects = NimbusFeatureVersionManager()

    class Meta:
        verbose_name = "Nimbus Feature Version"
        verbose_name_plural = "Nimbus Feature Versions"
        unique_together = ("major", "minor", "patch")

    def __repr__(self):  # pragma: no cover
        return f"<NimbusFeatureVersion({self.major}, {self.minor}, {self.patch})>"

    def __str__(self):  # pragma: no cover
        return f"{self.major}.{self.minor}.{self.patch}"

    def as_packaging_version(self) -> packaging.version.Version:
        return packaging.version.parse(str(self))


class NimbusVersionedSchemaManager(models.Manager["NimbusVersionedSchema"]):
    def with_version_ordering(self, descending=False):
        """Order schemas by semantic version (major.minor.patch)."""
        if descending:
            return self.order_by("-version__major", "-version__minor", "-version__patch")
        return self.order_by("version__major", "version__minor", "version__patch")


class NimbusVersionedSchema(models.Model):
    feature_config = models.ForeignKey(
        NimbusFeatureConfig,
        related_name="schemas",
        on_delete=models.CASCADE,
    )
    version = models.ForeignKey(
        NimbusFeatureVersion,
        related_name="schemas",
        on_delete=models.CASCADE,
        null=True,
    )
    schema = models.TextField(blank=True, null=True)
    allow_coenrollment = models.BooleanField(null=False, default=False)

    # Desktop-only
    set_pref_vars = models.JSONField[dict[str, str]](null=False, default=dict)
    is_early_startup = models.BooleanField(null=False, default=False)
    has_remote_schema = models.BooleanField(null=False, default=False)

    objects = NimbusVersionedSchemaManager()

    class Meta:
        verbose_name = "Nimbus Versioned Schema"
        verbose_name_plural = "Nimbus Versioned Schemas"
        unique_together = ("feature_config", "version")

    def __repr__(self):  # pragma: no cover
        return (
            f"<NimbusVersionedSchema(feature_config_id={self.feature_config_id}, "
            f"version={self.version})>"
        )

    def __str__(self):  # pragma: no cover
        as_str = f"{self.feature_config}"

        if self.version is not None:
            as_str += f" (version {self.version})"
        else:
            as_str += " (unversioned)"

        return as_str


class NimbusChangeLogManager(models.Manager["NimbusChangeLog"]):
    def latest_change(self):
        return self.all().order_by("-changed_on").first()

    def latest_review_request(self):
        return (
            self.all()
            .filter(
                NimbusChangeLog.Filters.IS_REVIEW_REQUEST
                | NimbusChangeLog.Filters.IS_UPDATE_REVIEW_REQUEST
            )
            .order_by("-changed_on")
        ).first()

    def latest_rejection(self):
        change = self.latest_change()
        if (
            change
            and change.message != NimbusChangeLog.Messages.UPDATED_IN_KINTO
            and change.has_filter(
                NimbusChangeLog.Filters.IS_REJECTION
                | NimbusChangeLog.Filters.IS_UPDATE_REJECTION
            )
        ):
            return change

    def latest_timeout(self):
        change = self.latest_change()
        if change and change.has_filter(NimbusChangeLog.Filters.IS_TIMEOUT):
            return change


class NimbusChangeLog(FilterMixin, models.Model):
    def current_datetime():
        return timezone.now()

    experiment = models.ForeignKey(
        NimbusExperiment,
        related_name="changes",
        on_delete=models.CASCADE,
    )
    changed_on = models.DateTimeField(default=current_datetime)
    changed_by = models.ForeignKey(User, on_delete=models.CASCADE)
    old_status = models.CharField(
        max_length=255, blank=True, null=True, choices=NimbusExperiment.Status.choices
    )
    old_status_next = models.CharField(
        max_length=255, blank=True, null=True, choices=NimbusExperiment.Status.choices
    )
    old_publish_status = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        choices=NimbusExperiment.PublishStatus.choices,
    )
    new_status = models.CharField(max_length=255, choices=NimbusExperiment.Status.choices)
    new_status_next = models.CharField(
        max_length=255, blank=True, null=True, choices=NimbusExperiment.Status.choices
    )
    new_publish_status = models.CharField(
        max_length=255, choices=NimbusExperiment.PublishStatus.choices
    )
    message = models.TextField(blank=True, null=True)
    experiment_data = models.JSONField[dict[str, Any]](
        encoder=DjangoJSONEncoder, blank=True, null=True
    )
    published_dto_changed = models.BooleanField(default=False)

    objects = NimbusChangeLogManager()

    class Meta:
        verbose_name = "Nimbus Experiment Change Log"
        verbose_name_plural = "Nimbus Experiment Change Logs"
        ordering = ("changed_on",)

    class Filters:
        IS_REVIEW_REQUEST = Q(
            old_publish_status=NimbusExperiment.PublishStatus.IDLE,
            new_publish_status=NimbusExperiment.PublishStatus.REVIEW,
        )
        IS_UPDATE_REVIEW_REQUEST = Q(
            old_publish_status=NimbusExperiment.PublishStatus.IDLE,
            new_publish_status=NimbusExperiment.PublishStatus.REVIEW,
            experiment_data__is_rollout_dirty=True,
        )
        IS_REJECTION = Q(
            Q(old_status=F("new_status")),
            old_publish_status__in=(
                NimbusExperiment.PublishStatus.REVIEW,
                NimbusExperiment.PublishStatus.WAITING,
            ),
            new_publish_status=(NimbusExperiment.PublishStatus.IDLE),
            new_status__in=(
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.DISABLED,
            ),
            published_dto_changed=False,
        )
        IS_UPDATE_REJECTION = Q(
            Q(old_status=F("new_status")),
            old_publish_status__in=(
                NimbusExperiment.PublishStatus.REVIEW,
                NimbusExperiment.PublishStatus.WAITING,
            ),
            new_publish_status__in=(NimbusExperiment.PublishStatus.IDLE,),
            published_dto_changed=False,
            experiment_data__is_rollout_dirty=True,
        )
        IS_TIMEOUT = Q(
            Q(old_status=F("new_status")),
            old_publish_status=NimbusExperiment.PublishStatus.WAITING,
            new_publish_status=NimbusExperiment.PublishStatus.REVIEW,
        )
        IS_APPROVED_PAUSE = Q(
            experiment_data__is_paused=True,
            new_status=NimbusExperiment.Status.LIVE,
            new_status_next=None,
            new_publish_status=NimbusExperiment.PublishStatus.IDLE,
        )

    class Messages:
        TIMED_OUT_IN_KINTO = "Timed Out"
        LAUNCHING_TO_KINTO = "Launching to Remote Settings"
        UPDATING_IN_KINTO = "Updating in Remote Settings"
        UPDATED_IN_KINTO = "Updated in Remote Settings"
        DELETING_FROM_KINTO = "Deleting from Remote Settings"
        REJECTED_FROM_KINTO = "Rejected from Remote Settings"
        LIVE = "Experiment is live"
        COMPLETED = "Experiment is complete"
        DISABLED = "Rollout is disabled"
        RESULTS_UPDATED = "Experiment results updated"
        MONITORING_DATA_UPDATED = "Experiment monitoring data updated"
        POPULATION_ESTIMATES_UPDATED = "Experiment population estimates updated"
        HOLDBACK_ENROLLMENT_UPDATED = "Holdback enrollment period updated"
        EXPIRED_FROM_PREVIEW = "Expired from preview collection after 30 days"
        REMOVED_FROM_PREVIEW = "Removed from preview collection"
        PUSHED_TO_PREVIEW = "Pushed to preview collection"
        RESYNCHRONIZED_FROM_RS = "Resynchronized from Remote Settings"

    def __str__(self):
        return self.message or (
            f"{self.old_status} > {self.new_status} "
            f"by {self.changed_by} on {self.changed_on}"
        )


class NimbusEmail(models.Model):
    experiment = models.ForeignKey(
        NimbusExperiment,
        related_name="emails",
        on_delete=models.CASCADE,
    )
    rollout_phase = models.ForeignKey(
        "NimbusRolloutPhase",
        related_name="emails",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )
    type = models.CharField(max_length=255, choices=NimbusExperiment.EmailType.choices)
    sent_on = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Nimbus Email"
        verbose_name_plural = "Nimbus Emails"

    def __str__(self):  # pragma: no cover
        return f"Email: {self.experiment} {self.type} on {self.sent_on}"


class NimbusAlert(models.Model):
    experiment = models.ForeignKey(
        NimbusExperiment,
        on_delete=models.CASCADE,
        related_name="alerts",
        help_text="Experiment this alert belongs to",
    )
    alert_type = models.CharField(
        max_length=64,
        choices=NimbusConstants.AlertType.choices,
        help_text="Category of alert",
    )
    message = models.TextField(help_text="Alert message text sent to Slack")
    sent_on = models.DateTimeField(auto_now_add=True, help_text="When the alert was sent")
    slack_thread_id = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="Slack message timestamp for threading",
    )
    slack_channel_id = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="Slack channel ID where the message was posted",
    )

    def __str__(self):
        return f"{self.experiment.slug} - {self.alert_type} - {self.sent_on}"

    @classmethod
    def was_sent_recently(cls, experiment, alert_type, within_hours=24):
        cutoff = timezone.now() - datetime.timedelta(hours=within_hours)
        return cls.objects.filter(
            experiment=experiment, alert_type=alert_type, sent_on__gte=cutoff
        ).exists()


def make_sticky_targeting_expression(is_desktop, is_rollout, expressions, slug):
    if is_desktop:
        if is_rollout:
            sticky_clause = "experiment.slug in activeRollouts"
        else:
            sticky_clause = "experiment.slug in activeExperiments"
    else:
        sticky_clause = f"'{slug}' in active_experiments"

    expressions_joined = " && ".join(f"({expression})" for expression in expressions)

    return f"({sticky_clause}) || ({expressions_joined})"
