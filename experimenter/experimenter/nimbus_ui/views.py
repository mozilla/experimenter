import json

import requests
from deepdiff import DeepDiff
from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.paginator import Paginator
from django.db.models import Count, Exists, OuterRef, Q
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views import View
from django.views.generic import DetailView, TemplateView
from django.views.generic.edit import UpdateView
from django_filters.views import FilterView

from experimenter.base.models import SiteFlag, SiteFlagNameChoices
from experimenter.experiments.constants import EXTERNAL_URLS, RISK_QUESTIONS
from experimenter.experiments.models import (
    NimbusExperiment,
    NimbusFeatureConfig,
    NimbusVersionedSchema,
    Tag,
)
from experimenter.highwind.results import HighwindResultsManager
from experimenter.jetstream.models import Metric
from experimenter.jetstream.results_manager import ExperimentResultsManager
from experimenter.nimbus_ui.constants import (
    METRICS_MIN_BOUNDS_WIDTH,
    SCHEMA_DIFF_SIZE_CONFIG,
    NimbusUIConstants,
)
from experimenter.nimbus_ui.filtersets import (
    STATUS_FILTERS,
    FeaturesPageSortChoices,
    HomeSortChoices,
    NimbusExperimentFilter,
    NimbusExperimentsHomeFilter,
    SortChoices,
    StatusChoices,
)
from experimenter.nimbus_ui.forms import (
    ApproveEndEnrollmentForm,
    ApproveEndExperimentForm,
    ApproveUpdateRolloutForm,
    AudienceForm,
    BranchLeadingScreenshotForm,
    BranchScreenshotCreateForm,
    BranchScreenshotDeleteForm,
    CancelEndEnrollmentForm,
    CancelEndExperimentForm,
    CancelUpdateRolloutForm,
    CollaboratorsForm,
    DocumentationLinkCreateForm,
    DocumentationLinkDeleteForm,
    DraftToPreviewForm,
    DraftToReviewForm,
    EditOutcomeSummaryForm,
    FeaturesForm,
    FeatureSubscribersForm,
    LiveToCompleteForm,
    LiveToEndEnrollmentForm,
    LiveToUpdateRolloutForm,
    MetricsForm,
    NimbusBranchCreateForm,
    NimbusBranchDeleteForm,
    NimbusBranchesForm,
    NimbusExperimentCreateForm,
    NimbusExperimentPromoteToRolloutForm,
    NimbusExperimentSidebarCloneForm,
    OverviewForm,
    PreviewToDraftForm,
    PreviewToReviewForm,
    QAStatusForm,
    ReviewToApproveForm,
    ReviewToDraftForm,
    SignoffForm,
    SubscribeForm,
    TagAssignForm,
    TagFormSet,
    TakeawaysForm,
    ToggleArchiveForm,
    ToggleReviewSlackNotificationsForm,
    UnsubscribeForm,
)
from experimenter.nimbus_ui.new.forms import (
    NimbusFirefoxLabsCreateForm,
    NimbusRolloutCreateForm,
)


class IntegrationTestBranchDataMixin:
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if settings.EXPERIMENTER_CI_TEST_RUN:
            branches = []
            for branch in self.object.branches.all():
                branches.append(
                    {
                        "id": branch.pk,
                        "name": branch.name,
                        "description": branch.description,
                        "slug": branch.slug,
                        "feature_values": list(
                            branch.feature_values.values("id", "value")
                        ),
                        "screenshots": list(branch.screenshots.values("id")),
                    }
                )
            context["branch_form_data"] = branches
        return context


class RequestFormMixin:
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs


class ValidationErrorsMixin:
    def get_context_data(self, **kwargs):
        experiment = self.get_object()
        field_errors = experiment.get_invalid_fields_errors()

        fields_by_page = {
            "overview": {*OverviewForm.Meta.fields},
            "branches": {
                *NimbusBranchesForm.Meta.fields,
                "treatment_branches",
                "reference_branch",
            },
            "metrics": {*MetricsForm.Meta.fields},
            "audience": {*AudienceForm.Meta.fields},
        }

        field_error_keys = set(field_errors.keys())

        invalid_pages = []
        for page, fields in fields_by_page.items():
            if field_error_keys.intersection(fields):
                invalid_pages.append(page)

        show_errors = self.request.GET.get("show_errors") == "true"
        is_summary_view = self.request.resolver_match.view_name == "nimbus-ui-detail"

        validation_errors = {}
        if show_errors or is_summary_view:
            validation_errors = field_errors

        return super().get_context_data(
            validation_errors=validation_errors,
            is_ready_to_launch=not field_errors,
            invalid_pages=invalid_pages,
            non_page_errors=field_errors and not invalid_pages,
            **kwargs,
        )


class RenderResponseMixin:
    def form_valid(self, form):
        super().form_valid(form)
        return self.render_to_response(self.get_context_data(form=form))


class RenderDBResponseMixin:
    def form_valid(self, form):
        super().form_valid(form)
        form = self.form_class(instance=self.object, request=self.request)
        return self.render_to_response(self.get_context_data(form=form))


class RenderParentDBResponseMixin:
    def form_valid(self, form):
        super().form_valid(form)
        form = super().form_class(instance=self.object, request=self.request)
        return self.render_to_response(self.get_context_data(form=form))


