import datetime
import json
from decimal import Decimal
from unittest import mock
from unittest.mock import patch

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import resolve, reverse
from django.utils import timezone
from django.utils.dateformat import format as date_format
from django.utils.html import escape
from parameterized import parameterized

from experimenter.base.models import SiteFlag, SiteFlagNameChoices
from experimenter.base.tests.factories import (
    CountryFactory,
    LanguageFactory,
    LocaleFactory,
)
from experimenter.experiments.constants import (
    EXTERNAL_URLS,
    NimbusConstants,
)
from experimenter.experiments.models import (
    NimbusBranchFeatureValue,
    NimbusBranchScreenshot,
    NimbusExperiment,
    NimbusRolloutPlanTemplate,
)
from experimenter.experiments.tests.factories import (
    TINY_PNG,
    NimbusBranchScreenshotFactory,
    NimbusChangeLogFactory,
    NimbusDocumentationLinkFactory,
    NimbusExperimentFactory,
    NimbusFeatureConfigFactory,
    NimbusRolloutPhaseFactory,
    TagFactory,
)
from experimenter.kinto.tasks import nimbus_check_kinto_push_queue_by_collection
from experimenter.metrics import NimbusMetrics
from experimenter.metrics.tests import mock_nimbus_metrics
from experimenter.nimbus_ui.constants import NimbusUIConstants
from experimenter.nimbus_ui.new.forms import (
    AnalysisCardForm,
    AudienceCardForm,
    ExperimentPlanCardForm,
    NimbusDeliveryCreateForm,
    NimbusDeliverySidebarCloneForm,
    OverviewCardForm,
    QAStatusCardForm,
    RisksCardForm,
    SignoffCardForm,
)
from experimenter.nimbus_ui.new.views import RolloutSetupProgressMixin
from experimenter.nimbus_ui.templatetags.error_helpers import (
    flatten_errors,
    get_branch_review_errors,
)
from experimenter.nimbus_ui.tests.test_new_forms import BranchesPostDataMixin
from experimenter.openidc.tests.factories import UserFactory
from experimenter.outcomes import Outcomes
from experimenter.segments import Segments
from experimenter.targeting.constants import NimbusTargetingConfig


class AuthTestCase(TestCase):
    maxDiff = None

    def setUp(self):
        super().setUp()
        self.user = UserFactory.create(email="user@example.com")
        self.client.defaults[settings.OPENIDC_EMAIL_HEADER] = self.user.email
        self.new_delivery_menu_flag = SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )

    def disable_new_delivery_menu(self):
        self.new_delivery_menu_flag.delete()


class TestNimbusDeliveryCreateView(AuthTestCase):
    def test_invalid_post_renders_form_errors(self):
        response = self.client.post(
            reverse("nimbus-ui-create"),
            {
                "name": "$.",
                "hypothesis": "test",
                "application": NimbusExperiment.Application.DESKTOP,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("name", response.context["form"].errors)
        self.assertNotIn("HX-Redirect", response.headers)

    def test_post_creates_experiment(self):
        response = self.client.post(
            reverse("nimbus-ui-create"),
            {
                "name": "Test Experiment",
                "hypothesis": "test",
                "application": NimbusExperiment.Application.DESKTOP,
            },
        )

        experiment = NimbusExperiment.objects.get(slug="test-experiment")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["HX-Redirect"],
            reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug}),
        )
        self.assertFalse(experiment.is_rollout)
        self.assertEqual(experiment.hypothesis, "test")
        self.assertEqual(experiment.application, NimbusExperiment.Application.DESKTOP)
        self.assertEqual(experiment.owner, self.user)


class TestNimbusRolloutsCreateView(AuthTestCase):
    def test_create_button_hidden_when_flag_is_unset(self):
        self.disable_new_delivery_menu()

        response = self.client.get(reverse("nimbus-ui-home"))

        self.assertNotContains(response, 'id="new-delivery-button"')
        self.assertNotContains(response, 'id="create-new-rollout-button"')
        self.assertNotContains(response, 'id="create-new-labs-button"')
        self.assertContains(response, 'id="create-new-button"')

    def test_new_delivery_menu_shown_when_flag_is_enabled(self):
        response = self.client.get(reverse("nimbus-ui-home"))

        self.assertContains(response, 'id="new-delivery-button"')
        self.assertContains(response, 'id="create-new-experiment-button"')
        self.assertContains(response, 'id="create-new-rollout-button"')
        self.assertContains(response, 'id="create-new-labs-button"')
        self.assertNotContains(response, 'id="create-new-button"')

    def test_post_creates_rollout_when_flag_is_enabled(self):
        response = self.client.post(
            reverse("nimbus-ui-new-create-rollout"),
            {
                "name": "Test Rollout",
                "hypothesis": "test",
                "application": NimbusExperiment.Application.DESKTOP,
            },
        )

        rollout = NimbusExperiment.objects.get(slug="test-rollout")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["HX-Redirect"],
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": rollout.slug}),
        )
        self.assertTrue(rollout.is_rollout)
        self.assertEqual(rollout.owner, self.user)
        self.assertEqual(rollout.branches.count(), 1)
        self.assertEqual(rollout.reference_branch.name, "Control")


class TestNimbusFirefoxLabsCreateView(AuthTestCase):
    def test_post_creates_labs_and_redirects_to_legacy_detail(self):
        response = self.client.post(
            reverse("nimbus-ui-new-create-labs"),
            {
                "name": "Test Labs",
                "hypothesis": "test",
                "application": NimbusExperiment.Application.DESKTOP,
            },
        )

        labs = NimbusExperiment.objects.get(slug="test-labs")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["HX-Redirect"],
            reverse("nimbus-ui-detail", kwargs={"slug": labs.slug}),
        )
        self.assertTrue(labs.is_firefox_labs_opt_in)
        self.assertTrue(labs.is_rollout)
        self.assertEqual(labs.owner, self.user)
        self.assertEqual(labs.branches.count(), 1)
        self.assertEqual(labs.reference_branch.name, "Control")

    def test_post_rejects_application_without_labs_support(self):
        response = self.client.post(
            reverse("nimbus-ui-new-create-labs"),
            {
                "name": "Test Labs",
                "hypothesis": "test",
                "application": NimbusExperiment.Application.IOS,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("application", response.context["form"].errors)
        self.assertNotIn("HX-Redirect", response.headers)
        self.assertFalse(NimbusExperiment.objects.filter(slug="test-labs").exists())

    def test_new_rollout_ui_returns_404_for_labs(self):
        labs = NimbusExperimentFactory.create(
            slug="test-labs",
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="test-fx-labs-title",
            firefox_labs_description="test-fx-labs-description",
            firefox_labs_group="group",
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": labs.slug})
        )

        self.assertEqual(response.status_code, 404)


class TestOldRolloutUIRedirectMixin(AuthTestCase):
    GET_URL_NAMES = [
        "new-nimbus-ui-rollout-detail",
        "nimbus-ui-new-search-tags",
        "nimbus-ui-new-search-subscribers",
    ]

    POST_URL_NAMES = [
        "nimbus-ui-new-update-overview",
        "nimbus-ui-new-update-risks",
        "nimbus-ui-new-update-rollout-features",
        "nimbus-ui-new-update-audience",
        "nimbus-ui-new-update-qa",
        "nimbus-ui-new-update-signoff",
        "nimbus-ui-new-update-schedule",
        "nimbus-ui-new-create-documentation-link",
        "nimbus-ui-new-delete-documentation-link",
        "nimbus-ui-new-create-rollout-screenshot",
        "nimbus-ui-new-upload-rollout-screenshot",
        "nimbus-ui-new-delete-rollout-screenshot",
        "nimbus-ui-new-create-rollout-phase",
        "nimbus-ui-new-delete-rollout-phase",
        "nimbus-ui-new-create-rollout-plan",
        "nimbus-ui-new-apply-rollout-plan",
        "nimbus-ui-new-add-tag",
        "nimbus-ui-new-remove-tag",
        "nimbus-ui-new-add-subscriber",
        "nimbus-ui-new-remove-subscriber",
        "nimbus-ui-new-subscribe",
        "nimbus-ui-new-unsubscribe",
        "nimbus-ui-new-clone",
        "nimbus-ui-new-promote-to-experiment",
        "nimbus-ui-new-promote-to-rollout",
        "nimbus-ui-new-toggle-archive",
        "nimbus-ui-new-toggle-review-slack-notifications",
        "nimbus-ui-new-draft-to-review-rollout",
    ]

    @parameterized.expand([*GET_URL_NAMES, *POST_URL_NAMES])
    def test_get_redirects_to_old_ui_when_flag_disabled(self, url_name):
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=self.user,
            is_rollout=True,
        )
        self.disable_new_delivery_menu()

        response = self.client.get(reverse(url_name, kwargs={"slug": rollout.slug}))

        self.assertRedirects(
            response,
            reverse("nimbus-ui-detail", kwargs={"slug": rollout.slug}),
        )

    @parameterized.expand([*GET_URL_NAMES, *POST_URL_NAMES])
    def test_htmx_get_redirects_to_old_ui_when_flag_disabled(self, url_name):
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=self.user,
            is_rollout=True,
        )
        self.disable_new_delivery_menu()

        response = self.client.get(
            reverse(url_name, kwargs={"slug": rollout.slug}),
            headers={"Hx-Request": "true"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["HX-Redirect"],
            reverse("nimbus-ui-detail", kwargs={"slug": rollout.slug}),
        )

    @parameterized.expand(POST_URL_NAMES)
    def test_htmx_post_redirects_to_old_ui_when_flag_disabled(self, url_name):
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=self.user,
            is_rollout=True,
        )
        self.disable_new_delivery_menu()

        response = self.client.post(
            reverse(url_name, kwargs={"slug": rollout.slug}),
            {},
            headers={"Hx-Request": "true"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["HX-Redirect"],
            reverse("nimbus-ui-detail", kwargs={"slug": rollout.slug}),
        )

    @parameterized.expand(POST_URL_NAMES)
    def test_non_htmx_post_redirects_to_old_ui_when_flag_disabled(self, url_name):
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=self.user,
            is_rollout=True,
        )
        self.disable_new_delivery_menu()

        response = self.client.post(reverse(url_name, kwargs={"slug": rollout.slug}), {})

        self.assertRedirects(
            response,
            reverse("nimbus-ui-detail", kwargs={"slug": rollout.slug}),
        )

    @parameterized.expand(GET_URL_NAMES)
    def test_get_does_not_redirect_when_flag_enabled(self, url_name):
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=self.user,
            is_rollout=True,
        )

        response = self.client.get(reverse(url_name, kwargs={"slug": rollout.slug}))

        self.assertEqual(response.status_code, 200)

    SHARED_GET_URL_NAMES = [
        "nimbus-ui-new-search-tags",
        "nimbus-ui-new-search-subscribers",
    ]

    @parameterized.expand(SHARED_GET_URL_NAMES)
    def test_get_does_not_redirect_experiment_when_flag_disabled(self, url_name):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=self.user,
            is_rollout=False,
        )
        self.disable_new_delivery_menu()

        response = self.client.get(reverse(url_name, kwargs={"slug": experiment.slug}))

        self.assertEqual(response.status_code, 200)

    @parameterized.expand(SHARED_GET_URL_NAMES)
    def test_get_redirects_labs_rollout_to_old_ui_when_flag_enabled(self, url_name):
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=self.user,
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="test-fx-labs-title",
            firefox_labs_description="test-fx-labs-description",
            firefox_labs_group="group",
        )

        response = self.client.get(reverse(url_name, kwargs={"slug": rollout.slug}))

        self.assertRedirects(
            response,
            reverse("nimbus-ui-detail", kwargs={"slug": rollout.slug}),
        )


class TestRolloutStatusUpdateViews(AuthTestCase):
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
        self.mock_emoji_task = patch(
            "experimenter.slack.tasks.add_emoji_to_message_async.delay"
        ).start()
        self.mock_remove_emoji_task = patch(
            "experimenter.slack.tasks.remove_emoji_from_message_async.delay"
        ).start()
        self.addCleanup(self.mock_preview_task.stop)
        self.addCleanup(self.mock_allocate_bucket_range.stop)
        self.addCleanup(self.mock_kinto_push_queue.stop)
        self.addCleanup(self.mock_emoji_task.stop)
        self.addCleanup(self.mock_remove_emoji_task.stop)

    @parameterized.expand(
        [
            # Draft -> Preview
            (
                "nimbus-ui-new-draft-to-preview-rollout",
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.Status.PREVIEW,
                None,
                NimbusExperiment.PublishStatus.IDLE,
            ),
            # Draft -> Review
            (
                "nimbus-ui-new-draft-to-review-rollout",
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
            ),
            # Preview -> Draft
            (
                "nimbus-ui-new-preview-to-draft-rollout",
                NimbusExperiment.Status.PREVIEW,
                NimbusExperiment.Status.DRAFT,
                None,
                NimbusExperiment.PublishStatus.IDLE,
            ),
            # Live -> Live
            (
                "nimbus-ui-new-advance-phase-review-rollout",
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
            ),
            # Live -> Disabled
            (
                "nimbus-ui-new-live-to-disabled-rollout",
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.DISABLED,
                NimbusExperiment.PublishStatus.REVIEW,
            ),
            # Disabled -> Live
            (
                "nimbus-ui-new-disabled-to-live-rollout",
                NimbusExperiment.Status.DISABLED,
                NimbusExperiment.Status.DISABLED,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
            ),
        ]
    )
    def test_valid_submission(
        self,
        url_name,
        initial_status,
        expected_status,
        expected_status_next,
        expected_publish_status,
    ):
        form_class = resolve(
            reverse(url_name, kwargs={"slug": "test"})
        ).func.view_class.form_class
        experiment = NimbusExperimentFactory.create(
            status=initial_status,
            status_next=form_class.required_status_next,
            publish_status=form_class.required_publish_status,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)

        response = self.client.post(reverse(url_name, kwargs={"slug": experiment.slug}))

        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, expected_status)
        self.assertEqual(experiment.status_next, expected_status_next)
        self.assertEqual(experiment.publish_status, expected_publish_status)

    def test_draft_to_preview_stages_the_phase_population(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
            population_percent=Decimal("0"),
        )
        NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=Decimal("100")
        )

        self.client.post(
            reverse(
                "nimbus-ui-new-draft-to-preview-rollout",
                kwargs={"slug": experiment.slug},
            )
        )

        experiment.refresh_from_db()
        self.assertEqual(experiment.population_percent, Decimal("100"))
        self.mock_allocate_bucket_range.assert_called_once()

    def test_preview_to_draft_reverts_the_staged_phase(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
            population_percent=Decimal("0"),
        )
        NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=Decimal("100")
        )

        self.client.post(
            reverse(
                "nimbus-ui-new-draft-to-preview-rollout",
                kwargs={"slug": experiment.slug},
            )
        )
        self.client.post(
            reverse(
                "nimbus-ui-new-preview-to-draft-rollout",
                kwargs={"slug": experiment.slug},
            )
        )

        experiment.refresh_from_db()
        self.assertIsNone(experiment.rollout_phase_next)
        self.assertEqual(experiment.population_percent, Decimal("0"))

    def test_htmx_transition_refreshes_page(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
        )

        response = self.client.post(
            reverse(
                "nimbus-ui-new-draft-to-preview-rollout",
                kwargs={"slug": experiment.slug},
            ),
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["HX-Refresh"], "true")

    def test_htmx_invalid_rollout_launch_shows_status_changed_toast(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
            risk_brand=None,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)

        response = self.client.post(
            reverse(
                "nimbus-ui-new-draft-to-review-rollout",
                kwargs={"slug": experiment.slug},
            ),
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            NimbusUIConstants.TOAST_STATUS_CHANGED, response.headers["HX-Trigger"]
        )

    def test_htmx_cancel_after_approval_shows_error_toast(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.APPROVED,
            is_rollout=True,
        )

        response = self.client.post(
            reverse(
                "nimbus-ui-new-draft-review-to-reject-rollout",
                kwargs={"slug": experiment.slug},
            ),
            {"cancel_message": "cancelled the review request"},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Waiting for Remote Settings")
        self.assertNotContains(response, "rollout-review-cancel-btn")
        self.assertIn(
            NimbusUIConstants.TOAST_STATUS_CHANGED, response.headers["HX-Trigger"]
        )
        experiment.refresh_from_db()
        self.assertEqual(
            experiment.publish_status, NimbusExperiment.PublishStatus.APPROVED
        )

    def test_non_htmx_transition_renders_response(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
        )

        response = self.client.post(
            reverse(
                "nimbus-ui-new-draft-to-preview-rollout",
                kwargs={"slug": experiment.slug},
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("HX-Refresh", response.headers)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.PREVIEW)

    @parameterized.expand(
        [
            # Approve Draft -> Live review.
            (
                "nimbus-ui-new-draft-review-to-approve-rollout",
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.APPROVED,
            ),
            # Reject Draft -> Live review.
            (
                "nimbus-ui-new-draft-review-to-reject-rollout",
                NimbusExperiment.Status.DRAFT,
                None,
                NimbusExperiment.PublishStatus.IDLE,
            ),
        ]
    )
    def test_draft_review_submission(
        self,
        url_name,
        expected_status,
        expected_status_next,
        expected_publish_status,
    ):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)

        response = self.client.post(reverse(url_name, kwargs={"slug": experiment.slug}))

        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, expected_status)
        self.assertEqual(experiment.status_next, expected_status_next)
        self.assertEqual(experiment.publish_status, expected_publish_status)

    def test_invalid_rollout_cannot_request_launch(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
            risk_brand=None,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)

        response = self.client.post(
            reverse(
                "nimbus-ui-new-draft-to-review-rollout",
                kwargs={"slug": experiment.slug},
            )
        )

        experiment.refresh_from_db()
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)
        self.assertIn(
            NimbusUIConstants.ERROR_INVALID_ROLLOUT_LAUNCH,
            response.context["update_status_form_errors"],
        )

    def test_htmx_progress_card_renders_fragment(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_paused=False,
            is_rollout=True,
        )

        response = self.client.get(
            reverse(
                "nimbus-ui-new-live-to-disabled-rollout",
                kwargs={"slug": experiment.slug},
            ),
            {"fragment": "progress_card"},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "nimbus_experiments/launch_controls_v2.html")

    def test_invalid_submission_adds_status_form_errors_to_context(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_paused=False,
            is_rollout=True,
        )

        response = self.client.post(
            reverse(
                "nimbus-ui-new-live-to-disabled-rollout",
                kwargs={"slug": experiment.slug},
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "Cannot perform this action: experiment must be in state",
            response.context["update_status_form_errors"][0],
        )

    def test_launch_request_shows_cancel_action_to_requester(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)

        self.client.post(
            reverse(
                "nimbus-ui-new-draft-to-review-rollout",
                kwargs={"slug": experiment.slug},
            )
        )
        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertContains(response, 'id="rollout-review-cancel-btn"')
        self.assertContains(
            response,
            reverse(
                "nimbus-ui-new-draft-review-to-reject-rollout",
                kwargs={"slug": experiment.slug},
            ),
        )

    def test_duplicate_phase_resume_submission_creates_phase_and_requests_review(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DISABLED,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        final_phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=25
        )
        experiment.rollout_phase = final_phase
        experiment.save()

        response = self.client.post(
            reverse(
                "nimbus-ui-new-disabled-to-live-duplicate-phase-rollout",
                kwargs={"slug": experiment.slug},
            )
        )

        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        duplicated_phase = experiment.rollout_phases.last()
        self.assertEqual(experiment.rollout_phases.count(), 2)
        self.assertNotEqual(duplicated_phase, final_phase)
        self.assertEqual(
            duplicated_phase.population_percent, final_phase.population_percent
        )
        self.assertEqual(experiment.status, NimbusExperiment.Status.DISABLED)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.REVIEW)

    def test_duplicate_phase_resume_submission_without_current_phase_is_invalid(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DISABLED,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )

        response = self.client.post(
            reverse(
                "nimbus-ui-new-disabled-to-live-duplicate-phase-rollout",
                kwargs={"slug": experiment.slug},
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            NimbusUIConstants.ERROR_ROLLOUT_REENABLE_REQUIRES_CURRENT_PHASE,
            response.context["update_status_form_errors"],
        )
        experiment.refresh_from_db()
        self.assertEqual(experiment.rollout_phases.count(), 0)
        self.assertIsNone(experiment.status_next)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)


