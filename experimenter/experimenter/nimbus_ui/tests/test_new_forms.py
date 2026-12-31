import datetime
import json
from decimal import Decimal
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone
from parameterized import parameterized

from experimenter.addons import Addons
from experimenter.addons.tests import mock_valid_addon_versions
from experimenter.base.models import SiteFlag, SiteFlagNameChoices
from experimenter.base.tests.factories import (
    CountryFactory,
    LanguageFactory,
    LocaleFactory,
)
from experimenter.experiments.api.v6.serializers import NimbusExperimentSerializer
from experimenter.experiments.constants import NimbusConstants
from experimenter.experiments.models import (
    NimbusAlert,
    NimbusBranchFeatureValue,
    NimbusBranchScreenshot,
    NimbusExperiment,
    NimbusExperimentBranchThroughExcluded,
    NimbusExperimentBranchThroughRequired,
)
from experimenter.experiments.tests.factories import (
    NimbusBranchScreenshotFactory,
    NimbusDocumentationLinkFactory,
    NimbusExperimentFactory,
    NimbusFeatureConfigFactory,
    NimbusRolloutPhaseFactory,
    NimbusVersionedSchemaFactory,
    TagFactory,
)
from experimenter.metrics import NimbusMetrics
from experimenter.metrics.tests import mock_nimbus_metrics
from experimenter.nimbus_ui.constants import NimbusUIConstants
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
    NimbusBranchFeatureValueForm,
    NimbusDeliveryCreateForm,
    NimbusDeliverySidebarCloneForm,
    NimbusFirefoxLabsCreateForm,
    NimbusRolloutCreateForm,
    NimbusRolloutPromoteToExperimentForm,
    OverviewCardForm,
    PreviewReviewRolloutForm,
    PreviewToDraftRolloutForm,
    PreviewToReviewForm,
    QAStatusCardForm,
    ReviewToApproveForm,
    ReviewToDraftForm,
    RisksCardForm,
    RolloutFeaturesForm,
    RolloutPhaseForm,
    RolloutScreenshotCreateForm,
    RolloutScreenshotDeleteForm,
    TagAssignForm,
)
from experimenter.openidc.tests.factories import UserFactory
from experimenter.outcomes import Outcomes
from experimenter.outcomes.tests import mock_valid_outcomes
from experimenter.segments import Segments
from experimenter.segments.tests.mock_segments import mock_get_segments
from experimenter.slack.constants import SlackConstants
from experimenter.targeting.constants import NimbusTargetingConfig


class RequestFormTestCase(TestCase):
    def setUp(self):
        super().setUp()
        self.user = UserFactory.create(email="dev@example.com")
        request_factory = RequestFactory()
        self.request = request_factory.get(reverse("nimbus-ui-create"))
        self.request.user = self.user


class SlackNotificationMockMixin:
    def setUp(self):
        super().setUp()
        self.mock_slack_task = patch(
            "experimenter.nimbus_ui.new.forms.nimbus_send_slack_notification"
        ).start()
        self.mock_slack_task.return_value = ("1234567890.123456", "C123456")
        self.addCleanup(self.mock_slack_task.stop)


class SlackEmojiMockMixin:
    def setUp(self):
        super().setUp()
        self.mock_emoji_task = patch(
            "experimenter.slack.tasks.add_emoji_to_message_async.delay"
        ).start()
        self.mock_remove_emoji_task = patch(
            "experimenter.slack.tasks.remove_emoji_from_message_async.delay"
        ).start()
        self.addCleanup(self.mock_emoji_task.stop)
        self.addCleanup(self.mock_remove_emoji_task.stop)


class KintoPushQueueMockMixin:
    def setUp(self):
        super().setUp()
        self.mock_push_task = patch(
            "experimenter.kinto.tasks.nimbus_check_kinto_push_queue_by_collection.apply_async"
        ).start()
        self.addCleanup(self.mock_push_task.stop)


class AllocateBucketRangeMockMixin:
    def setUp(self):
        super().setUp()
        self.mock_allocate_bucket_range = patch(
            "experimenter.experiments.models.NimbusExperiment.allocate_bucket_range"
        ).start()
        self.addCleanup(self.mock_allocate_bucket_range.stop)


class MetricsMockMixin:
    def setUp(self):
        super().setUp()
        self.mock_metrics = patch("experimenter.nimbus_ui.new.forms.metrics").start()
        self.addCleanup(self.mock_metrics.stop)


class CancelEmojiTestMixin:
    @parameterized.expand(
        [
            (
                "end_enrollment",
                CancelEndEnrollmentForm,
                NimbusConstants.AlertType.END_ENROLLMENT_REQUEST,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                {
                    "cancel_message": (
                        NimbusUIConstants.CancelRequestMessages.END_ENROLLMENT.value
                    )
                },
            ),
            (
                "end_experiment",
                CancelEndExperimentForm,
                NimbusConstants.AlertType.END_EXPERIMENT_REQUEST,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.COMPLETE,
                {
                    "cancel_message": (
                        NimbusUIConstants.CancelRequestMessages.END_EXPERIMENT.value
                    )
                },
            ),
        ]
    )
    def test_cancel_removes_pending_emoji(
        self, name, form_class, alert_type, status, status_next, data
    ):
        experiment = NimbusExperimentFactory.create(
            status=status,
            status_next=status_next,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=True,
        )

        form = form_class(
            data=data,
            instance=experiment,
            request=self.request,
        )
        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        self.mock_remove_emoji_task.assert_called_once_with(
            experiment.id,
            alert_type,
            SlackConstants.EmojiReaction.PENDING,
        )
        self.mock_emoji_task.assert_called_once_with(
            experiment.id,
            alert_type,
            SlackConstants.EmojiReaction.CANCEL,
        )


class TestNimbusDeliveryCreateForm(RequestFormTestCase):
    def test_valid_form_creates_experiment_with_changelog(self):
        data = {
            "owner": self.user,
            "name": "Test Experiment",
            "hypothesis": "test hypothesis",
            "application": NimbusExperiment.Application.DESKTOP,
        }
        form = NimbusDeliveryCreateForm(data, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.owner, self.user)
        self.assertEqual(experiment.name, "Test Experiment")
        self.assertEqual(experiment.slug, "test-experiment")
        self.assertEqual(experiment.hypothesis, "test hypothesis")
        self.assertEqual(experiment.application, NimbusExperiment.Application.DESKTOP)

        changelog = experiment.changes.get()
        self.assertEqual(changelog.changed_by, self.user)
        self.assertEqual(changelog.message, "dev@example.com created Test Experiment")

    def test_invalid_unsluggable_name(self):
        data = {
            "owner": self.user,
            "name": "$.",
            "hypothesis": "test hypothesis",
            "application": NimbusExperiment.Application.DESKTOP,
        }
        form = NimbusDeliveryCreateForm(data, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors["name"], [NimbusUIConstants.ERROR_NAME_INVALID])

    def test_invalid_duplicate_slug(self):
        NimbusExperimentFactory.create(slug="test-experiment")
        data = {
            "owner": self.user,
            "name": "Test Experiment",
            "hypothesis": "test hypothesis",
            "application": NimbusExperiment.Application.DESKTOP,
        }
        form = NimbusDeliveryCreateForm(data, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors["name"], [NimbusUIConstants.ERROR_SLUG_DUPLICATE])

    def test_form_prefills_the_experiment_hypothesis_placeholder(self):
        form = NimbusDeliveryCreateForm(request=self.request)

        self.assertEqual(
            form.fields["hypothesis"].initial,
            NimbusUIConstants.HYPOTHESIS_PLACEHOLDER,
        )

    def test_invalid_with_placeholder_hypothesis(self):
        data = {
            "owner": self.user,
            "name": "$.",
            "hypothesis": NimbusUIConstants.HYPOTHESIS_PLACEHOLDER,
            "application": NimbusExperiment.Application.DESKTOP,
        }
        form = NimbusDeliveryCreateForm(data, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["hypothesis"], [NimbusUIConstants.ERROR_HYPOTHESIS_PLACEHOLDER]
        )

    def test_form_creates_default_branches(self):
        data = {
            "owner": self.user,
            "name": "Branched Experiment",
            "hypothesis": "test hypothesis",
            "application": NimbusExperiment.Application.DESKTOP,
        }
        form = NimbusDeliveryCreateForm(data, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()

        self.assertEqual(experiment.branches.count(), 2)
        self.assertIsNotNone(experiment.reference_branch)
        self.assertEqual(experiment.reference_branch.name, "Control")

        branch_names = set(experiment.branches.values_list("name", flat=True))
        self.assertIn("Control", branch_names)
        self.assertIn("Treatment A", branch_names)


class TestNimbusRolloutCreateForm(RequestFormTestCase):
    def test_form_creates_rollout(self):
        data = {
            "owner": self.user,
            "name": "Test Rollout",
            "hypothesis": "test hypothesis",
            "application": NimbusExperiment.Application.DESKTOP,
        }
        form = NimbusRolloutCreateForm(data, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        rollout = form.save()

        self.assertTrue(rollout.is_rollout)
        self.assertEqual(rollout.branches.count(), 1)
        self.assertEqual(rollout.reference_branch.name, "Control")

    def test_form_prefills_the_rollout_hypothesis_placeholder(self):
        form = NimbusRolloutCreateForm(request=self.request)

        self.assertEqual(
            form.fields["hypothesis"].initial,
            NimbusUIConstants.ROLLOUT_HYPOTHESIS_PLACEHOLDER,
        )
        self.assertNotEqual(
            NimbusUIConstants.ROLLOUT_HYPOTHESIS_PLACEHOLDER,
            NimbusUIConstants.HYPOTHESIS_PLACEHOLDER,
        )

    def test_invalid_with_placeholder_hypothesis(self):
        data = {
            "owner": self.user,
            "name": "Test Rollout",
            "hypothesis": NimbusUIConstants.ROLLOUT_HYPOTHESIS_PLACEHOLDER,
            "application": NimbusExperiment.Application.DESKTOP,
        }
        form = NimbusRolloutCreateForm(data, request=self.request)

        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["hypothesis"], [NimbusUIConstants.ERROR_HYPOTHESIS_PLACEHOLDER]
        )


class TestNimbusFirefoxLabsCreateForm(RequestFormTestCase):
    def test_form_creates_labs_rollout(self):
        data = {
            "owner": self.user,
            "name": "Test Labs",
            "hypothesis": "test hypothesis",
            "application": NimbusExperiment.Application.DESKTOP,
        }
        form = NimbusFirefoxLabsCreateForm(data, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        labs = form.save()

        self.assertTrue(labs.is_firefox_labs_opt_in)
        self.assertTrue(labs.is_rollout)
        self.assertEqual(labs.branches.count(), 1)
        self.assertEqual(labs.reference_branch.name, "Control")

    def test_form_prefills_the_rollout_hypothesis_placeholder(self):
        form = NimbusFirefoxLabsCreateForm(request=self.request)

        self.assertEqual(
            form.fields["hypothesis"].initial,
            NimbusUIConstants.ROLLOUT_HYPOTHESIS_PLACEHOLDER,
        )

    def test_form_only_offers_applications_supporting_labs(self):
        form = NimbusFirefoxLabsCreateForm(request=self.request)

        self.assertEqual(
            [value for value, _ in form.fields["application"].choices],
            [NimbusExperiment.Application.DESKTOP, NimbusExperiment.Application.FENIX],
        )

    def test_form_rejects_application_without_labs_support(self):
        data = {
            "owner": self.user,
            "name": "Test Labs",
            "hypothesis": "test hypothesis",
            "application": NimbusExperiment.Application.IOS,
        }
        form = NimbusFirefoxLabsCreateForm(data, request=self.request)

        self.assertFalse(form.is_valid())
        self.assertIn("application", form.errors)


class TestNimbusDeliverySidebarCloneForm(RequestFormTestCase):
    def test_valid_clone_form_creates_experiment(self):
        parent_experiment = NimbusExperiment.objects.create(
            owner=self.user,
            name="Original Experiment",
            slug="original-experiment",
            application=NimbusExperiment.Application.DESKTOP,
        )

        data = {
            "owner": self.user,
            "name": "Cloned Experiment",
            "slug": "cloned-experiment",
        }
        form = NimbusDeliverySidebarCloneForm(
            data, instance=parent_experiment, request=self.request
        )
        changelog_message = form.get_changelog_message()
        self.assertEqual(
            changelog_message,
            f"{self.user} cloned this experiment from Original Experiment",
        )

        self.assertTrue(form.is_valid())

        cloned_experiment = form.save()

        self.assertEqual(cloned_experiment.owner, self.user)
        self.assertEqual(cloned_experiment.name, "Cloned Experiment")
        self.assertEqual(cloned_experiment.slug, "cloned-experiment")
        self.assertEqual(
            cloned_experiment.application, NimbusExperiment.Application.DESKTOP
        )

    def test_invalid_unsluggable_name(self):
        parent_experiment = NimbusExperiment.objects.create(
            owner=self.user,
            name="Original Experiment",
            slug="original-experiment",
            application=NimbusExperiment.Application.DESKTOP,
        )

        data = {
            "owner": self.user,
            "name": "$.",
            "slug": "",
        }
        form = NimbusDeliverySidebarCloneForm(
            data, instance=parent_experiment, request=self.request
        )
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors["name"], [NimbusUIConstants.ERROR_NAME_INVALID])

    def test_invalid_duplicate_slug(self):
        NimbusExperiment.objects.create(
            owner=self.user,
            name="Cloned Experiment",
            slug="cloned-experiment",
            application=NimbusExperiment.Application.DESKTOP,
        )

        parent_experiment = NimbusExperiment.objects.create(
            owner=self.user,
            name="Original Experiment",
            slug="original-experiment",
            application=NimbusExperiment.Application.DESKTOP,
        )

        data = {
            "owner": self.user,
            "name": "Cloned Experiment.",
            "slug": "cloned-experiment",
        }
        form = NimbusDeliverySidebarCloneForm(
            data, instance=parent_experiment, request=self.request
        )
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["name"], [NimbusUIConstants.ERROR_NAME_MAPS_TO_EXISTING_SLUG]
        )

    def test_invalid_name_too_long(self):
        parent_experiment = NimbusExperiment.objects.create(
            owner=self.user,
            name="Original Experiment",
            slug="original-experiment",
            application=NimbusExperiment.Application.DESKTOP,
        )

        data = {
            "owner": self.user,
            "name": "a" * (NimbusExperiment.MAX_SLUG_LEN + 1),
            "slug": "",
        }
        form = NimbusDeliverySidebarCloneForm(
            data, instance=parent_experiment, request=self.request
        )
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors["name"], [NimbusUIConstants.ERROR_NAME_TOO_LONG])