class PrefetchExperimentQuerysetMixin:
    _cached_object = None

    def get_queryset(self):
        if self.request.method in ("GET", "HEAD"):
            return NimbusExperiment.objects.with_related()
        return super().get_queryset()

    def get_object(self, queryset=None):
        if self.request.method not in ("GET", "HEAD"):
            return super().get_object(queryset=queryset)
        if queryset is None and self._cached_object is not None:
            return self._cached_object
        obj = super().get_object(queryset=queryset)
        if queryset is None:
            self._cached_object = obj
        return obj


class NimbusExperimentModelMixin:
    model = NimbusExperiment
    context_object_name = "experiment"


class NimbusPageContextMixin:
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        experiment = getattr(self, "object", None)

        context["sidebar_links"] = (
            experiment.sidebar_links(self.request.path)
            if experiment and experiment.slug
            else []
        )
        context["all_tags"] = Tag.objects.all().order_by("name")
        context["experiment_tag_ids"] = (
            {tag.id for tag in experiment.tags.all()} if experiment else set()
        )
        context["create_form"] = NimbusExperimentCreateForm()
        context["create_rollout_form"] = NimbusRolloutCreateForm()
        context["create_labs_form"] = NimbusFirefoxLabsCreateForm()

        return context


class NimbusExperimentViewMixin(NimbusPageContextMixin, NimbusExperimentModelMixin):
    pass


class UpdateRedirectViewMixin:
    def can_edit(self):
        raise NotImplementedError

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if not self.can_edit():
            return HttpResponseRedirect(
                reverse("nimbus-ui-detail", kwargs={"slug": self.object.slug})
            )
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if not self.can_edit():
            response = HttpResponse()
            base_url = reverse("nimbus-ui-detail", kwargs={"slug": self.object.slug})
            response.headers["HX-Redirect"] = f"{base_url}?save_failed=true"
            return response
        return super().post(request, *args, **kwargs)


class NewRolloutUIRedirectMixin:
    def get_new_rollout_ui_redirect_url(self):
        experiment = self.get_object()
        if experiment.uses_new_rollout_ui:
            return experiment.get_detail_url()
        return None

    def new_rollout_ui_redirect(self, redirect_url):
        if self.request.headers.get("HX-Request"):
            response = HttpResponse()
            response.headers["HX-Redirect"] = redirect_url
            return response
        return HttpResponseRedirect(redirect_url)

    def get(self, request, *args, **kwargs):
        if redirect_url := self.get_new_rollout_ui_redirect_url():
            return self.new_rollout_ui_redirect(redirect_url)
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if redirect_url := self.get_new_rollout_ui_redirect_url():
            return self.new_rollout_ui_redirect(redirect_url)
        return super().post(request, *args, **kwargs)


class CloneExperimentFormMixin:
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["clone_form"] = NimbusExperimentSidebarCloneForm(instance=self.object)
        return context


class NimbusChangeLogsView(
    NimbusExperimentViewMixin, CloneExperimentFormMixin, DetailView
):
    template_name = "changelog/overview.html"


class NimbusExperimentsListMixin(NimbusExperimentModelMixin):
    queryset = (
        NimbusExperiment.objects.with_merged_channel()
        .order_by("-_updated_date_time")
        .prefetch_related("feature_configs", "tags")
    )
    filterset_class = NimbusExperimentFilter
    context_object_name = "experiments"
    paginate_by = settings.EXPERIMENTS_PAGINATE_BY
    known_page_count = None

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .annotate(
                is_subscribed=Exists(
                    NimbusExperiment.subscribers.through.objects.filter(
                        nimbusexperiment_id=OuterRef("pk"), user_id=self.request.user.id
                    )
                )
            )
        )

    def get_filterset_kwargs(self, filterset_class):
        kwargs = super().get_filterset_kwargs(filterset_class)

        query = self.request.GET.copy()
        if "status" not in query or not query["status"]:
            query["status"] = StatusChoices.LIVE.value
        kwargs["data"] = query

        return kwargs

    def get_filterset(self, filterset_class):
        kwargs = self.get_filterset_kwargs(filterset_class)

        # Create a second filterset with the status removed from data
        # to count experiments with all other filters applied except status
        kwargs_no_status = kwargs.copy()
        kwargs_no_status["data"] = kwargs_no_status["data"].copy()
        kwargs_no_status["data"].pop("status")
        self.filterset_no_status = filterset_class(**kwargs_no_status)

        return filterset_class(**kwargs)

    def get_paginator(
        self, queryset, per_page, orphans=0, allow_empty_first_page=True, **kwargs
    ):
        paginator = super().get_paginator(
            queryset,
            per_page,
            orphans=orphans,
            allow_empty_first_page=allow_empty_first_page,
            **kwargs,
        )
        if self.known_page_count is not None:
            paginator.count = self.known_page_count

        return paginator

    def get_context_data(self, **kwargs):
        queryset = self.filterset_no_status.qs
        active_status = kwargs["filter"].data["status"]

        status_counts = queryset.aggregate(
            **{
                s.value: Count("pk", filter=STATUS_FILTERS[s](self.request))
                for s in StatusChoices
            }
        )

        self.known_page_count = status_counts.get(active_status)

        context = super().get_context_data(
            active_status=active_status,
            status_counts=status_counts,
            sort_choices=SortChoices,
            **kwargs,
        )

        new_rollout_ui_enabled = SiteFlag.objects.filter(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        ).exists()
        for experiment in context["object_list"]:
            experiment.is_new_rollout_ui_enabled = new_rollout_ui_enabled

        return context


class NimbusExperimentsListView(
    NimbusPageContextMixin, NimbusExperimentsListMixin, FilterView
):
    template_name = "nimbus_experiments/list.html"