class TestRolloutSetupProgressMixin(TestCase):
    @parameterized.expand(
        [
            ([{"image": ["This field may not be blank."]}], True),
            ([{}], False),
        ]
    )
    def test_split_branch_screenshot_errors_handles_list_shaped_screenshots(
        self, screenshots, expect_screenshot_errors
    ):
        field_errors = RolloutSetupProgressMixin().split_branch_screenshot_errors(
            {"reference_branch": {"screenshots": screenshots}}
        )

        self.assertNotIn("reference_branch", field_errors)
        self.assertEqual(
            "reference_branch_screenshots" in field_errors, expect_screenshot_errors
        )


class NewViewTestMixin:
    def assertResponseUsesForm(self, response, form_class):
        self.assertIsInstance(response.context["form"], form_class)
        self.assertEqual(
            response.context["cancel_url"],
            reverse(
                "new-nimbus-ui-rollout-detail",
                kwargs={"slug": response.context["experiment"].slug},
            ),
        )

    def overview_data(self, experiment, documentation_link=None, **overrides):
        data = {
            "name": experiment.name,
            "hypothesis": experiment.hypothesis,
            "public_description": experiment.public_description,
            "application": experiment.application,
            "documentation_links-TOTAL_FORMS": "0",
            "documentation_links-INITIAL_FORMS": "0",
        }
        if documentation_link:
            data.update(
                {
                    "documentation_links-TOTAL_FORMS": "1",
                    "documentation_links-INITIAL_FORMS": "1",
                    "documentation_links-0-id": documentation_link.id,
                    "documentation_links-0-title": (
                        NimbusExperiment.DocumentationLink.DESIGN_DOC.value
                    ),
                    "documentation_links-0-link": "https://www.example.com",
                }
            )
        data.update(overrides)
        return data

    def audience_data(
        self, application=NimbusExperiment.Application.DESKTOP, **overrides
    ):
        targeting_config_slugs = [
            targeting.slug
            for targeting in NimbusTargetingConfig.targeting_configs
            if application.name in targeting.application_choice_names
        ]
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
            "targeting_config_slug": (
                targeting_config_slugs[0]
                if targeting_config_slugs
                else NimbusExperiment.TargetingConfig.NO_TARGETING
            ),
            "is_localized": False,
        }
        data.update(overrides)
        return data


class TestDeliveryTypeWording(TestCase):
    def test_delivery_type_defaults_to_rollout(self):
        user = UserFactory.create(email="user@example.com")
        self.client.defaults[settings.OPENIDC_EMAIL_HEADER] = user.email
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name, value=True
        )
        experiment = NimbusExperimentFactory.create(is_rollout=True)

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(
            response.context["delivery_type"], NimbusUIConstants.DELIVERY_ROLLOUT
        )
        self.assertContains(response, "Clone Rollout")
        self.assertContains(response, NimbusUIConstants.APPLICATION_TOOLTIP)


