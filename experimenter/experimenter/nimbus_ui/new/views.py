import json

from django import forms
from django.http import HttpResponse, HttpResponseRedirect
from django.urls import reverse
from django.views.generic import CreateView, DetailView
from django.views.generic.edit import UpdateView

from experimenter.base.models import SiteFlag, SiteFlagNameChoices
from experimenter.experiments.api.v5.serializers import (
    NimbusReviewSerializer,
    NimbusRolloutReviewSerializer,
)
from experimenter.experiments.constants import (
    EXTERNAL_URLS,
    RISK_QUESTIONS,
    NimbusConstants,
)
from experimenter.experiments.models import NimbusExperiment, Tag
from experimenter.metrics import NimbusMetrics
from experimenter.nimbus_ui.constants import NimbusUIConstants
from experimenter.nimbus_ui.filtersets import (
    TagSearchFilterSet,
    UserSearchFilterSet,
)
from experimenter.nimbus_ui.new.forms import (
    AdvancePhaseReviewApproveRolloutForm,
    AdvancePhaseReviewRejectRolloutForm,
    AdvancePhaseReviewRolloutForm,
    AnalysisCardForm,
    ApproveEndEnrollmentForm,
    ApproveEndExperimentForm,
    AudienceCardForm,
    CancelEndEnrollmentForm,
    CancelEndExperimentForm,
    CollaboratorsForm,
    DisabledToLiveDuplicatePhaseReviewRolloutForm,
    DisabledToLiveReviewApproveRolloutForm,
    DisabledToLiveReviewRejectRolloutForm,
    DisabledToLiveReviewRolloutForm,
    DocumentationLinkCreateForm,
    DocumentationLinkDeleteForm,
    DraftReviewApproveRolloutForm,
    DraftReviewRejectForm,
    DraftReviewRolloutForm,
    DraftToPreviewForm,
    DraftToPreviewRolloutForm,
    DraftToReviewForm,
    ExperimentBranchCreateForm,
    ExperimentBranchDeleteForm,
    ExperimentBranchesForm,
    ExperimentBranchScreenshotCreateForm,
    ExperimentBranchScreenshotDeleteForm,
    ExperimentPlanCardForm,
    LiveToCompleteForm,
    LiveToDisabledReviewApproveRolloutForm,
    LiveToDisabledReviewRejectRolloutForm,
    LiveToDisabledReviewRolloutForm,
    LiveToEndEnrollmentForm,
    NimbusDeliveryCreateForm,
    NimbusDeliverySidebarCloneForm,
    NimbusExperimentPromoteToRolloutForm,
    NimbusFirefoxLabsCreateForm,
    NimbusRolloutCreateForm,
    NimbusRolloutPromoteToExperimentForm,
    OverviewCardForm,
    PreviewReviewRolloutForm,
    PreviewToDraftForm,
    PreviewToDraftRolloutForm,
    PreviewToReviewForm,
    QAStatusCardForm,
    ReviewToApproveForm,
    ReviewToDraftForm,
    RisksCardForm,
    RolloutFeaturesForm,
    RolloutPhaseCreateForm,
    RolloutPhaseDeleteForm,
    RolloutPlanApplyForm,
    RolloutPlanCreateForm,
    RolloutScheduleForm,
    RolloutScreenshotCreateForm,
    RolloutScreenshotDeleteForm,
    SignoffCardForm,
    SubscribeForm,
    TagAssignForm,
    ToggleArchiveForm,
    ToggleReviewSlackNotificationsForm,
    UnsubscribeForm,
)


def trigger_toast(response, toast_id, **events):
    response.headers["HX-Trigger"] = json.dumps({"showToast": {"id": toast_id}, **events})
    return response


class OldRolloutUIRedirectMixin:
    def get_old_rollout_ui_redirect_url(self):
        experiment = self.get_object()
        if not experiment.uses_new_ui:
            return experiment.get_detail_url()
        return None

    def htmx_redirect(self, redirect_url):
        if self.request.headers.get("HX-Request"):
            response = HttpResponse()
            response.headers["HX-Redirect"] = redirect_url
            return response
        return HttpResponseRedirect(redirect_url)

    def get_success_redirect_url(self):
        return self.object.get_detail_url()

    def get(self, request, *args, **kwargs):
        if redirect_url := self.get_old_rollout_ui_redirect_url():
            return self.htmx_redirect(redirect_url)
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if redirect_url := self.get_old_rollout_ui_redirect_url():
            return self.htmx_redirect(redirect_url)

        response = super().post(request, *args, **kwargs)
        if response.status_code == 302:
            return self.htmx_redirect(self.get_success_redirect_url())
        return response


class CloneExperimentFormMixin:
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["clone_form"] = NimbusDeliverySidebarCloneForm(instance=self.object)
        return context


class PromoteToExperimentFormMixin:
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["promote_to_experiment_form"] = NimbusRolloutPromoteToExperimentForm(
            instance=self.object
        )
        return context


class PromoteToRolloutFormMixin:
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["promote_to_rollout_form"] = NimbusExperimentPromoteToRolloutForm(
            instance=self.object
        )
        return context