class TestNimbusRolloutPromoteToExperimentForm(RequestFormTestCase):
    def test_save_clones_rollout_into_experiment_without_rollout_fields(self):
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            name="Original Rollout",
            application=NimbusExperiment.Application.DESKTOP,
            hypothesis="Rollout hypothesis",
            population_percent=25,
            rollout_plan_name="Gradual",
            rollout_advance_observations="Advance notes",
            rollout_pause_observations="Pause notes",
        )
        NimbusRolloutPhaseFactory.create(experiment=rollout, population_percent=10)
        NimbusRolloutPhaseFactory.create(experiment=rollout, population_percent=50)

        form = NimbusRolloutPromoteToExperimentForm(
            {"owner": self.user, "name": "Promoted Experiment"},
            instance=rollout,
            request=self.request,
        )
        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()

        experiment.refresh_from_db()
        self.assertFalse(experiment.is_rollout)
        self.assertEqual(experiment.slug, "promoted-experiment")
        self.assertEqual(experiment.owner, self.user)
        self.assertEqual(experiment.parent, rollout)
        self.assertEqual(experiment.status, NimbusExperiment.Status.DRAFT)
        self.assertFalse(experiment.rollout_phases.exists())
        self.assertEqual(experiment.rollout_plan_name, "")
        self.assertEqual(experiment.rollout_advance_observations, "")
        self.assertEqual(experiment.rollout_pause_observations, "")
        self.assertEqual(experiment.application, NimbusExperiment.Application.DESKTOP)
        self.assertEqual(experiment.hypothesis, "Rollout hypothesis")
        self.assertEqual(experiment.population_percent, 25)
        self.assertEqual(
            set(experiment.feature_configs.all()), set(rollout.feature_configs.all())
        )
        self.assertEqual(
            set(experiment.branches.values_list("slug", flat=True)),
            set(rollout.branches.values_list("slug", flat=True)),
        )
        self.assertEqual(experiment.reference_branch.slug, rollout.reference_branch.slug)
        self.assertEqual(
            experiment.changes.latest("changed_on").message,
            f"{self.user} promoted this rollout to an experiment",
        )

        rollout.refresh_from_db()
        self.assertTrue(rollout.is_rollout)
        self.assertEqual(rollout.rollout_phases.count(), 2)
        self.assertEqual(rollout.rollout_plan_name, "Gradual")


class TestRolloutOverviewForm(RequestFormTestCase):
    def test_valid_form_saves(self):
        documentation_link = NimbusDocumentationLinkFactory.create()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            documentation_links=[documentation_link],
        )

        form = OverviewCardForm(
            instance=experiment,
            data={
                "name": "new rollout name",
                "hypothesis": "new hypothesis",
                "public_description": "new description",
                "documentation_links-TOTAL_FORMS": "1",
                "documentation_links-INITIAL_FORMS": "1",
                "documentation_links-0-id": documentation_link.id,
                "documentation_links-0-title": (
                    NimbusExperiment.DocumentationLink.DESIGN_DOC.value
                ),
                "documentation_links-0-link": "https://www.example.com",
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()

        self.assertEqual(experiment.name, "new rollout name")
        self.assertEqual(experiment.hypothesis, "new hypothesis")
        self.assertEqual(experiment.public_description, "new description")

        documentation_link = experiment.documentation_links.all().get()
        self.assertEqual(
            documentation_link.title, NimbusExperiment.DocumentationLink.DESIGN_DOC
        )
        self.assertEqual(documentation_link.link, "https://www.example.com")
        self.assertEqual(
            form.get_changelog_message(),
            f"{self.request.user} updated rollouts overview",
        )

    def test_invalid_documentation_link_url_does_not_block_save(self):
        documentation_link = NimbusDocumentationLinkFactory.create()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            documentation_links=[documentation_link],
        )

        form = OverviewCardForm(
            instance=experiment,
            data={
                "name": "new rollout name",
                "hypothesis": "new hypothesis",
                "public_description": "new description",
                "documentation_links-TOTAL_FORMS": "1",
                "documentation_links-INITIAL_FORMS": "1",
                "documentation_links-0-id": documentation_link.id,
                "documentation_links-0-title": (
                    NimbusExperiment.DocumentationLink.DESIGN_DOC.value
                ),
                "documentation_links-0-link": "not-a-valid-url",
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(
            experiment.documentation_links.all().get().link, "not-a-valid-url"
        )

    def test_name_field_is_required(self):
        form_data = {
            "name": "",
            "hypothesis": "new hypothesis",
            "public_description": "new description",
            "application": NimbusExperiment.Application.DESKTOP,
            "documentation_links-TOTAL_FORMS": "0",
            "documentation_links-INITIAL_FORMS": "0",
        }

        form = OverviewCardForm(data=form_data)

        self.assertFalse(form.is_valid())
        self.assertIn("name", form.errors)


class TestDocumentationLinkCreateForm(RequestFormTestCase):
    def test_valid_form_adds_documentation_link(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            documentation_links=[],
        )

        form = DocumentationLinkCreateForm(
            instance=experiment,
            data={
                "name": "new name",
                "hypothesis": "new hypothesis",
                "public_description": "new description",
                "application": experiment.application,
                "documentation_links-TOTAL_FORMS": "0",
                "documentation_links-INITIAL_FORMS": "0",
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()

        self.assertEqual(experiment.documentation_links.all().count(), 1)
        self.assertEqual(
            form.get_changelog_message(),
            f"{self.request.user} added a documentation link",
        )


class TestDocumentationLinkDeleteForm(RequestFormTestCase):
    def test_valid_form_deletes_documentation_link(self):
        documentation_link = NimbusDocumentationLinkFactory.create()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            documentation_links=[documentation_link],
        )

        form = DocumentationLinkDeleteForm(
            instance=experiment,
            data={
                "name": "new name",
                "hypothesis": "new hypothesis",
                "public_description": "new description",
                "application": experiment.application,
                "documentation_links-TOTAL_FORMS": "1",
                "documentation_links-INITIAL_FORMS": "1",
                "documentation_links-0-id": documentation_link.id,
                "documentation_links-0-title": (
                    NimbusExperiment.DocumentationLink.DESIGN_DOC.value
                ),
                "documentation_links-0-link": "https://www.example.com",
                "link_id": documentation_link.id,
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()

        self.assertEqual(experiment.documentation_links.all().count(), 0)
        self.assertEqual(
            form.get_changelog_message(),
            f"{self.request.user} deleted a documentation link",
        )


class TestRolloutRisksForm(RequestFormTestCase):
    def test_valid_form_saves(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            risk_brand=False,
            risk_message=False,
            risk_revenue=False,
            risk_partner_related=False,
            risk_ai=False,
        )
        form = RisksCardForm(
            instance=experiment,
            data={
                "risk_brand": True,
                "risk_message": True,
                "risk_revenue": True,
                "risk_partner_related": True,
                "risk_ai": True,
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()

        self.assertTrue(experiment.risk_brand)
        self.assertTrue(experiment.risk_message)
        self.assertTrue(experiment.risk_revenue)
        self.assertTrue(experiment.risk_partner_related)
        self.assertTrue(experiment.risk_ai)
        self.assertEqual(
            form.get_changelog_message(), f"{self.request.user} updated rollout risks"
        )


@mock_valid_outcomes
@mock_nimbus_metrics
class TestAnalysisCardFormBeforeHighwind(RequestFormTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Outcomes.clear_cache()
        Segments.clear_cache()

    def setUp(self):
        super().setUp()
        NimbusMetrics.clear_cache()
        self.addCleanup(NimbusMetrics.clear_cache)

    def experiment(self):
        return NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            outcomes=[],
            metrics=[],
            segments=[],
        )

    def test_the_outcomes_are_jetstreams(self):
        form = AnalysisCardForm(instance=self.experiment(), request=self.request)
        offered = dict(form.fields["outcomes"].choices)

        jetstream = Outcomes.by_application(NimbusExperiment.Application.DESKTOP)
        self.assertEqual(sorted(offered), sorted(o.slug for o in jetstream))

    def test_there_is_nothing_to_say_about_metrics(self):
        form = AnalysisCardForm(instance=self.experiment(), request=self.request)

        self.assertNotIn("metrics", form.fields)
        self.assertEqual(form.guardrails, [])

    def test_a_jetstream_outcome_saves(self):
        jetstream = Outcomes.by_application(NimbusExperiment.Application.DESKTOP)[0]
        form = AnalysisCardForm(
            data={"outcomes": [jetstream.slug], "segments": []},
            instance=self.experiment(),
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().outcomes, [jetstream.slug])


@mock_nimbus_metrics
class TestAnalysisCardForm(RequestFormTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Segments.clear_cache()

    def setUp(self):
        super().setUp()
        NimbusMetrics.clear_cache()
        self.addCleanup(NimbusMetrics.clear_cache)
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.HIGHWIND_ANALYSIS.name, value=True
        )

    def experiment(self, **kwargs):
        return NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            **{"outcomes": [], "metrics": [], "segments": [], **kwargs},
        )

    def form(self, experiment, **data):
        return AnalysisCardForm(data=data, instance=experiment, request=self.request)

    def test_valid_form_saves_and_creates_chanelog(self):
        experiment = self.experiment()
        existing_changes = list(experiment.changes.values_list("id", flat=True))
        segment = Segments.by_application(
            NimbusExperiment.Application.DESKTOP, mock_get_segments()
        )[0]

        form = self.form(
            experiment,
            outcomes=["onboarding"],
            metrics=["uri_count"],
            segments=[segment.slug],
        )
        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()

        self.assertEqual(experiment.outcomes, ["onboarding"])
        self.assertEqual(experiment.segments, [segment.slug])
        self.assertIn("uri_count", experiment.metrics)

        changelog = experiment.changes.exclude(id__in=existing_changes).get()
        self.assertEqual(changelog.changed_by, self.user)
        self.assertEqual(changelog.message, "dev@example.com updated analysis")

    def test_the_guardrails_are_shown_rather_than_chosen(self):
        form = self.form(self.experiment())

        self.assertEqual(
            [metric.slug for metric in form.guardrails],
            ["active_hours", "days_of_use"],
        )
        self.assertNotIn("active_hours", dict(form.fields["metrics"].choices))

    def test_every_other_catalog_metric_can_be_chosen(self):
        form = self.form(self.experiment())

        self.assertEqual(
            sorted(dict(form.fields["metrics"].choices)),
            [
                "ad_click_rate",
                "ad_clicks",
                "first_run_retention",
                "is_pinned",
                "search_count",
                "uri_count",
            ],
        )

    def test_an_outcome_is_named_the_way_jetstream_names_it(self):
        form = self.form(self.experiment())
        offered = dict(form.fields["outcomes"].choices)

        self.assertEqual(offered["search"], "Search")

    def test_an_outcome_with_no_title_anywhere_reads_from_its_slug(self):
        form = self.form(self.experiment(outcomes=["a_retired_outcome"]))
        offered = dict(form.fields["outcomes"].choices)

        self.assertEqual(offered["a_retired_outcome"], "A Retired Outcome")

    def test_a_metric_says_which_outcomes_cover_it(self):
        form = self.form(self.experiment())

        self.assertEqual(form.metric_outcomes["search_count"], ["search"])
        self.assertEqual(form.metric_outcomes["uri_count"], [])

    def test_choosing_an_outcome_brings_its_metrics(self):
        form = self.form(self.experiment(), outcomes=["search"], metrics=[])
        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()

        self.assertEqual(experiment.outcomes, ["search"])
        self.assertEqual(experiment.metrics, ["ad_clicks", "search_count"])

    def test_unchecking_every_metric_an_outcome_covers_drops_the_outcome(self):
        experiment = self.experiment(
            outcomes=["search"], metrics=["ad_clicks", "search_count"]
        )

        form = self.form(experiment, outcomes=["search"], metrics=["uri_count"])
        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()

        self.assertEqual(experiment.outcomes, [])
        self.assertEqual(experiment.metrics, ["uri_count"])

    def test_unchecking_one_of_an_outcomes_metrics_keeps_the_outcome(self):
        experiment = self.experiment(
            outcomes=["search"], metrics=["ad_clicks", "search_count"]
        )

        form = self.form(experiment, outcomes=["search"], metrics=["search_count"])
        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()

        self.assertEqual(experiment.outcomes, ["search"])
        self.assertEqual(experiment.metrics, ["search_count"])

    def test_removing_an_outcome_keeps_what_is_still_checked(self):
        experiment = self.experiment(
            outcomes=["search"], metrics=["ad_clicks", "search_count"]
        )

        form = self.form(experiment, outcomes=[], metrics=["ad_clicks"])
        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()

        self.assertEqual(experiment.outcomes, [])
        self.assertEqual(experiment.metrics, ["ad_clicks"])

    def test_an_outcome_chosen_before_nimbus_held_it_is_still_offered(self):
        experiment = self.experiment(outcomes=["newtab_do_no_harm"])

        form = self.form(experiment, outcomes=["newtab_do_no_harm"], metrics=[])

        self.assertIn("newtab_do_no_harm", dict(form.fields["outcomes"].choices))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().outcomes, ["newtab_do_no_harm"])

    def test_a_metric_the_catalog_no_longer_has_stays_checked(self):
        experiment = self.experiment(metrics=["a_retired_metric"])

        form = self.form(experiment, metrics=["a_retired_metric"])

        self.assertIn("a_retired_metric", dict(form.fields["metrics"].choices))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().metrics, ["a_retired_metric"])

    def test_invalid_form_with_wrong_application_outcomes_and_segments(self):
        experiment = self.experiment()
        segment = Segments.by_application(
            NimbusExperiment.Application.FENIX, mock_get_segments()
        )[0]

        form = self.form(experiment, outcomes=["not-an-outcome"], segments=[segment.slug])

        self.assertFalse(form.is_valid(), form.errors)
        self.assertIn("outcomes", form.errors)
        self.assertIn("segments", form.errors)

    def test_a_metric_outside_the_catalog_is_rejected(self):
        form = self.form(self.experiment(), metrics=["not-a-metric"])

        self.assertFalse(form.is_valid(), form.errors)
        self.assertIn("metrics", form.errors)


class TestExperimentPlanCardForm(RequestFormTestCase):
    def create_experiment(self, **experiment_kwargs):
        return NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=False,
            **experiment_kwargs,
        )

    def test_saves_enrollment_length_and_clients(self):
        experiment = self.create_experiment()
        form = ExperimentPlanCardForm(
            instance=experiment,
            data={
                "proposed_enrollment": "10",
                "proposed_duration": "30",
                "population_percent": "12.5",
                "total_enrolled_clients": "5000",
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()

        self.assertEqual(experiment.proposed_enrollment, 10)
        self.assertEqual(experiment.proposed_duration, 30)
        self.assertEqual(experiment.population_percent, Decimal("12.5"))
        self.assertEqual(experiment.total_enrolled_clients, 5000)
        self.assertEqual(
            form.get_changelog_message(), f"{self.request.user} updated experiment plan"
        )

    def test_blank_fields_are_required(self):
        experiment = self.create_experiment()
        form = ExperimentPlanCardForm(instance=experiment, data={}, request=self.request)

        self.assertFalse(form.is_valid())
        self.assertEqual(
            set(form.errors),
            {
                "proposed_enrollment",
                "proposed_duration",
                "population_percent",
                "total_enrolled_clients",
            },
        )

    def test_negative_days_are_invalid(self):
        experiment = self.create_experiment()
        form = ExperimentPlanCardForm(
            instance=experiment,
            data={
                "proposed_enrollment": "-1",
                "proposed_duration": "-1",
                "population_percent": "0",
                "total_enrolled_clients": "0",
            },
            request=self.request,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("proposed_enrollment", form.errors)
        self.assertIn("proposed_duration", form.errors)

    def test_length_above_max_is_invalid(self):
        experiment = self.create_experiment()
        form = ExperimentPlanCardForm(
            instance=experiment,
            data={
                "proposed_enrollment": "7",
                "proposed_duration": str(NimbusConstants.MAX_DURATION + 1),
                "population_percent": "0",
                "total_enrolled_clients": "0",
            },
            request=self.request,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("proposed_duration", form.errors)


class TestRolloutAudienceForm(RequestFormTestCase):
    def test_multi_select_fields_show_all_when_nothing_selected(self):
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
        )

        form = AudienceCardForm(instance=experiment, request=self.request)

        self.assertEqual(form.fields["locales"].widget.attrs["title"], "All Locales")
        self.assertEqual(form.fields["languages"].widget.attrs["title"], "All Languages")
        self.assertEqual(form.fields["countries"].widget.attrs["title"], "All Countries")

    def _audience_data(self, **overrides):
        data = {
            "channel": NimbusExperiment.Channel.BETA,
            "channels": [NimbusExperiment.Channel.BETA],
            "countries": [],
            "exclude_countries": False,
            "exclude_languages": False,
            "exclude_locales": False,
            "excluded_experiments_branches": [],
            "firefox_max_version": NimbusExperiment.Version.FIREFOX_84,
            "firefox_min_version": NimbusExperiment.Version.FIREFOX_83,
            "is_first_run": False,
            "is_sticky": False,
            "languages": [],
            "locales": [],
            "localizations": "",
            "required_experiments_branches": [],
            "targeting_config_slug": NimbusExperiment.TargetingConfig.NO_TARGETING,
        }
        data.update(overrides)
        return data

    def test_valid_form_saves_desktop(self):
        country = CountryFactory.create()
        locale = LocaleFactory.create()
        language = LanguageFactory.create()
        excluded = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        required = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            countries=[],
            locales=[],
            languages=[],
        )

        form = AudienceCardForm(
            instance=experiment,
            data=self._audience_data(
                channels=[
                    NimbusExperiment.Channel.NIGHTLY,
                    NimbusExperiment.Channel.BETA,
                ],
                countries=[country.id],
                exclude_countries=True,
                exclude_languages=True,
                exclude_locales=True,
                excluded_experiments_branches=[f"{excluded.slug}:control"],
                is_first_run=True,
                is_sticky=True,
                languages=[language.id],
                locales=[locale.id],
                newtab_addon_min_version="153.3.20260605.21338",
                required_experiments_branches=[f"{required.slug}:None"],
                targeting_config_slug=NimbusExperiment.TargetingConfig.FIRST_RUN,
            ),
            request=self.request,
        )

        self.assertIn(
            form.format_branch_choice(excluded.slug, excluded.name, None),
            form.fields["excluded_experiments_branches"].choices,
        )
        self.assertIn(
            form.format_branch_choice(excluded.slug, excluded.name, "control"),
            form.fields["excluded_experiments_branches"].choices,
        )
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()

        self.assertEqual(
            set(experiment.channels),
            {NimbusExperiment.Channel.NIGHTLY, NimbusExperiment.Channel.BETA},
        )
        self.assertEqual(list(experiment.countries.all()), [country])
        self.assertEqual(list(experiment.locales.all()), [locale])
        self.assertEqual(list(experiment.languages.all()), [language])
        self.assertTrue(experiment.exclude_countries)
        self.assertTrue(experiment.exclude_locales)
        self.assertTrue(experiment.exclude_languages)
        self.assertTrue(experiment.is_first_run)
        self.assertTrue(experiment.is_sticky)
        self.assertEqual(experiment.newtab_addon_min_version, "153.3.20260605.21338")
        self.assertTrue(
            NimbusExperimentBranchThroughExcluded.objects.filter(
                parent_experiment=experiment,
                child_experiment=excluded,
                branch_slug="control",
            ).exists()
        )
        self.assertTrue(
            NimbusExperimentBranchThroughRequired.objects.filter(
                parent_experiment=experiment,
                child_experiment=required,
                branch_slug=None,
            ).exists()
        )
        self.assertEqual(
            form.get_changelog_message(), f"{self.request.user} updated audience"
        )

    @mock_valid_addon_versions
    def test_newtab_addon_min_version_choices_are_newest_first(self):
        Addons.clear_cache()
        self.addCleanup(Addons.clear_cache)
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.BETA],
        )

        form = AudienceCardForm(instance=experiment, request=self.request)

        self.assertEqual(
            form.fields["newtab_addon_min_version"].choices,
            [
                (
                    NimbusExperiment.Version.NO_VERSION.value,
                    NimbusExperiment.Version.NO_VERSION.label,
                ),
                ("158.0.20260913.220257", "158.0.20260913.220257"),
                ("145.0.20250919.173227", "145.0.20250919.173227"),
            ],
        )

    @parameterized.expand([("",), ("158.0.20260913.220257",)])
    @mock_valid_addon_versions
    def test_newtab_addon_min_version_accepts_known_version(self, version):
        Addons.clear_cache()
        self.addCleanup(Addons.clear_cache)
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.BETA],
        )

        form = AudienceCardForm(
            instance=experiment,
            data=self._audience_data(newtab_addon_min_version=version),
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().newtab_addon_min_version, version)

    def test_saves_localization_fields(self):
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.BETA],
            is_localized=False,
            localizations="",
        )

        form = AudienceCardForm(
            instance=experiment,
            data=self._audience_data(
                is_localized=True,
                localizations='{"en-US": {}}',
            ),
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        experiment.refresh_from_db()

        self.assertTrue(experiment.is_localized)
        self.assertEqual(experiment.localizations, '{"en-US": {}}')

    def test_clears_release_date_when_not_first_run(self):
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.FENIX,
            channel=NimbusExperiment.Channel.BETA,
            is_first_run=True,
            proposed_release_date=datetime.date(2026, 10, 1),
        )

        form = AudienceCardForm(
            instance=experiment,
            data=self._audience_data(
                is_first_run=False,
                proposed_release_date="2026-10-01",
            ),
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        experiment.refresh_from_db()

        self.assertFalse(experiment.is_first_run)
        self.assertIsNone(experiment.proposed_release_date)

    def test_check_rollout_dirty_does_not_set_flag_for_non_rollout(self):
        experiment = NimbusExperimentFactory.create(
            is_rollout=False,
            population_percent=5,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.BETA],
        )

        form = AudienceCardForm(
            instance=experiment,
            data=self._audience_data(population_percent=10),
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        updated_experiment = form.save()
        updated_experiment.refresh_from_db()

        self.assertFalse(updated_experiment.is_rollout_dirty)

    def test_targeting_config_choices_pin_no_targeting_then_sort(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )

        form = AudienceCardForm(instance=experiment, request=self.request)

        actual_choices = form.fields["targeting_config_slug"].choices
        application = NimbusExperiment.Application(experiment.application)
        expected_remaining_choices = sorted(
            [
                (targeting.slug, f"{targeting.name} - {targeting.description}")
                for targeting in NimbusTargetingConfig.targeting_configs
                if application.name in targeting.application_choice_names
                and targeting.slug != NimbusExperiment.TargetingConfig.NO_TARGETING
            ],
            key=lambda choice: choice[1].lower(),
        )

        self.assertEqual(
            actual_choices[0][0], NimbusExperiment.TargetingConfig.NO_TARGETING
        )
        self.assertEqual(actual_choices[1:], expected_remaining_choices)

    def test_initial_experiment_branch_choices_include_existing_relations(self):
        required = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        excluded = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            required_experiments_branches=[required],
            excluded_experiments_branches=[excluded],
        )

        form = AudienceCardForm(instance=experiment, request=self.request)

        self.assertEqual(
            form.initial["required_experiments_branches"],
            [f"{required.slug}:{required.reference_branch.slug}"],
        )
        self.assertEqual(
            form.initial["excluded_experiments_branches"],
            [f"{excluded.slug}:{excluded.reference_branch.slug}"],
        )


