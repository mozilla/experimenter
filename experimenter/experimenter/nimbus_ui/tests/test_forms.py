from __future__ import annotations

import datetime
import io
import json
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.forms.models import model_to_dict
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone
from parameterized import parameterized
from PIL import Image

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
    NimbusExperiment,
    NimbusExperimentBranchThroughExcluded,
    NimbusExperimentBranchThroughRequired,
)
from experimenter.experiments.tests.factories import (
    NimbusBranchFactory,
    NimbusDocumentationLinkFactory,
    NimbusExperimentFactory,
    NimbusFeatureConfigFactory,
    NimbusVersionedSchemaFactory,
    TagFactory,
)
from experimenter.metrics import NimbusMetrics
from experimenter.metrics.tests import mock_nimbus_metrics
from experimenter.nimbus_ui.constants import NimbusUIConstants
from experimenter.nimbus_ui.forms import (
    AnalysisConfigForm,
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
    NimbusBranchFeatureValueForm,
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
    TagForm,
    TagFormSet,
    TakeawaysForm,
    ToggleArchiveForm,
    ToggleReviewSlackNotificationsForm,
    UnsubscribeForm,
)
from experimenter.openidc.tests.factories import UserFactory
from experimenter.outcomes import Outcomes
from experimenter.outcomes.tests import mock_valid_outcomes
from experimenter.segments import Segments
from experimenter.segments.tests.mock_segments import mock_get_segments
from experimenter.slack.constants import SlackConstants
from experimenter.targeting.constants import NimbusTargetingConfig

if TYPE_CHECKING:
    from django import forms
    from django.db import models


def get_modelform_data(
    form_cls: type[forms.ModelForm],
    instance: models.Model,
) -> dict[str, Any]:
    return model_to_dict(
        instance,
        fields=getattr(form_cls.Meta, "fields", None),
        exclude=getattr(form_cls.Meta, "exclude", None),
    )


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
            "experimenter.nimbus_ui.forms.nimbus_send_slack_notification"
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
            (
                "update_rollout",
                CancelUpdateRolloutForm,
                NimbusConstants.AlertType.UPDATE_REQUEST,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                {
                    "cancel_message": (
                        NimbusUIConstants.CancelRequestMessages.UPDATE_ROLLOUT.value
                    )
                },
            ),
        ]
    )
    def test_cancel_removes_pending_emoji(
        self, name, form_class, alert_type, status, status_next, data
    ):
        is_rollout = form_class == CancelUpdateRolloutForm
        is_paused = alert_type != NimbusConstants.AlertType.UPDATE_REQUEST

        experiment = NimbusExperimentFactory.create(
            status=status,
            status_next=status_next,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=is_paused,
            is_rollout=is_rollout,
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


class KintoPushQueueMockMixin:
    def setUp(self):
        super().setUp()
        self.mock_push_task = patch(
            "experimenter.kinto.tasks.nimbus_check_kinto_push_queue_by_collection.apply_async"
        ).start()
        self.addCleanup(self.mock_push_task.stop)


class KintoPreviewMockMixin:
    def setUp(self):
        super().setUp()
        self.mock_preview_task = patch(
            "experimenter.kinto.tasks.nimbus_synchronize_preview_experiments_in_kinto.apply_async"
        ).start()
        self.addCleanup(self.mock_preview_task.stop)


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
        self.mock_metrics = patch("experimenter.nimbus_ui.forms.metrics").start()
        self.addCleanup(self.mock_metrics.stop)


class TestSelectedFirstMixin(TestCase):
    def test_selected_options_appear_first(self):
        LocaleFactory.create(code="en-US", name="English (US)")
        LocaleFactory.create(code="de-DE", name="German (Germany)")
        locale1 = LocaleFactory.create(code="fr-FR", name="French (France)")
        locale2 = LocaleFactory.create(code="es-ES", name="Spanish (Spain)")

        experiment = NimbusExperimentFactory.create()
        experiment.locales.set([locale1, locale2])

        form = AudienceForm(instance=experiment)
        bound_field = form["locales"]

        first_two_ids = {
            int(str(bound_field[0].data["value"])),
            int(str(bound_field[1].data["value"])),
        }

        self.assertEqual(first_two_ids, {locale1.id, locale2.id})


class TestNimbusExperimentCreateForm(RequestFormTestCase):
    def test_valid_form_creates_experiment_with_changelog(self):
        data = {
            "owner": self.user,
            "name": "Test Experiment",
            "hypothesis": "test hypothesis",
            "application": NimbusExperiment.Application.DESKTOP,
        }
        form = NimbusExperimentCreateForm(data, request=self.request)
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
        form = NimbusExperimentCreateForm(data, request=self.request)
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
        form = NimbusExperimentCreateForm(data, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors["name"], [NimbusUIConstants.ERROR_SLUG_DUPLICATE])

    def test_invalid_with_placeholder_hypothesis(self):
        data = {
            "owner": self.user,
            "name": "$.",
            "hypothesis": NimbusUIConstants.HYPOTHESIS_PLACEHOLDER,
            "application": NimbusExperiment.Application.DESKTOP,
        }
        form = NimbusExperimentCreateForm(data, request=self.request)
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
        form = NimbusExperimentCreateForm(data, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()

        self.assertEqual(experiment.branches.count(), 2)
        self.assertIsNotNone(experiment.reference_branch)
        self.assertEqual(experiment.reference_branch.name, "Control")

        branch_names = set(experiment.branches.values_list("name", flat=True))
        self.assertIn("Control", branch_names)
        self.assertIn("Treatment A", branch_names)


class TestNimbusExperimentSidebarCloneForm(RequestFormTestCase):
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
        form = NimbusExperimentSidebarCloneForm(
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
        form = NimbusExperimentSidebarCloneForm(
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
        form = NimbusExperimentSidebarCloneForm(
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
        form = NimbusExperimentSidebarCloneForm(
            data, instance=parent_experiment, request=self.request
        )
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors["name"], [NimbusUIConstants.ERROR_NAME_TOO_LONG])


class TestNimbusExperimentPromoteToRolloutForm(RequestFormTestCase):
    def test_valid_clone_form_creates_experiment(self):
        parent_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            name="Original Experiment",
            slug="original-experiment",
        )

        data = {
            "owner": self.user,
            "name": "Cloned Experiment",
            "slug": "cloned-experiment",
            "branch_slug": "control",
        }
        form = NimbusExperimentPromoteToRolloutForm(
            data,
            instance=parent_experiment,
            request=self.request,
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
        self.assertTrue(cloned_experiment.is_rollout)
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
            "branch_slug": "control",
        }
        form = NimbusExperimentPromoteToRolloutForm(
            data,
            instance=parent_experiment,
            request=self.request,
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
            "branch_slug": "control",
        }
        form = NimbusExperimentPromoteToRolloutForm(
            data,
            instance=parent_experiment,
            request=self.request,
        )
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["name"], [NimbusUIConstants.ERROR_NAME_MAPS_TO_EXISTING_SLUG]
        )


class TestToggleArchiveForm(RequestFormTestCase):
    def test_toggle_archive(self):
        experiment = NimbusExperiment.objects.create(
            owner=self.user,
            name="Test Experiment",
            slug="test-experiment",
            is_archived=False,
        )

        data = {
            "owner": self.user,
        }

        form = ToggleArchiveForm(data, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid())

        updated_experiment = form.save()

        self.assertTrue(updated_experiment.is_archived)

        changelog_message = form.get_changelog_message()

        self.assertEqual(
            changelog_message, f"{self.user} set the Is Archived Flag to True"
        )

    def test_toggle_unarchive(self):
        experiment = NimbusExperiment.objects.create(
            owner=self.user,
            name="Test Experiment",
            slug="test-experiment",
            is_archived=True,
        )

        data = {
            "owner": self.user,
        }

        form = ToggleArchiveForm(data, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid())

        updated_experiment = form.save()

        self.assertFalse(updated_experiment.is_archived)

        changelog_message = form.get_changelog_message()

        self.assertEqual(
            changelog_message, f"{self.user} set the Is Archived Flag to False"
        )


class TestToggleReviewSlackNotificationsForm(RequestFormTestCase):
    @parameterized.expand(
        [
            (
                "enable",
                False,
                True,
                "enabled",
            ),
            (
                "disable",
                True,
                False,
                "disabled",
            ),
        ]
    )
    def test_toggle_slack_notifications(
        self, _name, initial_value, new_value, expected_status
    ):
        experiment = NimbusExperiment.objects.create(
            owner=self.user,
            name="Test Experiment",
            slug="test-experiment",
            enable_review_slack_notifications=initial_value,
        )

        data = {
            "enable_review_slack_notifications": new_value,
        }

        form = ToggleReviewSlackNotificationsForm(
            data, instance=experiment, request=self.request
        )
        self.assertTrue(form.is_valid())

        updated_experiment = form.save()

        self.assertEqual(updated_experiment.enable_review_slack_notifications, new_value)

        changelog_message = form.get_changelog_message()

        self.assertEqual(
            changelog_message,
            f"{self.user} {expected_status} review Slack notifications",
        )


class TestQAStatusForm(RequestFormTestCase):
    def test_form_updates_qa_fields_and_creates_changelog(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            qa_status=NimbusExperiment.QAStatus.NOT_SET,
            qa_comment="",
        )
        existing_changes = list(experiment.changes.values_list("id", flat=True))
        data = {
            "qa_status": NimbusExperiment.QAStatus.GREEN,
            "qa_comment": "tests passed",
            "qa_run_test_plan_url": "",
            "qa_run_testrail_url": "",
        }
        form = QAStatusForm(data, request=self.request, instance=experiment)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.qa_status, NimbusExperiment.QAStatus.GREEN)
        self.assertEqual(experiment.qa_comment, "tests passed")

        self.assertEqual(experiment.changes.count(), 2)
        changelog = experiment.changes.exclude(id__in=existing_changes).get()
        self.assertEqual(changelog.changed_by, self.user)
        self.assertEqual(
            changelog.message,
            "dev@example.com updated QA",
        )

    def test_form_updates_qa_run_date_when_status_changes(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            qa_status=NimbusExperiment.QAStatus.NOT_SET,
            qa_run_date=None,
        )

        data = {
            "qa_status": NimbusExperiment.QAStatus.GREEN,
            "qa_comment": "tests passed",
            "qa_run_test_plan_url": "",
            "qa_run_testrail_url": "",
        }
        form = QAStatusForm(data, request=self.request, instance=experiment)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.qa_status, NimbusExperiment.QAStatus.GREEN)
        self.assertEqual(experiment.qa_run_date, timezone.now().date())

    def test_form_updates_qa_run_date_only_when_status_changes(self):
        initial_date = datetime.date(2024, 1, 1)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            qa_status=NimbusExperiment.QAStatus.GREEN,
            qa_run_date=initial_date,
        )

        data = {
            "qa_status": NimbusExperiment.QAStatus.GREEN,
            "qa_comment": "updated comment",
            "qa_run_test_plan_url": "",
            "qa_run_testrail_url": "",
        }
        form = QAStatusForm(data, request=self.request, instance=experiment)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.qa_run_date, initial_date)

    def test_form_updates_qa_run_date_when_status_changes_from_one_to_another(self):
        old_date = datetime.date(2024, 1, 1)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            qa_status=NimbusExperiment.QAStatus.YELLOW,
            qa_run_date=old_date,
        )

        data = {
            "qa_status": NimbusExperiment.QAStatus.GREEN,
            "qa_comment": "retested and passed",
            "qa_run_test_plan_url": "",
            "qa_run_testrail_url": "",
        }
        form = QAStatusForm(data, request=self.request, instance=experiment)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.qa_status, NimbusExperiment.QAStatus.GREEN)
        self.assertEqual(experiment.qa_run_date, timezone.now().date())
        self.assertNotEqual(experiment.qa_run_date, old_date)

    def test_form_does_not_update_qa_run_date_when_changing_to_not_set(self):
        old_date = datetime.date(2024, 1, 1)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            qa_status=NimbusExperiment.QAStatus.GREEN,
            qa_run_date=old_date,
        )

        data = {
            "qa_status": NimbusExperiment.QAStatus.NOT_SET,
            "qa_comment": "resetting status",
            "qa_run_test_plan_url": "",
            "qa_run_testrail_url": "",
        }
        form = QAStatusForm(data, request=self.request, instance=experiment)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.qa_status, NimbusExperiment.QAStatus.NOT_SET)
        self.assertEqual(experiment.qa_run_date, old_date)

    def test_form_updates_qa_url_fields(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            qa_status=NimbusExperiment.QAStatus.NOT_SET,
            qa_run_test_plan_url="",
            qa_run_testrail_url="",
        )
        existing_changes = list(experiment.changes.values_list("id", flat=True))
        data = {
            "qa_status": NimbusExperiment.QAStatus.GREEN,
            "qa_comment": "tests passed",
            "qa_run_test_plan_url": "https://example.com/test-plan",
            "qa_run_testrail_url": "https://testrail.example.com/results",
        }
        form = QAStatusForm(data, request=self.request, instance=experiment)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.qa_status, NimbusExperiment.QAStatus.GREEN)
        self.assertEqual(experiment.qa_comment, "tests passed")
        self.assertEqual(experiment.qa_run_test_plan_url, "https://example.com/test-plan")
        self.assertEqual(
            experiment.qa_run_testrail_url, "https://testrail.example.com/results"
        )

        self.assertEqual(experiment.changes.count(), 2)
        changelog = experiment.changes.exclude(id__in=existing_changes).get()
        self.assertEqual(changelog.changed_by, self.user)
        self.assertEqual(
            changelog.message,
            "dev@example.com updated QA",
        )


class TestTakeawaysForm(RequestFormTestCase):
    def test_form_updates_takeaways_fields_and_creates_changelog(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            takeaways_qbr_learning=False,
            takeaways_metric_gain=False,
            takeaways_summary="",
            takeaways_gain_amount="",
            conclusion_recommendations={},
        )
        existing_changes = list(experiment.changes.values_list("id", flat=True))
        data = {
            "takeaways_qbr_learning": True,
            "takeaways_metric_gain": True,
            "takeaways_summary": "Updated summary.",
            "takeaways_gain_amount": "1%% gain in retention",
            "conclusion_recommendations": [
                NimbusExperiment.ConclusionRecommendation.CHANGE_COURSE,
                NimbusExperiment.ConclusionRecommendation.FOLLOWUP,
            ],
        }
        form = TakeawaysForm(data, request=self.request, instance=experiment)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.takeaways_qbr_learning, True)
        self.assertEqual(experiment.takeaways_metric_gain, True)
        self.assertEqual(experiment.takeaways_summary, "Updated summary.")
        self.assertEqual(experiment.takeaways_gain_amount, "1%% gain in retention")
        self.assertEqual(
            experiment.conclusion_recommendations,
            [
                NimbusExperiment.ConclusionRecommendation.CHANGE_COURSE,
                NimbusExperiment.ConclusionRecommendation.FOLLOWUP,
            ],
        )

        self.assertEqual(experiment.changes.count(), 2)
        changelog = experiment.changes.exclude(id__in=existing_changes).get()
        self.assertEqual(changelog.changed_by, self.user)
        self.assertEqual(
            changelog.message,
            "dev@example.com updated takeaways",
        )