class RequestFormMixin:
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs


class PrefetchExperimentQuerysetMixin:
    def get_queryset(self):
        if self.request.method in ("GET", "HEAD"):
            return NimbusExperiment.objects.with_related()
        return super().get_queryset()


class RenderResponseMixin:
    def form_valid(self, form):
        super().form_valid(form)
        return self.render_to_response(self.get_context_data(form=form))


class NimbusDeliveryViewMixin:
    model = NimbusExperiment
    context_object_name = "experiment"
    delivery_type = None

    def get_delivery_type(self):
        experiment = getattr(self, "object", None)
        if experiment is None or not experiment.slug:
            return self.delivery_type
        if experiment.is_rollout:
            return NimbusUIConstants.DELIVERY_ROLLOUT
        return NimbusUIConstants.DELIVERY_EXPERIMENT

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        experiment = getattr(self, "object", None)
        context["delivery_type"] = self.get_delivery_type()

        context["sidebar_links"] = (
            experiment.sidebar_links(self.request.path)
            if experiment and experiment.slug
            else []
        )
        context["all_tags"] = Tag.objects.all().order_by("name")
        context["create_form"] = NimbusDeliveryCreateForm()
        context["create_rollout_form"] = NimbusRolloutCreateForm()
        context["create_labs_form"] = NimbusFirefoxLabsCreateForm()

        if experiment and experiment.slug:
            context["slack_notifications_form"] = ToggleReviewSlackNotificationsForm(
                instance=experiment
            )

        return context


class NimbusDeliveryCreateView(NimbusDeliveryViewMixin, RequestFormMixin, CreateView):
    delivery_type = NimbusUIConstants.DELIVERY_ROLLOUT
    form_class = NimbusDeliveryCreateForm
    template_name = "nimbus_experiments/create.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["data"] = kwargs["data"].copy()
        kwargs["data"]["owner"] = self.request.user
        return kwargs

    def get_redirect_url(self):
        return reverse("nimbus-ui-detail", kwargs={"slug": self.object.slug})

    def post(self, *args, **kwargs):
        response = super().post(*args, **kwargs)

        if response.status_code == 302:
            response = HttpResponse()
            response.headers["HX-Redirect"] = self.get_redirect_url()
        return response


class NimbusRolloutsCreateView(NimbusDeliveryCreateView):
    form_class = NimbusRolloutCreateForm
    template_name = "nimbus_experiments/create.html"

    def get_redirect_url(self):
        return self.object.get_detail_url()


class NimbusFirefoxLabsCreateView(NimbusDeliveryCreateView):
    form_class = NimbusFirefoxLabsCreateForm
    template_name = "nimbus_experiments/create.html"


def build_experiment_context(experiment):
    outcome_doc_base_url = "https://mozilla.github.io/metric-hub/outcomes/"
    outcome_links = [
        (
            outcome,
            f"{outcome_doc_base_url}{experiment.application.replace('-', '_')}/{outcome}",
        )
        for outcome in experiment.outcomes
    ]

    segment_doc_base_url = "https://mozilla.github.io/metric-hub/segments/"
    segment_links = [
        (
            segment,
            (
                f"{segment_doc_base_url}"
                f"{experiment.application.replace('-', '_')}/"
                f"#{segment}"
            ),
        )
        for segment in experiment.segments
    ]

    highwind_analysis = SiteFlag.objects.value(SiteFlagNameChoices.HIGHWIND_ANALYSIS)
    metric_names = []
    if highwind_analysis:
        catalog = NimbusMetrics.by_application(experiment.application)
        friendly_names = {metric.slug: metric.friendly_name for metric in catalog.metrics}
        metric_names = sorted(
            friendly_names.get(slug, slug)
            for slug in experiment.metrics
            if slug not in catalog.guardrails
        )

    context = {
        "highwind_analysis": highwind_analysis,
        "metric_names": metric_names,
        "RISK_QUESTIONS": RISK_QUESTIONS,
        "EXTERNAL_URLS": EXTERNAL_URLS,
        "outcome_links": outcome_links,
        "segment_links": segment_links,
        "uses_secure_collection": experiment.uses_secure_collection,
    }
    return context


def get_rollout_phase_population_estimates(experiment):
    eligible_count = experiment.sizing_eligible_count
    if eligible_count is None:
        return []

    return [
        {
            "phase": phase,
            "estimated_count": int(eligible_count * phase.population_percent / 100),
        }
        for phase in experiment.annotated_rollout_phases()
    ]


class NimbusExperimentDetailView(
    NimbusDeliveryViewMixin,
    CloneExperimentFormMixin,
    UpdateView,
):
    template_name = "nimbus_experiments/detail.html"
    fields = []

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        experiment_context = build_experiment_context(self.object)
        context.update(experiment_context)

        return context


class RenderParentDBResponseMixin:
    def form_valid(self, form):
        super().form_valid(form)
        form = super().form_class(instance=self.object)
        return self.render_to_response(self.get_context_data(form=form))