class TestNimbusRolloutDetailView(AuthTestCase):
    @parameterized.expand([(True, False), (None, True)])
    def test_setup_issues_disable_resume_button(self, risk_brand, expect_disabled):
        experiment = NimbusExperimentFactory.create(
            is_rollout=True,
            status=NimbusExperiment.Status.DISABLED,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
            risk_brand=risk_brand,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        resume_url = reverse(
            "nimbus-ui-new-disabled-to-live-rollout", kwargs={"slug": experiment.slug}
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertContains(response, 'id="rollout-resume-btn"')
        if expect_disabled:
            self.assertNotContains(response, resume_url)
            self.assertContains(response, NimbusUIConstants.ROLLOUT_HAS_ISSUES_TOOLTIP)
        else:
            self.assertContains(response, resume_url)

    @parameterized.expand([(True, False), (None, True)])
    def test_setup_issues_disable_duplicate_phase_button(
        self, risk_brand, expect_disabled
    ):
        experiment = NimbusExperimentFactory.create(
            is_rollout=True,
            status=NimbusExperiment.Status.DISABLED,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
            risk_brand=risk_brand,
        )
        final_phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=10
        )
        experiment.rollout_phase = final_phase
        experiment.save()
        duplicate_phase_url = reverse(
            "nimbus-ui-new-disabled-to-live-duplicate-phase-rollout",
            kwargs={"slug": experiment.slug},
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertContains(response, 'id="rollout-duplicate-phase-accept-btn"')
        if expect_disabled:
            self.assertNotContains(response, duplicate_phase_url)
            self.assertContains(response, NimbusUIConstants.ROLLOUT_HAS_ISSUES_TOOLTIP)
        else:
            self.assertContains(response, duplicate_phase_url)

    @parameterized.expand([(True, False), (None, True)])
    def test_setup_issues_disable_advance_phase_button(self, risk_brand, expect_disabled):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
            risk_brand=risk_brand,
        )
        today = datetime.date.today()
        current_phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=10,
            start_date=today,
            end_date=today + datetime.timedelta(days=7),
        )
        NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=20,
            start_date=today + datetime.timedelta(days=7),
            end_date=today + datetime.timedelta(days=14),
        )
        experiment.rollout_phase = current_phase
        experiment.save()
        advance_url = reverse(
            "nimbus-ui-new-advance-phase-review-rollout", kwargs={"slug": experiment.slug}
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertContains(response, 'id="rollout-next-phase-btn"')
        if expect_disabled:
            self.assertNotContains(response, advance_url)
            self.assertContains(response, NimbusUIConstants.ROLLOUT_HAS_ISSUES_TOOLTIP)
        else:
            self.assertContains(response, advance_url)

    def test_ready_rollout_shows_preview_and_launch_actions(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertContains(response, 'id="rollout-preview-btn"')
        self.assertContains(response, 'id="rollout-launch-btn"')
        self.assertContains(
            response,
            reverse(
                "nimbus-ui-new-draft-to-review-rollout",
                kwargs={"slug": experiment.slug},
            ),
        )
        self.assertContains(response, "Not launched")

    def test_pref_flips_rollout_disables_only_the_preview_button(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    slug=NimbusConstants.DESKTOP_PREFFLIPS_SLUG,
                    application=NimbusExperiment.Application.DESKTOP,
                )
            ],
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertFalse(experiment.can_publish_to_preview)
        self.assertContains(
            response, NimbusUIConstants.ROLLOUT_PREVIEW_UNSUPPORTED_TOOLTIP
        )
        self.assertNotContains(
            response,
            reverse(
                "nimbus-ui-new-draft-to-preview-rollout",
                kwargs={"slug": experiment.slug},
            ),
        )
        self.assertContains(
            response,
            reverse(
                "nimbus-ui-new-draft-to-review-rollout",
                kwargs={"slug": experiment.slug},
            ),
        )

    @parameterized.expand(
        [
            (NimbusExperiment.Status.LIVE,),
            (NimbusExperiment.Status.DISABLED,),
        ]
    )
    def test_launched_rollout_hides_preview_and_enrollment_buttons(self, status):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING, is_rollout=True
        )
        experiment.status = status
        experiment.save()

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertNotContains(response, 'id="rollout-preview-btn"')
        self.assertNotContains(response, 'id="rollout-launch-btn"')
        self.assertNotContains(response, 'id="rollout-request-enrollment-btn"')
        self.assertNotContains(response, "Not launched")

    def test_review_pending_disables_setup_buttons_and_hides_other_stages(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_REVIEW_REQUESTED, is_rollout=True
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertContains(response, 'id="rollout-preview-btn"')
        self.assertContains(response, 'id="rollout-launch-btn"')
        self.assertContains(response, NimbusUIConstants.ROLLOUT_REVIEW_PENDING_TOOLTIP)
        for url_name in (
            "nimbus-ui-new-draft-to-preview-rollout",
            "nimbus-ui-new-draft-to-review-rollout",
        ):
            self.assertNotContains(
                response, reverse(url_name, kwargs={"slug": experiment.slug})
            )
        self.assertNotContains(response, 'id="rollout-back-to-setup-btn"')
        self.assertNotContains(response, 'id="rollout-request-enrollment-btn"')

    def test_preview_rollout_shows_only_preview_stage_buttons(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PREVIEW,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertContains(response, 'id="rollout-back-to-setup-btn"')
        self.assertContains(response, 'id="rollout-request-enrollment-btn"')
        self.assertNotContains(response, 'id="rollout-preview-btn"')
        self.assertNotContains(response, 'id="rollout-launch-btn"')

    @parameterized.expand(
        [
            (NimbusExperiment.PublishStatus.REVIEW,),
            (NimbusExperiment.PublishStatus.APPROVED,),
            (NimbusExperiment.PublishStatus.WAITING,),
        ]
    )
    def test_rollout_actions_disabled_while_disable_transition_pending(
        self, publish_status
    ):
        experiment = NimbusExperimentFactory.create(
            is_rollout=True,
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.DISABLED,
            publish_status=publish_status,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment)

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, NimbusUIConstants.ROLLOUT_REVIEW_PENDING_TOOLTIP)
        for url_name in (
            "nimbus-ui-new-live-to-disabled-rollout",
            "nimbus-ui-new-advance-phase-review-rollout",
        ):
            self.assertNotContains(
                response, reverse(url_name, kwargs={"slug": experiment.slug})
            )

    @parameterized.expand(
        [
            (NimbusExperiment.Version.FIREFOX_100, False),
            (NimbusExperiment.Version.FIREFOX_156, True),
        ]
    )
    def test_resume_button_disabled_below_min_reenable_version(
        self, firefox_min_version, expected_enabled
    ):
        experiment = NimbusExperimentFactory.create(
            is_rollout=True,
            status=NimbusExperiment.Status.DISABLED,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=firefox_min_version,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment)
        reenable_url = reverse(
            "nimbus-ui-new-disabled-to-live-rollout", kwargs={"slug": experiment.slug}
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="rollout-resume-btn"')
        if expected_enabled:
            self.assertContains(response, reenable_url)
        else:
            self.assertNotContains(response, reenable_url)

    def test_rollout_targeting_multiple_collections_renders_with_errors(self):
        default_feature = NimbusFeatureConfigFactory.create(
            slug="abouthomecache",
            application=NimbusExperiment.Application.DESKTOP,
        )
        secure_feature = NimbusFeatureConfigFactory.create(
            slug="prefFlips",
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_139,
            feature_configs=[default_feature, secure_feature],
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["uses_secure_collection"])
        self.assertEqual(
            response.context["validation_errors"]["feature_configs"],
            [
                NimbusConstants.ERROR_INCOMPATIBLE_FEATURES,
                NimbusConstants.ERROR_FEATURE_TARGET_COLLECTION.format(
                    feature_id="abouthomecache",
                    collection=settings.KINTO_COLLECTION_NIMBUS_DESKTOP,
                ),
                NimbusConstants.ERROR_FEATURE_TARGET_COLLECTION.format(
                    feature_id="prefFlips",
                    collection=settings.KINTO_COLLECTION_NIMBUS_SECURE,
                ),
            ],
        )
        self.assertContains(response, NimbusConstants.ERROR_INCOMPATIBLE_FEATURES)
        features_issues = [
            group
            for group in response.context["setup_issues"]
            if group["card_id"] == "rollout-features"
        ]
        self.assertEqual(len(features_issues), 1, response.context["setup_issues"])
        self.assertIn(
            NimbusConstants.ERROR_INCOMPATIBLE_FEATURES,
            [
                message
                for field in features_issues[0]["fields"]
                for message in field["messages"]
            ],
        )
        self.assertNotContains(
            response,
            reverse(
                "nimbus-ui-new-draft-to-review-rollout", kwargs={"slug": experiment.slug}
            ),
        )

    def test_get_returns_new_rollout_detail_context(self):
        tag = TagFactory.create()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/rollout_detail.html")
        self.assertEqual(response.context["experiment"], experiment)
        self.assertIsInstance(
            response.context["clone_form"], NimbusDeliverySidebarCloneForm
        )
        self.assertIsInstance(response.context["create_form"], NimbusDeliveryCreateForm)
        self.assertIn(tag, response.context["all_tags"])
        self.assertTrue(response.context["sidebar_links"])

    def test_setup_progress_complete_when_review_valid(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.context["setup_completion_percent"], 100)
        self.assertEqual(response.context["setup_issues_count"], 0)
        self.assertEqual(response.context["setup_issues"], [])

    def test_setup_progress_reports_schedule_phase_issues(self):
        for populations, expected_message in [
            ([], NimbusConstants.ERROR_ROLLOUT_NO_PHASES),
            ([0, 50], NimbusConstants.ERROR_ROLLOUT_FIRST_PHASE_ZERO),
        ]:
            experiment = NimbusExperimentFactory.create_with_lifecycle(
                NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
                is_rollout=True,
                firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            )
            for population_percent in populations:
                NimbusRolloutPhaseFactory.create(
                    experiment=experiment,
                    population_percent=population_percent,
                    start_date=None,
                    end_date=None,
                )

            response = self.client.get(
                reverse(
                    "new-nimbus-ui-rollout-detail",
                    kwargs={"slug": experiment.slug},
                )
            )

            schedule_groups = [
                group
                for group in response.context["setup_issues"]
                if group["card_id"] == "schedule"
            ]
            self.assertEqual(len(schedule_groups), 1, expected_message)
            self.assertEqual(
                schedule_groups[0]["fields"],
                [{"label": "Rollout Schedule", "messages": [expected_message]}],
            )
            self.assertLess(response.context["setup_completion_percent"], 100)

    def test_setup_progress_reports_issues_when_review_invalid(self):
        experiment = NimbusExperimentFactory.create(
            public_description="",
            hypothesis=NimbusExperiment.HYPOTHESIS_DEFAULT,
            feature_configs=[],
            is_rollout=True,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertLess(response.context["setup_completion_percent"], 100)
        self.assertGreater(response.context["setup_issues_count"], 0)

        setup_issues = response.context["setup_issues"]
        self.assertEqual(
            response.context["setup_issues_count"],
            sum(
                len(field["messages"])
                for group in setup_issues
                for field in group["fields"]
            ),
        )
        for group in setup_issues:
            self.assertIn("section", group)
            self.assertIn("card_id", group)
            self.assertTrue(group["fields"])
            for field in group["fields"]:
                self.assertIn("label", field)
                self.assertTrue(field["messages"])

    def test_setup_progress_advances_per_field_within_a_section(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
            risk_brand=None,
            risk_revenue=None,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        url = reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})

        two_invalid = self.client.get(url).context["setup_completion_percent"]

        experiment.risk_revenue = False
        experiment.save()
        one_invalid = self.client.get(url).context["setup_completion_percent"]

        total_tracked = len(
            {
                key
                for card in NimbusUIConstants.ROLLOUT_CARD_FIELDS.values()
                if card.get("tracked", True)
                for _, keys in card["rows"]
                for key in keys
            }
        )
        self.assertEqual(two_invalid, round(100 * (total_tracked - 2) / total_tracked))
        self.assertEqual(one_invalid, round(100 * (total_tracked - 1) / total_tracked))
        self.assertGreater(one_invalid, two_invalid)

    @parameterized.expand(
        [
            ("population_percent", Decimal("150"), "Population Percent"),
            ("qa_status", "not-a-qa-status", "Qa Status"),
        ]
    )
    def test_untracked_and_display_only_fields_do_not_lower_completion(
        self, field, invalid_value, label
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        setattr(experiment, field, invalid_value)
        experiment.save()

        context = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        ).context

        self.assertEqual(context["setup_issues_count"], 1)
        self.assertEqual(context["setup_completion_percent"], 100)
        (group,) = context["setup_issues"]
        self.assertEqual(group["section"], "Other")
        self.assertIsNone(group["card_id"])
        self.assertEqual([f["label"] for f in group["fields"]], [label])

    def test_card_summaries_present_for_all_cards(self):
        experiment = NimbusExperimentFactory.create(is_rollout=True)
        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        card_summaries = response.context["card_summaries"]
        self.assertEqual(
            set(card_summaries),
            set(NimbusUIConstants.ROLLOUT_CARD_FIELDS),
        )
        for card_id, summary in card_summaries.items():
            expected_labels = [
                label
                for label, _ in NimbusUIConstants.ROLLOUT_CARD_FIELDS[card_id]["rows"]
            ]
            self.assertEqual(
                [field["label"] for field in summary],
                expected_labels,
            )

    def test_card_status_indicators_rendered_in_template(self):
        experiment = NimbusExperimentFactory.create(is_rollout=True)
        experiment.name = ""
        experiment.save()

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertContains(response, 'id="rollout-card-overview-summary"')
        self.assertContains(response, "Observations &amp; Problem Space")

    @parameterized.expand(
        [
            (NimbusExperiment.PublishStatus.APPROVED,),
            (NimbusExperiment.PublishStatus.WAITING,),
        ]
    )
    def test_sidebar_shows_waiting_state_for_review_requester(self, publish_status):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=publish_status,
            is_rollout=True,
        )
        NimbusChangeLogFactory.create(
            experiment=experiment,
            changed_by=self.user,
            old_publish_status=NimbusExperiment.PublishStatus.IDLE,
            new_publish_status=NimbusExperiment.PublishStatus.REVIEW,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(experiment.should_show_remote_settings_pending(self.user))
        self.assertContains(response, "Waiting for Remote Settings")
        self.assertContains(response, "review privileges")
        self.assertContains(response, "If review Slack notifications are on")
        self.assertContains(
            response, f"#{NimbusUIConstants.SLACK_NIMBUS_CHANNEL}", html=False
        )
        self.assertContains(response, "#ask-experimenter")
        self.assertContains(response, experiment.review_messages())
        self.assertNotContains(response, "Open Remote Settings")
        self.assertNotContains(response, 'id="rollout-remote-settings-link"')

    @override_settings(SKIP_REVIEW_ACCESS_CONTROL_FOR_DEV_USER=True)
    def test_sidebar_keeps_action_required_panel_for_reviewer(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.APPROVED,
            is_rollout=True,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug}),
            **{settings.OPENIDC_EMAIL_HEADER: settings.DEV_USER_EMAIL},
        )

        self.assertContains(response, "Action required")
        self.assertContains(response, "Review this change in Remote Settings to")
        self.assertContains(response, "Open Remote Settings")
        self.assertNotContains(response, "Waiting for Remote Settings")

    def test_sidebar_hides_waiting_state_when_publish_status_idle(self):
        experiment = NimbusExperimentFactory.create(
            is_rollout=True,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertNotContains(response, "Waiting for Remote Settings")
        self.assertNotContains(response, 'id="rollout-remote-settings-link"')

    def test_feature_value_errors_reach_the_readonly_card(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        experiment.reference_branch.feature_values.update(value="")

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(
            response.context["feature_value_errors"], ["This field may not be blank."]
        )
        self.assertEqual(response.context["screenshot_errors"], [])
        self.assertContains(response, "This field may not be blank.")

    def test_branch_name_errors_reach_the_readonly_card(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        experiment.reference_branch.name = ""
        experiment.reference_branch.save()

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(
            response.context["feature_value_errors"], ["This field may not be blank."]
        )
        self.assertEqual(response.context["screenshot_errors"], [])
        self.assertContains(response, "This field may not be blank.")

    @parameterized.expand(
        [
            ({"image": None}, 1),
            ({"image": None, "description": ""}, 2),
        ]
    )
    def test_screenshot_errors_reach_the_readonly_card(
        self, broken_fields, expected_count
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        experiment.reference_branch.screenshots.all().delete()
        screenshot = NimbusBranchScreenshotFactory.create(
            branch=experiment.reference_branch
        )
        for field, value in broken_fields.items():
            setattr(screenshot, field, value)
        screenshot.save()

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.context["feature_value_errors"], [])
        self.assertEqual(
            response.context["screenshot_errors"],
            ["This field may not be blank."] * expected_count,
        )
        self.assertContains(response, "This field may not be blank.")

    def test_screenshot_errors_reach_the_edit_form_per_screenshot(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=True,
        )
        experiment.reference_branch.screenshots.all().delete()
        clean_screenshot = NimbusBranchScreenshotFactory.create(
            branch=experiment.reference_branch
        )
        broken_screenshot = NimbusBranchScreenshotFactory.create(
            branch=experiment.reference_branch
        )
        broken_screenshot.image = None
        broken_screenshot.description = ""
        broken_screenshot.save()

        response = self.client.get(
            reverse(
                "nimbus-ui-new-update-rollout-features",
                kwargs={"slug": experiment.slug},
            )
        )

        screenshot_errors = response.context["validation_errors"][
            "reference_branch_screenshots"
        ]
        self.assertNotIn(0, screenshot_errors)
        self.assertIn("image", screenshot_errors[1])
        self.assertIn("description", screenshot_errors[1])
        self.assertContains(response, "This field may not be blank.", count=2)
        self.assertContains(response, clean_screenshot.description)

    @parameterized.expand(
        [
            ("new-nimbus-ui-rollout-detail",),
            ("nimbus-ui-new-update-overview",),
        ]
    )
    def test_documentation_link_errors_render_as_messages_not_raw_dicts(self, url_name):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=True
        )
        experiment.documentation_links.all().delete()
        link = NimbusDocumentationLinkFactory.create(experiment=experiment)
        link.title = ""
        link.link = ""
        link.save()

        response = self.client.get(reverse(url_name, kwargs={"slug": experiment.slug}))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "ErrorDetail")
        self.assertNotContains(response, "is not a valid choice")
        self.assertContains(response, "This field may not be blank.")

    @parameterized.expand(
        [
            ("new-nimbus-ui-rollout-detail",),
            ("nimbus-ui-new-update-overview",),
        ]
    )
    def test_documentation_link_errors_are_keyed_by_link(self, url_name):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=True
        )
        experiment.documentation_links.all().delete()
        NimbusDocumentationLinkFactory.create(
            experiment=experiment, link="https://example.com"
        )
        blank = NimbusDocumentationLinkFactory.create(experiment=experiment, link="")

        response = self.client.get(reverse(url_name, kwargs={"slug": experiment.slug}))

        self.assertEqual(
            response.context["documentation_link_errors_by_id"],
            {blank.id: ["This field may not be blank."]},
        )
        self.assertEqual(response.context["documentation_link_errors"], [])

    def test_documentation_link_title_only_error_is_not_reported(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=True
        )
        experiment.documentation_links.all().delete()
        link = NimbusDocumentationLinkFactory.create(experiment=experiment)
        link.title = ""
        link.save()

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertNotIn("documentation_links", response.context["validation_errors"])
        self.assertEqual(response.context["documentation_link_errors"], [])
        self.assertNotContains(response, "is not a valid choice")

    def test_readonly_card_error_lists_empty_without_errors(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)

        context = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        ).context

        self.assertEqual(context["feature_value_errors"], [])
        self.assertEqual(context["screenshot_errors"], [])
        self.assertEqual(context["documentation_link_errors"], [])

    def test_fields_sharing_a_row_are_merged_into_one_label(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
            feature_configs=[],
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        experiment.reference_branch.name = ""
        experiment.reference_branch.save()

        context = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        ).context

        (features_group,) = [
            group
            for group in context["setup_issues"]
            if group["card_id"] == "rollout-features"
        ]
        self.assertEqual(
            features_group["fields"],
            [
                {
                    "label": "Feature Configuration",
                    "messages": [
                        "This field may not be blank.",
                        NimbusConstants.ERROR_REQUIRED_FEATURE_CONFIG,
                    ],
                },
            ],
        )
        self.assertEqual(context["setup_issues_count"], 2)

    def test_setup_issues_count_counts_every_message_not_every_field(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        experiment.name = ""
        experiment.save()
        experiment.reference_branch.screenshots.all().delete()
        screenshot = NimbusBranchScreenshotFactory.create(
            branch=experiment.reference_branch
        )
        screenshot.image = None
        screenshot.description = ""
        screenshot.save()

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.context["setup_issues_count"], 3)
        self.assertContains(response, "3 issues detected")

    def test_reference_branch_errors_grouped_into_one_field(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        experiment.reference_branch.feature_values.update(value="")
        experiment.reference_branch.screenshots.all().delete()
        screenshot = NimbusBranchScreenshotFactory.create(
            branch=experiment.reference_branch
        )
        screenshot.description = ""
        screenshot.save()

        context = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        ).context

        self.assertEqual(
            context["validation_errors"]["reference_branch"],
            {"feature_values": {0: {"value": ["This field may not be blank."]}}},
        )
        (features_group,) = [
            group
            for group in context["setup_issues"]
            if group["card_id"] == "rollout-features"
        ]
        self.assertEqual(
            features_group["fields"],
            [
                {
                    "label": "Feature Configuration",
                    "messages": ["This field may not be blank."],
                },
                {
                    "label": "Screenshots",
                    "messages": ["This field may not be blank."],
                },
            ],
        )
        self.assertEqual(context["screenshot_errors"], ["This field may not be blank."])

    def test_preview_card_hidden_when_not_in_preview(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(experiment.is_preview)
        self.assertNotContains(response, "Preview links & testing details")

    def test_preview_card_shown_when_in_preview(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PREVIEW,
            is_rollout=True,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(experiment.is_preview)
        self.assertContains(response, "Preview links & testing details")
        self.assertContains(response, "Rollout experience")
        self.assertContains(response, EXTERNAL_URLS["PREVIEW_LAUNCH_DOC"])

    @parameterized.expand(
        [
            (NimbusExperiment.Application.FENIX,),
            (NimbusExperiment.Application.IOS,),
            (NimbusExperiment.Application.MONITOR,),
        ]
    )
    def test_preview_card_hidden_for_non_desktop_application(self, application):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PREVIEW,
            is_rollout=True,
            application=application,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(experiment.is_preview)
        self.assertFalse(experiment.is_desktop)
        self.assertNotContains(response, "Preview links & testing details")

    def test_preview_card_lists_all_screenshots(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PREVIEW,
            is_rollout=True,
        )
        screenshot_1 = NimbusBranchScreenshotFactory.create(
            branch=experiment.reference_branch
        )
        screenshot_2 = NimbusBranchScreenshotFactory.create(
            branch=experiment.reference_branch
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, screenshot_1.image.url)
        self.assertContains(response, screenshot_2.image.url)

    @parameterized.expand([(True,), (False,)])
    def test_preview_card_always_shows_preview_link(self, with_screenshot):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PREVIEW,
            is_rollout=True,
        )
        if with_screenshot:
            NimbusBranchScreenshotFactory.create(branch=experiment.reference_branch)

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="rollout-preview-url"')
        self.assertContains(response, 'id="rollout-preview-link-btn"')
        self.assertContains(
            response,
            (
                f"about:studies?optin_slug={experiment.slug}"
                f"&amp;optin_branch={experiment.reference_branch.slug}"
                "&amp;optin_collection=nimbus-preview"
            ),
        )

    def test_preview_link_triggers_toast_instead_of_relabeling_the_button(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PREVIEW,
            is_rollout=True,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f'data-toast-id="{NimbusUIConstants.TOAST_PREVIEW_LINK_COPIED}"',
        )
        self.assertContains(
            response, f'<div id="{NimbusUIConstants.TOAST_PREVIEW_LINK_COPIED}"'
        )
        self.assertNotContains(response, "this.innerText='Copied'")

    @override_settings(SKIP_REVIEW_ACCESS_CONTROL_FOR_DEV_USER=True)
    def test_sidebar_shows_approve_control_for_dev_reviewer(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_REVIEW_REQUESTED,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug}),
            **{settings.OPENIDC_EMAIL_HEADER: settings.DEV_USER_EMAIL},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="rollout-review-approve-btn"')
        self.assertContains(
            response,
            reverse(
                "nimbus-ui-new-draft-review-to-approve-rollout",
                kwargs={"slug": experiment.slug},
            ),
        )

    def test_setup_issues_disable_phase_advance_but_not_disable_rollout(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
            risk_brand=None,
        )
        current_phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=10
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=20)
        experiment.rollout_phase = current_phase
        experiment.save()

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertNotContains(
            response,
            reverse(
                "nimbus-ui-new-advance-phase-review-rollout",
                kwargs={"slug": experiment.slug},
            ),
        )
        self.assertContains(
            response,
            reverse(
                "nimbus-ui-new-live-to-disabled-rollout",
                kwargs={"slug": experiment.slug},
            ),
        )

    @override_settings(SKIP_REVIEW_ACCESS_CONTROL_FOR_DEV_USER=True)
    def test_setup_issues_disable_phase_advance_approval(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_rollout=True,
            risk_brand=None,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug}),
            **{settings.OPENIDC_EMAIL_HEADER: settings.DEV_USER_EMAIL},
        )

        self.assertContains(response, 'id="rollout-review-approve-btn"')
        self.assertNotContains(
            response,
            reverse(
                "nimbus-ui-new-approve-advance-phase-review-rollout",
                kwargs={"slug": experiment.slug},
            ),
        )

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.Status.LIVE,
                "nimbus-ui-new-draft-review-to-approve-rollout",
                False,
            ),
            (
                NimbusExperiment.Status.DISABLED,
                NimbusExperiment.Status.LIVE,
                "nimbus-ui-new-disabled-to-live-review-approve-rollout",
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.DISABLED,
                "nimbus-ui-new-live-to-disabled-review-approve-rollout",
                True,
            ),
        ]
    )
    @override_settings(SKIP_REVIEW_ACCESS_CONTROL_FOR_DEV_USER=True)
    def test_setup_issues_block_approval_only_when_going_live(
        self, status, status_next, approve_url_name, expect_actionable
    ):
        experiment = NimbusExperimentFactory.create(
            status=status,
            status_next=status_next,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_rollout=True,
            risk_brand=None,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug}),
            **{settings.OPENIDC_EMAIL_HEADER: settings.DEV_USER_EMAIL},
        )

        self.assertContains(response, 'id="rollout-review-approve-btn"')
        approve_url = reverse(approve_url_name, kwargs={"slug": experiment.slug})
        if expect_actionable:
            self.assertContains(response, approve_url)
        else:
            self.assertNotContains(response, approve_url)

    @override_settings(SKIP_REVIEW_ACCESS_CONTROL_FOR_DEV_USER=True)
    def test_sidebar_shows_remote_settings_link_when_approved(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.APPROVED,
            is_rollout=True,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug}),
            **{settings.OPENIDC_EMAIL_HEADER: settings.DEV_USER_EMAIL},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Open Remote Settings")

    def test_get_returns_404_for_experiment(self):
        experiment = NimbusExperimentFactory.create(is_rollout=False)

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 404)

    @parameterized.expand(
        [
            # Draft with data
            (
                NimbusExperimentFactory.Lifecycles.CREATED,
                {"eligible_count": 12345, "warnings": []},
                True,
                False,
            ),
            # Draft no data
            (
                NimbusExperimentFactory.Lifecycles.CREATED,
                None,
                True,
                True,
            ),
            # Live with data
            (
                NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
                {"eligible_count": 98765, "warnings": []},
                True,
                False,
            ),
            # Live no data
            (
                NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
                None,
                False,
                False,
            ),
        ]
    )
    def test_population_sizing_card_display(
        self, lifecycle, sizing_data, shows_card, shows_no_data_message
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle,
            is_rollout=True,
            sizing_data=sizing_data,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        if shows_card:
            self.assertContains(response, 'id="rollout-card-population_sizing"')
        else:
            self.assertNotContains(response, 'id="rollout-card-population_sizing"')
        if shows_no_data_message:
            self.assertContains(response, "No sizing data available yet")
        else:
            self.assertNotContains(response, "No sizing data available yet")

    def test_population_sizing_card_shows_estimate_for_each_rollout_phase(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            sizing_data={"eligible_count": 100_000, "warnings": []},
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=25)
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=100)

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertContains(response, 'data-testid="sizing-phase-estimate"', count=3)
        self.assertContains(response, "estimated eligible clients")
        self.assertContains(response, "~100.0K")
        self.assertContains(response, "Projected enrollment")
        self.assertContains(response, "~10.0K")
        self.assertContains(response, "~25.0K")
        self.assertContains(response, "~100.0K")
        self.assertContains(response, "width: 10.0000%")
        self.assertContains(response, "width: 25.0000%")
        self.assertContains(response, "width: 100.0000%")

    def test_population_sizing_card_without_phases_shows_eligible_count_only(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            sizing_data={"eligible_count": 100_000, "warnings": []},
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertContains(response, "estimated eligible clients")
        self.assertContains(response, "~100.0K")
        self.assertNotContains(response, "Projected enrollment")
        self.assertNotContains(response, 'data-testid="sizing-phase-estimate"')

    def test_read_only_cards_refresh_when_a_card_is_saved(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=True
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertContains(response, 'hx-trigger="rolloutSaved from:body"', count=7)
        for card_id in (
            "overview",
            "schedule",
            "audience",
            "rollout-features",
            "signoff",
            "risks",
            "qa",
        ):
            self.assertContains(response, f'hx-select="#rollout-{card_id}-body"')

    @parameterized.expand(
        [
            ("overview",),
            ("schedule",),
            ("audience",),
            ("rollout-features",),
            ("signoff",),
            ("risks",),
            ("qa",),
        ]
    )
    def test_edit_forms_do_not_refresh_when_a_card_is_saved(self, card_id):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=True
        )

        response = self.client.get(
            reverse(f"nimbus-ui-new-update-{card_id}", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "rolloutSaved")


class TestNimbusNewExperimentDetailView(AuthTestCase):
    def test_renders_experiment_detail(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=False,
            is_firefox_labs_opt_in=False,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-experiment-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/experiments/experiment_detail.html")
        self.assertEqual(response.context["promote_to_rollout_form"].instance, experiment)

    def test_rollout_is_not_found(self):
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=True
        )

        response = self.client.get(
            reverse("new-nimbus-ui-experiment-detail", kwargs={"slug": rollout.slug})
        )

        self.assertEqual(response.status_code, 404)

    def test_setup_progress_complete_when_review_valid(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            is_rollout=False,
            is_firefox_labs_opt_in=False,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-experiment-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.context["setup_completion_percent"], 100)
        self.assertEqual(response.context["setup_issues_count"], 0)
        self.assertEqual(response.context["setup_issues"], [])

    def test_setup_progress_reports_issues_grouped_by_card(self):
        experiment = NimbusExperimentFactory.create(
            public_description="",
            hypothesis=NimbusExperiment.HYPOTHESIS_DEFAULT,
            total_enrolled_clients=0,
            feature_configs=[],
            is_rollout=False,
            is_firefox_labs_opt_in=False,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-experiment-detail", kwargs={"slug": experiment.slug})
        )

        context = response.context
        self.assertLess(context["setup_completion_percent"], 100)
        self.assertEqual(
            context["setup_issues_count"],
            sum(
                len(field["messages"])
                for group in context["setup_issues"]
                for field in group["fields"]
            ),
        )
        issues_by_card = {group["card_id"]: group for group in context["setup_issues"]}
        self.assertEqual(issues_by_card["overview"]["section"], "Overview")
        self.assertEqual(issues_by_card["plan"]["section"], "Experiment plan")
        self.assertEqual(issues_by_card["branches"]["section"], "Features & Branches")
        self.assertEqual(
            {field["label"] for field in issues_by_card["overview"]["fields"]},
            {"Hypothesis", "Public Description"},
        )
        self.assertIn(
            "Expected Enrolled Clients",
            {field["label"] for field in issues_by_card["plan"]["fields"]},
        )
        self.assertIn("overview", context["setup_issue_card_ids"])

    def test_branch_review_errors_are_shown_inline_on_branches_card(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=False,
            is_firefox_labs_opt_in=False,
        )
        experiment.reference_branch.description = ""
        experiment.reference_branch.save()
        treatment_branch = experiment.treatment_branches[0]
        treatment_branch.description = ""
        treatment_branch.save()

        response = self.client.get(
            reverse("new-nimbus-ui-experiment-detail", kwargs={"slug": experiment.slug})
        )

        validation_errors = response.context["validation_errors"]
        for branch in (experiment.reference_branch, treatment_branch):
            self.assertEqual(
                set(get_branch_review_errors(validation_errors, experiment, branch)),
                {"description"},
            )

    def test_screenshot_errors_listed_under_gallery_on_card(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=False,
            is_firefox_labs_opt_in=False,
        )
        experiment.reference_branch.screenshots.all().delete()
        experiment.reference_branch.screenshots.create(description="")

        response = self.client.get(
            reverse("new-nimbus-ui-experiment-detail", kwargs={"slug": experiment.slug})
        )

        self.assertContains(response, "This field may not be blank.")

    def test_screenshot_description_error_is_shown_under_screenshot(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=False,
            is_firefox_labs_opt_in=False,
        )
        screenshot = experiment.reference_branch.screenshots.first()
        screenshot.description = ""
        screenshot.save()

        response = self.client.get(
            reverse("new-nimbus-ui-experiment-detail", kwargs={"slug": experiment.slug})
        )

        branch_errors = get_branch_review_errors(
            response.context["validation_errors"],
            experiment,
            experiment.reference_branch,
        )
        self.assertEqual(
            flatten_errors(branch_errors["screenshots"]),
            ["This field may not be blank."],
        )


class TestNewOverviewUpdateView(NewViewTestMixin, AuthTestCase):
    url_name = "nimbus-ui-new-update-overview"

    def test_get_returns_edit_form_for_draft(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=True
        )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/cards/overview/edit_form.html")
        self.assertResponseUsesForm(response, OverviewCardForm)
        self.assertContains(response, "Public description")

    @parameterized.expand(
        [
            (NimbusExperimentFactory.Lifecycles.PREVIEW,),
            (NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,),
            (NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,),
        ]
    )
    def test_get_non_draft_redirects_to_summary(self, lifecycle):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle, is_rollout=True
        )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url,
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug}),
        )

    @parameterized.expand(
        [
            (NimbusExperimentFactory.Lifecycles.PREVIEW,),
            (NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,),
            (NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,),
        ]
    )
    def test_post_non_draft_hx_redirects_to_summary(self, lifecycle):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle, is_rollout=True
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}), {}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers.get("HX-Redirect"),
            (f"{experiment.get_new_ui_detail_url()}?save_failed=true"),
        )

    def test_post_valid_saves_and_returns_display_card(self):
        documentation_link = NimbusDocumentationLinkFactory.create()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            documentation_links=[documentation_link],
            is_rollout=True,
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            self.overview_data(
                experiment,
                documentation_link,
                name="updated name",
                hypothesis="updated hypothesis",
                public_description="updated description",
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/cards/overview/card.html")
        experiment.refresh_from_db()
        self.assertEqual(experiment.name, "updated name")
        self.assertEqual(experiment.hypothesis, "updated hypothesis")
        self.assertEqual(experiment.public_description, "updated description")
        self.assertTrue(response.context["hx_swap_oob"])
        self.assertContains(response, 'id="rollout-card-overview-summary"')
        self.assertContains(response, 'hx-swap-oob="true"')

    def test_post_invalid_returns_edit_form_with_errors(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=True
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "name": "",
                "documentation_links-TOTAL_FORMS": "0",
                "documentation_links-INITIAL_FORMS": "0",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/cards/overview/edit_form.html")
        self.assertTrue(response.context["form"].errors)
        self.assertTrue(response.context["hx_swap_oob"])
        self.assertContains(response, 'id="sidebar-setup-progress"')
        self.assertContains(response, 'hx-swap-oob="true"')


class TestNewRisksUpdateView(NewViewTestMixin, AuthTestCase):
    url_name = "nimbus-ui-new-update-risks"

    def test_get_returns_edit_form_for_draft(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=True
        )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/cards/risks/edit_form.html")
        self.assertResponseUsesForm(response, RisksCardForm)
        self.assertContains(
            response, "Does this rollout use any AI features/functionality?"
        )

    def test_post_valid_saves_and_returns_display_card(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            risk_ai=False,
            risk_brand=False,
            risk_message=False,
            risk_revenue=False,
            risk_partner_related=False,
            is_rollout=True,
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "risk_ai": True,
                "risk_brand": True,
                "risk_message": True,
                "risk_revenue": True,
                "risk_partner_related": True,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/cards/risks/card.html")
        experiment.refresh_from_db()
        self.assertTrue(experiment.risk_ai)
        self.assertTrue(experiment.risk_brand)
        self.assertTrue(experiment.risk_message)
        self.assertTrue(experiment.risk_revenue)
        self.assertTrue(experiment.risk_partner_related)


class TestNewAnalysisUpdateView(NewViewTestMixin, AuthTestCase):
    url_name = "nimbus-ui-new-update-analysis"

    def test_get_returns_edit_form_for_draft_experiment(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=False
        )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/experiments/analysis/edit_form.html")
        self.assertIsInstance(response.context["form"], AnalysisCardForm)

    def test_post_valid_saves_and_returns_display_card(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=False,
            outcomes=[],
            segments=[],
        )
        outcome = Outcomes.by_application(experiment.application)[0].slug
        segment = Segments.by_application(experiment.application)[0].slug

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {"outcomes": [outcome], "segments": [segment]},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/experiments/analysis/card.html")
        experiment.refresh_from_db()
        self.assertEqual(experiment.outcomes, [outcome])
        self.assertEqual(experiment.segments, [segment])

    @mock_nimbus_metrics
    def test_post_updates_metrics_and_segments(self):
        NimbusMetrics.clear_cache()
        self.addCleanup(NimbusMetrics.clear_cache)
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.HIGHWIND_ANALYSIS.name, value=True
        )
        application = NimbusExperiment.Application.DESKTOP
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            is_rollout=False,
            outcomes=[],
            metrics=[],
            segments=[],
        )
        segments = Segments.by_application(application)
        segment1 = segments[0]
        segment2 = segments[1]

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "outcomes": ["search"],
                "metrics": ["uri_count"],
                "segments": [segment1.slug, segment2.slug],
            },
        )

        self.assertEqual(response.status_code, 200)
        experiment = NimbusExperiment.objects.get(slug=experiment.slug)
        self.assertEqual(experiment.outcomes, ["search"])
        self.assertEqual(experiment.metrics, ["ad_clicks", "search_count", "uri_count"])
        self.assertEqual(experiment.segments, [segment1.slug, segment2.slug])