class TestNimbusBranchFeatureValueForm(RequestFormTestCase):
    def test_initial_value_empty_when_instance_value_is_none_or_empty_dict(self):
        instance_none = NimbusBranchFeatureValue(value=None)
        form_none = NimbusBranchFeatureValueForm(instance=instance_none)
        self.assertEqual(form_none.fields["value"].initial, "")

        instance_empty = NimbusBranchFeatureValue(value={})
        form_empty = NimbusBranchFeatureValueForm(instance=instance_empty)
        self.assertEqual(form_empty.fields["value"].initial, "")

    def test_initial_value_not_overridden_for_existing_value(self):
        instance = NimbusBranchFeatureValue(value={"foo": "bar"})
        form = NimbusBranchFeatureValueForm(instance=instance)
        self.assertIsNone(form.fields["value"].initial)

    def test_clean_value_defaults_empty_value_to_json_object(self):
        form = NimbusBranchFeatureValueForm(data={"value": ""})

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["value"], "{}")

    def test_clean_value_preserves_non_empty_value(self):
        form = NimbusBranchFeatureValueForm(data={"value": '{"enabled": true}'})

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["value"], '{"enabled": true}')

    def test_schemas(self):
        feature_with_schema = NimbusFeatureConfigFactory.create(
            name="with-schema",
            application=NimbusExperiment.Application.IOS,
            schemas=[NimbusVersionedSchemaFactory.build(version=None)],
        )

        feature_without_schema = NimbusFeatureConfigFactory.create(
            name="without-schema",
            application=NimbusExperiment.Application.IOS,
            schemas=[
                NimbusVersionedSchemaFactory.build(version=None, schema=None),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.IOS,
            feature_configs=[feature_with_schema, feature_without_schema],
        )

        forms = {
            fv.feature_config.slug: NimbusBranchFeatureValueForm(instance=fv)
            for fv in experiment.reference_branch.feature_values.all()
        }

        self.assertEqual(
            forms["with-schema"].fields["value"].widget.attrs["data-experiment-slug"],
            experiment.slug,
        )
        self.assertEqual(
            forms["with-schema"].fields["value"].widget.attrs["data-feature-slug"],
            feature_with_schema.slug,
        )
        self.assertEqual(
            json.loads(forms["with-schema"].fields["value"].widget.attrs["data-schema"]),
            {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "description": (
                    "Fake schema that matches NimbusBranchFactory feature_value factory"
                ),
                "type": "object",
                "patternProperties": {"^.*$": {"type": "string"}},
                "additionalProperties": False,
            },
        )
        self.assertNotIn(
            "data-schema", forms["without-schema"].fields["value"].widget.attrs
        )


class TestRolloutFeaturesForm(RequestFormTestCase):
    def test_feature_configs_swaps_only_the_config_body(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )

        form = RolloutFeaturesForm(instance=experiment, request=self.request)
        attrs = form.fields["feature_configs"].widget.attrs

        self.assertEqual(attrs["hx-trigger"], "change")
        self.assertEqual(attrs["hx-select"], "#rollout-features-config-body")
        self.assertEqual(attrs["hx-target"], "#rollout-features-config-body")
        self.assertEqual(attrs["hx-swap"], "outerHTML")

    def test_feature_config_choices_use_name_and_description(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            name="Rollout feature",
            description="Rollout feature description",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature_config],
        )

        form = RolloutFeaturesForm(instance=experiment, request=self.request)
        rendered_field = str(form["feature_configs"])

        self.assertIn("Rollout feature", rendered_field)
        self.assertIn('data-subtext="Rollout feature description"', rendered_field)

    def test_form_filters_feature_configs_by_application(self):
        desktop_feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="desktop-rollout-feature",
        )
        # Add a feature config for a different application to verify that the form
        # filters it out
        NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.IOS,
            slug="ios-rollout-feature",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[desktop_feature],
        )

        form = RolloutFeaturesForm(instance=experiment, request=self.request)

        self.assertIn(desktop_feature, form.fields["feature_configs"].queryset)
        self.assertTrue(
            all(
                feature_config.application == NimbusExperiment.Application.DESKTOP
                for feature_config in form.fields["feature_configs"].queryset
            )
        )

    def test_selected_feature_without_value_gets_temporary_form(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="rollout-feature-preview",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[],
        )

        form = RolloutFeaturesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config.id],
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "branch-feature-value-MIN_NUM_FORMS": "0",
                "branch-feature-value-MAX_NUM_FORMS": "1000",
            },
            request=self.request,
        )

        self.assertEqual(len(form.branch_feature_values.forms), 1)
        feature_value_form = form.branch_feature_values.forms[0]
        self.assertEqual(feature_value_form.instance.feature_config, feature_config)
        self.assertEqual(feature_value_form["value"].value(), "{}")
        self.assertEqual(experiment.feature_configs.count(), 0)

    def test_selected_feature_without_value_gets_schema_for_autocomplete(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="rollout-feature-autocomplete",
            schemas=[NimbusVersionedSchemaFactory.build(version=None)],
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[],
        )

        form = RolloutFeaturesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config.id],
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "branch-feature-value-MIN_NUM_FORMS": "0",
                "branch-feature-value-MAX_NUM_FORMS": "1000",
            },
            request=self.request,
        )

        feature_value_form = form.branch_feature_values.forms[0]
        schema = feature_config.schemas.get(version=None)
        self.assertEqual(
            json.loads(feature_value_form.fields["value"].widget.attrs["data-schema"]),
            json.loads(schema.schema),
        )

    def test_temporary_feature_value_form_saves_typed_value(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="rollout-feature-preview-save",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[],
        )

        form = RolloutFeaturesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config.id],
                "branch-feature-value-TOTAL_FORMS": "1",
                "branch-feature-value-INITIAL_FORMS": "0",
                "branch-feature-value-MIN_NUM_FORMS": "0",
                "branch-feature-value-MAX_NUM_FORMS": "1000",
                "branch-feature-value-0-feature_config": feature_config.id,
                "branch-feature-value-0-value": '{"enabled": true}',
                "rollout-screenshots-TOTAL_FORMS": "0",
                "rollout-screenshots-INITIAL_FORMS": "0",
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()
        experiment.refresh_from_db()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature_config
        )
        self.assertEqual(feature_value.value, '{"enabled": true}')

    def test_selected_feature_without_submitted_value_saves_default_value(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="rollout-feature-default-value",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[],
        )

        form = RolloutFeaturesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config.id],
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "branch-feature-value-MIN_NUM_FORMS": "0",
                "branch-feature-value-MAX_NUM_FORMS": "1000",
                "rollout-screenshots-TOTAL_FORMS": "0",
                "rollout-screenshots-INITIAL_FORMS": "0",
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.branch_feature_values.save = lambda: None
        experiment = form.save()
        experiment.refresh_from_db()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature_config
        )
        self.assertEqual(feature_value.value, "{}")

    def test_form_reports_branch_feature_value_errors(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="rollout-feature-invalid",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature_config],
        )
        experiment.reference_branch.screenshots.all().delete()

        form = RolloutFeaturesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config.id],
                "branch-feature-value-TOTAL_FORMS": "1",
                "branch-feature-value-INITIAL_FORMS": "1",
                "branch-feature-value-MIN_NUM_FORMS": "0",
                "branch-feature-value-MAX_NUM_FORMS": "1000",
                "branch-feature-value-0-feature_config": feature_config.id,
                "branch-feature-value-0-value": "{}",
                "rollout-screenshots-TOTAL_FORMS": "0",
                "rollout-screenshots-INITIAL_FORMS": "0",
                "rollout-screenshots-MIN_NUM_FORMS": "0",
                "rollout-screenshots-MAX_NUM_FORMS": "1000",
            },
            request=self.request,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("branch_feature_values", form.errors)
        self.assertEqual(
            form.errors["branch_feature_values"],
            [
                {
                    "id": ["This field is required."],
                    "__all__": [
                        "Constraint “unique_with_branch_and_feature” is violated."
                    ],
                }
            ],
        )

    def test_form_saves_new_reference_branch_feature_values(self):
        feature_config1 = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="rollout-feature-1",
        )
        feature_config2 = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="rollout-feature-2",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[],
        )

        form = RolloutFeaturesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config1.id, feature_config2.id],
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "branch-feature-value-MIN_NUM_FORMS": "0",
                "branch-feature-value-MAX_NUM_FORMS": "1000",
                "rollout-screenshots-TOTAL_FORMS": "0",
                "rollout-screenshots-INITIAL_FORMS": "0",
                "rollout-screenshots-MIN_NUM_FORMS": "0",
                "rollout-screenshots-MAX_NUM_FORMS": "1000",
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()
        experiment.refresh_from_db()

        self.assertEqual(
            set(experiment.feature_configs.all()), {feature_config1, feature_config2}
        )
        self.assertEqual(
            set(
                experiment.reference_branch.feature_values.values_list(
                    "feature_config", flat=True
                )
            ),
            {feature_config1.id, feature_config2.id},
        )
        self.assertEqual(
            experiment.changes.latest("changed_on").message,
            f"{self.user} updated rollout features",
        )

    def test_form_deletes_removed_reference_branch_feature_values(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="rollout-feature-delete",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature_config],
        )

        reference_feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature_config
        )

        form = RolloutFeaturesForm(
            instance=experiment,
            data={
                "feature_configs": [],
                "branch-feature-value-TOTAL_FORMS": "1",
                "branch-feature-value-INITIAL_FORMS": "1",
                "branch-feature-value-MIN_NUM_FORMS": "0",
                "branch-feature-value-MAX_NUM_FORMS": "1000",
                "branch-feature-value-0-id": reference_feature_value.id,
                "branch-feature-value-0-feature_config": feature_config.id,
                "branch-feature-value-0-value": reference_feature_value.value,
                "rollout-screenshots-TOTAL_FORMS": "0",
                "rollout-screenshots-INITIAL_FORMS": "0",
                "rollout-screenshots-MIN_NUM_FORMS": "0",
                "rollout-screenshots-MAX_NUM_FORMS": "1000",
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()
        experiment.refresh_from_db()

        self.assertEqual(experiment.feature_configs.count(), 0)
        self.assertFalse(
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config
            ).exists()
        )
        self.assertEqual(
            experiment.changes.latest("changed_on").message,
            f"{self.user} updated rollout features",
        )

    def test_form_uploads_rollout_screenshots_to_reference_branch(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[],
        )
        experiment.reference_branch.screenshots.all().delete()

        image = NimbusBranchScreenshotFactory.build().image
        form = RolloutFeaturesForm(
            instance=experiment,
            data={
                "feature_configs": [],
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "branch-feature-value-MIN_NUM_FORMS": "0",
                "branch-feature-value-MAX_NUM_FORMS": "1000",
                "rollout-screenshots-TOTAL_FORMS": "1",
                "rollout-screenshots-INITIAL_FORMS": "0",
                "rollout-screenshots-MIN_NUM_FORMS": "0",
                "rollout-screenshots-MAX_NUM_FORMS": "1000",
                "rollout-screenshots-0-description": "Test description",
            },
            files={"rollout-screenshots-0-image": image},
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()
        experiment.refresh_from_db()

        screenshots = experiment.reference_branch.screenshots.all()
        self.assertEqual(screenshots.count(), 1)
        self.assertTrue(screenshots.first().image)
        self.assertEqual(screenshots.first().description, "Test description")

    def test_form_supports_multiple_rollout_screenshots(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[],
        )
        experiment.reference_branch.screenshots.all().delete()

        first_image = NimbusBranchScreenshotFactory.build().image
        second_image = NimbusBranchScreenshotFactory.build().image
        form = RolloutFeaturesForm(
            instance=experiment,
            data={
                "feature_configs": [],
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "branch-feature-value-MIN_NUM_FORMS": "0",
                "branch-feature-value-MAX_NUM_FORMS": "1000",
                "rollout-screenshots-TOTAL_FORMS": "2",
                "rollout-screenshots-INITIAL_FORMS": "0",
                "rollout-screenshots-MIN_NUM_FORMS": "0",
                "rollout-screenshots-MAX_NUM_FORMS": "1000",
                "rollout-screenshots-0-description": "First",
                "rollout-screenshots-1-description": "Second",
            },
            files={
                "rollout-screenshots-0-image": first_image,
                "rollout-screenshots-1-image": second_image,
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()
        experiment.refresh_from_db()

        self.assertEqual(experiment.reference_branch.screenshots.count(), 2)

    def test_form_reports_rollout_screenshot_errors(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[],
        )
        experiment.reference_branch.screenshots.all().delete()

        form = RolloutFeaturesForm(
            instance=experiment,
            data={
                "feature_configs": [],
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "branch-feature-value-MIN_NUM_FORMS": "0",
                "branch-feature-value-MAX_NUM_FORMS": "1000",
                "rollout-screenshots-TOTAL_FORMS": "1",
                "rollout-screenshots-INITIAL_FORMS": "0",
                "rollout-screenshots-MIN_NUM_FORMS": "0",
                "rollout-screenshots-MAX_NUM_FORMS": "1000",
                "rollout-screenshots-0-description": "Not a real image",
            },
            files={
                "rollout-screenshots-0-image": SimpleUploadedFile(
                    "bad.png", b"this is not an image", content_type="image/png"
                )
            },
            request=self.request,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("rollout_screenshots", form.errors)


class TestRolloutScreenshotCreateForm(RequestFormTestCase):
    def test_form_creates_empty_screenshot_and_logs_change(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment.reference_branch.screenshots.all().delete()

        form = RolloutScreenshotCreateForm(
            instance=experiment,
            data={
                "feature_configs": [],
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "branch-feature-value-MIN_NUM_FORMS": "0",
                "branch-feature-value-MAX_NUM_FORMS": "1000",
                "rollout-screenshots-TOTAL_FORMS": "0",
                "rollout-screenshots-INITIAL_FORMS": "0",
                "rollout-screenshots-MIN_NUM_FORMS": "0",
                "rollout-screenshots-MAX_NUM_FORMS": "1000",
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        self.assertEqual(experiment.reference_branch.screenshots.count(), 1)
        self.assertEqual(
            experiment.changes.latest("changed_on").message,
            f"{self.user} added a rollout screenshot",
        )


class TestRolloutScreenshotDeleteForm(RequestFormTestCase):
    def test_form_deletes_screenshot_and_logs_change(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment.reference_branch.screenshots.all().delete()
        screenshot = NimbusBranchScreenshotFactory.create(
            branch=experiment.reference_branch
        )

        form = RolloutScreenshotDeleteForm(
            instance=experiment,
            data={
                "screenshot_id": screenshot.id,
                "feature_configs": [],
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "branch-feature-value-MIN_NUM_FORMS": "0",
                "branch-feature-value-MAX_NUM_FORMS": "1000",
                "rollout-screenshots-TOTAL_FORMS": "1",
                "rollout-screenshots-INITIAL_FORMS": "1",
                "rollout-screenshots-MIN_NUM_FORMS": "0",
                "rollout-screenshots-MAX_NUM_FORMS": "1000",
                "rollout-screenshots-0-id": screenshot.id,
                "rollout-screenshots-0-description": screenshot.description,
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        self.assertEqual(experiment.reference_branch.screenshots.count(), 0)
        self.assertEqual(
            experiment.changes.latest("changed_on").message,
            f"{self.user} removed a rollout screenshot",
        )


class TestRolloutQAStatusForm(RequestFormTestCase):
    def test_form_updates_qa_fields_and_qa_run_date(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            qa_status=NimbusExperiment.QAStatus.NOT_SET,
            qa_run_date=None,
        )
        data = {
            "qa_status": NimbusExperiment.QAStatus.SELF_GREEN,
            "qa_comment": "QA completed",
            "qa_run_test_plan_url": "https://www.example.com/test-plan",
            "qa_run_testrail_url": "https://www.example.com/testrail",
        }
        form = QAStatusCardForm(data, request=self.request, instance=experiment)

        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()

        self.assertEqual(experiment.qa_status, NimbusExperiment.QAStatus.SELF_GREEN)
        self.assertEqual(experiment.qa_run_date, timezone.now().date())
        self.assertEqual(experiment.qa_comment, "QA completed")
        self.assertEqual(
            experiment.qa_run_test_plan_url, "https://www.example.com/test-plan"
        )
        self.assertEqual(
            experiment.qa_run_testrail_url, "https://www.example.com/testrail"
        )
        self.assertEqual(form.get_changelog_message(), f"{self.request.user} updated QA")

    def test_form_does_not_update_qa_run_date_when_changing_to_not_set(self):
        old_date = datetime.date(2024, 1, 1)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            qa_status=NimbusExperiment.QAStatus.SELF_GREEN,
            qa_run_date=old_date,
        )
        data = {
            "qa_status": NimbusExperiment.QAStatus.NOT_SET,
            "qa_comment": "",
            "qa_run_test_plan_url": "",
            "qa_run_testrail_url": "",
        }
        form = QAStatusCardForm(data, request=self.request, instance=experiment)

        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()

        self.assertEqual(experiment.qa_status, NimbusExperiment.QAStatus.NOT_SET)
        self.assertEqual(experiment.qa_run_date, old_date)


class TestSelectedFirstMixin(TestCase):
    def test_selected_options_appear_first(self):
        LocaleFactory.create(code="en-US", name="English (US)")
        LocaleFactory.create(code="de-DE", name="German (Germany)")
        locale1 = LocaleFactory.create(code="fr-FR", name="French (France)")
        locale2 = LocaleFactory.create(code="es-ES", name="Spanish (Spain)")

        experiment = NimbusExperimentFactory.create()
        experiment.locales.set([locale1, locale2])

        form = AudienceCardForm(instance=experiment)
        bound_field = form["locales"]

        first_two_ids = {
            int(str(bound_field[0].data["value"])),
            int(str(bound_field[1].data["value"])),
        }

        self.assertEqual(first_two_ids, {locale1.id, locale2.id})


class TestCollaboratorsForm(RequestFormTestCase):
    def test_collaborators_form_updates_subscribers(self):
        experiment = NimbusExperimentFactory.create()
        user1 = UserFactory.create()
        user2 = UserFactory.create()

        form = CollaboratorsForm(
            instance=experiment,
            data={"collaborators": [user1.id, user2.id]},
            request=self.request,
        )
        self.assertTrue(form.is_valid())
        experiment = form.save()

        self.assertEqual(set(experiment.subscribers.all()), {user1, user2})
        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("updated collaborators", changelog.message)

    def test_collaborators_form_removes_subscribers(self):
        user1 = UserFactory.create()
        user2 = UserFactory.create()
        experiment = NimbusExperimentFactory.create()
        experiment.subscribers.set([user1, user2])

        form = CollaboratorsForm(
            instance=experiment, data={"collaborators": [user1.id]}, request=self.request
        )
        self.assertTrue(form.is_valid())
        experiment = form.save()

        self.assertEqual(list(experiment.subscribers.all()), [user1])

    def test_collaborators_form_initial_value(self):
        user1 = UserFactory.create()
        user2 = UserFactory.create()
        experiment = NimbusExperimentFactory.create()
        experiment.subscribers.set([user1, user2])

        form = CollaboratorsForm(instance=experiment, request=self.request)
        self.assertEqual(set(form.fields["collaborators"].initial), {user1, user2})


class TestTagAssignForm(RequestFormTestCase):
    def test_valid_form_assigns_tags(self):
        experiment = NimbusExperimentFactory.create()
        tag1 = TagFactory.create(name="Tag 1")
        tag2 = TagFactory.create(name="Tag 2")

        form = TagAssignForm(
            instance=experiment, data={"tags": [tag1.id, tag2.id]}, request=self.request
        )

        self.assertTrue(form.is_valid())
        experiment = form.save()

        self.assertEqual(set(experiment.tags.all()), {tag1, tag2})
        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("updated tags", changelog.message)

    def test_form_removes_tags(self):
        tag1 = TagFactory.create(name="Tag 1")
        tag2 = TagFactory.create(name="Tag 2")
        experiment = NimbusExperimentFactory.create()
        experiment.tags.set([tag1, tag2])

        form = TagAssignForm(
            instance=experiment, data={"tags": [tag1.id]}, request=self.request
        )

        self.assertTrue(form.is_valid())
        experiment = form.save()

        self.assertEqual(list(experiment.tags.all()), [tag1])
        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("updated tags", changelog.message)

    def test_form_with_no_tags(self):
        tag1 = TagFactory.create(name="Tag 1")
        experiment = NimbusExperimentFactory.create()
        experiment.tags.set([tag1])

        form = TagAssignForm(instance=experiment, data={"tags": []}, request=self.request)

        self.assertTrue(form.is_valid())
        experiment = form.save()

        self.assertEqual(experiment.tags.count(), 0)
        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("updated tags", changelog.message)

    def test_form_queryset_ordered_by_name(self):
        TagFactory.create(name="Z Tag")
        TagFactory.create(name="A Tag")
        TagFactory.create(name="M Tag")

        experiment = NimbusExperimentFactory.create(tags=[])
        form = TagAssignForm(instance=experiment)

        tag_names = [tag.name for tag in form.fields["tags"].queryset]
        self.assertEqual(tag_names, ["A Tag", "M Tag", "Z Tag"])


class TestRolloutStatusForms(
    SlackEmojiMockMixin, SlackNotificationMockMixin, RequestFormTestCase
):
    def setUp(self):
        super().setUp()
        self.mock_preview_task = patch(
            "experimenter.nimbus_ui.new.forms."
            "nimbus_synchronize_preview_experiments_in_kinto.apply_async"
        ).start()
        self.mock_allocate_bucket_range = patch(
            "experimenter.experiments.models.NimbusExperiment.allocate_bucket_range"
        ).start()
        self.mock_kinto_push_queue = patch(
            "experimenter.nimbus_ui.new.forms."
            "nimbus_check_kinto_push_queue_by_collection.apply_async"
        ).start()
        self.addCleanup(self.mock_preview_task.stop)
        self.addCleanup(self.mock_allocate_bucket_range.stop)
        self.addCleanup(self.mock_kinto_push_queue.stop)

    @parameterized.expand(
        [
            # Draft -> Preview.
            (
                DraftToPreviewRolloutForm,
                NimbusExperiment.Status.DRAFT,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                NimbusExperiment.Status.PREVIEW,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                "launched rollout to Preview",
            ),
            # Preview -> Draft.
            (
                PreviewToDraftRolloutForm,
                NimbusExperiment.Status.PREVIEW,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                NimbusExperiment.Status.DRAFT,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                "moved the rollout back to Draft",
            ),
            # Draft -> launch review.
            (
                DraftReviewRolloutForm,
                NimbusExperiment.Status.DRAFT,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                "requested rollout launch without Preview",
            ),
            # Approve launch review from Draft.
            (
                DraftReviewApproveRolloutForm,
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.APPROVED,
                "approved the review",
            ),
            # Reject launch review from Draft.
            (
                DraftReviewRejectForm,
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                NimbusExperiment.Status.DRAFT,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                "rejected the review",
            ),
            # Preview -> launch review.
            (
                PreviewReviewRolloutForm,
                NimbusExperiment.Status.PREVIEW,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                "requested rollout launch from Preview",
            ),
            # Live -> phase-advance review.
            (
                AdvancePhaseReviewRolloutForm,
                NimbusExperiment.Status.LIVE,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                "requested review to advance rollout phase",
            ),
            # Approve phase-advance review.
            (
                AdvancePhaseReviewApproveRolloutForm,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.APPROVED,
                "approved the advance rollout phase review request",
            ),
            # Reject phase-advance review.
            (
                AdvancePhaseReviewRejectRolloutForm,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                NimbusExperiment.Status.LIVE,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                "rejected the review",
            ),
            # Live -> disable review.
            (
                LiveToDisabledReviewRolloutForm,
                NimbusExperiment.Status.LIVE,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.DISABLED,
                NimbusExperiment.PublishStatus.REVIEW,
                "requested review to disable rollout",
            ),
            # Approve disable review.
            (
                LiveToDisabledReviewApproveRolloutForm,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.DISABLED,
                NimbusExperiment.PublishStatus.REVIEW,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.DISABLED,
                NimbusExperiment.PublishStatus.APPROVED,
                "approved the disable rollout review request",
            ),
            # Reject disable review.
            (
                LiveToDisabledReviewRejectRolloutForm,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.DISABLED,
                NimbusExperiment.PublishStatus.REVIEW,
                NimbusExperiment.Status.LIVE,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                "rejected the review",
            ),
            # Disabled -> re-enable review.
            (
                DisabledToLiveReviewRolloutForm,
                NimbusExperiment.Status.DISABLED,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                NimbusExperiment.Status.DISABLED,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                "requested review to re-enable rollout",
            ),
            # Approve re-enable review.
            (
                DisabledToLiveReviewApproveRolloutForm,
                NimbusExperiment.Status.DISABLED,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                NimbusExperiment.Status.DISABLED,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.APPROVED,
                "approved the re-enable rollout review request",
            ),
            # Reject re-enable review.
            (
                DisabledToLiveReviewRejectRolloutForm,
                NimbusExperiment.Status.DISABLED,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                NimbusExperiment.Status.DISABLED,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                "rejected the review",
            ),
        ]
    )
    def test_valid_transition(
        self,
        form_class,
        initial_status,
        initial_status_next,
        initial_publish_status,
        expected_status,
        expected_status_next,
        expected_publish_status,
        expected_changelog_message,
    ):
        experiment = NimbusExperimentFactory.create(
            status=initial_status,
            status_next=initial_status_next,
            publish_status=initial_publish_status,
            is_paused=False,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        form = form_class(
            data={"changelog_message": "rejected the review"},
            instance=experiment,
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, expected_status)
        self.assertEqual(experiment.status_next, expected_status_next)
        self.assertEqual(experiment.publish_status, expected_publish_status)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn(expected_changelog_message, changelog.message)

    @parameterized.expand(
        [
            # Draft -> Preview.
            (DraftToPreviewRolloutForm,),
            # Preview -> Draft.
            (PreviewToDraftRolloutForm,),
            # Draft -> launch review.
            (DraftReviewRolloutForm,),
            # Approve launch review from Draft.
            (DraftReviewApproveRolloutForm,),
            # Reject launch review from Draft.
            (DraftReviewRejectForm,),
            # Preview -> launch review.
            (PreviewReviewRolloutForm,),
            # Live -> phase-advance review.
            (AdvancePhaseReviewRolloutForm,),
            # Approve phase-advance review.
            (AdvancePhaseReviewApproveRolloutForm,),
            # Reject phase-advance review.
            (AdvancePhaseReviewRejectRolloutForm,),
            # Live -> disable review.
            (LiveToDisabledReviewRolloutForm,),
            # Approve disable review.
            (LiveToDisabledReviewApproveRolloutForm,),
            # Reject disable review.
            (LiveToDisabledReviewRejectRolloutForm,),
            # Disabled -> re-enable review.
            (DisabledToLiveReviewRolloutForm,),
            # Approve re-enable review.
            (DisabledToLiveReviewApproveRolloutForm,),
            # Reject re-enable review.
            (DisabledToLiveReviewRejectRolloutForm,),
        ]
    )
    def test_invalid_publish_status_rejects_transition(self, form_class):
        invalid_publish_status = (
            NimbusExperiment.PublishStatus.REVIEW
            if form_class.required_publish_status == NimbusExperiment.PublishStatus.IDLE
            else NimbusExperiment.PublishStatus.IDLE
        )
        experiment = NimbusExperimentFactory.create(
            status=form_class.required_status,
            status_next=form_class.required_status_next,
            publish_status=invalid_publish_status,
            is_paused=False,
            is_rollout=True,
        )
        form = form_class(data={}, instance=experiment, request=self.request)

        self.assertFalse(form.is_valid())
        self.assertIn(
            "Cannot perform this action: experiment must be in state",
            form.errors["__all__"][0],
        )

    @parameterized.expand(
        [
            (DisabledToLiveReviewRolloutForm,),
            (DisabledToLiveReviewApproveRolloutForm,),
        ]
    )
    def test_reenable_below_min_version_rejects_transition(self, form_class):
        experiment = NimbusExperimentFactory.create(
            status=form_class.required_status,
            status_next=form_class.required_status_next,
            publish_status=form_class.required_publish_status,
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_100,
        )
        form = form_class(data={}, instance=experiment, request=self.request)

        self.assertFalse(form.is_valid())
        self.assertIn(
            NimbusUIConstants.ERROR_ROLLOUT_REENABLE_UNSUPPORTED_VERSION,
            form.errors["__all__"],
        )

    @parameterized.expand(
        [
            # Reject launch review from Draft.
            (
                DraftReviewRejectForm,
                NimbusConstants.AlertType.LAUNCH_REQUEST,
            ),
            # Reject phase-advance review.
            (
                AdvancePhaseReviewRejectRolloutForm,
                NimbusConstants.AlertType.UPDATE_REQUEST,
            ),
            # Reject disable review.
            (
                LiveToDisabledReviewRejectRolloutForm,
                NimbusConstants.AlertType.END_EXPERIMENT_REQUEST,
            ),
            # Reject re-enable review.
            (
                DisabledToLiveReviewRejectRolloutForm,
                NimbusConstants.AlertType.LAUNCH_REQUEST,
            ),
        ]
    )
    def test_reject_transition_uses_cancel_message_and_updates_slack_reaction(
        self, form_class, alert_type
    ):
        experiment = NimbusExperimentFactory.create(
            status=form_class.required_status,
            status_next=form_class.required_status_next,
            publish_status=form_class.required_publish_status,
            is_rollout=True,
        )
        form = form_class(
            data={"cancel_message": "cancelled the review"},
            instance=experiment,
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()

        self.assertIn(
            "cancelled the review",
            experiment.changes.latest("changed_on").message,
        )
        self.mock_remove_emoji_task.assert_called_once_with(
            experiment.id,
            alert_type,
            SlackConstants.EmojiReaction.PENDING,
        )
        self.mock_emoji_task.assert_called_once_with(
            experiment.id,
            alert_type,
            SlackConstants.EmojiReaction.CANCEL,
        )

    def test_disabled_transition_is_rejected_for_non_rollout(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=False,
        )
        form = LiveToDisabledReviewRolloutForm(
            data={}, instance=experiment, request=self.request
        )

        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["__all__"],
            [NimbusUIConstants.ERROR_INVALID_DISABLED_TRANSITION],
        )

    def test_disabled_transition_is_rejected_for_rollout_without_phases(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
        )
        form = LiveToDisabledReviewRolloutForm(
            data={}, instance=experiment, request=self.request
        )

        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["__all__"],
            [NimbusUIConstants.ERROR_INVALID_PHASELESS_ROLLOUT_DISABLED_TRANSITION],
        )

    def test_draft_to_preview_side_effects(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_paused=False,
            is_rollout=True,
        )
        form = DraftToPreviewRolloutForm(
            data={}, instance=experiment, request=self.request
        )
        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        self.mock_allocate_bucket_range.assert_called_once()
        self.mock_preview_task.assert_called_once_with(countdown=5)

    def test_preview_to_draft_resets_published_dto_and_syncs_preview(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.PREVIEW,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_paused=False,
            is_rollout=True,
            published_dto={"slug": "test-rollout"},
        )
        form = PreviewToDraftRolloutForm(
            data={}, instance=experiment, request=self.request
        )
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()

        self.assertIsNone(experiment.published_dto)
        self.mock_preview_task.assert_called_once_with(countdown=5)

    @patch("experimenter.nimbus_ui.new.forms.metrics")
    def test_draft_review_approval_stages_phase_and_queues_kinto(self, mock_metrics):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_REVIEW_REQUESTED,
            is_rollout=True,
            population_percent=0,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        first_phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=10
        )
        form = DraftReviewApproveRolloutForm(
            data={}, instance=experiment, request=self.request
        )

        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()

        self.assertIsNone(experiment.rollout_phase)
        self.assertEqual(experiment.rollout_phase_next, first_phase)
        self.assertEqual(experiment.population_percent, first_phase.population_percent)
        self.assertEqual(
            experiment.publish_status, NimbusExperiment.PublishStatus.APPROVED
        )
        self.mock_allocate_bucket_range.assert_called_once()
        self.mock_kinto_push_queue.assert_called_once_with(
            countdown=5, args=[experiment.kinto_collection]
        )
        mock_metrics.timing.assert_called_once()
        self.mock_remove_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.LAUNCH_REQUEST,
            SlackConstants.EmojiReaction.PENDING,
        )
        self.mock_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.LAUNCH_REQUEST,
            SlackConstants.EmojiReaction.APPROVE,
        )

    @parameterized.expand(
        [
            (
                DraftReviewRolloutForm,
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.PublishStatus.IDLE,
                None,
            ),
            (
                DraftReviewApproveRolloutForm,
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.PublishStatus.REVIEW,
                NimbusExperiment.Status.LIVE,
            ),
            (
                PreviewReviewRolloutForm,
                NimbusExperiment.Status.PREVIEW,
                NimbusExperiment.PublishStatus.IDLE,
                None,
            ),
            (
                AdvancePhaseReviewRolloutForm,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.IDLE,
                None,
            ),
            (
                AdvancePhaseReviewApproveRolloutForm,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                NimbusExperiment.Status.LIVE,
            ),
        ]
    )
    def test_review_transition_rejects_setup_errors(
        self, form_class, status, publish_status, status_next
    ):
        experiment = NimbusExperimentFactory.create(
            status=status,
            status_next=status_next,
            publish_status=publish_status,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
            risk_brand=None,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        form = form_class(data={}, instance=experiment, request=self.request)

        self.assertFalse(form.is_valid())
        self.assertIn(
            NimbusUIConstants.ERROR_INVALID_ROLLOUT_LAUNCH,
            form.errors["__all__"],
        )

    def test_approve_phase_advance_stages_population_and_queues_kinto(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=False,
            is_rollout=True,
            population_percent=10,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        today = datetime.date.today()
        current_phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=10,
            start_date=today,
            end_date=today + datetime.timedelta(days=7),
        )
        next_phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=25,
            start_date=today + datetime.timedelta(days=7),
            end_date=today + datetime.timedelta(days=14),
        )
        experiment.rollout_phase = current_phase
        experiment.save()
        form = AdvancePhaseReviewApproveRolloutForm(
            data={}, instance=experiment, request=self.request
        )

        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()

        next_phase.refresh_from_db()
        self.assertEqual(experiment.rollout_phase, current_phase)
        self.assertEqual(experiment.rollout_phase_next, next_phase)
        self.assertEqual(experiment.population_percent, next_phase.population_percent)
        self.assertIsNone(next_phase.actual_start_date)
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(
            experiment.publish_status, NimbusExperiment.PublishStatus.APPROVED
        )
        self.mock_allocate_bucket_range.assert_called_once()
        self.mock_kinto_push_queue.assert_called_once_with(
            countdown=5, args=[experiment.kinto_collection]
        )
        self.mock_remove_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.UPDATE_REQUEST,
            SlackConstants.EmojiReaction.PENDING,
        )
        self.mock_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.UPDATE_REQUEST,
            SlackConstants.EmojiReaction.APPROVE,
        )

    def test_reject_phase_advance_clears_pending_transition(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_rollout=True,
        )
        form = AdvancePhaseReviewRejectRolloutForm(
            data={}, instance=experiment, request=self.request
        )

        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()

        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertIsNone(experiment.status_next)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)

    def test_disable_approval_preserves_population_and_queues_kinto(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.DISABLED,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=False,
            is_rollout=True,
            population_percent=25,
        )
        form = LiveToDisabledReviewApproveRolloutForm(
            data={}, instance=experiment, request=self.request
        )

        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()

        self.assertEqual(experiment.population_percent, 25)
        self.mock_allocate_bucket_range.assert_not_called()
        self.mock_kinto_push_queue.assert_called_once_with(
            countdown=5, args=[experiment.kinto_collection]
        )
        self.mock_remove_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.END_EXPERIMENT_REQUEST,
            SlackConstants.EmojiReaction.PENDING,
        )
        self.mock_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.END_EXPERIMENT_REQUEST,
            SlackConstants.EmojiReaction.APPROVE,
        )

    def test_reenable_approval_stages_existing_next_phase(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DISABLED,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_rollout=True,
            population_percent=0,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        current_phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=10
        )
        next_phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=50
        )
        experiment.rollout_phase = current_phase
        experiment.save()
        form = DisabledToLiveReviewApproveRolloutForm(
            data={}, instance=experiment, request=self.request
        )

        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()

        self.assertEqual(experiment.rollout_phase, current_phase)
        self.assertEqual(experiment.rollout_phase_next, next_phase)
        self.assertEqual(experiment.population_percent, next_phase.population_percent)
        self.mock_allocate_bucket_range.assert_called_once()
        self.mock_kinto_push_queue.assert_called_once_with(
            countdown=5, args=[experiment.kinto_collection]
        )
        self.mock_remove_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.LAUNCH_REQUEST,
            SlackConstants.EmojiReaction.PENDING,
        )
        self.mock_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.LAUNCH_REQUEST,
            SlackConstants.EmojiReaction.APPROVE,
        )

    def test_duplicate_phase_reenable_copies_final_phase(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DISABLED,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        final_phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=25,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 1, 15),
            actual_start_date=datetime.date(2026, 1, 2),
        )
        experiment.rollout_phase = final_phase
        experiment.save()
        form = DisabledToLiveDuplicatePhaseReviewRolloutForm(
            data={}, instance=experiment, request=self.request
        )

        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        duplicated_phase = experiment.rollout_phases.last()

        self.assertNotEqual(duplicated_phase, final_phase)
        self.assertEqual(
            duplicated_phase.population_percent, final_phase.population_percent
        )
        self.assertIsNone(duplicated_phase.start_date)
        self.assertIsNone(duplicated_phase.end_date)
        self.assertIsNone(duplicated_phase.actual_start_date)
        self.assertEqual(experiment.status, NimbusExperiment.Status.DISABLED)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.REVIEW)
        self.assertIsNone(experiment.rollout_phase_next)
        self.assertIn(
            "duplicated the final rollout phase and requested review to re-enable",
            experiment.changes.latest("changed_on").message,
        )

    def test_duplicate_phase_reenable_request_does_not_duplicate_if_existing_next_phase(
        self,
    ):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DISABLED,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        current_phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=25
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=50)
        experiment.rollout_phase = current_phase
        experiment.save()
        form = DisabledToLiveDuplicatePhaseReviewRolloutForm(
            data={}, instance=experiment, request=self.request
        )

        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        self.assertEqual(experiment.rollout_phases.count(), 2)

    def test_duplicate_phase_reenable_request_requires_current_phase(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DISABLED,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        form = DisabledToLiveDuplicatePhaseReviewRolloutForm(
            data={}, instance=experiment, request=self.request
        )

        self.assertFalse(form.is_valid())
        self.assertIn(
            NimbusUIConstants.ERROR_ROLLOUT_REENABLE_REQUIRES_CURRENT_PHASE,
            form.errors["__all__"],
        )

    @parameterized.expand(
        [
            (
                "draft_launch",
                DraftReviewRolloutForm,
                NimbusExperiment.Status.DRAFT,
                SlackConstants.SLACK_ACTION_LAUNCH_REQUEST,
                NimbusConstants.AlertType.LAUNCH_REQUEST,
            ),
            (
                "preview_launch",
                PreviewReviewRolloutForm,
                NimbusExperiment.Status.PREVIEW,
                SlackConstants.SLACK_ACTION_LAUNCH_REQUEST,
                NimbusConstants.AlertType.LAUNCH_REQUEST,
            ),
            (
                "advance_phase",
                AdvancePhaseReviewRolloutForm,
                NimbusExperiment.Status.LIVE,
                SlackConstants.SLACK_ACTION_ADVANCE_ROLLOUT_PHASE_REQUEST,
                NimbusConstants.AlertType.UPDATE_REQUEST,
            ),
            (
                "disable",
                LiveToDisabledReviewRolloutForm,
                NimbusExperiment.Status.LIVE,
                SlackConstants.SLACK_ACTION_DISABLE_ROLLOUT_REQUEST,
                NimbusConstants.AlertType.END_EXPERIMENT_REQUEST,
            ),
            (
                "reenable",
                DisabledToLiveReviewRolloutForm,
                NimbusExperiment.Status.DISABLED,
                SlackConstants.SLACK_ACTION_REENABLE_ROLLOUT_REQUEST,
                NimbusConstants.AlertType.LAUNCH_REQUEST,
            ),
        ]
    )
    def test_review_request_sends_slack_notification(
        self, name, form_class, status, slack_action, alert_type
    ):
        experiment = NimbusExperimentFactory.create(
            status=status,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
            enable_review_slack_notifications=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        form = form_class(data={}, instance=experiment, request=self.request)

        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        self.mock_slack_task.assert_called_once()
        self.assertEqual(
            self.mock_slack_task.call_args.kwargs["action_text"],
            SlackConstants.SLACK_FORM_ACTIONS[slack_action],
        )
        alert = NimbusAlert.objects.get(experiment=experiment, alert_type=alert_type)
        self.assertEqual(alert.slack_thread_id, "1234567890.123456")
        self.assertEqual(alert.slack_channel_id, "C123456")
        self.mock_emoji_task.assert_called_once_with(
            experiment.id, alert_type, SlackConstants.EmojiReaction.PENDING
        )

    def test_review_request_does_not_send_slack_notification_when_disabled(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
            enable_review_slack_notifications=False,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        form = AdvancePhaseReviewRolloutForm(
            data={}, instance=experiment, request=self.request
        )

        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        self.mock_slack_task.assert_not_called()
        self.assertFalse(NimbusAlert.objects.filter(experiment=experiment).exists())

    @patch("experimenter.slack.tasks.add_emoji_to_message_async.delay")
    @patch("experimenter.nimbus_ui.new.forms.nimbus_send_slack_notification")
    def test_adds_lock_emoji_for_secure_collection(
        self, mock_send_slack, mock_emoji_task
    ):
        mock_send_slack.return_value = ("1234567890.123456", "C123456")

        secure_feature = NimbusFeatureConfigFactory.create(
            slug=NimbusConstants.DESKTOP_PREFFLIPS_SLUG,
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
            enable_review_slack_notifications=True,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[secure_feature],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        form = DraftReviewRolloutForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        emoji_calls = [call[0] for call in mock_emoji_task.call_args_list]
        alert_type = NimbusConstants.AlertType.LAUNCH_REQUEST
        self.assertIn(
            (experiment.id, alert_type, SlackConstants.EmojiReaction.PENDING),
            emoji_calls,
        )
        self.assertIn(
            (experiment.id, alert_type, SlackConstants.EmojiReaction.SECURE),
            emoji_calls,
        )


class TestRolloutPhaseForm(TestCase):
    def test_end_date_before_start_date_does_not_block_save(self):
        form = RolloutPhaseForm(
            data={
                "start_date": "2026-02-01",
                "end_date": "2026-01-01",
                "population_percent": "10",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_end_date_equal_to_start_date_is_valid(self):
        form = RolloutPhaseForm(
            data={
                "start_date": "2026-01-01",
                "end_date": "2026-01-01",
                "population_percent": "10",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_dates_optional_so_blank_is_valid(self):
        form = RolloutPhaseForm(data={"population_percent": "10"})
        self.assertTrue(form.is_valid(), form.errors)

    def test_population_100_is_valid(self):
        form = RolloutPhaseForm(data={"population_percent": "100"})
        self.assertTrue(form.is_valid(), form.errors)

    def test_population_out_of_range_does_not_block(self):
        for value in ["150", "101", "-1"]:
            form = RolloutPhaseForm(data={"population_percent": value})
            self.assertTrue(form.is_valid(), value)


class BranchesPostDataMixin:
    def branches_post_data(self, experiment, **kwargs):
        form = ExperimentBranchesForm(instance=experiment)
        formsets = [form.branches]
        for branch_form in form.branches:
            formsets += [
                branch_form.branch_feature_values,
                branch_form.screenshot_formset,
            ]

        fields = list(form)
        for formset in formsets:
            fields += list(formset.management_form)
            for formset_form in formset.forms:
                fields += list(formset_form)

        data = {}
        for field in fields:
            value = field.value()
            if value is None or value is False or (not value and value != 0):
                continue
            data[field.html_name] = "on" if value is True else value
        return data | kwargs


class TestExperimentBranchesForm(BranchesPostDataMixin, RequestFormTestCase):
    def create_experiment(self, **kwargs):
        return NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=False,
            feature_configs=[],
            **kwargs,
        )

    def test_saves_settings_and_logs_change(self):
        experiment = self.create_experiment()

        form = ExperimentBranchesForm(
            instance=experiment,
            data=self.branches_post_data(
                experiment,
                warn_feature_schema="on",
                prevent_pref_conflicts="on",
                is_holdback="on",
            ),
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        experiment.refresh_from_db()
        self.assertTrue(experiment.warn_feature_schema)
        self.assertTrue(experiment.prevent_pref_conflicts)
        self.assertTrue(experiment.is_holdback)
        self.assertEqual(
            experiment.changes.latest("changed_on").message,
            f"{self.user} updated features and branches",
        )

    def test_new_branch_can_reuse_the_name_of_a_deleted_branch(self):
        experiment = self.create_experiment()
        deleted = experiment.branches.exclude(id=experiment.reference_branch_id).get()
        deleted.name = "Treatment A"
        deleted.slug = "treatment-a"
        deleted.save()
        data = self.branches_post_data(experiment) | {
            "branches-1-DELETE": "on",
            "branches-TOTAL_FORMS": "3",
            "branches-2-name": "Treatment A",
            "branches-2-description": "",
            "branches-2-ratio": "1",
            "branches-2-feature-value-TOTAL_FORMS": "0",
            "branches-2-feature-value-INITIAL_FORMS": "0",
            "branches-2-screenshots-TOTAL_FORMS": "0",
            "branches-2-screenshots-INITIAL_FORMS": "0",
        }

        form = ExperimentBranchesForm(
            instance=experiment, data=data, request=self.request
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertFalse(experiment.branches.filter(id=deleted.id).exists())
        self.assertEqual(experiment.branches.filter(slug="treatment-a").count(), 1)

    def test_branches_can_swap_names(self):
        experiment = self.create_experiment()
        reference = experiment.reference_branch
        other = experiment.branches.exclude(id=reference.id).get()
        reference.name, reference.slug = "Alpha", "alpha"
        reference.save()
        other.name, other.slug = "Beta", "beta"
        other.save()
        data = self.branches_post_data(experiment) | {
            "branches-0-name": "Beta",
            "branches-1-name": "Alpha",
        }

        form = ExperimentBranchesForm(
            instance=experiment, data=data, request=self.request
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        reference.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual((reference.name, reference.slug), ("Beta", "beta"))
        self.assertEqual((other.name, other.slug), ("Alpha", "alpha"))

    def test_new_branch_cannot_reuse_the_name_of_a_kept_branch(self):
        experiment = self.create_experiment()
        kept = experiment.branches.exclude(id=experiment.reference_branch_id).get()
        kept.name = "Treatment A"
        kept.slug = "treatment-a"
        kept.save()
        data = self.branches_post_data(experiment) | {
            "branches-TOTAL_FORMS": "3",
            "branches-2-name": "Treatment A",
            "branches-2-description": "",
            "branches-2-ratio": "1",
            "branches-2-feature-value-TOTAL_FORMS": "0",
            "branches-2-feature-value-INITIAL_FORMS": "0",
            "branches-2-screenshots-TOTAL_FORMS": "0",
            "branches-2-screenshots-INITIAL_FORMS": "0",
        }

        form = ExperimentBranchesForm(
            instance=experiment, data=data, request=self.request
        )

        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["branches"][2]["name"],
            [NimbusUIConstants.ERROR_SLUG_DUPLICATE_BRANCH],
        )

    def test_selecting_multiple_features_adds_values_to_every_branch(self):
        experiment = self.create_experiment()
        feature_a = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP, slug="feature-a"
        )
        feature_b = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP, slug="feature-b"
        )

        form = ExperimentBranchesForm(
            instance=experiment,
            data=self.branches_post_data(
                experiment, feature_configs=[feature_a.id, feature_b.id]
            ),
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        self.assertEqual(experiment.branches.count(), 2)
        for branch in experiment.branches.all():
            self.assertEqual(
                {fv.feature_config_id for fv in branch.feature_values.all()},
                {feature_a.id, feature_b.id},
            )

    def test_removing_a_feature_removes_its_values_from_every_branch(self):
        feature_a = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP, slug="feature-a"
        )
        feature_b = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP, slug="feature-b"
        )
        experiment = self.create_experiment()
        experiment.feature_configs.set([feature_a, feature_b])
        for branch in experiment.branches.all():
            branch.feature_values.all().delete()
            branch.feature_values.create(feature_config=feature_a, value="{}")
            branch.feature_values.create(feature_config=feature_b, value="{}")

        form = ExperimentBranchesForm(
            instance=experiment,
            data=self.branches_post_data(experiment, feature_configs=[feature_a.id]),
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        for branch in experiment.branches.all():
            self.assertEqual(
                [fv.feature_config_id for fv in branch.feature_values.all()],
                [feature_a.id],
            )

    def test_equal_branch_ratio_resets_ratios(self):
        experiment = self.create_experiment()
        experiment.branches.all().update(ratio=5)

        form = ExperimentBranchesForm(
            instance=experiment,
            data=self.branches_post_data(experiment, equal_branch_ratio="on"),
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        self.assertEqual(set(experiment.branches.values_list("ratio", flat=True)), {1})

    def test_branch_ratio_must_be_a_non_negative_integer(self):
        for bad_ratio in ("", "abc", "1.5", "-1"):
            with self.subTest(ratio=bad_ratio):
                experiment = self.create_experiment(equal_branch_ratio=False)
                data = self.branches_post_data(experiment)
                data["branches-1-ratio"] = bad_ratio

                form = ExperimentBranchesForm(
                    instance=experiment, data=data, request=self.request
                )

                self.assertFalse(form.is_valid())
                self.assertIn("ratio", form.errors["branches"][1])

    def test_branch_name_is_required_and_unique(self):
        experiment = self.create_experiment()
        data = self.branches_post_data(experiment)
        data["branches-0-name"] = ""
        data["branches-1-name"] = experiment.reference_branch.name

        form = ExperimentBranchesForm(
            instance=experiment, data=data, request=self.request
        )

        self.assertFalse(form.is_valid())
        self.assertIn("branches", form.errors)

    def test_branch_fields_are_saved(self):
        experiment = self.create_experiment(equal_branch_ratio=False)
        data = self.branches_post_data(experiment)
        data |= {
            "branches-1-name": "Treatment B",
            "branches-1-description": "new description",
            "branches-1-ratio": "3",
        }

        form = ExperimentBranchesForm(
            instance=experiment, data=data, request=self.request
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        branch = experiment.branches.exclude(id=experiment.reference_branch_id).get()
        self.assertEqual(branch.name, "Treatment B")
        self.assertEqual(branch.slug, "treatment-b")
        self.assertEqual(branch.description, "new description")
        self.assertEqual(branch.ratio, 3)

    def test_adding_feature_creates_feature_values_for_each_branch(self):
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP
        )
        experiment = self.create_experiment()
        for branch in experiment.branches.all():
            branch.feature_values.all().delete()

        form = ExperimentBranchesForm(
            instance=experiment,
            data=self.branches_post_data(experiment, feature_configs=[feature.id]),
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        for branch in experiment.branches.all():
            self.assertEqual(
                [fv.feature_config_id for fv in branch.feature_values.all()],
                [feature.id],
            )

    def test_adding_feature_creates_feature_values_when_no_branches_are_posted(self):
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP
        )
        experiment = self.create_experiment()
        for branch in experiment.branches.all():
            branch.feature_values.all().delete()
        data = self.branches_post_data(
            experiment,
            feature_configs=[feature.id],
            **{"branches-TOTAL_FORMS": "0", "branches-INITIAL_FORMS": "0"},
        )

        form = ExperimentBranchesForm(
            instance=experiment, data=data, request=self.request
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        for branch in experiment.branches.all():
            self.assertEqual(
                [fv.feature_config_id for fv in branch.feature_values.all()],
                [feature.id],
            )

    def test_feature_value_errors_are_reported_per_branch(self):
        experiment = self.create_experiment()
        data = self.branches_post_data(experiment) | {
            "branches-1-feature-value-TOTAL_FORMS": "1",
            "branches-1-feature-value-INITIAL_FORMS": "1",
            "branches-1-feature-value-0-id": "999999",
            "branches-1-feature-value-0-value": "{}",
        }

        form = ExperimentBranchesForm(
            instance=experiment, data=data, request=self.request
        )

        self.assertFalse(form.is_valid())
        self.assertTrue(form.branches.forms[1].errors["branch_feature_values"][0])

    def test_screenshot_errors_are_reported_per_branch(self):
        experiment = self.create_experiment()
        data = self.branches_post_data(experiment) | {
            "branches-1-screenshots-TOTAL_FORMS": "1",
            "branches-1-screenshots-INITIAL_FORMS": "1",
            "branches-1-screenshots-0-id": "999999",
        }

        form = ExperimentBranchesForm(
            instance=experiment, data=data, request=self.request
        )

        self.assertFalse(form.is_valid())
        self.assertTrue(form.branches.forms[1].errors["screenshots"][0])

    def test_preview_feature_values_skips_rows_without_a_feature_config(self):
        data = {
            "prefix-TOTAL_FORMS": "1",
            "prefix-0-feature_config": "",
            "prefix-0-value": "{}",
        }

        ExperimentBranchesForm.preview_feature_values(data, "prefix", [])

        self.assertNotIn("prefix-0-DELETE", data)
        self.assertEqual(data["prefix-TOTAL_FORMS"], "1")

    def test_screenshot_file_inputs_are_preserved_across_previews(self):
        experiment = self.create_experiment()
        for branch in experiment.branches.all():
            branch.screenshots.all().delete()
            branch.screenshots.create()

        form = ExperimentBranchesForm(instance=experiment)

        for branch_form in form.branches.forms:
            for screenshot_form in branch_form.screenshot_formset.forms:
                widget_attrs = screenshot_form.fields["image"].widget.attrs
                self.assertEqual(widget_attrs["hx-preserve"], "true")
                self.assertNotIn("hx-post", widget_attrs)


class TestExperimentBranchCreateForm(BranchesPostDataMixin, RequestFormTestCase):
    def create_experiment(self):
        return NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=False,
            feature_configs=[],
        )

    def test_previews_next_treatment_branch_with_feature_values(self):
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP
        )
        experiment = self.create_experiment()
        experiment.feature_configs.set([feature])
        for branch in experiment.branches.all():
            branch.feature_values.all().delete()
            branch.feature_values.create(feature_config=feature, value="{}")
        experiment.branches.exclude(id=experiment.reference_branch_id).update(
            name="Treatment A", slug="treatment-a"
        )

        form = ExperimentBranchCreateForm(
            instance=experiment,
            data=self.branches_post_data(experiment),
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.visible_branch_count, 3)
        new_form = form.branches.forms[-1]
        self.assertEqual(new_form["name"].value(), "Treatment B")
        self.assertIsNone(new_form.instance.pk)
        self.assertEqual(
            [
                fv.instance.feature_config_id
                for fv in new_form.branch_feature_values.forms
            ],
            [feature.id],
        )
        self.assertEqual(experiment.branches.count(), 2)

    def test_previewed_branch_is_saved_with_the_card(self):
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP
        )
        experiment = self.create_experiment()
        experiment.feature_configs.set([feature])
        for branch in experiment.branches.all():
            branch.feature_values.all().delete()
            branch.feature_values.create(feature_config=feature, value="{}")
        preview = ExperimentBranchCreateForm(
            instance=experiment,
            data=self.branches_post_data(experiment),
            request=self.request,
        )

        form = ExperimentBranchesForm(
            instance=experiment, data=preview.branches.data, request=self.request
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        new_branch = experiment.branches.get(name="Treatment A")
        self.assertEqual(
            [fv.feature_config_id for fv in new_branch.feature_values.all()],
            [feature.id],
        )

    def test_first_branch_is_named_control_and_becomes_reference(self):
        experiment = self.create_experiment()
        experiment.reference_branch = None
        experiment.save()
        experiment.branches.all().delete()
        preview = ExperimentBranchCreateForm(
            instance=experiment,
            data=self.branches_post_data(experiment),
            request=self.request,
        )
        self.assertEqual(preview.branches.forms[0]["name"].value(), "Control")

        form = ExperimentBranchesForm(
            instance=experiment, data=preview.branches.data, request=self.request
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        experiment.refresh_from_db()
        self.assertEqual(experiment.reference_branch.name, "Control")

    def test_new_branch_does_not_reuse_the_name_of_a_branch_pending_deletion(self):
        experiment = self.create_experiment()
        experiment.branches.exclude(id=experiment.reference_branch_id).update(
            name="Treatment A", slug="treatment-a"
        )
        data = self.branches_post_data(experiment) | {
            "branches-1-DELETE": "on",
            "branches-1-name": "",
        }

        form = ExperimentBranchCreateForm(
            instance=experiment, data=data, request=self.request
        )

        self.assertEqual(form.branches.forms[-1]["name"].value(), "Treatment B")

    def test_rejects_more_than_max_branches(self):
        experiment = self.create_experiment()
        for i in range(ExperimentBranchCreateForm.MAX_BRANCHES - 2):
            experiment.branches.create(name=f"Extra {i}", slug=f"extra-{i}")

        form = ExperimentBranchCreateForm(
            instance=experiment,
            data=self.branches_post_data(experiment),
            request=self.request,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("no more than", form.non_field_errors()[0])
        self.assertEqual(
            form.visible_branch_count, ExperimentBranchCreateForm.MAX_BRANCHES
        )


class TestExperimentBranchDeleteForm(BranchesPostDataMixin, RequestFormTestCase):
    def setUp(self):
        super().setUp()
        self.experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=False,
            feature_configs=[],
        )

    def test_previews_branch_deletion_without_saving(self):
        branch = self.experiment.branches.exclude(
            id=self.experiment.reference_branch_id
        ).first()

        form = ExperimentBranchDeleteForm(
            instance=self.experiment,
            data=self.branches_post_data(self.experiment, branch_index=1),
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.visible_branch_count, 1)
        self.assertTrue(form.branches.forms[1].is_deleted)
        self.assertTrue(self.experiment.branches.filter(id=branch.id).exists())

    def test_deleted_branch_is_removed_when_the_card_is_saved(self):
        branch = self.experiment.branches.exclude(
            id=self.experiment.reference_branch_id
        ).first()
        preview = ExperimentBranchDeleteForm(
            instance=self.experiment,
            data=self.branches_post_data(self.experiment, branch_index=1),
            request=self.request,
        )

        form = ExperimentBranchesForm(
            instance=self.experiment,
            data=preview.branches.data,
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertFalse(self.experiment.branches.filter(id=branch.id).exists())

    def test_cannot_delete_reference_branch(self):
        form = ExperimentBranchDeleteForm(
            instance=self.experiment,
            data=self.branches_post_data(self.experiment, branch_index=0),
            request=self.request,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("branch_index", form.errors)

    def test_cannot_delete_branch_that_does_not_exist(self):
        form = ExperimentBranchDeleteForm(
            instance=self.experiment,
            data=self.branches_post_data(self.experiment, branch_index=5),
            request=self.request,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("branch_index", form.errors)

    def test_ignores_invalid_branch_index(self):
        data = self.branches_post_data(self.experiment, branch_index="invalid")

        form = ExperimentBranchDeleteForm(
            instance=self.experiment, data=data, request=self.request
        )

        self.assertFalse(form.is_valid())
        self.assertIn("branch_index", form.errors)
        self.assertEqual(form.visible_branch_count, 2)


class TestExperimentBranchScreenshotForms(BranchesPostDataMixin, RequestFormTestCase):
    def setUp(self):
        super().setUp()
        self.experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=False,
            feature_configs=[],
        )
        for branch in self.experiment.branches.all():
            branch.screenshots.all().delete()

    def test_create_previews_extra_screenshot_row_without_saving(self):
        form = ExperimentBranchScreenshotCreateForm(
            instance=self.experiment,
            data=self.branches_post_data(self.experiment, branch_index=1),
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(len(form.branches.forms[1].screenshot_formset.forms), 1)
        self.assertEqual(len(form.branches.forms[0].screenshot_formset.forms), 0)
        self.assertEqual(
            NimbusBranchScreenshot.objects.filter(
                branch__experiment=self.experiment
            ).count(),
            0,
        )

    def test_empty_screenshot_row_is_saved_with_the_card(self):
        form = ExperimentBranchesForm(
            instance=self.experiment,
            data=self.branches_post_data(
                self.experiment,
                **{"branches-1-screenshots-TOTAL_FORMS": "1"},
            ),
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()

        branch = form.branches.forms[1].instance
        self.assertEqual(branch.screenshots.count(), 1)
        screenshot = branch.screenshots.get()
        self.assertFalse(screenshot.image)
        self.assertEqual(screenshot.description, "")

    def test_create_rejects_unknown_branch_index(self):
        form = ExperimentBranchScreenshotCreateForm(
            instance=self.experiment,
            data=self.branches_post_data(self.experiment, branch_index=99),
            request=self.request,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("branch_index", form.errors)

    def test_delete_previews_removal_without_deleting(self):
        screenshot = NimbusBranchScreenshotFactory.create(
            branch=self.experiment.reference_branch
        )

        form = ExperimentBranchScreenshotDeleteForm(
            instance=self.experiment,
            data=self.branches_post_data(
                self.experiment, branch_index=0, screenshot_index=0
            ),
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.branches.forms[0].screenshot_formset.forms[0].is_deleted)
        self.assertTrue(
            self.experiment.reference_branch.screenshots.filter(id=screenshot.id).exists()
        )

    def test_delete_rejects_unknown_screenshot_index(self):
        form = ExperimentBranchScreenshotDeleteForm(
            instance=self.experiment,
            data=self.branches_post_data(
                self.experiment, branch_index=0, screenshot_index=5
            ),
            request=self.request,
        )

        self.assertFalse(form.is_valid())

    def test_create_ignores_invalid_branch_index(self):
        form = ExperimentBranchScreenshotCreateForm(
            instance=self.experiment,
            data=self.branches_post_data(self.experiment, branch_index="invalid"),
            request=self.request,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("branch_index", form.errors)

    def test_delete_ignores_invalid_indexes(self):
        form = ExperimentBranchScreenshotDeleteForm(
            instance=self.experiment,
            data=self.branches_post_data(
                self.experiment, branch_index="invalid", screenshot_index="invalid"
            ),
            request=self.request,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("branch_index", form.errors)


class TestDraftToReviewForm(
    SlackEmojiMockMixin, SlackNotificationMockMixin, RequestFormTestCase
):
    def test_valid_transition(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_paused=False,
        )
        form = DraftToReviewForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.DRAFT)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.REVIEW)
        self.assertFalse(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("requested launch without Preview", changelog.message)

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.PREVIEW,
                NimbusExperiment.Status.PREVIEW,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
        ]
    )
    def test_invalid_transition(self, status, status_next, publish_status, is_paused):
        experiment = NimbusExperimentFactory.create(
            status=status,
            status_next=status_next,
            publish_status=publish_status,
            is_paused=is_paused,
        )
        form = DraftToReviewForm(data={}, instance=experiment, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Cannot perform this action: experiment must be in state",
            form.errors["__all__"][0],
        )

    def test_skips_slack_when_disabled(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            enable_review_slack_notifications=False,
        )
        form = DraftToReviewForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        self.mock_slack_task.assert_not_called()

    @patch("experimenter.nimbus_ui.new.forms.nimbus_send_slack_notification")
    def test_sends_slack_when_enabled(self, mock_send_slack):
        mock_send_slack.return_value = ("1234567890.123456", "C123456")

        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            enable_review_slack_notifications=True,
        )
        form = DraftToReviewForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        mock_send_slack.assert_called_once()

        alert = NimbusAlert.objects.get(
            experiment=experiment,
            alert_type=NimbusConstants.AlertType.LAUNCH_REQUEST,
        )
        self.assertEqual(alert.slack_thread_id, "1234567890.123456")
        self.assertEqual(alert.slack_channel_id, "C123456")

    @patch("experimenter.slack.tasks.add_emoji_to_message_async.delay")
    @patch("experimenter.nimbus_ui.new.forms.nimbus_send_slack_notification")
    def test_sends_slack_and_adds_pending_emoji(self, mock_send_slack, mock_emoji_task):
        mock_send_slack.return_value = ("1234567890.123456", "C123456")

        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            enable_review_slack_notifications=True,
        )
        form = DraftToReviewForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        mock_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.LAUNCH_REQUEST,
            SlackConstants.EmojiReaction.PENDING,
        )

    @patch("experimenter.slack.tasks.add_emoji_to_message_async.delay")
    @patch("experimenter.nimbus_ui.new.forms.nimbus_send_slack_notification")
    def test_adds_lock_emoji_for_secure_collection(
        self, mock_send_slack, mock_emoji_task
    ):
        mock_send_slack.return_value = ("1234567890.123456", "C123456")

        secure_feature = NimbusFeatureConfigFactory.create(
            slug=NimbusConstants.DESKTOP_PREFFLIPS_SLUG,
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            enable_review_slack_notifications=True,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[secure_feature],
        )
        form = DraftToReviewForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        emoji_calls = [call[0] for call in mock_emoji_task.call_args_list]
        alert_type = NimbusConstants.AlertType.LAUNCH_REQUEST
        self.assertIn(
            (experiment.id, alert_type, SlackConstants.EmojiReaction.PENDING),
            emoji_calls,
        )
        self.assertIn(
            (experiment.id, alert_type, SlackConstants.EmojiReaction.SECURE),
            emoji_calls,
        )


class TestPreviewToReviewForm(
    SlackEmojiMockMixin, SlackNotificationMockMixin, RequestFormTestCase
):
    def test_valid_transition(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.PREVIEW,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_paused=False,
        )
        experiment.published_dto = NimbusExperimentSerializer(experiment).data
        experiment.save()

        form = PreviewToReviewForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.DRAFT)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.REVIEW)
        self.assertFalse(experiment.is_paused)
        self.assertEqual(experiment.published_dto, None)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("requested launch from Preview", changelog.message)

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.DRAFT,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.PREVIEW,
                NimbusExperiment.Status.PREVIEW,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
        ]
    )
    def test_invalid_transition(self, status, status_next, publish_status, is_paused):
        experiment = NimbusExperimentFactory.create(
            status=status,
            status_next=status_next,
            publish_status=publish_status,
            is_paused=is_paused,
        )
        form = PreviewToReviewForm(data={}, instance=experiment, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Cannot perform this action: experiment must be in state",
            form.errors["__all__"][0],
        )

    def test_skips_slack_when_disabled(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.PREVIEW,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            enable_review_slack_notifications=False,
        )
        experiment.published_dto = NimbusExperimentSerializer(experiment).data
        experiment.save()

        form = PreviewToReviewForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        self.mock_slack_task.assert_not_called()

    @patch("experimenter.nimbus_ui.new.forms.nimbus_send_slack_notification")
    def test_sends_slack_when_enabled(self, mock_send_slack):
        mock_send_slack.return_value = ("1234567890.123456", "C123456")

        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.PREVIEW,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            enable_review_slack_notifications=True,
        )
        experiment.published_dto = NimbusExperimentSerializer(experiment).data
        experiment.save()

        form = PreviewToReviewForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        # For launch requests, the function is called synchronously (not .delay())
        mock_send_slack.assert_called_once()

        # Verify NimbusAlert was created with thread ID
        alert = NimbusAlert.objects.get(
            experiment=experiment,
            alert_type=NimbusConstants.AlertType.LAUNCH_REQUEST,
        )
        self.assertEqual(alert.slack_thread_id, "1234567890.123456")
        self.assertEqual(alert.slack_channel_id, "C123456")


class TestReviewToDraftForm(SlackEmojiMockMixin, RequestFormTestCase):
    def test_valid_transition(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=False,
        )
        experiment.published_dto = NimbusExperimentSerializer(experiment).data
        experiment.save()

        form = ReviewToDraftForm(
            data={"changelog_message": "Needs further updates."},
            instance=experiment,
            request=self.request,
        )
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.DRAFT)
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)
        self.assertFalse(experiment.is_paused)
        self.assertEqual(experiment.published_dto, None)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn(
            "rejected the review with reason: Needs further updates.", changelog.message
        )
        self.mock_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.LAUNCH_REQUEST,
            SlackConstants.EmojiReaction.CANCEL,
        )

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.DRAFT,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.PREVIEW,
                NimbusExperiment.Status.PREVIEW,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
        ]
    )
    def test_invalid_transition(self, status, status_next, publish_status, is_paused):
        experiment = NimbusExperimentFactory.create(
            status=status,
            status_next=status_next,
            publish_status=publish_status,
            is_paused=is_paused,
        )
        form = ReviewToDraftForm(data={}, instance=experiment, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Cannot perform this action: experiment must be in state",
            form.errors["__all__"][0],
        )

    def test_review_to_draft_form_with_cancel_message(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
        )
        experiment.published_dto = NimbusExperimentSerializer(experiment).data
        experiment.save()

        form = ReviewToDraftForm(
            data={"cancel_message": "Review was withdrawn by the user."},
            instance=experiment,
            request=self.request,
        )
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.DRAFT)
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)
        self.assertEqual(experiment.published_dto, None)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn(f"{self.user} Review was withdrawn by the user.", changelog.message)