class UpdateRedirectViewMixin:
    def can_edit(self):
        raise NotImplementedError

    def is_edit_locked(self):
        return self.object.is_archived or not self.can_edit()

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.is_edit_locked():
            return HttpResponseRedirect(self.object.get_detail_url())
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.is_edit_locked():
            response = HttpResponse()
            base_url = self.object.get_detail_url()
            response.headers["HX-Redirect"] = f"{base_url}?save_failed=true"
            return response
        return super().post(request, *args, **kwargs)


class SetupProgressMixin:
    sidebar_refresh_template = None
    review_serializer_class = NimbusReviewSerializer
    card_fields = None
    raw_error_fields = ("documentation_links",)

    def drop_documentation_link_title_errors(self, field_errors):
        # The title select has no blank option so a just-added link always errors
        # until the next save picks up its default
        errors = field_errors.get("documentation_links")
        if not isinstance(errors, dict):
            return field_errors

        remaining = {}
        for index, link in errors.items():
            if isinstance(link, dict):
                link = {key: value for key, value in link.items() if key != "title"}
            if link:
                remaining[index] = link

        if remaining:
            field_errors["documentation_links"] = remaining
        else:
            field_errors.pop("documentation_links")
        return field_errors

    def clean_field_errors(self, review_errors):
        return self.drop_documentation_link_title_errors(review_errors)

    def get_context_data(self, **kwargs):
        return self.add_setup_context(super().get_context_data(**kwargs))

    def add_setup_context(self, context):
        context["sidebar_refresh_template"] = self.sidebar_refresh_template
        review_errors = self.object.get_invalid_fields_errors(
            serializer_class=self.review_serializer_class
        )
        has_review_errors = bool(review_errors)
        field_errors = self.clean_field_errors(review_errors)
        cards = self.card_fields
        flatten_messages = self.review_serializer_class.flatten_messages

        routing = {
            key: (card_id, card["section"], label)
            for card_id, card in cards.items()
            if card.get("tracked", True)
            for label, keys in card["rows"]
            for key in keys
        }
        tracked = set(routing)
        broken = set(field_errors) & tracked

        groups = {}
        for field, messages in field_errors.items():
            card_id, section, label = routing.get(
                field, (None, "Other", field.replace("_", " ").title())
            )
            group = groups.setdefault(
                card_id, {"card_id": card_id, "section": section, "fields": {}}
            )
            group["fields"].setdefault(label, []).extend(flatten_messages(messages))
        for group in groups.values():
            group["fields"] = [
                {"label": label, "messages": messages}
                for label, messages in group["fields"].items()
            ]
        issues = [groups[card_id] for card_id in cards if card_id in groups]
        if None in groups:
            issues.append(groups[None])

        context["validation_errors"] = {
            field: (
                messages if field in self.raw_error_fields else flatten_messages(messages)
            )
            for field, messages in field_errors.items()
        }
        context["setup_issues"] = issues
        context["setup_issues_count"] = sum(
            len(field["messages"]) for group in issues for field in group["fields"]
        )
        context["setup_issue_card_ids"] = [
            issue["card_id"] for issue in issues if issue["card_id"]
        ]
        context["setup_completion_percent"] = round(
            100 * (len(tracked) - len(broken)) / len(tracked)
        )
        context["card_summaries"] = {
            card_id: [
                {"label": label, "has_error": any(key in field_errors for key in keys)}
                for label, keys in card["rows"]
            ]
            for card_id, card in cards.items()
        }
        context.update(self.readonly_card_errors(field_errors))
        return self.add_delivery_setup_context(context, field_errors, has_review_errors)

    def add_delivery_setup_context(self, context, field_errors, has_review_errors):
        return context

    def split_row_errors(self, errors, rows):
        rows = list(rows)
        items = errors.items() if isinstance(errors, dict) else [(None, errors or [])]

        errors_by_id = {}
        unplaced = []
        for index, row_errors in items:
            messages = self.review_serializer_class.flatten_messages(row_errors)
            if isinstance(index, int) and 0 <= index < len(rows):
                errors_by_id[rows[index].id] = messages
            else:
                unplaced.extend(messages)
        return errors_by_id, unplaced

    def readonly_card_errors(self, field_errors):
        link_errors_by_id, unplaced_link_errors = self.split_row_errors(
            field_errors.get("documentation_links"),
            self.object.documentation_links.all(),
        )
        return {
            "documentation_link_errors": unplaced_link_errors,
            "documentation_link_errors_by_id": link_errors_by_id,
        }


class ExperimentSetupProgressMixin(SetupProgressMixin):
    sidebar_refresh_template = "new/experiments/sidebar/setup_refresh.html"
    card_fields = NimbusUIConstants.EXPERIMENT_CARD_FIELDS
    raw_error_fields = (
        "documentation_links",
        "reference_branch",
        "treatment_branches",
    )