class TestNewExperimentPlanUpdateView(NewViewTestMixin, AuthTestCase):
    url_name = "nimbus-ui-new-update-plan"

    def test_get_returns_edit_form_for_draft_experiment(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=False
        )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/experiments/plan/edit_form.html")
        self.assertIsInstance(response.context["form"], ExperimentPlanCardForm)

    def test_post_valid_saves_and_returns_display_card(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=False
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "proposed_enrollment": "7",
                "proposed_duration": "28",
                "population_percent": "50",
                "total_enrolled_clients": "1000",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/experiments/plan/card.html")
        experiment.refresh_from_db()
        self.assertEqual(experiment.proposed_enrollment, 7)
        self.assertEqual(experiment.proposed_duration, 28)


class TestNewAudienceUpdateView(NewViewTestMixin, AuthTestCase):
    url_name = "nimbus-ui-new-update-audience"

    def test_card_shows_all_when_locales_and_countries_are_empty(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            locales=[],
            countries=[],
            is_rollout=True,
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            self.audience_data(locales=[], countries=[], save="True"),
        )

        self.assertTemplateUsed(response, "new/rollouts/audience/card.html")
        self.assertContains(response, "All Locales")
        self.assertContains(response, "All Countries")

    def test_get_returns_edit_form_for_draft(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=True
        )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/cards/audience/edit_form.html")
        self.assertResponseUsesForm(response, AudienceCardForm)

    def test_post_valid_saves_and_returns_display_card(self):
        country = CountryFactory.create()
        locale = LocaleFactory.create()
        language = LanguageFactory.create()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            countries=[],
            locales=[],
            languages=[],
            is_sticky=False,
            is_rollout=True,
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            self.audience_data(
                countries=[country.id],
                exclude_countries=True,
                languages=[language.id],
                locales=[locale.id],
                is_sticky=True,
                targeting_config_slug=NimbusExperiment.TargetingConfig.FIRST_RUN,
                save="True",
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/audience/card.html")
        experiment.refresh_from_db()
        self.assertEqual(list(experiment.countries.all()), [country])
        self.assertEqual(list(experiment.locales.all()), [locale])
        self.assertEqual(list(experiment.languages.all()), [language])
        self.assertTrue(experiment.exclude_countries)
        self.assertTrue(experiment.is_sticky)
        self.assertEqual(
            experiment.targeting_config_slug, NimbusExperiment.TargetingConfig.FIRST_RUN
        )

    def test_get_renders_newtab_addon_min_version_for_desktop(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            newtab_addon_min_version="153.3.20260605.21338",
            is_rollout=True,
        )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "New Tab Addon Minimum Version")
        self.assertContains(response, 'id="id_newtab_addon_min_version"')
        self.assertContains(response, "153.3.20260605.21338")

    def test_get_omits_newtab_addon_min_version_for_mobile(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            is_rollout=True,
        )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="id_newtab_addon_min_version"')

    def test_get_renders_first_run_fields_for_mobile(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            is_first_run=True,
            is_rollout=True,
        )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="first-run-fields"')
        self.assertContains(response, "First run rollout")
        self.assertContains(response, "First Run Release Date")
        self.assertNotContains(
            response,
            reverse("nimbus-ui-update-audience", kwargs={"slug": experiment.slug}),
        )
        self.assertContains(response, 'id="id_proposed_release_date"')

    def test_get_hides_release_date_when_not_first_run(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            is_first_run=False,
            is_rollout=True,
        )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="id_is_first_run"')
        self.assertNotContains(response, "First Run Release Date")
        self.assertNotContains(response, 'id="id_proposed_release_date"')

    def test_post_saves_first_run_fields_for_mobile_and_renders_card(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            is_first_run=False,
            proposed_release_date=None,
            is_rollout=True,
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            self.audience_data(
                application=NimbusExperiment.Application.FENIX,
                is_first_run=True,
                proposed_release_date="2026-10-01",
                save="True",
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/audience/card.html")
        self.assertContains(response, "First Run Rollout")
        self.assertContains(response, "First Run Release Date")
        experiment.refresh_from_db()
        self.assertTrue(experiment.is_first_run)
        self.assertEqual(experiment.proposed_release_date, datetime.date(2026, 10, 1))

    def test_post_saves_newtab_addon_min_version_and_renders_card(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            newtab_addon_min_version="",
            is_rollout=True,
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            self.audience_data(
                newtab_addon_min_version="153.3.20260605.21338",
                save="True",
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/audience/card.html")
        self.assertContains(response, 'id="rollout-audience-newtab-addon-min-version"')
        self.assertContains(response, "New Tab Addon Minimum Version")
        self.assertContains(response, "153.3.20260605.21338")
        experiment.refresh_from_db()
        self.assertEqual(experiment.newtab_addon_min_version, "153.3.20260605.21338")

    def test_get_renders_is_localized_checkbox(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=True,
        )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, NimbusUIConstants.LOCALIZED_LABEL)
        self.assertContains(response, 'id="id_is_localized"')

    def test_get_explains_what_a_localized_rollout_is(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=True,
        )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, escape(NimbusUIConstants.LOCALIZED_DESCRIPTION))
        self.assertContains(
            response, NimbusUIConstants.AUDIENCE_PAGE_LINKS["localization_url"]
        )

    def test_post_toggling_is_localized_saves_and_returns_edit_form(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            is_localized=False,
            is_rollout=True,
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            self.audience_data(is_localized=True),
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/cards/audience/edit_form.html")
        experiment.refresh_from_db()
        self.assertTrue(experiment.is_localized)
        self.assertContains(response, "Localization Substitutions")

    def test_post_save_persists_localization_fields_and_returns_card(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            is_localized=False,
            is_rollout=True,
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            self.audience_data(
                is_localized=True,
                localizations='{"en-US": {}}',
                save="True",
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/audience/card.html")
        experiment.refresh_from_db()
        self.assertTrue(experiment.is_localized)
        self.assertEqual(experiment.localizations, '{"en-US": {}}')


class TestNewRolloutFeaturesUpdateView(AuthTestCase):
    url_name = "nimbus-ui-new-update-rollout-features"

    def features_data(self, feature_value, **kwargs):
        return {
            "branch-feature-value-TOTAL_FORMS": "1",
            "branch-feature-value-INITIAL_FORMS": "1",
            "branch-feature-value-0-id": feature_value.id,
            "branch-feature-value-0-feature_config": feature_value.feature_config_id,
            "branch-feature-value-0-value": feature_value.value,
            "rollout-screenshots-TOTAL_FORMS": "0",
            "rollout-screenshots-INITIAL_FORMS": "0",
        } | kwargs

    def test_post_valid_saves_and_returns_display_card(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            feature_configs=[],
            is_rollout=True,
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "feature_configs": [],
                "warn_feature_schema": "on",
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "rollout-screenshots-TOTAL_FORMS": "0",
                "rollout-screenshots-INITIAL_FORMS": "0",
                "save": "True",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/rollout_features/card.html")
        experiment.refresh_from_db()
        self.assertTrue(experiment.warn_feature_schema)
        self.assertTrue(response.context["hx_swap_oob"])

    def test_post_change_returns_edit_form(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="rollout-feature",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[],
            is_rollout=True,
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "feature_configs": [feature_config.id],
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "rollout-screenshots-TOTAL_FORMS": "0",
                "rollout-screenshots-INITIAL_FORMS": "0",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/rollout_features/edit_form.html")
        self.assertContains(response, "rollout-feature")
        self.assertContains(response, "value-editor")
        experiment.refresh_from_db()
        self.assertEqual(experiment.feature_configs.count(), 0)

    def test_post_selected_feature_renders_schema_toggle(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="rollout-feature-schema",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature_config
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            self.features_data(feature_value, feature_configs=[feature_config.id]),
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/rollout_features/edit_form.html")
        self.assertContains(response, "toggle-schema-btn show-schema-btn")
        self.assertContains(response, "toggle-schema-btn hide-schema-btn")
        self.assertContains(response, 'id="rollout-schema-0"')
        self.assertContains(response, "Show Schema")

    def test_post_deselecting_feature_hides_editor_without_saving(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="rollout-feature-deselected",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature_config
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            self.features_data(feature_value, feature_configs=[]),
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/rollout_features/edit_form.html")
        self.assertNotContains(response, 'data-feature-id="rollout-feature-deselected"')
        experiment.refresh_from_db()
        self.assertEqual(list(experiment.feature_configs.all()), [feature_config])
        self.assertTrue(
            experiment.reference_branch.feature_values.filter(
                id=feature_value.id
            ).exists()
        )

    def test_post_deselecting_feature_leaves_no_editor_to_attach_to(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="rollout-feature-orphan",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature_config
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            self.features_data(feature_value, feature_configs=[]),
        )

        content = response.content.decode()
        self.assertNotContains(response, "feature-value-editor")
        self.assertIn('name="branch-feature-value-0-value"', content)
        self.assertNotIn("value-editor", content.split("branch-feature-value-0-value")[1])

    def test_post_deselecting_feature_drops_its_validation_errors(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="rollout-feature-invalid",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature_config
        )
        data = self.features_data(feature_value, feature_configs=[feature_config.id])
        del data["branch-feature-value-0-id"]

        selected = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}), data
        )
        self.assertIn("branch_feature_values", selected.context["form"].errors)

        deselected = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            data | {"feature_configs": []},
        )

        self.assertNotIn("branch_feature_values", deselected.context["form"].errors)
        self.assertNotContains(deselected, 'data-feature-id="rollout-feature-invalid"')

    def test_post_selecting_feature_drops_the_required_feature_error(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="rollout-feature-required",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[],
            is_rollout=True,
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "feature_configs": [feature_config.id],
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "rollout-screenshots-TOTAL_FORMS": "0",
                "rollout-screenshots-INITIAL_FORMS": "0",
            },
        )

        self.assertNotIn("feature_configs", response.context["validation_errors"])

    def test_post_without_feature_keeps_the_required_feature_error(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[],
            is_rollout=True,
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "feature_configs": [],
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "rollout-screenshots-TOTAL_FORMS": "0",
                "rollout-screenshots-INITIAL_FORMS": "0",
            },
        )

        self.assertIn(
            NimbusExperiment.ERROR_REQUIRED_FEATURE_CONFIG,
            response.context["validation_errors"]["feature_configs"],
        )

    def test_post_deselecting_saved_feature_restores_the_required_feature_error(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="rollout-feature-deselected",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature_config
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            self.features_data(feature_value, feature_configs=[]),
        )

        self.assertIn(
            NimbusExperiment.ERROR_REQUIRED_FEATURE_CONFIG,
            response.context["validation_errors"]["feature_configs"],
        )

    def test_post_selecting_feature_keeps_other_feature_errors(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="rollout-feature-other-errors",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.FENIX
                )
            ],
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "feature_configs": [feature_config.id],
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "rollout-screenshots-TOTAL_FORMS": "0",
                "rollout-screenshots-INITIAL_FORMS": "0",
            },
        )

        self.assertEqual(
            response.context["validation_errors"]["feature_configs"],
            [
                (
                    f"Feature Config application {NimbusExperiment.Application.FENIX} "
                    "does not match experiment application "
                    f"{NimbusExperiment.Application.DESKTOP}."
                )
            ],
        )

    def test_post_deselecting_feature_and_saving_deletes_the_stored_json(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="rollout-feature-saved-delete",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature_config
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            self.features_data(feature_value, feature_configs=[], save="True"),
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/rollout_features/card.html")
        experiment.refresh_from_db()
        self.assertEqual(experiment.feature_configs.count(), 0)
        self.assertEqual(experiment.reference_branch.feature_values.count(), 0)


class TestNewRolloutScreenshotCreateView(AuthTestCase):
    url_name = "nimbus-ui-new-create-rollout-screenshot"

    def test_post_creates_screenshot_and_returns_edit_form(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            feature_configs=[],
            is_rollout=True,
        )
        experiment.reference_branch.screenshots.all().delete()

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "feature_configs": [],
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "rollout-screenshots-TOTAL_FORMS": "0",
                "rollout-screenshots-INITIAL_FORMS": "0",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/rollout_features/edit_form.html")
        self.assertEqual(experiment.reference_branch.screenshots.count(), 1)
        self.assertTrue(response.context["hx_swap_oob"])
        self.assertContains(response, 'id="sidebar-setup-progress"')
        self.assertContains(response, 'hx-swap-oob="true"')

    def test_post_saves_form_state_and_refreshes_actions_before_preview(self):
        experiment = NimbusExperimentFactory.create(
            is_rollout=True,
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            feature_configs=[],
            warn_feature_schema=False,
        )
        experiment.reference_branch.screenshots.all().delete()

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "feature_configs": [],
                "warn_feature_schema": "on",
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "rollout-screenshots-TOTAL_FORMS": "0",
                "rollout-screenshots-INITIAL_FORMS": "0",
            },
        )

        experiment.refresh_from_db()
        self.assertTrue(experiment.warn_feature_schema)
        self.assertContains(response, 'id="rollout-preview-btn"')
        self.assertContains(response, 'id="rollout-launch-btn"')

        with (
            mock.patch.object(NimbusExperiment, "allocate_bucket_range"),
            mock.patch(
                "experimenter.nimbus_ui.new.forms."
                "nimbus_synchronize_preview_experiments_in_kinto.apply_async"
            ),
        ):
            self.client.post(
                reverse(
                    "nimbus-ui-new-draft-to-preview-rollout",
                    kwargs={"slug": experiment.slug},
                )
            )
        experiment.refresh_from_db()
        self.assertTrue(experiment.is_preview)