class TestReviewToApproveForm(
    KintoPushQueueMockMixin,
    AllocateBucketRangeMockMixin,
    SlackEmojiMockMixin,
    MetricsMockMixin,
    RequestFormTestCase,
):
    def test_valid_transition(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=False,
        )
        form = ReviewToApproveForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.DRAFT)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(
            experiment.publish_status, NimbusExperiment.PublishStatus.APPROVED
        )
        self.assertFalse(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("approved the review.", changelog.message)
        self.mock_push_task.assert_called_once_with(
            countdown=5, args=[experiment.kinto_collection]
        )
        self.mock_allocate_bucket_range.assert_called_once()
        self.mock_remove_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.LAUNCH_REQUEST,
            SlackConstants.EmojiReaction.PENDING,
        )
        self.mock_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.LAUNCH_REQUEST,
            SlackConstants.EmojiReaction.APPROVE,
        )

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.DRAFT,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.PREVIEW,
                NimbusExperiment.Status.PREVIEW,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
        ]
    )
    def test_invalid_transition(self, status, status_next, publish_status, is_paused):
        experiment = NimbusExperimentFactory.create(
            status=status,
            status_next=status_next,
            publish_status=publish_status,
            is_paused=is_paused,
        )
        form = ReviewToApproveForm(data={}, instance=experiment, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Cannot perform this action: experiment must be in state",
            form.errors["__all__"][0],
        )

    def test_review_timing_metric(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_REVIEW_REQUESTED
        )

        form = ReviewToApproveForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()

        self.mock_metrics.timing.assert_called_once()


