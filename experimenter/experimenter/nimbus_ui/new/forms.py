from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal

import markus
from django import forms
from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Case, When
from django.forms import BaseInlineFormSet, inlineformset_factory
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify

from experimenter.addons import NEWTAB_ADDON, Addons
from experimenter.base.models import (
    Country,
    Language,
    Locale,
    SiteFlag,
    SiteFlagNameChoices,
)
from experimenter.experiments.changelog_utils import generate_nimbus_changelog
from experimenter.experiments.constants import NimbusConstants
from experimenter.experiments.models import (
    NimbusAlert,
    NimbusBranch,
    NimbusBranchFeatureValue,
    NimbusBranchScreenshot,
    NimbusDocumentationLink,
    NimbusExperiment,
    NimbusExperimentBranchThroughExcluded,
    NimbusExperimentBranchThroughRequired,
    NimbusFeatureConfig,
    NimbusRolloutPhase,
    NimbusRolloutPlanTemplate,
    Tag,
)
from experimenter.kinto.tasks import (
    nimbus_check_kinto_push_queue_by_collection,
    nimbus_synchronize_preview_experiments_in_kinto,
)
from experimenter.metrics import NimbusMetrics
from experimenter.nimbus_ui.constants import NimbusUIConstants
from experimenter.outcomes import Outcomes
from experimenter.segments import Segments
from experimenter.slack.constants import SlackConstants
from experimenter.slack.tasks import (
    add_emoji_to_message_async,
    nimbus_send_slack_notification,
    remove_emoji_from_message_async,
)
from experimenter.targeting.constants import NimbusTargetingConfig

metrics = markus.get_metrics("experimenter.nimbus_ui_forms")


class SelectedFirstMixin:
    def optgroups(self, name, value, attrs=None):
        groups = super().optgroups(name, value, attrs)
        selected = [g for g in groups if any(o.get("selected") for o in g[1])]
        unselected = [g for g in groups if not any(o.get("selected") for o in g[1])]
        return [*selected, *unselected]


class InlineRadioSelect(forms.RadioSelect):
    template_name = "common/widgets/inline_radio.html"
    option_template_name = "common/widgets/inline_radio_option.html"


class SingleSelectWidget(SelectedFirstMixin, forms.Select):
    class_attrs = "selectpicker form-control"

    def __init__(self, *args, attrs=None, **kwargs):
        attrs = attrs or {}
        attrs.update(
            {
                "class": self.class_attrs,
                "data-live-search": "true",
                "data-live-search-placeholder": "Search",
                "data-max-options": 1,
            }
        )
        attrs.setdefault("data-allow-clear", "true")
        super().__init__(*args, attrs=attrs, **kwargs)


class MultiSelectWidget(SelectedFirstMixin, forms.SelectMultiple):
    class_attrs = "selectpicker form-control"

    def __init__(self, *args, attrs=None, **kwargs):
        attrs = attrs or {}
        attrs.update(
            {
                "class": self.class_attrs,
                "data-live-search": "true",
                "data-live-search-placeholder": "Search",
                "data-virtual-scroll": "false",
            }
        )

        super().__init__(*args, attrs=attrs, **kwargs)


class NimbusChangeLogFormMixin:
    def __init__(self, *args, request: HttpRequest = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.request = request

    def get_changelog_message(self) -> str:
        raise NotImplementedError

    @transaction.atomic
    def save(self, *args, **kwargs):
        experiment = super().save(*args, **kwargs)

        generate_nimbus_changelog(
            experiment, self.request.user, self.get_changelog_message()
        )
        metrics.incr("changelog_form.save", tags=[f"form:{type(self).__name__}"])
        return experiment


class SlackNotificationMixin:
    slack_action = None

    @transaction.atomic
    def save(self, commit=True):
        experiment = super().save(commit=commit)
        if self.slack_action:
            if experiment.enable_review_slack_notifications:
                action_text = SlackConstants.SLACK_FORM_ACTIONS[self.slack_action]

                # Call synchronously to get message timestamp and channel ID
                result = nimbus_send_slack_notification(
                    experiment_id=experiment.id,
                    email_addresses=experiment.notification_emails,
                    action_text=action_text,
                    requesting_user_email=self.request.user.email,
                    link_url=experiment.experiment_url,
                )
                if result:
                    message_ts, channel_id = result
                    alert_type = SlackConstants.SLACK_ACTION_TO_ALERT_TYPE[
                        self.slack_action
                    ]
                    NimbusAlert.objects.create(
                        experiment=experiment,
                        alert_type=alert_type,
                        message=action_text,
                        slack_thread_id=message_ts,
                        slack_channel_id=channel_id,
                    )
                    add_emoji_to_message_async.delay(
                        experiment.id,
                        alert_type,
                        SlackConstants.EmojiReaction.PENDING,
                    )
                    if (
                        experiment.kinto_collection
                        == settings.KINTO_COLLECTION_NIMBUS_SECURE
                    ):
                        add_emoji_to_message_async.delay(
                            experiment.id,
                            alert_type,
                            SlackConstants.EmojiReaction.SECURE,
                        )
        return experiment


class CancelRequestMixin:
    cancel_request_alert_type = None

    @transaction.atomic
    def save(self, commit=True):
        experiment = super().save(commit=commit)
        if self.cancel_request_alert_type:
            remove_emoji_from_message_async.delay(
                experiment.id,
                self.cancel_request_alert_type,
                SlackConstants.EmojiReaction.PENDING,
            )
            add_emoji_to_message_async.delay(
                experiment.id,
                self.cancel_request_alert_type,
                SlackConstants.EmojiReaction.CANCEL,
            )
        return experiment


class NimbusDocumentationLinkForm(forms.ModelForm):
    title = forms.ChoiceField(
        choices=NimbusExperiment.DocumentationLink.choices,
        required=False,
        widget=SingleSelectWidget(
            attrs={
                "data-allow-clear": "false",
            }
        ),
    )
    link = forms.CharField(
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "Paste link here",
            }
        ),
    )

    class Meta:
        model = NimbusDocumentationLink
        fields = ("title", "link")

    def _get_validation_exclusions(self):
        return super()._get_validation_exclusions() | {"title", "link"}


class FeatureConfigMultiSelectWidget(MultiSelectWidget):
    def create_option(
        self, name, value, label, selected, index, subindex=None, attrs=None
    ):
        option = super().create_option(
            name, value, label, selected, index, subindex=subindex, attrs=attrs
        )
        option["attrs"]["data-subtext"] = value.instance.description
        return option


class FeatureConfigModelChoiceField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, obj):
        return obj.name