class TestNewRolloutScreenshotUploadView(AuthTestCase):
    url_name = "nimbus-ui-new-upload-rollout-screenshot"

    def test_post_saves_uploaded_image_and_returns_edit_form(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            feature_configs=[],
            is_rollout=True,
        )
        experiment.reference_branch.screenshots.all().delete()
        screenshot = experiment.reference_branch.screenshots.create()
        self.assertFalse(screenshot.image)

        image = SimpleUploadedFile(
            name="screenshot.png", content=TINY_PNG, content_type="image/png"
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "feature_configs": [],
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "rollout-screenshots-TOTAL_FORMS": "1",
                "rollout-screenshots-INITIAL_FORMS": "1",
                "rollout-screenshots-0-id": screenshot.id,
                "rollout-screenshots-0-description": "",
                "rollout-screenshots-0-image": image,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/rollout_features/edit_form.html")
        screenshot.refresh_from_db()
        self.assertTrue(screenshot.image)


class TestNewRolloutScreenshotDeleteView(AuthTestCase):
    url_name = "nimbus-ui-new-delete-rollout-screenshot"

    def test_post_deletes_image_and_returns_edit_form(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            feature_configs=[],
            is_rollout=True,
        )
        experiment.reference_branch.screenshots.all().delete()
        screenshot = NimbusBranchScreenshotFactory.create(
            branch=experiment.reference_branch
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "screenshot_id": screenshot.id,
                "feature_configs": [],
                "branch-feature-value-TOTAL_FORMS": "0",
                "branch-feature-value-INITIAL_FORMS": "0",
                "rollout-screenshots-TOTAL_FORMS": "1",
                "rollout-screenshots-INITIAL_FORMS": "1",
                "rollout-screenshots-0-id": screenshot.id,
                "rollout-screenshots-0-description": screenshot.description,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/rollout_features/edit_form.html")
        self.assertEqual(experiment.reference_branch.screenshots.count(), 0)


class BranchesViewTestMixin(BranchesPostDataMixin):
    def create_experiment(self, **kwargs):
        return NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=False,
            feature_configs=[],
            **kwargs,
        )

    def post(self, experiment, data, url_name=None):
        return self.client.post(
            reverse(url_name or self.url_name, kwargs={"slug": experiment.slug}), data
        )


class TestNewBranchesUpdateView(BranchesViewTestMixin, AuthTestCase):
    url_name = "nimbus-ui-new-update-branches"

    def test_get_lists_reference_branch_first(self):
        experiment = self.create_experiment()
        reference = experiment.reference_branch
        treatment = experiment.branches.exclude(id=reference.id).get()

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [form.instance for form in response.context["form"].branches],
            [reference, treatment],
        )

    def test_post_with_save_persists(self):
        experiment = self.create_experiment(equal_branch_ratio=False)

        response = self.post(
            experiment,
            self.branches_post_data(experiment, warn_feature_schema="on", save="True")
            | {"branches-1-name": "Treatment Z", "branches-1-ratio": "4"},
        )

        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertTrue(experiment.warn_feature_schema)
        branch = experiment.branches.exclude(id=experiment.reference_branch_id).get()
        self.assertEqual((branch.name, branch.ratio), ("Treatment Z", 4))

    def test_post_without_save_previews_without_persisting(self):
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP
        )
        experiment = self.create_experiment()

        response = self.post(
            experiment, self.branches_post_data(experiment, feature_configs=[feature.id])
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(experiment.feature_configs.count(), 0)
        self.assertFalse(
            NimbusBranchFeatureValue.objects.filter(branch__experiment=experiment)
        )
        for branch_form in response.context["form"].branches:
            self.assertEqual(len(branch_form.branch_feature_values.forms), 1)

    def test_invalid_post_returns_errors_without_persisting(self):
        experiment = self.create_experiment()
        original_name = experiment.reference_branch.name

        response = self.post(
            experiment, self.branches_post_data(experiment, **{"branches-0-name": ""})
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["form"].errors["branches"][0]["name"],
            [NimbusUIConstants.ERROR_NAME_INVALID],
        )
        experiment.reference_branch.refresh_from_db()
        self.assertEqual(experiment.reference_branch.name, original_name)


class TestNewBranchCreateView(BranchesViewTestMixin, AuthTestCase):
    url_name = "nimbus-ui-new-create-branch"

    def test_post_previews_new_branch_without_saving(self):
        experiment = self.create_experiment()

        response = self.post(experiment, self.branches_post_data(experiment))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(experiment.branches.count(), 2)
        branch_forms = response.context["form"].branches.forms
        self.assertEqual(len(branch_forms), 3)
        self.assertEqual(branch_forms[2]["name"].value(), "Treatment A")


class TestNewBranchDeleteView(BranchesViewTestMixin, AuthTestCase):
    url_name = "nimbus-ui-new-delete-branch"

    def test_post_previews_removal_without_deleting(self):
        experiment = self.create_experiment()

        response = self.post(
            experiment, self.branches_post_data(experiment, branch_index=1)
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(experiment.branches.count(), 2)
        self.assertEqual(response.context["form"].visible_branch_count, 1)


class TestNewBranchScreenshotViews(BranchesViewTestMixin, AuthTestCase):
    def test_create_previews_screenshot_without_saving(self):
        experiment = self.create_experiment()
        branch = experiment.branches.exclude(id=experiment.reference_branch_id).get()
        branch.screenshots.all().delete()

        response = self.post(
            experiment,
            self.branches_post_data(experiment, branch_index=1),
            "nimbus-ui-new-create-branch-screenshot",
        )

        self.assertEqual(response.status_code, 200)
        branch_form = response.context["form"].branches.forms[1]
        self.assertEqual(len(branch_form.screenshot_formset.forms), 1)
        self.assertEqual(branch.screenshots.count(), 0)

    def test_delete_previews_removal_without_deleting(self):
        experiment = self.create_experiment()
        screenshot = NimbusBranchScreenshotFactory.create(
            branch=experiment.reference_branch
        )

        response = self.post(
            experiment,
            self.branches_post_data(experiment, branch_index=0, screenshot_index=0),
            "nimbus-ui-new-delete-branch-screenshot",
        )

        self.assertEqual(response.status_code, 200)
        branch_form = response.context["form"].branches.forms[0]
        self.assertTrue(branch_form.screenshot_formset.forms[0].is_deleted)
        self.assertTrue(NimbusBranchScreenshot.objects.filter(id=screenshot.id).exists())

    def test_save_persists_uploaded_and_deleted_screenshots(self):
        experiment = self.create_experiment()
        for branch in experiment.branches.all():
            branch.screenshots.all().delete()
        removed = NimbusBranchScreenshotFactory.create(branch=experiment.reference_branch)
        treatment = experiment.branches.exclude(id=experiment.reference_branch_id).get()
        treatment.screenshots.create()
        data = self.branches_post_data(experiment, save="1")
        data["branches-0-screenshots-0-DELETE"] = "on"
        data["branches-1-screenshots-0-image"] = SimpleUploadedFile(
            name="screenshot.png", content=TINY_PNG, content_type="image/png"
        )

        response = self.post(experiment, data, "nimbus-ui-new-update-branches")

        self.assertEqual(response.status_code, 200)
        self.assertFalse(NimbusBranchScreenshot.objects.filter(id=removed.id).exists())
        self.assertTrue(treatment.screenshots.get().image)


class TestNewQAUpdateView(NewViewTestMixin, AuthTestCase):
    url_name = "nimbus-ui-new-update-qa"

    def test_get_returns_edit_form_for_draft(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=True
        )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/cards/qa/edit_form.html")
        self.assertResponseUsesForm(response, QAStatusCardForm)

    def test_post_valid_saves_and_returns_display_card(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            qa_status=NimbusExperiment.QAStatus.NOT_SET,
            qa_comment="",
            qa_run_test_plan_url="",
            qa_run_testrail_url="",
            is_rollout=True,
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "qa_status": NimbusExperiment.QAStatus.SELF_GREEN,
                "qa_comment": "QA testing completed",
                "qa_run_test_plan_url": "https://www.example.com/test-plan",
                "qa_run_testrail_url": "https://www.example.com/testrail",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/cards/qa/card.html")
        experiment.refresh_from_db()
        self.assertEqual(experiment.qa_status, NimbusExperiment.QAStatus.SELF_GREEN)
        self.assertEqual(experiment.qa_comment, "QA testing completed")
        self.assertEqual(
            experiment.qa_run_test_plan_url, "https://www.example.com/test-plan"
        )
        self.assertEqual(
            experiment.qa_run_testrail_url, "https://www.example.com/testrail"
        )

    def test_post_swaps_header_qa_status_badge_out_of_band(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            qa_status=NimbusExperiment.QAStatus.NOT_SET,
            is_rollout=True,
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {"qa_status": NimbusExperiment.QAStatus.SELF_GREEN, "qa_comment": ""},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="qa-status-header"')
        self.assertContains(response, 'hx-swap-oob="true"')
        experiment.refresh_from_db()
        self.assertContains(response, experiment.qa_status_badge_class, count=2)

    def test_get_does_not_swap_header_qa_status_badge(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=True
        )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertNotContains(response, 'id="qa-status-header"')


class TestNewSignoffUpdateView(NewViewTestMixin, AuthTestCase):
    url_name = "nimbus-ui-new-update-signoff"

    def test_get_returns_edit_form_for_draft(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=True
        )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/cards/signoff/edit_form.html")
        self.assertResponseUsesForm(response, SignoffCardForm)

    def test_post_valid_saves_and_returns_display_card(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            qa_signoff=False,
            vp_signoff=False,
            legal_signoff=False,
            is_rollout=True,
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "qa_signoff": "on",
                "vp_signoff": "on",
                "legal_signoff": "on",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/cards/signoff/card.html")
        experiment.refresh_from_db()
        self.assertTrue(experiment.qa_signoff)
        self.assertTrue(experiment.vp_signoff)
        self.assertTrue(experiment.legal_signoff)


class TestNewDocumentationLinkCreateView(AuthTestCase):
    url_name = "nimbus-ui-new-create-documentation-link"

    def test_post_creates_link_and_returns_edit_form(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            documentation_links=[],
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "name": experiment.name,
                "hypothesis": experiment.hypothesis,
                "application": experiment.application,
                "risk_brand": True,
                "risk_message": True,
                "public_description": experiment.public_description,
                "risk_revenue": True,
                "risk_partner_related": True,
                "documentation_links-TOTAL_FORMS": "0",
                "documentation_links-INITIAL_FORMS": "0",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/cards/overview/edit_form.html")
        self.assertEqual(experiment.documentation_links.count(), 1)

    def test_post_invalid_does_not_create_link(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            documentation_links=[],
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "documentation_links-TOTAL_FORMS": "0",
                "documentation_links-INITIAL_FORMS": "0",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/cards/overview/edit_form.html")
        self.assertTrue(response.context["form"].errors)
        self.assertEqual(experiment.documentation_links.count(), 0)


class TestNewDocumentationLinkDeleteView(AuthTestCase):
    url_name = "nimbus-ui-new-delete-documentation-link"

    def test_post_deletes_link_and_returns_edit_form(self):
        documentation_link = NimbusDocumentationLinkFactory.create()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            documentation_links=[documentation_link],
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "name": experiment.name,
                "hypothesis": experiment.hypothesis,
                "application": experiment.application,
                "risk_brand": True,
                "risk_message": True,
                "public_description": experiment.public_description,
                "risk_revenue": True,
                "risk_partner_related": True,
                "documentation_links-TOTAL_FORMS": "1",
                "documentation_links-INITIAL_FORMS": "1",
                "documentation_links-0-id": documentation_link.id,
                "documentation_links-0-title": (
                    NimbusExperiment.DocumentationLink.DESIGN_DOC.value
                ),
                "documentation_links-0-link": "https://www.example.com",
                "link_id": documentation_link.id,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/cards/overview/edit_form.html")
        self.assertEqual(experiment.documentation_links.count(), 0)

    def test_post_deletes_link_even_when_form_invalid(self):
        documentation_link = NimbusDocumentationLinkFactory.create()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            documentation_links=[documentation_link],
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "documentation_links-TOTAL_FORMS": "0",
                "documentation_links-INITIAL_FORMS": "0",
                "link_id": documentation_link.id,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/cards/overview/edit_form.html")
        self.assertEqual(experiment.documentation_links.count(), 0)

    def test_post_locked_experiment_redirects(self):
        documentation_link = NimbusDocumentationLinkFactory.create()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            documentation_links=[documentation_link],
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {"link_id": documentation_link.id},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers.get("HX-Redirect"),
            (
                f"{reverse('nimbus-ui-detail', kwargs={'slug': experiment.slug})}"
                "?save_failed=true"
            ),
        )
        self.assertEqual(experiment.documentation_links.count(), 1)


class TestNewTagSearchView(AuthTestCase):
    def test_get_returns_matching_unassigned_tags(self):
        experiment = NimbusExperimentFactory.create()
        tag1 = TagFactory.create(name="Alpha")
        TagFactory.create(name="Beta")
        experiment.tags.add(tag1)

        response = self.client.get(
            reverse("nimbus-ui-new-search-tags", kwargs={"slug": experiment.slug}),
            {"q": ""},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Beta")
        self.assertNotContains(response, "Alpha")

    def test_get_filters_by_query(self):
        experiment = NimbusExperimentFactory.create()
        TagFactory.create(name="Alpha")
        TagFactory.create(name="Beta")

        response = self.client.get(
            reverse("nimbus-ui-new-search-tags", kwargs={"slug": experiment.slug}),
            {"q": "alp"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Alpha")
        self.assertNotContains(response, "Beta")


class TestNewAddTagView(AuthTestCase):
    def test_post_adds_tag_to_experiment(self):
        experiment = NimbusExperimentFactory.create()
        tag = TagFactory.create(name="MyTag")

        response = self.client.post(
            reverse("nimbus-ui-new-add-tag", kwargs={"slug": experiment.slug}),
            {"tag_id": tag.id},
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertIn(tag, experiment.tags.all())

    def test_post_adds_tag_to_live_rollout(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )
        tag = TagFactory.create(name="MyTag")

        response = self.client.post(
            reverse("nimbus-ui-new-add-tag", kwargs={"slug": experiment.slug}),
            {"tag_id": tag.id},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/cards/overview/tags_field.html")
        experiment.refresh_from_db()
        self.assertIn(tag, experiment.tags.all())


class TestNewRemoveTagView(AuthTestCase):
    def test_post_removes_tag_from_experiment(self):
        experiment = NimbusExperimentFactory.create()
        tag = TagFactory.create(name="MyTag")
        experiment.tags.add(tag)

        response = self.client.post(
            reverse("nimbus-ui-new-remove-tag", kwargs={"slug": experiment.slug}),
            {"tag_id": tag.id},
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertNotIn(tag, experiment.tags.all())


class TestNewSubscriberSearchView(AuthTestCase):
    def test_get_returns_matching_users(self):
        experiment = NimbusExperimentFactory.create()
        user = UserFactory.create(email="findme@example.com")

        response = self.client.get(
            reverse(
                "nimbus-ui-new-search-subscribers",
                kwargs={"slug": experiment.slug},
            ),
            {"q": "findme"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, user.email)

    def test_get_excludes_already_subscribed(self):
        experiment = NimbusExperimentFactory.create()
        user = UserFactory.create(email="already@example.com")
        experiment.subscribers.add(user)

        response = self.client.get(
            reverse(
                "nimbus-ui-new-search-subscribers",
                kwargs={"slug": experiment.slug},
            ),
            {"q": "already"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, user.email)

    def test_get_returns_empty_when_no_query(self):
        experiment = NimbusExperimentFactory.create()

        response = self.client.get(
            reverse(
                "nimbus-ui-new-search-subscribers",
                kwargs={"slug": experiment.slug},
            ),
        )
        self.assertEqual(response.status_code, 200)


class TestNewAddSubscriberView(AuthTestCase):
    def test_post_adds_subscriber(self):
        experiment = NimbusExperimentFactory.create()
        user = UserFactory.create()

        response = self.client.post(
            reverse(
                "nimbus-ui-new-add-subscriber",
                kwargs={"slug": experiment.slug},
            ),
            {"user_id": user.id},
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertIn(user, experiment.subscribers.all())


class TestNewRemoveSubscriberView(AuthTestCase):
    def test_post_removes_subscriber(self):
        experiment = NimbusExperimentFactory.create()
        user = UserFactory.create()
        experiment.subscribers.add(user)

        response = self.client.post(
            reverse(
                "nimbus-ui-new-remove-subscriber",
                kwargs={"slug": experiment.slug},
            ),
            {"user_id": user.id},
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertNotIn(user, experiment.subscribers.all())


class TestNewRolloutScheduleUpdateView(AuthTestCase):
    url_name = "nimbus-ui-new-update-schedule"

    @parameterized.expand(
        [
            (
                [(0, None, None), (50, None, None)],
                0,
                NimbusConstants.ERROR_ROLLOUT_FIRST_PHASE_ZERO,
            ),
            (
                [(10, None, None), (150, None, None)],
                1,
                NimbusConstants.ERROR_ROLLOUT_PHASE_POPULATION_RANGE,
            ),
            (
                [
                    (10, datetime.date(2026, 1, 1), datetime.date(2026, 1, 10)),
                    (50, datetime.date(2026, 1, 20), datetime.date(2026, 1, 15)),
                ],
                1,
                NimbusConstants.ERROR_ROLLOUT_PHASE_DATE_ORDER,
            ),
            (
                [
                    (10, datetime.date(2026, 1, 1), datetime.date(2026, 1, 10)),
                    (50, datetime.date(2026, 1, 5), datetime.date(2026, 1, 20)),
                ],
                1,
                NimbusConstants.ERROR_ROLLOUT_PHASE_SEQUENCE,
            ),
        ]
    )
    def test_get_reports_phase_error_on_its_phase(
        self, phase_specs, failing_index, message
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment,
                population_percent=population_percent,
                start_date=start_date,
                end_date=end_date,
            )
            for population_percent, start_date, end_date in phase_specs
        ]

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["rollout_phase_errors"],
            {phases[failing_index].id: [message]},
        )
        self.assertNotIn("rollout_phases", response.context["validation_errors"])

    @parameterized.expand(
        [
            ("nimbus-ui-new-update-schedule",),
            ("new-nimbus-ui-rollout-detail",),
        ]
    )
    def test_reports_errors_for_every_failing_phase(self, url_name):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=10,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 1, 10),
        )
        out_of_order = NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=150,
            start_date=datetime.date(2026, 1, 20),
            end_date=datetime.date(2026, 1, 15),
        )
        overlapping = NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=60,
            start_date=datetime.date(2026, 1, 12),
            end_date=datetime.date(2026, 1, 30),
        )

        response = self.client.get(reverse(url_name, kwargs={"slug": experiment.slug}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["rollout_phase_errors"],
            {
                out_of_order.id: [
                    NimbusConstants.ERROR_ROLLOUT_PHASE_POPULATION_RANGE,
                    NimbusConstants.ERROR_ROLLOUT_PHASE_DATE_ORDER,
                ],
                overlapping.id: [NimbusConstants.ERROR_ROLLOUT_PHASE_SEQUENCE],
            },
        )
        self.assertNotIn("rollout_phases", response.context["validation_errors"])

    def test_valid_schedule_has_no_phase_errors(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=10,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 1, 10),
        )
        NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=50,
            start_date=datetime.date(2026, 1, 10),
            end_date=datetime.date(2026, 1, 20),
        )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.context["rollout_phase_errors"], {})
        self.assertNotIn("rollout_phases", response.context["validation_errors"])

    def test_get_keeps_no_phases_error_on_the_schedule(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.context["rollout_phase_errors"], {})
        self.assertEqual(
            response.context["validation_errors"]["rollout_phases"],
            [NimbusConstants.ERROR_ROLLOUT_NO_PHASES],
        )

    def test_save_persists_selected_rollout_plan_name(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        plan_name, plan_percentages = next(
            iter(NimbusUIConstants.ROLLOUT_TEMPLATE_PLANS.items())
        )
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=plan_percentages[0]
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-population_percent": str(plan_percentages[0]),
                "rollout_plan": plan_name,
            },
        )

        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.rollout_plan_name, plan_name)

    def test_save_clears_the_plan_name_when_the_schedule_diverges(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        plan_name = next(iter(NimbusUIConstants.ROLLOUT_TEMPLATE_PLANS))
        experiment.rollout_plan_name = plan_name
        experiment.save()
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=10
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-population_percent": "25",
                "rollout_plan": "",
            },
        )

        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.rollout_plan_name, "")

    def test_blank_phase_percent_clears_the_plan_selection(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        plan_name, plan_percentages = next(
            iter(NimbusUIConstants.ROLLOUT_TEMPLATE_PLANS.items())
        )
        experiment.rollout_plan_name = plan_name
        experiment.save()
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=plan_percentages[0]
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-population_percent": "",
                "rollout_plan": "",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["form"].rendered_phases())
        self.assertEqual(response.context["form"].selected_rollout_plan, "")
        experiment.refresh_from_db()
        self.assertEqual(experiment.rollout_plan_name, "")

    def test_stored_plan_name_is_preselected_when_phases_match(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        plan_name, plan_percentages = next(
            iter(NimbusUIConstants.ROLLOUT_TEMPLATE_PLANS.items())
        )
        experiment.rollout_plan_name = plan_name
        experiment.save()
        for population_percent in plan_percentages:
            NimbusRolloutPhaseFactory.create(
                experiment=experiment, population_percent=population_percent
            )

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].selected_rollout_plan, plan_name)
        self.assertContains(response, f'<option value="{plan_name}" selected>')

    def test_stored_plan_name_is_not_preselected_when_phases_diverge(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        plan_name = next(iter(NimbusUIConstants.ROLLOUT_TEMPLATE_PLANS))
        experiment.rollout_plan_name = plan_name
        experiment.save()
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=25)

        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].selected_rollout_plan, "")
        self.assertNotContains(response, f'<option value="{plan_name}" selected>')
        self.assertContains(response, '<option value="" selected>')

    def test_get_returns_edit_form_for_draft(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/schedule/edit_form.html")

    def test_get_editable_when_live_rollout(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )
        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/schedule/edit_form.html")

    def test_get_locked_when_not_draft_or_rolling_out(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PREVIEW,
            is_rollout=True,
        )
        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url,
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug}),
        )

    def test_get_shows_builtin_plan(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )
        for name, phases in NimbusUIConstants.ROLLOUT_TEMPLATE_PLANS.items():
            self.assertContains(response, name)
            self.assertContains(response, NimbusRolloutPlanTemplate.summary(phases))

    def test_get_hides_save_plan_action_when_no_phases(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        self.assertFalse(experiment.rollout_phases.exists())
        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'id="new-rollout-plan-field"')

    def test_get_shows_save_plan_action_after_phase_added(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment)
        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="new-rollout-plan-field"')
        self.assertContains(response, 'id="rollout-schedule-cancel-plan"')

    def test_post_valid_saves_and_returns_display_card(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            sizing_data={"eligible_count": 100_000, "warnings": []},
        )
        phase = NimbusRolloutPhaseFactory.create(experiment=experiment)
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "2",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-start_date": "2026-01-15",
                "rollout_phases-0-end_date": "2026-01-29",
                "rollout_phases-0-population_percent": "25",
                "rollout_advance_observations": "Test rollout advance observations",
                "rollout_pause_observations": "Test rollout pause observations",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/schedule/card.html")
        experiment.refresh_from_db()
        phase = experiment.rollout_phases.get()
        self.assertEqual(phase.start_date, datetime.date(2026, 1, 15))
        self.assertEqual(phase.end_date, datetime.date(2026, 1, 29))
        self.assertEqual(phase.population_percent, 25)
        self.assertEqual(
            experiment.rollout_advance_observations, "Test rollout advance observations"
        )
        self.assertEqual(
            experiment.rollout_pause_observations, "Test rollout pause observations"
        )
        self.assertTrue(response.context["hx_swap_oob"])
        self.assertContains(response, 'id="rollout-population-sizing-body"')
        self.assertContains(response, "Projected enrollment")
        self.assertContains(response, "~25.0K")

    def test_post_in_progress_phase_shows_progress(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )

        today = timezone.now().date()
        start = today - datetime.timedelta(days=3)
        end = today + datetime.timedelta(days=4)
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, start_date=start, end_date=end
        )
        experiment.rollout_phase = phase
        experiment.save()
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-start_date": start.isoformat(),
                "rollout_phases-0-end_date": end.isoformat(),
                "rollout_phases-0-population_percent": "50",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/schedule/card.html")
        self.assertContains(response, "3/7 days complete")

    def test_post_disabled_phase_shows_disabled_on_date(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=50,
            start_date=datetime.date(2026, 1, 3),
            actual_start_date=datetime.date(2026, 1, 3),
            end_date=datetime.date(2026, 1, 20),
        )
        experiment.rollout_phase = phase
        experiment.status = NimbusExperiment.Status.DISABLED
        experiment.save()
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-end_date": "2026-01-20",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/schedule/card.html")
        self.assertContains(response, "Disabled on Jan 20, 2026")
        self.assertContains(response, "Started on Jan 3, 2026")

    def test_post_completed_phase_shows_dates_and_days(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )
        completed = NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=25,
            start_date=datetime.date(2026, 1, 1),
            actual_start_date=datetime.date(2026, 1, 3),
            end_date=datetime.date(2026, 1, 15),
        )
        current = NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=50,
            actual_start_date=datetime.date(2026, 1, 15),
        )
        experiment.rollout_phase = current
        experiment.save()
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "2",
                "rollout_phases-INITIAL_FORMS": "2",
                "rollout_phases-0-id": completed.id,
                "rollout_phases-1-id": current.id,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/schedule/card.html")
        self.assertContains(response, "Jan 3 - Jan 15, 2026")
        self.assertContains(response, "12 days")

    def test_post_in_progress_phase_uses_actual_start_date_for_progress(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )

        today = timezone.now().date()
        start = today - datetime.timedelta(days=6)
        actual_start = today - datetime.timedelta(days=2)
        end = today + datetime.timedelta(days=3)
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            start_date=start,
            actual_start_date=actual_start,
            end_date=end,
        )
        experiment.rollout_phase = phase
        experiment.save()
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-end_date": end.isoformat(),
                "rollout_phases-0-population_percent": "50",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "2/5 days complete")

    def test_post_in_progress_phase_without_end_date_shows_start_date(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )

        actual_start = timezone.now().date() - datetime.timedelta(days=3)
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            start_date=None,
            actual_start_date=actual_start,
            end_date=None,
        )
        experiment.rollout_phase = phase
        experiment.save()
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-population_percent": "50",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f"Started on {date_format(actual_start, 'M j, Y')}")
        self.assertContains(response, "3 days complete")

    def test_get_locks_start_date_for_in_progress_phase(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            start_date=datetime.date(2026, 1, 1),
            actual_start_date=datetime.date(2026, 1, 3),
            end_date=datetime.date(2026, 1, 15),
        )
        experiment.rollout_phase = phase
        experiment.save()
        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 200)
        phase_form = response.context["form"].rollout_phases.forms[0]
        self.assertTrue(phase_form.fields["start_date"].disabled)
        self.assertEqual(phase_form["start_date"].value(), datetime.date(2026, 1, 3))

    def test_post_can_change_in_progress_phase_end_date_only(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=50,
            start_date=datetime.date(2026, 1, 1),
            actual_start_date=datetime.date(2026, 1, 3),
            end_date=datetime.date(2026, 1, 15),
        )
        experiment.rollout_phase = phase
        experiment.save()
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-start_date": "2026-02-01",
                "rollout_phases-0-end_date": "2026-02-20",
                "rollout_phases-0-population_percent": "90",
            },
        )
        self.assertEqual(response.status_code, 200)
        phase.refresh_from_db()
        self.assertEqual(phase.start_date, datetime.date(2026, 1, 3))
        self.assertEqual(phase.end_date, datetime.date(2026, 2, 20))
        self.assertEqual(phase.population_percent, 50)

    def test_post_cleared_population_saves_zero(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=10
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-population_percent": "",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/schedule/card.html")
        phase.refresh_from_db()
        self.assertEqual(phase.population_percent, 0)

    def test_post_keeps_population_locked_for_disabled_rollout_phase(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=50,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 1, 15),
        )
        experiment.rollout_phase = phase
        experiment.status = NimbusExperiment.Status.DISABLED
        experiment.save()

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-start_date": "2026-02-01",
                "rollout_phases-0-end_date": "2026-02-20",
                "rollout_phases-0-population_percent": "90",
            },
        )

        self.assertEqual(response.status_code, 200)
        phase.refresh_from_db()
        self.assertEqual(phase.population_percent, 50)