class RolloutSetupProgressMixin(SetupProgressMixin):
    sidebar_refresh_template = "new/rollouts/sidebar/setup_refresh.html"
    review_serializer_class = NimbusRolloutReviewSerializer
    card_fields = NimbusUIConstants.ROLLOUT_CARD_FIELDS
    raw_error_fields = (
        "reference_branch",
        "reference_branch_screenshots",
        "documentation_links",
    )

    def split_branch_screenshot_errors(self, field_errors):
        branch_errors = field_errors.get("reference_branch")
        if not isinstance(branch_errors, dict) or "screenshots" not in branch_errors:
            return field_errors

        branch_errors = dict(branch_errors)
        screenshots = branch_errors.pop("screenshots")
        if isinstance(screenshots, dict):
            has_screenshot_errors = any(screenshots.values())
        else:
            has_screenshot_errors = any(screenshots)
        if has_screenshot_errors:
            field_errors["reference_branch_screenshots"] = screenshots
        if branch_errors:
            field_errors["reference_branch"] = branch_errors
        else:
            field_errors.pop("reference_branch")
        return field_errors

    def clean_field_errors(self, review_errors):
        return self.split_branch_screenshot_errors(
            super().clean_field_errors(review_errors)
        )

    def add_delivery_setup_context(self, context, field_errors, has_review_errors):
        context["has_rollout_review_errors"] = (
            self.object.is_rollout and has_review_errors
        )
        phase_errors_by_id, unplaced_phase_errors = self.split_row_errors(
            field_errors.get("rollout_phases"), self.object.rollout_phases.all()
        )
        context["rollout_phase_errors"] = phase_errors_by_id
        if unplaced_phase_errors:
            context["validation_errors"]["rollout_phases"] = unplaced_phase_errors
        else:
            context["validation_errors"].pop("rollout_phases", None)
        return context

    def readonly_card_errors(self, field_errors):
        flatten_messages = self.review_serializer_class.flatten_messages
        return {
            **super().readonly_card_errors(field_errors),
            "feature_value_errors": flatten_messages(
                field_errors.get("reference_branch") or []
            ),
            "screenshot_errors": flatten_messages(
                field_errors.get("reference_branch_screenshots") or []
            ),
        }


class NimbusRolloutDetailView(
    OldRolloutUIRedirectMixin,
    PrefetchExperimentQuerysetMixin,
    RolloutSetupProgressMixin,
    NimbusDeliveryViewMixin,
    PromoteToExperimentFormMixin,
    CloneExperimentFormMixin,
    DetailView,
):
    template_name = "new/rollouts/rollout_detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(build_experiment_context(self.object))
        context["rollout_phase_population_estimates"] = (
            get_rollout_phase_population_estimates(self.object)
        )
        return context

    def get_queryset(self):
        return (
            super().get_queryset().filter(is_rollout=True, is_firefox_labs_opt_in=False)
        )


class NimbusNewExperimentDetailView(
    OldRolloutUIRedirectMixin,
    PrefetchExperimentQuerysetMixin,
    ExperimentSetupProgressMixin,
    NimbusDeliveryViewMixin,
    PromoteToRolloutFormMixin,
    CloneExperimentFormMixin,
    DetailView,
):
    template_name = "new/experiments/experiment_detail.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(build_experiment_context(self.object))
        return context

    def get_queryset(self):
        return (
            super().get_queryset().filter(is_rollout=False, is_firefox_labs_opt_in=False)
        )


class CardMixin:
    form_class: type[forms.ModelForm]
    template_name = None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if not isinstance(kwargs.get("form"), self.form_class):
            context["form"] = self.form_class(instance=self.object)
        context["cancel_url"] = self.object.get_new_ui_detail_url()
        return context


class CardUpdateMixin:
    display_template = None
    experiment_display_template = None
    experiment_template_name = None
    save_toast_id = NimbusUIConstants.TOAST_SAVED

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["hx_swap_oob"] = self.request.method not in ("GET", "HEAD")
        return context

    def get_display_template(self):
        if not self.object.is_rollout and self.experiment_display_template:
            return self.experiment_display_template
        return self.display_template

    def get_template_names(self):
        if not self.object.is_rollout and self.experiment_template_name:
            return [self.experiment_template_name]
        return super().get_template_names()

    def can_edit(self):
        return self.object.can_edit_overview()

    def form_valid(self, form):
        self.object = form.save()
        return self.render_valid_response()

    def render_valid_response(self):
        context = self.get_context_data()
        return trigger_toast(
            self.response_class(
                request=self.request,
                template=self.get_display_template(),
                context=context,
            ),
            self.save_toast_id,
            rolloutSaved=True,
        )


class DeliverySetupProgressMixin(RolloutSetupProgressMixin, ExperimentSetupProgressMixin):
    def get_setup_progress_mixin(self):
        if self.object.is_rollout:
            return RolloutSetupProgressMixin
        return ExperimentSetupProgressMixin

    def add_setup_context(self, context):
        mixin = self.get_setup_progress_mixin()
        self.sidebar_refresh_template = mixin.sidebar_refresh_template
        self.review_serializer_class = mixin.review_serializer_class
        self.card_fields = mixin.card_fields
        self.raw_error_fields = mixin.raw_error_fields
        return super().add_setup_context(context)

    def clean_field_errors(self, review_errors):
        return self.get_setup_progress_mixin().clean_field_errors(self, review_errors)

    def add_delivery_setup_context(self, context, field_errors, has_review_errors):
        return self.get_setup_progress_mixin().add_delivery_setup_context(
            self, context, field_errors, has_review_errors
        )

    def readonly_card_errors(self, field_errors):
        return self.get_setup_progress_mixin().readonly_card_errors(self, field_errors)