class TestSignoffForm(RequestFormTestCase):
    def test_signoff_form_valid(self):
        experiment = NimbusExperimentFactory.create(
            name="Test Experiment",
            owner=self.user,
            qa_signoff=False,
            vp_signoff=False,
            legal_signoff=False,
        )
        data = {
            "qa_signoff": True,
            "vp_signoff": True,
            "legal_signoff": False,
        }
        form = SignoffForm(data=data, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertTrue(experiment.qa_signoff)
        self.assertTrue(experiment.vp_signoff)
        self.assertFalse(experiment.legal_signoff)

    def test_signoff_form_saves_to_changelog(self):
        """Test that saving the form also creates an entry in the changelog."""
        experiment = NimbusExperimentFactory.create(
            name="Test Experiment",
            owner=self.user,
            qa_signoff=False,
            vp_signoff=False,
            legal_signoff=False,
        )
        data = {
            "qa_signoff": True,
            "vp_signoff": True,
            "legal_signoff": True,
        }
        form = SignoffForm(data=data, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid())
        experiment = form.save()

        changelog = experiment.changes.get()
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("dev@example.com updated sign off", changelog.message)


@mock_valid_outcomes
@mock_nimbus_metrics
class TestMetricsFormBeforeHighwind(RequestFormTestCase):
    # The page is Jetstream's until the switch, so nothing here changes for it.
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
        form = MetricsForm(instance=self.experiment(), request=self.request)
        offered = dict(form.fields["outcomes"].choices)

        jetstream = Outcomes.by_application(NimbusExperiment.Application.DESKTOP)
        self.assertEqual(sorted(offered), sorted(o.slug for o in jetstream))

    def test_there_is_nothing_to_say_about_metrics(self):
        form = MetricsForm(instance=self.experiment(), request=self.request)

        self.assertNotIn("metrics", form.fields)
        self.assertEqual(form.guardrails, [])

    def test_a_jetstream_outcome_saves(self):
        jetstream = Outcomes.by_application(NimbusExperiment.Application.DESKTOP)[0]
        form = MetricsForm(
            data={"outcomes": [jetstream.slug], "segments": []},
            instance=self.experiment(),
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().outcomes, [jetstream.slug])


@mock_nimbus_metrics
class TestMetricsForm(RequestFormTestCase):
    # From the catalog fixtures: guardrails active_hours and days_of_use, a search
    # outcome covering ad_clicks and search_count, an onboarding outcome covering
    # first_run_retention.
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
        return MetricsForm(data=data, instance=experiment, request=self.request)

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
        self.assertEqual(changelog.message, "dev@example.com updated metrics")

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
        # nimbus/ outcome files hold metrics and no title of their own.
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

    def test_an_outcomes_metrics_open_checked(self):
        # Without this, a save that touched nothing reads them as unchecked.
        experiment = self.experiment(outcomes=["search"], metrics=["uri_count"])

        form = MetricsForm(instance=experiment, request=self.request)

        self.assertEqual(
            form.initial["metrics"], ["ad_clicks", "search_count", "uri_count"]
        )

    def test_an_untouched_save_keeps_the_outcome(self):
        experiment = self.experiment(outcomes=["search"], metrics=[])

        form = MetricsForm(instance=experiment, request=self.request)
        form = self.form(
            experiment,
            outcomes=experiment.outcomes,
            metrics=form.initial["metrics"],
            segments=[],
        )
        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()

        self.assertEqual(experiment.outcomes, ["search"])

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
        # Outcomes saved against the jetstream list, which nimbus/ has not caught up
        # with, would otherwise be rejected the next time the page is saved.
        experiment = self.experiment(outcomes=["newtab_do_no_harm"])

        form = self.form(experiment, outcomes=["newtab_do_no_harm"], metrics=[])

        self.assertIn("newtab_do_no_harm", dict(form.fields["outcomes"].choices))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().outcomes, ["newtab_do_no_harm"])

    def test_a_metric_the_catalog_no_longer_has_stays_checked(self):
        # metric-hub drops or renames a metric an experiment already chose.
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


class SubscriptionFormTests(RequestFormTestCase):
    def test_subscribe_form_adds_subscriber(self):
        experiment = NimbusExperimentFactory.create(
            name="Test Experiment",
            owner=self.user,
            qa_signoff=False,
            vp_signoff=False,
            legal_signoff=False,
        )
        form = SubscribeForm(instance=experiment, data={}, request=self.request)
        self.assertTrue(form.is_valid())
        form.save()
        self.assertIn(self.request.user, experiment.subscribers.all())
        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("dev@example.com added subscriber", changelog.message)

    def test_unsubscribe_form_removes_subscriber(self):
        experiment = NimbusExperimentFactory.create(
            name="Test Experiment",
            owner=self.user,
            qa_signoff=False,
            vp_signoff=False,
            legal_signoff=False,
        )
        experiment.subscribers.add(self.request.user)
        form = UnsubscribeForm(instance=experiment, data={}, request=self.request)
        self.assertTrue(form.is_valid())
        form.save()
        self.assertNotIn(self.request.user, experiment.subscribers.all())
        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("dev@example.com removed subscriber", changelog.message)


class TestDraftToPreviewForm(
    KintoPreviewMockMixin,
    AllocateBucketRangeMockMixin,
    RequestFormTestCase,
):
    def test_valid_transition(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_paused=False,
        )
        form = DraftToPreviewForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.PREVIEW)
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)
        self.assertFalse(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("launched experiment to Preview", changelog.message)
        self.mock_preview_task.assert_called_once_with(countdown=5)
        self.mock_allocate_bucket_range.assert_called_once()

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.PREVIEW,
                None,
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
        form = DraftToPreviewForm(data={}, instance=experiment, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Cannot perform this action: experiment must be in state",
            form.errors["__all__"][0],
        )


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

    @patch("experimenter.nimbus_ui.forms.nimbus_send_slack_notification")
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
    @patch("experimenter.nimbus_ui.forms.nimbus_send_slack_notification")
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
    @patch("experimenter.nimbus_ui.forms.nimbus_send_slack_notification")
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

    @patch("experimenter.nimbus_ui.forms.nimbus_send_slack_notification")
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


class TestPreviewToDraftForm(KintoPreviewMockMixin, RequestFormTestCase):
    def test_valid_transition(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.PREVIEW,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_paused=False,
        )
        experiment.published_dto = NimbusExperimentSerializer(experiment).data
        experiment.save()

        form = PreviewToDraftForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.DRAFT)
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)
        self.assertFalse(experiment.is_paused)
        self.assertEqual(experiment.published_dto, None)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("moved the experiment back to Draft", changelog.message)
        self.mock_preview_task.assert_called_once_with(countdown=5)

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
        form = PreviewToDraftForm(data={}, instance=experiment, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Cannot perform this action: experiment must be in state",
            form.errors["__all__"][0],
        )

    def test_preview_to_draft_form_resets_published_dto_and_targeting(self):
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            status=NimbusExperiment.Status.PREVIEW,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_116,
            channels=[NimbusExperiment.Channel.NIGHTLY],
        )

        experiment.published_dto = NimbusExperimentSerializer(experiment).data
        experiment.save()

        self.assertEqual(
            experiment.targeting,
            """(browserSettings.update.channel in ["nightly"]) && """
            """(version|versionCompare('116.!') >= 0)""",
        )

        form = PreviewToDraftForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.published_dto, None)

        experiment.firefox_min_version = NimbusExperiment.Version.FIREFOX_117
        experiment.channels = [NimbusExperiment.Channel.BETA]
        experiment.save()

        self.assertEqual(
            experiment.targeting,
            """(browserSettings.update.channel in ["beta"]) && """
            """(version|versionCompare('117.!') >= 0)""",
        )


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


class TestLiveToUpdateRolloutForm(
    SlackEmojiMockMixin, SlackNotificationMockMixin, RequestFormTestCase
):
    def test_valid_transition(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_paused=False,
            is_rollout=True,
            is_rollout_dirty=True,
        )
        form = LiveToUpdateRolloutForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.REVIEW)
        self.assertFalse(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("requested review to update Audience", changelog.message)

    def test_invalid_when_rollout_not_dirty(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_paused=False,
            is_rollout=True,
            is_rollout_dirty=False,
        )
        form = LiveToUpdateRolloutForm(data={}, instance=experiment, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertIn(
            NimbusExperiment.ERROR_CANNOT_UPDATE_ROLLOUT_NOT_DIRTY,
            form.errors["__all__"],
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
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                False,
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
        form = LiveToUpdateRolloutForm(data={}, instance=experiment, request=self.request)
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
            is_rollout=True,
            is_rollout_dirty=True,
            enable_review_slack_notifications=False,
        )
        form = LiveToUpdateRolloutForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        self.mock_slack_task.assert_not_called()

    @patch("experimenter.nimbus_ui.forms.nimbus_send_slack_notification")
    def test_sends_slack_when_enabled(self, mock_send_slack):
        mock_send_slack.return_value = ("1234567890.123456", "C123456")

        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
            is_rollout_dirty=True,
            enable_review_slack_notifications=True,
        )
        form = LiveToUpdateRolloutForm(data={}, instance=experiment, request=self.request)
        self.assertTrue(form.is_valid(), form.errors)

        form.save()

        mock_send_slack.assert_called_once()

        alert = NimbusAlert.objects.get(
            experiment=experiment,
            alert_type=NimbusConstants.AlertType.UPDATE_REQUEST,
        )
        self.assertEqual(alert.slack_thread_id, "1234567890.123456")
        self.assertEqual(alert.slack_channel_id, "C123456")


class TestCancelUpdateRolloutForm(
    CancelEmojiTestMixin, SlackEmojiMockMixin, RequestFormTestCase
):
    def test_valid_transition(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=False,
            is_rollout=True,
        )
        form = CancelUpdateRolloutForm(
            data={"changelog_message": "Audience update not valid."},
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
            "rejected the update review with reason: Audience update not valid.",
            changelog.message,
        )
        self.mock_remove_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.UPDATE_REQUEST,
            SlackConstants.EmojiReaction.PENDING,
        )
        self.mock_emoji_task.assert_called_once_with(
            experiment.id,
            NimbusConstants.AlertType.UPDATE_REQUEST,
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
                NimbusExperiment.Status.LIVE,
                None,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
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
        form = CancelUpdateRolloutForm(data={}, instance=experiment, request=self.request)
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Cannot perform this action: experiment must be in state",
            form.errors["__all__"][0],
        )

    def test_cancel_update_rollout_form_with_cancel_message(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_rollout=True,
        )

        form = CancelUpdateRolloutForm(
            data={"cancel_message": "Cancelled update rollout."},
            instance=experiment,
            request=self.request,
        )
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)

        changelog = experiment.changes.latest("changed_on")
        self.assertIn("Cancelled update rollout.", changelog.message)


class TestApproveUpdateRolloutForm(
    KintoPushQueueMockMixin,
    KintoPreviewMockMixin,
    AllocateBucketRangeMockMixin,
    SlackEmojiMockMixin,
    RequestFormTestCase,
):
    def test_valid_transition(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=False,
            is_rollout=True,
        )
        form = ApproveUpdateRolloutForm(
            data={}, instance=experiment, request=self.request
        )
        self.assertTrue(form.is_valid(), form.errors)

        experiment = form.save()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(
            experiment.publish_status, NimbusExperiment.PublishStatus.APPROVED
        )
        self.assertFalse(experiment.is_paused)

        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertIn("approved the update review request", changelog.message)
        self.mock_push_task.assert_called_once_with(
            countdown=5, args=[experiment.kinto_collection]
        )
        self.mock_preview_task.assert_called_once_with(countdown=5)
        self.mock_allocate_bucket_range.assert_called_once()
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
        form = ApproveUpdateRolloutForm(
            data={}, instance=experiment, request=self.request
        )
        self.assertFalse(form.is_valid())
        self.assertIn(
            "Cannot perform this action: experiment must be in state",
            form.errors["__all__"][0],
        )