class TestNewRolloutPhaseCreateView(AuthTestCase):
    url_name = "nimbus-ui-new-create-rollout-phase"

    def test_post_adds_phase_row_without_persisting(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "0",
                "rollout_phases-INITIAL_FORMS": "0",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/schedule/edit_form.html")
        form = response.context["form"]
        self.assertEqual(form.rollout_phases.total_form_count(), 1)
        self.assertEqual(form.visible_phase_count, 1)
        self.assertEqual(form.rollout_phases.forms[0]["population_percent"].value(), "0")
        self.assertEqual(experiment.rollout_phases.count(), 0)

    def test_post_hides_no_phases_error_for_unsaved_phase(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "0",
                "rollout_phases-INITIAL_FORMS": "0",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(
            NimbusConstants.ERROR_ROLLOUT_NO_PHASES,
            response.context["validation_errors"].get("rollout_phases", []),
        )

    def test_post_then_save_creates_phase_with_no_edits(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "0",
                "rollout_phases-INITIAL_FORMS": "0",
            },
        )
        response = self.client.post(
            reverse("nimbus-ui-new-update-schedule", kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "0",
                "rollout_phases-0-population_percent": "0",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/schedule/card.html")
        self.assertEqual(
            list(experiment.rollout_phases.values_list("population_percent", flat=True)),
            [Decimal("0")],
        )

    def test_post_keeps_unsaved_edits_to_other_phases(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=10
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-population_percent": "42",
            },
        )
        self.assertEqual(response.status_code, 200)
        phase_forms = response.context["form"].rollout_phases.forms
        self.assertEqual(len(phase_forms), 2)
        self.assertEqual(phase_forms[0]["population_percent"].value(), "42")
        phase.refresh_from_db()
        self.assertEqual(phase.population_percent, 10)


class TestNewRolloutPhaseDeleteView(AuthTestCase):
    url_name = "nimbus-ui-new-delete-rollout-phase"

    def test_post_removes_phase_row_without_persisting(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        phase = NimbusRolloutPhaseFactory.create(experiment=experiment)
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-start_date": "2026-01-15",
                "rollout_phases-0-end_date": "2026-01-29",
                "rollout_phases-0-population_percent": "25",
                "phase_index": "0",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/schedule/edit_form.html")
        form = response.context["form"]
        self.assertEqual(form.visible_phase_count, 0)
        self.assertTrue(form.rollout_phases.forms[0].is_deleted)
        self.assertEqual(experiment.rollout_phases.count(), 1)

    def test_post_shows_no_phases_error_when_last_phase_removed(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=25
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-population_percent": "25",
                "phase_index": "0",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["validation_errors"]["rollout_phases"][0],
            NimbusConstants.ERROR_ROLLOUT_NO_PHASES,
        )

    def test_post_removes_unsaved_phase_row(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "0",
                "rollout_phases-0-population_percent": "25",
                "phase_index": "0",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].visible_phase_count, 0)
        self.assertEqual(experiment.rollout_phases.count(), 0)

    def test_post_does_not_delete_locked_phase(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )
        done = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=10
        )
        current = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=50
        )
        experiment.rollout_phase = current
        experiment.save()
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "2",
                "rollout_phases-INITIAL_FORMS": "2",
                "rollout_phases-0-id": done.id,
                "rollout_phases-0-population_percent": "10",
                "rollout_phases-1-id": current.id,
                "rollout_phases-1-population_percent": "50",
                "phase_index": "0",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].visible_phase_count, 2)
        self.assertTrue(experiment.rollout_phases.filter(id=done.id).exists())

    def test_post_removes_phase_when_another_phase_has_invalid_dates(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        invalid = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=10
        )
        target = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=50
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "2",
                "rollout_phases-INITIAL_FORMS": "2",
                "rollout_phases-0-id": invalid.id,
                "rollout_phases-0-start_date": "not-a-date",
                "rollout_phases-0-population_percent": "10",
                "rollout_phases-1-id": target.id,
                "rollout_phases-1-population_percent": "50",
                "phase_index": "1",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/schedule/edit_form.html")
        form = response.context["form"]
        self.assertTrue(form.rollout_phases.forms[1].is_deleted)
        self.assertEqual(form.visible_phase_count, 1)
        self.assertTrue(experiment.rollout_phases.filter(id=target.id).exists())

    def test_post_without_phase_index_removes_nothing(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=10
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-population_percent": "10",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/schedule/edit_form.html")
        self.assertEqual(response.context["form"].visible_phase_count, 1)
        self.assertTrue(experiment.rollout_phases.filter(id=phase.id).exists())