class NewCardUpdateView(
    CardUpdateMixin,
    OldRolloutUIRedirectMixin,
    PrefetchExperimentQuerysetMixin,
    DeliverySetupProgressMixin,
    NimbusDeliveryViewMixin,
    RequestFormMixin,
    UpdateRedirectViewMixin,
    UpdateView,
):
    pass


class NewOverviewUpdateView(CardMixin, NewCardUpdateView):
    form_class = OverviewCardForm
    display_template = "new/common/cards/overview/card.html"
    template_name = "new/common/cards/overview/edit_form.html"
    experiment_display_template = "new/experiments/overview/card.html"
    experiment_template_name = "new/experiments/overview/edit_form.html"


class NewRisksUpdateView(CardMixin, NewCardUpdateView):
    form_class = RisksCardForm
    display_template = "new/common/cards/risks/card.html"
    template_name = "new/common/cards/risks/edit_form.html"


class NewAnalysisUpdateView(CardMixin, NewCardUpdateView):
    form_class = AnalysisCardForm
    display_template = "new/experiments/analysis/card.html"
    template_name = "new/experiments/analysis/edit_form.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(build_experiment_context(self.object))
        return context


class NewExperimentPlanUpdateView(CardMixin, NewCardUpdateView):
    form_class = ExperimentPlanCardForm
    display_template = "new/experiments/plan/card.html"
    template_name = "new/experiments/plan/edit_form.html"


class NewAudienceUpdateView(CardMixin, NewCardUpdateView):
    form_class = AudienceCardForm
    display_template = "new/rollouts/audience/card.html"
    experiment_display_template = "new/experiments/audience/card.html"
    template_name = "new/common/cards/audience/edit_form.html"

    def render_valid_response(self):
        self.object.refresh_from_db()

        if "save" in self.request.POST:
            return super().render_valid_response()

        return self.render_to_response(self.get_context_data())


class NewRolloutFeaturesUpdateView(CardMixin, NewCardUpdateView):
    form_class = RolloutFeaturesForm
    display_template = "new/rollouts/rollout_features/card.html"
    template_name = "new/rollouts/rollout_features/edit_form.html"
    save_without_explicit_submit = False

    def form_valid(self, form):
        # If the request came from the explicit Save button, return the read-only card
        # view so the UI swaps back to the card. When the form is posted for intermediate
        # updates (e.g. feature_configs changed via hx-post on change), return the
        # editable form so the user can continue editing.

        if "save" in self.request.POST or self.save_without_explicit_submit:
            return super().form_valid(form)

        return self.render_to_response(self.get_context_data(form=form))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = context.get("form")
        if form is None or not form.is_bound or "feature_configs" not in form.fields:
            return context

        validation_errors = context["validation_errors"]
        feature_errors = [
            error
            for error in validation_errors.get("feature_configs", [])
            if error != NimbusConstants.ERROR_REQUIRED_FEATURE_CONFIG
        ]
        if not form["feature_configs"].value():
            feature_errors.insert(0, NimbusConstants.ERROR_REQUIRED_FEATURE_CONFIG)

        if feature_errors:
            validation_errors["feature_configs"] = feature_errors
        else:
            validation_errors.pop("feature_configs", None)
        return context


class NewRolloutScreenshotCreateView(
    RenderParentDBResponseMixin, NewRolloutFeaturesUpdateView
):
    form_class = RolloutScreenshotCreateForm
    save_without_explicit_submit = True


class NewRolloutScreenshotUploadView(
    RenderParentDBResponseMixin, NewRolloutFeaturesUpdateView
):
    form_class = RolloutFeaturesForm
    save_without_explicit_submit = True


class NewRolloutScreenshotDeleteView(
    RenderParentDBResponseMixin, NewRolloutFeaturesUpdateView
):
    form_class = RolloutScreenshotDeleteForm
    save_without_explicit_submit = True


class NewBranchesUpdateView(PromoteToRolloutFormMixin, CardMixin, NewCardUpdateView):
    form_class = ExperimentBranchesForm
    display_template = "new/experiments/branches/card.html"
    template_name = "new/experiments/branches/edit_form.html"

    def form_valid(self, form):
        if "save" in self.request.POST:
            return super().form_valid(form)

        return self.render_to_response(self.get_context_data(form=form))


class NewBranchCreateView(NewBranchesUpdateView):
    form_class = ExperimentBranchCreateForm


class NewBranchDeleteView(NewBranchesUpdateView):
    form_class = ExperimentBranchDeleteForm


class NewBranchScreenshotCreateView(NewBranchesUpdateView):
    form_class = ExperimentBranchScreenshotCreateForm