class TestLiveToEndEnrollmentForm(
    SlackEmojiMockMixin, SlackNotificationMockMixin, RequestFormTestCase
):
    def test_valid_transition(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_paused=False,
        )
        form = LiveToEndEnrollmentForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.REVIEW)
        self.assertTrue(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("requested review to end enrollment", changelog.message)

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.DRAFT,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                True,
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                True,
            ),
        ]
    )
    def test_invalid_transition(self, status, status_next, publish_status, is_paused):
        experiment = NimbusExperimentFactory.create(
            status=status,
            status_next=status_next,
            publish_status=publish_status,
            is_paused=is_paused,
        )
        form = LiveToEndEnrollmentForm(data={}, instance=experiment, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Cannot perform this action: experiment must be in state",
            form.errors["__all__"][0],
        )

    def test_live_to_end_enrollment_form_rollout(self):
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING, is_rollout=True
        )

        form = LiveToEndEnrollmentForm(data={}, instance=rollout, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors, {"__all__": [NimbusExperiment.ERROR_CANNOT_PAUSE_ROLLOUT]}
        )

    def test_live_to_end_enrollment_form_firefox_labs(self):
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="title",
            firefox_labs_description="description",
            firefox_labs_group="group",
        )

        form = LiveToEndEnrollmentForm(data={}, instance=rollout, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        rollout = form.save()
        self.assertEqual(rollout.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(rollout.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(rollout.publish_status, NimbusExperiment.PublishStatus.REVIEW)
        self.assertTrue(rollout.is_paused)

        changelog = rollout.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("requested review to end enrollment", changelog.message)

    def test_live_to_end_enrollment_form_firefox_labs_dirty(self):
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="title",
            firefox_labs_description="description",
            firefox_labs_group="group",
            is_rollout_dirty=True,
        )

        form = LiveToEndEnrollmentForm(data={}, instance=rollout, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors, {"__all__": [NimbusExperiment.ERROR_CANNOT_PAUSE_UNPUBLISHED]}
        )

    def test_skips_slack_when_disabled(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            enable_review_slack_notifications=False,
        )
        form = LiveToEndEnrollmentForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        self.mock_slack_task.assert_not_called()

    def test_sends_slack_when_enabled(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            enable_review_slack_notifications=True,
        )
        form = LiveToEndEnrollmentForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        self.mock_slack_task.assert_called_once()


class TestApproveEndEnrollmentForm(
    KintoPushQueueMockMixin, SlackEmojiMockMixin, RequestFormTestCase
):
    def test_valid_transition(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=True,
        )
        form = ApproveEndEnrollmentForm(
            data={}, instance=experiment, request=self.request
        )
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(
            experiment.publish_status, NimbusExperiment.PublishStatus.APPROVED
        )
        self.assertTrue(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("approved the end enrollment request", changelog.message)
        self.mock_push_task.assert_called_once_with(
            countdown=5, args=[experiment.kinto_collection]
        )
        self.mock_remove_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.END_ENROLLMENT_REQUEST,
            SlackConstants.EmojiReaction.PENDING,
        )
        self.mock_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.END_ENROLLMENT_REQUEST,
            SlackConstants.EmojiReaction.APPROVE,
        )

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.DRAFT,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.IDLE,
                True,
            ),
        ]
    )
    def test_invalid_transition(self, status, status_next, publish_status, is_paused):
        experiment = NimbusExperimentFactory.create(
            status=status,
            status_next=status_next,
            publish_status=publish_status,
            is_paused=is_paused,
        )
        form = ApproveEndEnrollmentForm(
            data={}, instance=experiment, request=self.request
        )
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Cannot perform this action: experiment must be in state",
            form.errors["__all__"][0],
        )