class NimbusExperimentsListTableView(NimbusExperimentsListMixin, FilterView):
    template_name = "nimbus_experiments/table.html"

    def get(self, *args, **kwargs):
        response = super().get(*args, **kwargs)
        response.headers["HX-Push"] = f"?{self.request.GET.urlencode()}"
        return response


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
            # ruff prefers this implicit syntax for concatenating strings
            (
                f"{segment_doc_base_url}"
                f"{experiment.application.replace('-', '_')}/"
                f"#{segment}"
            ),
        )
        for segment in experiment.segments
    ]
    context = {
        "RISK_QUESTIONS": RISK_QUESTIONS,
        "EXTERNAL_URLS": EXTERNAL_URLS,
        "outcome_links": outcome_links,
        "segment_links": segment_links,
        "uses_secure_collection": (
            experiment.kinto_collection == settings.KINTO_COLLECTION_NIMBUS_SECURE
        ),
    }
    return context


class NimbusExperimentDetailView(
    NewRolloutUIRedirectMixin,
    PrefetchExperimentQuerysetMixin,
    ValidationErrorsMixin,
    NimbusExperimentViewMixin,
    CloneExperimentFormMixin,
    UpdateView,
):
    template_name = "nimbus_experiments/detail.html"
    fields = []

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        experiment_context = build_experiment_context(self.object)
        context.update(experiment_context)

        context["promote_to_rollout_forms"] = NimbusExperimentPromoteToRolloutForm(
            instance=self.object
        )
        context["collaborators_form"] = CollaboratorsForm(instance=self.object)

        if "save_failed" in self.request.GET:
            context["save_failed"] = True

        return context


class QAStatusUpdateView(
    NewRolloutUIRedirectMixin, NimbusExperimentViewMixin, RequestFormMixin, UpdateView
):
    form_class = QAStatusForm
    template_name = "nimbus_experiments/qa_edit_form.html"

    def form_valid(self, form):
        super().form_valid(form)
        return render(
            self.request,
            "nimbus_experiments/qa_card.html",
            {"experiment": self.object, "container_only": True, "update_header": True},
        )


class TakeawaysUpdateView(NimbusExperimentViewMixin, RequestFormMixin, UpdateView):
    form_class = TakeawaysForm
    template_name = "nimbus_experiments/takeaways_edit_form.html"

    def form_valid(self, form):
        super().form_valid(form)
        return render(
            self.request,
            "nimbus_experiments/takeaways_card.html",
            {"experiment": self.object},
        )


class SignoffUpdateView(NewRolloutUIRedirectMixin, RequestFormMixin, UpdateView):
    model = NimbusExperiment
    form_class = SignoffForm
    template_name = "nimbus_experiments/update_signoff.html"
    context_object_name = "experiment"

    def get_success_url(self):
        return reverse("nimbus-ui-detail", kwargs={"slug": self.object.slug})


class NimbusExperimentsCloneView(NimbusExperimentViewMixin, RequestFormMixin, UpdateView):
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["data"] = kwargs["data"].copy()
        kwargs["data"]["owner"] = self.request.user
        return kwargs

    # TODO: https://github.com/mozilla/experimenter/issues/12432
    def get_context_data(self, **kwargs):
        return super().get_context_data(experiment=self.get_object(), **kwargs)

    def post(self, *args, **kwargs):
        response = super().post(*args, **kwargs)
        if response.status_code == 302:
            response = HttpResponse()
            response.headers["HX-Redirect"] = self.object.get_detail_url()
        return response


class NimbusExperimentsSidebarCloneView(NimbusExperimentsCloneView):
    form_class = NimbusExperimentSidebarCloneForm
    template_name = "nimbus_experiments/clone.html"


class NimbusExperimentsPromoteToRolloutView(NimbusExperimentsCloneView):
    form_class = NimbusExperimentPromoteToRolloutForm
    template_name = "nimbus_experiments/clone.html"


class ToggleArchiveView(
    NewRolloutUIRedirectMixin,
    NimbusExperimentViewMixin,
    RequestFormMixin,
    RenderResponseMixin,
    UpdateView,
):
    form_class = ToggleArchiveForm
    template_name = "nimbus_experiments/archive_button.html"

    def form_valid(self, form):
        form.save()

        response = HttpResponse()
        if self.request.headers.get("HX-Request"):
            response.headers["HX-Refresh"] = "true"
        return response


class SaveAndContinueMixin:
    def form_valid(self, form):
        response = super().form_valid(form)
        if (
            self.request.headers.get("HX-Request")
            and self.request.POST.get("save_action") == "continue"
        ):
            response = HttpResponse()
            response.headers["HX-Redirect"] = reverse(
                self.continue_url_name, kwargs={"slug": self.object.slug}
            )
        return response


class OverviewUpdateView(
    NewRolloutUIRedirectMixin,
    PrefetchExperimentQuerysetMixin,
    SaveAndContinueMixin,
    NimbusExperimentViewMixin,
    RequestFormMixin,
    RenderResponseMixin,
    ValidationErrorsMixin,
    CloneExperimentFormMixin,
    UpdateRedirectViewMixin,
    UpdateView,
):
    form_class = OverviewForm
    template_name = "nimbus_experiments/edit_overview.html"
    continue_url_name = "nimbus-ui-update-branches"

    def can_edit(self):
        return self.object.can_edit_overview()


class DocumentationLinkCreateView(RenderParentDBResponseMixin, OverviewUpdateView):
    form_class = DocumentationLinkCreateForm


class DocumentationLinkDeleteView(RenderParentDBResponseMixin, OverviewUpdateView):
    form_class = DocumentationLinkDeleteForm