class NewBranchScreenshotDeleteView(NewBranchesUpdateView):
    form_class = ExperimentBranchScreenshotDeleteForm


class NewQAUpdateView(CardMixin, NewCardUpdateView):
    form_class = QAStatusCardForm
    display_template = "new/common/cards/qa/card.html"
    template_name = "new/common/cards/qa/edit_form.html"

    def can_edit(self):
        return True


class NewSignoffUpdateView(CardMixin, NewCardUpdateView):
    form_class = SignoffCardForm
    display_template = "new/common/cards/signoff/card.html"
    template_name = "new/common/cards/signoff/edit_form.html"

    def can_edit(self):
        return True


class CardMutationMixin:
    def post(self, request, *args, **kwargs):
        if redirect_url := self.get_old_rollout_ui_redirect_url():
            return self.htmx_redirect(redirect_url)

        self.object = self.get_object()
        if self.is_edit_locked():
            response = HttpResponse()
            base_url = self.object.get_detail_url()
            response.headers["HX-Redirect"] = f"{base_url}?save_failed=true"
            return response

        form = self.get_form()
        if form.is_valid():
            form.save()
        else:
            self.mutate(form)

        form = super().form_class(instance=self.object)
        return self.render_to_response(self.get_context_data(form=form))

    def mutate(self, form):
        raise NotImplementedError


class NewDocumentationLinkCreateView(RenderParentDBResponseMixin, NewOverviewUpdateView):
    form_class = DocumentationLinkCreateForm


class NewDocumentationLinkDeleteView(CardMutationMixin, NewOverviewUpdateView):
    form_class = DocumentationLinkDeleteForm

    def mutate(self, form):
        link_id = self.request.POST.get("link_id")
        self.object.documentation_links.filter(id=link_id).delete()


class NewM2MSearchView(OldRolloutUIRedirectMixin, NimbusDeliveryViewMixin, DetailView):
    """Base for search-as-you-type views that find items not yet assigned to an
    experiment M2M relation.

    Subclasses must define:
      m2m_attr        - experiment attribute to read already-assigned IDs from
      context_key     - template variable name for the results list
      filterset_class - FilterSet used to filter the queryset
      ordering        - field name to order results by
      require_query   - if True, return empty queryset when no query is provided
    """

    m2m_attr = None
    context_key = None
    filterset_class: type
    ordering = None
    require_query = False

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        q = self.request.GET.get("q", "").strip()
        excluded_ids = getattr(self.object, self.m2m_attr).values_list("id", flat=True)
        if self.require_query and not q:
            context[self.context_key] = self.filterset_class.Meta.model.objects.none()
            return context
        base_qs = self.filterset_class.Meta.model.objects.exclude(id__in=excluded_ids)
        fs = self.filterset_class(self.request.GET, queryset=base_qs)
        qs = fs.qs.order_by(self.ordering) if self.ordering else fs.qs
        context[self.context_key] = qs[:15]
        return context


class NewTagSearchView(NewM2MSearchView):
    template_name = "new/common/cards/overview/tag_search_results.html"
    m2m_attr = "tags"
    context_key = "tags"
    filterset_class = TagSearchFilterSet
    ordering = "name"


class NewM2MDeltaMixin:
    """Handles per-item add/remove for an M2M field, injecting the full new set
    into the form so the existing batch form classes work unchanged."""

    item_id_key = None  # POST key for the item being toggled
    m2m_attr = None  # attribute on experiment (e.g. "tags", "subscribers")
    form_field = None  # form field name (e.g. "tags", "collaborators")
    add = True  # True = add item, False = remove item

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        item_id = self.request.POST.get(self.item_id_key)
        if item_id:
            current_ids = set(
                getattr(self.object, self.m2m_attr).values_list("id", flat=True)
            )
            item_id = int(item_id)
            new_ids = current_ids | {item_id} if self.add else current_ids - {item_id}
            data = self.request.POST.copy()
            data.setlist(self.form_field, [str(i) for i in new_ids])
            kwargs["data"] = data
        return kwargs


class NewOverviewFieldUpdateView(NewCardUpdateView):
    field_template = None

    def form_valid(self, form):
        self.object = form.save()
        return self.response_class(
            request=self.request,
            template=self.field_template,
            context=self.get_context_data(),
        )


class NewTagView(NewM2MDeltaMixin, CardMixin, NewOverviewFieldUpdateView):
    item_id_key = "tag_id"
    m2m_attr = "tags"
    form_field = "tags"
    form_class = TagAssignForm
    template_name = "new/common/cards/overview/edit_form.html"
    field_template = "new/common/cards/overview/tags_field.html"

    def can_edit(self):
        return True


class NewAddTagView(NewTagView):
    add = True


class NewRemoveTagView(NewTagView):
    add = False


class NewSubscriberSearchView(NewM2MSearchView):
    template_name = "new/common/cards/overview/subscriber_search_results.html"
    m2m_attr = "subscribers"
    context_key = "users"
    filterset_class = UserSearchFilterSet
    ordering = "email"
    require_query = True