class TestLiveToCompleteForm(
    SlackEmojiMockMixin, SlackNotificationMockMixin, RequestFormTestCase
):
    def test_valid_transition(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_paused=False,
        )
        form = LiveToCompleteForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.COMPLETE)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.REVIEW)
        self.assertFalse(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("requested review to end experiment", changelog.message)

    def test_valid_transition_paused(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_paused=True,
        )
        form = LiveToCompleteForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.COMPLETE)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.REVIEW)
        self.assertTrue(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("requested review to end experiment", changelog.message)

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.DRAFT,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                True,
            ),
            (
                NimbusExperiment.Status.COMPLETE,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
        ]
    )
    def test_invalid_transition(self, status, status_next, publish_status, is_paused):
        experiment = NimbusExperimentFactory.create(
            status=status,
            status_next=status_next,
            publish_status=publish_status,
            is_paused=is_paused,
        )
        form = LiveToCompleteForm(data={}, instance=experiment, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Cannot perform this action: experiment must be in state",
            form.errors["__all__"][0],
        )

    def test_skips_slack_when_disabled(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            enable_review_slack_notifications=False,
        )
        form = LiveToCompleteForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        self.mock_slack_task.assert_not_called()

    def test_sends_slack_when_enabled(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            enable_review_slack_notifications=True,
        )
        form = LiveToCompleteForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        self.mock_slack_task.assert_called_once()