class BranchesBaseView(
    NewRolloutUIRedirectMixin,
    PrefetchExperimentQuerysetMixin,
    IntegrationTestBranchDataMixin,
    NimbusExperimentViewMixin,
    RequestFormMixin,
    ValidationErrorsMixin,
    UpdateRedirectViewMixin,
    UpdateView,
):
    form_class = NimbusBranchesForm
    template_name = "nimbus_experiments/edit_branches.html"

    def can_edit(self):
        return self.object.can_edit_branches()


class BranchesPartialUpdateView(RenderDBResponseMixin, BranchesBaseView):
    pass


class BranchesUpdateView(SaveAndContinueMixin, RenderResponseMixin, BranchesBaseView):
    continue_url_name = "nimbus-ui-update-metrics"


class BranchCreateView(RenderParentDBResponseMixin, BranchesBaseView):
    form_class = NimbusBranchCreateForm


class BranchDeleteView(RenderParentDBResponseMixin, BranchesBaseView):
    form_class = NimbusBranchDeleteForm


class BranchScreenshotCreateView(RenderParentDBResponseMixin, BranchesBaseView):
    form_class = BranchScreenshotCreateForm


class BranchScreenshotDeleteView(RenderParentDBResponseMixin, BranchesBaseView):
    form_class = BranchScreenshotDeleteForm


class MetricsUpdateView(
    NewRolloutUIRedirectMixin,
    PrefetchExperimentQuerysetMixin,
    SaveAndContinueMixin,
    NimbusExperimentViewMixin,
    RequestFormMixin,
    RenderResponseMixin,
    CloneExperimentFormMixin,
    ValidationErrorsMixin,
    UpdateRedirectViewMixin,
    UpdateView,
):
    form_class = MetricsForm
    template_name = "nimbus_experiments/edit_metrics.html"
    continue_url_name = "nimbus-ui-update-audience"

    def can_edit(self):
        return self.object.can_edit_metrics()


class AudienceUpdateView(
    NewRolloutUIRedirectMixin,
    PrefetchExperimentQuerysetMixin,
    SaveAndContinueMixin,
    NimbusExperimentViewMixin,
    RequestFormMixin,
    RenderResponseMixin,
    CloneExperimentFormMixin,
    ValidationErrorsMixin,
    UpdateRedirectViewMixin,
    UpdateView,
):
    form_class = AudienceForm
    template_name = "nimbus_experiments/edit_audience.html"
    continue_url_name = "nimbus-ui-detail"

    def can_edit(self):
        return self.object.can_edit_audience()


class CollaboratorsContextMixin:
    template_name = "nimbus_experiments/subscribers_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["collaborators_form"] = CollaboratorsForm(instance=self.object)
        return context


class CollaboratorsUpdateView(
    NewRolloutUIRedirectMixin,
    CollaboratorsContextMixin,
    NimbusExperimentViewMixin,
    RequestFormMixin,
    RenderResponseMixin,
    UpdateView,
):
    form_class = CollaboratorsForm


class SubscribeView(
    NewRolloutUIRedirectMixin,
    CollaboratorsContextMixin,
    NimbusExperimentViewMixin,
    RequestFormMixin,
    RenderResponseMixin,
    UpdateView,
):
    form_class = SubscribeForm


class UnsubscribeView(
    NewRolloutUIRedirectMixin,
    CollaboratorsContextMixin,
    NimbusExperimentViewMixin,
    RequestFormMixin,
    RenderResponseMixin,
    UpdateView,
):
    form_class = UnsubscribeForm


class ToggleReviewSlackNotificationsView(
    NewRolloutUIRedirectMixin,
    NimbusExperimentViewMixin,
    RequestFormMixin,
    UpdateView,
):
    form_class = ToggleReviewSlackNotificationsForm

    def get_success_url(self):
        return reverse("nimbus-ui-detail", kwargs={"slug": self.object.slug})


class FeatureSubscribersUpdateView(
    RequestFormMixin,
    RenderResponseMixin,
    UpdateView,
):
    model = NimbusFeatureConfig
    form_class = FeatureSubscribersForm
    template_name = "nimbus_experiments/feature_subscribers.html"
    context_object_name = "selected_feature_config"

    def get_success_url(self):
        return reverse(
            "nimbus-ui-feature-update-subscribers", kwargs={"pk": self.object.pk}
        )


class StatusUpdateView(RequestFormMixin, RenderResponseMixin, NimbusExperimentDetailView):
    fields = None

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


class DraftToPreviewView(StatusUpdateView):
    form_class = DraftToPreviewForm


class PreviewToDraftView(StatusUpdateView):
    form_class = PreviewToDraftForm


class DraftToReviewView(StatusUpdateView):
    form_class = DraftToReviewForm


class PreviewToReviewView(StatusUpdateView):
    form_class = PreviewToReviewForm


class ReviewToDraftView(StatusUpdateView):
    form_class = ReviewToDraftForm


class ReviewToApproveView(StatusUpdateView):
    form_class = ReviewToApproveForm


class LiveToEndEnrollmentView(StatusUpdateView):
    form_class = LiveToEndEnrollmentForm


class ApproveEndEnrollmentView(StatusUpdateView):
    form_class = ApproveEndEnrollmentForm


class LiveToCompleteView(StatusUpdateView):
    form_class = LiveToCompleteForm


class ApproveEndExperimentView(StatusUpdateView):
    form_class = ApproveEndExperimentForm


class CancelEndEnrollmentView(StatusUpdateView):
    form_class = CancelEndEnrollmentForm