class NewSubscriberView(NewM2MDeltaMixin, CardMixin, NewOverviewFieldUpdateView):
    item_id_key = "user_id"
    m2m_attr = "subscribers"
    form_field = "collaborators"
    form_class = CollaboratorsForm
    template_name = "new/common/cards/overview/edit_form.html"
    field_template = "new/common/cards/overview/subscribers_field.html"


class NewAddSubscriberView(NewSubscriberView):
    add = True


class NewRemoveSubscriberView(NewSubscriberView):
    add = False


class StatusUpdateView(
    OldRolloutUIRedirectMixin,
    RequestFormMixin,
    RenderResponseMixin,
    NimbusExperimentDetailView,
):
    fields = None
    sidebar_template = "new/rollouts/sidebar/sidebar.html"

    def get_template_names(self):
        if self.request.headers.get("HX-Request"):
            fragment = self.request.GET.get("fragment") or self.request.POST.get(
                "fragment"
            )

            if fragment == "progress_card":
                return ["nimbus_experiments/launch_controls_v2.html"]

        return [self.template_name]

    def get_context_data(self, *, form=None, **kwargs):
        context = super().get_context_data(form=form, **kwargs)
        if self.request.method in ("POST", "PUT") and form and not form.is_valid():
            context["update_status_form_errors"] = form.errors["__all__"]

        return context

    def form_valid(self, form):
        if self.request.headers.get("HX-Request"):
            form.save()
            response = HttpResponse()
            response.headers["HX-Refresh"] = "true"
            return response

        return super().form_valid(form)

    def form_invalid(self, form):
        if not self.request.headers.get("HX-Request"):
            return super().form_invalid(form)

        self.template_name = self.sidebar_template
        response = super().form_invalid(form)
        return trigger_toast(response, NimbusUIConstants.TOAST_STATUS_CHANGED)


class DraftToPreviewRolloutView(StatusUpdateView):
    form_class = DraftToPreviewRolloutForm


class DraftReviewRolloutView(StatusUpdateView):
    form_class = DraftReviewRolloutForm


class DraftReviewApproveRolloutView(StatusUpdateView):
    form_class = DraftReviewApproveRolloutForm


class DraftReviewRejectView(StatusUpdateView):
    form_class = DraftReviewRejectForm


class PreviewReviewRolloutView(StatusUpdateView):
    form_class = PreviewReviewRolloutForm


class PreviewToDraftRolloutView(StatusUpdateView):
    form_class = PreviewToDraftRolloutForm


class ExperimentStatusUpdateView(ExperimentSetupProgressMixin, StatusUpdateView):
    sidebar_template = "new/experiments/sidebar/sidebar.html"


class NewDraftToPreviewView(ExperimentStatusUpdateView):
    form_class = DraftToPreviewForm


class NewPreviewToDraftView(ExperimentStatusUpdateView):
    form_class = PreviewToDraftForm


class NewDraftToReviewView(ExperimentStatusUpdateView):
    form_class = DraftToReviewForm


class NewPreviewToReviewView(ExperimentStatusUpdateView):
    form_class = PreviewToReviewForm


class NewReviewToDraftView(ExperimentStatusUpdateView):
    form_class = ReviewToDraftForm


class NewReviewToApproveView(ExperimentStatusUpdateView):
    form_class = ReviewToApproveForm


class NewLiveToEndEnrollmentView(ExperimentStatusUpdateView):
    form_class = LiveToEndEnrollmentForm


class NewApproveEndEnrollmentView(ExperimentStatusUpdateView):
    form_class = ApproveEndEnrollmentForm


class NewLiveToCompleteView(ExperimentStatusUpdateView):
    form_class = LiveToCompleteForm


class NewApproveEndExperimentView(ExperimentStatusUpdateView):
    form_class = ApproveEndExperimentForm


class NewCancelEndEnrollmentView(ExperimentStatusUpdateView):
    form_class = CancelEndEnrollmentForm


class NewCancelEndExperimentView(ExperimentStatusUpdateView):
    form_class = CancelEndExperimentForm


class AdvancePhaseReviewRolloutView(StatusUpdateView):
    form_class = AdvancePhaseReviewRolloutForm


class AdvancePhaseReviewApproveRolloutView(StatusUpdateView):
    form_class = AdvancePhaseReviewApproveRolloutForm


class AdvancePhaseReviewRejectRolloutView(StatusUpdateView):
    form_class = AdvancePhaseReviewRejectRolloutForm


class LiveToDisabledReviewRolloutView(StatusUpdateView):
    form_class = LiveToDisabledReviewRolloutForm


class LiveToDisabledReviewApproveRolloutView(StatusUpdateView):
    form_class = LiveToDisabledReviewApproveRolloutForm


class LiveToDisabledReviewRejectRolloutView(StatusUpdateView):
    form_class = LiveToDisabledReviewRejectRolloutForm


class DisabledToLiveReviewRolloutView(StatusUpdateView):
    form_class = DisabledToLiveReviewRolloutForm


class DisabledToLiveDuplicatePhaseReviewRolloutView(StatusUpdateView):
    form_class = DisabledToLiveDuplicatePhaseReviewRolloutForm