class TestApproveEndExperimentForm(
    KintoPushQueueMockMixin, SlackEmojiMockMixin, RequestFormTestCase
):
    def test_valid_transition(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.COMPLETE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=True,
        )
        form = ApproveEndExperimentForm(
            data={}, instance=experiment, request=self.request
        )
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.COMPLETE)
        self.assertEqual(
            experiment.publish_status, NimbusExperiment.PublishStatus.APPROVED
        )
        self.assertTrue(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("approved the end experiment request", changelog.message)
        self.mock_push_task.assert_called_once_with(
            countdown=5, args=[experiment.kinto_collection]
        )
        self.mock_remove_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.END_EXPERIMENT_REQUEST,
            SlackConstants.EmojiReaction.PENDING,
        )
        self.mock_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.END_EXPERIMENT_REQUEST,
            SlackConstants.EmojiReaction.APPROVE,
        )

    def test_valid_transition_not_paused(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.COMPLETE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=False,
        )
        form = ApproveEndExperimentForm(
            data={}, instance=experiment, request=self.request
        )
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.COMPLETE)
        self.assertEqual(
            experiment.publish_status, NimbusExperiment.PublishStatus.APPROVED
        )
        self.assertFalse(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("approved the end experiment request", changelog.message)
        self.mock_push_task.assert_called_once_with(
            countdown=5, args=[experiment.kinto_collection]
        )
        self.mock_remove_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.END_EXPERIMENT_REQUEST,
            SlackConstants.EmojiReaction.PENDING,
        )
        self.mock_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.END_EXPERIMENT_REQUEST,
            SlackConstants.EmojiReaction.APPROVE,
        )

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.DRAFT,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                True,
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.COMPLETE,
                NimbusExperiment.PublishStatus.IDLE,
                True,
            ),
        ]
    )
    def test_invalid_transition(self, status, status_next, publish_status, is_paused):
        experiment = NimbusExperimentFactory.create(
            status=status,
            status_next=status_next,
            publish_status=publish_status,
            is_paused=is_paused,
        )
        form = ApproveEndExperimentForm(
            data={}, instance=experiment, request=self.request
        )
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Cannot perform this action: experiment must be in state",
            form.errors["__all__"][0],
        )