class CancelEndExperimentView(StatusUpdateView):
    form_class = CancelEndExperimentForm


class LiveToUpdateRolloutView(StatusUpdateView):
    form_class = LiveToUpdateRolloutForm


class CancelUpdateRolloutView(StatusUpdateView):
    form_class = CancelUpdateRolloutForm


class ApproveUpdateRolloutView(StatusUpdateView):
    form_class = ApproveUpdateRolloutForm


class EditOutcomeSummaryView(NimbusExperimentViewMixin, RequestFormMixin, UpdateView):
    form_class = EditOutcomeSummaryForm
    template_name = "common/edit_outcome_summary_form.html"

    def form_valid(self, form):
        super().form_valid(form)
        response = HttpResponse()
        response.headers["HX-Refresh"] = "true"
        return response


class BranchLeadingScreenshotView(
    NimbusExperimentViewMixin,
    RequestFormMixin,
    UpdateView,
):
    form_class = BranchLeadingScreenshotForm

    def get_branch(self):
        return (
            self.get_object().branches.filter(slug=self.kwargs.get("branch_slug")).first()
        )

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()

        if branch := self.get_branch():
            if screenshot := branch.screenshots.first():
                kwargs["instance"] = screenshot
            else:
                # create an unsaved placeholder instance of the correct model
                screenshot_model = branch.screenshots.model
                kwargs["instance"] = screenshot_model(branch=branch)

        return kwargs

    def form_valid(self, form):
        form.save()
        response = HttpResponse()
        response.headers["HX-Refresh"] = "true"
        return response


class ResultsView(PrefetchExperimentQuerysetMixin, NimbusExperimentViewMixin, DetailView):
    template_name = "nimbus_experiments/results.html"

    def get_template_names(self):
        if self.request.headers.get("HX-Request"):
            return ["nimbus_experiments/results-fragment.html"]
        return [self.template_name]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        experiment = self.get_object()
        results_manager = ExperimentResultsManager(experiment)

        context["experiment_context"] = build_experiment_context(self.object)

        analysis_data = (experiment.results_data or {}).get("v3", {})

        selected_reference_branch = self.request.GET.get(
            "reference_branch", experiment.reference_branch.slug
        )
        context["selected_reference_branch"] = selected_reference_branch

        selected_segment = self.request.GET.get("segment", "all")
        context["selected_segment"] = selected_segment

        analysis_basis = self.request.GET.get(
            "analysis_basis",
            "exposures"
            if experiment.has_exposures == NimbusUIConstants.ExposuresStatus.VALID
            else "enrollments",
        )
        context["selected_analysis_basis"] = analysis_basis

        context["valid_exposure_status"] = NimbusUIConstants.ExposuresStatus.VALID
        context["invalid_exposure_status"] = NimbusUIConstants.ExposuresStatus.INVALID

        displayed_window = "overall"
        for window in ("overall", "weekly", "daily"):
            if results_manager.get_window_results(
                analysis_basis, selected_segment, window
            ):
                displayed_window = window
                break

        context["displayed_window"] = displayed_window
        segments = list(
            analysis_data.get(displayed_window, {}).get("enrollments", {}).keys()
        )
        context["segments"] = segments

        context["branch_data"] = results_manager.get_branch_data(
            analysis_basis, selected_segment, window=displayed_window
        )

        context["edit_outcome_summary_form"] = EditOutcomeSummaryForm(instance=experiment)

        branch_leading_screenshot_forms = {
            branch.slug: BranchLeadingScreenshotForm(instance=branch.screenshots.first())
            for branch in experiment.branches.all()
        }
        context["branch_leading_screenshot_forms"] = branch_leading_screenshot_forms

        all_metrics = results_manager.get_metric_data(
            analysis_basis,
            selected_segment,
            selected_reference_branch,
            window=displayed_window,
        )
        context["metric_area_data"] = all_metrics

        metric_slugs = {
            metric["slug"]
            for area_data in all_metrics.values()
            for metric in area_data.get("metrics", [])
        }
        retention_prefix, retention_suffix = Metric.WEEKLY_RETENTION.split("{}")
        weekly_retention_slugs = {
            slug
            for slug in metric_slugs
            if slug.startswith(retention_prefix) and slug.endswith(retention_suffix)
        }
        context["hidden_weekly_metrics"] = {
            *NimbusUIConstants.HIDDEN_WEEKLY_METRICS,
            *weekly_retention_slugs,
        }
        context["hidden_daily_metrics"] = {
            *NimbusUIConstants.HIDDEN_DAILY_METRICS,
            *weekly_retention_slugs,
        }

        context["ask_experimenter_slack_link"] = settings.ASK_EXPERIMENTER_SLACK_LINK

        relative_metric_changes = {}

        context["overall_exposure_rate"] = results_manager.exposure_rate(selected_segment)

        for metric_data in all_metrics.values():
            metadata = metric_data.get("metrics", {})

            # Prepare relative metric changes for UI rendering
            for metric_metadata in metadata:
                if not metric_metadata.get("has_data"):
                    continue

                data = (
                    metric_data.get("data", {})
                    .get(displayed_window, {})
                    .get(metric_metadata["slug"], {})
                )
                metric_ui_properties = {}
                extreme_bound = results_manager.get_max_metric_value(
                    analysis_basis,
                    selected_segment,
                    selected_reference_branch,
                    metric_metadata["group"],
                    metric_metadata["slug"],
                    window=displayed_window,
                )

                for branch_slug, branch_data in data.items():
                    if not (relative := branch_data.get("relative")):
                        continue

                    if not (lower := relative[0].get("lower")) or not (
                        upper := relative[0].get("upper")
                    ):
                        continue

                    lower *= 100
                    upper *= 100

                    confidence_range = round(extreme_bound * 1000) / 10
                    full_width = confidence_range * 2 if confidence_range != 0 else 1
                    bar_width = ((upper - lower) / full_width) * 100
                    left_percent = (abs(lower - confidence_range * -1) / full_width) * 100
                    left_bounds_percent = left_percent

                    num_digits = len(str(round(lower, 1)).replace(".", "")) + len(
                        str(round(upper, 1)).replace(".", "")
                    )

                    if bar_width < METRICS_MIN_BOUNDS_WIDTH:
                        left_bounds_percent -= (METRICS_MIN_BOUNDS_WIDTH - bar_width) / 2

                    metric_ui_properties[branch_slug] = {
                        "bar_width": bar_width,
                        "left_percent": left_percent,
                        "left_bounds_percent": left_bounds_percent - num_digits * 1.5,
                        "bounds_width": (
                            max(bar_width, METRICS_MIN_BOUNDS_WIDTH) + num_digits * 3
                        ),
                    }

                    relative_metric_changes[metric_metadata["slug"]] = (
                        metric_ui_properties
                    )

        context["relative_metric_changes"] = relative_metric_changes
        context["all_weekly_metric_data"] = results_manager.build_window_metric_breakdown(
            analysis_basis, selected_segment, selected_reference_branch, "weekly"
        )
        context["all_daily_metric_data"] = results_manager.build_window_metric_breakdown(
            analysis_basis, selected_segment, selected_reference_branch, "daily"
        )

        return context