class NimbusDeliveryCreateForm(NimbusChangeLogFormMixin, forms.ModelForm):
    hypothesis_placeholder = NimbusUIConstants.HYPOTHESIS_PLACEHOLDER

    owner = forms.ModelChoiceField(
        User.objects.all(),
        widget=forms.widgets.HiddenInput(),
    )
    name = forms.CharField(
        label="",
        widget=forms.widgets.TextInput(
            attrs={
                "placeholder": "Public Name",
            }
        ),
    )
    slug = forms.CharField(
        required=False,
        widget=forms.widgets.HiddenInput(),
    )
    hypothesis = forms.CharField(
        label="",
        widget=forms.widgets.Textarea(),
    )
    application = forms.ChoiceField(
        label="",
        choices=NimbusExperiment.Application.choices,
        widget=forms.widgets.Select(
            attrs={
                "class": "form-select",
            },
        ),
    )

    class Meta:
        model = NimbusExperiment
        fields = [
            "owner",
            "name",
            "slug",
            "hypothesis",
            "application",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["hypothesis"].initial = self.hypothesis_placeholder

    def get_changelog_message(self):
        return f"{self.request.user} created {self.cleaned_data['name']}"

    def clean_name(self):
        name = self.cleaned_data["name"]
        slug = slugify(name)
        if not slug:
            raise forms.ValidationError(NimbusUIConstants.ERROR_NAME_INVALID)
        if NimbusExperiment.objects.filter(slug=slug).exists():
            raise forms.ValidationError(NimbusUIConstants.ERROR_SLUG_DUPLICATE)
        return name

    def clean_hypothesis(self):
        hypothesis = self.cleaned_data["hypothesis"]
        if hypothesis.strip() == self.hypothesis_placeholder.strip():
            raise forms.ValidationError(NimbusUIConstants.ERROR_HYPOTHESIS_PLACEHOLDER)
        return hypothesis

    def clean(self):
        cleaned_data = super().clean()
        if "name" in cleaned_data:
            cleaned_data["slug"] = slugify(cleaned_data["name"])
        return cleaned_data

    @transaction.atomic
    def save(self, *args, **kwargs):
        experiment = super().save(*args, **kwargs)

        if experiment.branches.count() == 0:
            control = experiment.branches.create(name="Control", slug="control", ratio=1)
            if not experiment.is_rollout:
                experiment.branches.create(
                    name="Treatment A", slug="treatment-a", ratio=1
                )
            experiment.reference_branch = control
            experiment.save(update_fields=["reference_branch"])

        return experiment


class NimbusRolloutCreateForm(NimbusDeliveryCreateForm):
    hypothesis_placeholder = NimbusUIConstants.ROLLOUT_HYPOTHESIS_PLACEHOLDER

    def save(self, *args, **kwargs):
        self.instance.is_rollout = True
        return super().save(*args, **kwargs)


class NimbusFirefoxLabsCreateForm(NimbusRolloutCreateForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["application"].choices = [
            (application.value, application.label)
            for application in NimbusExperiment.Application
            if NimbusExperiment.APPLICATION_CONFIGS[application].firefox_labs
        ]

    def save(self, *args, **kwargs):
        self.instance.is_firefox_labs_opt_in = True
        return super().save(*args, **kwargs)


class NimbusDeliverySidebarCloneForm(NimbusChangeLogFormMixin, forms.ModelForm):
    owner = forms.ModelChoiceField(
        User.objects.all(),
        widget=forms.widgets.HiddenInput(),
    )
    name = forms.CharField(
        required=True, widget=forms.TextInput(attrs={"class": "form-control"})
    )
    slug = forms.CharField(
        required=False,
        widget=forms.widgets.HiddenInput(),
    )

    class Meta:
        model = NimbusExperiment
        fields = ["owner", "name", "slug"]

    def clean_name(self):
        name = self.cleaned_data["name"]
        slug = slugify(name)
        if not slug:
            raise forms.ValidationError(NimbusUIConstants.ERROR_NAME_INVALID)
        if len(slug) > NimbusConstants.MAX_SLUG_LEN:
            raise forms.ValidationError(NimbusUIConstants.ERROR_NAME_TOO_LONG)
        if NimbusExperiment.objects.filter(slug=slug).exists():
            raise forms.ValidationError(
                NimbusUIConstants.ERROR_NAME_MAPS_TO_EXISTING_SLUG
            )
        return name

    def clean(self):
        cleaned_data = super().clean()
        if "name" in cleaned_data:
            cleaned_data["slug"] = slugify(cleaned_data["name"])
        return cleaned_data

    def get_changelog_message(self):
        return f"{self.request.user} cloned this experiment from {self.instance.name}"

    @transaction.atomic
    def save(self):
        return self.instance.clone(self.cleaned_data["name"], self.cleaned_data["owner"])


class NimbusRolloutPromoteToExperimentForm(NimbusDeliverySidebarCloneForm):
    def get_changelog_message(self):
        return f"{self.request.user} promoted this rollout to an experiment"

    @transaction.atomic
    def save(self):
        experiment = super().save()
        experiment.rollout_phases.all().delete()
        experiment.is_rollout = False
        experiment.rollout_plan_name = ""
        experiment.rollout_advance_observations = ""
        experiment.rollout_pause_observations = ""
        experiment.save()
        generate_nimbus_changelog(
            experiment, self.request.user, self.get_changelog_message()
        )
        return experiment


class NimbusExperimentPromoteToRolloutForm(
    NimbusDeliverySidebarCloneForm, NimbusChangeLogFormMixin, forms.ModelForm
):
    owner = forms.ModelChoiceField(
        User.objects.all(),
        widget=forms.widgets.HiddenInput(),
    )
    name = forms.CharField(
        required=True, widget=forms.TextInput(attrs={"class": "form-control"})
    )
    slug = forms.CharField(
        required=False,
        widget=forms.widgets.HiddenInput(),
    )
    branch_slug = forms.CharField(
        widget=forms.HiddenInput(),
        required=False,
    )

    class Meta:
        model = NimbusExperiment
        fields = ["owner", "name", "slug"]

    @transaction.atomic
    def save(self):
        return self.instance.clone(
            self.cleaned_data["name"],
            self.cleaned_data["owner"],
            self.cleaned_data["branch_slug"],
        )


class NimbusBranchFeatureValueForm(forms.ModelForm):
    value = forms.CharField(
        required=False,
        widget=forms.HiddenInput(attrs={"class": "value-editor"}),
    )

    class Meta:
        model = NimbusBranchFeatureValue
        fields = ("value",)

    def get_feature_config(self):
        return self.instance.feature_config if self.instance.feature_config_id else None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        feature_config = self.get_feature_config()

        if self.instance._state.adding and (
            self.instance.value is None or self.instance.value == {}
        ):
            self.fields["value"].initial = ""

        if (
            self.instance is not None
            and self.instance.branch_id is not None
            and self.instance.branch.experiment
            and self.instance.branch.experiment.application
            != NimbusExperiment.Application.DESKTOP
        ):
            self.fields["value"].widget.attrs["data-experiment-slug"] = (
                self.instance.branch.experiment.slug
            )

            if feature_config:
                self.fields["value"].widget.attrs["data-feature-slug"] = (
                    feature_config.slug
                )

        if (
            feature_config
            and (schema := feature_config.schemas.filter(version=None).first())
            and schema is not None
            and schema.schema is not None
        ):
            self.fields["value"].widget.attrs.update(
                {
                    "data-schema": schema.schema,
                }
            )

    def clean_value(self):
        value = self.cleaned_data.get("value")

        if not value or value.strip() == "":
            return "{}"
        return value


class RolloutBranchFeatureValueForm(NimbusBranchFeatureValueForm):
    class Meta:
        model = NimbusBranchFeatureValue
        fields = ("feature_config", "value")
        widgets = {"feature_config": forms.HiddenInput()}

    def get_feature_config(self):
        if (
            self.is_bound
            and not self.instance.feature_config_id
            and (feature_config_id := self.data.get(f"{self.prefix}-feature_config"))
        ):
            self.instance.feature_config = NimbusFeatureConfig.objects.filter(
                id=feature_config_id
            ).first()
        return super().get_feature_config()

    def clean_feature_config(self):
        return self.cleaned_data.get("feature_config") or (
            self.instance.feature_config if self.instance.feature_config_id else None
        )


class NimbusBranchScreenshotForm(forms.ModelForm):
    image = forms.ImageField(
        required=False,
        widget=forms.FileInput(attrs={"class": "form-control"}),
    )
    description = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )

    class Meta:
        model = NimbusBranchScreenshot
        fields = ("image", "description")


class ExperimentBranchScreenshotForm(NimbusBranchScreenshotForm):
    def has_changed(self):
        return self.instance.pk is None or super().has_changed()


RolloutBranchFeatureValueFormSet = inlineformset_factory(
    NimbusBranch,
    NimbusBranchFeatureValue,
    form=RolloutBranchFeatureValueForm,
    extra=0,
)

RolloutScreenshotFormSet = inlineformset_factory(
    NimbusBranch,
    NimbusBranchScreenshot,
    form=NimbusBranchScreenshotForm,
    extra=0,
    can_delete=False,
)


class OverviewCardForm(NimbusChangeLogFormMixin, forms.ModelForm):
    name = forms.CharField(
        required=True, widget=forms.TextInput(attrs={"class": "form-control"})
    )
    hypothesis = forms.CharField(
        required=False, widget=forms.Textarea(attrs={"class": "form-control"})
    )
    public_description = forms.CharField(
        required=False, widget=forms.Textarea(attrs={"class": "form-control", "rows": 3})
    )
    application = forms.ChoiceField(
        disabled=True,
        choices=NimbusExperiment.Application.choices,
        widget=forms.widgets.Select(
            attrs={
                "class": "form-select",
            },
        ),
    )

    class Meta:
        model = NimbusExperiment
        fields = [
            "name",
            "hypothesis",
            "public_description",
            "application",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.NimbusDocumentationLinkFormSet = inlineformset_factory(
            NimbusExperiment,
            NimbusDocumentationLink,
            form=NimbusDocumentationLinkForm,
            extra=0,  # Number of empty forms to display initially
        )
        self.documentation_links = self.NimbusDocumentationLinkFormSet(
            data=self.data or None,
            instance=self.instance,
        )

    def is_valid(self):
        return super().is_valid() and self.documentation_links.is_valid()

    @transaction.atomic
    def save(self):
        experiment = super().save()
        self.documentation_links.save()
        return experiment

    def get_changelog_message(self):
        return f"{self.request.user} updated rollouts overview"


class DocumentationLinkCreateForm(OverviewCardForm):
    @transaction.atomic
    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self.instance.documentation_links.create()
        return self.instance

    def get_changelog_message(self):
        return f"{self.request.user} added a documentation link"


class DocumentationLinkDeleteForm(OverviewCardForm):
    link_id = forms.ModelChoiceField(queryset=NimbusDocumentationLink.objects.all())

    class Meta:
        model = NimbusExperiment
        fields = [*OverviewCardForm.Meta.fields, "link_id"]

    @transaction.atomic
    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        documentation_link = self.cleaned_data["link_id"]
        documentation_link.delete()
        return self.instance

    def get_changelog_message(self):
        return f"{self.request.user} deleted a documentation link"


class RisksCardForm(NimbusChangeLogFormMixin, forms.ModelForm):
    YES_NO_CHOICES = (
        (True, "Yes"),
        (False, "No"),
    )

    risk_brand = forms.TypedChoiceField(
        required=False,
        choices=YES_NO_CHOICES,
        widget=InlineRadioSelect,
        coerce=lambda x: x == "True",
    )
    risk_message = forms.TypedChoiceField(
        required=False,
        choices=YES_NO_CHOICES,
        widget=InlineRadioSelect,
        coerce=lambda x: x == "True",
    )
    risk_revenue = forms.TypedChoiceField(
        required=False,
        choices=YES_NO_CHOICES,
        widget=InlineRadioSelect,
        coerce=lambda x: x == "True",
    )
    risk_partner_related = forms.TypedChoiceField(
        required=False,
        choices=YES_NO_CHOICES,
        widget=InlineRadioSelect,
        coerce=lambda x: x == "True",
    )
    risk_ai = forms.TypedChoiceField(
        required=False,
        choices=YES_NO_CHOICES,
        widget=InlineRadioSelect,
        coerce=lambda x: x == "True",
    )

    class Meta:
        model = NimbusExperiment
        fields = [
            "risk_partner_related",
            "risk_revenue",
            "risk_brand",
            "risk_message",
            "risk_ai",
        ]

    def get_changelog_message(self):
        return f"{self.request.user} updated rollout risks"


class AnalysisCardForm(NimbusChangeLogFormMixin, forms.ModelForm):
    outcomes = forms.MultipleChoiceField(required=False, widget=MultiSelectWidget())
    metrics = forms.MultipleChoiceField(
        required=False, widget=forms.CheckboxSelectMultiple()
    )
    segments = forms.MultipleChoiceField(required=False, widget=MultiSelectWidget())

    class Meta:
        model = NimbusExperiment
        fields = [
            "outcomes",
            "metrics",
            "segments",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Until the switch to Highwind, the page is Jetstream's: its outcomes, and
        # nothing about metrics or guardrails.
        self.highwind_analysis = SiteFlag.objects.value(
            SiteFlagNameChoices.HIGHWIND_ANALYSIS
        )
        if not self.highwind_analysis:
            self.guardrails = []
            self.outcome_metrics = {}
            self.metric_outcomes = {}
            del self.fields["metrics"]
            self.fields["outcomes"].choices = sorted(
                (outcome.slug, outcome.friendly_name)
                for outcome in Outcomes.by_application(self.instance.application)
            )
            self.fields["segments"].choices = sorted(
                (segment.slug, segment.friendly_name)
                for segment in Segments.by_application(self.instance.application)
            )
            return

        catalog = NimbusMetrics.by_application(self.instance.application)

        # Always analysed, so they are shown rather than chosen.
        self.guardrails = [
            metric for metric in catalog.metrics if metric.slug in set(catalog.guardrails)
        ]
        self.outcome_metrics = {
            outcome.slug: outcome.metrics for outcome in catalog.outcomes
        }
        # Which outcomes bring a metric, so the list can say where each came from.
        self.metric_outcomes = {
            metric.slug: sorted(
                outcome
                for outcome, metrics in self.outcome_metrics.items()
                if metric.slug in metrics
            )
            for metric in catalog.metrics
        }

        # A nimbus outcome file carries no title of its own, only metrics, so the
        # name comes from Jetstream's outcome of the same name where there is one.
        titles = {
            outcome.slug.lower(): outcome.friendly_name
            for outcome in Outcomes.by_application(self.instance.application)
        }

        def outcome_title(slug):
            return titles.get(slug.lower()) or slug.replace("_", " ").title()

        # An experiment chosen before nimbus/ held its outcome keeps it, rather than
        # the form rejecting what is already saved.
        outcome_choices = {
            outcome.slug: outcome_title(outcome.slug) for outcome in catalog.outcomes
        }
        for slug in self.instance.outcomes:
            outcome_choices.setdefault(slug, outcome_title(slug))
        self.fields["outcomes"].choices = sorted(outcome_choices.items())

        guardrails = set(catalog.guardrails)
        metric_choices = {
            metric.slug: metric.friendly_name
            for metric in catalog.metrics
            if metric.slug not in guardrails
        }
        # A metric the catalog has since dropped stays checked, rather than being
        # quietly lost the next time the page is saved.
        for slug in self.instance.metrics:
            if slug not in guardrails:
                metric_choices.setdefault(slug, slug)
        self.fields["metrics"].choices = sorted(metric_choices.items())

        application_segments = sorted(
            [
                (s.slug, s.friendly_name)
                for s in Segments.by_application(self.instance.application)
            ]
        )
        self.fields["segments"].choices = application_segments

    def clean(self):
        cleaned_data = super().clean()
        if not self.highwind_analysis:
            return cleaned_data

        outcomes = cleaned_data.get("outcomes") or []
        metrics = set(cleaned_data.get("metrics") or [])

        kept = []
        for outcome in outcomes:
            brought = [
                metric
                for metric in self.outcome_metrics.get(outcome, [])
                if metric in dict(self.fields["metrics"].choices)
            ]
            if outcome not in self.instance.outcomes:
                # Newly chosen, so it brings its metrics with it.
                metrics.update(brought)
                kept.append(outcome)
            elif not brought or metrics.intersection(brought):
                kept.append(outcome)
            # An outcome whose every metric was unchecked is dropped.

        cleaned_data["outcomes"] = kept
        cleaned_data["metrics"] = sorted(metrics)
        return cleaned_data

    def get_changelog_message(self):
        return f"{self.request.user} updated analysis"


class ExperimentPlanCardForm(NimbusChangeLogFormMixin, forms.ModelForm):
    population_percent = forms.DecimalField(
        min_value=0,
        max_value=100,
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )
    total_enrolled_clients = forms.IntegerField(
        min_value=0,
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )
    proposed_enrollment = forms.IntegerField(
        min_value=0,
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )
    proposed_duration = forms.IntegerField(
        min_value=0,
        max_value=NimbusConstants.MAX_DURATION,
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )

    class Meta:
        model = NimbusExperiment
        fields = [
            "population_percent",
            "total_enrolled_clients",
            "proposed_enrollment",
            "proposed_duration",
        ]

    def get_changelog_message(self):
        return f"{self.request.user} updated experiment plan"


class AudienceCardForm(NimbusChangeLogFormMixin, forms.ModelForm):
    def get_version_choices():
        return [
            (
                NimbusExperiment.Version.NO_VERSION.value,
                NimbusExperiment.Version.NO_VERSION.label,
            ),
            *NimbusExperiment.Version.choices[1:][::-1],
        ]

    def get_newtab_addon_version_choices():
        return [
            (
                NimbusExperiment.Version.NO_VERSION.value,
                NimbusExperiment.Version.NO_VERSION.label,
            ),
            *(
                (version.version, version.version)
                for version in sorted(
                    Addons.by_addon(NEWTAB_ADDON),
                    key=lambda version: version.sort_key,
                    reverse=True,
                )
            ),
        ]

    def get_targeting_config_choices(self):
        application_name = NimbusExperiment.Application(self.instance.application).name
        no_targeting = NimbusExperiment.TargetingConfig.NO_TARGETING
        return sorted(
            [
                (targeting.slug, f"{targeting.name} - {targeting.description}")
                for targeting in NimbusTargetingConfig.targeting_configs
                if application_name in targeting.application_choice_names
            ],
            key=lambda choice: (choice[0] != no_targeting, choice[1].lower()),
        )

    YES_NO_CHOICES = (
        (True, "Yes"),
        (False, "No"),
    )
    is_localized = forms.BooleanField(
        required=False, widget=forms.CheckboxInput(attrs={"class": "form-check-input"})
    )
    localizations = forms.CharField(required=False, widget=forms.HiddenInput())
    channel = forms.ChoiceField(
        required=False,
        label="",
        choices=NimbusExperiment.Channel.choices,
        widget=SingleSelectWidget(),
    )
    channels = forms.MultipleChoiceField(
        required=False,
        label="",
        choices=NimbusExperiment.Channel.choices,
        widget=MultiSelectWidget(),
    )
    firefox_min_version = forms.ChoiceField(
        required=False,
        label="",
        choices=get_version_choices,
        widget=SingleSelectWidget(),
    )
    firefox_max_version = forms.ChoiceField(
        required=False,
        label="",
        choices=get_version_choices,
        widget=SingleSelectWidget(),
    )
    newtab_addon_min_version = forms.ChoiceField(
        required=False,
        label="",
        choices=get_newtab_addon_version_choices,
        widget=SingleSelectWidget(),
    )
    locales = forms.ModelMultipleChoiceField(
        required=False,
        queryset=Locale.objects.all().order_by("code"),
        widget=MultiSelectWidget(attrs={"title": "All Locales"}),
    )
    exclude_locales = forms.BooleanField(
        required=False, widget=forms.CheckboxInput(attrs={"class": "form-check-input"})
    )
    languages = forms.ModelMultipleChoiceField(
        required=False,
        queryset=Language.objects.all().order_by("code"),
        widget=MultiSelectWidget(attrs={"title": "All Languages"}),
    )
    exclude_languages = forms.BooleanField(
        required=False, widget=forms.CheckboxInput(attrs={"class": "form-check-input"})
    )
    countries = forms.ModelMultipleChoiceField(
        required=False,
        queryset=Country.objects.all().order_by("code"),
        widget=MultiSelectWidget(attrs={"title": "All Countries"}),
    )
    exclude_countries = forms.BooleanField(
        required=False, widget=forms.CheckboxInput(attrs={"class": "form-check-input"})
    )
    targeting_config_slug = forms.ChoiceField(
        required=False,
        label="",
        widget=SingleSelectWidget(),
    )

    excluded_experiments_branches = forms.MultipleChoiceField(
        required=False,
        widget=MultiSelectWidget(),
    )
    required_experiments_branches = forms.MultipleChoiceField(
        required=False,
        widget=MultiSelectWidget(),
    )
    is_sticky = forms.TypedChoiceField(
        required=False,
        choices=YES_NO_CHOICES,
        widget=InlineRadioSelect,
        coerce=lambda x: x == "True",
    )
    is_first_run = forms.BooleanField(
        required=False, widget=forms.CheckboxInput(attrs={"class": "form-check-input"})
    )
    proposed_release_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}),
    )

    class Meta:
        model = NimbusExperiment
        fields = [
            "channel",
            "channels",
            "countries",
            "exclude_countries",
            "exclude_languages",
            "exclude_locales",
            "excluded_experiments_branches",
            "firefox_max_version",
            "firefox_min_version",
            "is_first_run",
            "is_sticky",
            "languages",
            "locales",
            "newtab_addon_min_version",
            "proposed_release_date",
            "required_experiments_branches",
            "targeting_config_slug",
            "is_localized",
            "localizations",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["targeting_config_slug"].choices = self.get_targeting_config_choices()
        self.setup_experiment_branch_choices()
        self.setup_initial_experiments_branches("required_experiments_branches")
        self.setup_initial_experiments_branches("excluded_experiments_branches")
        self.setup_channel_choices()

        self.fields["is_first_run"].widget.attrs.update(
            {
                "hx-post": reverse(
                    "nimbus-ui-new-update-audience", kwargs={"slug": self.instance.slug}
                ),
                "hx-trigger": "change",
                "hx-select": "#first-run-fields",
                "hx-target": "#first-run-fields",
            }
        )

        self.fields["is_localized"].widget.attrs.update(
            {
                "hx-post": reverse(
                    "nimbus-ui-new-update-audience", kwargs={"slug": self.instance.slug}
                ),
                "hx-trigger": "change",
                "hx-select": "#rollout-audience-body",
                "hx-target": "#rollout-audience-body",
            }
        )

    def format_branch_choice(self, experiment_slug, experiment_name, branch_slug):
        if branch_slug is None:
            return f"{experiment_slug}:None", f"{experiment_name} (All branches)"
        return (
            f"{experiment_slug}:{branch_slug}",
            f"{experiment_name} ({branch_slug.capitalize()})",
        )

    def setup_experiment_branch_choices(self):
        branch_slugs = (
            NimbusBranch.objects.filter(
                experiment__application=self.instance.application,
            )
            .exclude(experiment__id=self.instance.id)
            .values_list("experiment__slug", "experiment__name", "slug")
        )

        branches_by_experiment_slug = defaultdict(list)
        for experiment_slug, experiment_name, branch_slug in branch_slugs:
            branches_by_experiment_slug[(experiment_slug, experiment_name)].append(
                branch_slug
            )

        all_choices = []
        for (experiment_slug, experiment_name), branch_slugs in sorted(
            branches_by_experiment_slug.items()
        ):
            all_choices.append(
                self.format_branch_choice(experiment_slug, experiment_name, None)
            )
            for branch_slug in sorted(branch_slugs):
                all_choices.append(
                    self.format_branch_choice(
                        experiment_slug, experiment_name, branch_slug
                    )
                )

        self.fields["excluded_experiments_branches"].choices = all_choices
        self.fields["required_experiments_branches"].choices = all_choices

    def setup_initial_experiments_branches(self, field_name):
        self.initial[field_name] = [
            self.format_branch_choice(
                branch.child_experiment.slug,
                branch.child_experiment.name,
                branch.branch_slug,
            )[0]
            for branch in getattr(self.instance, field_name)
        ]

    def save_experiments_branches(self, field_name, model):
        experiments_branches = self.cleaned_data.pop(field_name)

        if experiments_branches is not None:
            model.objects.filter(parent_experiment=self.instance).all().delete()
            for experiment_branch in experiments_branches:
                experiment_slug, branch_slug = experiment_branch.split(":")
                if branch_slug.strip() == "None":
                    branch_slug = None
                model.objects.create(
                    parent_experiment=self.instance,
                    child_experiment=NimbusExperiment.objects.get(slug=experiment_slug),
                    branch_slug=branch_slug,
                )

    def setup_channel_choices(self):
        self.fields["channel"].choices = [
            (channel.value, channel.label)
            for channel in NimbusExperiment.Channel
            if channel in self.instance.application_config.channel_app_id
        ]

        self.fields["channels"].choices = [
            (channel.value, channel.label)
            for channel in NimbusExperiment.Channel
            if (
                channel in self.instance.application_config.channel_app_id
                and channel != NimbusExperiment.Channel.NO_CHANNEL
            )
        ]

    def clean(self):
        cleaned_data = super().clean()
        if not cleaned_data.get("is_first_run"):
            cleaned_data["proposed_release_date"] = None
        return cleaned_data

    def clean_targeting_config_slug(self):
        return (
            self.cleaned_data["targeting_config_slug"]
            or NimbusExperiment.TargetingConfig.NO_TARGETING
        )

    @transaction.atomic
    def save(self, *args, **kwargs):
        instance = super().save(*args, **kwargs)
        self.save_experiments_branches(
            "required_experiments_branches", NimbusExperimentBranchThroughRequired
        )
        self.save_experiments_branches(
            "excluded_experiments_branches", NimbusExperimentBranchThroughExcluded
        )
        return instance

    def get_changelog_message(self):
        return f"{self.request.user} updated audience"


class RolloutFeaturesForm(NimbusChangeLogFormMixin, forms.ModelForm):
    feature_configs = FeatureConfigModelChoiceField(
        required=False,
        queryset=NimbusFeatureConfig.objects.all(),
        widget=FeatureConfigMultiSelectWidget(attrs={}),
    )

    class Meta:
        model = NimbusExperiment
        fields = (
            "feature_configs",
            "warn_feature_schema",
            "prevent_pref_conflicts",
        )
        widgets = {
            "warn_feature_schema": forms.CheckboxInput(
                attrs={"class": "form-check-input"}
            ),
            "prevent_pref_conflicts": forms.CheckboxInput(
                attrs={"class": "form-check-input"}
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        screenshot_formset_args = {
            "data": self.data or None,
            "instance": self.reference_branch,
            "prefix": "rollout-screenshots",
        }
        if self.files:
            screenshot_formset_args["files"] = self.files
        self.rollout_screenshots = RolloutScreenshotFormSet(**screenshot_formset_args)

        for screenshot_form in self.rollout_screenshots.forms:
            screenshot_form.fields["image"].widget.attrs.update(
                {
                    "hx-post": reverse(
                        "nimbus-ui-new-upload-rollout-screenshot",
                        kwargs={"slug": self.instance.slug},
                    ),
                    "hx-trigger": "change",
                    "hx-select": "#rollout-rollout-features-body",
                    "hx-target": "#rollout-rollout-features-body",
                }
            )

        self.branch_feature_values = RolloutBranchFeatureValueFormSet(
            data=self.get_branch_feature_values_data(),
            instance=self.reference_branch,
            prefix="branch-feature-value",
        )

        self.fields["feature_configs"].queryset = NimbusFeatureConfig.objects.filter(
            application=self.instance.application
        ).order_by("slug")

        self.fields["feature_configs"].widget.attrs.update(
            {
                "hx-post": reverse(
                    "nimbus-ui-new-update-rollout-features",
                    kwargs={"slug": self.instance.slug},
                ),
                "hx-trigger": "change",
                "hx-select": "#rollout-features-config-body",
                "hx-target": "#rollout-features-config-body",
                "hx-swap": "outerHTML",
            }
        )

    def get_branch_feature_values_data(self):
        # Add temporary formset rows so newly selected, unsaved features get JSON
        # editors during the HTMX preview before Save persists them.
        if not self.is_bound:
            return None

        data = self.data.copy()
        prefix = "branch-feature-value"
        total_forms_key = f"{prefix}-TOTAL_FORMS"
        total_forms = int(data[total_forms_key])
        selected = self._get_selected_feature_config_ids(data)

        for index in range(total_forms):
            feature_config_id = data.get(f"{prefix}-{index}-feature_config")
            if feature_config_id and int(feature_config_id) not in selected:
                data[f"{prefix}-{index}-DELETE"] = "on"

        submitted = {
            int(data[f"{prefix}-{index}-feature_config"])
            for index in range(total_forms)
            if data.get(f"{prefix}-{index}-feature_config")
        }
        for feature_config_id in selected:
            if feature_config_id not in submitted:
                data[f"{prefix}-{total_forms}-feature_config"] = feature_config_id
                data[f"{prefix}-{total_forms}-value"] = "{}"
                total_forms += 1

        data[total_forms_key] = str(total_forms)
        return data

    def _get_selected_feature_config_ids(self, data):
        selected_values = self.fields["feature_configs"].widget.value_from_datadict(
            data, self.files, "feature_configs"
        )
        return [
            int(feature_config_id)
            for feature_config_id in selected_values or []
            if feature_config_id
        ]

    @property
    def errors(self):
        errors = super().errors
        if any(self.branch_feature_values.errors):
            errors["branch_feature_values"] = self.branch_feature_values.errors
        if any(self.rollout_screenshots.errors):
            errors["rollout_screenshots"] = self.rollout_screenshots.errors
        return errors

    def is_valid(self):
        return (
            super().is_valid()
            and self.branch_feature_values.is_valid()
            and self.rollout_screenshots.is_valid()
        )

    @transaction.atomic
    def save(self, *args, **kwargs):
        self.branch_feature_values.save()
        self.rollout_screenshots.save()

        experiment = super().save(*args, **kwargs)

        saved_experiment_feature_configs = set(experiment.feature_configs.all())
        saved_branch_feature_configs = {
            feature_value.feature_config
            for feature_value in NimbusBranchFeatureValue.objects.filter(
                branch__experiment=experiment
            )
        }
        new_feature_configs = (
            saved_experiment_feature_configs - saved_branch_feature_configs
        )
        deleted_feature_configs = (
            saved_branch_feature_configs - saved_experiment_feature_configs
        )

        self.reference_branch.feature_values.filter(
            feature_config__in=deleted_feature_configs
        ).delete()

        for feature_config in new_feature_configs:
            self.reference_branch.feature_values.create(
                feature_config=feature_config, value="{}"
            )

        return experiment

    def get_changelog_message(self):
        return f"{self.request.user} updated rollout features"

    @property
    def reference_branch(self):
        return self.instance.reference_branch or self.instance.branches.first()


class RolloutScreenshotCreateForm(RolloutFeaturesForm):
    @transaction.atomic
    def save(self, *args, **kwargs):
        experiment = super().save(*args, **kwargs)
        self.reference_branch.screenshots.create()
        return experiment

    def get_changelog_message(self):
        return f"{self.request.user} added a rollout screenshot"


class RolloutScreenshotDeleteForm(RolloutFeaturesForm):
    screenshot_id = forms.ModelChoiceField(queryset=NimbusBranchScreenshot.objects.all())

    class Meta:
        model = NimbusExperiment
        fields = [
            "screenshot_id",
            *RolloutFeaturesForm.Meta.fields,
        ]
        widgets = RolloutFeaturesForm.Meta.widgets

    @transaction.atomic
    def save(self, *args, **kwargs):
        experiment = super().save(*args, **kwargs)
        screenshot = self.cleaned_data["screenshot_id"]
        screenshot.delete()
        return experiment

    def get_changelog_message(self):
        return f"{self.request.user} removed a rollout screenshot"


class OrderedBranchFormSet(BaseInlineFormSet):
    """
    Branch FormSet with reference branch first and remaining branches ordered
    by slug, matching NimbusExperiment.get_sorted_branches
    """

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .order_by(
                Case(When(id=self.instance.reference_branch_id, then=0), default=1),
                "slug",
                "id",
            )
        )

    def validate_unique(self):
        pass

    def clean(self):
        super().clean()
        seen = set()
        for form in self.forms:
            if self._should_delete_form(form):
                continue
            slug = slugify(form.cleaned_data.get("name", ""))
            if slug and slug in seen:
                form.add_error("name", NimbusUIConstants.ERROR_SLUG_DUPLICATE_BRANCH)
            seen.add(slug)

    def save(self, *args, **kwargs):
        for form in self.initial_forms:
            if self._should_delete_form(form) or (
                form.initial.get("slug") != form.instance.slug
            ):
                self.model.objects.filter(pk=form.instance.pk).update(
                    slug=f"tmp-{form.instance.pk}"
                )
        return super().save(*args, **kwargs)


class ExperimentBranchForm(forms.ModelForm):
    name = forms.CharField(
        required=False, widget=forms.TextInput(attrs={"class": "form-control"})
    )
    slug = forms.CharField(
        required=False,
        widget=forms.widgets.HiddenInput(),
    )
    description = forms.CharField(
        required=False, widget=forms.TextInput(attrs={"class": "form-control"})
    )
    ratio = forms.IntegerField(
        required=False,
        min_value=0,
        widget=forms.NumberInput(attrs={"class": "form-control", "min": 0, "step": 1}),
    )

    class Meta:
        model = NimbusBranch
        fields = ("name", "description", "ratio", "slug")

    def clean_ratio(self):
        ratio = self.cleaned_data["ratio"]
        if ratio is None and self.add_prefix("ratio") in self.data:
            raise forms.ValidationError("This field is required.")
        return ratio

    def __init__(self, *args, prefix=None, **kwargs):
        super().__init__(*args, prefix=prefix, **kwargs)

        self.NimbusBranchFeatureValueFormSet = inlineformset_factory(
            NimbusBranch,
            NimbusBranchFeatureValue,
            form=RolloutBranchFeatureValueForm,
            extra=0,
        )
        self.branch_feature_values = self.NimbusBranchFeatureValueFormSet(
            data=self.data or None,
            instance=self.instance,
            prefix=f"{prefix}-feature-value",
        )
        for feature_value_form in self.branch_feature_values.forms:
            feature_value_form.is_deleted = bool(feature_value_form["DELETE"].value())

        self.NimbusBranchScreenshotFormSet = inlineformset_factory(
            NimbusBranch,
            NimbusBranchScreenshot,
            form=ExperimentBranchScreenshotForm,
            extra=0,
        )
        self.screenshot_formset = self.NimbusBranchScreenshotFormSet(
            data=self.data or None,
            files=self.files or None,
            instance=self.instance,
            prefix=f"{prefix}-screenshots",
        )
        for screenshot_form in self.screenshot_formset.forms:
            screenshot_form.is_deleted = bool(screenshot_form["DELETE"].value())

    def has_changed(self):
        return (
            super().has_changed()
            or self.branch_feature_values.has_changed()
            or self.screenshot_formset.has_changed()
        )

    @property
    def errors(self):
        errors = super().errors
        feature_value_errors = [
            feature_value_form.errors
            for feature_value_form in self.branch_feature_values.forms
            if not feature_value_form.is_deleted
        ]
        if any(feature_value_errors):
            errors["branch_feature_values"] = feature_value_errors
        if any(self.screenshot_formset.errors):
            errors["screenshots"] = self.screenshot_formset.errors
        return errors

    def is_valid(self):
        return (
            super().is_valid()
            and self.branch_feature_values.is_valid()
            and self.screenshot_formset.is_valid()
        )

    def clean_name(self):
        name = self.cleaned_data["name"]
        slug = slugify(name)
        if not slug:
            raise forms.ValidationError(NimbusUIConstants.ERROR_NAME_INVALID)
        return name

    def clean(self):
        cleaned_data = super().clean()
        if "name" in cleaned_data:
            cleaned_data["slug"] = slugify(cleaned_data["name"])
        return cleaned_data

    def validate_unique(self):
        pass

    @transaction.atomic
    def save(self, *args, **kwargs):
        branch = super().save(*args, **kwargs)
        self.branch_feature_values.save()
        self.screenshot_formset.save()
        return branch


class ExperimentBranchesForm(NimbusChangeLogFormMixin, forms.ModelForm):
    MAX_BRANCHES = 20

    feature_configs = FeatureConfigModelChoiceField(
        required=False,
        queryset=NimbusFeatureConfig.objects.all(),
        widget=FeatureConfigMultiSelectWidget(attrs={}),
    )

    update_on_change_fields = ("feature_configs", "equal_branch_ratio")
    branch_limit_reached = False

    class Meta:
        model = NimbusExperiment
        fields = (
            "feature_configs",
            "warn_feature_schema",
            "equal_branch_ratio",
            "prevent_pref_conflicts",
            "is_holdback",
        )
        widgets = {
            field: forms.CheckboxInput(attrs={"class": "form-check-input"})
            for field in (
                "warn_feature_schema",
                "equal_branch_ratio",
                "prevent_pref_conflicts",
                "is_holdback",
            )
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.NimbusBranchFormSet = inlineformset_factory(
            NimbusExperiment,
            NimbusBranch,
            form=ExperimentBranchForm,
            formset=OrderedBranchFormSet,
            extra=0,
        )
        self.branches = self.NimbusBranchFormSet(
            data=self.get_branches_data(),
            files=self.files or None,
            instance=self.instance,
        )

        self.visible_branch_count = 0
        for branch_form in self.branches.forms:
            branch_form.is_deleted = bool(branch_form["DELETE"].value())
            if not branch_form.is_deleted:
                self.visible_branch_count += 1

        self.fields["feature_configs"].queryset = NimbusFeatureConfig.objects.filter(
            application=self.instance.application
        ).order_by("slug")

        update_url = reverse(
            "nimbus-ui-new-update-branches", kwargs={"slug": self.instance.slug}
        )
        update_on_change_attrs = {
            "hx-post": update_url,
            "hx-trigger": "change",
            "hx-select": "#branches-config-body",
            "hx-target": "#branches-config-body",
            "hx-swap": "outerHTML",
        }
        for field in self.update_on_change_fields:
            self.fields[field].widget.attrs.update(update_on_change_attrs)

        for branch_form in self.branches.forms:
            for screenshot_form in branch_form.screenshot_formset.forms:
                screenshot_form.fields["image"].widget.attrs["hx-preserve"] = "true"

    def get_branches_data(self):
        if not self.is_bound:
            return None

        data = self.preview_branches(self.data.copy())
        selected = self.get_selected_feature_config_ids(data)
        for index in range(int(data.get("branches-TOTAL_FORMS", 0))):
            self.preview_feature_values(data, f"branches-{index}-feature-value", selected)
        return data

    def preview_branches(self, data):
        return data

    @staticmethod
    def get_index(data, key):
        try:
            return int(data.get(key))
        except (TypeError, ValueError):
            return None

    def get_selected_feature_config_ids(self, data):
        selected_values = self.fields["feature_configs"].widget.value_from_datadict(
            data, self.files, "feature_configs"
        )
        return [int(value) for value in selected_values or [] if value]

    @staticmethod
    def preview_feature_values(data, prefix, selected):
        total_forms = int(data.get(f"{prefix}-TOTAL_FORMS", 0))
        present = set()
        for index in range(total_forms):
            feature_config_id = data.get(f"{prefix}-{index}-feature_config")
            if not feature_config_id:
                continue
            if int(feature_config_id) in selected:
                present.add(int(feature_config_id))
                data.pop(f"{prefix}-{index}-DELETE", None)
            else:
                data[f"{prefix}-{index}-DELETE"] = "on"

        for feature_config_id in selected:
            if feature_config_id not in present:
                data[f"{prefix}-{total_forms}-feature_config"] = feature_config_id
                data[f"{prefix}-{total_forms}-value"] = "{}"
                total_forms += 1
        data[f"{prefix}-TOTAL_FORMS"] = str(total_forms)

    @property
    def errors(self):
        errors = super().errors
        branch_errors = [
            branch_form.errors
            for branch_form in self.branches.forms
            if not branch_form.is_deleted
        ]
        if any(branch_errors):
            errors["branches"] = branch_errors
        return errors

    def is_valid(self):
        return super().is_valid() and self.branches.is_valid()

    @transaction.atomic
    def save(self, *args, **kwargs):
        self.branches.save()
        experiment = super().save(*args, **kwargs)

        if not experiment.reference_branch_id and (
            first_branch := experiment.branches.order_by("id").first()
        ):
            experiment.reference_branch = first_branch
            experiment.save()

        saved_experiment_feature_configs = set(experiment.feature_configs.all())
        saved_branch_feature_configs = {
            feature_value.feature_config
            for feature_value in NimbusBranchFeatureValue.objects.filter(
                branch__experiment=experiment
            )
        }
        new_feature_configs = (
            saved_experiment_feature_configs - saved_branch_feature_configs
        )
        deleted_feature_configs = (
            saved_branch_feature_configs - saved_experiment_feature_configs
        )

        for branch in experiment.branches.all():
            branch.feature_values.filter(
                feature_config__in=deleted_feature_configs
            ).delete()
            for feature_config in new_feature_configs:
                branch.feature_values.create(feature_config=feature_config, value="{}")

        if experiment.equal_branch_ratio:
            experiment.branches.all().update(ratio=1)

        return experiment

    def get_changelog_message(self):
        return f"{self.request.user} updated features and branches"


class ExperimentBranchCreateForm(ExperimentBranchesForm):
    def preview_branches(self, data):
        prefix = "branches"
        total_forms = int(data.get(f"{prefix}-TOTAL_FORMS", 0))
        visible = [
            index
            for index in range(total_forms)
            if not data.get(f"{prefix}-{index}-DELETE")
        ]
        if len(visible) >= self.MAX_BRANCHES:
            self.branch_limit_reached = True
            return data

        if visible:
            names_used = {data.get(f"{prefix}-{index}-name") for index in visible} | set(
                self.instance.branches.values_list("name", flat=True)
            )
            names_all = [f"Treatment {chr(i)}" for i in range(65, 91)]
            name = sorted(set(names_all) - names_used)[0]
        else:
            name = "Control"

        new_prefix = f"{prefix}-{total_forms}"
        data[f"{new_prefix}-name"] = name
        data[f"{new_prefix}-description"] = ""
        data[f"{new_prefix}-ratio"] = "1"
        data[f"{new_prefix}-feature-value-TOTAL_FORMS"] = "0"
        data[f"{new_prefix}-feature-value-INITIAL_FORMS"] = "0"
        data[f"{new_prefix}-screenshots-TOTAL_FORMS"] = "0"
        data[f"{new_prefix}-screenshots-INITIAL_FORMS"] = "0"
        data[f"{prefix}-TOTAL_FORMS"] = str(total_forms + 1)
        return data

    def clean(self):
        cleaned_data = super().clean()
        if self.branch_limit_reached:
            raise forms.ValidationError(
                f"An experiment may have no more than {self.MAX_BRANCHES} branches."
            )
        return cleaned_data


class ExperimentBranchDeleteForm(ExperimentBranchesForm):
    branch_index = forms.IntegerField(min_value=0)

    def preview_branches(self, data):
        index = self.get_index(data, "branch_index")
        if index is None:
            return data

        branch_id = data.get(f"branches-{index}-id")
        if branch_id and int(branch_id) == self.instance.reference_branch_id:
            return data

        data[f"branches-{index}-DELETE"] = "on"
        return data

    def clean_branch_index(self):
        index = self.cleaned_data["branch_index"]
        if index >= len(self.branches.forms):
            raise forms.ValidationError("Branch does not exist.")
        branch = self.branches.forms[index].instance
        if branch.pk is not None and branch.pk == self.instance.reference_branch_id:
            raise forms.ValidationError("You cannot delete the reference branch.")
        return index


class ExperimentBranchScreenshotCreateForm(ExperimentBranchesForm):
    branch_index = forms.IntegerField(min_value=0)

    def preview_branches(self, data):
        index = self.get_index(data, "branch_index")
        if index is None:
            return data

        total_key = f"branches-{index}-screenshots-TOTAL_FORMS"
        if total_key in data:
            data[total_key] = str(int(data[total_key]) + 1)
        return data

    def clean_branch_index(self):
        index = self.cleaned_data["branch_index"]
        if index >= len(self.branches.forms) or self.branches.forms[index].is_deleted:
            raise forms.ValidationError("Branch does not exist.")
        return index


class ExperimentBranchScreenshotDeleteForm(ExperimentBranchesForm):
    branch_index = forms.IntegerField(min_value=0)
    screenshot_index = forms.IntegerField(min_value=0)

    def preview_branches(self, data):
        branch_index = self.get_index(data, "branch_index")
        screenshot_index = self.get_index(data, "screenshot_index")
        if branch_index is None or screenshot_index is None:
            return data

        data[f"branches-{branch_index}-screenshots-{screenshot_index}-DELETE"] = "on"
        return data

    def clean(self):
        cleaned_data = super().clean()
        branch_index = cleaned_data.get("branch_index")
        screenshot_index = cleaned_data.get("screenshot_index")
        if branch_index is not None and screenshot_index is not None:
            if branch_index >= len(self.branches.forms) or screenshot_index >= len(
                self.branches.forms[branch_index].screenshot_formset.forms
            ):
                raise forms.ValidationError("Screenshot does not exist.")
        return cleaned_data


class QAStatusCardForm(NimbusChangeLogFormMixin, forms.ModelForm):
    class Meta:
        model = NimbusExperiment
        fields = [
            "qa_status",
            "qa_comment",
            "qa_run_test_plan_url",
            "qa_run_testrail_url",
        ]
        widgets = {
            "qa_status": SingleSelectWidget(),
            "qa_comment": forms.Textarea(
                attrs={
                    "class": "form-control",
                    "rows": 4,
                    "placeholder": "Add QA comment or attach relevant links",
                }
            ),
            "qa_run_test_plan_url": forms.URLInput(attrs={"class": "form-control"}),
            "qa_run_testrail_url": forms.URLInput(attrs={"class": "form-control"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["qa_status"].required = False
        self._initial_qa_status = self.instance.qa_status if self.instance.pk else None

    @transaction.atomic
    def save(self, *args, **kwargs):
        new_qa_status = self.cleaned_data.get("qa_status")
        if self._initial_qa_status != new_qa_status:
            if new_qa_status != NimbusExperiment.QAStatus.NOT_SET:
                self.instance.qa_run_date = timezone.now().date()

        return super().save(*args, **kwargs)

    def clean_qa_status(self):
        return self.cleaned_data["qa_status"] or NimbusExperiment.QAStatus.NOT_SET

    def get_changelog_message(self):
        return f"{self.request.user} updated QA"


class SignoffCardForm(NimbusChangeLogFormMixin, forms.ModelForm):
    class Meta:
        model = NimbusExperiment
        fields = ["qa_signoff", "vp_signoff", "legal_signoff"]
        widgets = {
            "qa_signoff": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "vp_signoff": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "legal_signoff": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }

    def get_changelog_message(self):
        return f"{self.request.user} updated sign off"


class TagAssignForm(NimbusChangeLogFormMixin, forms.ModelForm):
    class Meta:
        model = NimbusExperiment
        fields = ["tags"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["tags"].queryset = Tag.objects.all().order_by("name")
        self.fields["tags"].widget = forms.CheckboxSelectMultiple()

    def get_changelog_message(self):
        return f"{self.request.user} updated tags"


class CollaboratorsForm(NimbusChangeLogFormMixin, forms.ModelForm):
    collaborators = forms.ModelMultipleChoiceField(
        queryset=User.objects.all().order_by("email"),
        widget=MultiSelectWidget(),
        required=False,
        label="Collaborators",
    )

    class Meta:
        model = NimbusExperiment
        fields = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.fields["collaborators"].initial = self.instance.subscribers.all()

    @transaction.atomic
    def save(self, commit=True):
        experiment = super().save(commit=commit)
        if commit:
            experiment.subscribers.set(self.cleaned_data["collaborators"])
        return experiment

    def get_changelog_message(self):
        return f"{self.request.user} updated collaborators"


class UpdateStatusForm(NimbusChangeLogFormMixin, forms.ModelForm):
    status = None
    status_next = None
    publish_status = None
    is_paused = None

    required_status = None
    required_status_next = None
    required_publish_status = None
    required_is_paused = None
    requires_valid_rollout_launch = False
    requires_rollout_reenable_support = False

    class Meta:
        model = NimbusExperiment
        fields = []

    def clean(self):
        cleaned_data = super().clean()

        required_state = (
            self.required_status,
            self.required_status_next,
            self.required_publish_status,
            self.required_is_paused,
        )
        current_state = (
            self.instance.status,
            self.instance.status_next,
            self.instance.publish_status,
            self.instance.is_paused,
        )

        state_mismatch = (
            self.required_status != self.instance.status
            or self.required_status_next != self.instance.status_next
            or self.required_publish_status != self.instance.publish_status
            or (
                self.required_is_paused is not None
                and self.required_is_paused != self.instance.is_paused
            )
        )

        if state_mismatch:
            raise forms.ValidationError(
                NimbusUIConstants.ERROR_INVALID_STATE_TRANSITION.format(
                    required_state=required_state,
                    current_state=current_state,
                )
            )

        if not self.instance.is_rollout and NimbusConstants.Status.DISABLED in (
            *required_state,
            *current_state,
            self.status,
            self.status_next,
        ):
            raise forms.ValidationError(
                NimbusUIConstants.ERROR_INVALID_DISABLED_TRANSITION
            )

        if self.requires_valid_rollout_launch:
            from experimenter.experiments.api.v5.serializers import (
                NimbusRolloutReviewSerializer,
            )

            if self.instance.get_invalid_fields_errors(
                serializer_class=NimbusRolloutReviewSerializer
            ):
                raise forms.ValidationError(
                    NimbusUIConstants.ERROR_INVALID_ROLLOUT_LAUNCH
                )

        if (
            self.requires_rollout_reenable_support
            and not self.instance.supports_rollout_reenable
        ):
            raise forms.ValidationError(
                NimbusUIConstants.ERROR_ROLLOUT_REENABLE_UNSUPPORTED_VERSION
            )

        return cleaned_data

    @transaction.atomic
    def save(self, commit=True):
        self.instance.status = self.status
        self.instance.status_next = self.status_next
        previous_publish_status = self.instance.publish_status
        self.instance.publish_status = self.publish_status

        if self.is_paused is not None:
            self.instance.is_paused = self.is_paused

        if self.status == NimbusExperiment.Status.DRAFT:
            self.instance.published_dto = None

        if (
            previous_publish_status == NimbusExperiment.PublishStatus.REVIEW
            and self.publish_status != NimbusExperiment.PublishStatus.REVIEW
        ):
            last_review_request = self.instance.changes.latest_review_request()
            if last_review_request is not None:
                delta = datetime.now(UTC) - last_review_request.changed_on
                delta_ms = int(delta.total_seconds() * 1000)
                metrics.timing(
                    "review_timing",
                    value=delta_ms,
                    tags=[f"status:{self.publish_status}"],
                )

        return super().save(commit=commit)


# Draft to Live transitions


class DraftReviewRolloutForm(SlackNotificationMixin, UpdateStatusForm):
    requires_valid_rollout_launch = True
    required_status = NimbusExperiment.Status.DRAFT
    required_status_next = None
    required_publish_status = NimbusExperiment.PublishStatus.IDLE

    status = NimbusExperiment.Status.DRAFT
    status_next = NimbusExperiment.Status.LIVE
    publish_status = NimbusExperiment.PublishStatus.REVIEW

    slack_action = SlackConstants.SLACK_ACTION_LAUNCH_REQUEST

    def get_changelog_message(self):
        return f"{self.request.user} requested rollout launch without Preview"


class DraftReviewApproveRolloutForm(UpdateStatusForm):
    requires_valid_rollout_launch = True
    required_status = NimbusExperiment.Status.DRAFT
    required_status_next = NimbusExperiment.Status.LIVE
    required_publish_status = NimbusExperiment.PublishStatus.REVIEW

    status = NimbusExperiment.Status.DRAFT
    status_next = NimbusExperiment.Status.LIVE
    publish_status = NimbusExperiment.PublishStatus.APPROVED

    def get_changelog_message(self):
        return f"{self.request.user} approved the review."

    @transaction.atomic
    def save(self, commit=True):
        experiment = super().save(commit=commit)
        experiment.stage_rollout_phase_advance()
        experiment.allocate_bucket_range()
        nimbus_check_kinto_push_queue_by_collection.apply_async(
            countdown=5, args=[experiment.kinto_collection]
        )
        remove_emoji_from_message_async.delay(
            experiment.id,
            NimbusConstants.AlertType.LAUNCH_REQUEST,
            SlackConstants.EmojiReaction.PENDING,
        )
        add_emoji_to_message_async.delay(
            experiment.id,
            NimbusConstants.AlertType.LAUNCH_REQUEST,
            SlackConstants.EmojiReaction.APPROVE,
        )

        return experiment


class DraftReviewRejectForm(CancelRequestMixin, UpdateStatusForm):
    required_status = NimbusExperiment.Status.DRAFT
    required_status_next = NimbusExperiment.Status.LIVE
    required_publish_status = NimbusExperiment.PublishStatus.REVIEW

    status = NimbusExperiment.Status.DRAFT
    status_next = None
    publish_status = NimbusExperiment.PublishStatus.IDLE
    cancel_request_alert_type = NimbusConstants.AlertType.LAUNCH_REQUEST

    changelog_message = forms.CharField(
        required=False, label="Changelog Message", max_length=1000
    )

    cancel_message = forms.CharField(
        required=False, label="Cancel Message", max_length=1000
    )

    def get_changelog_message(self):
        if self.cleaned_data.get("changelog_message"):
            return (
                f"{self.request.user} rejected the review with reason: "
                f"{self.cleaned_data['changelog_message']}"
            )
        return f"{self.request.user} {self.cleaned_data['cancel_message']}"


# Preview to Live transitions


class PreviewReviewRolloutForm(SlackNotificationMixin, UpdateStatusForm):
    requires_valid_rollout_launch = True
    required_status = NimbusExperiment.Status.PREVIEW
    required_status_next = None
    required_publish_status = NimbusExperiment.PublishStatus.IDLE

    status = NimbusExperiment.Status.DRAFT
    status_next = NimbusExperiment.Status.LIVE
    publish_status = NimbusExperiment.PublishStatus.REVIEW

    slack_action = SlackConstants.SLACK_ACTION_LAUNCH_REQUEST

    def get_changelog_message(self):
        return f"{self.request.user} requested rollout launch from Preview"


# Preview to Draft transitions


class DraftToPreviewRolloutForm(UpdateStatusForm):
    required_status = NimbusExperiment.Status.DRAFT
    required_status_next = None
    required_publish_status = NimbusExperiment.PublishStatus.IDLE

    status = NimbusExperiment.Status.PREVIEW
    status_next = None
    publish_status = NimbusExperiment.PublishStatus.IDLE

    def get_changelog_message(self):
        return f"{self.request.user} launched rollout to Preview"

    @transaction.atomic
    def save(self, commit=True):
        experiment = super().save(commit=commit)
        experiment.stage_rollout_phase_advance()
        experiment.allocate_bucket_range()
        nimbus_synchronize_preview_experiments_in_kinto.apply_async(countdown=5)
        return experiment


class PreviewToDraftRolloutForm(UpdateStatusForm):
    required_status = NimbusExperiment.Status.PREVIEW
    required_status_next = None
    required_publish_status = NimbusExperiment.PublishStatus.IDLE

    status = NimbusExperiment.Status.DRAFT
    status_next = None
    publish_status = NimbusExperiment.PublishStatus.IDLE

    def get_changelog_message(self):
        return f"{self.request.user} moved the rollout back to Draft"

    @transaction.atomic
    def save(self, commit=True):
        experiment = super().save(commit=commit)
        experiment.revert_staged_rollout_phase_advance()
        nimbus_synchronize_preview_experiments_in_kinto.apply_async(countdown=5)
        return experiment


# Experiment Preview transitions


class DraftToPreviewForm(UpdateStatusForm):
    required_status = NimbusExperiment.Status.DRAFT
    required_status_next = None
    required_publish_status = NimbusExperiment.PublishStatus.IDLE
    required_is_paused = False

    status = NimbusExperiment.Status.PREVIEW
    status_next = None
    publish_status = NimbusExperiment.PublishStatus.IDLE

    def get_changelog_message(self):
        return f"{self.request.user} launched experiment to Preview"

    @transaction.atomic
    def save(self, commit=True):
        experiment = super().save(commit=commit)
        experiment.allocate_bucket_range()
        nimbus_synchronize_preview_experiments_in_kinto.apply_async(countdown=5)
        return experiment


class PreviewToDraftForm(UpdateStatusForm):
    required_status = NimbusExperiment.Status.PREVIEW
    required_status_next = None
    required_publish_status = NimbusExperiment.PublishStatus.IDLE
    required_is_paused = False

    status = NimbusExperiment.Status.DRAFT
    status_next = None
    publish_status = NimbusExperiment.PublishStatus.IDLE

    def get_changelog_message(self):
        return f"{self.request.user} moved the experiment back to Draft"

    @transaction.atomic
    def save(self, commit=True):
        experiment = super().save(commit=commit)
        nimbus_synchronize_preview_experiments_in_kinto.apply_async(countdown=5)
        return experiment


# Phase advance transitions


class AdvancePhaseReviewRolloutForm(SlackNotificationMixin, UpdateStatusForm):
    requires_valid_rollout_launch = True
    required_status = NimbusExperiment.Status.LIVE
    required_status_next = None
    required_publish_status = NimbusExperiment.PublishStatus.IDLE

    status = NimbusExperiment.Status.LIVE
    status_next = NimbusExperiment.Status.LIVE
    publish_status = NimbusExperiment.PublishStatus.REVIEW
    slack_action = SlackConstants.SLACK_ACTION_ADVANCE_ROLLOUT_PHASE_REQUEST

    def get_changelog_message(self):
        return f"{self.request.user} requested review to advance rollout phase"


class AdvancePhaseReviewApproveRolloutForm(UpdateStatusForm):
    requires_valid_rollout_launch = True
    required_status = NimbusExperiment.Status.LIVE
    required_status_next = NimbusExperiment.Status.LIVE
    required_publish_status = NimbusExperiment.PublishStatus.REVIEW

    status = NimbusExperiment.Status.LIVE
    status_next = NimbusExperiment.Status.LIVE
    publish_status = NimbusExperiment.PublishStatus.APPROVED

    def get_changelog_message(self):
        return f"{self.request.user} approved the advance rollout phase review request"

    @transaction.atomic
    def save(self, commit=True):
        experiment = super().save(commit=commit)
        experiment.stage_rollout_phase_advance()
        experiment.allocate_bucket_range()
        nimbus_check_kinto_push_queue_by_collection.apply_async(
            countdown=5, args=[experiment.kinto_collection]
        )
        remove_emoji_from_message_async.delay(
            experiment.id,
            NimbusConstants.AlertType.UPDATE_REQUEST,
            SlackConstants.EmojiReaction.PENDING,
        )
        add_emoji_to_message_async.delay(
            experiment.id,
            NimbusConstants.AlertType.UPDATE_REQUEST,
            SlackConstants.EmojiReaction.APPROVE,
        )

        return experiment


class AdvancePhaseReviewRejectRolloutForm(CancelRequestMixin, UpdateStatusForm):
    required_status = NimbusExperiment.Status.LIVE
    required_status_next = NimbusExperiment.Status.LIVE
    required_publish_status = NimbusExperiment.PublishStatus.REVIEW

    status = NimbusExperiment.Status.LIVE
    status_next = None
    publish_status = NimbusExperiment.PublishStatus.IDLE
    cancel_request_alert_type = NimbusConstants.AlertType.UPDATE_REQUEST

    changelog_message = forms.CharField(
        required=False, label="Changelog Message", max_length=1000
    )

    cancel_message = forms.CharField(
        required=False, label="Cancel Message", max_length=1000
    )

    def get_changelog_message(self):
        if self.cleaned_data.get("changelog_message"):
            return (
                f"{self.request.user} rejected the review with reason: "
                f"{self.cleaned_data['changelog_message']}"
            )
        return f"{self.request.user} {self.cleaned_data['cancel_message']}"


# Live to disabled transitions


class LiveToDisabledReviewRolloutForm(SlackNotificationMixin, UpdateStatusForm):
    required_status = NimbusExperiment.Status.LIVE
    required_status_next = None
    required_publish_status = NimbusExperiment.PublishStatus.IDLE

    status = NimbusExperiment.Status.LIVE
    status_next = NimbusExperiment.Status.DISABLED
    publish_status = NimbusExperiment.PublishStatus.REVIEW
    slack_action = SlackConstants.SLACK_ACTION_DISABLE_ROLLOUT_REQUEST

    def clean(self):
        cleaned_data = super().clean()
        if not self.instance.is_rollout_with_phases:
            raise forms.ValidationError(
                NimbusUIConstants.ERROR_INVALID_PHASELESS_ROLLOUT_DISABLED_TRANSITION
            )
        return cleaned_data

    def get_changelog_message(self):
        return f"{self.request.user} requested review to disable rollout"


class LiveToDisabledReviewApproveRolloutForm(UpdateStatusForm):
    required_status = NimbusExperiment.Status.LIVE
    required_status_next = NimbusExperiment.Status.DISABLED
    required_publish_status = NimbusExperiment.PublishStatus.REVIEW

    status = NimbusExperiment.Status.LIVE
    status_next = NimbusExperiment.Status.DISABLED
    publish_status = NimbusExperiment.PublishStatus.APPROVED

    def get_changelog_message(self):
        return f"{self.request.user} approved the disable rollout review request"

    @transaction.atomic
    def save(self, commit=True):
        experiment = super().save(commit=commit)
        nimbus_check_kinto_push_queue_by_collection.apply_async(
            countdown=5, args=[experiment.kinto_collection]
        )
        remove_emoji_from_message_async.delay(
            experiment.id,
            NimbusConstants.AlertType.END_EXPERIMENT_REQUEST,
            SlackConstants.EmojiReaction.PENDING,
        )
        add_emoji_to_message_async.delay(
            experiment.id,
            NimbusConstants.AlertType.END_EXPERIMENT_REQUEST,
            SlackConstants.EmojiReaction.APPROVE,
        )

        return experiment


class LiveToDisabledReviewRejectRolloutForm(CancelRequestMixin, UpdateStatusForm):
    required_status = NimbusExperiment.Status.LIVE
    required_status_next = NimbusExperiment.Status.DISABLED
    required_publish_status = NimbusExperiment.PublishStatus.REVIEW

    status = NimbusExperiment.Status.LIVE
    status_next = None
    publish_status = NimbusExperiment.PublishStatus.IDLE
    cancel_request_alert_type = NimbusConstants.AlertType.END_EXPERIMENT_REQUEST

    changelog_message = forms.CharField(
        required=False, label="Changelog Message", max_length=1000
    )

    cancel_message = forms.CharField(
        required=False, label="Cancel Message", max_length=1000
    )

    def get_changelog_message(self):
        if self.cleaned_data.get("changelog_message"):
            return (
                f"{self.request.user} rejected the review with reason: "
                f"{self.cleaned_data['changelog_message']}"
            )
        return f"{self.request.user} {self.cleaned_data['cancel_message']}"


# Disabled to Live transitions


class DisabledToLiveReviewRolloutForm(SlackNotificationMixin, UpdateStatusForm):
    requires_rollout_reenable_support = True
    required_status = NimbusExperiment.Status.DISABLED
    required_status_next = None
    required_publish_status = NimbusExperiment.PublishStatus.IDLE

    status = NimbusExperiment.Status.DISABLED
    status_next = NimbusExperiment.Status.LIVE
    publish_status = NimbusExperiment.PublishStatus.REVIEW
    slack_action = SlackConstants.SLACK_ACTION_REENABLE_ROLLOUT_REQUEST

    def get_changelog_message(self):
        return f"{self.request.user} requested review to re-enable rollout"


class DisabledToLiveDuplicatePhaseReviewRolloutForm(DisabledToLiveReviewRolloutForm):
    def get_changelog_message(self):
        return (
            f"{self.request.user} duplicated the final rollout phase and requested "
            "review to re-enable rollout"
        )

    def clean(self):
        cleaned_data = super().clean()
        if self.instance.rollout_phase_id is None:
            raise forms.ValidationError(
                NimbusUIConstants.ERROR_ROLLOUT_REENABLE_REQUIRES_CURRENT_PHASE
            )
        return cleaned_data

    @transaction.atomic
    def save(self, commit=True):
        experiment = NimbusExperiment.objects.select_for_update().get(pk=self.instance.pk)
        self.instance = experiment
        if (
            experiment.rollout_phase_next_id is None
            and experiment.rollout_phase
            and experiment.rollout_phase == experiment.rollout_phases.last()
        ):
            experiment.rollout_phases.create(
                population_percent=experiment.rollout_phase.population_percent
            )
        return super().save(commit=commit)


class DisabledToLiveReviewApproveRolloutForm(UpdateStatusForm):
    requires_rollout_reenable_support = True
    required_status = NimbusExperiment.Status.DISABLED
    required_status_next = NimbusExperiment.Status.LIVE
    required_publish_status = NimbusExperiment.PublishStatus.REVIEW

    status = NimbusExperiment.Status.DISABLED
    status_next = NimbusExperiment.Status.LIVE
    publish_status = NimbusExperiment.PublishStatus.APPROVED

    def get_changelog_message(self):
        return f"{self.request.user} approved the re-enable rollout review request"

    @transaction.atomic
    def save(self, commit=True):
        experiment = super().save(commit=commit)
        experiment.stage_rollout_phase_advance()
        experiment.allocate_bucket_range()
        nimbus_check_kinto_push_queue_by_collection.apply_async(
            countdown=5, args=[experiment.kinto_collection]
        )
        remove_emoji_from_message_async.delay(
            experiment.id,
            NimbusConstants.AlertType.LAUNCH_REQUEST,
            SlackConstants.EmojiReaction.PENDING,
        )
        add_emoji_to_message_async.delay(
            experiment.id,
            NimbusConstants.AlertType.LAUNCH_REQUEST,
            SlackConstants.EmojiReaction.APPROVE,
        )
        return experiment


class DisabledToLiveReviewRejectRolloutForm(CancelRequestMixin, UpdateStatusForm):
    required_status = NimbusExperiment.Status.DISABLED
    required_status_next = NimbusExperiment.Status.LIVE
    required_publish_status = NimbusExperiment.PublishStatus.REVIEW

    status = NimbusExperiment.Status.DISABLED
    status_next = None
    publish_status = NimbusExperiment.PublishStatus.IDLE
    cancel_request_alert_type = NimbusConstants.AlertType.LAUNCH_REQUEST

    changelog_message = forms.CharField(
        required=False, label="Changelog Message", max_length=1000
    )
    cancel_message = forms.CharField(
        required=False, label="Cancel Message", max_length=1000
    )

    def get_changelog_message(self):
        if self.cleaned_data.get("changelog_message"):
            return (
                f"{self.request.user} rejected the review with reason: "
                f"{self.cleaned_data['changelog_message']}"
            )
        return f"{self.request.user} {self.cleaned_data['cancel_message']}"


class RolloutPhaseForm(forms.ModelForm):
    start_date = forms.DateField(
        required=False,
        widget=forms.DateInput(
            attrs={
                "type": "text",
                "class": "form-control",
                "placeholder": "From",
                "onfocus": "this.type='date'",
            }
        ),
    )
    end_date = forms.DateField(
        required=False,
        widget=forms.DateInput(
            attrs={
                "type": "text",
                "class": "form-control",
                "placeholder": "To",
                "onfocus": "this.type='date'",
            }
        ),
    )
    population_percent = forms.DecimalField(
        required=False,
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )

    class Meta:
        model = NimbusRolloutPhase
        fields = ("start_date", "end_date", "population_percent")

    def clean_population_percent(self):
        population_percent = self.cleaned_data.get("population_percent")
        if population_percent is None:
            return Decimal(0)
        return population_percent


class RolloutScheduleForm(NimbusChangeLogFormMixin, forms.ModelForm):
    rollout_plan = forms.ChoiceField(
        required=False,
        widget=SingleSelectWidget(
            attrs={
                "data-allow-clear": "false",
            }
        ),
    )
    template_name = forms.CharField(
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "Name this rollout plan",
            }
        ),
    )
    rollout_advance_observations = forms.CharField(
        required=False,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 4,
                "placeholder": "Describe observations here",
            }
        ),
    )
    rollout_pause_observations = forms.CharField(
        required=False,
        widget=forms.Textarea(
            attrs={
                "class": "form-control",
                "rows": 4,
                "placeholder": "Describe observations here",
            }
        ),
    )

    class Meta:
        model = NimbusExperiment
        fields = ("rollout_advance_observations", "rollout_pause_observations")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.NimbusRolloutPhaseFormSet = inlineformset_factory(
            NimbusExperiment,
            NimbusRolloutPhase,
            form=RolloutPhaseForm,
            extra=0,
        )
        self.plans = self.available_plans()
        annotated_phases = {
            phase.id: phase for phase in self.instance.annotated_rollout_phases()
        }
        self.locked_phase_ids = {
            phase_id
            for phase_id, phase in annotated_phases.items()
            if phase.card_status in NimbusUIConstants.RolloutPhaseStatus.LOCKED
        }
        self.rollout_phases = self.NimbusRolloutPhaseFormSet(
            data=self.get_rollout_phases_data(),
            instance=self.instance,
        )
        self.fields["rollout_plan"].choices = [("", "None")] + [
            (name, f"{name} ({NimbusRolloutPlanTemplate.summary(phases)})")
            for name, phases in self.plans.items()
        ]
        self.fields["rollout_plan"].widget.attrs.update(
            {
                "hx-post": reverse(
                    "nimbus-ui-new-apply-rollout-plan",
                    kwargs={"slug": self.instance.slug},
                ),
                "hx-trigger": "change",
                "hx-target": "#rollout-schedule-body",
                "hx-swap": "outerHTML",
                "hx-include": "closest form",
                "hx-indicator": "closest form",
            }
        )

        not_started = NimbusUIConstants.RolloutPhaseStatus.NOT_STARTED
        self.visible_phase_count = 0
        for phase_form in self.rollout_phases.forms:
            phase_form.is_deleted = bool(phase_form["DELETE"].value())
            if not phase_form.is_deleted:
                self.visible_phase_count += 1
                phase_form.number = self.visible_phase_count
            phase = annotated_phases.get(phase_form.instance.pk)
            status = phase.card_status if phase else not_started
            phase_form.card_status = status
            phase_form.card_status_display = (
                phase.card_status_display
                if phase
                else NimbusUIConstants.ROLLOUT_PHASE_STATUS_DISPLAY[not_started]
            )
            phase_form.is_current = bool(phase and phase.is_current)
            phase_form.is_locked = phase_form.instance.pk in self.locked_phase_ids
            if status == NimbusUIConstants.RolloutPhaseStatus.COMPLETE:
                disabled_fields = NimbusUIConstants.ROLLOUT_PHASE_FIELDS
            elif status in NimbusUIConstants.RolloutPhaseStatus.CURRENT:
                disabled_fields = ("population_percent", "start_date")
            else:
                disabled_fields = ()
            if phase and phase.effective_start_date:
                phase_form.initial["start_date"] = phase.effective_start_date
            for field_name in disabled_fields:
                phase_form.fields[field_name].disabled = True

        self.selected_rollout_plan = self.get_selected_rollout_plan()
        if self.is_bound:
            self.data = self.data.copy()
            self.data["rollout_plan"] = self.selected_rollout_plan
        else:
            self.initial["rollout_plan"] = self.selected_rollout_plan

    def get_rollout_phases_data(self):
        # Preview schedule changes in the formset data so they are only written to
        # the database when the card is saved.
        if not self.is_bound:
            return None

        data = self.data.copy()
        prefix = "rollout_phases"
        total_forms = int(data[f"{prefix}-TOTAL_FORMS"])

        for index in range(total_forms):
            phase_id = data.get(f"{prefix}-{index}-id")
            if phase_id and int(phase_id) in self.locked_phase_ids:
                data.pop(f"{prefix}-{index}-DELETE", None)

        return self.preview_rollout_phases(data)

    def preview_rollout_phases(self, data):
        return data

    @staticmethod
    def available_plans():
        plans = dict(NimbusUIConstants.ROLLOUT_TEMPLATE_PLANS)
        for template in NimbusRolloutPlanTemplate.objects.all():
            plans[template.name] = template.phases
        return plans

    def is_valid(self):
        return super().is_valid() and self.rollout_phases.is_valid()

    def rendered_phases(self):
        percentages = []
        for phase_form in self.rollout_phases.forms:
            if phase_form.is_deleted or phase_form.is_locked:
                continue
            value = phase_form["population_percent"].value()
            try:
                percentages.append(float(value))
            except (TypeError, ValueError):
                return None
        return percentages

    def get_selected_rollout_plan(self):
        name = self.data.get("rollout_plan") or self.instance.rollout_plan_name
        if name not in self.plans:
            return ""
        plan_phases = [float(percent) for percent in self.plans[name]]
        if self.rendered_phases() != plan_phases:
            return ""
        return name

    @transaction.atomic
    def save(self):
        self.instance.rollout_plan_name = self.selected_rollout_plan
        experiment = super().save()
        self.rollout_phases.save()
        return experiment

    def get_changelog_message(self):
        return f"{self.request.user} updated rollout schedule"


class RolloutPhaseCreateForm(RolloutScheduleForm):
    def preview_rollout_phases(self, data):
        prefix = "rollout_phases"
        total_forms_key = f"{prefix}-TOTAL_FORMS"
        total_forms = int(data[total_forms_key])
        data[f"{prefix}-{total_forms}-population_percent"] = "0"
        data[total_forms_key] = str(total_forms + 1)
        return data


class RolloutPhaseDeleteForm(RolloutScheduleForm):
    def preview_rollout_phases(self, data):
        prefix = "rollout_phases"
        index = data.get("phase_index")
        if not index:
            return data

        phase_id = data.get(f"{prefix}-{index}-id")
        if not (phase_id and int(phase_id) in self.locked_phase_ids):
            data[f"{prefix}-{index}-DELETE"] = "on"
        return data


class RolloutPlanApplyForm(RolloutScheduleForm):
    def preview_rollout_phases(self, data):
        plan_name = data.get("rollout_plan")
        if plan_name not in self.plans:
            return data

        prefix = "rollout_phases"
        total_forms_key = f"{prefix}-TOTAL_FORMS"
        total_forms = int(data[total_forms_key])

        for index in range(total_forms):
            phase_id = data.get(f"{prefix}-{index}-id")
            if not (phase_id and int(phase_id) in self.locked_phase_ids):
                data[f"{prefix}-{index}-DELETE"] = "on"

        for population_percent in self.plans[plan_name]:
            data[f"{prefix}-{total_forms}-population_percent"] = str(population_percent)
            total_forms += 1

        data[total_forms_key] = str(total_forms)
        return data


class RolloutPlanCreateForm(RolloutScheduleForm):
    def clean_template_name(self):
        name = (self.cleaned_data.get("template_name") or "").strip()
        if not name:
            raise forms.ValidationError(
                NimbusUIConstants.ERROR_ROLLOUT_PLAN_NAME_REQUIRED
            )
        if name in self.plans:
            raise forms.ValidationError(
                NimbusUIConstants.ERROR_ROLLOUT_PLAN_NAME_DUPLICATE
            )
        return name

    def submitted_phases(self):
        return [
            float(phase_form.cleaned_data["population_percent"])
            for phase_form in self.rollout_phases.forms
            if phase_form.cleaned_data.get("population_percent") is not None
            and not phase_form.cleaned_data.get("DELETE")
        ]

    def duplicate_plan_name(self):
        phases = self.submitted_phases()
        for name, plan_phases in self.plans.items():
            if [float(percent) for percent in plan_phases] == phases:
                return name
        return None

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("template_name"):
            if not self.rollout_phases.is_valid():
                self.add_error(
                    "template_name", NimbusUIConstants.ERROR_ROLLOUT_PLAN_FIX_ERRORS
                )
            elif duplicate_name := self.duplicate_plan_name():
                self.add_error(
                    "template_name",
                    NimbusUIConstants.ERROR_ROLLOUT_PLAN_PHASES_DUPLICATE.format(
                        name=duplicate_name
                    ),
                )
        return cleaned_data

    def save(self):
        NimbusRolloutPlanTemplate.objects.create(
            name=self.cleaned_data["template_name"],
            phases=self.submitted_phases(),
        )
        return self.instance


class ToggleArchiveForm(NimbusChangeLogFormMixin, forms.ModelForm):
    class Meta:
        model = NimbusExperiment
        fields = []

    @transaction.atomic
    def save(self):
        self.instance.is_archived = not self.instance.is_archived
        super().save()
        return self.instance

    def get_changelog_message(self):
        return (
            f"{self.request.user} set the Is Archived Flag to {self.instance.is_archived}"
        )


class SubscribeForm(NimbusChangeLogFormMixin, forms.ModelForm):
    class Meta:
        model = NimbusExperiment
        fields = []

    @transaction.atomic
    def save(self, commit=True):
        experiment = super().save(commit=commit)
        experiment.subscribers.add(self.request.user)
        return experiment

    def get_changelog_message(self):
        return f"{self.request.user} added subscriber"


class UnsubscribeForm(NimbusChangeLogFormMixin, forms.ModelForm):
    class Meta:
        model = NimbusExperiment
        fields = []

    @transaction.atomic
    def save(self, commit=True):
        experiment = super().save(commit=commit)
        experiment.subscribers.remove(self.request.user)
        return experiment

    def get_changelog_message(self):
        return f"{self.request.user} removed subscriber"


class ToggleReviewSlackNotificationsForm(NimbusChangeLogFormMixin, forms.ModelForm):
    class Meta:
        model = NimbusExperiment
        fields = ["enable_review_slack_notifications"]
        widgets = {
            "enable_review_slack_notifications": forms.CheckboxInput(
                attrs={"class": "form-check-input m-0"}
            ),
        }

    def get_changelog_message(self):
        status = (
            "enabled"
            if self.cleaned_data.get("enable_review_slack_notifications")
            else "disabled"
        )
        return f"{self.request.user} {status} review Slack notifications"


# Experiment launch review transitions


class DraftToReviewForm(SlackNotificationMixin, UpdateStatusForm):
    required_status = NimbusExperiment.Status.DRAFT
    required_status_next = None
    required_publish_status = NimbusExperiment.PublishStatus.IDLE
    required_is_paused = False

    status = NimbusExperiment.Status.DRAFT
    status_next = NimbusExperiment.Status.LIVE
    publish_status = NimbusExperiment.PublishStatus.REVIEW

    slack_action = SlackConstants.SLACK_ACTION_LAUNCH_REQUEST

    def get_changelog_message(self):
        return f"{self.request.user} requested launch without Preview"


class PreviewToReviewForm(SlackNotificationMixin, UpdateStatusForm):
    required_status = NimbusExperiment.Status.PREVIEW
    required_status_next = None
    required_publish_status = NimbusExperiment.PublishStatus.IDLE
    required_is_paused = False

    status = NimbusExperiment.Status.DRAFT
    status_next = NimbusExperiment.Status.LIVE
    publish_status = NimbusExperiment.PublishStatus.REVIEW

    slack_action = SlackConstants.SLACK_ACTION_LAUNCH_REQUEST

    def get_changelog_message(self):
        return f"{self.request.user} requested launch from Preview"


class ReviewToDraftForm(CancelRequestMixin, UpdateStatusForm):
    required_status = NimbusExperiment.Status.DRAFT
    required_status_next = NimbusExperiment.Status.LIVE
    required_publish_status = NimbusExperiment.PublishStatus.REVIEW
    required_is_paused = False

    status = NimbusExperiment.Status.DRAFT
    status_next = None
    publish_status = NimbusExperiment.PublishStatus.IDLE
    cancel_request_alert_type = NimbusConstants.AlertType.LAUNCH_REQUEST

    changelog_message = forms.CharField(
        required=False, label="Changelog Message", max_length=1000
    )

    cancel_message = forms.CharField(
        required=False, label="Cancel Message", max_length=1000
    )

    def get_changelog_message(self):
        if self.cleaned_data.get("changelog_message"):
            return (
                f"{self.request.user} rejected the review with reason: "
                f"{self.cleaned_data['changelog_message']}"
            )
        return f"{self.request.user} {self.cleaned_data['cancel_message']}"


class ReviewToApproveForm(UpdateStatusForm):
    required_status = NimbusExperiment.Status.DRAFT
    required_status_next = NimbusExperiment.Status.LIVE
    required_publish_status = NimbusExperiment.PublishStatus.REVIEW
    required_is_paused = False

    status = NimbusExperiment.Status.DRAFT
    status_next = NimbusExperiment.Status.LIVE
    publish_status = NimbusExperiment.PublishStatus.APPROVED

    def get_changelog_message(self):
        return f"{self.request.user} approved the review."

    @transaction.atomic
    def save(self, commit=True):
        experiment = super().save(commit=commit)
        experiment.allocate_bucket_range()
        nimbus_check_kinto_push_queue_by_collection.apply_async(
            countdown=5, args=[experiment.kinto_collection]
        )
        remove_emoji_from_message_async.delay(
            experiment.id,
            NimbusConstants.AlertType.LAUNCH_REQUEST,
            SlackConstants.EmojiReaction.PENDING,
        )
        add_emoji_to_message_async.delay(
            experiment.id,
            NimbusConstants.AlertType.LAUNCH_REQUEST,
            SlackConstants.EmojiReaction.APPROVE,
        )

        return experiment


# Experiment end enrollment and end experiment transitions


class LiveToEndEnrollmentForm(SlackNotificationMixin, UpdateStatusForm):
    required_status = NimbusExperiment.Status.LIVE
    required_status_next = None
    required_publish_status = NimbusExperiment.PublishStatus.IDLE
    required_is_paused = False

    status = NimbusExperiment.Status.LIVE
    status_next = NimbusExperiment.Status.LIVE
    publish_status = NimbusExperiment.PublishStatus.REVIEW
    is_paused = True

    slack_action = SlackConstants.SLACK_ACTION_END_ENROLLMENT_REQUEST

    def clean(self):
        cleaned_data = super().clean()

        if self.instance and self.instance.is_rollout_dirty:
            raise forms.ValidationError(NimbusExperiment.ERROR_CANNOT_PAUSE_UNPUBLISHED)

        if self.instance.is_rollout and not self.instance.is_firefox_labs_opt_in:
            raise forms.ValidationError(NimbusExperiment.ERROR_CANNOT_PAUSE_ROLLOUT)

        return cleaned_data

    def get_changelog_message(self):
        return f"{self.request.user} requested review to end enrollment"


class ApproveEndEnrollmentForm(UpdateStatusForm):
    required_status = NimbusExperiment.Status.LIVE
    required_status_next = NimbusExperiment.Status.LIVE
    required_publish_status = NimbusExperiment.PublishStatus.REVIEW
    required_is_paused = True

    status = NimbusExperiment.Status.LIVE
    status_next = NimbusExperiment.Status.LIVE
    publish_status = NimbusExperiment.PublishStatus.APPROVED

    def get_changelog_message(self):
        return f"{self.request.user} approved the end enrollment request"

    @transaction.atomic
    def save(self, commit=True):
        experiment = super().save(commit=commit)
        nimbus_check_kinto_push_queue_by_collection.apply_async(
            countdown=5, args=[experiment.kinto_collection]
        )
        remove_emoji_from_message_async.delay(
            experiment.id,
            NimbusConstants.AlertType.END_ENROLLMENT_REQUEST,
            SlackConstants.EmojiReaction.PENDING,
        )
        add_emoji_to_message_async.delay(
            experiment.id,
            NimbusConstants.AlertType.END_ENROLLMENT_REQUEST,
            SlackConstants.EmojiReaction.APPROVE,
        )
        return experiment


class LiveToCompleteForm(SlackNotificationMixin, UpdateStatusForm):
    required_status = NimbusExperiment.Status.LIVE
    required_status_next = None
    required_publish_status = NimbusExperiment.PublishStatus.IDLE
    required_is_paused = None

    status = NimbusExperiment.Status.LIVE
    status_next = NimbusExperiment.Status.COMPLETE
    publish_status = NimbusExperiment.PublishStatus.REVIEW

    slack_action = SlackConstants.SLACK_ACTION_END_EXPERIMENT_REQUEST

    def get_changelog_message(self):
        return f"{self.request.user} requested review to end experiment"


class ApproveEndExperimentForm(UpdateStatusForm):
    required_status = NimbusExperiment.Status.LIVE
    required_status_next = NimbusExperiment.Status.COMPLETE
    required_publish_status = NimbusExperiment.PublishStatus.REVIEW
    required_is_paused = None

    status = NimbusExperiment.Status.LIVE
    status_next = NimbusExperiment.Status.COMPLETE
    publish_status = NimbusExperiment.PublishStatus.APPROVED

    def get_changelog_message(self):
        return f"{self.request.user} approved the end experiment request"

    @transaction.atomic
    def save(self, commit=True):
        experiment = super().save(commit=commit)
        nimbus_check_kinto_push_queue_by_collection.apply_async(
            countdown=5, args=[experiment.kinto_collection]
        )
        remove_emoji_from_message_async.delay(
            experiment.id,
            NimbusConstants.AlertType.END_EXPERIMENT_REQUEST,
            SlackConstants.EmojiReaction.PENDING,
        )
        add_emoji_to_message_async.delay(
            experiment.id,
            NimbusConstants.AlertType.END_EXPERIMENT_REQUEST,
            SlackConstants.EmojiReaction.APPROVE,
        )
        return experiment


class CancelEndEnrollmentForm(CancelRequestMixin, UpdateStatusForm):
    required_status = NimbusExperiment.Status.LIVE
    required_status_next = NimbusExperiment.Status.LIVE
    required_publish_status = NimbusExperiment.PublishStatus.REVIEW
    required_is_paused = True

    status = NimbusExperiment.Status.LIVE
    status_next = None
    publish_status = NimbusExperiment.PublishStatus.IDLE
    is_paused = False
    cancel_request_alert_type = NimbusConstants.AlertType.END_ENROLLMENT_REQUEST

    changelog_message = forms.CharField(
        required=False, label="Changelog Message", max_length=1000
    )

    cancel_message = forms.CharField(
        required=False, label="Cancel Message", max_length=1000
    )

    def get_changelog_message(self):
        if self.cleaned_data.get("changelog_message"):
            return (
                f"{self.request.user} rejected the review with reason: "
                f"{self.cleaned_data['changelog_message']}"
            )
        return f"{self.request.user} {self.cleaned_data['cancel_message']}"


class CancelEndExperimentForm(CancelRequestMixin, UpdateStatusForm):
    required_status = NimbusExperiment.Status.LIVE
    required_status_next = NimbusExperiment.Status.COMPLETE
    required_publish_status = NimbusExperiment.PublishStatus.REVIEW
    required_is_paused = None

    status = NimbusExperiment.Status.LIVE
    status_next = None
    publish_status = NimbusExperiment.PublishStatus.IDLE
    cancel_request_alert_type = NimbusConstants.AlertType.END_EXPERIMENT_REQUEST

    changelog_message = forms.CharField(
        required=False, label="Changelog Message", max_length=1000
    )

    cancel_message = forms.CharField(
        required=False, label="Cancel Message", max_length=1000
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.is_paused = self.instance.is_paused if self.instance else False

    def get_changelog_message(self):
        if self.cleaned_data.get("changelog_message"):
            return (
                f"{self.request.user} rejected the review with reason: "
                f"{self.cleaned_data['changelog_message']}"
            )
        return f"{self.request.user} {self.cleaned_data['cancel_message']}"