class TestNewRolloutPlanApplyView(AuthTestCase):
    url_name = "nimbus-ui-new-apply-rollout-plan"

    def test_post_previews_plan_phases_without_persisting(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )

        plan_name, plan_percentages = next(
            iter(NimbusUIConstants.ROLLOUT_TEMPLATE_PLANS.items())
        )
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=99
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-population_percent": "99",
                "rollout_plan": plan_name,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/schedule/edit_form.html")
        form = response.context["form"]
        self.assertTrue(form.rollout_phases.forms[0].is_deleted)
        self.assertEqual(
            [
                phase_form["population_percent"].value()
                for phase_form in form.rollout_phases.forms
                if not phase_form.is_deleted
            ],
            [str(pct) for pct in plan_percentages],
        )
        self.assertEqual(
            list(experiment.rollout_phases.values_list("population_percent", flat=True)),
            [Decimal("99")],
        )
        experiment.refresh_from_db()
        self.assertEqual(experiment.rollout_plan_name, "")

    def test_post_hides_no_phases_error_for_unsaved_plan(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        plan_name = next(iter(NimbusUIConstants.ROLLOUT_TEMPLATE_PLANS))
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "0",
                "rollout_phases-INITIAL_FORMS": "0",
                "rollout_plan": plan_name,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(
            NimbusConstants.ERROR_ROLLOUT_NO_PHASES,
            response.context["validation_errors"].get("rollout_phases", []),
        )
        self.assertEqual(experiment.rollout_phases.count(), 0)

    def test_post_does_not_overwrite_a_stored_plan_name(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        stored_name = next(iter(NimbusUIConstants.ROLLOUT_TEMPLATE_PLANS))
        experiment.rollout_plan_name = stored_name
        experiment.save()
        other_name = list(NimbusUIConstants.ROLLOUT_TEMPLATE_PLANS)[1]
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=99
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-population_percent": "99",
                "rollout_plan": other_name,
            },
        )

        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.rollout_plan_name, stored_name)
        self.assertEqual(response.context["form"].selected_rollout_plan, other_name)
        self.assertContains(response, f'<option value="{other_name}" selected>')

    def test_post_no_plan_leaves_phases_unchanged(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=99
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-population_percent": "99",
                "rollout_plan": "",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].visible_phase_count, 1)
        self.assertEqual(experiment.rollout_phases.count(), 1)

    def test_post_previews_plan_preserving_locked_phases(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )
        plan_name, plan_percentages = next(
            iter(NimbusUIConstants.ROLLOUT_TEMPLATE_PLANS.items())
        )
        done = NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=1,
            start_date=datetime.date(2026, 7, 5),
            end_date=datetime.date(2026, 7, 2),
            actual_start_date=datetime.date(2026, 7, 2),
        )
        current = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=10
        )
        experiment.rollout_phase = current
        experiment.save()

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "2",
                "rollout_phases-INITIAL_FORMS": "2",
                "rollout_phases-0-id": done.id,
                "rollout_phases-1-id": current.id,
                "rollout_phases-1-end_date": "not-a-date",
                "rollout_plan": plan_name,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/schedule/edit_form.html")
        form = response.context["form"]
        self.assertFalse(form.rollout_phases.forms[0].is_deleted)
        self.assertFalse(form.rollout_phases.forms[1].is_deleted)
        self.assertEqual(form.visible_phase_count, 2 + len(plan_percentages))
        self.assertEqual(form.selected_rollout_plan, plan_name)
        self.assertContains(response, f'<option value="{plan_name}" selected>')
        self.assertEqual(
            sorted(
                experiment.rollout_phases.values_list("population_percent", flat=True)
            ),
            [Decimal("1.0000"), Decimal("10.0000")],
        )

    def test_post_then_save_replaces_phases(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        plan_name, plan_percentages = next(
            iter(NimbusUIConstants.ROLLOUT_TEMPLATE_PLANS.items())
        )
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=99
        )
        data = {
            "rollout_phases-TOTAL_FORMS": "1",
            "rollout_phases-INITIAL_FORMS": "1",
            "rollout_phases-0-id": phase.id,
            "rollout_phases-0-population_percent": "99",
            "rollout_plan": plan_name,
        }
        self.client.post(reverse(self.url_name, kwargs={"slug": experiment.slug}), data)

        data["rollout_phases-0-DELETE"] = "on"
        for index, population_percent in enumerate(plan_percentages, start=1):
            data[f"rollout_phases-{index}-population_percent"] = str(population_percent)
        data["rollout_phases-TOTAL_FORMS"] = str(1 + len(plan_percentages))

        response = self.client.post(
            reverse("nimbus-ui-new-update-schedule", kwargs={"slug": experiment.slug}),
            data,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/schedule/card.html")
        self.assertEqual(
            list(experiment.rollout_phases.values_list("population_percent", flat=True)),
            [Decimal(pct) for pct in plan_percentages],
        )


class TestNewRolloutPlanCreateView(AuthTestCase):
    url_name = "nimbus-ui-new-create-rollout-plan"

    def test_post_saves_submitted_phases_as_template(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        phase1 = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=5
        )
        phase2 = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=25
        )
        plan_name = next(iter(NimbusUIConstants.ROLLOUT_TEMPLATE_PLANS))

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "2",
                "rollout_phases-INITIAL_FORMS": "2",
                "rollout_phases-0-id": phase1.id,
                "rollout_phases-0-population_percent": "7",
                "rollout_phases-1-id": phase2.id,
                "rollout_phases-1-population_percent": "30",
                "rollout_plan": plan_name,
                "template_name": "My custom plan",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/schedule/edit_form.html")

        template = NimbusRolloutPlanTemplate.objects.get(name="My custom plan")
        self.assertEqual(template.phases, [7.0, 30.0])
        self.assertContains(response, '<option value="My custom plan" selected>')
        self.assertNotContains(response, f'<option value="{plan_name}" selected>')
        self.assertEqual(
            list(experiment.rollout_phases.values_list("population_percent", flat=True)),
            [Decimal("5.0000"), Decimal("25.0000")],
        )
        phase_forms = response.context["form"].rollout_phases.forms
        self.assertEqual(phase_forms[0]["population_percent"].value(), "7")
        self.assertEqual(phase_forms[1]["population_percent"].value(), "30")

    def test_post_blocked_by_phase_error_keeps_name(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=10
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-start_date": "not-a-date",
                "rollout_phases-0-population_percent": "10",
                "template_name": "My plan",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, NimbusUIConstants.ERROR_ROLLOUT_PLAN_FIX_ERRORS)
        self.assertContains(response, "My plan")
        self.assertFalse(
            NimbusRolloutPlanTemplate.objects.filter(name="My plan").exists()
        )

    def test_post_blank_name_shows_validation_error(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=10
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-population_percent": "10",
                "template_name": "   ",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/rollouts/schedule/edit_form.html")
        self.assertContains(response, NimbusUIConstants.ERROR_ROLLOUT_PLAN_NAME_REQUIRED)
        self.assertContains(response, 'id="new-rollout-plan-field"')
        self.assertContains(response, "collapse mt-2 show")
        self.assertFalse(NimbusRolloutPlanTemplate.objects.exists())

    def test_post_duplicate_name_is_rejected(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        plan_name = next(iter(NimbusUIConstants.ROLLOUT_TEMPLATE_PLANS))
        phase = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=10
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "1",
                "rollout_phases-INITIAL_FORMS": "1",
                "rollout_phases-0-id": phase.id,
                "rollout_phases-0-population_percent": "10",
                "template_name": plan_name,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, NimbusUIConstants.ERROR_ROLLOUT_PLAN_NAME_DUPLICATE)
        self.assertFalse(
            NimbusRolloutPlanTemplate.objects.filter(name=plan_name).exists()
        )

    def test_post_duplicate_phases_is_rejected(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        plan_name, plan_phases = next(
            iter(NimbusUIConstants.ROLLOUT_TEMPLATE_PLANS.items())
        )
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment, population_percent=population_percent
            )
            for population_percent in plan_phases
        ]
        data = {
            "rollout_phases-TOTAL_FORMS": str(len(phases)),
            "rollout_phases-INITIAL_FORMS": str(len(phases)),
            "template_name": "My duplicate plan",
        }
        for index, phase in enumerate(phases):
            data[f"rollout_phases-{index}-id"] = phase.id
            data[f"rollout_phases-{index}-population_percent"] = str(plan_phases[index])

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}), data
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            escape(
                NimbusUIConstants.ERROR_ROLLOUT_PLAN_PHASES_DUPLICATE.format(
                    name=plan_name
                )
            ),
        )
        self.assertFalse(
            NimbusRolloutPlanTemplate.objects.filter(name="My duplicate plan").exists()
        )

    def test_post_reordered_phases_are_allowed(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        phase1 = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=100
        )
        phase2 = NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=50
        )
        NimbusRolloutPlanTemplate.objects.create(name="Ramp up", phases=[50.0, 100.0])

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "rollout_phases-TOTAL_FORMS": "2",
                "rollout_phases-INITIAL_FORMS": "2",
                "rollout_phases-0-id": phase1.id,
                "rollout_phases-0-population_percent": "100",
                "rollout_phases-1-id": phase2.id,
                "rollout_phases-1-population_percent": "50",
                "template_name": "Ramp down",
            },
        )
        self.assertEqual(response.status_code, 200)
        template = NimbusRolloutPlanTemplate.objects.get(name="Ramp down")
        self.assertEqual(template.phases, [100.0, 50.0])

    def test_post_excludes_removed_phases_from_duplicate_check(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        plan_name, plan_percentages = next(
            (name, percentages)
            for name, percentages in NimbusUIConstants.ROLLOUT_TEMPLATE_PLANS.items()
            if len(percentages) > 1
        )
        data = {
            "rollout_phases-TOTAL_FORMS": str(len(plan_percentages)),
            "rollout_phases-INITIAL_FORMS": "0",
            "rollout_phases-0-DELETE": "on",
            "template_name": "Trimmed plan",
        }
        for index, population_percent in enumerate(plan_percentages):
            data[f"rollout_phases-{index}-population_percent"] = str(population_percent)

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}), data
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(
            response,
            escape(
                NimbusUIConstants.ERROR_ROLLOUT_PLAN_PHASES_DUPLICATE.format(
                    name=plan_name
                )
            ),
        )
        template = NimbusRolloutPlanTemplate.objects.get(name="Trimmed plan")
        self.assertEqual(template.phases, [float(pct) for pct in plan_percentages[1:]])