class TestCancelEndEnrollmentForm(
    CancelEmojiTestMixin, SlackEmojiMockMixin, RequestFormTestCase
):
    def test_valid_transition(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=True,
        )
        form = CancelEndEnrollmentForm(
            data={"changelog_message": "Enrollment should continue."},
            instance=experiment,
            request=self.request,
        )
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)
        self.assertFalse(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn(
            "rejected the review with reason: Enrollment should continue.",
            changelog.message,
        )

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.DRAFT,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.IDLE,
                True,
            ),
        ]
    )
    def test_invalid_transition(self, status, status_next, publish_status, is_paused):
        experiment = NimbusExperimentFactory.create(
            status=status,
            status_next=status_next,
            publish_status=publish_status,
            is_paused=is_paused,
        )
        form = CancelEndEnrollmentForm(data={}, instance=experiment, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Cannot perform this action: experiment must be in state",
            form.errors["__all__"][0],
        )

    def test_cancel_end_enrollment_request(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=True,
        )

        form = CancelEndEnrollmentForm(
            data={
                "cancel_message": "Cancelled end enrollment request.",
            },
            instance=experiment,
            request=self.request,
        )
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)
        self.assertFalse(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("Cancelled end enrollment request.", changelog.message)


class TestCancelEndExperimentForm(
    CancelEmojiTestMixin, SlackEmojiMockMixin, RequestFormTestCase
):
    def test_valid_transition(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.COMPLETE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=True,
        )
        form = CancelEndExperimentForm(
            data={"changelog_message": "Experiment should continue."},
            instance=experiment,
            request=self.request,
        )
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)
        self.assertTrue(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn(
            "rejected the review with reason: Experiment should continue.",
            changelog.message,
        )

    def test_valid_transition_not_paused(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.COMPLETE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=False,
        )
        form = CancelEndExperimentForm(
            data={"changelog_message": "Experiment should continue."},
            instance=experiment,
            request=self.request,
        )
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)
        self.assertFalse(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn(
            "rejected the review with reason: Experiment should continue.",
            changelog.message,
        )

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.DRAFT,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.COMPLETE,
                NimbusExperiment.PublishStatus.IDLE,
                True,
            ),
        ]
    )
    def test_invalid_transition(self, status, status_next, publish_status, is_paused):
        experiment = NimbusExperimentFactory.create(
            status=status,
            status_next=status_next,
            publish_status=publish_status,
            is_paused=is_paused,
        )
        form = CancelEndExperimentForm(data={}, instance=experiment, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Cannot perform this action: experiment must be in state",
            form.errors["__all__"][0],
        )

    def test_cancel_end_experiment_request(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.COMPLETE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=True,
        )

        form = CancelEndExperimentForm(
            data={
                "cancel_message": "Cancelled end experiment request.",
            },
            instance=experiment,
            request=self.request,
        )
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)
        self.assertTrue(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("Cancelled end experiment request.", changelog.message)