class TestOverviewForm(RequestFormTestCase):
    def test_valid_form_saves(self):
        documentation_link = NimbusDocumentationLinkFactory.create()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            documentation_links=[documentation_link],
        )

        form = OverviewForm(
            instance=experiment,
            data={
                "name": "new name",
                "hypothesis": "new hypothesis",
                "risk_brand": True,
                "risk_message": True,
                "public_description": "new description",
                "risk_revenue": True,
                "risk_partner_related": True,
                # Management form data for the inline formset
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

        self.assertEqual(experiment.name, "new name")
        self.assertEqual(experiment.hypothesis, "new hypothesis")
        self.assertTrue(experiment.risk_brand)
        self.assertTrue(experiment.risk_message)
        self.assertEqual(experiment.public_description, "new description")
        self.assertTrue(experiment.risk_revenue)
        self.assertTrue(experiment.risk_partner_related)

        documentation_link = experiment.documentation_links.all().get()
        self.assertEqual(
            documentation_link.title, NimbusExperiment.DocumentationLink.DESIGN_DOC
        )
        self.assertEqual(documentation_link.link, "https://www.example.com")

    def test_name_field_is_required(self):
        documentation_link = NimbusDocumentationLinkFactory.create()

        form_data = {
            "name": "",
            "hypothesis": "new hypothesis",
            "risk_brand": True,
            "risk_message": True,
            "public_description": "new description",
            "risk_revenue": True,
            "risk_partner_related": True,
            "documentation_links-TOTAL_FORMS": "1",
            "documentation_links-INITIAL_FORMS": "1",
            "documentation_links-0-id": documentation_link.id,
            "documentation_links-0-title": (
                NimbusExperiment.DocumentationLink.DESIGN_DOC.value
            ),
            "documentation_links-0-link": "https://www.example.com",
        }

        form = OverviewForm(data=form_data)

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
                "risk_brand": True,
                "risk_message": True,
                "public_description": "new description",
                "risk_revenue": True,
                "risk_partner_related": True,
                # Management form data for the inline formset
                "documentation_links-TOTAL_FORMS": "0",
                "documentation_links-INITIAL_FORMS": "0",
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid())

        experiment = form.save()

        self.assertEqual(experiment.documentation_links.all().count(), 1)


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
                "risk_brand": True,
                "risk_message": True,
                "public_description": "new description",
                "risk_revenue": True,
                "risk_partner_related": True,
                # Management form data for the inline formset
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

        self.assertTrue(form.is_valid())

        experiment = form.save()

        self.assertEqual(experiment.documentation_links.all().count(), 0)


class TestAudienceForm(RequestFormTestCase):
    def test_multi_select_fields_show_all_when_nothing_selected(self):
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
        )

        form = AudienceForm(instance=experiment, request=self.request)

        self.assertEqual(form.fields["locales"].widget.attrs["title"], "All Locales")
        self.assertEqual(form.fields["languages"].widget.attrs["title"], "All Languages")
        self.assertEqual(form.fields["countries"].widget.attrs["title"], "All Countries")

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
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            population_percent=0.0,
            proposed_duration=0,
            proposed_enrollment=0,
            proposed_release_date=None,
            total_enrolled_clients=0,
            is_sticky=False,
            countries=[],
            locales=[],
            languages=[],
            exclude_countries=False,
            exclude_locales=False,
            exclude_languages=False,
        )

        form = AudienceForm(
            instance=experiment,
            data={
                "changelog_message": "test changelog message",
                "channels": [
                    NimbusExperiment.Channel.NIGHTLY,
                    NimbusExperiment.Channel.BETA,
                ],
                "countries": [country.id],
                "excluded_experiments_branches": [f"{excluded.slug}:None"],
                "exclude_countries": True,
                "exclude_locales": True,
                "exclude_languages": True,
                "firefox_max_version": NimbusExperiment.Version.FIREFOX_84,
                "firefox_min_version": NimbusExperiment.Version.FIREFOX_83,
                "is_sticky": True,
                "languages": [language.id],
                "locales": [locale.id],
                "newtab_addon_min_version": "153.3.20260605.21338",
                "population_percent": 10,
                "proposed_duration": 120,
                "proposed_enrollment": 42,
                "required_experiments_branches": [f"{required.slug}:None"],
                "targeting_config_slug": (NimbusExperiment.TargetingConfig.FIRST_RUN),
                "total_enrolled_clients": 100,
            },
            request=self.request,
        )

        self.assertEqual(experiment.changes.count(), 0)
        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()

        self.assertEqual(experiment.changes.count(), 1)
        self.assertEqual(
            set(experiment.channels),
            {NimbusExperiment.Channel.NIGHTLY, NimbusExperiment.Channel.BETA},
        )
        self.assertEqual(experiment.newtab_addon_min_version, "153.3.20260605.21338")
        self.assertEqual(
            experiment.firefox_min_version, NimbusExperiment.Version.FIREFOX_83
        )
        self.assertEqual(
            experiment.firefox_max_version, NimbusExperiment.Version.FIREFOX_84
        )
        self.assertEqual(experiment.population_percent, 10)
        self.assertEqual(experiment.proposed_duration, 120)
        self.assertEqual(experiment.proposed_enrollment, 42)
        self.assertEqual(
            experiment.targeting_config_slug,
            NimbusExperiment.TargetingConfig.FIRST_RUN,
        )
        self.assertEqual(experiment.total_enrolled_clients, 100)
        self.assertEqual(list(experiment.countries.all()), [country])
        self.assertEqual(list(experiment.locales.all()), [locale])
        self.assertEqual(list(experiment.languages.all()), [language])
        self.assertTrue(experiment.exclude_countries)
        self.assertTrue(experiment.exclude_locales)
        self.assertTrue(experiment.exclude_languages)
        self.assertTrue(experiment.is_sticky)
        self.assertEqual(experiment.excluded_experiments.get(), excluded)
        self.assertTrue(
            NimbusExperimentBranchThroughExcluded.objects.filter(
                parent_experiment=experiment, child_experiment=excluded, branch_slug=None
            ).exists()
        )
        self.assertEqual(experiment.required_experiments.get(), required)
        self.assertTrue(
            NimbusExperimentBranchThroughRequired.objects.filter(
                parent_experiment=experiment, child_experiment=required, branch_slug=None
            ).exists()
        )

    @parameterized.expand(
        [
            (application,)
            for application in NimbusExperiment.Application
            if application != NimbusExperiment.Application.DESKTOP
        ]
    )
    def test_valid_form_saves_non_desktop(self, application):
        country = CountryFactory.create()
        locale = LocaleFactory.create()
        language = LanguageFactory.create()
        excluded = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
        )
        required = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
        )
        experiment = NimbusExperimentFactory.create(
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            application=application,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            targeting_config_slug=NimbusExperiment.TargetingConfig.NO_TARGETING,
            population_percent=0.0,
            proposed_duration=0,
            proposed_enrollment=0,
            proposed_release_date=None,
            total_enrolled_clients=0,
            is_sticky=False,
            countries=[],
            locales=[],
            languages=[],
        )

        targeting_config_slugs = [
            targeting.slug
            for targeting in NimbusTargetingConfig.targeting_configs
            if application.name in targeting.application_choice_names
        ]

        new_targeting_config_slug = NimbusExperiment.TargetingConfig.NO_TARGETING
        if targeting_config_slugs:
            new_targeting_config_slug = targeting_config_slugs[0]

        new_channel = next(iter(experiment.application_config.channel_app_id.keys()))

        form = AudienceForm(
            instance=experiment,
            data={
                "changelog_message": "test changelog message",
                "channel": new_channel,
                "countries": [country.id],
                "excluded_experiments_branches": [f"{excluded.slug}:None"],
                "firefox_max_version": NimbusExperiment.Version.FIREFOX_84,
                "firefox_min_version": NimbusExperiment.Version.FIREFOX_83,
                "is_sticky": True,
                "languages": [language.id],
                "locales": [locale.id],
                "population_percent": 10,
                "proposed_duration": 120,
                "proposed_enrollment": 42,
                "required_experiments_branches": [f"{required.slug}:None"],
                "targeting_config_slug": new_targeting_config_slug,
                "total_enrolled_clients": 100,
            },
            request=self.request,
        )

        self.assertEqual(experiment.changes.count(), 0)
        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()

        self.assertEqual(experiment.changes.count(), 1)
        self.assertEqual(experiment.channel, new_channel)
        self.assertEqual(
            experiment.firefox_min_version, NimbusExperiment.Version.FIREFOX_83
        )
        self.assertEqual(
            experiment.firefox_max_version, NimbusExperiment.Version.FIREFOX_84
        )
        self.assertEqual(experiment.population_percent, 10)
        self.assertEqual(experiment.proposed_duration, 120)
        self.assertEqual(experiment.proposed_enrollment, 42)
        self.assertEqual(
            experiment.targeting_config_slug,
            new_targeting_config_slug,
        )
        self.assertEqual(experiment.total_enrolled_clients, 100)
        self.assertEqual(list(experiment.countries.all()), [country])
        self.assertEqual(list(experiment.locales.all()), [locale])
        self.assertEqual(list(experiment.languages.all()), [language])
        self.assertTrue(experiment.is_sticky)
        self.assertEqual(experiment.excluded_experiments.get(), excluded)
        self.assertTrue(
            NimbusExperimentBranchThroughExcluded.objects.filter(
                parent_experiment=experiment, child_experiment=excluded, branch_slug=None
            ).exists()
        )
        self.assertEqual(experiment.required_experiments.get(), required)
        self.assertTrue(
            NimbusExperimentBranchThroughRequired.objects.filter(
                parent_experiment=experiment, child_experiment=required, branch_slug=None
            ).exists()
        )

    def test_mobile_first_run_saves(self):
        experiment = NimbusExperimentFactory.create(
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            population_percent=0.0,
            proposed_duration=0,
            proposed_enrollment=0,
            proposed_release_date=None,
            total_enrolled_clients=0,
            is_sticky=False,
            is_first_run=False,
            countries=[],
            locales=[],
            languages=[],
        )

        form = AudienceForm(
            instance=experiment,
            data={
                "changelog_message": "test changelog message",
                "channel": NimbusExperiment.Channel.BETA,
                "countries": [],
                "excluded_experiments_branches": [],
                "firefox_max_version": NimbusExperiment.Version.FIREFOX_84,
                "firefox_min_version": NimbusExperiment.Version.FIREFOX_83,
                "is_sticky": True,
                "is_first_run": True,
                "languages": [],
                "locales": [],
                "population_percent": 10,
                "proposed_duration": 120,
                "proposed_enrollment": 42,
                "proposed_release_date": "2023-01-01",
                "required_experiments_branches": [],
                "targeting_config_slug": (NimbusExperiment.TargetingConfig.FIRST_RUN),
                "total_enrolled_clients": 100,
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()

        self.assertTrue(experiment.is_first_run)
        self.assertEqual(experiment.proposed_release_date, datetime.date(2023, 1, 1))

    def test_archived_required_or_excluded_is_valid(self):
        country = CountryFactory.create()
        locale = LocaleFactory.create()
        language = LanguageFactory.create()
        excluded = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            name="archived-excluded",
            application=NimbusExperiment.Application.DESKTOP,
            is_archived=True,
        )
        required = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            name="archived-required",
            application=NimbusExperiment.Application.DESKTOP,
            is_archived=True,
        )
        experiment = NimbusExperimentFactory.create(
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            population_percent=0.0,
            proposed_duration=0,
            proposed_enrollment=0,
            proposed_release_date=None,
            total_enrolled_clients=0,
            is_sticky=False,
            countries=[],
            locales=[],
            languages=[],
        )

        form = AudienceForm(
            instance=experiment,
            data={
                "changelog_message": "test changelog message",
                "channel": NimbusExperiment.Channel.BETA,
                "countries": [country.id],
                "excluded_experiments_branches": [f"{excluded.slug}:None"],
                "firefox_max_version": NimbusExperiment.Version.FIREFOX_84,
                "firefox_min_version": NimbusExperiment.Version.FIREFOX_83,
                "is_sticky": True,
                "languages": [language.id],
                "locales": [locale.id],
                "population_percent": 10,
                "proposed_duration": 120,
                "proposed_enrollment": 42,
                "required_experiments_branches": [f"{required.slug}:None"],
                "targeting_config_slug": (NimbusExperiment.TargetingConfig.FIRST_RUN),
                "total_enrolled_clients": 100,
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()
        self.assertEqual(experiment.excluded_experiments.get(), excluded)
        self.assertEqual(experiment.required_experiments.get(), required)

    def test_launched_rollout_update_with_archived_required_excluded(self):
        """A launched rollout with archived required/excluded experiments can
        still be updated (e.g. population size change)."""
        excluded = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        required = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment = NimbusExperimentFactory.create(
            is_rollout=True,
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            is_paused=False,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            population_percent=5,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.BETA],
            excluded_experiments=[excluded],
            required_experiments=[required],
        )

        # Archive the required/excluded experiments after launch
        excluded.is_archived = True
        excluded.save()
        required.is_archived = True
        required.save()

        form = AudienceForm(
            instance=experiment,
            data={
                "changelog_message": "updating population",
                "channel": NimbusExperiment.Channel.BETA,
                "countries": [],
                "excluded_experiments_branches": [f"{excluded.slug}:None"],
                "firefox_max_version": NimbusExperiment.Version.FIREFOX_84,
                "firefox_min_version": NimbusExperiment.Version.FIREFOX_83,
                "is_sticky": False,
                "languages": [],
                "locales": [],
                "population_percent": 10,
                "proposed_duration": 0,
                "proposed_enrollment": 0,
                "required_experiments_branches": [f"{required.slug}:None"],
                "targeting_config_slug": NimbusExperiment.TargetingConfig.NO_TARGETING,
                "total_enrolled_clients": 0,
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        updated_experiment = form.save()
        updated_experiment.refresh_from_db()

        self.assertEqual(updated_experiment.population_percent, 10)
        self.assertTrue(updated_experiment.is_rollout_dirty)
        self.assertEqual(updated_experiment.excluded_experiments.get(), excluded)
        self.assertEqual(updated_experiment.required_experiments.get(), required)

    def test_check_rollout_dirty_sets_flag(self):
        experiment = NimbusExperimentFactory.create(
            is_rollout=True,
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            is_paused=False,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            population_percent=5,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.BETA],
        )

        form = AudienceForm(
            instance=experiment,
            data={
                "changelog_message": "updating population",
                "channel": NimbusExperiment.Channel.BETA,
                "countries": [],
                "excluded_experiments_branches": [],
                "firefox_max_version": NimbusExperiment.Version.FIREFOX_84,
                "firefox_min_version": NimbusExperiment.Version.FIREFOX_83,
                "is_sticky": False,
                "languages": [],
                "locales": [],
                "population_percent": 10,
                "proposed_duration": 0,
                "proposed_enrollment": 0,
                "required_experiments_branches": [],
                "targeting_config_slug": NimbusExperiment.TargetingConfig.NO_TARGETING,
                "total_enrolled_clients": 0,
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        updated_experiment = form.save()
        updated_experiment.refresh_from_db()

        self.assertTrue(updated_experiment.is_rollout_dirty)

    def test_fields_are_disabled_in_live_rollout(self):
        experiment = NimbusExperimentFactory.create(
            is_rollout=True,
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            is_paused=False,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            population_percent=5,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.BETA],
        )

        form = AudienceForm(instance=experiment, request=self.request)

        for field_name, field in form.fields.items():
            if field_name == "population_percent":
                self.assertFalse(field.disabled, f"{field_name} should be editable")
            else:
                self.assertTrue(field.disabled, f"{field_name} should be disabled")

    @parameterized.expand(
        [(application,) for application in NimbusExperiment.Application]
    )
    def test_targeting_config_choices_filtered_by_application(self, application):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, application=application
        )

        form = AudienceForm(instance=experiment, request=self.request)

        actual_slugs = {slug for slug, _ in form.fields["targeting_config_slug"].choices}

        expected_slugs = {
            targeting.slug
            for targeting in NimbusTargetingConfig.targeting_configs
            if application.name in targeting.application_choice_names
        }

        self.assertEqual(
            actual_slugs,
            expected_slugs,
            msg=(
                f"Targeting config slugs did not match for application: "
                f"{application.name}"
            ),
        )

    def test_channels_choices_filtered_by_application(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )

        form = AudienceForm(instance=experiment, request=self.request)

        actual_channels = set(form.fields["channels"].choices)
        expected_channels = {
            (channel.value, channel.label)
            for channel in NimbusExperiment.Channel
            if channel in experiment.application_config.channel_app_id
            and channel.value != NimbusExperiment.Channel.NO_CHANNEL
        }

        self.assertEqual(
            actual_channels,
            expected_channels,
            msg="Channel choices did not match for desktop",
        )

    def test_is_first_run_disabled_for_labs(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="",
            firefox_labs_description="",
            is_rollout=True,
        )

        form = AudienceForm(instance=experiment, request=self.request)

        self.assertTrue(form.fields["is_first_run"].disabled)

    @mock_valid_addon_versions
    def test_newtab_addon_min_version_choices_are_newest_first(self):
        Addons.clear_cache()
        self.addCleanup(Addons.clear_cache)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )

        form = AudienceForm(instance=experiment, request=self.request)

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
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )

        form = AudienceForm(
            instance=experiment,
            data={
                "changelog_message": "test changelog message",
                "newtab_addon_min_version": version,
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().newtab_addon_min_version, version)


class TestNimbusBranchesForm(RequestFormTestCase):
    def test_branches_form_saves_branches(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config1 = NimbusFeatureConfigFactory.create(application=application)
        feature_config2 = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config1, feature_config2],
            equal_branch_ratio=False,
            is_localized=False,
            is_rollout=False,
            localizations=None,
            prevent_pref_conflicts=False,
            warn_feature_schema=False,
        )
        experiment.branches.all().delete()
        experiment.changes.all().delete()

        reference_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        treatment_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        experiment.reference_branch = reference_branch
        experiment.save()

        reference_branch_feature_config1_value = reference_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        reference_branch_feature_config2_value = reference_branch.feature_values.filter(
            feature_config=feature_config2
        ).get()
        treatment_branch_feature_config1_value = treatment_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        treatment_branch_feature_config2_value = treatment_branch.feature_values.filter(
            feature_config=feature_config2
        ).get()

        reference_screenshot = reference_branch.screenshots.first()
        treatment_screenshot = treatment_branch.screenshots.first()

        # Create a valid in-memory PNG image
        image_bytes = io.BytesIO()
        image = Image.new("RGB", (10, 10), color="red")
        image.save(image_bytes, format="PNG")
        image_bytes.seek(0)
        dummy_image = SimpleUploadedFile(
            "test.png", image_bytes.read(), content_type="image/png"
        )

        form = NimbusBranchesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config1.id, feature_config2.id],
                "equal_branch_ratio": False,
                "is_rollout": False,
                "prevent_pref_conflicts": True,
                "warn_feature_schema": True,
                "branches-TOTAL_FORMS": "2",
                "branches-INITIAL_FORMS": "2",
                "branches-MIN_NUM_FORMS": "0",
                "branches-MAX_NUM_FORMS": "1000",
                "branches-0-id": reference_branch.id,
                "branches-0-name": "Control",
                "branches-0-description": "Control Description",
                "branches-0-ratio": 2,
                "branches-0-feature-value-TOTAL_FORMS": "2",
                "branches-0-feature-value-INITIAL_FORMS": "2",
                "branches-0-feature-value-MIN_NUM_FORMS": "0",
                "branches-0-feature-value-MAX_NUM_FORMS": "1000",
                "branches-0-feature-value-0-id": (
                    reference_branch_feature_config1_value.id
                ),
                "branches-0-feature-value-0-value": json.dumps(
                    {"control-feature1-key": "control-feature-1-value"}
                ),
                "branches-0-feature-value-1-id": (
                    reference_branch_feature_config2_value.id
                ),
                "branches-0-feature-value-1-value": json.dumps(
                    {"control-feature-2-key": "control-feature-2-value"}
                ),
                "branches-0-screenshots-TOTAL_FORMS": "1",
                "branches-0-screenshots-INITIAL_FORMS": "1",
                "branches-0-screenshots-MIN_NUM_FORMS": "0",
                "branches-0-screenshots-MAX_NUM_FORMS": "1000",
                "branches-0-screenshots-0-id": reference_screenshot.id,
                "branches-0-screenshots-0-description": "Updated control screenshot",
                "branches-0-screenshots-0-image": dummy_image,
                "branches-1-id": treatment_branch.id,
                "branches-1-name": "Treatment",
                "branches-1-description": "Treatment Description",
                "branches-1-ratio": 3,
                "branches-1-feature-value-TOTAL_FORMS": "2",
                "branches-1-feature-value-INITIAL_FORMS": "2",
                "branches-1-feature-value-MIN_NUM_FORMS": "0",
                "branches-1-feature-value-MAX_NUM_FORMS": "1000",
                "branches-1-feature-value-0-id": (
                    treatment_branch_feature_config1_value.id
                ),
                "branches-1-feature-value-0-value": json.dumps(
                    {"treatment-feature-1-key": "treatment-feature-1-value"}
                ),
                "branches-1-feature-value-1-id": (
                    treatment_branch_feature_config2_value.id
                ),
                "branches-1-feature-value-1-value": json.dumps(
                    {"treatment-feature-2-key": "treatment-feature-2-value"}
                ),
                "branches-1-screenshots-TOTAL_FORMS": "1",
                "branches-1-screenshots-INITIAL_FORMS": "1",
                "branches-1-screenshots-MIN_NUM_FORMS": "0",
                "branches-1-screenshots-MAX_NUM_FORMS": "1000",
                "branches-1-screenshots-0-id": treatment_screenshot.id,
                "branches-1-screenshots-0-description": "Updated treatment screenshot",
                "branches-1-screenshots-0-image": dummy_image,
                "is_localized": True,
                "localizations": json.dumps({"localization-key": "localization-value"}),
            },
            files={
                "branches-0-screenshots-0-image": dummy_image,
                "branches-1-screenshots-0-image": dummy_image,
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        form.save()
        experiment = NimbusExperiment.objects.get(id=experiment.id)

        self.assertEqual(
            set(experiment.feature_configs.all()), {feature_config1, feature_config2}
        )
        self.assertFalse(experiment.equal_branch_ratio)
        self.assertFalse(experiment.is_rollout)
        self.assertTrue(experiment.prevent_pref_conflicts)
        self.assertTrue(experiment.warn_feature_schema)
        self.assertTrue(experiment.is_localized)
        self.assertEqual(
            experiment.localizations,
            json.dumps({"localization-key": "localization-value"}),
        )
        self.assertEqual(experiment.reference_branch.name, "Control")
        self.assertEqual(experiment.reference_branch.slug, "control")
        self.assertEqual(experiment.reference_branch.description, "Control Description")
        self.assertEqual(experiment.reference_branch.ratio, 2)
        self.assertEqual(
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config1
            )
            .get()
            .value,
            json.dumps({"control-feature1-key": "control-feature-1-value"}),
        )
        self.assertEqual(
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config2
            )
            .get()
            .value,
            json.dumps({"control-feature-2-key": "control-feature-2-value"}),
        )

        treatment_branch = experiment.treatment_branches[0]
        self.assertEqual(treatment_branch.name, "Treatment")
        self.assertEqual(treatment_branch.slug, "treatment")
        self.assertEqual(treatment_branch.description, "Treatment Description")
        self.assertEqual(treatment_branch.ratio, 3)
        self.assertEqual(
            treatment_branch.feature_values.filter(feature_config=feature_config1)
            .get()
            .value,
            json.dumps({"treatment-feature-1-key": "treatment-feature-1-value"}),
        )
        self.assertEqual(
            treatment_branch.feature_values.filter(feature_config=feature_config2)
            .get()
            .value,
            json.dumps({"treatment-feature-2-key": "treatment-feature-2-value"}),
        )

        self.assertEqual(
            experiment.reference_branch.screenshots.get(
                id=reference_screenshot.id
            ).description,
            "Updated control screenshot",
        )
        self.assertEqual(
            experiment.treatment_branches[0]
            .screenshots.get(id=treatment_screenshot.id)
            .description,
            "Updated treatment screenshot",
        )

        changelog = experiment.changes.get()
        self.assertIn("updated branches", changelog.message)
        changelog_branches = changelog.experiment_data["branches"]
        changelog_fv_values = [
            fv["value"] for b in changelog_branches for fv in b["feature_values"]
        ]
        self.assertIn(
            json.dumps({"control-feature1-key": "control-feature-1-value"}),
            changelog_fv_values,
        )
        self.assertIn(
            json.dumps({"treatment-feature-1-key": "treatment-feature-1-value"}),
            changelog_fv_values,
        )

    def test_branches_form_saves_added_feature_config(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config1 = NimbusFeatureConfigFactory.create(application=application)
        feature_config2 = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config1],
            equal_branch_ratio=False,
        )
        experiment.branches.all().delete()

        reference_branch = NimbusBranchFactory.create(experiment=experiment)
        treatment_branch = NimbusBranchFactory.create(experiment=experiment)
        experiment.reference_branch = reference_branch
        experiment.save()

        reference_branch_feature_config1_value = reference_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        treatment_branch_feature_config1_value = treatment_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()

        form = NimbusBranchesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config1.id, feature_config2.id],
                "equal_branch_ratio": True,
                "branches-TOTAL_FORMS": "2",
                "branches-INITIAL_FORMS": "2",
                "branches-MIN_NUM_FORMS": "0",
                "branches-MAX_NUM_FORMS": "1000",
                "branches-0-id": reference_branch.id,
                "branches-0-name": "Control",
                "branches-0-description": "Control Description",
                "branches-0-feature-value-TOTAL_FORMS": "1",
                "branches-0-feature-value-INITIAL_FORMS": "1",
                "branches-0-feature-value-MIN_NUM_FORMS": "0",
                "branches-0-feature-value-MAX_NUM_FORMS": "1000",
                "branches-0-feature-value-0-id": (
                    reference_branch_feature_config1_value.id
                ),
                "branches-0-feature-value-0-value": json.dumps(
                    {"control-feature1-key": "control-feature-1-value"}
                ),
                "branches-1-id": treatment_branch.id,
                "branches-1-name": "Treatment",
                "branches-1-description": "Treatment Description",
                "branches-1-feature-value-TOTAL_FORMS": "1",
                "branches-1-feature-value-INITIAL_FORMS": "1",
                "branches-1-feature-value-MIN_NUM_FORMS": "0",
                "branches-1-feature-value-MAX_NUM_FORMS": "1000",
                "branches-1-feature-value-0-id": (
                    treatment_branch_feature_config1_value.id
                ),
                "branches-1-feature-value-0-value": json.dumps(
                    {"treatment-feature-1-key": "treatment-feature-1-value"}
                ),
                "is_localized": True,
                "localizations": json.dumps({"localization-key": "localization-value"}),
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        form.save()
        experiment = NimbusExperiment.objects.get(id=experiment.id)

        self.assertEqual(
            set(experiment.feature_configs.all()), {feature_config1, feature_config2}
        )
        self.assertEqual(
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config1
            ).get(),
            reference_branch_feature_config1_value,
        )
        self.assertTrue(
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config2, value="{}"
            ).exists()
        )

        treatment_branch = experiment.treatment_branches[0]
        self.assertEqual(
            treatment_branch.feature_values.filter(feature_config=feature_config1).get(),
            treatment_branch_feature_config1_value,
        )
        self.assertTrue(
            treatment_branch.feature_values.filter(
                feature_config=feature_config2, value="{}"
            ).exists(),
        )

    def test_branches_form_saves_removed_feature_config(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config1 = NimbusFeatureConfigFactory.create(application=application)
        feature_config2 = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config1, feature_config2],
            equal_branch_ratio=False,
        )
        experiment.branches.all().delete()

        reference_branch = NimbusBranchFactory.create(experiment=experiment)
        treatment_branch = NimbusBranchFactory.create(experiment=experiment)
        experiment.reference_branch = reference_branch
        experiment.save()

        reference_branch_feature_config1_value = reference_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        reference_branch_feature_config2_value = reference_branch.feature_values.filter(
            feature_config=feature_config2
        ).get()
        treatment_branch_feature_config1_value = treatment_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        treatment_branch_feature_config2_value = treatment_branch.feature_values.filter(
            feature_config=feature_config2
        ).get()

        form = NimbusBranchesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config1.id],
                "equal_branch_ratio": True,
                "branches-TOTAL_FORMS": "2",
                "branches-INITIAL_FORMS": "2",
                "branches-MIN_NUM_FORMS": "0",
                "branches-MAX_NUM_FORMS": "1000",
                "branches-0-id": reference_branch.id,
                "branches-0-name": "Control",
                "branches-0-description": "Control Description",
                "branches-0-feature-value-TOTAL_FORMS": "2",
                "branches-0-feature-value-INITIAL_FORMS": "2",
                "branches-0-feature-value-MIN_NUM_FORMS": "0",
                "branches-0-feature-value-MAX_NUM_FORMS": "1000",
                "branches-0-feature-value-0-id": (
                    reference_branch_feature_config1_value.id
                ),
                "branches-0-feature-value-0-value": {
                    "control-feature1-key": "control-feature-1-value"
                },
                "branches-0-feature-value-1-id": (
                    reference_branch_feature_config2_value.id
                ),
                "branches-0-feature-value-1-value": {
                    "control-feature-2-key": "control-feature-2-value"
                },
                "branches-1-id": treatment_branch.id,
                "branches-1-name": "Treatment",
                "branches-1-description": "Treatment Description",
                "branches-1-feature-value-TOTAL_FORMS": "2",
                "branches-1-feature-value-INITIAL_FORMS": "2",
                "branches-1-feature-value-MIN_NUM_FORMS": "0",
                "branches-1-feature-value-MAX_NUM_FORMS": "1000",
                "branches-1-feature-value-0-id": (
                    treatment_branch_feature_config1_value.id
                ),
                "branches-1-feature-value-0-value": {
                    "treatment-feature-1-key": "treatment-feature-1-value"
                },
                "branches-1-feature-value-1-id": (
                    treatment_branch_feature_config2_value.id
                ),
                "branches-1-feature-value-1-value": {
                    "treatment-feature-2-key": "treatment-feature-2-value"
                },
                "is_localized": True,
                "localizations": {"localization-key": "localization-value"},
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        form.save()
        experiment = NimbusExperiment.objects.get(id=experiment.id)

        self.assertEqual(set(experiment.feature_configs.all()), {feature_config1})
        self.assertEqual(
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config1
            ).get(),
            reference_branch_feature_config1_value,
        )
        self.assertFalse(
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config2
            ).exists()
        )

        treatment_branch = experiment.treatment_branches[0]
        self.assertEqual(
            treatment_branch.feature_values.filter(feature_config=feature_config1).get(),
            treatment_branch_feature_config1_value,
        )
        self.assertFalse(
            treatment_branch.feature_values.filter(
                feature_config=feature_config2
            ).exists(),
        )

    def test_branches_form_equal_branch_ratio_sets_ratio_to_1(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config1 = NimbusFeatureConfigFactory.create(application=application)
        feature_config2 = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config1, feature_config2],
            equal_branch_ratio=False,
        )
        experiment.branches.all().delete()
        experiment.changes.all().delete()

        reference_branch = NimbusBranchFactory.create(experiment=experiment, ratio=2)
        treatment_branch = NimbusBranchFactory.create(experiment=experiment, ratio=3)
        experiment.reference_branch = reference_branch
        experiment.save()

        reference_branch_feature_config1_value = reference_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        reference_branch_feature_config2_value = reference_branch.feature_values.filter(
            feature_config=feature_config2
        ).get()
        treatment_branch_feature_config1_value = treatment_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        treatment_branch_feature_config2_value = treatment_branch.feature_values.filter(
            feature_config=feature_config2
        ).get()

        form = NimbusBranchesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config1.id, feature_config2.id],
                "equal_branch_ratio": True,
                "branches-TOTAL_FORMS": "2",
                "branches-INITIAL_FORMS": "2",
                "branches-MIN_NUM_FORMS": "0",
                "branches-MAX_NUM_FORMS": "1000",
                "branches-0-id": reference_branch.id,
                "branches-0-name": "Control",
                "branches-0-description": "Control Description",
                "branches-0-feature-value-TOTAL_FORMS": "2",
                "branches-0-feature-value-INITIAL_FORMS": "2",
                "branches-0-feature-value-MIN_NUM_FORMS": "0",
                "branches-0-feature-value-MAX_NUM_FORMS": "1000",
                "branches-0-feature-value-0-id": (
                    reference_branch_feature_config1_value.id
                ),
                "branches-0-feature-value-0-value": {
                    "control-feature1-key": "control-feature-1-value"
                },
                "branches-0-feature-value-1-id": (
                    reference_branch_feature_config2_value.id
                ),
                "branches-0-feature-value-1-value": {
                    "control-feature-2-key": "control-feature-2-value"
                },
                "branches-1-id": treatment_branch.id,
                "branches-1-name": "Treatment",
                "branches-1-description": "Treatment Description",
                "branches-1-feature-value-TOTAL_FORMS": "2",
                "branches-1-feature-value-INITIAL_FORMS": "2",
                "branches-1-feature-value-MIN_NUM_FORMS": "0",
                "branches-1-feature-value-MAX_NUM_FORMS": "1000",
                "branches-1-feature-value-0-id": (
                    treatment_branch_feature_config1_value.id
                ),
                "branches-1-feature-value-0-value": {
                    "treatment-feature-1-key": "treatment-feature-1-value"
                },
                "branches-1-feature-value-1-id": (
                    treatment_branch_feature_config2_value.id
                ),
                "branches-1-feature-value-1-value": {
                    "treatment-feature-2-key": "treatment-feature-2-value"
                },
                "is_localized": True,
                "localizations": {"localization-key": "localization-value"},
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        form.save()
        experiment = NimbusExperiment.objects.get(id=experiment.id)
        self.assertTrue(experiment.equal_branch_ratio)

        self.assertEqual(experiment.reference_branch.ratio, 1)

        treatment_branch = experiment.treatment_branches[0]
        self.assertEqual(treatment_branch.ratio, 1)

    def test_errors_propagate(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config1 = NimbusFeatureConfigFactory.create(application=application)
        feature_config2 = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config1, feature_config2],
            equal_branch_ratio=False,
            is_localized=False,
            localizations=None,
        )
        experiment.branches.all().delete()

        reference_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        experiment.reference_branch = reference_branch
        experiment.save()

        form = NimbusBranchesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config1.id, feature_config2.id],
                "equal_branch_ratio": False,
                "branches-TOTAL_FORMS": "1",
                "branches-INITIAL_FORMS": "1",
                "branches-MIN_NUM_FORMS": "0",
                "branches-MAX_NUM_FORMS": "1000",
                "branches-0-id": reference_branch.id,
                "branches-0-name": "Control",
                "branches-0-description": "Control Description",
                "branches-0-ratio": 2,
                # create a phantom missing form to force validation failure
                "branches-0-feature-value-TOTAL_FORMS": "1",
                "branches-0-feature-value-INITIAL_FORMS": "1",
                "branches-0-feature-value-MIN_NUM_FORMS": "0",
                "branches-0-feature-value-MAX_NUM_FORMS": "1000",
                # Screenshot formset with missing id field to force validation failure
                "branches-0-screenshots-TOTAL_FORMS": "1",
                "branches-0-screenshots-INITIAL_FORMS": "1",
                "branches-0-screenshots-MIN_NUM_FORMS": "0",
                "branches-0-screenshots-MAX_NUM_FORMS": "1000",
                # No id for screenshot 0
                "is_localized": True,
                "localizations": json.dumps({"localization-key": "localization-value"}),
            },
            request=self.request,
        )

        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors,
            {
                "branches": [
                    {
                        "branch_feature_values": [
                            {"id": ["This field is required."]},
                        ],
                        "screenshots": [
                            {"id": ["This field is required."]},
                        ],
                    },
                ]
            },
        )

    def test_is_rollout_deletes_treatment_branches(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config1 = NimbusFeatureConfigFactory.create(application=application)
        feature_config2 = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config1, feature_config2],
            equal_branch_ratio=False,
            is_localized=False,
            localizations=None,
            is_rollout=False,
        )
        experiment.branches.all().delete()
        experiment.changes.all().delete()

        reference_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        treatment_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        experiment.reference_branch = reference_branch
        experiment.save()

        reference_branch_feature_config1_value = reference_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        reference_branch_feature_config2_value = reference_branch.feature_values.filter(
            feature_config=feature_config2
        ).get()
        treatment_branch_feature_config1_value = treatment_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        treatment_branch_feature_config2_value = treatment_branch.feature_values.filter(
            feature_config=feature_config2
        ).get()

        form = NimbusBranchesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config1.id, feature_config2.id],
                "equal_branch_ratio": False,
                "is_rollout": True,
                "branches-TOTAL_FORMS": "2",
                "branches-INITIAL_FORMS": "2",
                "branches-MIN_NUM_FORMS": "0",
                "branches-MAX_NUM_FORMS": "1000",
                "branches-0-id": reference_branch.id,
                "branches-0-name": "Control",
                "branches-0-description": "Control Description",
                "branches-0-ratio": 2,
                "branches-0-feature-value-TOTAL_FORMS": "2",
                "branches-0-feature-value-INITIAL_FORMS": "2",
                "branches-0-feature-value-MIN_NUM_FORMS": "0",
                "branches-0-feature-value-MAX_NUM_FORMS": "1000",
                "branches-0-feature-value-0-id": (
                    reference_branch_feature_config1_value.id
                ),
                "branches-0-feature-value-0-value": json.dumps(
                    {"control-feature1-key": "control-feature-1-value"}
                ),
                "branches-0-feature-value-1-id": (
                    reference_branch_feature_config2_value.id
                ),
                "branches-0-feature-value-1-value": json.dumps(
                    {"control-feature-2-key": "control-feature-2-value"}
                ),
                "branches-1-id": treatment_branch.id,
                "branches-1-name": "Treatment",
                "branches-1-description": "Treatment Description",
                "branches-1-ratio": 3,
                "branches-1-feature-value-TOTAL_FORMS": "2",
                "branches-1-feature-value-INITIAL_FORMS": "2",
                "branches-1-feature-value-MIN_NUM_FORMS": "0",
                "branches-1-feature-value-MAX_NUM_FORMS": "1000",
                "branches-1-feature-value-0-id": (
                    treatment_branch_feature_config1_value.id
                ),
                "branches-1-feature-value-0-value": json.dumps(
                    {"treatment-feature-1-key": "treatment-feature-1-value"}
                ),
                "branches-1-feature-value-1-id": (
                    treatment_branch_feature_config2_value.id
                ),
                "branches-1-feature-value-1-value": json.dumps(
                    {"treatment-feature-2-key": "treatment-feature-2-value"}
                ),
                "is_localized": True,
                "localizations": json.dumps({"localization-key": "localization-value"}),
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        experiment = NimbusExperiment.objects.get(id=experiment.id)

        self.assertTrue(experiment.is_rollout)
        self.assertIsNotNone(experiment.reference_branch)
        self.assertEqual(experiment.branches.count(), 1)
        self.assertEqual(len(experiment.treatment_branches), 0)

    def test_show_errors_flag_adds_query_param_to_hx_post(self):
        application = NimbusExperiment.Application.DESKTOP
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
        )
        experiment.branches.all().delete()

        self.request.GET = {"show_errors": "true"}

        form = NimbusBranchesForm(instance=experiment, request=self.request)

        for field in form.update_on_change_fields:
            self.assertIn("show_errors", form.fields[field].widget.attrs["hx-post"])

    def test_branches_form_saves_firefox_labs_fields(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config],
            equal_branch_ratio=False,
            is_localized=False,
            is_rollout=False,
            localizations=None,
            prevent_pref_conflicts=False,
            warn_feature_schema=False,
        )
        experiment.branches.all().delete()
        experiment.changes.all().delete()

        reference_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        experiment.reference_branch = reference_branch
        experiment.save()

        labs_title = "labs-title-id"
        labs_description = "labs-description-id"
        labs_description_links = '{"link1": "https://example.com"}'
        labs_group = NimbusExperiment.FirefoxLabs.Groups.CUSTOMIZE_BROWSING
        requires_restart = True

        form = NimbusBranchesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config.id],
                "equal_branch_ratio": False,
                "is_rollout": False,
                "prevent_pref_conflicts": True,
                "warn_feature_schema": True,
                "branches-TOTAL_FORMS": "1",
                "branches-INITIAL_FORMS": "1",
                "branches-MIN_NUM_FORMS": "0",
                "branches-MAX_NUM_FORMS": "1000",
                "branches-0-id": reference_branch.id,
                "branches-0-name": "Control",
                "branches-0-description": "Control Description",
                "branches-0-ratio": 2,
                "branches-0-feature-value-TOTAL_FORMS": "1",
                "branches-0-feature-value-INITIAL_FORMS": "1",
                "branches-0-feature-value-MIN_NUM_FORMS": "0",
                "branches-0-feature-value-MAX_NUM_FORMS": "1000",
                "branches-0-feature-value-0-id": (
                    reference_branch.feature_values.first().id
                ),
                "branches-0-feature-value-0-value": "{}",
                "branches-0-screenshots-TOTAL_FORMS": "0",
                "branches-0-screenshots-INITIAL_FORMS": "0",
                "branches-0-screenshots-MIN_NUM_FORMS": "0",
                "branches-0-screenshots-MAX_NUM_FORMS": "1000",
                "is_firefox_labs_opt_in": True,
                "firefox_labs_title": labs_title,
                "firefox_labs_description": labs_description,
                "firefox_labs_description_links": labs_description_links,
                "firefox_labs_group": labs_group,
                "requires_restart": requires_restart,
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()
        self.assertTrue(experiment.is_firefox_labs_opt_in)
        self.assertEqual(experiment.firefox_labs_title, labs_title)
        self.assertEqual(experiment.firefox_labs_description, labs_description)
        self.assertEqual(
            experiment.firefox_labs_description_links, labs_description_links
        )
        self.assertEqual(experiment.firefox_labs_group, labs_group)
        self.assertTrue(experiment.requires_restart)

    def test_labs_opt_in_sets_is_rollout(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config],
            is_rollout=False,
            is_firefox_labs_opt_in=False,
        )
        experiment.branches.all().delete()
        experiment.changes.all().delete()
        reference_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        experiment.reference_branch = reference_branch
        experiment.save()

        form = NimbusBranchesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config.id],
                "equal_branch_ratio": False,
                "is_rollout": False,
                "is_firefox_labs_opt_in": True,
                "branches-TOTAL_FORMS": "1",
                "branches-INITIAL_FORMS": "1",
                "branches-MIN_NUM_FORMS": "0",
                "branches-MAX_NUM_FORMS": "1000",
                "branches-0-id": reference_branch.id,
                "branches-0-name": "Control",
                "branches-0-description": "Control Description",
                "branches-0-ratio": 1,
                "branches-0-feature-value-TOTAL_FORMS": "1",
                "branches-0-feature-value-INITIAL_FORMS": "1",
                "branches-0-feature-value-MIN_NUM_FORMS": "0",
                "branches-0-feature-value-MAX_NUM_FORMS": "1000",
                "branches-0-feature-value-0-id": (
                    reference_branch.feature_values.first().id
                ),
                "branches-0-feature-value-0-value": "{}",
                "branches-0-screenshots-TOTAL_FORMS": "0",
                "branches-0-screenshots-INITIAL_FORMS": "0",
                "branches-0-screenshots-MIN_NUM_FORMS": "0",
                "branches-0-screenshots-MAX_NUM_FORMS": "1000",
            },
            request=self.request,
        )
        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()
        self.assertTrue(experiment.is_firefox_labs_opt_in)
        self.assertTrue(experiment.is_rollout)

    def test_unset_is_rollout_unsets_labs_opt_in(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config],
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="title",
            firefox_labs_description="description",
            firefox_labs_group=NimbusExperiment.FirefoxLabs.Groups.CUSTOMIZE_BROWSING,
        )
        experiment.branches.all().delete()
        experiment.changes.all().delete()
        reference_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        experiment.reference_branch = reference_branch
        experiment.save()

        form = NimbusBranchesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config.id],
                "equal_branch_ratio": False,
                "is_rollout": False,
                "is_firefox_labs_opt_in": True,
                "branches-TOTAL_FORMS": "1",
                "branches-INITIAL_FORMS": "1",
                "branches-MIN_NUM_FORMS": "0",
                "branches-MAX_NUM_FORMS": "1000",
                "branches-0-id": reference_branch.id,
                "branches-0-name": "Control",
                "branches-0-description": "Control Description",
                "branches-0-ratio": 1,
                "branches-0-feature-value-TOTAL_FORMS": "1",
                "branches-0-feature-value-INITIAL_FORMS": "1",
                "branches-0-feature-value-MIN_NUM_FORMS": "0",
                "branches-0-feature-value-MAX_NUM_FORMS": "1000",
                "branches-0-feature-value-0-id": (
                    reference_branch.feature_values.first().id
                ),
                "branches-0-feature-value-0-value": "{}",
                "branches-0-screenshots-TOTAL_FORMS": "0",
                "branches-0-screenshots-INITIAL_FORMS": "0",
                "branches-0-screenshots-MIN_NUM_FORMS": "0",
                "branches-0-screenshots-MAX_NUM_FORMS": "1000",
            },
            request=self.request,
        )
        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()
        self.assertFalse(experiment.is_rollout)
        self.assertFalse(experiment.is_firefox_labs_opt_in)

    def test_is_rollout_true_labs_opt_in_false(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config],
            is_rollout=False,
            is_firefox_labs_opt_in=False,
        )
        experiment.branches.all().delete()
        experiment.changes.all().delete()
        reference_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        experiment.reference_branch = reference_branch
        experiment.save()

        form = NimbusBranchesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config.id],
                "equal_branch_ratio": False,
                "is_rollout": True,
                "is_firefox_labs_opt_in": False,
                "branches-TOTAL_FORMS": "1",
                "branches-INITIAL_FORMS": "1",
                "branches-MIN_NUM_FORMS": "0",
                "branches-MAX_NUM_FORMS": "1000",
                "branches-0-id": reference_branch.id,
                "branches-0-name": "Control",
                "branches-0-description": "Control Description",
                "branches-0-ratio": 1,
                "branches-0-feature-value-TOTAL_FORMS": "1",
                "branches-0-feature-value-INITIAL_FORMS": "1",
                "branches-0-feature-value-MIN_NUM_FORMS": "0",
                "branches-0-feature-value-MAX_NUM_FORMS": "1000",
                "branches-0-feature-value-0-id": (
                    reference_branch.feature_values.first().id
                ),
                "branches-0-feature-value-0-value": "{}",
                "branches-0-screenshots-TOTAL_FORMS": "0",
                "branches-0-screenshots-INITIAL_FORMS": "0",
                "branches-0-screenshots-MIN_NUM_FORMS": "0",
                "branches-0-screenshots-MAX_NUM_FORMS": "1000",
            },
            request=self.request,
        )
        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()
        self.assertTrue(experiment.is_rollout)
        self.assertFalse(experiment.is_firefox_labs_opt_in)

    def test_can_save_with_empty_value(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config1 = NimbusFeatureConfigFactory.create(application=application)
        feature_config2 = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config1],
            equal_branch_ratio=False,
            is_localized=False,
            is_rollout=False,
            localizations=None,
            prevent_pref_conflicts=False,
            warn_feature_schema=False,
        )
        experiment.branches.all().delete()
        experiment.changes.all().delete()

        reference_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        experiment.reference_branch = reference_branch
        experiment.save()

        reference_branch_feature_config1_value = reference_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()

        form = NimbusBranchesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config1.id, feature_config2.id],
                "equal_branch_ratio": False,
                "is_rollout": False,
                "prevent_pref_conflicts": True,
                "warn_feature_schema": True,
                "branches-TOTAL_FORMS": "1",
                "branches-INITIAL_FORMS": "1",
                "branches-MIN_NUM_FORMS": "0",
                "branches-MAX_NUM_FORMS": "1000",
                "branches-0-id": reference_branch.id,
                "branches-0-name": "Control",
                "branches-0-description": "Control Description",
                "branches-0-ratio": 2,
                "branches-0-feature-value-TOTAL_FORMS": "1",
                "branches-0-feature-value-INITIAL_FORMS": "1",
                "branches-0-feature-value-MIN_NUM_FORMS": "0",
                "branches-0-feature-value-MAX_NUM_FORMS": "1000",
                "branches-0-feature-value-0-id": (
                    reference_branch_feature_config1_value.id
                ),
                "branches-0-feature-value-0-value": "",
                "branches-0-screenshots-TOTAL_FORMS": "0",
                "branches-0-screenshots-INITIAL_FORMS": "0",
                "branches-0-screenshots-MIN_NUM_FORMS": "0",
                "branches-0-screenshots-MAX_NUM_FORMS": "1000",
                "is_localized": True,
                "localizations": json.dumps({"localization-key": "localization-value"}),
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        form.save()
        experiment = NimbusExperiment.objects.get(id=experiment.id)

        self.assertEqual(
            set(experiment.feature_configs.all()), {feature_config1, feature_config2}
        )
        self.assertFalse(experiment.equal_branch_ratio)
        self.assertFalse(experiment.is_rollout)
        self.assertTrue(experiment.prevent_pref_conflicts)
        self.assertTrue(experiment.warn_feature_schema)
        self.assertTrue(experiment.is_localized)
        self.assertEqual(
            experiment.localizations,
            json.dumps({"localization-key": "localization-value"}),
        )
        self.assertEqual(experiment.reference_branch.name, "Control")
        self.assertEqual(experiment.reference_branch.slug, "control")
        self.assertEqual(experiment.reference_branch.description, "Control Description")
        self.assertEqual(experiment.reference_branch.ratio, 2)
        self.assertEqual(
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config1
            )
            .get()
            .value,
            json.dumps({}),
        )
        self.assertEqual(
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config2
            )
            .get()
            .value,
            json.dumps({}),
        )

    def test_empty_branch_name_invalid(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config1 = NimbusFeatureConfigFactory.create(application=application)
        feature_config2 = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config1],
            equal_branch_ratio=False,
            is_localized=False,
            is_rollout=False,
            localizations=None,
            prevent_pref_conflicts=False,
            warn_feature_schema=False,
        )
        experiment.branches.all().delete()
        experiment.changes.all().delete()

        reference_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        experiment.reference_branch = reference_branch
        experiment.save()

        reference_branch_feature_config1_value = reference_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()

        form = NimbusBranchesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config1.id, feature_config2.id],
                "equal_branch_ratio": False,
                "is_rollout": False,
                "prevent_pref_conflicts": True,
                "warn_feature_schema": True,
                "branches-TOTAL_FORMS": "1",
                "branches-INITIAL_FORMS": "1",
                "branches-MIN_NUM_FORMS": "0",
                "branches-MAX_NUM_FORMS": "1000",
                "branches-0-id": reference_branch.id,
                "branches-0-name": "",
                "branches-0-description": "Control Description",
                "branches-0-ratio": 2,
                "branches-0-feature-value-TOTAL_FORMS": "1",
                "branches-0-feature-value-INITIAL_FORMS": "1",
                "branches-0-feature-value-MIN_NUM_FORMS": "0",
                "branches-0-feature-value-MAX_NUM_FORMS": "1000",
                "branches-0-feature-value-0-id": (
                    reference_branch_feature_config1_value.id
                ),
                "branches-0-feature-value-0-value": "",
                "branches-0-screenshots-TOTAL_FORMS": "0",
                "branches-0-screenshots-INITIAL_FORMS": "0",
                "branches-0-screenshots-MIN_NUM_FORMS": "0",
                "branches-0-screenshots-MAX_NUM_FORMS": "1000",
                "is_localized": True,
                "localizations": json.dumps({"localization-key": "localization-value"}),
            },
            request=self.request,
        )

        self.assertFalse(form.is_valid(), form.errors)
        self.assertEqual(
            form.errors, {"branches": [{"name": [NimbusUIConstants.ERROR_NAME_INVALID]}]}
        )

    def test_duplicate_branch_name_invalid(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config1 = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config1],
            equal_branch_ratio=False,
        )
        experiment.branches.all().delete()

        reference_branch = NimbusBranchFactory.create(
            experiment=experiment, name="Control", slug="control"
        )
        treatment_branch = NimbusBranchFactory.create(experiment=experiment)
        experiment.reference_branch = reference_branch
        experiment.save()

        reference_branch_feature_config1_value = reference_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        treatment_branch_feature_config1_value = treatment_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()

        form = NimbusBranchesForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config1.id],
                "equal_branch_ratio": True,
                "branches-TOTAL_FORMS": "2",
                "branches-INITIAL_FORMS": "2",
                "branches-MIN_NUM_FORMS": "0",
                "branches-MAX_NUM_FORMS": "1000",
                "branches-0-id": reference_branch.id,
                "branches-0-name": "Control",
                "branches-0-description": "Control Description",
                "branches-0-feature-value-TOTAL_FORMS": "1",
                "branches-0-feature-value-INITIAL_FORMS": "1",
                "branches-0-feature-value-MIN_NUM_FORMS": "0",
                "branches-0-feature-value-MAX_NUM_FORMS": "1000",
                "branches-0-feature-value-0-id": (
                    reference_branch_feature_config1_value.id
                ),
                "branches-0-feature-value-0-value": json.dumps(
                    {"control-feature1-key": "control-feature-1-value"}
                ),
                "branches-1-id": treatment_branch.id,
                "branches-1-name": "Control",
                "branches-1-description": "Treatment Description",
                "branches-1-feature-value-TOTAL_FORMS": "1",
                "branches-1-feature-value-INITIAL_FORMS": "1",
                "branches-1-feature-value-MIN_NUM_FORMS": "0",
                "branches-1-feature-value-MAX_NUM_FORMS": "1000",
                "branches-1-feature-value-0-id": (
                    treatment_branch_feature_config1_value.id
                ),
                "branches-1-feature-value-0-value": json.dumps(
                    {"treatment-feature-1-key": "treatment-feature-1-value"}
                ),
                "is_localized": True,
                "localizations": json.dumps({"localization-key": "localization-value"}),
            },
            request=self.request,
        )

        self.assertFalse(form.is_valid(), form.errors)
        self.assertEqual(
            form.errors,
            {"branches": [{}, {"name": [NimbusUIConstants.ERROR_SLUG_DUPLICATE_BRANCH]}]},
        )

    def test_branches_ordered_by_id_with_reference_branch_first(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        experiment.branches.all().delete()

        branch_a = NimbusBranchFactory.create(
            experiment=experiment, name="A Branch", slug="a-branch"
        )
        branch_b = NimbusBranchFactory.create(
            experiment=experiment, name="B Branch", slug="b-branch"
        )
        branch_c = NimbusBranchFactory.create(
            experiment=experiment, name="C Branch", slug="c-branch"
        )
        experiment.reference_branch = branch_b
        experiment.save()

        form = NimbusBranchesForm(instance=experiment, request=self.request)

        expected_branch_ids = [branch.slug for branch in form.branches.get_queryset()]
        self.assertEqual(
            expected_branch_ids, [branch_b.slug, branch_a.slug, branch_c.slug]
        )

    def test_disables_first_run_when_becomes_lab(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            is_first_run=True,
        )

        form = NimbusBranchesForm(
            instance=experiment,
            request=self.request,
            data={
                "is_firefox_labs_opt_in": True,
            },
        )

        experiment = form.save()

        self.assertFalse(experiment.is_first_run)

    def test_fenix_firefox_labs_description_link(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="title",
            firefox_labs_description="description",
        )

        form = NimbusBranchesForm(
            instance=experiment,
            request=self.request,
            data={
                **get_modelform_data(NimbusBranchesForm, experiment),
                "firefox_labs_description_links": "ignored",
                "firefox_labs_description_link": "https://example.com",
            },
        )

        experiment = form.save()

        self.assertTrue(experiment.is_firefox_labs_opt_in)
        self.assertEqual(
            json.loads(experiment.firefox_labs_description_links),
            {"feedback": "https://example.com"},
        )

        form = NimbusBranchesForm(
            instance=experiment,
            request=self.request,
            data={
                **get_modelform_data(NimbusBranchesForm, experiment),
                "firefox_labs_description_links": "ignored",
                "firefox_labs_description_link": "",
            },
        )

        experiment = form.save()

        self.assertTrue(experiment.is_firefox_labs_opt_in)
        self.assertEqual(
            experiment.firefox_labs_description_links,
            "null",
        )

    def test_fenix_firefox_labs_description_link_bad_json(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="title",
            firefox_labs_description="description",
            firefox_labs_description_links="not JSON",
        )

        form = NimbusBranchesForm(
            instance=experiment,
            request=self.request,
            data={
                **get_modelform_data(NimbusBranchesForm, experiment),
                "firefox_labs_description_link": "https://example.com",
            },
        )

        self.assertIsNone(form.fields["firefox_labs_description_link"].initial)

        experiment = form.save()

        self.assertTrue(experiment.is_firefox_labs_opt_in)
        self.assertEqual(
            json.loads(experiment.firefox_labs_description_links),
            {"feedback": "https://example.com"},
        )

    def test_desktop_firefox_labs_description_link(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="title",
            firefox_labs_description="description",
            firefox_labs_description_links=json.dumps(
                {
                    "test": "https://example.com",
                }
            ),
            firefox_labs_group=NimbusExperiment.FirefoxLabs.Groups.CUSTOMIZE_BROWSING,
        )

        form = NimbusBranchesForm(
            instance=experiment,
            request=self.request,
            data={
                **get_modelform_data(NimbusBranchesForm, experiment),
                "firefox_labs_description_link": "https://example.com",
            },
        )

        experiment = form.save()

        self.assertTrue(experiment.is_firefox_labs_opt_in)
        self.assertEqual(
            json.loads(experiment.firefox_labs_description_links),
            {"test": "https://example.com"},
        )

        form = NimbusBranchesForm(
            instance=experiment,
            request=self.request,
            data={
                **get_modelform_data(NimbusBranchesForm, experiment),
                "firefox_labs_description_link": "https://example.com",
            },
        )

        experiment = form.save()

        self.assertTrue(experiment.is_firefox_labs_opt_in)
        self.assertEqual(
            json.loads(experiment.firefox_labs_description_links),
            {"test": "https://example.com"},
        )


class TestNimbusBranchCreateForm(RequestFormTestCase):
    def test_form_saves_branches(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config1 = NimbusFeatureConfigFactory.create(application=application)
        feature_config2 = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config1, feature_config2],
            equal_branch_ratio=False,
            is_localized=False,
            is_rollout=False,
            localizations=None,
            prevent_pref_conflicts=False,
            warn_feature_schema=False,
        )
        experiment.branches.all().delete()
        experiment.changes.all().delete()

        reference_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        treatment_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        experiment.reference_branch = reference_branch
        experiment.save()

        reference_branch_feature_config1_value = reference_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        reference_branch_feature_config2_value = reference_branch.feature_values.filter(
            feature_config=feature_config2
        ).get()
        treatment_branch_feature_config1_value = treatment_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        treatment_branch_feature_config2_value = treatment_branch.feature_values.filter(
            feature_config=feature_config2
        ).get()

        reference_screenshot = reference_branch.screenshots.first()
        treatment_screenshot = treatment_branch.screenshots.first()

        # Create a valid in-memory PNG image
        image_bytes = io.BytesIO()
        image = Image.new("RGB", (10, 10), color="red")
        image.save(image_bytes, format="PNG")
        image_bytes.seek(0)
        dummy_image = SimpleUploadedFile(
            "test.png", image_bytes.read(), content_type="image/png"
        )

        form = NimbusBranchCreateForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config1.id, feature_config2.id],
                "equal_branch_ratio": False,
                "is_rollout": False,
                "prevent_pref_conflicts": True,
                "warn_feature_schema": True,
                "branches-TOTAL_FORMS": "2",
                "branches-INITIAL_FORMS": "2",
                "branches-MIN_NUM_FORMS": "0",
                "branches-MAX_NUM_FORMS": "1000",
                "branches-0-id": reference_branch.id,
                "branches-0-name": "Control",
                "branches-0-description": "Control Description",
                "branches-0-ratio": 2,
                "branches-0-feature-value-TOTAL_FORMS": "2",
                "branches-0-feature-value-INITIAL_FORMS": "2",
                "branches-0-feature-value-MIN_NUM_FORMS": "0",
                "branches-0-feature-value-MAX_NUM_FORMS": "1000",
                "branches-0-feature-value-0-id": (
                    reference_branch_feature_config1_value.id
                ),
                "branches-0-feature-value-0-value": json.dumps(
                    {"control-feature1-key": "control-feature-1-value"}
                ),
                "branches-0-feature-value-1-id": (
                    reference_branch_feature_config2_value.id
                ),
                "branches-0-feature-value-1-value": json.dumps(
                    {"control-feature-2-key": "control-feature-2-value"}
                ),
                "branches-0-screenshots-TOTAL_FORMS": "1",
                "branches-0-screenshots-INITIAL_FORMS": "1",
                "branches-0-screenshots-MIN_NUM_FORMS": "0",
                "branches-0-screenshots-MAX_NUM_FORMS": "1000",
                "branches-0-screenshots-0-id": reference_screenshot.id,
                "branches-0-screenshots-0-description": "Updated control screenshot",
                "branches-0-screenshots-0-image": dummy_image,
                "branches-1-id": treatment_branch.id,
                "branches-1-name": "Treatment",
                "branches-1-description": "Treatment Description",
                "branches-1-ratio": 3,
                "branches-1-feature-value-TOTAL_FORMS": "2",
                "branches-1-feature-value-INITIAL_FORMS": "2",
                "branches-1-feature-value-MIN_NUM_FORMS": "0",
                "branches-1-feature-value-MAX_NUM_FORMS": "1000",
                "branches-1-feature-value-0-id": (
                    treatment_branch_feature_config1_value.id
                ),
                "branches-1-feature-value-0-value": json.dumps(
                    {"treatment-feature-1-key": "treatment-feature-1-value"}
                ),
                "branches-1-feature-value-1-id": (
                    treatment_branch_feature_config2_value.id
                ),
                "branches-1-feature-value-1-value": json.dumps(
                    {"treatment-feature-2-key": "treatment-feature-2-value"}
                ),
                "branches-1-screenshots-TOTAL_FORMS": "1",
                "branches-1-screenshots-INITIAL_FORMS": "1",
                "branches-1-screenshots-MIN_NUM_FORMS": "0",
                "branches-1-screenshots-MAX_NUM_FORMS": "1000",
                "branches-1-screenshots-0-id": treatment_screenshot.id,
                "branches-1-screenshots-0-description": "Updated treatment screenshot",
                "branches-1-screenshots-0-image": dummy_image,
                "is_localized": True,
                "localizations": json.dumps({"localization-key": "localization-value"}),
            },
            files={
                "branches-0-screenshots-0-image": dummy_image,
                "branches-1-screenshots-0-image": dummy_image,
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        form.save()
        experiment = NimbusExperiment.objects.get(id=experiment.id)

        self.assertEqual(
            set(experiment.feature_configs.all()), {feature_config1, feature_config2}
        )
        self.assertFalse(experiment.equal_branch_ratio)
        self.assertFalse(experiment.is_rollout)
        self.assertTrue(experiment.prevent_pref_conflicts)
        self.assertTrue(experiment.warn_feature_schema)
        self.assertTrue(experiment.is_localized)
        self.assertEqual(
            experiment.localizations,
            json.dumps({"localization-key": "localization-value"}),
        )
        self.assertEqual(experiment.reference_branch.name, "Control")
        self.assertEqual(experiment.reference_branch.slug, "control")
        self.assertEqual(experiment.reference_branch.description, "Control Description")
        self.assertEqual(experiment.reference_branch.ratio, 2)
        self.assertEqual(
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config1
            )
            .get()
            .value,
            json.dumps({"control-feature1-key": "control-feature-1-value"}),
        )
        self.assertEqual(
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config2
            )
            .get()
            .value,
            json.dumps({"control-feature-2-key": "control-feature-2-value"}),
        )

        treatment_branch = experiment.treatment_branches[0]
        self.assertEqual(treatment_branch.name, "Treatment")
        self.assertEqual(treatment_branch.slug, "treatment")
        self.assertEqual(treatment_branch.description, "Treatment Description")
        self.assertEqual(treatment_branch.ratio, 3)
        self.assertEqual(
            treatment_branch.feature_values.filter(feature_config=feature_config1)
            .get()
            .value,
            json.dumps({"treatment-feature-1-key": "treatment-feature-1-value"}),
        )
        self.assertEqual(
            treatment_branch.feature_values.filter(feature_config=feature_config2)
            .get()
            .value,
            json.dumps({"treatment-feature-2-key": "treatment-feature-2-value"}),
        )

        self.assertEqual(
            experiment.reference_branch.screenshots.get(
                id=reference_screenshot.id
            ).description,
            "Updated control screenshot",
        )
        self.assertEqual(
            experiment.treatment_branches[0]
            .screenshots.get(id=treatment_screenshot.id)
            .description,
            "Updated treatment screenshot",
        )

    def test_form_creates_reference_branch(self):
        feature_config1 = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP
        )
        feature_config2 = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature_config1, feature_config2],
        )
        experiment.branches.all().delete()
        experiment.changes.all().delete()
        experiment.reference_branch = None
        experiment.save()

        form = NimbusBranchCreateForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config1.id, feature_config2.id],
            },
            request=self.request,
        )
        self.assertTrue(form.is_valid())
        experiment = form.save()

        self.assertEqual(experiment.reference_branch.name, "Control")
        self.assertEqual(experiment.reference_branch.slug, "control")
        self.assertEqual(experiment.reference_branch.description, "")
        self.assertEqual(experiment.reference_branch.ratio, 1)
        self.assertEqual(experiment.reference_branch.feature_values.count(), 2)
        self.assertEqual(
            set(
                experiment.reference_branch.feature_values.values_list(
                    "feature_config", flat=True
                )
            ),
            {feature_config1.id, feature_config2.id},
        )

        change = experiment.changes.get()
        self.assertIn("added a branch", change.message)

    def test_form_creates_treatment_branches(self):
        feature_config1 = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP
        )
        feature_config2 = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature_config1, feature_config2],
        )
        experiment.branches.all().exclude(id=experiment.reference_branch.id).delete()

        form = NimbusBranchCreateForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config1.id, feature_config2.id],
            },
            request=self.request,
        )
        self.assertTrue(form.is_valid())
        experiment = form.save()

        treatment_branch = experiment.treatment_branches[0]
        self.assertEqual(treatment_branch.name, "Treatment A")
        self.assertEqual(treatment_branch.slug, "treatment-a")
        self.assertEqual(treatment_branch.description, "")
        self.assertEqual(treatment_branch.ratio, 1)
        self.assertEqual(treatment_branch.feature_values.count(), 2)
        self.assertEqual(
            set(treatment_branch.feature_values.values_list("feature_config", flat=True)),
            {feature_config1.id, feature_config2.id},
        )

        form = NimbusBranchCreateForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config1.id, feature_config2.id],
            },
            request=self.request,
        )
        self.assertTrue(form.is_valid())
        experiment = form.save()

        treatment_branch = experiment.treatment_branches[1]
        self.assertEqual(treatment_branch.name, "Treatment B")
        self.assertEqual(treatment_branch.slug, "treatment-b")
        self.assertEqual(treatment_branch.description, "")
        self.assertEqual(treatment_branch.ratio, 1)
        self.assertEqual(treatment_branch.feature_values.count(), 2)
        self.assertEqual(
            set(treatment_branch.feature_values.values_list("feature_config", flat=True)),
            {feature_config1.id, feature_config2.id},
        )