class HighwindResultsView(
    PrefetchExperimentQuerysetMixin, NimbusExperimentViewMixin, DetailView
):
    # Deliberately not reachable from the experiment navigation: this exists so Highwind's
    # results can be read beside Jetstream's during validation, without changing the page
    # anyone is using today.
    template_name = "nimbus_experiments/highwind_results.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        experiment = self.get_object()
        results_manager = HighwindResultsManager(experiment)

        context["experiment_context"] = build_experiment_context(self.object)
        context["has_analysis"] = results_manager.has_analysis
        context["analysis_last_updated"] = experiment.analysis_last_updated
        context["analysis_errors"] = results_manager.errors
        context["analysis_errors_count"] = results_manager.error_count
        context["branch_data"] = results_manager.get_branch_data()
        context["reference_branch"] = results_manager.reference_branch
        context["highwind_window_kinds"] = [
            ("cumulative", "Cumulative windows"),
            ("disjoint", "Separate windows"),
        ]
        context["metrics"] = results_manager.get_metrics()
        context["metric_groups"] = results_manager.get_metric_groups()
        context["notable_metrics"] = results_manager.get_notable_metrics()
        context["branch_leading_screenshot_forms"] = {
            branch.slug: BranchLeadingScreenshotForm(instance=branch.screenshots.first())
            for branch in experiment.branches.all()
        }
        context["ask_experimenter_slack_link"] = settings.ASK_EXPERIMENTER_SLACK_LINK

        return context


class ResultsExportView(View):
    def get(self, request, slug):
        experiment = get_object_or_404(NimbusExperiment, slug=slug)
        response = JsonResponse(
            experiment.results_data or {}, json_dumps_params={"indent": 2}
        )
        response["Content-Disposition"] = (
            f'attachment; filename="{experiment.slug}-results.json"'
        )
        return response