class TestNewSubscribeView(AuthTestCase):
    def test_post_subscribes_current_user(self):
        experiment = NimbusExperimentFactory.create()

        response = self.client.post(
            reverse("nimbus-ui-new-subscribe", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/subscribe_bell.html")
        experiment.refresh_from_db()
        self.assertIn(self.user, experiment.subscribers.all())
        self.assertContains(
            response,
            reverse("nimbus-ui-new-unsubscribe", kwargs={"slug": experiment.slug}),
        )


class TestNewUnsubscribeView(AuthTestCase):
    def test_post_unsubscribes_current_user(self):
        experiment = NimbusExperimentFactory.create()
        experiment.subscribers.add(self.user)

        response = self.client.post(
            reverse("nimbus-ui-new-unsubscribe", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/subscribe_bell.html")
        experiment.refresh_from_db()
        self.assertNotIn(self.user, experiment.subscribers.all())
        self.assertContains(
            response,
            reverse("nimbus-ui-new-subscribe", kwargs={"slug": experiment.slug}),
        )


class TestNewCloneView(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.experiment = NimbusExperimentFactory.create(
            slug="test-experiment",
            application="firefox-desktop",
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
        )

    def test_post_clones_experiment_and_redirects_to_detail(self):
        response = self.client.post(
            reverse("nimbus-ui-new-clone", kwargs={"slug": self.experiment.slug}),
            {"owner": self.user, "name": "Test Experiment Copy"},
            headers={"Hx-Request": "true"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["HX-Redirect"],
            reverse(
                "new-nimbus-ui-experiment-detail",
                kwargs={"slug": "test-experiment-copy"},
            ),
        )
        experiment = NimbusExperiment.objects.get(slug="test-experiment-copy")
        self.assertEqual(experiment.application, NimbusExperiment.Application.DESKTOP)
        self.assertEqual(experiment.owner, self.user)
        self.assertEqual(
            experiment.firefox_min_version, NimbusExperiment.Version.FIREFOX_120
        )

    def test_form_invalid_renders_with_experiment_context(self):
        response = self.client.post(
            reverse("nimbus-ui-new-clone", kwargs={"slug": self.experiment.slug}),
            {"owner": self.user, "name": "$."},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors)
        self.assertEqual(response.context["experiment"], self.experiment)

    def test_post_name_too_long_shows_form_error(self):
        name = "a" * (NimbusExperiment.MAX_SLUG_LEN + 1)
        existing_slugs = set(NimbusExperiment.objects.values_list("slug", flat=True))

        response = self.client.post(
            reverse("nimbus-ui-new-clone", kwargs={"slug": self.experiment.slug}),
            {"owner": self.user, "name": name},
            headers={"Hx-Request": "true"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            NimbusUIConstants.ERROR_NAME_TOO_LONG,
            response.context["form"].errors["name"],
        )
        self.assertEqual(
            set(NimbusExperiment.objects.values_list("slug", flat=True)),
            existing_slugs,
        )


class TestNewPromoteToExperimentView(AuthTestCase):
    def test_post_promotes_rollout_and_redirects_to_experiment_detail(self):
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        NimbusRolloutPhaseFactory.create(experiment=rollout, population_percent=10)

        response = self.client.post(
            reverse("nimbus-ui-new-promote-to-experiment", kwargs={"slug": rollout.slug}),
            {"name": "Promoted Experiment"},
            headers={"Hx-Request": "true"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["HX-Redirect"],
            reverse("nimbus-ui-detail", kwargs={"slug": "promoted-experiment"}),
        )
        experiment = NimbusExperiment.objects.get(slug="promoted-experiment")
        self.assertFalse(experiment.is_rollout)
        self.assertEqual(experiment.owner, self.user)
        self.assertFalse(experiment.rollout_phases.exists())

    def test_form_invalid_renders_promote_form(self):
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )

        response = self.client.post(
            reverse("nimbus-ui-new-promote-to-experiment", kwargs={"slug": rollout.slug}),
            {"name": "$."},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors)
        self.assertEqual(response.context["experiment"], rollout)
        self.assertFalse(NimbusExperiment.objects.filter(is_rollout=False).exists())


class TestNewPromoteToRolloutView(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
        )

    def _promote_to_rollout(self, name="Promoted Rollout"):
        return self.client.post(
            reverse(
                "nimbus-ui-new-promote-to-rollout",
                kwargs={"slug": self.experiment.slug},
            ),
            {"name": name, "branch_slug": self.experiment.reference_branch.slug},
            headers={"Hx-Request": "true"},
        )

    def test_post_clones_branch_to_rollout(self):
        response = self._promote_to_rollout()

        self.assertEqual(response.status_code, 200)
        rollout = NimbusExperiment.objects.get(slug="promoted-rollout")
        self.assertTrue(rollout.is_rollout)
        self.assertEqual(rollout.application, NimbusExperiment.Application.DESKTOP)
        self.assertEqual(rollout.owner, self.user)
        self.assertEqual(
            rollout.firefox_min_version, NimbusExperiment.Version.FIREFOX_120
        )
        self.assertEqual(
            rollout.reference_branch.slug, self.experiment.reference_branch.slug
        )
        self.assertEqual(rollout.branches.count(), 1)

    def test_form_invalid_renders_with_experiment_context(self):
        response = self._promote_to_rollout(name="$.")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["experiment"], self.experiment)
        self.assertTrue(response.context["form"].errors)
        self.assertFalse(NimbusExperiment.objects.filter(is_rollout=True).exists())


class TestNewToggleArchiveView(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.experiment = NimbusExperiment.objects.create(
            slug="test-experiment",
            name="Test Experiment",
            owner=self.user,
            is_archived=False,
        )

    def test_toggle_archive_status_to_archive(self):
        response = self.client.post(
            reverse(
                "nimbus-ui-new-toggle-archive", kwargs={"slug": self.experiment.slug}
            ),
            {"owner": self.user},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("HX-Refresh"), "true")

        updated_experiment = NimbusExperiment.objects.get(slug=self.experiment.slug)
        self.assertTrue(updated_experiment.is_archived)

    def test_toggle_archive_status_to_unarchive(self):
        self.experiment.is_archived = True
        self.experiment.save()

        response = self.client.post(
            reverse(
                "nimbus-ui-new-toggle-archive", kwargs={"slug": self.experiment.slug}
            ),
            {"owner": self.user},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("HX-Refresh"), "true")

        updated_experiment = NimbusExperiment.objects.get(slug=self.experiment.slug)
        self.assertFalse(updated_experiment.is_archived)

    @parameterized.expand([(True, False), (None, True)])
    def test_sidebar_resume_button_reflects_setup_issues(
        self, risk_brand, expect_disabled
    ):
        experiment = NimbusExperimentFactory.create(
            is_rollout=True,
            status=NimbusExperiment.Status.DISABLED,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_156,
            risk_brand=risk_brand,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        resume_url = reverse(
            "nimbus-ui-new-disabled-to-live-rollout", kwargs={"slug": experiment.slug}
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertContains(response, 'id="rollout-resume-btn"')
        if expect_disabled:
            self.assertNotContains(response, resume_url)
        else:
            self.assertContains(response, resume_url)

    def test_detail_page_renders_archive_button(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            reverse("nimbus-ui-new-toggle-archive", kwargs={"slug": experiment.slug}),
        )
        self.assertContains(response, "Archive")

    def test_archived_rollout_locks_card_edit_buttons(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            is_archived=True,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, NimbusUIConstants.ROLLOUT_ARCHIVED_EDIT_TOOLTIP)
        for card_id in (
            "overview",
            "schedule",
            "audience",
            "rollout-features",
            "signoff",
            "risks",
            "qa",
        ):
            self.assertNotContains(
                response,
                reverse(
                    f"nimbus-ui-new-update-{card_id}", kwargs={"slug": experiment.slug}
                ),
            )

    def test_unarchived_rollout_does_not_lock_card_edit_buttons(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            is_archived=False,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertNotContains(response, NimbusUIConstants.ROLLOUT_ARCHIVED_EDIT_TOOLTIP)
        self.assertContains(
            response,
            reverse("nimbus-ui-new-update-overview", kwargs={"slug": experiment.slug}),
        )


class TestNewToggleReviewSlackNotificationsView(AuthTestCase):
    def test_detail_page_renders_toggle_checked(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            enable_review_slack_notifications=True,
            is_rollout=True,
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="enable_review_slack_notifications"')
        self.assertContains(
            response,
            reverse(
                "nimbus-ui-new-toggle-review-slack-notifications",
                kwargs={"slug": experiment.slug},
            ),
        )
        self.assertContains(response, "checked")

    def test_post_enables_slack_notifications(self):
        experiment = NimbusExperimentFactory.create(
            enable_review_slack_notifications=False
        )

        response = self.client.post(
            reverse(
                "nimbus-ui-new-toggle-review-slack-notifications",
                kwargs={"slug": experiment.slug},
            ),
            {"enable_review_slack_notifications": "true"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "new/common/slack_notifications_toggle.html")
        experiment.refresh_from_db()
        self.assertTrue(experiment.enable_review_slack_notifications)

    def test_post_disables_slack_notifications(self):
        experiment = NimbusExperimentFactory.create(
            enable_review_slack_notifications=True
        )

        response = self.client.post(
            reverse(
                "nimbus-ui-new-toggle-review-slack-notifications",
                kwargs={"slug": experiment.slug},
            ),
            {},
        )

        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertFalse(experiment.enable_review_slack_notifications)


class TestToastTriggers(AuthTestCase):
    def assertToastTriggered(self, response, toast_id):
        self.assertEqual(
            json.loads(response.headers["HX-Trigger"]),
            {"showToast": {"id": toast_id}},
        )
        self.assertIn(toast_id, NimbusUIConstants.TOASTS)

    def test_saving_a_card_triggers_the_saved_toast(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=True
        )

        response = self.client.post(
            reverse("nimbus-ui-new-update-signoff", kwargs={"slug": experiment.slug}),
            {"qa_signoff": "on", "vp_signoff": "on", "legal_signoff": "on"},
        )

        self.assertEqual(
            json.loads(response.headers["HX-Trigger"]),
            {"showToast": {"id": NimbusUIConstants.TOAST_SAVED}, "rolloutSaved": True},
        )

    def test_subscribing_and_unsubscribing_trigger_toasts(self):
        experiment = NimbusExperimentFactory.create()

        response = self.client.post(
            reverse("nimbus-ui-new-subscribe", kwargs={"slug": experiment.slug})
        )
        self.assertToastTriggered(response, NimbusUIConstants.TOAST_SUBSCRIBED)

        response = self.client.post(
            reverse("nimbus-ui-new-unsubscribe", kwargs={"slug": experiment.slug})
        )
        self.assertToastTriggered(response, NimbusUIConstants.TOAST_UNSUBSCRIBED)

    def test_toggling_slack_notifications_triggers_toasts(self):
        experiment = NimbusExperimentFactory.create()
        url = reverse(
            "nimbus-ui-new-toggle-review-slack-notifications",
            kwargs={"slug": experiment.slug},
        )

        response = self.client.post(url, {"enable_review_slack_notifications": "on"})
        self.assertToastTriggered(response, NimbusUIConstants.TOAST_SLACK_ENABLED)

        response = self.client.post(url, {})
        self.assertToastTriggered(response, NimbusUIConstants.TOAST_SLACK_DISABLED)

    def test_every_toast_id_has_markup_on_the_page(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, is_rollout=True
        )

        response = self.client.get(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug})
        )

        for toast_id in NimbusUIConstants.TOASTS:
            self.assertContains(response, f'<div id="{toast_id}"')


class TestExperimentPreviewTransitions(AuthTestCase):
    @parameterized.expand(
        [
            (
                "nimbus-ui-new-draft-to-preview",
                NimbusExperimentFactory.Lifecycles.CREATED,
                NimbusExperiment.Status.PREVIEW,
            ),
            (
                "nimbus-ui-new-preview-to-draft",
                NimbusExperimentFactory.Lifecycles.PREVIEW,
                NimbusExperiment.Status.DRAFT,
            ),
        ]
    )
    def test_post_transitions_experiment(self, url_name, lifecycle, expected_status):
        experiment = NimbusExperimentFactory.create_with_lifecycle(lifecycle)

        self.client.post(
            reverse(url_name, kwargs={"slug": experiment.slug}),
            HTTP_HX_REQUEST="true",
        )
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, expected_status)

    def test_post_with_invalid_state_renders_experiment_sidebar(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PREVIEW
        )

        response = self.client.post(
            reverse("nimbus-ui-new-draft-to-preview", kwargs={"slug": experiment.slug}),
            HTTP_HX_REQUEST="true",
        )

        self.assertTemplateUsed(response, "new/experiments/sidebar/sidebar.html")
        self.assertIn(
            NimbusUIConstants.TOAST_STATUS_CHANGED, response.headers["HX-Trigger"]
        )


class TestExperimentLaunchViews(AuthTestCase):
    def setUp(self):
        super().setUp()

        self.mock_push_task = patch.object(
            nimbus_check_kinto_push_queue_by_collection, "apply_async"
        ).start()
        self.mock_allocate_bucket_range = patch.object(
            NimbusExperiment, "allocate_bucket_range"
        ).start()
        self.mock_emoji_task = patch(
            "experimenter.slack.tasks.add_emoji_to_message_async.delay"
        ).start()
        self.mock_remove_emoji_task = patch(
            "experimenter.slack.tasks.remove_emoji_from_message_async.delay"
        ).start()

        self.addCleanup(patch.stopall)

    def test_draft_to_review(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
        )

        response = self.client.post(
            reverse("nimbus-ui-new-draft-to-review", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.DRAFT)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.REVIEW)

    def test_preview_to_review(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.PREVIEW,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
        )

        response = self.client.post(
            reverse("nimbus-ui-new-preview-to-review", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.DRAFT)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.REVIEW)

    def test_cancel_review(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
        )

        response = self.client.post(
            reverse("nimbus-ui-new-review-to-draft", kwargs={"slug": experiment.slug}),
            {"cancel_message": "cancelled the review request"},
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.DRAFT)
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)

    def test_invalid_submission(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )

        response = self.client.post(
            reverse(
                "nimbus-ui-new-live-to-end-enrollment", kwargs={"slug": experiment.slug}
            )
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "Cannot perform this action: experiment must be in state",
            response.context["update_status_form_errors"][0],
        )

        experiment.refresh_from_db()
        self.assertEqual(
            experiment.status,
            NimbusExperiment.Status.DRAFT,
            "Status has not changed (form was not submitted)",
        )

    def test_live_to_end_enrollment_view(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_paused=False,
        )

        response = self.client.post(
            reverse(
                "nimbus-ui-new-live-to-end-enrollment", kwargs={"slug": experiment.slug}
            ),
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.REVIEW)
        self.assertTrue(experiment.is_paused)

    def test_live_to_complete_view(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_paused=False,
        )

        response = self.client.post(
            reverse("nimbus-ui-new-live-to-complete", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.COMPLETE)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.REVIEW)

    def test_approve_end_enrollment_view(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=True,
        )

        response = self.client.post(
            reverse(
                "nimbus-ui-new-approve-end-enrollment", kwargs={"slug": experiment.slug}
            ),
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(
            experiment.publish_status, NimbusExperiment.PublishStatus.APPROVED
        )
        self.assertTrue(experiment.is_paused)

    def test_approve_end_experiment_view(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.COMPLETE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=True,
        )

        response = self.client.post(
            reverse(
                "nimbus-ui-new-approve-end-experiment", kwargs={"slug": experiment.slug}
            ),
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.COMPLETE)
        self.assertEqual(
            experiment.publish_status, NimbusExperiment.PublishStatus.APPROVED
        )
        self.assertTrue(experiment.is_paused)

    def test_reject_end_enrollment_view(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=True,
        )

        response = self.client.post(
            reverse(
                "nimbus-ui-new-cancel-end-enrollment",
                kwargs={"slug": experiment.slug},
            ),
            data={
                "changelog_message": "Enrollment should continue.",
                "action_type": "end_enrollment",
            },
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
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

    def test_cancel_end_enrollment_view(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=True,
        )

        cancel_msg = NimbusUIConstants.CancelRequestMessages.END_ENROLLMENT.value
        response = self.client.post(
            reverse(
                "nimbus-ui-new-cancel-end-enrollment",
                kwargs={"slug": experiment.slug},
            ),
            data={
                "cancel_message": cancel_msg,
                "action_type": "end_enrollment",
            },
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)
        self.assertFalse(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn(cancel_msg, changelog.message)

    def test_reject_end_experiment_view(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.COMPLETE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=True,
        )

        response = self.client.post(
            reverse(
                "nimbus-ui-new-cancel-end-experiment",
                kwargs={"slug": experiment.slug},
            ),
            data={
                "changelog_message": "Experiment should continue.",
                "action_type": "end_experiment",
            },
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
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

    def test_cancel_end_experiment_view(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.COMPLETE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=True,
        )

        cancel_msg = NimbusUIConstants.CancelRequestMessages.END_EXPERIMENT.value
        response = self.client.post(
            reverse(
                "nimbus-ui-new-cancel-end-experiment",
                kwargs={"slug": experiment.slug},
            ),
            data={
                "cancel_message": cancel_msg,
                "action_type": "end_experiment",
            },
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)
        self.assertTrue(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn(cancel_msg, changelog.message)

    def test_review_to_approve_view(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
        )

        response = self.client.post(
            reverse("nimbus-ui-new-review-to-approve", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.DRAFT)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(
            experiment.publish_status, NimbusExperiment.PublishStatus.APPROVED
        )

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn(f"{self.user.email} approved the review.", changelog.message)
        self.mock_push_task.assert_called_once_with(
            countdown=5, args=[experiment.kinto_collection]
        )
        self.mock_allocate_bucket_range.assert_called_once()