class DisabledToLiveReviewApproveRolloutView(StatusUpdateView):
    form_class = DisabledToLiveReviewApproveRolloutForm


class DisabledToLiveReviewRejectRolloutView(StatusUpdateView):
    form_class = DisabledToLiveReviewRejectRolloutForm


class NewRolloutScheduleUpdateView(NewCardUpdateView):
    form_class = RolloutScheduleForm
    display_template = "new/rollouts/schedule/card.html"
    template_name = "new/rollouts/schedule/edit_form.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["rollout_phase_population_estimates"] = (
            get_rollout_phase_population_estimates(self.object)
        )
        form = context.get("form")
        if form is None or not form.is_bound:
            return context

        validation_errors = context["validation_errors"]
        phase_errors = [
            error
            for error in validation_errors.get("rollout_phases", [])
            if error != NimbusConstants.ERROR_ROLLOUT_NO_PHASES
        ]
        if not form.visible_phase_count:
            phase_errors.insert(0, NimbusConstants.ERROR_ROLLOUT_NO_PHASES)

        if phase_errors:
            validation_errors["rollout_phases"] = phase_errors
        else:
            validation_errors.pop("rollout_phases", None)
        return context

    def can_edit(self):
        return self.object.is_draft or self.object.is_rolling_out


class RolloutSchedulePreviewMixin:
    def form_valid(self, form):
        return self.render_to_response(self.get_context_data(form=form))


class NewRolloutPhaseCreateView(
    RolloutSchedulePreviewMixin, NewRolloutScheduleUpdateView
):
    form_class = RolloutPhaseCreateForm


class NewRolloutPhaseDeleteView(
    RolloutSchedulePreviewMixin, NewRolloutScheduleUpdateView
):
    form_class = RolloutPhaseDeleteForm


class NewRolloutPlanApplyView(RolloutSchedulePreviewMixin, NewRolloutScheduleUpdateView):
    form_class = RolloutPlanApplyForm


class NewRolloutPlanCreateView(NewRolloutScheduleUpdateView):
    form_class = RolloutPlanCreateForm

    def form_valid(self, form):
        form.save()
        data = self.request.POST.copy()
        data["rollout_plan"] = form.cleaned_data["template_name"]
        return self.render_to_response(
            self.get_context_data(
                form=RolloutScheduleForm(
                    data=data, instance=self.object, request=self.request
                )
            )
        )


class NewSubscribeView(
    OldRolloutUIRedirectMixin, NimbusDeliveryViewMixin, RequestFormMixin, UpdateView
):
    model = NimbusExperiment
    form_class = SubscribeForm
    template_name = "new/common/subscribe_bell.html"
    toast_id = NimbusUIConstants.TOAST_SUBSCRIBED

    def form_valid(self, form):
        self.object = form.save()
        return trigger_toast(
            self.render_to_response(self.get_context_data()), self.toast_id
        )


class NewUnsubscribeView(NewSubscribeView):
    form_class = UnsubscribeForm
    toast_id = NimbusUIConstants.TOAST_UNSUBSCRIBED


class NewCloneView(
    OldRolloutUIRedirectMixin, NimbusDeliveryViewMixin, RequestFormMixin, UpdateView
):
    form_class = NimbusDeliverySidebarCloneForm
    template_name = "new/common/clone_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["data"] = kwargs["data"].copy()
        kwargs["data"]["owner"] = self.request.user
        return kwargs

    def get_context_data(self, **kwargs):
        return super().get_context_data(experiment=self.get_object(), **kwargs)

    def get_success_redirect_url(self):
        return self.object.get_new_ui_detail_url()


class NewPromoteToExperimentView(NewCloneView):
    form_class = NimbusRolloutPromoteToExperimentForm

    def get_success_redirect_url(self):
        return super(NewCloneView, self).get_success_redirect_url()


class NewPromoteToRolloutView(NewPromoteToExperimentView):
    form_class = NimbusExperimentPromoteToRolloutForm


class NewToggleArchiveView(
    OldRolloutUIRedirectMixin, NimbusDeliveryViewMixin, RequestFormMixin, UpdateView
):
    form_class = ToggleArchiveForm

    def form_valid(self, form):
        form.save()
        response = HttpResponse()
        if self.request.headers.get("HX-Request"):
            response.headers["HX-Refresh"] = "true"
        return response


class NewToggleReviewSlackNotificationsView(
    OldRolloutUIRedirectMixin, NimbusDeliveryViewMixin, RequestFormMixin, UpdateView
):
    model = NimbusExperiment
    form_class = ToggleReviewSlackNotificationsForm
    template_name = "new/common/slack_notifications_toggle.html"

    def form_valid(self, form):
        self.object = form.save()
        toast_id = (
            NimbusUIConstants.TOAST_SLACK_ENABLED
            if self.object.enable_review_slack_notifications
            else NimbusUIConstants.TOAST_SLACK_DISABLED
        )
        return trigger_toast(self.render_to_response(self.get_context_data()), toast_id)