class NimbusFeaturesView(TemplateView):
    template_name = "nimbus_experiments/features.html"
    form_class = FeaturesForm
    filterset_class = NimbusExperimentFilter
    context_object_name = "features"

    def setup(self, request, *args, **kwargs):
        super().setup(request, *args, **kwargs)
        self.app = self.request.GET.get("application")
        self.feature_id = self.request.GET.get("feature_configs")

    def get_form(self):
        return FeaturesForm(self.request.GET or None)

    def get_queryset(self):
        if not self.app or not self.feature_id:
            return NimbusExperiment.objects.none()

        qs = (
            NimbusExperiment.objects.with_merged_channel()
            .filter(is_archived=False, application=self.app)
            .order_by("-_updated_date_time")
        )

        sort_param = self.request.GET.get("sort", "name")
        if sort_param in [
            "change_version",
            "-change_version",
            "change_size",
            "-change_size",
        ]:
            sort_param = "name"

        qs = qs.filter(feature_configs=self.feature_id).distinct().order_by(sort_param)

        return qs

    def get_feature_config(self):
        if not self.feature_id or not self.app:
            return None

        return (
            NimbusFeatureConfig.objects.filter(pk=self.feature_id, application=self.app)
            .prefetch_related("subscribers")
            .first()
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = self.get_form()
        qs = self.get_queryset()
        schemas_with_changes = 0
        selected_feature_config = self.get_feature_config()

        deliveries_paginator = Paginator(qs, 5)
        deliveries_page_number = self.request.GET.get("deliveries_page") or 1
        deliveries_page_obj = deliveries_paginator.get_page(deliveries_page_number)

        experiments_with_qa_status = qs.exclude(
            qa_status=NimbusExperiment.QAStatus.NOT_SET.value,
            qa_run_test_plan_url__isnull=True,
            qa_run_testrail_url__isnull=True,
        )

        qa_runs_paginator = Paginator(experiments_with_qa_status, 5)
        qa_runs_page_number = self.request.GET.get("qa_runs") or 1
        qa_runs_page_obj = qa_runs_paginator.get_page(qa_runs_page_number)

        # header fields for the deliveries table
        deliveries_sortable_headers = FeaturesPageSortChoices.sortable_headers(
            FeaturesPageSortChoices.Deliveries
        )
        deliveries_non_sortable_headers = [("delivery_brief", "Delivery Brief")]
        deliveries_sortable_header = (
            deliveries_sortable_headers + deliveries_non_sortable_headers
        )
        deliveries_non_sortable_fields = {
            field for field, _ in deliveries_non_sortable_headers
        }

        # header fields for the qa runs table
        qa_runs_sortable_headers = FeaturesPageSortChoices.sortable_headers(
            FeaturesPageSortChoices.QARuns
        )
        qa_runs_non_sortable_headers = [
            ("qa_run", "QA Run"),
            ("qa_status", "QA Status"),
            ("qa_test_plan", "Test Plan/Recipe"),
            ("qa_testrail_link", "TestRail Results"),
        ]
        qa_runs_sortable_header = (
            qa_runs_non_sortable_headers[:1]
            + qa_runs_sortable_headers
            + qa_runs_non_sortable_headers[1:]
        )
        qa_runs_non_sortable_fields = {field for field, _ in qa_runs_non_sortable_headers}

        feature_changes_sortable_headers = FeaturesPageSortChoices.sortable_headers(
            FeaturesPageSortChoices.FeatureChanges
        )
        feature_changes_non_sortable_headers = [
            ("show_diff", "Change Diff from Prev. (Previous | Current)")
        ]

        feature_change_headers = (
            feature_changes_sortable_headers + feature_changes_non_sortable_headers
        )

        # Get feature schema versions with their diffs
        feature_schemas = []
        thresholds = SCHEMA_DIFF_SIZE_CONFIG["thresholds"]
        labels = SCHEMA_DIFF_SIZE_CONFIG["labels"]
        total_changes = 0

        if selected_feature_config:
            sort = self.request.GET.get("sort", "")

            if sort == "change_version":
                queryset = NimbusVersionedSchema.objects.with_version_ordering(
                    descending=False
                )
            else:
                queryset = NimbusVersionedSchema.objects.with_version_ordering(
                    descending=True
                )

            schemas = list(
                queryset.filter(feature_config_id=self.feature_id).select_related(
                    "version"
                )
            )

            parsed_schemas = []
            for schema in schemas:
                try:
                    parsed_schemas.append(
                        (schema, schema.schema, json.loads(schema.schema))
                    )
                except (TypeError, ValueError):
                    parsed_schemas.append((schema, '"{}"', {}))

            # Pair each schema with its previous version
            for (schema, current_json, current_schema), previous in zip(
                parsed_schemas, [*parsed_schemas[1:], None]
            ):
                if previous is not None:
                    _, previous_json, previous_schema = previous
                    diff = DeepDiff(
                        previous_schema,
                        current_schema,
                        ignore_order=True,
                    )

                    total_changes = sum(
                        [
                            len(diff.get("dictionary_item_added", [])),
                            len(diff.get("dictionary_item_removed", [])),
                            len(diff.get("values_changed", {})),
                            len(diff.get("type_changes", {})),
                        ]
                    )

                    if total_changes == 0:
                        size_label = labels["no_changes"]
                    elif total_changes <= thresholds["small"]:
                        size_label = labels["small"]
                    elif total_changes <= thresholds["medium"]:
                        size_label = labels["medium"]
                    else:
                        size_label = labels["large"]

                    if total_changes > 0:
                        schemas_with_changes += 1
                else:
                    previous_json = '"{}"'
                    total_changes = 0
                    size_label = labels["first_version"]

                feature_schemas.append(
                    {
                        "schema": schema,
                        "current_json": current_json,
                        "previous_json": previous_json,
                        "size_label": size_label.get("text"),
                        "size_badge": size_label.get("badge_class"),
                        "total_changes": total_changes,
                    }
                )

            if sort == "change_size":
                feature_schemas.sort(key=lambda x: x["total_changes"])
            elif sort == "-change_size":
                feature_schemas.sort(key=lambda x: x["total_changes"], reverse=True)

        feature_changes_pagination = Paginator(feature_schemas, 5)
        feature_changes_page_number = self.request.GET.get("feature_changes") or 1
        feature_changes_page_obj = feature_changes_pagination.get_page(
            feature_changes_page_number
        )

        context = {
            "form": form,
            "EXTERNAL_URLS": EXTERNAL_URLS,
            "application": self.request.GET.get("application"),
            "feature_configs": self.request.GET.get("feature_configs"),
            "selected_feature_config": selected_feature_config,
            "paginator": deliveries_paginator,
            "deliveries_page_obj": deliveries_page_obj,
            "experiments_delivered": deliveries_page_obj.object_list,
            "qa_runs_page_obj": qa_runs_page_obj,
            "experiments_with_qa_status": qa_runs_page_obj.object_list,
            "deliveries_sortable_header": deliveries_sortable_header,
            "deliveries_non_sortable_header": deliveries_non_sortable_fields,
            "qa_runs_sortable_header": qa_runs_sortable_header,
            "qa_runs_non_sortable_header": qa_runs_non_sortable_fields,
            "feature_schemas": feature_changes_page_obj.object_list,
            "feature_changes_page_obj": feature_changes_page_obj,
            "schemas_with_changes": schemas_with_changes,
            "feature_changes_headers": feature_change_headers,
            "feature_changes_non_sortable_headers": feature_changes_non_sortable_headers,
        }

        context["create_form"] = NimbusExperimentCreateForm()
        context["create_rollout_form"] = NimbusRolloutCreateForm()
        context["create_labs_form"] = NimbusFirefoxLabsCreateForm()

        # Add subscribers form if a feature is selected
        if selected_feature_config:
            context["subscribers_form"] = FeatureSubscribersForm(
                instance=selected_feature_config
            )

        return context


# Grafana is behind Google IAP, which blocks third-party cookies in iframes.
# Both Experimenter and Grafana run in the same k8s cluster, so the backend
# can reach Grafana via internal DNS (bypassing IAP) and proxy it to the browser.
class GrafanaProxyView(LoginRequiredMixin, View):
    _SAFE_RESPONSE_HEADERS = ("Cache-Control", "ETag", "Last-Modified", "Content-Type")

    def get(self, request):
        slug = request.GET.get("slug")
        if not slug:
            return HttpResponse("Missing slug parameter", status=400)

        feature_config = get_object_or_404(NimbusFeatureConfig, slug=slug)

        # Construct the Grafana URL entirely from known-safe components.
        # User input (slug) is validated against the DB before use;
        # the host and dashboard path come from settings only.
        application = (feature_config.application or "").replace("-", "_")
        target = "{base}/{path}".format(
            base=settings.GRAFANA_INTERNAL_URL.rstrip("/"),
            path=settings.GRAFANA_FEATURE_MONITORING_DASHBOARD_PATH,
        )
        params = {
            "orgId": "1",
            "from": "now-30d",
            "to": "now",
            "timezone": "utc",
            "var-application": application,
            "var-feature": feature_config.slug,
            "kiosk": "",
        }

        headers = {}
        if settings.GRAFANA_SERVICE_ACCOUNT_TOKEN:
            headers["Authorization"] = f"Bearer {settings.GRAFANA_SERVICE_ACCOUNT_TOKEN}"

        try:
            upstream = requests.get(
                target,
                params=params,
                headers=headers,
                timeout=30,
            )
        except requests.exceptions.RequestException:
            return HttpResponse("Grafana is unavailable", status=503)

        response = HttpResponse(
            upstream.content,
            content_type=upstream.headers.get("Content-Type", "application/octet-stream"),
            status=upstream.status_code,
        )

        for header in self._SAFE_RESPONSE_HEADERS:
            if value := upstream.headers.get(header):
                response[header] = value

        response["X-Frame-Options"] = "SAMEORIGIN"
        return response


class NimbusExperimentsHomeView(FilterView):
    template_name = "nimbus_experiments/home.html"
    filterset_class = NimbusExperimentsHomeFilter
    context_object_name = "experiments"

    def get_queryset(self):
        return (
            NimbusExperiment.objects.with_merged_channel()
            .filter(is_archived=False)
            .filter(
                Q(owner=self.request.user)
                | Q(subscribers=self.request.user)
                | Q(feature_configs__subscribers=self.request.user)
            )
            .distinct()
            .order_by("-_updated_date_time")
            .prefetch_related("subscribers")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        base_qs = self.get_queryset()

        # Used for filtering + pagination
        home_filter = NimbusExperimentsHomeFilter(
            data=self.request.GET,
            request=self.request,
            queryset=base_qs,
        )
        context["my_deliveries_filter"] = home_filter

        my_deliveries_page = self.request.GET.get("my_deliveries_page", 1)
        context["all_my_experiments_page"] = Paginator(home_filter.qs, 25).get_page(
            my_deliveries_page
        )

        all_experiments = list(base_qs)
        context["draft_or_preview_page"] = Paginator(
            [e for e in all_experiments if e.is_draft or e.is_preview], 5
        ).get_page(self.request.GET.get("draft_page", 1))
        context["ready_for_attention_page"] = Paginator(
            [e for e in all_experiments if e.is_ready_for_attention], 5
        ).get_page(self.request.GET.get("attention_page", 1))

        context["sortable_headers"] = HomeSortChoices.sortable_headers()
        context["create_form"] = NimbusExperimentCreateForm()
        context["create_rollout_form"] = NimbusRolloutCreateForm()
        context["create_labs_form"] = NimbusFirefoxLabsCreateForm()
        return context


class TagFormSetMixin:
    def get_tag_formset(self, data=None):
        queryset = Tag.objects.all().order_by("id")
        return TagFormSet(data, queryset=queryset)


class TagsManageView(TagFormSetMixin, TemplateView):
    template_name = "nimbus_experiments/tags_manage.html"

    def get_context_data(self, **kwargs):
        return {"formset": self.get_tag_formset()}


class TagCreateView(TagFormSetMixin, TemplateView):
    template_name = "nimbus_experiments/tags_list_partial.html"

    def post(self, request, *args, **kwargs):
        formset = self.get_tag_formset()
        formset.create_tag()
        return render(
            request,
            self.template_name,
            {"formset": self.get_tag_formset()},
        )


class TagSaveView(TagFormSetMixin, TemplateView):
    template_name = "nimbus_experiments/tags_list_partial.html"

    def post(self, request, *args, **kwargs):
        formset = self.get_tag_formset(request.POST)
        if formset.is_valid():
            formset.save()
            response = HttpResponse()
            response["HX-Trigger"] = "closeModal"
            response["HX-Refresh"] = "true"
            return response
        return render(request, self.template_name, {"formset": formset})


class TagAssignView(
    NimbusExperimentViewMixin, RequestFormMixin, RenderResponseMixin, UpdateView
):
    form_class = TagAssignForm
    template_name = "nimbus_experiments/assign_tags_response.html"