class TestNimbusBranchDeleteForm(RequestFormTestCase):
    def test_form_saves_branches(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config1 = NimbusFeatureConfigFactory.create(application=application)
        feature_config2 = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config1, feature_config2],
            equal_branch_ratio=False,
            is_localized=False,
            is_rollout=False,
            localizations=None,
            prevent_pref_conflicts=False,
            warn_feature_schema=False,
        )
        experiment.branches.all().delete()
        experiment.changes.all().delete()

        reference_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        treatment_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        deletable_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)

        experiment.reference_branch = reference_branch
        experiment.save()

        reference_branch_feature_config1_value = reference_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        reference_branch_feature_config2_value = reference_branch.feature_values.filter(
            feature_config=feature_config2
        ).get()
        treatment_branch_feature_config1_value = treatment_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        treatment_branch_feature_config2_value = treatment_branch.feature_values.filter(
            feature_config=feature_config2
        ).get()

        reference_screenshot = reference_branch.screenshots.first()
        treatment_screenshot = treatment_branch.screenshots.first()

        # Create a valid in-memory PNG image
        image_bytes = io.BytesIO()
        image = Image.new("RGB", (10, 10), color="red")
        image.save(image_bytes, format="PNG")
        image_bytes.seek(0)
        dummy_image = SimpleUploadedFile(
            "test.png", image_bytes.read(), content_type="image/png"
        )

        form = NimbusBranchCreateForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config1.id, feature_config2.id],
                "equal_branch_ratio": False,
                "is_rollout": False,
                "prevent_pref_conflicts": True,
                "warn_feature_schema": True,
                "branches-TOTAL_FORMS": "2",
                "branches-INITIAL_FORMS": "2",
                "branches-MIN_NUM_FORMS": "0",
                "branches-MAX_NUM_FORMS": "1000",
                "branches-0-id": reference_branch.id,
                "branches-0-name": "Control",
                "branches-0-description": "Control Description",
                "branches-0-ratio": 2,
                "branches-0-feature-value-TOTAL_FORMS": "2",
                "branches-0-feature-value-INITIAL_FORMS": "2",
                "branches-0-feature-value-MIN_NUM_FORMS": "0",
                "branches-0-feature-value-MAX_NUM_FORMS": "1000",
                "branches-0-feature-value-0-id": (
                    reference_branch_feature_config1_value.id
                ),
                "branches-0-feature-value-0-value": json.dumps(
                    {"control-feature1-key": "control-feature-1-value"}
                ),
                "branches-0-feature-value-1-id": (
                    reference_branch_feature_config2_value.id
                ),
                "branches-0-feature-value-1-value": json.dumps(
                    {"control-feature-2-key": "control-feature-2-value"}
                ),
                "branches-0-screenshots-TOTAL_FORMS": "1",
                "branches-0-screenshots-INITIAL_FORMS": "1",
                "branches-0-screenshots-MIN_NUM_FORMS": "0",
                "branches-0-screenshots-MAX_NUM_FORMS": "1000",
                "branches-0-screenshots-0-id": reference_screenshot.id,
                "branches-0-screenshots-0-description": "Updated control screenshot",
                "branches-0-screenshots-0-image": dummy_image,
                "branches-1-id": treatment_branch.id,
                "branches-1-name": "Treatment",
                "branches-1-description": "Treatment Description",
                "branches-1-ratio": 3,
                "branches-1-feature-value-TOTAL_FORMS": "2",
                "branches-1-feature-value-INITIAL_FORMS": "2",
                "branches-1-feature-value-MIN_NUM_FORMS": "0",
                "branches-1-feature-value-MAX_NUM_FORMS": "1000",
                "branches-1-feature-value-0-id": (
                    treatment_branch_feature_config1_value.id
                ),
                "branches-1-feature-value-0-value": json.dumps(
                    {"treatment-feature-1-key": "treatment-feature-1-value"}
                ),
                "branches-1-feature-value-1-id": (
                    treatment_branch_feature_config2_value.id
                ),
                "branches-1-feature-value-1-value": json.dumps(
                    {"treatment-feature-2-key": "treatment-feature-2-value"}
                ),
                "branches-1-screenshots-TOTAL_FORMS": "1",
                "branches-1-screenshots-INITIAL_FORMS": "1",
                "branches-1-screenshots-MIN_NUM_FORMS": "0",
                "branches-1-screenshots-MAX_NUM_FORMS": "1000",
                "branches-1-screenshots-0-id": treatment_screenshot.id,
                "branches-1-screenshots-0-description": "Updated treatment screenshot",
                "branches-1-screenshots-0-image": dummy_image,
                "is_localized": True,
                "localizations": json.dumps({"localization-key": "localization-value"}),
                "branch_id": deletable_branch.id,
            },
            files={
                "branches-0-screenshots-0-image": dummy_image,
                "branches-1-screenshots-0-image": dummy_image,
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        form.save()
        experiment = NimbusExperiment.objects.get(id=experiment.id)

        self.assertEqual(
            set(experiment.feature_configs.all()), {feature_config1, feature_config2}
        )
        self.assertFalse(experiment.equal_branch_ratio)
        self.assertFalse(experiment.is_rollout)
        self.assertTrue(experiment.prevent_pref_conflicts)
        self.assertTrue(experiment.warn_feature_schema)
        self.assertTrue(experiment.is_localized)
        self.assertEqual(
            experiment.localizations,
            json.dumps({"localization-key": "localization-value"}),
        )
        self.assertEqual(experiment.reference_branch.name, "Control")
        self.assertEqual(experiment.reference_branch.slug, "control")
        self.assertEqual(experiment.reference_branch.description, "Control Description")
        self.assertEqual(experiment.reference_branch.ratio, 2)
        self.assertEqual(
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config1
            )
            .get()
            .value,
            json.dumps({"control-feature1-key": "control-feature-1-value"}),
        )
        self.assertEqual(
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config2
            )
            .get()
            .value,
            json.dumps({"control-feature-2-key": "control-feature-2-value"}),
        )

        treatment_branch = experiment.treatment_branches[0]
        self.assertEqual(treatment_branch.name, "Treatment")
        self.assertEqual(treatment_branch.slug, "treatment")
        self.assertEqual(treatment_branch.description, "Treatment Description")
        self.assertEqual(treatment_branch.ratio, 3)
        self.assertEqual(
            treatment_branch.feature_values.filter(feature_config=feature_config1)
            .get()
            .value,
            json.dumps({"treatment-feature-1-key": "treatment-feature-1-value"}),
        )
        self.assertEqual(
            treatment_branch.feature_values.filter(feature_config=feature_config2)
            .get()
            .value,
            json.dumps({"treatment-feature-2-key": "treatment-feature-2-value"}),
        )

        self.assertEqual(
            experiment.reference_branch.screenshots.get(
                id=reference_screenshot.id
            ).description,
            "Updated control screenshot",
        )
        self.assertEqual(
            experiment.treatment_branches[0]
            .screenshots.get(id=treatment_screenshot.id)
            .description,
            "Updated treatment screenshot",
        )

    def test_form_cannot_delete_reference_branch(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment.branches.all().exclude(id=experiment.reference_branch.id).delete()
        experiment.changes.all().delete()

        self.assertIsNotNone(experiment.reference_branch)

        form = NimbusBranchDeleteForm(
            instance=experiment,
            data={"branch_id": experiment.reference_branch.id},
            request=self.request,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("branch_id", form.errors)

    def test_form_deletes_treatment_branch(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment.changes.all().delete()

        branch_count = experiment.branches.count()

        treatment_branch = experiment.treatment_branches[0]

        form = NimbusBranchDeleteForm(
            instance=experiment,
            data={"branch_id": treatment_branch.id},
            request=self.request,
        )
        self.assertTrue(form.is_valid())
        form.save()

        experiment = NimbusExperiment.objects.get(id=experiment.id)

        self.assertEqual(experiment.branches.count(), branch_count - 1)
        self.assertNotIn(treatment_branch, experiment.treatment_branches)
        self.assertEqual(experiment.changes.count(), 1)
        self.assertIn("removed a branch", experiment.changes.get().message)


class TestBranchScreenshotCreateForm(RequestFormTestCase):
    def test_form_saves_branches(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config1 = NimbusFeatureConfigFactory.create(application=application)
        feature_config2 = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config1, feature_config2],
            equal_branch_ratio=False,
            is_localized=False,
            is_rollout=False,
            localizations=None,
            prevent_pref_conflicts=False,
            warn_feature_schema=False,
        )
        experiment.branches.all().delete()
        experiment.changes.all().delete()

        reference_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        treatment_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        experiment.reference_branch = reference_branch
        experiment.save()

        reference_branch_feature_config1_value = reference_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        reference_branch_feature_config2_value = reference_branch.feature_values.filter(
            feature_config=feature_config2
        ).get()
        treatment_branch_feature_config1_value = treatment_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        treatment_branch_feature_config2_value = treatment_branch.feature_values.filter(
            feature_config=feature_config2
        ).get()

        reference_screenshot = reference_branch.screenshots.first()
        treatment_screenshot = treatment_branch.screenshots.first()

        # Create a valid in-memory PNG image
        image_bytes = io.BytesIO()
        image = Image.new("RGB", (10, 10), color="red")
        image.save(image_bytes, format="PNG")
        image_bytes.seek(0)
        dummy_image = SimpleUploadedFile(
            "test.png", image_bytes.read(), content_type="image/png"
        )

        form = BranchScreenshotCreateForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config1.id, feature_config2.id],
                "equal_branch_ratio": False,
                "is_rollout": False,
                "prevent_pref_conflicts": True,
                "warn_feature_schema": True,
                "branches-TOTAL_FORMS": "2",
                "branches-INITIAL_FORMS": "2",
                "branches-MIN_NUM_FORMS": "0",
                "branches-MAX_NUM_FORMS": "1000",
                "branches-0-id": reference_branch.id,
                "branches-0-name": "Control",
                "branches-0-description": "Control Description",
                "branches-0-ratio": 2,
                "branches-0-feature-value-TOTAL_FORMS": "2",
                "branches-0-feature-value-INITIAL_FORMS": "2",
                "branches-0-feature-value-MIN_NUM_FORMS": "0",
                "branches-0-feature-value-MAX_NUM_FORMS": "1000",
                "branches-0-feature-value-0-id": (
                    reference_branch_feature_config1_value.id
                ),
                "branches-0-feature-value-0-value": json.dumps(
                    {"control-feature1-key": "control-feature-1-value"}
                ),
                "branches-0-feature-value-1-id": (
                    reference_branch_feature_config2_value.id
                ),
                "branches-0-feature-value-1-value": json.dumps(
                    {"control-feature-2-key": "control-feature-2-value"}
                ),
                "branches-0-screenshots-TOTAL_FORMS": "1",
                "branches-0-screenshots-INITIAL_FORMS": "1",
                "branches-0-screenshots-MIN_NUM_FORMS": "0",
                "branches-0-screenshots-MAX_NUM_FORMS": "1000",
                "branches-0-screenshots-0-id": reference_screenshot.id,
                "branches-0-screenshots-0-description": "Updated control screenshot",
                "branches-0-screenshots-0-image": dummy_image,
                "branches-1-id": treatment_branch.id,
                "branches-1-name": "Treatment",
                "branches-1-description": "Treatment Description",
                "branches-1-ratio": 3,
                "branches-1-feature-value-TOTAL_FORMS": "2",
                "branches-1-feature-value-INITIAL_FORMS": "2",
                "branches-1-feature-value-MIN_NUM_FORMS": "0",
                "branches-1-feature-value-MAX_NUM_FORMS": "1000",
                "branches-1-feature-value-0-id": (
                    treatment_branch_feature_config1_value.id
                ),
                "branches-1-feature-value-0-value": json.dumps(
                    {"treatment-feature-1-key": "treatment-feature-1-value"}
                ),
                "branches-1-feature-value-1-id": (
                    treatment_branch_feature_config2_value.id
                ),
                "branches-1-feature-value-1-value": json.dumps(
                    {"treatment-feature-2-key": "treatment-feature-2-value"}
                ),
                "branches-1-screenshots-TOTAL_FORMS": "1",
                "branches-1-screenshots-INITIAL_FORMS": "1",
                "branches-1-screenshots-MIN_NUM_FORMS": "0",
                "branches-1-screenshots-MAX_NUM_FORMS": "1000",
                "branches-1-screenshots-0-id": treatment_screenshot.id,
                "branches-1-screenshots-0-description": "Updated treatment screenshot",
                "branches-1-screenshots-0-image": dummy_image,
                "is_localized": True,
                "localizations": json.dumps({"localization-key": "localization-value"}),
                "branch_id": reference_branch.id,
            },
            files={
                "branches-0-screenshots-0-image": dummy_image,
                "branches-1-screenshots-0-image": dummy_image,
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        form.save()
        experiment = NimbusExperiment.objects.get(id=experiment.id)

        self.assertEqual(
            set(experiment.feature_configs.all()), {feature_config1, feature_config2}
        )
        self.assertFalse(experiment.equal_branch_ratio)
        self.assertFalse(experiment.is_rollout)
        self.assertTrue(experiment.prevent_pref_conflicts)
        self.assertTrue(experiment.warn_feature_schema)
        self.assertTrue(experiment.is_localized)
        self.assertEqual(
            experiment.localizations,
            json.dumps({"localization-key": "localization-value"}),
        )
        self.assertEqual(experiment.reference_branch.name, "Control")
        self.assertEqual(experiment.reference_branch.slug, "control")
        self.assertEqual(experiment.reference_branch.description, "Control Description")
        self.assertEqual(experiment.reference_branch.ratio, 2)
        self.assertEqual(
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config1
            )
            .get()
            .value,
            json.dumps({"control-feature1-key": "control-feature-1-value"}),
        )
        self.assertEqual(
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config2
            )
            .get()
            .value,
            json.dumps({"control-feature-2-key": "control-feature-2-value"}),
        )

        treatment_branch = experiment.treatment_branches[0]
        self.assertEqual(treatment_branch.name, "Treatment")
        self.assertEqual(treatment_branch.slug, "treatment")
        self.assertEqual(treatment_branch.description, "Treatment Description")
        self.assertEqual(treatment_branch.ratio, 3)
        self.assertEqual(
            treatment_branch.feature_values.filter(feature_config=feature_config1)
            .get()
            .value,
            json.dumps({"treatment-feature-1-key": "treatment-feature-1-value"}),
        )
        self.assertEqual(
            treatment_branch.feature_values.filter(feature_config=feature_config2)
            .get()
            .value,
            json.dumps({"treatment-feature-2-key": "treatment-feature-2-value"}),
        )

        self.assertEqual(
            experiment.reference_branch.screenshots.get(
                id=reference_screenshot.id
            ).description,
            "Updated control screenshot",
        )
        self.assertEqual(
            experiment.treatment_branches[0]
            .screenshots.get(id=treatment_screenshot.id)
            .description,
            "Updated treatment screenshot",
        )

    def test_create_screenshot(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        branch = experiment.reference_branch
        branch.screenshots.all().delete()
        form = BranchScreenshotCreateForm(
            data={"branch_id": branch.id},
            instance=experiment,
            request=self.request,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertEqual(branch.screenshots.count(), 1)


class TestBranchScreenshotDeleteForm(RequestFormTestCase):
    def test_branches_form_saves_branches(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config1 = NimbusFeatureConfigFactory.create(application=application)
        feature_config2 = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config1, feature_config2],
            equal_branch_ratio=False,
            is_localized=False,
            is_rollout=False,
            localizations=None,
            prevent_pref_conflicts=False,
            warn_feature_schema=False,
        )
        experiment.branches.all().delete()
        experiment.changes.all().delete()

        reference_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        treatment_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        experiment.reference_branch = reference_branch
        experiment.save()

        reference_branch_feature_config1_value = reference_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        reference_branch_feature_config2_value = reference_branch.feature_values.filter(
            feature_config=feature_config2
        ).get()
        treatment_branch_feature_config1_value = treatment_branch.feature_values.filter(
            feature_config=feature_config1
        ).get()
        treatment_branch_feature_config2_value = treatment_branch.feature_values.filter(
            feature_config=feature_config2
        ).get()

        reference_screenshot = reference_branch.screenshots.first()
        treatment_screenshot = treatment_branch.screenshots.first()
        deleteable_screenshot = reference_branch.screenshots.create()

        # Create a valid in-memory PNG image
        image_bytes = io.BytesIO()
        image = Image.new("RGB", (10, 10), color="red")
        image.save(image_bytes, format="PNG")
        image_bytes.seek(0)
        dummy_image = SimpleUploadedFile(
            "test.png", image_bytes.read(), content_type="image/png"
        )

        form = BranchScreenshotDeleteForm(
            instance=experiment,
            data={
                "feature_configs": [feature_config1.id, feature_config2.id],
                "equal_branch_ratio": False,
                "is_rollout": False,
                "prevent_pref_conflicts": True,
                "warn_feature_schema": True,
                "branches-TOTAL_FORMS": "2",
                "branches-INITIAL_FORMS": "2",
                "branches-MIN_NUM_FORMS": "0",
                "branches-MAX_NUM_FORMS": "1000",
                "branches-0-id": reference_branch.id,
                "branches-0-name": "Control",
                "branches-0-description": "Control Description",
                "branches-0-ratio": 2,
                "branches-0-feature-value-TOTAL_FORMS": "2",
                "branches-0-feature-value-INITIAL_FORMS": "2",
                "branches-0-feature-value-MIN_NUM_FORMS": "0",
                "branches-0-feature-value-MAX_NUM_FORMS": "1000",
                "branches-0-feature-value-0-id": (
                    reference_branch_feature_config1_value.id
                ),
                "branches-0-feature-value-0-value": json.dumps(
                    {"control-feature1-key": "control-feature-1-value"}
                ),
                "branches-0-feature-value-1-id": (
                    reference_branch_feature_config2_value.id
                ),
                "branches-0-feature-value-1-value": json.dumps(
                    {"control-feature-2-key": "control-feature-2-value"}
                ),
                "branches-0-screenshots-TOTAL_FORMS": "1",
                "branches-0-screenshots-INITIAL_FORMS": "1",
                "branches-0-screenshots-MIN_NUM_FORMS": "0",
                "branches-0-screenshots-MAX_NUM_FORMS": "1000",
                "branches-0-screenshots-0-id": reference_screenshot.id,
                "branches-0-screenshots-0-description": "Updated control screenshot",
                "branches-0-screenshots-0-image": dummy_image,
                "branches-1-id": treatment_branch.id,
                "branches-1-name": "Treatment",
                "branches-1-description": "Treatment Description",
                "branches-1-ratio": 3,
                "branches-1-feature-value-TOTAL_FORMS": "2",
                "branches-1-feature-value-INITIAL_FORMS": "2",
                "branches-1-feature-value-MIN_NUM_FORMS": "0",
                "branches-1-feature-value-MAX_NUM_FORMS": "1000",
                "branches-1-feature-value-0-id": (
                    treatment_branch_feature_config1_value.id
                ),
                "branches-1-feature-value-0-value": json.dumps(
                    {"treatment-feature-1-key": "treatment-feature-1-value"}
                ),
                "branches-1-feature-value-1-id": (
                    treatment_branch_feature_config2_value.id
                ),
                "branches-1-feature-value-1-value": json.dumps(
                    {"treatment-feature-2-key": "treatment-feature-2-value"}
                ),
                "branches-1-screenshots-TOTAL_FORMS": "1",
                "branches-1-screenshots-INITIAL_FORMS": "1",
                "branches-1-screenshots-MIN_NUM_FORMS": "0",
                "branches-1-screenshots-MAX_NUM_FORMS": "1000",
                "branches-1-screenshots-0-id": treatment_screenshot.id,
                "branches-1-screenshots-0-description": "Updated treatment screenshot",
                "branches-1-screenshots-0-image": dummy_image,
                "is_localized": True,
                "localizations": json.dumps({"localization-key": "localization-value"}),
                "screenshot_id": deleteable_screenshot.id,
            },
            files={
                "branches-0-screenshots-0-image": dummy_image,
                "branches-1-screenshots-0-image": dummy_image,
            },
            request=self.request,
        )

        self.assertTrue(form.is_valid(), form.errors)

        form.save()
        experiment = NimbusExperiment.objects.get(id=experiment.id)

        self.assertEqual(
            set(experiment.feature_configs.all()), {feature_config1, feature_config2}
        )
        self.assertFalse(experiment.equal_branch_ratio)
        self.assertFalse(experiment.is_rollout)
        self.assertTrue(experiment.prevent_pref_conflicts)
        self.assertTrue(experiment.warn_feature_schema)
        self.assertTrue(experiment.is_localized)
        self.assertEqual(
            experiment.localizations,
            json.dumps({"localization-key": "localization-value"}),
        )
        self.assertEqual(experiment.reference_branch.name, "Control")
        self.assertEqual(experiment.reference_branch.slug, "control")
        self.assertEqual(experiment.reference_branch.description, "Control Description")
        self.assertEqual(experiment.reference_branch.ratio, 2)
        self.assertEqual(
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config1
            )
            .get()
            .value,
            json.dumps({"control-feature1-key": "control-feature-1-value"}),
        )
        self.assertEqual(
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config2
            )
            .get()
            .value,
            json.dumps({"control-feature-2-key": "control-feature-2-value"}),
        )

        treatment_branch = experiment.treatment_branches[0]
        self.assertEqual(treatment_branch.name, "Treatment")
        self.assertEqual(treatment_branch.slug, "treatment")
        self.assertEqual(treatment_branch.description, "Treatment Description")
        self.assertEqual(treatment_branch.ratio, 3)
        self.assertEqual(
            treatment_branch.feature_values.filter(feature_config=feature_config1)
            .get()
            .value,
            json.dumps({"treatment-feature-1-key": "treatment-feature-1-value"}),
        )
        self.assertEqual(
            treatment_branch.feature_values.filter(feature_config=feature_config2)
            .get()
            .value,
            json.dumps({"treatment-feature-2-key": "treatment-feature-2-value"}),
        )

        self.assertEqual(
            experiment.reference_branch.screenshots.get(
                id=reference_screenshot.id
            ).description,
            "Updated control screenshot",
        )
        self.assertEqual(
            experiment.treatment_branches[0]
            .screenshots.get(id=treatment_screenshot.id)
            .description,
            "Updated treatment screenshot",
        )

    def test_delete_screenshot(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        branch = experiment.reference_branch
        screenshot = branch.screenshots.create(description="To be deleted")
        form = BranchScreenshotDeleteForm(
            data={"screenshot_id": screenshot.id},
            instance=experiment,
            request=self.request,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertFalse(branch.screenshots.filter(id=screenshot.id).exists())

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


class TestBranchFeatureValueForm(RequestFormTestCase):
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


class TestFeaturesViewForm(RequestFormTestCase):
    def setUp(self):
        super().setUp()
        self.applications = [
            NimbusExperiment.Application.DESKTOP,
            NimbusExperiment.Application.IOS,
            NimbusExperiment.Application.FENIX,
        ]
        self.feature_configs = {}
        for app in self.applications:
            self.feature_configs[app] = NimbusFeatureConfigFactory.create(
                slug=f"feature-{app.value}",
                name=f"Feature {app.value}",
                application=app,
            )

    def test_features_view_default_fields_are_firefox_desktop(self):
        NimbusExperimentFactory.create(owner=self.user)
        form = FeaturesForm()
        application = form.fields["application"]
        feature_configs = form.fields["feature_configs"]
        self.assertEqual(application.initial, "")
        self.assertEqual(feature_configs.initial, "")

    @parameterized.expand(
        [
            (
                NimbusExperiment.Application.DESKTOP,
                [NimbusExperiment.Application.IOS, NimbusExperiment.Application.FENIX],
            ),
            (
                NimbusExperiment.Application.IOS,
                [
                    NimbusExperiment.Application.DESKTOP,
                    NimbusExperiment.Application.FENIX,
                ],
            ),
            (
                NimbusExperiment.Application.FENIX,
                [NimbusExperiment.Application.IOS, NimbusExperiment.Application.DESKTOP],
            ),
        ]
    )
    def test_features_view_feature_config_field_updates_correctly(
        self, expected_app, excluded_apps
    ):
        NimbusExperimentFactory.create(owner=self.user)
        form = FeaturesForm(data={"application": expected_app})
        feature_configs = form.fields["feature_configs"]

        self.assertIn(
            (
                self.feature_configs[expected_app].id,
                f"{self.feature_configs[expected_app].name} - {self.feature_configs[expected_app].description}",  # noqa
            ),
            feature_configs.choices,
        )
        self.assertNotIn(
            (
                self.feature_configs[excluded_apps[0]].id,
                f"{self.feature_configs[excluded_apps[0]].name} - {self.feature_configs[excluded_apps[0]].description}",  # noqa
            ),
            feature_configs.choices,
        )
        self.assertNotIn(
            (
                self.feature_configs[excluded_apps[1]].id,
                f"{self.feature_configs[excluded_apps[1]].name} - {self.feature_configs[excluded_apps[1]].description}",  # noqa
            ),
            feature_configs.choices,
        )


class TestTagForm(TestCase):
    def test_valid_form(self):
        data = {"name": "Test Tag", "color": "#ff0000"}
        form = TagForm(data)
        self.assertTrue(form.is_valid())
        tag = form.save()
        self.assertEqual(tag.name, "Test Tag")
        self.assertEqual(tag.color, "#ff0000")

    def test_invalid_form_missing_name(self):
        data = {"color": "#ff0000"}
        form = TagForm(data)
        self.assertFalse(form.is_valid())
        self.assertIn("name", form.errors)

    def test_invalid_form_missing_color(self):
        data = {"name": "Test Tag"}
        form = TagForm(data)
        self.assertFalse(form.is_valid())
        self.assertIn("color", form.errors)


class TestTagFormSet(TestCase):
    def test_formset_prevents_duplicate_names(self):
        data = {
            "form-TOTAL_FORMS": "2",
            "form-INITIAL_FORMS": "0",
            "form-MIN_NUM_FORMS": "0",
            "form-MAX_NUM_FORMS": "1000",
            "form-0-name": "Duplicate",
            "form-0-color": "#ff0000",
            "form-1-name": "duplicate",
            "form-1-color": "#00ff00",
        }
        formset = TagFormSet(data)
        self.assertFalse(formset.is_valid())
        self.assertIn(
            NimbusUIConstants.ERROR_TAG_DUPLICATE_NAME, str(formset.non_form_errors())
        )

    def test_formset_allows_unique_names(self):
        data = {
            "form-TOTAL_FORMS": "2",
            "form-INITIAL_FORMS": "0",
            "form-MIN_NUM_FORMS": "0",
            "form-MAX_NUM_FORMS": "1000",
            "form-0-name": "Tag One",
            "form-0-color": "#ff0000",
            "form-1-name": "Tag Two",
            "form-1-color": "#00ff00",
        }
        formset = TagFormSet(data)
        self.assertTrue(formset.is_valid())

    def test_create_tag_generates_unique_name(self):
        TagFactory.create(name="Tag 1")
        TagFactory.create(name="Tag 2")
        formset = TagFormSet()
        tag = formset.create_tag()
        self.assertEqual(tag.name, "Tag 3")
        self.assertTrue(tag.color.startswith("#"))
        self.assertEqual(len(tag.color), 7)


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


class FeatureSubscriptionFormTests(RequestFormTestCase):
    def test_feature_subscribers_form_updates_subscribers(self):
        feature_config = NimbusFeatureConfigFactory.create(
            name="test-feature",
        )
        user1 = UserFactory.create()
        user2 = UserFactory.create()

        form = FeatureSubscribersForm(
            instance=feature_config,
            data={"subscribers": [user1.id, user2.id]},
            request=self.request,
        )
        self.assertTrue(form.is_valid())
        feature_config = form.save()

        self.assertEqual(set(feature_config.subscribers.all()), {user1, user2})

    def test_feature_subscribers_form_removes_subscribers(self):
        user1 = UserFactory.create()
        user2 = UserFactory.create()
        feature_config = NimbusFeatureConfigFactory.create(
            name="test-feature",
        )
        feature_config.subscribers.set([user1, user2])

        form = FeatureSubscribersForm(
            instance=feature_config,
            data={"subscribers": [user1.id]},
            request=self.request,
        )
        self.assertTrue(form.is_valid())
        feature_config = form.save()

        self.assertEqual(list(feature_config.subscribers.all()), [user1])

    def test_feature_subscribers_form_initial_value(self):
        user1 = UserFactory.create()
        user2 = UserFactory.create()
        feature_config = NimbusFeatureConfigFactory.create(
            name="test-feature",
        )
        feature_config.subscribers.set([user1, user2])

        form = FeatureSubscribersForm(instance=feature_config, request=self.request)
        self.assertEqual(set(form.fields["subscribers"].initial), {user1, user2})

    def test_feature_subscribers_form_clears_all_subscribers(self):
        user1 = UserFactory.create()
        user2 = UserFactory.create()
        feature_config = NimbusFeatureConfigFactory.create(
            name="test-feature",
        )
        feature_config.subscribers.set([user1, user2])

        form = FeatureSubscribersForm(
            instance=feature_config,
            data={"subscribers": []},
            request=self.request,
        )
        self.assertTrue(form.is_valid())
        feature_config = form.save()

        self.assertEqual(feature_config.subscribers.count(), 0)


class EditOutcomeSummaryFormTests(RequestFormTestCase):
    def test_edit_outcome_summary_form_updates_experiment(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            takeaways_summary="",
            next_steps="",
            project_impact="",
        )
        form = EditOutcomeSummaryForm(
            instance=experiment,
            data={
                "takeaways_summary": "<p>Rich text paragraph</p>",
                "next_steps": "<p>Next steps paragraph</p>",
                "project_impact": "HIGH",
            },
            request=self.request,
        )
        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()
        self.assertEqual(experiment.takeaways_summary, "<p>Rich text paragraph</p>")
        self.assertEqual(experiment.next_steps, "<p>Next steps paragraph</p>")
        self.assertEqual(experiment.project_impact, "HIGH")
        changelog = experiment.changes.latest("changed_on")
        self.assertEqual(changelog.changed_by, self.user)
        self.assertEqual(
            changelog.message,
            "dev@example.com updated outcome summary",
        )


class ResultsEditBranchLeadingImageTests(RequestFormTestCase):
    def test_edit_leading_image(self):
        application = NimbusExperiment.Application.DESKTOP
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
        )
        experiment.branches.all().delete()
        experiment.changes.all().delete()

        reference_branch = NimbusBranchFactory.create(experiment=experiment, ratio=1)
        experiment.reference_branch = reference_branch
        experiment.save()

        reference_screenshot = reference_branch.screenshots.first()

        image_bytes = io.BytesIO()
        image = Image.new("RGB", (10, 10), color="red")
        image.save(image_bytes, format="PNG")
        image_bytes.seek(0)
        dummy_image = SimpleUploadedFile(
            "test.png", image_bytes.read(), content_type="image/png"
        )

        form = BranchLeadingScreenshotForm(
            instance=reference_screenshot,
            data={
                "description": "Updated control screenshot",
            },
            files={
                "image": dummy_image,
            },
            request=self.request,
        )

        form.save()
        experiment.refresh_from_db()

        self.assertEqual(
            experiment.reference_branch.screenshots.get(
                id=reference_screenshot.id
            ).description,
            "Updated control screenshot",
        )


@mock_nimbus_metrics
class TestAnalysisConfigForm(RequestFormTestCase):
    def setUp(self):
        super().setUp()
        NimbusMetrics.clear_cache()
        self.addCleanup(NimbusMetrics.clear_cache)
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.HIGHWIND_ANALYSIS.name, value=True
        )

    def experiment(self, **kwargs):
        return NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            **{"outcomes": [], "metrics": [], "segments": [], **kwargs},
        )

    def form(self, experiment, **data):
        return AnalysisConfigForm(data=data, instance=experiment, request=self.request)

    def test_it_saves_on_a_live_experiment_without_a_review(self):
        experiment = self.experiment()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        publish_status = experiment.publish_status

        form = self.form(
            experiment,
            outcomes=["search"],
            metrics=["uri_count"],
            segments=[],
            analysis_start_date="2026-10-08",
        )
        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()

        self.assertEqual(experiment.publish_status, publish_status)
        self.assertEqual(experiment.analysis_start_date, datetime.date(2026, 10, 8))

    def test_each_save_appears_in_the_changelog(self):
        experiment = self.experiment()
        existing = list(experiment.changes.values_list("id", flat=True))

        form = self.form(experiment, outcomes=[], metrics=["uri_count"], segments=[])
        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()

        changelog = experiment.changes.exclude(id__in=existing).get()
        self.assertEqual(changelog.changed_by, self.user)
        self.assertEqual(
            changelog.message, "dev@example.com updated the analysis configuration"
        )

    def test_an_empty_date_leaves_the_experiments_own(self):
        experiment = self.experiment(
            analysis_start_date=datetime.date(2026, 10, 8),
            analysis_end_date=datetime.date(2026, 10, 29),
        )

        form = self.form(experiment, outcomes=[], metrics=[], segments=[])
        self.assertTrue(form.is_valid(), form.errors)
        experiment = form.save()

        self.assertIsNone(experiment.analysis_start_date)
        self.assertEqual(experiment.effective_analysis_start_date, experiment.start_date)

    def test_an_analysis_cannot_end_before_it_starts(self):
        form = self.form(
            self.experiment(),
            outcomes=[],
            metrics=[],
            segments=[],
            analysis_start_date="2026-10-29",
            analysis_end_date="2026-10-08",
        )

        self.assertFalse(form.is_valid())
        self.assertIn("analysis_end_date", form.errors)
