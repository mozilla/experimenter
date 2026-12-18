import datetime
import io
import json
from unittest.mock import patch

import requests
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import escape
from parameterized import parameterized
from PIL import Image

from experimenter.base.models import SiteFlag, SiteFlagNameChoices
from experimenter.base.tests.factories import (
    CountryFactory,
    LanguageFactory,
    LocaleFactory,
)
from experimenter.experiments.api.v5.serializers import NimbusReviewSerializer
from experimenter.experiments.constants import EXTERNAL_URLS, NimbusConstants
from experimenter.experiments.models import (
    NimbusBranchFeatureValue,
    NimbusExperiment,
    NimbusExperimentBranchThroughExcluded,
    NimbusExperimentBranchThroughRequired,
    NimbusFeatureConfig,
    NimbusFeatureVersion,
    Tag,
)
from experimenter.experiments.tests.factories import (
    NimbusBranchFactory,
    NimbusDocumentationLinkFactory,
    NimbusExperimentFactory,
    NimbusFeatureConfigFactory,
    NimbusVersionedSchemaFactory,
    TagFactory,
)
from experimenter.highwind.client import SCHEMA_VERSION
from experimenter.highwind.tests.factories import build_analysis
from experimenter.jetstream.models import Metric
from experimenter.kinto.tasks import (
    nimbus_check_kinto_push_queue_by_collection,
    nimbus_synchronize_preview_experiments_in_kinto,
)
from experimenter.metrics import NimbusMetrics
from experimenter.metrics.tests import mock_nimbus_metrics
from experimenter.nimbus_ui.constants import TYPE_ICON_MAP, NimbusUIConstants
from experimenter.nimbus_ui.filtersets import (
    FeaturesPageSortChoices,
    MyDeliveriesChoices,
    SortChoices,
    StatusChoices,
    TypeChoices,
)
from experimenter.nimbus_ui.forms import (
    EditOutcomeSummaryForm,
    QAStatusForm,
    TakeawaysForm,
)
from experimenter.openidc.tests.factories import UserFactory
from experimenter.outcomes import Outcomes
from experimenter.outcomes.tests import mock_valid_outcomes
from experimenter.segments import Segments
from experimenter.segments.tests.mock_segments import mock_get_segments
from experimenter.targeting.constants import TargetingConstants


class AuthTestCase(TestCase):
    maxDiff = None

    def setUp(self):
        super().setUp()
        self.user = UserFactory.create(email="user@example.com")
        self.client.defaults[settings.OPENIDC_EMAIL_HEADER] = self.user.email


class LiveToEndEnrollmentViewTests(AuthTestCase):
    def test_htmx_progress_card_renders_fragment(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING
        )

        response = self.client.get(
            reverse("nimbus-ui-live-to-end-enrollment", kwargs={"slug": experiment.slug}),
            {"fragment": "progress_card"},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)

        template_names = [t.name for t in response.templates if getattr(t, "name", None)]
        self.assertIn("nimbus_experiments/launch_controls_v2.html", template_names)

    def test_invalid_submission(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )

        response = self.client.post(
            reverse("nimbus-ui-live-to-end-enrollment", kwargs={"slug": experiment.slug})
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


class NimbusChangeLogsViewTest(AuthTestCase):
    def test_render_to_response(self):
        experiment = NimbusExperimentFactory.create(slug="test-experiment")
        response = self.client.get(
            reverse(
                "nimbus-ui-history",
                kwargs={"slug": experiment.slug},
            ),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["experiment"], experiment)


class NimbusExperimentsListViewTest(AuthTestCase):
    def test_render_to_response(self):
        for status in NimbusExperiment.Status:
            NimbusExperimentFactory.create(slug=status, status=status)

        NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            slug="draft-review-experiment",
        )
        NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            slug="live-review-experiment",
        )
        NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.WAITING,
            slug="live-waiting-experiment",
        )
        NimbusExperimentFactory.create(is_archived=True, slug="archived-experiment")
        NimbusExperimentFactory.create(owner=self.user, slug="my-experiment")

        response = self.client.get(reverse("nimbus-list"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {e.slug for e in response.context["experiments"]},
            {
                e.slug
                for e in NimbusExperiment.objects.all().filter(
                    status=NimbusExperiment.Status.LIVE
                )
            },
        )
        self.assertDictEqual(
            dict(response.context["status_counts"]),
            {
                StatusChoices.ARCHIVED: 1,
                StatusChoices.COMPLETE: 1,
                StatusChoices.DRAFT: 3,
                StatusChoices.LIVE: 3,
                StatusChoices.MY_EXPERIMENTS: 3,
                StatusChoices.PREVIEW: 1,
                StatusChoices.REVIEW: 3,
            },
        )

    def test_status_counts_with_filters(self):
        for application in NimbusExperiment.Application:
            for status in NimbusExperiment.Status:
                NimbusExperimentFactory.create(status=status, application=application)

            NimbusExperimentFactory.create(
                status=NimbusExperiment.Status.DRAFT,
                publish_status=NimbusExperiment.PublishStatus.REVIEW,
                application=application,
            )
            NimbusExperimentFactory.create(is_archived=True, application=application)
            NimbusExperimentFactory.create(owner=self.user, application=application)

        response = self.client.get(
            reverse("nimbus-list"),
            {"application": NimbusExperiment.Application.DESKTOP},
        )
        self.assertEqual(response.status_code, 200)
        self.assertDictEqual(
            dict(response.context["status_counts"]),
            {
                NimbusExperiment.Status.COMPLETE: 1,
                NimbusExperiment.Status.DRAFT: 3,
                NimbusExperiment.Status.LIVE: 1,
                NimbusExperiment.Status.PREVIEW: 1,
                "Review": 1,
                "Archived": 1,
                "MyExperiments": 1,
            },
        )

    @patch("experimenter.nimbus_ui.views.NimbusExperimentsListView.paginate_by", new=3)
    def test_pagination(self):
        for _i in range(6):
            NimbusExperimentFactory.create_with_lifecycle(
                NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING
            )

        response = self.client.get(reverse("nimbus-list"))
        self.assertEqual(len(response.context["experiments"]), 3)

        response = self.client.get(reverse("nimbus-list"), {"page": 2})
        self.assertEqual(len(response.context["experiments"]), 3)

    @parameterized.expand(
        (
            (
                StatusChoices.DRAFT,
                [
                    "my-experiment",
                    "subscribed-experiment",
                    NimbusExperiment.Status.DRAFT,
                    "draft-review-experiment",
                ],
            ),
            (StatusChoices.PREVIEW, [NimbusExperiment.Status.PREVIEW]),
            (
                StatusChoices.LIVE,
                [NimbusExperiment.Status.LIVE, "live-review-experiment"],
            ),
            (StatusChoices.COMPLETE, [NimbusExperiment.Status.COMPLETE]),
            (StatusChoices.REVIEW, ["draft-review-experiment", "live-review-experiment"]),
            (StatusChoices.ARCHIVED, ["archived-experiment"]),
            (StatusChoices.MY_EXPERIMENTS, ["my-experiment", "subscribed-experiment"]),
        )
    )
    def test_filter_status(self, filter_status, expected_slugs):
        for status in NimbusExperiment.Status:
            NimbusExperimentFactory.create(slug=status, status=status)

        NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            slug="draft-review-experiment",
        )
        NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            slug="live-review-experiment",
        )
        NimbusExperimentFactory.create(is_archived=True, slug="archived-experiment")
        NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            owner=self.user,
            slug="my-experiment",
        )
        NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            slug="subscribed-experiment",
            subscribers=[self.user],
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {"status": filter_status},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {e.slug for e in response.context["experiments"]},
            set(expected_slugs),
        )

    @parameterized.expand(
        (
            ("name",),
            ("slug",),
            ("public_description",),
            ("hypothesis",),
            ("takeaways_summary",),
            ("qa_comment",),
        )
    )
    def test_filter_search(self, field_name):
        test_string = "findme"
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE, **{field_name: test_string}
        )
        [
            NimbusExperimentFactory.create(status=NimbusExperiment.Status.LIVE)
            for _i in range(3)
        ]

        response = self.client.get(
            reverse("nimbus-list"),
            {"status": NimbusExperiment.Status.LIVE, "search": test_string},
        )
        self.assertEqual(
            {e.slug for e in response.context["experiments"]}, {experiment.slug}
        )

    @parameterized.expand(
        (
            (
                TypeChoices.ROLLOUT,
                {"slug": "experiment", "is_rollout": True},
                [
                    {"slug": "rollout", "is_rollout": False},
                    {
                        "slug": "labs",
                        "is_rollout": True,
                        "is_firefox_labs_opt_in": True,
                        "firefox_labs_title": "title",
                        "firefox_labs_description": "description",
                        "firefox_labs_group": (
                            NimbusExperiment.FirefoxLabs.Groups.CUSTOMIZE_BROWSING
                        ),
                    },
                ],
            ),
            (
                TypeChoices.EXPERIMENT,
                {"slug": "experiment"},
                [
                    {"slug": "rollout", "is_rollout": True},
                    {
                        "slug": "labs",
                        "is_firefox_labs_opt_in": True,
                        "firefox_labs_title": "title",
                        "firefox_labs_description": "description",
                        "firefox_labs_group": (
                            NimbusExperiment.FirefoxLabs.Groups.CUSTOMIZE_BROWSING
                        ),
                    },
                ],
            ),
            (
                TypeChoices.LABS,
                {
                    "slug": "labs",
                    "is_firefox_labs_opt_in": True,
                    "firefox_labs_title": "title",
                    "firefox_labs_description": "description",
                    "firefox_labs_group": (
                        NimbusExperiment.FirefoxLabs.Groups.CUSTOMIZE_BROWSING
                    ),
                },
                [{"slug": "experiment"}, {"slug": "rollout", "is_rollout": True}],
            ),
        )
    )
    def test_filter_type(self, type_choice, experiment_kwargs, other_experiments):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            **experiment_kwargs,
        )

        for kwargs in other_experiments:
            NimbusExperimentFactory.create(status=NimbusExperiment.Status.LIVE, **kwargs)

        response = self.client.get(
            reverse("nimbus-list"),
            {"status": NimbusExperiment.Status.LIVE, "type": type_choice},
        )

        self.assertEqual(
            {e.slug for e in response.context["experiments"]}, {experiment.slug}
        )

    def test_filter_application(self):
        application = NimbusExperiment.Application.DESKTOP
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE, application=application
        )
        [
            NimbusExperimentFactory.create(
                status=NimbusExperiment.Status.LIVE, application=a
            )
            for a in {*list(NimbusExperiment.Application)} - {application}
        ]

        response = self.client.get(
            reverse("nimbus-list"),
            {"status": NimbusExperiment.Status.LIVE, "application": application},
        )

        self.assertEqual(
            {e.slug for e in response.context["experiments"]}, {experiment.slug}
        )

    def test_filter_channel(self):
        channel = NimbusExperiment.Channel.NIGHTLY
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.FENIX,
            slug=f"channel-{channel}",
            status=NimbusExperiment.Status.LIVE,
            channel=channel,
            channels=[],
        )
        [
            NimbusExperimentFactory.create(
                application=NimbusExperiment.Application.FENIX,
                slug=f"channel-{c}",
                status=NimbusExperiment.Status.LIVE,
                channel=c,
                channels=[],
            )
            for c in {*list(NimbusExperiment.Channel)} - {channel}
        ]

        response = self.client.get(
            reverse("nimbus-list"),
            {"status": NimbusExperiment.Status.LIVE, "channel": channel},
        )

        self.assertEqual(
            {e.slug for e in response.context["experiments"]}, {experiment.slug}
        )

    def test_filter_channels(self):
        experiment_nightly = NimbusExperimentFactory.create(
            slug="nightly",
            status=NimbusExperiment.Status.LIVE,
            application=NimbusExperiment.Application.FENIX,
            channel=NimbusExperiment.Channel.NIGHTLY,
            channels=[],
        )
        experiment_nightly_beta = NimbusExperimentFactory.create(
            slug="nightly-beta",
            status=NimbusExperiment.Status.LIVE,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY, NimbusExperiment.Channel.BETA],
        )
        experiment_release_beta = NimbusExperimentFactory.create(
            slug="release-beta",
            status=NimbusExperiment.Status.LIVE,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE, NimbusExperiment.Channel.BETA],
        )
        experiment_release_dev = NimbusExperimentFactory.create(
            slug="release-dev",
            status=NimbusExperiment.Status.LIVE,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[
                NimbusExperiment.Channel.RELEASE,
                NimbusExperiment.Channel.DEVELOPER,
            ],
        )
        NimbusExperimentFactory.create(
            slug="aurora-dev",
            status=NimbusExperiment.Status.LIVE,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[
                NimbusExperiment.Channel.AURORA,
                NimbusExperiment.Channel.DEVELOPER,
            ],
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "status": NimbusExperiment.Status.LIVE,
                "channel": [
                    NimbusExperiment.Channel.NIGHTLY,
                    NimbusExperiment.Channel.RELEASE,
                ],
            },
        )

        self.assertEqual(
            {e.slug for e in response.context["experiments"]},
            {
                experiment_nightly.slug,
                experiment_nightly_beta.slug,
                experiment_release_beta.slug,
                experiment_release_dev.slug,
            },
        )

    def test_filter_version(self):
        experiment_120 = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            slug="firefox-120-experiment",
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
        )
        experiment_130 = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            slug="firefox-130-experiment",
            firefox_min_version=NimbusExperiment.Version.FIREFOX_130,
        )
        NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            slug="firefox-140-experiment",
            firefox_min_version=NimbusExperiment.Version.FIREFOX_140,
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "firefox_min_version": [
                    NimbusExperiment.Version.FIREFOX_120.value,
                    NimbusExperiment.Version.FIREFOX_130.value,
                ],
            },
        )

        self.assertEqual(
            {e.slug for e in response.context["experiments"]},
            {experiment_120.slug, experiment_130.slug},
        )

    def test_filter_feature_config(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            application=application,
            feature_configs=[feature_config],
        )
        [
            NimbusExperimentFactory.create(
                status=NimbusExperiment.Status.LIVE, application=application
            )
            for _i in range(3)
        ]

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "status": NimbusExperiment.Status.LIVE,
                "feature_configs": feature_config.id,
            },
        )

        self.assertEqual(
            {e.slug for e in response.context["experiments"]}, {experiment.slug}
        )

    def test_filter_countries(self):
        country = CountryFactory.create()
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE, countries=[country]
        )
        [
            NimbusExperimentFactory.create(
                status=NimbusExperiment.Status.LIVE, countries=[]
            )
            for _i in range(3)
        ]

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "status": NimbusExperiment.Status.LIVE,
                "countries": country.id,
            },
        )

        self.assertEqual(
            {e.slug for e in response.context["experiments"]}, {experiment.slug}
        )

    def test_filter_languages(self):
        language = LanguageFactory.create()
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE, languages=[language]
        )
        [
            NimbusExperimentFactory.create(
                status=NimbusExperiment.Status.LIVE, languages=[]
            )
            for _i in range(3)
        ]

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "status": NimbusExperiment.Status.LIVE,
                "languages": language.id,
            },
        )

        self.assertEqual(
            {e.slug for e in response.context["experiments"]}, {experiment.slug}
        )

    def test_filter_locales(self):
        locale = LocaleFactory.create()
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE, locales=[locale]
        )
        [
            NimbusExperimentFactory.create(
                status=NimbusExperiment.Status.LIVE, locales=[]
            )
            for _i in range(3)
        ]

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "status": NimbusExperiment.Status.LIVE,
                "locales": locale.id,
            },
        )

        self.assertEqual(
            {e.slug for e in response.context["experiments"]}, {experiment.slug}
        )

    def test_filter_targeting_config(self):
        targeting_config = TargetingConstants.TargetingConfig.EXISTING_USER
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            targeting_config_slug=targeting_config,
        )
        [
            NimbusExperimentFactory.create(
                status=NimbusExperiment.Status.LIVE,
                targeting_config_slug=TargetingConstants.TargetingConfig.NO_TARGETING,
            )
            for _i in range(3)
        ]

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "status": NimbusExperiment.Status.LIVE,
                "targeting_config_slug": targeting_config,
            },
        )

        self.assertEqual(
            {e.slug for e in response.context["experiments"]}, {experiment.slug}
        )

    def test_filter_qa_status(self):
        qa_status = NimbusExperiment.QAStatus.GREEN
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            qa_status=qa_status,
        )
        [
            NimbusExperimentFactory.create(
                status=NimbusExperiment.Status.LIVE,
                qa_status=NimbusExperiment.QAStatus.NOT_SET,
            )
            for _i in range(3)
        ]

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "status": NimbusExperiment.Status.LIVE,
                "qa_status": qa_status,
            },
        )

        self.assertEqual(
            {e.slug for e in response.context["experiments"]}, {experiment.slug}
        )

    @parameterized.expand(
        (
            (NimbusExperiment.Takeaways.DAU_GAIN, "takeaways_metric_gain"),
            (NimbusExperiment.Takeaways.QBR_LEARNING, "takeaways_qbr_learning"),
            (
                NimbusExperiment.ConclusionRecommendation.FOLLOWUP,
                "conclusion_recommendations",
            ),
            (
                NimbusExperiment.ConclusionRecommendation.GRADUATE,
                "conclusion_recommendations",
            ),
        )
    )
    def test_filter_takeaways(self, takeaway_choice, takeaway_field):
        experiment_kwargs = (
            {takeaway_field: True}
            if takeaway_field != "conclusion_recommendations"
            else {"conclusion_recommendations": [takeaway_choice]}
        )
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE, **experiment_kwargs
        )
        [
            NimbusExperimentFactory.create(
                status=NimbusExperiment.Status.LIVE,
                **(
                    {takeaway_field: False}
                    if takeaway_field != "conclusion_recommendations"
                    else {"conclusion_recommendations": []}
                ),
            )
            for _i in range(3)
        ]

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "status": NimbusExperiment.Status.LIVE,
                "takeaways": takeaway_choice,
            },
        )

        self.assertEqual(
            {e.slug for e in response.context["experiments"]}, {experiment.slug}
        )

    def test_filter_owner(self):
        owner = UserFactory.create()
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE, owner=owner
        )
        [
            NimbusExperimentFactory.create(status=NimbusExperiment.Status.LIVE)
            for _i in range(3)
        ]

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "status": NimbusExperiment.Status.LIVE,
                "owner": owner.id,
            },
        )

        self.assertEqual(
            {e.slug for e in response.context["experiments"]}, {experiment.slug}
        )

    def test_filter_subscribers(self):
        subscriber = UserFactory.create()
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE, subscribers=[subscriber]
        )
        [
            NimbusExperimentFactory.create(
                status=NimbusExperiment.Status.LIVE, subscribers=[]
            )
            for _i in range(3)
        ]

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "status": NimbusExperiment.Status.LIVE,
                "subscribers": subscriber.id,
            },
        )

        self.assertEqual(
            {e.slug for e in response.context["experiments"]}, {experiment.slug}
        )

    def test_default_sort_by_latest_update(self):
        experiment1 = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING
        )
        experiment2 = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING
        )

        response = self.client.get(reverse("nimbus-list"))

        self.assertEqual(
            [e.slug for e in response.context["experiments"]],
            [experiment2.slug, experiment1.slug],
        )

    def test_sort_by_name(self):
        experiment1 = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            name="a",
        )
        experiment2 = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            name="b",
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "sort": SortChoices.NAME_UP,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments"]],
            [experiment1.slug, experiment2.slug],
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "sort": SortChoices.NAME_DOWN,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments"]],
            [experiment2.slug, experiment1.slug],
        )

    def test_sort_by_qa(self):
        experiment1 = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            qa_status=NimbusExperiment.QAStatus.GREEN,
        )
        experiment2 = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            qa_status=NimbusExperiment.QAStatus.RED,
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "sort": SortChoices.QA_UP,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments"]],
            [experiment1.slug, experiment2.slug],
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "sort": SortChoices.QA_DOWN,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments"]],
            [experiment2.slug, experiment1.slug],
        )

    def test_sort_by_application(self):
        experiment1 = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            application=NimbusExperiment.Application.FENIX,
        )
        experiment2 = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            application=NimbusExperiment.Application.DESKTOP,
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "sort": SortChoices.APPLICATION_UP,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments"]],
            [experiment1.slug, experiment2.slug],
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "sort": SortChoices.APPLICATION_DOWN,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments"]],
            [experiment2.slug, experiment1.slug],
        )

    def test_sort_by_channel(self):
        experiment1 = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="desktop-beta",
            status=NimbusExperiment.Status.LIVE,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.BETA],
        )
        experiment2 = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="desktop-release",
            status=NimbusExperiment.Status.LIVE,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
        )
        experiment3 = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.FENIX,
            slug="fenix-beta",
            status=NimbusExperiment.Status.LIVE,
            channel=NimbusExperiment.Channel.BETA,
            channels=[],
        )
        experiment4 = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.FENIX,
            slug="fenix-release",
            status=NimbusExperiment.Status.LIVE,
            channel=NimbusExperiment.Channel.RELEASE,
            channels=[],
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "sort": SortChoices.CHANNEL_UP,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments"]],
            [experiment1.slug, experiment3.slug, experiment2.slug, experiment4.slug],
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "sort": SortChoices.CHANNEL_DOWN,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments"]],
            [experiment2.slug, experiment4.slug, experiment1.slug, experiment3.slug],
        )

    def test_sort_by_size(self):
        experiment1 = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            population_percent="0.0",
        )
        experiment2 = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            population_percent="100.0",
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "sort": SortChoices.SIZE_UP,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments"]],
            [experiment1.slug, experiment2.slug],
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "sort": SortChoices.SIZE_DOWN,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments"]],
            [experiment2.slug, experiment1.slug],
        )

    def test_sort_by_features(self):
        feature1 = NimbusFeatureConfigFactory.create(slug="a")
        experiment1 = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            feature_configs=[feature1],
        )
        feature2 = NimbusFeatureConfigFactory.create(slug="b")
        experiment2 = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            feature_configs=[feature2],
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "sort": SortChoices.FEATURES_UP,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments"]],
            [experiment1.slug, experiment2.slug],
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "sort": SortChoices.FEATURES_DOWN,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments"]],
            [experiment2.slug, experiment1.slug],
        )

    def test_sort_by_versions(self):
        experiment_95 = NimbusExperimentFactory.create(
            slug="firefox-95",
            status=NimbusExperiment.Status.LIVE,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_95,
        )
        experiment_100 = NimbusExperimentFactory.create(
            slug="firefox-100",
            status=NimbusExperiment.Status.LIVE,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_100,
        )
        experiment_no_version = NimbusExperimentFactory.create(
            slug="no-version",
            status=NimbusExperiment.Status.LIVE,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "sort": SortChoices.VERSIONS_UP,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments"]],
            [experiment_no_version.slug, experiment_95.slug, experiment_100.slug],
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "sort": SortChoices.VERSIONS_DOWN,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments"]],
            [experiment_100.slug, experiment_95.slug, experiment_no_version.slug],
        )

    def test_sort_by_start_date(self):
        experiment1 = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            start_date=datetime.date(2024, 1, 1),
        )
        experiment2 = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            start_date=datetime.date(2024, 1, 2),
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "sort": SortChoices.START_DATE_UP,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments"]],
            [experiment1.slug, experiment2.slug],
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "sort": SortChoices.START_DATE_DOWN,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments"]],
            [experiment2.slug, experiment1.slug],
        )

    def test_sort_by_end_date(self):
        experiment1 = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            slug="experiment-1",
            start_date=datetime.date(2024, 1, 3),
            end_date=datetime.date(2024, 2, 1),
        )
        experiment2 = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            slug="experiment-2",
            start_date=datetime.date(2024, 1, 1),
            end_date=datetime.date(2024, 2, 3),
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "status": NimbusExperiment.Status.COMPLETE,
                "sort": SortChoices.END_DATE_UP,
            },
        )
        filtered_response = [
            e.slug
            for e in response.context["experiments"]
            if e.slug in ["experiment-1", "experiment-2"]
        ]

        self.assertEqual(
            filtered_response,
            ([experiment1.slug, experiment2.slug]),
        )

        response = self.client.get(
            reverse("nimbus-list"),
            {
                "status": NimbusExperiment.Status.COMPLETE,
                "sort": SortChoices.END_DATE_DOWN,
            },
        )

        filtered_response = [
            e.slug
            for e in response.context["experiments"]
            if e.slug in ["experiment-1", "experiment-2"]
        ]

        self.assertEqual(
            filtered_response,
            ([experiment2.slug, experiment1.slug]),
        )

    def test_delivery_links_use_legacy_detail_urls_when_flag_is_unset(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            slug="test-experiment",
        )
        rollout = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            slug="test-rollout",
            is_rollout=True,
        )

        response = self.client.get(reverse("nimbus-list"))

        self.assertContains(response, f'href="{experiment.get_detail_url()}"')
        self.assertContains(response, f'href="{rollout.get_detail_url()}"')
        self.assertNotContains(
            response,
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": rollout.slug}),
        )

    def test_rollout_links_use_new_detail_url_when_flag_is_enabled(self):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        rollout = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            slug="test-rollout",
            is_rollout=True,
        )

        response = self.client.get(reverse("nimbus-list"))

        self.assertContains(response, f'href="{rollout.get_detail_url()}"')
        self.assertNotContains(
            response,
            reverse("nimbus-ui-detail", kwargs={"slug": rollout.slug}),
        )

    def test_labs_links_use_legacy_detail_url_when_flag_is_enabled(self):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        labs = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            slug="test-labs",
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="test-fx-labs-title",
            firefox_labs_description="test-fx-labs-description",
            firefox_labs_group="group",
        )

        response = self.client.get(reverse("nimbus-list"))

        self.assertContains(
            response,
            f'href="{reverse("nimbus-ui-detail", kwargs={"slug": labs.slug})}"',
        )
        self.assertNotContains(
            response,
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": labs.slug}),
        )

    def test_new_delivery_menu_renders_icons_from_type_icon_map(self):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )

        response = self.client.get(reverse("nimbus-list"))

        for home_type in (
            NimbusConstants.HomeTypeChoices.EXPERIMENT,
            NimbusConstants.HomeTypeChoices.ROLLOUT,
            NimbusConstants.HomeTypeChoices.LABS,
        ):
            icon_info = TYPE_ICON_MAP[home_type]
            self.assertContains(response, icon_info["icon"])
            self.assertContains(response, icon_info["bg"])
            self.assertContains(response, icon_info["color"])


class NimbusExperimentsListTableViewTest(AuthTestCase):
    def test_render_to_response(self):
        response = self.client.get(reverse("nimbus-ui-table"))
        self.assertEqual(response.status_code, 200)

    def test_includes_request_get_parameters_in_response_header(self):
        response = self.client.get(
            reverse("nimbus-ui-table"),
            {"status": "test"},
        )
        self.assertEqual(response.headers["HX-Push"], "?status=test")

    @parameterized.expand(
        [
            ({}, NimbusConstants.HomeTypeChoices.EXPERIMENT),
            ({"is_rollout": True}, NimbusConstants.HomeTypeChoices.ROLLOUT),
            (
                {
                    "is_firefox_labs_opt_in": True,
                    "firefox_labs_title": "title",
                    "firefox_labs_description": "description",
                    "firefox_labs_group": (
                        NimbusExperiment.FirefoxLabs.Groups.CUSTOMIZE_BROWSING
                    ),
                },
                NimbusConstants.HomeTypeChoices.LABS,
            ),
        ]
    )
    def test_renders_type_icon_for_type(self, experiment_kwargs, home_type):
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING, **experiment_kwargs
        )

        response = self.client.get(reverse("nimbus-ui-table"))

        self.assertEqual(response.status_code, 200)
        icon_info = TYPE_ICON_MAP[home_type]
        self.assertContains(response, icon_info["icon"])
        self.assertContains(response, icon_info["bg"])


class NimbusExperimentDetailViewTest(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.experiment = NimbusExperimentFactory.create(
            slug="test-experiment",
            application="firefox-desktop",
            outcomes=["outcome1", "outcome2", "outcome3", "outcome4"],
            segments=["segment1", "segment2"],
            risk_brand=True,
            qa_status="NOT_SET",
            takeaways_qbr_learning=True,
            takeaways_metric_gain=True,
            takeaways_summary="This is a summary.",
            takeaways_gain_amount="0.5% gain in retention",
            conclusion_recommendations=[
                NimbusExperiment.ConclusionRecommendation.RERUN,
                NimbusExperiment.ConclusionRecommendation.GRADUATE,
            ],
        )

    def test_render_to_response(self):
        response = self.client.get(
            reverse("nimbus-ui-detail", kwargs={"slug": self.experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["experiment"], self.experiment)
        self.assertIn("RISK_QUESTIONS", response.context)

    def test_save_failed_query_arg_passed_in_context(self):
        response = self.client.get(
            reverse("nimbus-ui-detail", kwargs={"slug": self.experiment.slug}),
            {"save_failed": "true"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["save_failed"])

    def test_outcome_and_segment_links(self):
        response = self.client.get(
            reverse("nimbus-ui-detail", kwargs={"slug": self.experiment.slug}),
        )
        expected_outcome_links = [
            (
                "outcome1",
                "https://mozilla.github.io/metric-hub/outcomes/firefox_desktop/outcome1",
            ),
            (
                "outcome2",
                "https://mozilla.github.io/metric-hub/outcomes/firefox_desktop/outcome2",
            ),
            (
                "outcome3",
                "https://mozilla.github.io/metric-hub/outcomes/firefox_desktop/outcome3",
            ),
            (
                "outcome4",
                "https://mozilla.github.io/metric-hub/outcomes/firefox_desktop/outcome4",
            ),
        ]
        expected_segment_links = [
            (
                "segment1",
                "https://mozilla.github.io/metric-hub/segments/firefox_desktop/#segment1",
            ),
            (
                "segment2",
                "https://mozilla.github.io/metric-hub/segments/firefox_desktop/#segment2",
            ),
        ]

        self.assertEqual(response.context["outcome_links"], expected_outcome_links)
        self.assertEqual(response.context["segment_links"], expected_segment_links)

    @parameterized.expand(
        [
            (
                "draft_with_data",
                NimbusExperimentFactory.Lifecycles.CREATED,
                {"eligible_count": 12_345, "warnings": []},
                True,
                False,
            ),
            (
                "draft_with_warnings",
                NimbusExperimentFactory.Lifecycles.CREATED,
                {"eligible_count": 12_345, "warnings": ["activeRollouts"]},
                True,
                False,
            ),
            (
                "draft_no_data",
                NimbusExperimentFactory.Lifecycles.CREATED,
                None,
                True,
                True,
            ),
            (
                "live_with_data",
                NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
                {"eligible_count": 98_765, "warnings": []},
                True,
                False,
            ),
            (
                "live_no_data",
                NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
                None,
                False,
                False,
            ),
        ]
    )
    def test_sizing_card_display(
        self, _name, lifecycle, sizing_data, shows_card, shows_no_data_message
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle,
            sizing_data=sizing_data,
        )
        response = self.client.get(
            reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 200)
        if shows_card:
            self.assertContains(response, "Audience Size Estimate")
        else:
            self.assertNotContains(response, "Audience Size Estimate")
        if shows_no_data_message:
            self.assertContains(response, "No sizing data available yet")
        else:
            self.assertNotContains(response, "No sizing data available yet")

    def test_qa_edit_mode_get_form(self):
        response = self.client.get(
            reverse("nimbus-ui-update-qa-status", kwargs={"slug": self.experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsInstance(response.context["form"], QAStatusForm)

    def test_qa_edit_mode_post_valid_form(self):
        data = {
            "qa_status": "GREEN",
            "qa_comment": "Everything looks good.",
        }
        response = self.client.post(
            reverse("nimbus-ui-update-qa-status", kwargs={"slug": self.experiment.slug}),
            data,
        )
        self.assertEqual(response.status_code, 200)
        self.experiment.refresh_from_db()
        self.assertEqual(self.experiment.qa_status, "GREEN")
        self.assertEqual(self.experiment.qa_comment, "Everything looks good.")

    def test_qa_edit_mode_post_invalid_form(self):
        data = {
            "qa_status": "INVALID_STATUS",  # Invalid QAStatus choice
            "qa_comment": "Invalid status.",
        }
        response = self.client.post(
            reverse("nimbus-ui-update-qa-status", kwargs={"slug": self.experiment.slug}),
            data,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsInstance(response.context["form"], QAStatusForm)
        self.assertFalse(response.context["form"].is_valid())
        # Ensure changes are not saved to the database
        self.experiment.refresh_from_db()
        self.assertNotEqual(self.experiment.qa_status, "INVALID_STATUS")
        self.assertEqual(self.experiment.qa_status, "NOT_SET")

    def test_takeaways_card(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            slug="experiment",
            start_date=datetime.date(2024, 1, 1),
            end_date=datetime.date(2024, 2, 3),
            takeaways_qbr_learning=True,
            takeaways_metric_gain=True,
            takeaways_summary="This is a summary.",
            takeaways_gain_amount="0.5% gain in retention",
            conclusion_recommendations=[
                NimbusExperiment.ConclusionRecommendation.RERUN,
                NimbusExperiment.ConclusionRecommendation.GRADUATE,
            ],
        )
        response = self.client.get(
            reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, NimbusExperiment.Takeaways.QBR_LEARNING)
        self.assertContains(response, NimbusExperiment.Takeaways.DAU_GAIN)
        self.assertContains(response, experiment.takeaways_summary)
        self.assertContains(response, experiment.takeaways_gain_amount)
        self.assertContains(
            response, NimbusExperiment.ConclusionRecommendation.GRADUATE.label
        )
        self.assertContains(
            response, NimbusExperiment.ConclusionRecommendation.RERUN.label
        )

    def test_takeaways_edit_mode_get(self):
        response = self.client.get(
            reverse("nimbus-ui-update-takeaways", kwargs={"slug": self.experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsInstance(response.context["form"], TakeawaysForm)

    def test_takeaways_edit_mode_post_valid_form(self):
        data = {
            "takeaways_qbr_learning": True,
            "takeaways_metric_gain": True,
            "takeaways_summary": "Updated summary.",
            "takeaways_gain_amount": "1% gain in retention",
            "conclusion_recommendations": [
                NimbusExperiment.ConclusionRecommendation.CHANGE_COURSE,
                NimbusExperiment.ConclusionRecommendation.FOLLOWUP,
            ],
        }
        response = self.client.post(
            reverse("nimbus-ui-update-takeaways", kwargs={"slug": self.experiment.slug}),
            data,
        )
        self.assertEqual(response.status_code, 200)  # renders template
        self.experiment.refresh_from_db()
        self.assertEqual(self.experiment.takeaways_summary, "Updated summary.")
        self.assertEqual(self.experiment.takeaways_gain_amount, "1% gain in retention")
        self.assertListEqual(
            self.experiment.conclusion_recommendations,
            [
                NimbusExperiment.ConclusionRecommendation.CHANGE_COURSE,
                NimbusExperiment.ConclusionRecommendation.FOLLOWUP,
            ],
        )

    def test_takeaways_edit_mode_post_invalid_form(self):
        data = {
            "takeaways_qbr_learning": True,
            "takeaways_metric_gain": True,
            "takeaways_summary": "Updated summary.",
            "takeaways_gain_amount": "1% gain in retention",
            "conclusion_recommendations": [
                "INVALID_CHOICE",  # Invalid conclusion recommendation choice
            ],
        }
        response = self.client.post(
            reverse("nimbus-ui-update-takeaways", kwargs={"slug": self.experiment.slug}),
            data,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsInstance(response.context["form"], TakeawaysForm)
        self.assertFalse(response.context["form"].is_valid())

    def test_signoff_edit_mode_post_valid_form(self):
        data = {
            "qa_signoff": True,
            "vp_signoff": True,
            "legal_signoff": True,
        }
        response = self.client.post(
            reverse("nimbus-ui-update-signoff", kwargs={"slug": self.experiment.slug}),
            data,
        )
        self.assertEqual(response.status_code, 302)
        self.experiment.refresh_from_db()
        self.assertTrue(self.experiment.qa_signoff)
        self.assertTrue(self.experiment.vp_signoff)
        self.assertTrue(self.experiment.legal_signoff)

    def test_subscribe_to_experiment(self):
        self.assertNotIn(self.user, self.experiment.subscribers.all())

        response = self.client.post(
            reverse("nimbus-ui-subscribe", kwargs={"slug": self.experiment.slug})
        )

        self.experiment.refresh_from_db()

        self.assertIn(self.user, self.experiment.subscribers.all())
        self.assertEqual(response.status_code, 200)

    def test_unsubscribe_from_experiment(self):
        self.experiment.subscribers.add(self.user)
        self.experiment.save()

        self.assertIn(self.user, self.experiment.subscribers.all())

        response = self.client.post(
            reverse("nimbus-ui-unsubscribe", kwargs={"slug": self.experiment.slug})
        )

        self.experiment.refresh_from_db()

        self.assertNotIn(self.user, self.experiment.subscribers.all())
        self.assertEqual(response.status_code, 200)

    def test_update_collaborators(self):
        from experimenter.openidc.tests.factories import UserFactory

        user1 = UserFactory.create()
        user2 = UserFactory.create()

        self.assertNotIn(user1, self.experiment.subscribers.all())
        self.assertNotIn(user2, self.experiment.subscribers.all())

        response = self.client.post(
            reverse(
                "nimbus-ui-update-collaborators", kwargs={"slug": self.experiment.slug}
            ),
            {"collaborators": [user1.id, user2.id]},
        )

        self.experiment.refresh_from_db()

        self.assertIn(user1, self.experiment.subscribers.all())
        self.assertIn(user2, self.experiment.subscribers.all())
        self.assertEqual(response.status_code, 200)

    def test_update_collaborators_removes_users(self):
        from experimenter.openidc.tests.factories import UserFactory

        user1 = UserFactory.create()
        user2 = UserFactory.create()
        self.experiment.subscribers.set([user1, user2])

        response = self.client.post(
            reverse(
                "nimbus-ui-update-collaborators", kwargs={"slug": self.experiment.slug}
            ),
            {"collaborators": [user1.id]},
        )

        self.experiment.refresh_from_db()

        self.assertIn(user1, self.experiment.subscribers.all())
        self.assertNotIn(user2, self.experiment.subscribers.all())
        self.assertEqual(response.status_code, 200)

    def test_ready_is_false_if_review_serializer_invalid(self):
        experiment = NimbusExperimentFactory.create(
            public_description="",
            population_percent=0,
            total_enrolled_clients=0,
            proposed_enrollment=0,
            proposed_duration=0,
            hypothesis=NimbusExperiment.HYPOTHESIS_DEFAULT,
            feature_configs=[],
        )

        response = self.client.get(
            reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug})
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("validation_errors", response.context)
        self.assertEqual(
            set(response.context["invalid_pages"]), {"overview", "branches", "audience"}
        )
        self.assertFalse(
            response.context["is_ready_to_launch"],
            "`is_ready_to_launch` should be False when the review serializer is invalid",
        )

    def test_uses_secure_collection_context_for_prefflips_feature(self):
        secure_feature = NimbusFeatureConfigFactory.create(
            slug="prefFlips",
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment = NimbusExperimentFactory.create(
            slug="secure-experiment",
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[secure_feature],
        )

        response = self.client.get(
            reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug}),
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["uses_secure_collection"])

    def test_renders_review_warnings_in_a_single_validation_pass(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="multichannel-experiment",
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[
                NimbusExperiment.Channel.NIGHTLY,
                NimbusExperiment.Channel.RELEASE,
            ],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            is_rollout=False,
        )

        original_is_valid = NimbusReviewSerializer.is_valid
        validated = []

        def counting_is_valid(serializer, **kwargs):
            validated.append(serializer)
            return original_is_valid(serializer, **kwargs)

        with patch.object(NimbusReviewSerializer, "is_valid", counting_is_valid):
            response = self.client.get(
                reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug}),
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(validated), 1)
        self.assertContains(
            response,
            NimbusUIConstants.REVIEW_WARNING_LABELS["channels"],
        )


class TestNimbusExperimentsCreateView(AuthTestCase):
    def test_post_creates_experiment(self):
        response = self.client.post(
            reverse("nimbus-ui-create"),
            {
                "name": "Test Experiment",
                "hypothesis": "test",
                "application": NimbusExperiment.Application.DESKTOP,
            },
        )
        self.assertEqual(response.status_code, 200)
        experiment = NimbusExperiment.objects.get(slug="test-experiment")
        self.assertEqual(experiment.hypothesis, "test")
        self.assertEqual(experiment.application, NimbusExperiment.Application.DESKTOP)
        self.assertEqual(experiment.owner, self.user)


class TestNimbusExperimentsSidebarCloneView(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.experiment = NimbusExperimentFactory.create(
            slug="test-experiment",
            application="firefox-desktop",
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
        )

    def test_post_clones_experiment(self):
        response = self.client.post(
            reverse("nimbus-ui-clone", kwargs={"slug": self.experiment.slug}),
            {"owner": self.user, "name": "Test Experiment Copy"},
        )
        self.assertEqual(response.status_code, 200)
        experiment = NimbusExperiment.objects.get(slug="test-experiment-copy")
        self.assertEqual(experiment.application, NimbusExperiment.Application.DESKTOP)
        self.assertEqual(experiment.owner, self.user)
        self.assertEqual(
            experiment.firefox_min_version, NimbusExperiment.Version.FIREFOX_120
        )

    def test_post_passes_experiment(self):
        response = self.client.post(
            reverse("nimbus-ui-clone", kwargs={"slug": self.experiment.slug}),
            {"owner": self.user, "name": "Test Experiment"},
        )

        self.assertEqual(response.status_code, 200)

        self.assertEqual(response.context["experiment"], self.experiment)

    def test_form_invalid_renders_with_experiment_context(self):
        response = self.client.post(
            reverse("nimbus-ui-clone", kwargs={"slug": self.experiment.slug}),
            {"owner": self.user, "name": "$."},
        )

        self.assertEqual(response.status_code, 200)

        self.assertTrue(response.context["form"].errors)

        self.assertIn("experiment", response.context)
        self.assertEqual(response.context["experiment"], self.experiment)

    def test_post_name_too_long_shows_form_error(self):
        name = "a" * (NimbusExperiment.MAX_SLUG_LEN + 1)
        existing_slugs = set(NimbusExperiment.objects.values_list("slug", flat=True))

        response = self.client.post(
            reverse("nimbus-ui-clone", kwargs={"slug": self.experiment.slug}),
            {"owner": self.user, "name": name},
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


class TestNimbusExperimentPromoteToRolloutView(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.experiment = NimbusExperimentFactory.create(
            slug="test-experiment",
            application="firefox-desktop",
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
        )

    def test_post_clones_experiment(self):
        response = self.client.post(
            reverse(
                "nimbus-ui-promote-to-rollout",
                kwargs={"slug": self.experiment.slug, "branch": "control"},
            ),
            {"owner": self.user, "name": "Test Experiment Copy"},
        )
        self.assertEqual(response.status_code, 200)
        experiment = NimbusExperiment.objects.get(slug="test-experiment-copy")
        self.assertEqual(experiment.application, NimbusExperiment.Application.DESKTOP)
        self.assertEqual(experiment.owner, self.user)
        self.assertEqual(
            experiment.firefox_min_version, NimbusExperiment.Version.FIREFOX_120
        )

    def _promote_to_rollout(self):
        # The UI posts branch_slug in the body via hx-vals, and clone() only
        # flips is_rollout when that branch is supplied.
        source = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="promote-source",
        )
        return self.client.post(
            reverse("nimbus-ui-promote-to-rollout", kwargs={"slug": source.slug}),
            {
                "owner": self.user,
                "name": "Promoted Rollout",
                "branch_slug": source.reference_branch.slug,
            },
        )

    def test_post_redirects_to_the_new_rollout_ui_when_flag_is_enabled(self):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )

        response = self._promote_to_rollout()

        rollout = NimbusExperiment.objects.get(slug="promoted-rollout")
        self.assertTrue(rollout.is_rollout)
        self.assertEqual(
            response.headers["HX-Redirect"],
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": rollout.slug}),
        )

    def test_post_redirects_to_the_legacy_ui_when_flag_is_disabled(self):
        response = self._promote_to_rollout()

        rollout = NimbusExperiment.objects.get(slug="promoted-rollout")
        self.assertTrue(rollout.is_rollout)
        self.assertEqual(
            response.headers["HX-Redirect"],
            reverse("nimbus-ui-detail", kwargs={"slug": rollout.slug}),
        )

    def test_post_passes_experiment(self):
        response = self.client.post(
            reverse("nimbus-ui-clone", kwargs={"slug": self.experiment.slug}),
            {"owner": self.user, "name": "Test Experiment"},
        )

        self.assertEqual(response.status_code, 200)

        self.assertEqual(response.context["experiment"], self.experiment)

    def test_form_invalid_renders_with_experiment_context(self):
        response = self.client.post(
            reverse("nimbus-ui-clone", kwargs={"slug": self.experiment.slug}),
            {"owner": self.user, "name": "$."},
        )

        self.assertEqual(response.status_code, 200)

        self.assertTrue(response.context["form"].errors)

        self.assertIn("experiment", response.context)
        self.assertEqual(response.context["experiment"], self.experiment)


class TestToggleArchiveView(AuthTestCase):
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
            reverse("nimbus-ui-toggle-archive", kwargs={"slug": self.experiment.slug}),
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
            reverse("nimbus-ui-toggle-archive", kwargs={"slug": self.experiment.slug}),
            {"owner": self.user},
            HTTP_HX_REQUEST="true",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("HX-Refresh"), "true")

        updated_experiment = NimbusExperiment.objects.get(slug=self.experiment.slug)
        self.assertFalse(updated_experiment.is_archived)


class TestToggleReviewSlackNotificationsView(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.experiment = NimbusExperiment.objects.create(
            slug="test-experiment",
            name="Test Experiment",
            owner=self.user,
            enable_review_slack_notifications=True,
        )

    @parameterized.expand(
        [
            ("disable", True, False),
            ("enable", False, True),
        ]
    )
    def test_toggle_slack_notifications(self, _name, initial_value, new_value):
        self.experiment.enable_review_slack_notifications = initial_value
        self.experiment.save()

        response = self.client.post(
            reverse(
                "nimbus-ui-toggle-review-slack-notifications",
                kwargs={"slug": self.experiment.slug},
            ),
            {"enable_review_slack_notifications": new_value},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url,
            reverse("nimbus-ui-detail", kwargs={"slug": self.experiment.slug}),
        )

        updated_experiment = NimbusExperiment.objects.get(slug=self.experiment.slug)
        self.assertEqual(updated_experiment.enable_review_slack_notifications, new_value)


class TestUnsavedChangesWarning(AuthTestCase):
    @parameterized.expand(
        (
            ("nimbus-ui-update-overview", "overview-form"),
            ("nimbus-ui-update-branches", "branches-form"),
            ("nimbus-ui-update-metrics", "metrics-form"),
            ("nimbus-ui-update-audience", "audience-form"),
        )
    )
    def test_setup_form_opts_into_unsaved_changes_warning(self, url_name, form_id):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )

        response = self.client.get(reverse(url_name, kwargs={"slug": experiment.slug}))

        self.assertContains(response, f'id="{form_id}"')
        self.assertContains(response, "data-warn-unsaved")

    @parameterized.expand(
        (
            ("nimbus-ui-update-qa-status",),
            ("nimbus-ui-update-takeaways",),
            ("nimbus-ui-update-signoff",),
        )
    )
    def test_summary_edit_form_opts_into_unsaved_changes_warning(self, url_name):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )

        response = self.client.get(reverse(url_name, kwargs={"slug": experiment.slug}))

        self.assertContains(response, "data-warn-unsaved")

    def test_readonly_summary_is_not_watched(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )

        response = self.client.get(
            reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug})
        )

        self.assertNotContains(response, "data-warn-unsaved")


class TestOverviewUpdateView(AuthTestCase):
    url_name = "nimbus-ui-update-overview"

    def test_get_renders_for_draft_experiment(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )
        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 200)

    @parameterized.expand(
        [
            (NimbusExperimentFactory.Lifecycles.PREVIEW,),
            (NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,),
            (NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,),
        ]
    )
    def test_get_non_draft_redirects_to_summary(self, lifecycle):
        experiment = NimbusExperimentFactory.create_with_lifecycle(lifecycle)
        response = self.client.get(
            reverse(self.url_name, kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url, reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug})
        )

    @parameterized.expand(
        [
            (NimbusExperimentFactory.Lifecycles.PREVIEW,),
            (NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,),
            (NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,),
        ]
    )
    def test_post_non_draft_hx_redirects_to_summary(self, lifecycle):
        experiment = NimbusExperimentFactory.create_with_lifecycle(lifecycle)
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}), {}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers.get("HX-Redirect"),
            (
                f"{reverse('nimbus-ui-detail', kwargs={'slug': experiment.slug})}"
                "?save_failed=true"
            ),
        )

    def test_post_updates_overview(self):
        documentation_link = NimbusDocumentationLinkFactory.create()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            documentation_links=[documentation_link],
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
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
        )

        self.assertEqual(response.status_code, 200)
        experiment = NimbusExperiment.objects.get(slug=experiment.slug)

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

    def test_invalid_form_fields_with_show_errors(self):
        documentation_link = NimbusDocumentationLinkFactory.create()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            documentation_links=[documentation_link],
        )
        base_url = reverse(self.url_name, kwargs={"slug": experiment.slug})
        response = self.client.post(
            f"{base_url}?show_errors=true",
            {
                "name": "test-experiment",
                "hypothesis": "",
                "public_description": "",
                "risk_partner_related": "",
                "risk_revenue": "",
                "risk_brand": "",
                "risk_message": "",
                "documentation_links-TOTAL_FORMS": "1",
                "documentation_links-INITIAL_FORMS": "1",
                "documentation_links-0-id": documentation_link.id,
                "documentation_links-0-title": (
                    NimbusExperiment.DocumentationLink.DESIGN_DOC.value
                ),
                "documentation_links-0-link": "https://www.example.com",
            },
        )

        self.assertEqual(response.status_code, 200)

        validation_errors = response.context["validation_errors"]
        self.assertIn("This field may not be blank.", validation_errors["hypothesis"])
        self.assertIn(
            "This field may not be blank.", validation_errors["public_description"]
        )
        self.assertIn(
            "This question may not be blank.", validation_errors["risk_partner_related"]
        )
        self.assertIn(
            "This question may not be blank.", validation_errors["risk_revenue"]
        )
        self.assertIn("This question may not be blank.", validation_errors["risk_brand"])
        self.assertIn(
            "This question may not be blank.", validation_errors["risk_message"]
        )

    def test_invalid_form_fields_without_show_errors(self):
        documentation_link = NimbusDocumentationLinkFactory.create()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            documentation_links=[documentation_link],
        )
        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
                "name": "test-experiment",
                "hypothesis": "",
                "public_description": "",
                "risk_partner_related": "",
                "risk_revenue": "",
                "risk_brand": "",
                "risk_message": "",
                "documentation_links-TOTAL_FORMS": "1",
                "documentation_links-INITIAL_FORMS": "1",
                "documentation_links-0-id": documentation_link.id,
                "documentation_links-0-title": (
                    NimbusExperiment.DocumentationLink.DESIGN_DOC.value
                ),
                "documentation_links-0-link": "https://www.example.com",
            },
        )

        self.assertEqual(response.status_code, 200)

        validation_errors = response.context["validation_errors"]
        self.assertEqual(validation_errors, {})

    def test_post_updates_overview_risks(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            risk_brand=False,
            risk_message=False,
            risk_revenue=False,
            risk_partner_related=False,
        )

        response = self.client.post(
            reverse("nimbus-ui-new-update-risks", kwargs={"slug": experiment.slug}),
            {
                "name": "new name",
                "hypothesis": "new hypothesis",
                "public_description": "new description",
                "risk_brand": True,
                "risk_message": True,
                "risk_revenue": True,
                "risk_partner_related": True,
                # Management form data for the inline formset
                "documentation_links-TOTAL_FORMS": "0",
                "documentation_links-INITIAL_FORMS": "0",
            },
        )

        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertTrue(experiment.risk_brand)
        self.assertTrue(experiment.risk_message)
        self.assertTrue(experiment.risk_revenue)
        self.assertTrue(experiment.risk_partner_related)

    def test_post_updates_overview_qa(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            qa_status=NimbusExperiment.QAStatus.NOT_SET,
            qa_comment="",
        )

        response = self.client.post(
            reverse("nimbus-ui-new-update-qa", kwargs={"slug": experiment.slug}),
            {
                "qa_status": NimbusExperiment.QAStatus.SELF_GREEN,
                "qa_comment": "QA testing completed",
            },
        )

        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.qa_status, NimbusExperiment.QAStatus.SELF_GREEN)
        self.assertEqual(experiment.qa_comment, "QA testing completed")


class TestDocumentationLinkCreateView(AuthTestCase):
    url_name = "nimbus-ui-create-documentation-link"

    def test_post_creates_documentation_link(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            documentation_links=[],
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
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
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(experiment.documentation_links.all().count(), 1)


class TestDocumentationLinkDeleteView(AuthTestCase):
    url_name = "nimbus-ui-delete-documentation-link"

    def test_post_deletes_documentation_link(self):
        documentation_link = NimbusDocumentationLinkFactory.create()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            documentation_links=[documentation_link],
        )

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {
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
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(experiment.documentation_links.all().count(), 0)


class TestBranchesUpdateViews(AuthTestCase):
    def test_get_preserves_is_rollout_for_labs_when_new_delivery_menu_is_enabled(self):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="test-fx-labs-title",
            firefox_labs_description="test-fx-labs-description",
            firefox_labs_group="group",
        )

        response = self.client.get(
            reverse("nimbus-ui-update-branches", kwargs={"slug": experiment.slug})
        )

        self.assertNotContains(response, 'id="id_is_rollout"')
        self.assertContains(response, 'name="is_rollout" value="True"')
        self.assertContains(response, 'id="labs"')
        self.assertNotContains(response, 'id="id_is_firefox_labs_opt_in"')
        self.assertContains(response, 'name="is_firefox_labs_opt_in" value="True"')

    def test_get_hides_labs_card_for_non_labs_when_new_delivery_menu_is_enabled(self):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=False,
            is_firefox_labs_opt_in=False,
        )

        response = self.client.get(
            reverse("nimbus-ui-update-branches", kwargs={"slug": experiment.slug})
        )

        self.assertNotContains(response, 'id="labs"')
        self.assertNotContains(response, 'name="is_firefox_labs_opt_in"')

    def test_get_shows_labs_checkbox_when_new_delivery_menu_is_unset(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=False,
            is_firefox_labs_opt_in=False,
        )

        response = self.client.get(
            reverse("nimbus-ui-update-branches", kwargs={"slug": experiment.slug})
        )

        self.assertContains(response, 'id="labs"')
        self.assertContains(response, 'id="id_is_firefox_labs_opt_in"')
        self.assertContains(response, 'id="id_is_rollout"')

    def test_post_keeps_labs_flags_when_new_delivery_menu_is_enabled(self):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="test-fx-labs-title",
            firefox_labs_description="test-fx-labs-description",
            firefox_labs_group="group",
        )

        self.client.post(
            reverse("nimbus-ui-update-branches", kwargs={"slug": experiment.slug}),
            {
                "is_rollout": "True",
                "is_firefox_labs_opt_in": "True",
                "firefox_labs_title": "test-fx-labs-title",
                "firefox_labs_description": "test-fx-labs-description",
                "firefox_labs_group": "group",
            },
        )

        experiment.refresh_from_db()
        self.assertTrue(experiment.is_rollout)
        self.assertTrue(experiment.is_firefox_labs_opt_in)
        self.assertEqual(experiment.firefox_labs_title, "test-fx-labs-title")

    def test_get_renders_for_draft_experiment(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )
        response = self.client.get(
            reverse("nimbus-ui-update-branches", kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 200)

    def test_get_with_show_errors_handles_partial_treatment_branch_errors(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature_config],
        )
        NimbusBranchFactory.create(experiment=experiment, name="Treatment B")
        second_treatment_feature_value = experiment.branches.get(
            name="Treatment B"
        ).feature_values.get()
        second_treatment_feature_value.value = ""
        second_treatment_feature_value.save()

        response = self.client.get(
            f"{reverse('nimbus-ui-update-branches', kwargs={'slug': experiment.slug})}"
            "?show_errors=true"
        )

        self.assertEqual(response.status_code, 200)
        validation_errors = response.context["validation_errors"]
        self.assertEqual(
            validation_errors["treatment_branches"][1],
            {"feature_values": {0: {"value": ["This field may not be blank."]}}},
        )

    @parameterized.expand(
        [
            (NimbusExperimentFactory.Lifecycles.PREVIEW,),
            (NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,),
            (NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,),
        ]
    )
    def test_get_non_draft_redirects_to_summary(self, lifecycle):
        experiment = NimbusExperimentFactory.create_with_lifecycle(lifecycle)
        response = self.client.get(
            reverse("nimbus-ui-update-branches", kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url, reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug})
        )

    @parameterized.expand(
        [
            (NimbusExperimentFactory.Lifecycles.PREVIEW,),
            (NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,),
            (NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,),
        ]
    )
    def test_post_non_draft_hx_redirects_to_summary(self, lifecycle):
        experiment = NimbusExperimentFactory.create_with_lifecycle(lifecycle)
        response = self.client.post(
            reverse("nimbus-ui-update-branches", kwargs={"slug": experiment.slug}), {}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers.get("HX-Redirect"),
            (
                f"{reverse('nimbus-ui-detail', kwargs={'slug': experiment.slug})}"
                "?save_failed=true"
            ),
        )

    @parameterized.expand(
        [
            ("nimbus-ui-partial-update-branches",),
            ("nimbus-ui-update-branches",),
        ]
    )
    def test_post_updates_branches(self, url):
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

        data = {
            "feature_configs": [feature_config1.id, feature_config2.id],
            "equal_branch_ratio": False,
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
            "branches-0-feature-value-0-id": reference_branch_feature_config1_value.id,
            "branches-0-feature-value-0-value": json.dumps(
                {"control-feature1-key": "control-feature-1-value"}
            ),
            "branches-0-feature-value-1-id": reference_branch_feature_config2_value.id,
            "branches-0-feature-value-1-value": json.dumps(
                {"control-feature-2-key": "control-feature-2-value"}
            ),
            "branches-0-screenshots-TOTAL_FORMS": "1",
            "branches-0-screenshots-INITIAL_FORMS": "1",
            "branches-0-screenshots-MIN_NUM_FORMS": "0",
            "branches-0-screenshots-MAX_NUM_FORMS": "1000",
            "branches-0-screenshots-0-id": reference_screenshot.id,
            "branches-0-screenshots-0-description": "Updated control screenshot",
            "branches-0-screenshots-0-image": "",
            "branches-1-id": treatment_branch.id,
            "branches-1-name": "Treatment",
            "branches-1-description": "Treatment Description",
            "branches-1-ratio": 3,
            "branches-1-feature-value-TOTAL_FORMS": "2",
            "branches-1-feature-value-INITIAL_FORMS": "2",
            "branches-1-feature-value-MIN_NUM_FORMS": "0",
            "branches-1-feature-value-MAX_NUM_FORMS": "1000",
            "branches-1-feature-value-0-id": treatment_branch_feature_config1_value.id,
            "branches-1-feature-value-0-value": json.dumps(
                {"treatment-feature-1-key": "treatment-feature-1-value"}
            ),
            "branches-1-feature-value-1-id": treatment_branch_feature_config2_value.id,
            "branches-1-feature-value-1-value": json.dumps(
                {"treatment-feature-2-key": "treatment-feature-2-value"}
            ),
            "branches-1-screenshots-TOTAL_FORMS": "1",
            "branches-1-screenshots-INITIAL_FORMS": "1",
            "branches-1-screenshots-MIN_NUM_FORMS": "0",
            "branches-1-screenshots-MAX_NUM_FORMS": "1000",
            "branches-1-screenshots-0-id": treatment_screenshot.id,
            "branches-1-screenshots-0-description": "Updated treatment screenshot",
            "branches-1-screenshots-0-image": "",
            "is_localized": True,
            "localizations": json.dumps({"localization-key": "localization-value"}),
        }

        response = self.client.post(reverse(url, kwargs={"slug": experiment.slug}), data)

        self.assertEqual(response.status_code, 200)
        experiment = NimbusExperiment.objects.get(slug=experiment.slug)

        self.assertEqual(
            set(experiment.feature_configs.all()), {feature_config1, feature_config2}
        )
        self.assertFalse(experiment.equal_branch_ratio)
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
        # Assert screenshot descriptions updated
        self.assertEqual(
            experiment.reference_branch.screenshots.get(
                id=reference_screenshot.id
            ).description,
            "Updated control screenshot",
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
            treatment_branch.screenshots.get(id=treatment_screenshot.id).description,
            "Updated treatment screenshot",
        )
        changelog = experiment.changes.get()
        self.assertIn("updated branches", changelog.message)

    @override_settings(EXPERIMENTER_CI_TEST_RUN=True)
    def test_get_includes_branch_form_data(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )
        response = self.client.get(
            reverse("nimbus-ui-update-branches", kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 200)
        branch_data = response.context["branch_form_data"]
        self.assertEqual(len(branch_data), experiment.branches.count())
        for branch_json, branch_obj in zip(
            branch_data, experiment.branches.all(), strict=True
        ):
            self.assertEqual(branch_json["id"], branch_obj.pk)
            self.assertEqual(branch_json["name"], branch_obj.name)
            self.assertEqual(branch_json["slug"], branch_obj.slug)
            self.assertIn("feature_values", branch_json)
            self.assertIn("screenshots", branch_json)

    @override_settings(EXPERIMENTER_CI_TEST_RUN=False)
    def test_get_excludes_branch_form_data_when_not_ci(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )
        response = self.client.get(
            reverse("nimbus-ui-update-branches", kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("branch_form_data", response.context)


class TestBranchesUpdateOrphanFeatureValueRegression(TransactionTestCase):
    # TransactionTestCase (not TestCase) so the branches-save commit actually runs
    # inside the request: the deferred foreign key constraint is checked at that
    # commit, which is where the orphaned-feature-value bug surfaces. Under a plain
    # TestCase the outer test transaction defers the check to teardown and the POST
    # deceptively looks like a success.
    def setUp(self):
        super().setUp()
        self.user = UserFactory.create(email="user@example.com")
        self.client.defaults[settings.OPENIDC_EMAIL_HEADER] = self.user.email

    def test_rollout_delete_branch_and_add_feature_config_leaves_no_orphan(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config = NimbusFeatureConfigFactory.create(application=application)

        self.client.post(
            reverse("nimbus-ui-create"),
            {
                "name": "rollout regression",
                "hypothesis": "Test hypothesis",
                "application": application,
            },
        )
        experiment = NimbusExperiment.objects.get(slug="rollout-regression")
        reference_branch = experiment.reference_branch
        ordered_branches = [reference_branch, *experiment.treatment_branches]
        self.assertEqual(len(ordered_branches), 2)

        data = {
            "feature_configs": [feature_config.id],
            "is_rollout": "on",
            "branches-TOTAL_FORMS": str(len(ordered_branches)),
            "branches-INITIAL_FORMS": str(len(ordered_branches)),
            "branches-MIN_NUM_FORMS": "0",
            "branches-MAX_NUM_FORMS": "1000",
        }
        for idx, branch in enumerate(ordered_branches):
            prefix = f"branches-{idx}"
            data[f"{prefix}-id"] = str(branch.id)
            data[f"{prefix}-name"] = branch.name
            data[f"{prefix}-description"] = branch.description or branch.name
            data[f"{prefix}-slug"] = branch.slug
            data[f"{prefix}-ratio"] = "1"
            if idx != 0:
                data[f"{prefix}-DELETE"] = "on"
            data[f"{prefix}-feature-value-TOTAL_FORMS"] = "0"
            data[f"{prefix}-feature-value-INITIAL_FORMS"] = "0"
            data[f"{prefix}-feature-value-MIN_NUM_FORMS"] = "0"
            data[f"{prefix}-feature-value-MAX_NUM_FORMS"] = "1000"
            data[f"{prefix}-screenshots-TOTAL_FORMS"] = "0"
            data[f"{prefix}-screenshots-INITIAL_FORMS"] = "0"
            data[f"{prefix}-screenshots-MIN_NUM_FORMS"] = "0"
            data[f"{prefix}-screenshots-MAX_NUM_FORMS"] = "1000"

        self.client.raise_request_exception = False
        response = self.client.post(
            reverse("nimbus-ui-update-branches", kwargs={"slug": experiment.slug}),
            data,
        )

        self.assertEqual(response.status_code, 200)

        experiment.refresh_from_db()
        self.assertEqual(list(experiment.branches.all()), [experiment.reference_branch])
        feature_values = NimbusBranchFeatureValue.objects.filter(
            branch__experiment=experiment
        )
        self.assertEqual(
            [feature_value.branch_id for feature_value in feature_values],
            [experiment.reference_branch.id],
        )
        self.assertEqual(
            feature_values.get().feature_config,
            feature_config,
        )


class TestBranchCreateView(AuthTestCase):
    def test_post_creates_branch(self):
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

        response = self.client.post(
            reverse("nimbus-ui-create-branch", kwargs={"slug": experiment.slug}),
            {
                "feature_configs": [feature_config1.id, feature_config2.id],
            },
        )

        self.assertEqual(response.status_code, 200)
        experiment = NimbusExperiment.objects.get(slug=experiment.slug)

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


class TestBranchDeleteView(AuthTestCase):
    def test_post_deletes_branch(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment.changes.all().delete()

        branch_count = experiment.branches.count()

        response = self.client.post(
            reverse("nimbus-ui-delete-branch", kwargs={"slug": experiment.slug}),
            {"branch_id": experiment.treatment_branches[0].id},
        )
        self.assertEqual(response.status_code, 200)

        experiment = NimbusExperiment.objects.get(id=experiment.id)

        self.assertEqual(experiment.branches.count(), branch_count - 1)
        self.assertEqual(experiment.changes.count(), 1)
        self.assertIn("removed a branch", experiment.changes.get().message)


@mock_valid_outcomes
class TestMetricsUpdateView(AuthTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Outcomes.clear_cache()

    def test_get_renders_for_draft_experiment(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )
        response = self.client.get(
            reverse("nimbus-ui-update-metrics", kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 200)

    @parameterized.expand(
        [
            (NimbusExperimentFactory.Lifecycles.PREVIEW,),
            (NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,),
            (NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,),
        ]
    )
    def test_get_non_draft_redirects_to_summary(self, lifecycle):
        experiment = NimbusExperimentFactory.create_with_lifecycle(lifecycle)
        response = self.client.get(
            reverse("nimbus-ui-update-metrics", kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url, reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug})
        )

    @parameterized.expand(
        [
            (NimbusExperimentFactory.Lifecycles.PREVIEW,),
            (NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,),
            (NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,),
        ]
    )
    def test_post_non_draft_hx_redirects_to_summary(self, lifecycle):
        experiment = NimbusExperimentFactory.create_with_lifecycle(lifecycle)
        response = self.client.post(
            reverse("nimbus-ui-update-metrics", kwargs={"slug": experiment.slug}), {}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers.get("HX-Redirect"),
            (
                f"{reverse('nimbus-ui-detail', kwargs={'slug': experiment.slug})}"
                "?save_failed=true"
            ),
        )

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
            outcomes=[],
            metrics=[],
            segments=[],
        )
        segments = Segments.by_application(application, mock_get_segments())
        segment1 = segments[0]
        segment2 = segments[1]

        response = self.client.post(
            reverse("nimbus-ui-update-metrics", kwargs={"slug": experiment.slug}),
            {
                # Chosen from the catalog now, rather than the jetstream list.
                "outcomes": ["search"],
                "metrics": ["uri_count"],
                "segments": [segment1.slug, segment2.slug],
            },
        )

        self.assertEqual(response.status_code, 200)
        experiment = NimbusExperiment.objects.get(slug=experiment.slug)
        self.assertEqual(experiment.outcomes, ["search"])
        # The outcome brought its own metrics along with the one chosen directly.
        self.assertEqual(experiment.metrics, ["ad_clicks", "search_count", "uri_count"])
        self.assertEqual(experiment.segments, [segment1.slug, segment2.slug])

    def test_invalid_metrics_page_without_show_errors(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            targeting_config_slug=NimbusExperiment.TargetingConfig.NO_TARGETING,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            outcomes=["outcome"],
            segments=[],
        )

        response = self.client.get(
            f"{reverse('nimbus-ui-update-metrics', kwargs={'slug': experiment.slug})}",
        )

        self.assertEqual(response.status_code, 200)
        validation_errors = response.context["validation_errors"]
        self.assertEqual(validation_errors, {})


class TestLaunchViews(AuthTestCase):
    def setUp(self):
        super().setUp()

        self.mock_preview_task = patch.object(
            nimbus_synchronize_preview_experiments_in_kinto, "apply_async"
        ).start()
        self.mock_push_task = patch.object(
            nimbus_check_kinto_push_queue_by_collection, "apply_async"
        ).start()
        self.mock_allocate_bucket_range = patch.object(
            NimbusExperiment, "allocate_bucket_range"
        ).start()
        self.mock_slack_task = patch(
            "experimenter.slack.tasks.nimbus_send_slack_notification.delay"
        ).start()
        self.mock_emoji_task = patch(
            "experimenter.slack.tasks.add_emoji_to_message_async.delay"
        ).start()
        self.mock_remove_emoji_task = patch(
            "experimenter.slack.tasks.remove_emoji_from_message_async.delay"
        ).start()

        self.addCleanup(patch.stopall)

    def test_draft_to_preview(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
        )

        response = self.client.post(
            reverse("nimbus-ui-draft-to-preview", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.PREVIEW)
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)

        self.mock_preview_task.assert_called_once_with(countdown=5)
        self.mock_allocate_bucket_range.assert_called_once()

    def test_draft_to_review(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
        )

        response = self.client.post(
            reverse("nimbus-ui-draft-to-review", kwargs={"slug": experiment.slug}),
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
            reverse("nimbus-ui-preview-to-review", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.DRAFT)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.REVIEW)

    def test_preview_to_draft(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.PREVIEW,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
        )

        response = self.client.post(
            reverse("nimbus-ui-preview-to-draft", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.DRAFT)
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)

        self.mock_preview_task.assert_called_once_with(countdown=5)

    def test_cancel_review(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
        )

        response = self.client.post(
            reverse("nimbus-ui-review-to-draft", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.DRAFT)
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)

    def test_review_to_approve_view(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
        )

        response = self.client.post(
            reverse("nimbus-ui-review-to-approve", kwargs={"slug": experiment.slug})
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

    def test_live_to_end_enrollment_view(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_paused=False,
        )

        response = self.client.post(
            reverse("nimbus-ui-live-to-end-enrollment", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.REVIEW)
        self.assertTrue(experiment.is_paused)

    @parameterized.expand(
        [
            (False,),
            (True,),
        ]
    )
    def test_live_to_complete_view(self, is_rollout):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_paused=False,
            is_rollout=is_rollout,
        )

        response = self.client.post(
            reverse("nimbus-ui-live-to-complete", kwargs={"slug": experiment.slug}),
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
            reverse("nimbus-ui-approve-end-enrollment", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(
            experiment.publish_status, NimbusExperiment.PublishStatus.APPROVED
        )
        self.assertTrue(experiment.is_paused)

    @parameterized.expand(
        [
            (False,),
            (True,),
        ]
    )
    def test_approve_end_experiment_view(self, is_rollout):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.COMPLETE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=True,
            is_rollout=is_rollout,
        )

        response = self.client.post(
            reverse("nimbus-ui-approve-end-experiment", kwargs={"slug": experiment.slug}),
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
                "nimbus-ui-cancel-end-enrollment",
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
                "nimbus-ui-cancel-end-enrollment",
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

    @parameterized.expand(
        [
            (False,),
            (True,),
        ]
    )
    def test_reject_end_experiment_view(self, is_rollout):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.COMPLETE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=True,
            is_rollout=is_rollout,
        )

        response = self.client.post(
            reverse(
                "nimbus-ui-cancel-end-experiment",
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

    @parameterized.expand(
        [
            (False,),
            (True,),
        ]
    )
    def test_cancel_end_experiment_view(self, is_rollout):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.COMPLETE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_paused=True,
            is_rollout=is_rollout,
        )

        cancel_msg = NimbusUIConstants.CancelRequestMessages.END_EXPERIMENT.value
        response = self.client.post(
            reverse(
                "nimbus-ui-cancel-end-experiment",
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

    def test_live_to_update_rollout_view(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
            is_rollout_dirty=True,
        )

        response = self.client.post(
            reverse("nimbus-ui-live-to-update-rollout", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.REVIEW)

        changelog = experiment.changes.latest("changed_on")
        self.assertIn("requested review to update Audience", changelog.message)

    def test_live_to_update_rollout_view_does_not_transition_when_not_dirty(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
            is_rollout_dirty=False,
        )

        response = self.client.post(
            reverse("nimbus-ui-live-to-update-rollout", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)

    def test_cancel_update_rollout_view_with_rejection(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_rollout=True,
        )

        response = self.client.post(
            reverse("nimbus-ui-cancel-update-rollout", kwargs={"slug": experiment.slug}),
            data={
                "changelog_message": "Update not required.",
                "action_type": "update_rollout",
            },
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)

        changelog = experiment.changes.latest("changed_on")
        self.assertIn("Update not required.", changelog.message)

    def test_cancel_update_rollout_view_with_cancel_message(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_rollout=True,
        )

        cancel_msg = NimbusUIConstants.CancelRequestMessages.UPDATE_ROLLOUT.value
        response = self.client.post(
            reverse("nimbus-ui-cancel-update-rollout", kwargs={"slug": experiment.slug}),
            data={
                "cancel_message": cancel_msg,
                "action_type": "update_rollout",
            },
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status_next, None)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)

        changelog = experiment.changes.latest("changed_on")
        self.assertIn(cancel_msg, changelog.message)

    def test_approve_update_rollout_view(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_rollout=True,
        )

        response = self.client.post(
            reverse("nimbus-ui-approve-update-rollout", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.status_next, NimbusExperiment.Status.LIVE)
        self.assertEqual(
            experiment.publish_status, NimbusExperiment.PublishStatus.APPROVED
        )

        changelog = experiment.changes.latest("changed_on")
        self.assertIn("approved the update review request", changelog.message)
        self.mock_push_task.assert_called_once_with(
            countdown=5, args=[experiment.kinto_collection]
        )
        self.mock_preview_task.assert_called_once_with(countdown=5)
        self.mock_allocate_bucket_range.assert_called_once()


class TestAudienceUpdateView(AuthTestCase):
    def test_get_draft_renders_page(self):
        required = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        excluded = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment.required_experiments.add(required)
        experiment.excluded_experiments.add(excluded)

        response = self.client.get(
            reverse("nimbus-ui-update-audience", kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 200)

    def test_get_live_rollout_renders_page(self):
        required = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        excluded = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=True,
        )
        experiment.required_experiments.add(required)
        experiment.excluded_experiments.add(excluded)

        response = self.client.get(
            reverse("nimbus-ui-update-audience", kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 200)

    @parameterized.expand(
        [
            (NimbusExperimentFactory.Lifecycles.PREVIEW,),
            (NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,),
            (NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,),
        ]
    )
    def test_get_non_draft_redirects_to_summary(self, lifecycle):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle, is_rollout=False
        )
        response = self.client.get(
            reverse("nimbus-ui-update-audience", kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url, reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug})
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
            lifecycle, is_rollout=False
        )
        response = self.client.post(
            reverse("nimbus-ui-update-audience", kwargs={"slug": experiment.slug}), {}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers.get("HX-Redirect"),
            (
                f"{reverse('nimbus-ui-detail', kwargs={'slug': experiment.slug})}"
                "?save_failed=true"
            ),
        )

    def test_post_updates_overview(self):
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

        response = self.client.post(
            reverse("nimbus-ui-update-audience", kwargs={"slug": experiment.slug}),
            {
                "channel": NimbusExperiment.Channel.BETA,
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
                "population_percent": 10,
                "proposed_duration": 120,
                "proposed_enrollment": 42,
                "required_experiments_branches": [f"{required.slug}:None"],
                "targeting_config_slug": (NimbusExperiment.TargetingConfig.FIRST_RUN),
                "total_enrolled_clients": 100,
            },
        )

        self.assertEqual(response.status_code, 200)
        experiment = NimbusExperiment.objects.get(slug=experiment.slug)

        self.assertEqual(experiment.changes.count(), 1)
        self.assertEqual(experiment.channel, NimbusExperiment.Channel.BETA)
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

    def test_invalid_form_fields_with_show_errors(self):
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
        )
        base_url = reverse("nimbus-ui-update-audience", kwargs={"slug": experiment.slug})
        response = self.client.post(
            f"{base_url}?show_errors=true",
            {
                "firefox_max_version": NimbusExperiment.Version.FIREFOX_97,
                "firefox_min_version": NimbusExperiment.Version.FIREFOX_96,
                "is_sticky": True,
                "population_percent": 0,
                "proposed_duration": 0,
                "proposed_enrollment": 0,
                "required_experiments_branches": [f"{required.slug}:None"],
                "total_enrolled_clients": 0,
            },
        )

        self.assertEqual(response.status_code, 200)

        validation_errors = response.context["validation_errors"]
        self.assertIn(
            "Ensure this value is greater than or equal to 1.",
            validation_errors["proposed_duration"],
        )
        self.assertIn(
            "Ensure this value is greater than or equal to 0.0001.",
            validation_errors["population_percent"],
        )
        self.assertIn(
            "Ensure this value is greater than or equal to 1.",
            validation_errors["proposed_enrollment"],
        )

    def test_invalid_form_fields_without_show_errors(self):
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
        )
        response = self.client.post(
            reverse("nimbus-ui-update-audience", kwargs={"slug": experiment.slug}),
            {
                "firefox_max_version": NimbusExperiment.Version.FIREFOX_97,
                "firefox_min_version": NimbusExperiment.Version.FIREFOX_96,
                "is_sticky": True,
                "population_percent": 0,
                "proposed_duration": 0,
                "proposed_enrollment": 0,
                "required_experiments_branches": [f"{required.slug}:None"],
                "total_enrolled_clients": 0,
            },
        )

        self.assertEqual(response.status_code, 200)

        validation_errors = response.context["validation_errors"]
        self.assertEqual(validation_errors, {})

    def test_post_sets_rollout_dirty_on_population_change(self):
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

        response = self.client.post(
            reverse("nimbus-ui-update-audience", kwargs={"slug": experiment.slug}),
            {
                "channel": NimbusExperiment.Channel.BETA,
                "countries": [],
                "excluded_experiments_branches": [],
                "firefox_max_version": NimbusExperiment.Version.FIREFOX_84,
                "firefox_min_version": NimbusExperiment.Version.FIREFOX_83,
                "is_sticky": False,
                "languages": [],
                "locales": [],
                "population_percent": 10,
                "proposed_duration": 1,
                "proposed_enrollment": 1,
                "required_experiments_branches": [],
                "targeting_config_slug": NimbusExperiment.TargetingConfig.NO_TARGETING,
                "total_enrolled_clients": 0,
            },
        )

        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertTrue(experiment.is_rollout_dirty)

    def test_post_does_not_update_localizations(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            targeting_config_slug=NimbusExperiment.TargetingConfig.NO_TARGETING,
            localizations=json.dumps({"localization-key": "localization-value"}),
        )

        response = self.client.post(
            reverse("nimbus-ui-update-audience", kwargs={"slug": experiment.slug}),
            {
                "targeting_config_slug": NimbusExperiment.TargetingConfig.FIRST_RUN,
            },
        )

        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()

        # Localizations should not be updated when an instance of AudienceForm is used
        # in the view, so we check that the localizations field remains unchanged after
        # the POST request.
        self.assertEqual(
            experiment.localizations,
            json.dumps({"localization-key": "localization-value"}),
        )
        self.assertEqual(
            experiment.targeting_config_slug, NimbusExperiment.TargetingConfig.FIRST_RUN
        )

    def test_post_updates_overview_risks(self):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            targeting_config_slug=NimbusExperiment.TargetingConfig.NO_TARGETING,
            required_experiments_branches=[],
            excluded_experiments_branches=[],
            is_sticky=False,
        )

        response = self.client.post(
            reverse("nimbus-ui-new-update-audience", kwargs={"slug": experiment.slug}),
            {
                "targeting_config_slug": NimbusExperiment.TargetingConfig.FIRST_RUN,
                "is_sticky": True,
            },
        )

        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(
            experiment.targeting_config_slug, NimbusExperiment.TargetingConfig.FIRST_RUN
        )
        self.assertTrue(experiment.is_sticky)

    @parameterized.expand(
        [
            (
                "with_data_and_warnings",
                {"eligible_count": 34_567, "warnings": ["activeRollouts"]},
                True,
                True,
            ),
            (
                "with_data_no_warnings",
                {"eligible_count": 87_654, "warnings": []},
                True,
                False,
            ),
            (
                "no_data",
                None,
                False,
                False,
            ),
        ]
    )
    def test_sizing_callout_display(
        self, _name, sizing_data, shows_callout, shows_warnings
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            population_percent=10,
            sizing_data=sizing_data,
        )
        response = self.client.get(
            reverse("nimbus-ui-update-audience", kwargs={"slug": experiment.slug})
        )
        self.assertEqual(response.status_code, 200)
        if shows_callout:
            self.assertContains(response, "sizing-callout")
            self.assertContains(response, "Audience Size Estimate")
        else:
            self.assertNotContains(response, "sizing-callout")
        if shows_warnings:
            self.assertContains(response, "Estimate excludes")
        else:
            self.assertNotContains(response, "Estimate excludes")


class TestSaveAndContinueMixin(AuthTestCase):
    @parameterized.expand(
        [
            (
                "nimbus-ui-update-overview",
                "nimbus-ui-update-branches",
                {
                    "name": "new name",
                    "documentation_links-TOTAL_FORMS": "0",
                    "documentation_links-INITIAL_FORMS": "0",
                },
            ),
            ("nimbus-ui-update-branches", "nimbus-ui-update-metrics", {}),
            ("nimbus-ui-update-metrics", "nimbus-ui-update-audience", {}),
            ("nimbus-ui-update-audience", "nimbus-ui-detail", {}),
        ]
    )
    def test_get_redirects_to_next_step(self, current_url, next_url, data):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )
        response = self.client.post(
            reverse(current_url, kwargs={"slug": experiment.slug}),
            {**data, "save_action": "continue"},
            headers={"Hx-Request": "true"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["HX-Redirect"],
            reverse(next_url, kwargs={"slug": experiment.slug}),
        )


class TestNewRolloutUIRedirectMixin(AuthTestCase):
    GET_URL_NAMES = [
        "nimbus-ui-detail",
        "nimbus-ui-update-overview",
        "nimbus-ui-update-branches",
        "nimbus-ui-update-metrics",
        "nimbus-ui-update-audience",
    ]

    POST_URL_NAMES = [
        *GET_URL_NAMES,
        "nimbus-ui-update-qa-status",
        "nimbus-ui-update-signoff",
        "nimbus-ui-toggle-archive",
        "nimbus-ui-update-collaborators",
        "nimbus-ui-subscribe",
        "nimbus-ui-unsubscribe",
        "nimbus-ui-toggle-review-slack-notifications",
        "nimbus-ui-draft-to-preview",
    ]

    @parameterized.expand(GET_URL_NAMES)
    def test_get_redirects_rollout_to_new_ui_when_flag_enabled(self, url_name):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=self.user,
            is_rollout=True,
        )

        response = self.client.get(reverse(url_name, kwargs={"slug": rollout.slug}))

        self.assertRedirects(
            response,
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": rollout.slug}),
        )

    @parameterized.expand(GET_URL_NAMES)
    def test_htmx_get_redirects_rollout_to_new_ui_when_flag_enabled(self, url_name):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=self.user,
            is_rollout=True,
        )

        response = self.client.get(
            reverse(url_name, kwargs={"slug": rollout.slug}),
            headers={"Hx-Request": "true"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["HX-Redirect"],
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": rollout.slug}),
        )

    @parameterized.expand(POST_URL_NAMES)
    def test_htmx_post_redirects_rollout_to_new_ui_when_flag_enabled(self, url_name):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=self.user,
            is_rollout=True,
        )

        response = self.client.post(
            reverse(url_name, kwargs={"slug": rollout.slug}),
            {},
            headers={"Hx-Request": "true"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["HX-Redirect"],
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": rollout.slug}),
        )

    def test_non_htmx_post_redirects_rollout_to_new_ui_when_flag_enabled(self):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=self.user,
            is_rollout=True,
        )

        response = self.client.post(
            reverse("nimbus-ui-update-overview", kwargs={"slug": rollout.slug}),
            {},
        )

        self.assertRedirects(
            response,
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": rollout.slug}),
        )

    @parameterized.expand(GET_URL_NAMES)
    def test_get_does_not_redirect_rollout_when_flag_disabled(self, url_name):
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=self.user,
            is_rollout=True,
        )

        response = self.client.get(reverse(url_name, kwargs={"slug": rollout.slug}))

        self.assertEqual(response.status_code, 200)

    @parameterized.expand(GET_URL_NAMES)
    def test_get_does_not_redirect_experiment_when_flag_enabled(self, url_name):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=self.user,
            is_rollout=False,
        )

        response = self.client.get(reverse(url_name, kwargs={"slug": experiment.slug}))

        self.assertEqual(response.status_code, 200)

    @parameterized.expand(GET_URL_NAMES)
    def test_get_does_not_redirect_firefox_labs_rollout_when_flag_enabled(self, url_name):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        labs = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=self.user,
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="test-fx-labs-title",
            firefox_labs_description="test-fx-labs-description",
            firefox_labs_group="group",
        )

        response = self.client.get(reverse(url_name, kwargs={"slug": labs.slug}))

        self.assertEqual(response.status_code, 200)


@mock_valid_outcomes
class TestResultsEditBranchImagesView(AuthTestCase):
    def test_upload_updates_screenshot(self):
        experiment = NimbusExperimentFactory.create(owner=self.user)
        branch = NimbusBranchFactory.create(experiment=experiment, slug="t1")

        url = reverse(
            "nimbus-ui-branch-leading-screenshot-upload",
            kwargs={"slug": experiment.slug, "branch_slug": branch.slug},
        )

        image_bytes = io.BytesIO()
        image = Image.new("RGB", (10, 10), color="red")
        image.save(image_bytes, format="PNG")
        image_bytes.seek(0)
        dummy_image = SimpleUploadedFile(
            "test.png", image_bytes.read(), content_type="image/png"
        )

        response = self.client.post(url, {"image": dummy_image})

        self.assertEqual(response.status_code, 200)

        branch.refresh_from_db()
        shot = branch.screenshots.first()
        self.assertIsNotNone(shot)

    def test_upload_creates_screenshot(self):
        experiment = NimbusExperimentFactory.create(owner=self.user)
        experiment.branches.all().delete()

        branch = NimbusBranchFactory.create(experiment=experiment, slug="t1")
        branch.screenshots.all().delete()

        url = reverse(
            "nimbus-ui-branch-leading-screenshot-upload",
            kwargs={"slug": experiment.slug, "branch_slug": branch.slug},
        )

        image_bytes = io.BytesIO()
        image = Image.new("RGB", (10, 10), color="red")
        image.save(image_bytes, format="PNG")
        image_bytes.seek(0)
        dummy_image = SimpleUploadedFile(
            "test.png", image_bytes.read(), content_type="image/png"
        )

        response = self.client.post(url, {"image": dummy_image})

        self.assertEqual(response.status_code, 200)

        branch.refresh_from_db()
        shot = branch.screenshots.first()
        self.assertIsNotNone(shot)


@mock_valid_outcomes
class TestResultsView(AuthTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Outcomes.clear_cache()

    def test_render_to_response(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
        )

        response = self.client.get(
            reverse("nimbus-ui-results", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["experiment"], experiment)
        self.assertTemplateUsed(response, "nimbus_experiments/results.html")

    @patch("experimenter.nimbus_ui.views.ExperimentResultsManager.get_metric_data")
    def test_results_view_hides_weekly_retention_metric_breakdowns(
        self, mock_get_metric_data
    ):
        retention_slug = Metric.WEEKLY_RETENTION.format(6)
        mock_get_metric_data.return_value = {
            "Other Metrics": {
                "metrics": [
                    {
                        "slug": retention_slug,
                        "group": "other_metrics",
                        "has_data": False,
                    },
                    {
                        "slug": "days_of_use",
                        "group": "other_metrics",
                        "has_data": False,
                    },
                ],
                "data": {},
                "label_details": None,
            }
        }
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
        )

        response = self.client.get(
            reverse("nimbus-ui-results", kwargs={"slug": experiment.slug}),
        )

        self.assertIn(retention_slug, response.context["hidden_weekly_metrics"])
        self.assertIn(retention_slug, response.context["hidden_daily_metrics"])
        self.assertNotIn("days_of_use", response.context["hidden_weekly_metrics"])
        self.assertNotIn("days_of_use", response.context["hidden_daily_metrics"])

    @parameterized.expand(
        [
            (
                {
                    "v3": {
                        "other_metrics": {"group": {"metricA": "Metric A"}},
                        "metadata": {
                            "metrics": {"metricA": {"friendlyName": "Friendly Metric A"}},
                        },
                        "overall": {
                            "enrollments": {"all": {}},
                            "exposures": {
                                "all": {
                                    "control": {
                                        "branch_data": {
                                            "other_metrics": {
                                                "identity": {
                                                    "absolute": {
                                                        "first": {
                                                            "point": 210,
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    },
                                    "treatment": {
                                        "branch_data": {
                                            "other_metrics": {
                                                "identity": {
                                                    "absolute": {
                                                        "first": {
                                                            "point": 210,
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    },
                                }
                            },
                        },
                    }
                },
                "exposures",
            ),
            (
                {
                    "v3": {
                        "other_metrics": {"group": {"metricA": "Metric A"}},
                        "metadata": {
                            "metrics": {"metricA": {"friendlyName": "Friendly Metric A"}},
                        },
                        "overall": {"enrollments": {"all": {}}},
                    }
                },
                "enrollments",
            ),
            (
                {
                    "v3": {
                        "other_metrics": {"group": {"metricA": "Metric A"}},
                        "metadata": {
                            "metrics": {"metricA": {"friendlyName": "Friendly Metric A"}},
                        },
                        "overall": {
                            "enrollments": {"all": {}},
                            "exposures": {"all": {}},
                        },
                        "weekly": {
                            "enrollments": {"all": {}},
                            "exposures": {"all": {}},
                        },
                    }
                },
                "enrollments",
            ),
        ]
    )
    def test_results_view_context_and_defaults(
        self, results_data, selected_analysis_basis
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
        )

        experiment.results_data = results_data
        experiment.save()

        response = self.client.get(
            reverse("nimbus-ui-results", kwargs={"slug": experiment.slug}),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["selected_reference_branch"],
            experiment.reference_branch.slug,
        )
        self.assertEqual(response.context["selected_segment"], "all")
        self.assertEqual(
            response.context["selected_analysis_basis"], selected_analysis_basis
        )

    def test_results_view_query_param_overrides(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
        )

        experiment.results_data = {
            "v3": {
                "other_metrics": {},
                "metadata": {"metrics": {}},
                "overall": {"enrollments": {"all": {}}, "exposures": {"all": {}}},
            }
        }
        experiment.save()

        response = self.client.get(
            reverse(
                "nimbus-ui-results",
                kwargs={"slug": experiment.slug},
                query={
                    "reference_branch": "treatment-a",
                    "segment": "foo",
                    "analysis_basis": "enrollments",
                },
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_reference_branch"], "treatment-a")
        self.assertEqual(response.context["selected_segment"], "foo")
        self.assertEqual(response.context["selected_analysis_basis"], "enrollments")

    def test_results_template_fragment_used_with_htmx(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
        )

        response = self.client.get(
            reverse("nimbus-ui-results", kwargs={"slug": experiment.slug}),
            headers={"Hx-Request": "true"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "nimbus_experiments/results-fragment.html")

    def create_experiment_with_kpi_results(self, errors):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            outcomes=[],
            is_rollout=False,
        )
        experiment.delete_branches()
        experiment.reference_branch = NimbusBranchFactory.create(
            experiment=experiment, name="Control", slug="control"
        )
        NimbusBranchFactory.create(
            experiment=experiment, name="Treatment A", slug="treatment-a"
        )
        empty_metric = {
            "absolute": {"all": [], "first": {}},
            "difference": {"control": {"all": [], "first": {}}},
            "relative_uplift": {"control": {"all": [], "first": {}}},
        }
        branch_data = {
            "branch_data": {
                "other_metrics": {NimbusConstants.RETENTION_WEEK_2: empty_metric},
            }
        }
        experiment.results_data = {
            "v3": {
                "metadata": {
                    "metrics": {
                        NimbusConstants.RETENTION_WEEK_2: {
                            "friendly_name": "Week 2 Retention"
                        },
                    }
                },
                "errors": errors,
                "overall": {
                    "enrollments": {
                        "all": {
                            "control": branch_data,
                            "treatment-a": branch_data,
                        }
                    }
                },
            }
        }
        experiment.save()
        return experiment

    def test_results_view_renders_error_state_for_metric_with_errors(self):
        experiment = self.create_experiment_with_kpi_results(
            {
                NimbusConstants.RETENTION_WEEK_2: [
                    {"analysis_basis": "enrollments", "segment": "all"}
                ]
            }
        )

        response = self.client.get(
            reverse(
                "nimbus-ui-results",
                kwargs={"slug": experiment.slug},
                query={"reference_branch": "control"},
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "fa-triangle-exclamation text-warning")
        self.assertContains(response, NimbusUIConstants.METRIC_ERRORS_TOOLTIP)
        self.assertContains(response, NimbusUIConstants.METRIC_ERRORS_TITLE)
        self.assertContains(response, escape(NimbusUIConstants.METRIC_ERRORS_TEXT))
        self.assertContains(response, "Contact Experimenter Support")

    def test_results_view_renders_possible_issues_collapsed_with_count(self):
        experiment = self.create_experiment_with_kpi_results(
            {
                NimbusConstants.RETENTION_WEEK_2: [
                    {"analysis_basis": "enrollments", "segment": "all"}
                ],
                "experiment": [
                    {"analysis_basis": "enrollments", "segment": "all"},
                    {"analysis_basis": "exposures", "segment": "all"},
                ],
            }
        )

        response = self.client.get(
            reverse(
                "nimbus-ui-results",
                kwargs={"slug": experiment.slug},
                query={"reference_branch": "control"},
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(experiment.results_errors_displayed_count, 3)
        self.assertContains(response, "3 issues detected")
        self.assertContains(response, "Show details")
        self.assertContains(response, "Hide details")
        self.assertContains(response, f'id="{experiment.slug}-results-issues"')

    def test_results_view_renders_possible_issues_singular_count(self):
        experiment = self.create_experiment_with_kpi_results(
            {
                NimbusConstants.RETENTION_WEEK_2: [
                    {"analysis_basis": "enrollments", "segment": "all"},
                    {"analysis_basis": "exposures", "segment": "all"},
                ],
            }
        )

        response = self.client.get(
            reverse(
                "nimbus-ui-results",
                kwargs={"slug": experiment.slug},
                query={"reference_branch": "control"},
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "1 issue detected")

    def test_results_view_renders_no_data_state_for_metric_without_data(self):
        experiment = self.create_experiment_with_kpi_results({})

        response = self.client.get(
            reverse(
                "nimbus-ui-results",
                kwargs={"slug": experiment.slug},
                query={"reference_branch": "control"},
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "fa-circle-info text-info")
        self.assertContains(response, NimbusUIConstants.METRIC_NO_DATA_TOOLTIP)
        self.assertContains(response, NimbusUIConstants.METRIC_NO_DATA_TEXT)
        self.assertNotContains(response, NimbusUIConstants.METRIC_ERRORS_TITLE)
        self.assertNotContains(response, "Contact Experimenter Support")

    @parameterized.expand(
        [
            (
                {
                    "v3": {
                        "overall": {
                            "enrollments": {
                                "all": {
                                    "branch-a": {
                                        "branch_data": {
                                            "other_metrics": {
                                                "urlbar_amazon_search_count": {
                                                    "absolute": {
                                                        "all": [
                                                            {
                                                                "point": 100,
                                                                "lower": 90,
                                                                "upper": 110,
                                                            }
                                                        ],
                                                        "first": {
                                                            "point": 100,
                                                            "lower": 90,
                                                            "upper": 110,
                                                        },
                                                    },
                                                    "relative_uplift": {
                                                        "branch-a": {"first": {}},
                                                        "branch-b": {
                                                            "all": [
                                                                {
                                                                    "lower": -0.12,
                                                                    "upper": 0.15,
                                                                    "point": 0.02,
                                                                }
                                                            ],
                                                            "first": {
                                                                "lower": -0.12,
                                                                "upper": 0.15,
                                                                "point": 0.02,
                                                            },
                                                        },
                                                        "branch-c": {
                                                            "all": [
                                                                {
                                                                    "lower": -0.1,
                                                                    "upper": 0.2,
                                                                    "point": 0.03,
                                                                }
                                                            ],
                                                            "first": {
                                                                "lower": -0.1,
                                                                "upper": 0.2,
                                                                "point": 0.03,
                                                            },
                                                        },
                                                    },
                                                }
                                            }
                                        }
                                    },
                                    "branch-b": {
                                        "branch_data": {
                                            "other_metrics": {
                                                "urlbar_amazon_search_count": {
                                                    "absolute": {
                                                        "all": [
                                                            {
                                                                "point": 100,
                                                                "lower": 80,
                                                                "upper": 120,
                                                            }
                                                        ],
                                                        "first": {
                                                            "point": 100,
                                                            "lower": 80,
                                                            "upper": 120,
                                                        },
                                                    },
                                                    "relative_uplift": {
                                                        "branch-a": {
                                                            "all": [
                                                                {
                                                                    "lower": 1,
                                                                    "upper": 2,
                                                                    "point": 1.5,
                                                                }
                                                            ],
                                                            "first": {
                                                                "lower": 1,
                                                                "upper": 2,
                                                                "point": 1.5,
                                                            },
                                                        },
                                                        "branch-b": {"first": {}},
                                                        "branch-c": {
                                                            "all": [
                                                                {
                                                                    "lower": -0.25,
                                                                    "upper": 0.45,
                                                                    "point": 0.1,
                                                                }
                                                            ],
                                                            "first": {
                                                                "lower": -0.25,
                                                                "upper": 0.45,
                                                                "point": 0.1,
                                                            },
                                                        },
                                                    },
                                                }
                                            }
                                        }
                                    },
                                    "branch-c": {
                                        "branch_data": {
                                            "other_metrics": {
                                                "urlbar_amazon_search_count": {
                                                    "absolute": {
                                                        "all": [
                                                            {
                                                                "point": 100,
                                                                "lower": 80,
                                                                "upper": 120,
                                                            }
                                                        ],
                                                        "first": {
                                                            "point": 100,
                                                            "lower": 80,
                                                            "upper": 120,
                                                        },
                                                    },
                                                    "relative_uplift": {
                                                        "branch-a": {
                                                            "all": [
                                                                {
                                                                    "lower": 10,
                                                                    "upper": 20,
                                                                    "point": 15,
                                                                }
                                                            ],
                                                            "first": {
                                                                "lower": 10,
                                                                "upper": 20,
                                                                "point": 15,
                                                            },
                                                        },
                                                        "branch-b": {
                                                            "all": [
                                                                {
                                                                    "lower": -0.25,
                                                                    "upper": 0.45,
                                                                    "point": 0.1,
                                                                }
                                                            ],
                                                            "first": {
                                                                "lower": -0.25,
                                                                "upper": 0.45,
                                                                "point": 0.1,
                                                            },
                                                        },
                                                        "branch-c": {
                                                            "all": [],
                                                            "first": {},
                                                        },
                                                    },
                                                }
                                            }
                                        }
                                    },
                                }
                            }
                        }
                    }
                },
                {
                    "urlbar_amazon_search_count": {
                        "branch-b": {
                            "bar_width": 2.5,
                            "bounds_width": 40,
                            "left_bounds_percent": 33.75,
                            "left_percent": 52.5,
                        },
                        "branch-c": {
                            "bar_width": 25.0,
                            "bounds_width": 49.0,
                            "left_bounds_percent": 63.0,
                            "left_percent": 75.0,
                        },
                    }
                },
            ),
            # Test that missing values in the relative uplift data are handled gracefully
            # and don't cause errors in UI property calculations
            (
                {
                    "v3": {
                        "weekly": {
                            "enrollments": {
                                "all": {
                                    "branch-a": {
                                        "branch_data": {
                                            "other_metrics": {
                                                "urlbar_amazon_search_count": {
                                                    "absolute": {
                                                        "all": [
                                                            {
                                                                "point": 100,
                                                                "lower": 90,
                                                                "upper": 110,
                                                                "window_index": "1",
                                                            }
                                                        ],
                                                        "first": {
                                                            "point": 100,
                                                            "lower": 90,
                                                            "upper": 110,
                                                            "window_index": "1",
                                                        },
                                                    },
                                                    "relative_uplift": {
                                                        "branch-a": {"first": {}},
                                                        "branch-b": {
                                                            "all": [
                                                                {
                                                                    "lower": -0.12,
                                                                    "upper": 0.15,
                                                                    "point": 0.02,
                                                                    "window_index": "1",
                                                                }
                                                            ],
                                                            "first": {
                                                                "lower": -0.12,
                                                                "upper": 0.15,
                                                                "point": 0.02,
                                                                "window_index": "1",
                                                            },
                                                        },
                                                        "branch-c": {
                                                            "all": [
                                                                {
                                                                    "lower": -0.1,
                                                                    "upper": 0.2,
                                                                    "point": 0.03,
                                                                    "window_index": "1",
                                                                }
                                                            ],
                                                            "first": {
                                                                "lower": -0.1,
                                                                "upper": 0.2,
                                                                "point": 0.03,
                                                                "window_index": "1",
                                                            },
                                                        },
                                                    },
                                                }
                                            }
                                        }
                                    },
                                    "branch-b": {
                                        "branch_data": {
                                            "other_metrics": {
                                                "urlbar_amazon_search_count": {
                                                    "absolute": {
                                                        "all": [
                                                            {
                                                                "point": 100,
                                                                "lower": 80,
                                                                "upper": 120,
                                                                "window_index": "1",
                                                            }
                                                        ],
                                                        "first": {
                                                            "point": 100,
                                                            "lower": 80,
                                                            "upper": 120,
                                                            "window_index": "1",
                                                        },
                                                    },
                                                    "relative_uplift": {
                                                        "branch-a": {
                                                            "all": [
                                                                {
                                                                    "lower": 1,
                                                                    "upper": 2,
                                                                    "point": 1.5,
                                                                    "window_index": "1",
                                                                },
                                                                # This erroneous second
                                                                # window data point
                                                                # should be ignored in UI
                                                                # calculations and not
                                                                # cause errors
                                                                {
                                                                    "window_index": "0",
                                                                },
                                                            ],
                                                            "first": {
                                                                "lower": 1,
                                                                "upper": 2,
                                                                "point": 1.5,
                                                                "window_index": "1",
                                                            },
                                                        },
                                                        "branch-b": {"first": {}},
                                                        "branch-c": {
                                                            "all": [
                                                                {
                                                                    "lower": -0.25,
                                                                    "upper": 0.45,
                                                                    "point": 0.1,
                                                                    "window_index": "1",
                                                                }
                                                            ],
                                                            "first": {
                                                                "lower": -0.25,
                                                                "upper": 0.45,
                                                                "point": 0.1,
                                                                "window_index": "1",
                                                            },
                                                        },
                                                    },
                                                }
                                            }
                                        }
                                    },
                                    "branch-c": {
                                        "branch_data": {
                                            "other_metrics": {
                                                "urlbar_amazon_search_count": {
                                                    "absolute": {
                                                        "all": [
                                                            {
                                                                "point": 100,
                                                                "lower": 80,
                                                                "upper": 120,
                                                                "window_index": "1",
                                                            }
                                                        ],
                                                        "first": {
                                                            "point": 100,
                                                            "lower": 80,
                                                            "upper": 120,
                                                            "window_index": "1",
                                                        },
                                                    },
                                                    "relative_uplift": {
                                                        "branch-a": {
                                                            "all": [
                                                                {
                                                                    "lower": 10,
                                                                    "upper": 20,
                                                                    "point": 15,
                                                                    "window_index": "1",
                                                                }
                                                            ],
                                                            "first": {
                                                                "lower": 10,
                                                                "upper": 20,
                                                                "point": 15,
                                                                "window_index": "1",
                                                            },
                                                        },
                                                        "branch-b": {
                                                            "all": [
                                                                {
                                                                    "lower": -0.25,
                                                                    "upper": 0.45,
                                                                    "point": 0.1,
                                                                    "window_index": "1",
                                                                }
                                                            ],
                                                            "first": {
                                                                "lower": -0.25,
                                                                "upper": 0.45,
                                                                "point": 0.1,
                                                                "window_index": "1",
                                                            },
                                                        },
                                                        "branch-c": {
                                                            "all": [],
                                                            "first": {},
                                                        },
                                                    },
                                                }
                                            }
                                        }
                                    },
                                }
                            }
                        }
                    }
                },
                {
                    "urlbar_amazon_search_count": {
                        "branch-c": {
                            "bar_width": 25.0,
                            "bounds_width": 49.0,
                            "left_bounds_percent": 63.0,
                            "left_percent": 75.0,
                        },
                    }
                },
            ),
        ]
    )
    def test_results_view_relative_ui_properties(
        self, results_data, expected_relative_change_ui_properties
    ):
        application = NimbusExperiment.Application.DESKTOP
        desktop_outcome_1 = Outcomes.get_by_slug_and_application(
            "desktop_outcome_1", application
        )
        experiment = NimbusExperimentFactory.create(
            application=application,
            outcomes=[desktop_outcome_1.slug],
        )
        experiment.delete_branches()
        experiment.reference_branch = NimbusBranchFactory.create(
            experiment=experiment, name="Branch A", slug="branch-a"
        )
        NimbusBranchFactory.create(
            experiment=experiment, name="Branch B", slug="branch-b"
        )
        NimbusBranchFactory.create(
            experiment=experiment, name="Branch C", slug="branch-c"
        )

        experiment.results_data = results_data

        experiment.save()

        response = self.client.get(
            reverse(
                "nimbus-ui-results",
                kwargs={"slug": experiment.slug},
                query={"reference_branch": "branch-a"},
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.context["relative_metric_changes"],
            expected_relative_change_ui_properties,
        )

    def test_edit_outcome_summary_get(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
        )
        response = self.client.get(
            reverse("nimbus-ui-edit-outcome-summary", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        self.assertIsInstance(response.context["form"], EditOutcomeSummaryForm)

    def test_edit_outcome_summary_post_valid_form(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
        )

        data = {
            "takeaways_summary": "<p>Rich text paragraph</p>",
            "next_steps": "<p>Next steps paragraph</p>",
            "project_impact": "HIGH",
        }
        response = self.client.post(
            reverse("nimbus-ui-edit-outcome-summary", kwargs={"slug": experiment.slug}),
            data,
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(experiment.takeaways_summary, "<p>Rich text paragraph</p>")
        self.assertEqual(experiment.next_steps, "<p>Next steps paragraph</p>")
        self.assertEqual(experiment.project_impact, "HIGH")

    def test_experiment_outcome_links(self):
        application = NimbusExperiment.Application.DESKTOP
        outcome_1 = Outcomes.get_by_slug_and_application("desktop_outcome_1", application)
        outcome_2 = Outcomes.get_by_slug_and_application("desktop_outcome_2", application)
        experiment = NimbusExperimentFactory.create(
            application=application,
            outcomes=[outcome_1.slug, outcome_2.slug],
        )

        response = self.client.get(
            reverse("nimbus-ui-results", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)

        self.assertIn("outcome_links", response.context["experiment_context"])

    @parameterized.expand(
        [
            (
                {
                    "v3": {
                        "overall": {
                            "exposures": {"all": {}},
                            "enrollments": {
                                "all": {
                                    "control": {
                                        "branch_data": {
                                            "other_metrics": {
                                                "identity": {
                                                    "absolute": {
                                                        "all": [
                                                            {
                                                                "point": 210,
                                                            }
                                                        ]
                                                    }
                                                }
                                            }
                                        }
                                    },
                                }
                            },
                        },
                        "weekly": {
                            "exposures": {"all": {}},
                            "enrollments": {
                                "all": {
                                    "control": {
                                        "branch_data": {
                                            "other_metrics": {
                                                "identity": {
                                                    "absolute": {
                                                        "all": [
                                                            {
                                                                "point": 210,
                                                            }
                                                        ]
                                                    }
                                                }
                                            }
                                        }
                                    },
                                }
                            },
                        },
                        "daily": {
                            "exposures": {"all": {}},
                            "enrollments": {
                                "all": {
                                    "control": {
                                        "branch_data": {
                                            "other_metrics": {
                                                "identity": {
                                                    "absolute": {
                                                        "all": [
                                                            {
                                                                "point": 210,
                                                            }
                                                        ]
                                                    }
                                                }
                                            }
                                        }
                                    },
                                }
                            },
                        },
                    }
                },
                "overall",
            ),
            (
                {
                    "v3": {
                        "overall": {},
                        "weekly": {
                            "exposures": {"all": {}},
                            "enrollments": {
                                "all": {
                                    "control": {
                                        "branch_data": {
                                            "other_metrics": {
                                                "identity": {
                                                    "absolute": {
                                                        "all": [
                                                            {
                                                                "point": 210,
                                                            }
                                                        ]
                                                    }
                                                }
                                            }
                                        }
                                    },
                                }
                            },
                        },
                        "daily": {
                            "exposures": {"all": {}},
                            "enrollments": {
                                "all": {
                                    "control": {
                                        "branch_data": {
                                            "other_metrics": {
                                                "identity": {
                                                    "absolute": {
                                                        "all": [
                                                            {
                                                                "point": 210,
                                                            }
                                                        ]
                                                    }
                                                }
                                            }
                                        }
                                    },
                                }
                            },
                        },
                    }
                },
                "weekly",
            ),
            (
                {
                    "v3": {
                        "overall": {},
                        "weekly": {},
                        "daily": {
                            "exposures": {"all": {}},
                            "enrollments": {
                                "all": {
                                    "control": {
                                        "branch_data": {
                                            "other_metrics": {
                                                "identity": {
                                                    "absolute": {
                                                        "all": [
                                                            {
                                                                "point": 210,
                                                            }
                                                        ]
                                                    }
                                                }
                                            }
                                        }
                                    },
                                }
                            },
                        },
                    }
                },
                "daily",
            ),
        ]
    )
    def test_correct_experiment_displayed_window(self, results_data, expected_window):
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
        )

        experiment.results_data = results_data
        experiment.save()

        response = self.client.get(
            reverse("nimbus-ui-results", kwargs={"slug": experiment.slug}),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["displayed_window"], expected_window)


class TestHighwindResultsView(AuthTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Outcomes.clear_cache()

    def create_experiment(self, analysis=None, analysis_last_updated=None):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            analysis_data=None,
        )
        if analysis is not None:
            experiment.analysis_data = analysis.model_dump(mode="json")
            experiment.analysis_last_updated = analysis_last_updated or timezone.now()
            experiment.save()
        return experiment

    def get_page(self, experiment):
        return self.client.get(
            reverse("nimbus-ui-highwind-results", kwargs={"slug": experiment.slug}),
        )

    def test_render_to_response(self):
        experiment = self.create_experiment()

        response = self.get_page(experiment)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["experiment"], experiment)
        self.assertTemplateUsed(response, "nimbus_experiments/highwind_results.html")

    def test_renders_with_no_analysis_loaded(self):
        experiment = self.create_experiment()

        response = self.get_page(experiment)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["has_analysis"])
        self.assertIsNone(response.context["analysis_last_updated"])
        self.assertEqual(response.context["analysis_errors"], [])

    def test_shows_when_the_analysis_was_generated(self):
        generated_at = timezone.now()
        experiment = self.create_experiment(
            analysis=build_analysis(), analysis_last_updated=generated_at
        )

        response = self.get_page(experiment)

        self.assertTrue(response.context["has_analysis"])
        self.assertEqual(response.context["analysis_last_updated"], generated_at)

    def test_branch_cards_carry_enrolled_counts(self):
        experiment = self.create_experiment()
        branches = list(experiment.get_sorted_branches())
        experiment.analysis_data = build_analysis(
            segments=[
                {
                    "slug": "all_enrolled",
                    "friendly_name": "All enrolled",
                    "description": None,
                    "branches": [
                        {"branch": branch.slug, "units": 100 * (index + 1)}
                        for index, branch in enumerate(branches)
                    ],
                }
            ]
        ).model_dump(mode="json")
        experiment.analysis_last_updated = timezone.now()
        experiment.save()

        response = self.get_page(experiment)

        counts = {
            branch["slug"]: branch["num_enrolled_clients"]
            for branch in response.context["branch_data"]
        }
        self.assertEqual(
            counts,
            {branch.slug: 100 * (index + 1) for index, branch in enumerate(branches)},
        )

    def test_branches_with_no_counts_report_zero(self):
        experiment = self.create_experiment(analysis=build_analysis())

        response = self.get_page(experiment)

        for branch in response.context["branch_data"]:
            self.assertEqual(branch["num_enrolled_clients"], 0)
            self.assertIsNone(branch["percentage"])

    def test_errors_render_newest_first(self):
        experiment = self.create_experiment(
            analysis=build_analysis(
                errors=[
                    {
                        "timestamp": "2026-10-01T00:00:00Z",
                        "log_level": "ERROR",
                        "message": "older",
                        "exception_type": "ValueError",
                        "exception": None,
                        "filename": "analysis.py",
                        "func_name": "run",
                        "metric": None,
                        "segment": None,
                        "window": None,
                    },
                    {
                        "timestamp": "2026-10-02T00:00:00Z",
                        "log_level": "WARNING",
                        "message": "newer",
                        "exception_type": None,
                        "exception": None,
                        "filename": "analysis.py",
                        "func_name": "run",
                        "metric": "days_of_use",
                        "segment": None,
                        "window": None,
                    },
                ]
            )
        )

        response = self.get_page(experiment)

        self.assertEqual(
            [error["message"] for error in response.context["analysis_errors"]],
            ["newer", "older"],
        )
        self.assertContains(response, "days_of_use metric encountered issues.")

    def test_renders_possible_issues_collapsed_with_count(self):
        experiment = self.create_experiment(
            analysis=build_analysis(
                errors=[
                    {
                        "timestamp": "2026-10-01T00:00:00Z",
                        "log_level": "ERROR",
                        "message": "first",
                        "exception_type": "ValueError",
                        "exception": None,
                        "filename": "analysis.py",
                        "func_name": "run",
                        "metric": None,
                        "segment": None,
                        "window": None,
                    },
                    {
                        "timestamp": "2026-10-02T00:00:00Z",
                        "log_level": "WARNING",
                        "message": "second",
                        "exception_type": None,
                        "exception": None,
                        "filename": "analysis.py",
                        "func_name": "run",
                        "metric": "days_of_use",
                        "segment": None,
                        "window": None,
                    },
                ]
            )
        )

        response = self.get_page(experiment)

        self.assertEqual(response.context["analysis_errors_count"], 2)
        self.assertContains(response, "2 issues detected")
        self.assertContains(response, "Show details")
        self.assertContains(response, "Hide details")
        self.assertContains(response, f'id="{experiment.slug}-highwind-results-issues"')

    def test_renders_with_no_analysis_loaded_has_zero_issue_count(self):
        experiment = self.create_experiment()

        response = self.get_page(experiment)

        self.assertEqual(response.context["analysis_errors_count"], 0)


def highwind_metric(
    slug,
    reference,
    treatment,
    friendly_name=None,
    start_day=0,
    end_day=6,
    state="confident",
    direction="positive",
    relative=None,
    error=None,
    matures_on="2026-10-08",
    winsorize_mode="off",
    post_winsorize_threshold=None,
    pre_winsorize_threshold=None,
    clipped_share=None,
):
    value = {"point": 1.0, "lower": 0.5, "upper": 1.5}
    return {
        "slug": slug,
        "friendly_name": friendly_name or slug,
        "description": None,
        "segments": [
            {
                "segment": "all_enrolled",
                "windows": [
                    {
                        "window": {
                            "kind": "cumulative",
                            "start_day": start_day,
                            "end_day": end_day,
                            "matures_on": matures_on,
                        },
                        "is_summary": True,
                        "winsorize_mode": winsorize_mode,
                        "post_winsorize_threshold": post_winsorize_threshold,
                        "pre_winsorize_threshold": pre_winsorize_threshold,
                        "branches": [
                            {
                                "branch": reference,
                                "n": 100,
                                "value": value,
                                "clipped_share": clipped_share,
                            },
                            {
                                "branch": treatment,
                                "n": 200,
                                "value": value,
                                "clipped_share": clipped_share,
                            },
                        ],
                        "comparisons": [
                            {
                                "branch": treatment,
                                "reference_branch": reference,
                                "state": state,
                                "direction": direction,
                                "relative": relative or value,
                                "absolute": value,
                                "n_reference": 100,
                                "n_treatment": 200,
                                "error": error,
                            }
                        ],
                    }
                ],
            }
        ],
    }


def highwind_metric_with_windows(slug, reference, treatment, specs):
    metric = highwind_metric(slug, reference, treatment)
    base = metric["segments"][0]["windows"][0]
    windows = []
    for kind, start_day, end_day, is_summary in specs:
        window = json.loads(json.dumps(base))
        window["window"].update(kind=kind, start_day=start_day, end_day=end_day)
        window["is_summary"] = is_summary
        windows.append(window)
    metric["segments"][0]["windows"] = windows
    return metric


@mock_nimbus_metrics
class TestHighwindResultsGrid(AuthTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Outcomes.clear_cache()

    def setUp(self):
        super().setUp()
        NimbusMetrics.clear_cache()
        self.addCleanup(NimbusMetrics.clear_cache)

    def create_experiment(self, metrics):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
        )
        branches = list(experiment.get_sorted_branches())
        self.reference = branches[0].slug
        self.treatment = branches[-1].slug
        experiment.analysis_data = {
            "metadata": {
                "reference_branch": self.reference,
                "as_of_date": "2026-10-20",
                "pipeline_version": "1.0.0",
                "schema_version": SCHEMA_VERSION,
                "analysis_unit": "client_id",
            },
            "segments": [],
            "metrics": metrics(self.reference, self.treatment),
            "errors": [],
        }
        experiment.analysis_last_updated = timezone.now()
        experiment.save()
        return experiment

    def get_page(self, experiment):
        return self.client.get(
            reverse("nimbus-ui-highwind-results", kwargs={"slug": experiment.slug}),
        )

    def test_names_the_window_in_the_breakdown_rather_than_an_overall_tag(self):
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric("days_of_use", ref, treat, start_day=0, end_day=13)
            ]
        )

        response = self.get_page(experiment)

        # Highwind has no overall window, so the breakdown names the span instead.
        self.assertNotContains(response, "OVERALL")
        self.assertContains(response, "Day 0&ndash;13")
        self.assertContains(response, "14 days")
        # The shared card is what renders the branch cells, not a bespoke table.
        self.assertTemplateUsed(response, "common/metric_card.html")

    def test_shows_relative_change_without_rescaling_it(self):
        # The blob carries 1.25 meaning 1.25%, and the shared card multiplies by 100,
        # so the rendered figure must be 1.2% and never 125.0%.
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric(
                    "days_of_use",
                    ref,
                    treat,
                    relative={"point": 1.25, "lower": 0.5, "upper": 2.0},
                )
            ]
        )

        response = self.get_page(experiment)

        self.assertContains(response, "1.2% average increase")
        self.assertNotContains(response, "125.0%")

    def test_an_unmatured_metric_says_when_its_first_window_matures(self):
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric(
                    "days_of_use",
                    ref,
                    treat,
                    state="not_started",
                    matures_on="2026-12-01",
                )
            ]
        )

        response = self.get_page(experiment)

        self.assertContains(response, "The first matures Dec. 1, 2026")

    def test_a_cell_with_too_little_data_says_so(self):
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric(
                    "days_of_use",
                    ref,
                    treat,
                    state="insufficient_data",
                    relative={"point": None, "lower": None, "upper": None},
                )
            ]
        )

        response = self.get_page(experiment)

        self.assertContains(response, "Insufficient data")

    def test_a_clipped_metric_shows_its_threshold_and_what_it_cost(self):
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric(
                    "uri_count",
                    ref,
                    treat,
                    winsorize_mode="fraction",
                    post_winsorize_threshold=12.5,
                    pre_winsorize_threshold=9.25,
                    clipped_share=0.004,
                )
            ]
        )

        response = self.get_page(experiment)

        self.assertContains(response, "Clipped at a quantile")
        self.assertContains(response, "12.50")
        self.assertContains(response, "9.25")
        self.assertContains(response, "0.40% of")
        # The detail view says what the mode means, rather than the page explaining it.
        self.assertContains(response, "Values above the reference branch")

    def test_an_unclipped_metric_says_it_was_not_clipped(self):
        experiment = self.create_experiment(
            lambda ref, treat: [highwind_metric("days_of_use", ref, treat)]
        )

        response = self.get_page(experiment)

        self.assertContains(response, "Not clipped")

    def test_a_blob_without_winsorization_says_nothing_about_clipping(self):
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric("days_of_use", ref, treat, winsorize_mode=None)
            ]
        )

        response = self.get_page(experiment)

        self.assertNotContains(response, "fa-scissors")
        self.assertNotContains(response, "Not clipped")

    def test_an_errored_cell_shows_the_message(self):
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric(
                    "days_of_use",
                    ref,
                    treat,
                    state="error",
                    error="zero variance",
                    relative={"point": None, "lower": None, "upper": None},
                )
            ]
        )

        response = self.get_page(experiment)

        self.assertContains(response, "zero variance")

    def test_notable_changes_lists_only_confident_changes(self):
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric(
                    "moved", ref, treat, friendly_name="Moved", direction="positive"
                ),
                highwind_metric(
                    "flat", ref, treat, friendly_name="Flat", direction="neutral"
                ),
            ]
        )

        response = self.get_page(experiment)

        self.assertEqual(
            [m["slug"] for m in response.context["notable_metrics"]], ["moved"]
        )
        self.assertEqual(
            [m["slug"] for m in response.context["metrics"]], ["moved", "flat"]
        )

    def test_says_when_there_are_no_notable_changes(self):
        experiment = self.create_experiment(
            lambda ref, treat: [highwind_metric("flat", ref, treat, direction="neutral")]
        )

        response = self.get_page(experiment)

        self.assertContains(response, NimbusUIConstants.NOTABLE_CHANGES_ABSENT_TEXT)

    def test_the_reference_branch_shows_no_relative_change(self):
        experiment = self.create_experiment(
            lambda ref, treat: [highwind_metric("days_of_use", ref, treat)]
        )

        response = self.get_page(experiment)

        window = response.context["metrics"][0]["windows"][0]
        cells = {cell["branch"]: cell for cell in window["cells"]}
        self.assertTrue(cells[self.reference]["is_reference"])
        self.assertIsNone(cells[self.reference]["relative"])

    def test_a_metric_opens_a_breakdown_of_every_window(self):
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric("days_of_use", ref, treat, friendly_name="Days of use")
            ]
        )

        response = self.get_page(experiment)

        self.assertContains(response, f"{experiment.slug}-highwind-days_of_use")
        self.assertTemplateUsed(response, "nimbus_experiments/highwind_metric_modal.html")

    def test_the_breakdown_separates_cumulative_from_disjoint_windows(self):
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric_with_windows(
                    "days_of_use",
                    ref,
                    treat,
                    [
                        ("cumulative", 0, 6, True),
                        ("cumulative", 0, 13, False),
                        ("disjoint", 7, 13, False),
                    ],
                )
            ]
        )

        response = self.get_page(experiment)

        self.assertContains(response, "Cumulative windows")
        # Labelled by kind, since a disjoint window can be any length.
        self.assertContains(response, "Separate windows")
        self.assertNotContains(response, "Per week")
        self.assertContains(response, "Day 0&ndash;13")
        self.assertContains(response, "Day 7&ndash;13")
        # The breakdown uses the same cards as the results page, not a bespoke table.
        self.assertNotContains(response, "<thead>")

    def test_a_ratio_opens_with_its_headline_window(self):
        experiment = self.create_experiment(
            lambda ref, treat: [highwind_metric("ad_click_rate", ref, treat)]
        )

        response = self.get_page(experiment)

        self.assertContains(response, "Headline")
        self.assertContains(response, "Value")
        self.assertContains(response, "Relative change")
        self.assertTemplateUsed(response, "common/metric_popout_card.html")

    def test_a_metric_that_is_not_a_ratio_has_no_headline(self):
        experiment = self.create_experiment(
            lambda ref, treat: [highwind_metric("days_of_use", ref, treat)]
        )

        response = self.get_page(experiment)

        self.assertNotContains(response, "Headline")

    def test_a_windows_relative_bar_has_geometry_to_draw_with(self):
        # The shared relative card renders an empty line without these.
        experiment = self.create_experiment(
            lambda ref, treat: [highwind_metric("days_of_use", ref, treat)]
        )

        response = self.get_page(experiment)

        geometry = response.context["metrics"][0]["windows"][0]["bar_geometry"]
        self.assertIn(self.treatment, geometry)
        self.assertEqual(
            set(geometry[self.treatment]),
            {"bar_width", "left_percent", "left_bounds_percent", "bounds_width"},
        )

    def test_the_metrics_are_grouped_by_the_experiments_configuration(self):
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric("active_hours", ref, treat),
                highwind_metric("search_count", ref, treat),
                highwind_metric("uri_count", ref, treat),
            ]
        )
        experiment.outcomes = ["search"]
        experiment.save()

        response = self.get_page(experiment)

        self.assertContains(response, "Guardrails")
        self.assertContains(response, "Search")
        self.assertContains(response, "Other metrics")
        groups = [
            (group["name"], [metric["slug"] for metric in group["metrics"]])
            for group in response.context["metric_groups"]
        ]
        self.assertEqual(
            groups,
            [
                ("Guardrails", ["active_hours"]),
                ("Search", ["search_count"]),
                ("Other metrics", ["uri_count"]),
            ],
        )

    def test_explains_what_each_status_means(self):
        experiment = self.create_experiment(
            lambda ref, treat: [highwind_metric("days_of_use", ref, treat)]
        )

        response = self.get_page(experiment)

        self.assertContains(response, "How to read these results")
        for _, explanation in NimbusUIConstants.HIGHWIND_STATE_LABELS.values():
            self.assertContains(response, escape(explanation))

    def test_the_grid_names_the_window_each_row_came_from(self):
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric("days_of_use", ref, treat, start_day=0, end_day=13)
            ]
        )

        response = self.get_page(experiment)

        self.assertContains(response, "Day 0&ndash;13")

    def test_a_confident_change_shows_its_direction_in_the_grid(self):
        for direction, icon in (
            ("positive", "fa-up-long"),
            ("negative", "fa-down-long"),
        ):
            with self.subTest(direction=direction):
                experiment = self.create_experiment(
                    lambda ref, treat, direction=direction: [
                        highwind_metric(
                            "days_of_use",
                            ref,
                            treat,
                            state="confident",
                            direction=direction,
                        )
                    ]
                )

                response = self.get_page(experiment)

                self.assertContains(response, icon)

    def test_an_unsettled_metric_shows_no_direction_arrow(self):
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric("days_of_use", ref, treat, state="forming")
            ]
        )

        response = self.get_page(experiment)

        self.assertNotContains(response, "fa-up-long")
        self.assertNotContains(response, "fa-down-long")

    def test_shows_the_absolute_shift_against_the_reference(self):
        experiment = self.create_experiment(
            lambda ref, treat: [highwind_metric("ad_click_rate", ref, treat)]
        )

        response = self.get_page(experiment)

        self.assertContains(response, "Absolute shift")
        cells = response.context["metrics"][0]["windows"][0]["cells"]
        treatment = next(cell for cell in cells if not cell["is_reference"])
        self.assertIsNotNone(treatment["absolute_shift"])

    def test_an_errored_window_shows_its_message_in_the_breakdown(self):
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric(
                    "days_of_use",
                    ref,
                    treat,
                    state="error",
                    error="query failed",
                )
            ]
        )

        response = self.get_page(experiment)

        self.assertContains(response, "Window unavailable")
        self.assertContains(response, "query failed")

    def test_the_grid_card_shows_both_ends_of_the_relative_range(self):
        # The card puts the range in a tooltip, so a dropped bound renders as blank
        # rather than failing anything else.
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric(
                    "days_of_use",
                    ref,
                    treat,
                    relative={"point": 1.25, "lower": 0.5, "upper": 2.0},
                )
            ]
        )

        response = self.get_page(experiment)

        self.assertContains(response, "Range: 0.50% to 2.00%")

    def test_mixed_directions_do_not_claim_no_change(self):
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric("days_of_use", ref, treat, state="confident")
            ]
        )
        # Force the treatments apart so the metric reports mixed.
        data = experiment.analysis_data
        for window in data["metrics"][0]["segments"][0]["windows"]:
            for index, comparison in enumerate(window["comparisons"]):
                comparison["direction"] = "positive" if index % 2 == 0 else "negative"
        extra = dict(data["metrics"][0]["segments"][0]["windows"][0]["comparisons"][0])
        extra["branch"] = "second-treatment"
        extra["direction"] = "negative"
        for window in data["metrics"][0]["segments"][0]["windows"]:
            window["comparisons"].append(dict(extra))
            window["branches"].append(
                {
                    "branch": "second-treatment",
                    "n": 100,
                    "value": window["branches"][0]["value"],
                }
            )
        experiment.analysis_data = data
        experiment.save()

        response = self.get_page(experiment)

        self.assertEqual(response.context["metrics"][0]["direction"], "mixed")
        self.assertContains(response, "Treatments moved in opposite directions")
        self.assertNotContains(response, "No notable change")

    def test_the_window_badge_says_which_kind_it_is(self):
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric("ad_click_rate", ref, treat, start_day=0, end_day=6)
            ]
        )

        response = self.get_page(experiment)

        self.assertContains(response, "Cumulative")
        self.assertContains(response, "day 0&ndash;6")

    def test_the_value_column_is_not_called_a_count(self):
        experiment = self.create_experiment(
            lambda ref, treat: [highwind_metric("ad_click_rate", ref, treat)]
        )

        response = self.get_page(experiment)

        self.assertNotContains(response, "Absolute count")
        self.assertContains(response, "Value")

    def test_the_breakdown_shows_the_shift_beside_the_relative_change(self):
        experiment = self.create_experiment(
            lambda ref, treat: [highwind_metric("days_of_use", ref, treat)]
        )

        response = self.get_page(experiment)

        self.assertContains(response, "shift ")

    def test_friendly_names_come_from_the_results_data(self):
        experiment = self.create_experiment(
            lambda ref, treat: [
                highwind_metric("days_of_use", ref, treat, friendly_name="Days of use")
            ]
        )

        response = self.get_page(experiment)

        self.assertContains(response, "Days of use")


class TestResultsExportView(AuthTestCase):
    def test_exports_results_data(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            results_data={"v3": {"weekly": {"enrollments": {"all": {}}}}},
        )

        response = self.client.get(
            reverse("nimbus-ui-results-export", kwargs={"slug": experiment.slug}),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertEqual(
            response["Content-Disposition"],
            f'attachment; filename="{experiment.slug}-results.json"',
        )
        self.assertEqual(json.loads(response.content), experiment.results_data)

    def test_exports_empty_object_when_no_results(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            results_data=None,
        )

        response = self.client.get(
            reverse("nimbus-ui-results-export", kwargs={"slug": experiment.slug}),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {})


class TestBranchScreenshotCreateView(AuthTestCase):
    def test_post_creates_screenshot(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )
        branch = experiment.reference_branch
        branch.screenshots.all().delete()
        response = self.client.post(
            reverse(
                "nimbus-ui-create-branch-screenshot", kwargs={"slug": experiment.slug}
            ),
            {"branch_id": branch.id},
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(branch.screenshots.count(), 1)


class TestBranchScreenshotDeleteView(AuthTestCase):
    def test_post_deletes_screenshot(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )
        branch = experiment.reference_branch
        screenshot = branch.screenshots.create(description="To be deleted")
        response = self.client.post(
            reverse(
                "nimbus-ui-delete-branch-screenshot", kwargs={"slug": experiment.slug}
            ),
            {"screenshot_id": screenshot.id},
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertFalse(branch.screenshots.filter(id=screenshot.id).exists())


class TestNimbusExperimentsHomeView(AuthTestCase):
    def test_home_view_shows_owned_and_subscribed_experiments(self):
        # Owned by current user
        owned_exp = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, owner=self.user, slug="owned-exp"
        )

        # Subscribed experiment
        other_user = UserFactory.create()
        subscribed_exp = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PREVIEW,
            owner=other_user,
            slug="subscribed-exp",
        )
        subscribed_exp.subscribers.add(self.user)

        # Irrelevant
        unrelated_exp = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING, slug="unrelated-exp"
        )

        response = self.client.get(reverse("nimbus-ui-home"))
        self.assertEqual(response.status_code, 200)

        experiments = list(response.context["experiments"])

        self.assertIn(owned_exp, experiments)
        self.assertIn(subscribed_exp, experiments)
        self.assertNotIn(unrelated_exp, experiments)

        draft_or_preview_page = response.context["draft_or_preview_page"].object_list
        self.assertIn(owned_exp, draft_or_preview_page)
        self.assertIn(subscribed_exp, draft_or_preview_page)

    def test_rollout_links_use_new_detail_url_when_flag_is_enabled(self):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=self.user,
            slug="home-rollout",
            is_rollout=True,
        )

        response = self.client.get(reverse("nimbus-ui-home"))

        self.assertContains(response, f'href="{rollout.get_detail_url()}"')
        self.assertNotContains(
            response,
            f'href="{reverse("nimbus-ui-detail", kwargs={"slug": rollout.slug})}"',
        )

    def test_rollout_links_use_legacy_detail_url_when_flag_is_disabled(self):
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=self.user,
            slug="home-rollout",
            is_rollout=True,
        )

        response = self.client.get(reverse("nimbus-ui-home"))

        self.assertContains(
            response,
            f'href="{reverse("nimbus-ui-detail", kwargs={"slug": rollout.slug})}"',
        )
        self.assertNotContains(
            response,
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": rollout.slug}),
        )

    def test_labs_links_use_legacy_detail_url_when_flag_is_enabled(self):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        labs = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=self.user,
            slug="home-labs",
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="test-fx-labs-title",
            firefox_labs_description="test-fx-labs-description",
            firefox_labs_group="group",
        )

        response = self.client.get(reverse("nimbus-ui-home"))

        self.assertContains(
            response,
            f'href="{reverse("nimbus-ui-detail", kwargs={"slug": labs.slug})}"',
        )
        self.assertNotContains(
            response,
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": labs.slug}),
        )

    def test_home_view_filter_archived_experiments(self):
        non_archived_exp = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, owner=self.user, slug="owned-exp"
        )
        archived_exp = NimbusExperimentFactory.create(is_archived=True, owner=self.user)
        response = self.client.get(reverse("nimbus-ui-home"))
        self.assertEqual(response.status_code, 200)

        experiments = list(response.context["experiments"])
        self.assertIn(non_archived_exp, experiments)
        self.assertNotIn(archived_exp, experiments)

    def test_home_view_renders_template(self):
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, owner=self.user
        )
        response = self.client.get(reverse("nimbus-ui-home"))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "nimbus_experiments/home.html")

    def test_draft_or_preview_context_pagination(self):
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, owner=self.user
        )
        preview = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PREVIEW, owner=self.user
        )
        live = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING, owner=self.user
        )

        response = self.client.get(reverse("nimbus-ui-home"))
        self.assertEqual(response.status_code, 200)
        draft_preview_page = response.context["draft_or_preview_page"].object_list
        self.assertIn(draft, draft_preview_page)
        self.assertIn(preview, draft_preview_page)
        self.assertNotIn(live, draft_preview_page)

    def test_draft_or_preview_pagination_respects_page_size(self):
        for _ in range(7):
            NimbusExperimentFactory.create_with_lifecycle(
                NimbusExperimentFactory.Lifecycles.CREATED, owner=self.user
            )

        response = self.client.get(reverse("nimbus-ui-home") + "?draft_page=1")
        page = response.context["draft_or_preview_page"]
        self.assertEqual(page.number, 1)
        self.assertEqual(page.paginator.per_page, 5)
        self.assertEqual(len(page.object_list), 5)

        response = self.client.get(reverse("nimbus-ui-home") + "?draft_page=2")
        page2 = response.context["draft_or_preview_page"]
        self.assertEqual(page2.number, 2)
        self.assertEqual(len(page2.object_list), 2)

    def test_ready_for_attention_context_pagination(self):
        in_review = NimbusExperimentFactory.create(
            owner=self.user,
            status=NimbusExperiment.Status.DRAFT,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            slug="review-exp",
        )
        missing_takeaways = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            owner=self.user,
            slug="missing-takeaways-exp",
            conclusion_recommendations=[],
            takeaways_summary="",
        )
        should_end_enrollment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            owner=self.user,
            proposed_enrollment=1,
            start_date=datetime.date.today() - datetime.timedelta(days=2),
            slug="end-enrollment-exp",
        )
        overdue_end = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            owner=self.user,
            proposed_duration=10,
            start_date=datetime.date.today() - datetime.timedelta(days=10),
            slug="overdue-exp",
        )
        complete_exp = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            owner=self.user,
            slug="complete-exp",
            status=NimbusExperiment.Status.COMPLETE,
            conclusion_recommendations=["RERUN", "STOP"],
            takeaways_summary="",
        )
        complete_exp2 = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            owner=self.user,
            slug="complete-exp2",
            status=NimbusExperiment.Status.COMPLETE,
            takeaways_summary="takeaway",
        )
        draft_exp = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, owner=self.user, slug="draft-exp"
        )

        response = self.client.get(reverse("nimbus-ui-home"))
        self.assertEqual(response.status_code, 200)

        attention_page = response.context["ready_for_attention_page"].object_list

        self.assertIn(in_review, attention_page)
        self.assertIn(missing_takeaways, attention_page)
        self.assertIn(should_end_enrollment, attention_page)
        self.assertIn(overdue_end, attention_page)
        self.assertNotIn(complete_exp, attention_page)
        self.assertNotIn(complete_exp2, attention_page)
        self.assertNotIn(draft_exp, attention_page)

    def test_all_my_experiments_context_pagination(self):
        owned = [
            NimbusExperimentFactory.create_with_lifecycle(
                NimbusExperimentFactory.Lifecycles.CREATED,
                owner=self.user,
                slug=f"owned-{i}",
            )
            for i in range(10)
        ]

        other_user = UserFactory.create()
        subscribed = [
            NimbusExperimentFactory.create_with_lifecycle(
                NimbusExperimentFactory.Lifecycles.PREVIEW,
                owner=other_user,
                slug=f"subscribed-{i}",
            )
            for i in range(10)
        ]
        for exp in subscribed:
            exp.subscribers.add(self.user)

        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING, slug="unrelated-exp"
        )

        response = self.client.get(reverse("nimbus-ui-home"))
        self.assertEqual(response.status_code, 200)

        all_my_experiments_page = response.context["all_my_experiments_page"].object_list

        for exp in owned + subscribed:
            self.assertIn(exp, all_my_experiments_page)

        self.assertFalse(
            any(exp.slug == "unrelated-exp" for exp in all_my_experiments_page)
        )
        self.assertLessEqual(len(all_my_experiments_page), 25)

    def test_my_deliveries_filter_options_all_deliveries_default(self):
        owned = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, owner=self.user, slug="owned-exp"
        )
        other_user = UserFactory.create()
        subscribed = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PREVIEW,
            owner=other_user,
            slug="subscribed-exp",
        )
        subscribed.subscribers.add(self.user)
        unrelated = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            slug="unrelated-exp",
        )
        response = self.client.get(reverse("nimbus-ui-home"))
        experiments = list(response.context["all_my_experiments_page"].object_list)
        self.assertIn(owned, experiments)
        self.assertIn(subscribed, experiments)
        self.assertNotIn(unrelated, experiments)

    def test_my_deliveries_filter_options_all_deliveries(self):
        subscribed_feature = NimbusFeatureConfigFactory.create(
            slug="feature-subscribe", name="Feature Subscribe"
        )
        subscribed_feature.subscribers.add(self.user)
        owned = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, owner=self.user, slug="owned-exp"
        )
        other_user = UserFactory.create()
        subscribed = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PREVIEW,
            owner=other_user,
            slug="subscribed-exp",
        )
        subscribed.subscribers.add(self.user)
        unrelated = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            slug="unrelated-exp",
        )
        subscribed_feature_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, slug="feature-subscribe-exp"
        )
        subscribed_feature_experiment.feature_configs.add(subscribed_feature)

        response = self.client.get(
            f"{reverse('nimbus-ui-home')}?my_deliveries_status={MyDeliveriesChoices.ALL}"
        )
        experiments = list(response.context["all_my_experiments_page"].object_list)
        self.assertIn(owned, experiments)
        self.assertIn(subscribed, experiments)
        self.assertIn(subscribed_feature_experiment, experiments)
        self.assertNotIn(unrelated, experiments)

    def test_my_deliveries_filter_options_subscribed(self):
        other_user = UserFactory.create()
        subscribed = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PREVIEW,
            owner=other_user,
            slug="subscribed-exp",
        )
        subscribed.subscribers.add(self.user)

        unrelated = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            slug="unrelated-exp",
        )

        response = self.client.get(
            f"{reverse('nimbus-ui-home')}?my_deliveries_status={MyDeliveriesChoices.SUBSCRIBED}"
        )
        experiments = list(response.context["all_my_experiments_page"].object_list)
        self.assertIn(subscribed, experiments)
        self.assertNotIn(unrelated, experiments)

    def test_my_deliveries_filter_options_owned(self):
        owned = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, owner=self.user, slug="owned-exp"
        )

        unrelated = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            slug="unrelated-exp",
        )
        response = response = self.client.get(
            f"{reverse('nimbus-ui-home')}?my_deliveries_status={MyDeliveriesChoices.OWNED}"
        )
        experiments = list(response.context["all_my_experiments_page"].object_list)
        self.assertIn(owned, experiments)
        self.assertNotIn(unrelated, experiments)

    def test_my_deliveries_filter_options_feature_subscribed_option(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="feature-subscribe", name="Feature Subscribe"
        )
        feature.subscribers.add(self.user)

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, slug="test-exp"
        )
        experiment.feature_configs.add(feature)

        unrelated = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            slug="unrelated-exp",
        )
        response = self.client.get(
            f"{reverse('nimbus-ui-home')}?my_deliveries_status={MyDeliveriesChoices.FEATURE_SUBSCRIBED.value}"
        )
        experiments = list(response.context["all_my_experiments_page"].object_list)
        self.assertIn(experiment, experiments)
        self.assertNotIn(unrelated, experiments)

    def test_sorting_and_pagination_preserved(self):
        names = ["Charlie", "Alpha", "Foxtrot", "Bravo", "Echo", "Delta"]
        for name in names:
            NimbusExperimentFactory.create(owner=self.user, name=name)

        response = self.client.get(
            f"{reverse('nimbus-ui-home')}?sort=name&my_deliveries_page=1"
        )
        self.assertEqual(response.status_code, 200)
        page1_names = [
            e.name for e in response.context["all_my_experiments_page"].object_list
        ]
        self.assertEqual(page1_names, sorted(names)[:6])

    @parameterized.expand(
        [
            (
                {
                    "is_firefox_labs_opt_in": True,
                    "firefox_labs_title": "title",
                    "firefox_labs_description": "description",
                    "firefox_labs_group": (
                        NimbusExperiment.FirefoxLabs.Groups.CUSTOMIZE_BROWSING
                    ),
                },
                NimbusConstants.HomeTypeChoices.LABS.label,
            ),
            (
                {"is_rollout": True},
                NimbusConstants.HomeTypeChoices.ROLLOUT.label,
            ),
            (
                {},
                NimbusConstants.HomeTypeChoices.EXPERIMENT.label,
            ),
        ]
    )
    def test_home_type_display_returns_only_emoji(
        self, experiment_kwargs, expected_label
    ):
        experiment = NimbusExperimentFactory.create(owner=self.user, **experiment_kwargs)
        self.assertEqual(experiment.home_type_choice, expected_label)

    @parameterized.expand(
        [
            (
                {
                    "is_firefox_labs_opt_in": True,
                    "firefox_labs_title": "title",
                    "firefox_labs_description": "description",
                    "firefox_labs_group": (
                        NimbusExperiment.FirefoxLabs.Groups.CUSTOMIZE_BROWSING
                    ),
                },
                NimbusConstants.HomeTypeChoices.LABS,
            ),
            (
                {"is_rollout": True},
                NimbusConstants.HomeTypeChoices.ROLLOUT,
            ),
            (
                {},
                NimbusConstants.HomeTypeChoices.EXPERIMENT,
            ),
        ]
    )
    def test_type_icon_info_returns_icon_for_type(self, experiment_kwargs, home_type):
        experiment = NimbusExperimentFactory.create(owner=self.user, **experiment_kwargs)
        self.assertEqual(experiment.type_icon_info, TYPE_ICON_MAP[home_type])


class TestSlugRedirectToSummary(AuthTestCase):
    def test_slug_with_trailing_slash_redirects_to_summary(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )
        url = reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug}).replace(
            "summary/", ""
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url,
            reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug}),
        )

    def test_slug_without_trailing_slash_redirects_to_summary(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )
        url = reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug}).replace(
            "/summary/", ""
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url,
            reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug}),
        )


class TestNimbusFeaturesView(AuthTestCase):
    def setUp(self):
        super().setUp()
        self.features = {
            "feature-desktop": NimbusExperiment.Application.DESKTOP,
            "feature-mobile": NimbusExperiment.Application.IOS,
            "feature-web": NimbusExperiment.Application.EXPERIMENTER,
        }
        self.feature_configs = {}
        for item, value in self.features.items():
            self.feature_configs[item] = NimbusFeatureConfigFactory.create(
                slug=item, name=item.replace("-", " "), application=value
            )

    def test_features_view_renders_template(self):
        response = self.client.get(reverse("nimbus-ui-features"))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "nimbus_experiments/features.html")
        self.assertIn("create_form", response.context)

    def test_features_view_dropdown_loads_correct_default(self):
        response = self.client.get(reverse("nimbus-ui-features"))
        self.assertEqual(response.status_code, 200)

        form = response.context["form"]
        self.assertTrue(form.fields["application"])
        self.assertEqual(form.fields["application"].initial, "")
        self.assertTrue(form.fields["feature_configs"])
        self.assertEqual(form.fields["feature_configs"].initial, "")

    @parameterized.expand(
        [
            (NimbusExperiment.Application.DESKTOP, "feature-desktop"),
            (NimbusExperiment.Application.IOS, "feature-mobile"),
            (NimbusExperiment.Application.EXPERIMENTER, "feature-web"),
        ]
    )
    def test_features_view_dropdown_loads_correct_fields_on_request(
        self, application, feature_config
    ):
        feature_id = NimbusFeatureConfig.objects.values_list("pk", flat=True).get(
            slug=feature_config
        )
        url = reverse("nimbus-ui-features")
        response = self.client.get(
            f"{url}?application={application.value}&feature_configs={feature_id}"
        )

        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        self.assertTrue(form.fields["application"])
        self.assertEqual(form["application"].value(), application)
        self.assertEqual(form["feature_configs"].value(), str(feature_id))

    def test_features_view_multiapplication_loads_in_feature_config(self):
        applications = [
            NimbusExperiment.Application.DESKTOP,
            NimbusExperiment.Application.IOS,
        ]
        feature_config_multi = NimbusFeatureConfigFactory.create(
            slug="feature-multi",
            name="Multi Feature",
            application=applications,
        )

        url = reverse("nimbus-ui-features")
        response = self.client.get(
            f"{url}?application={applications[1].value}&feature_configs={feature_config_multi.id}"
        )

        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        self.assertTrue(form.fields["application"])
        self.assertEqual(form["application"].value(), applications[1].value)
        self.assertEqual(form["feature_configs"].value(), str(feature_config_multi.id))

    def test_features_view_pagination(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config = self.feature_configs["feature-desktop"]
        feature_config.schemas.all().delete()

        for num in range(6):
            version = NimbusFeatureVersion.objects.create(
                major=120 + num, minor=0, patch=0
            )
            NimbusVersionedSchemaFactory.create(
                feature_config=feature_config,
                version=version,
                schema=f'{{"field": "value{num}"}}',
            )

        for num in range(6):
            NimbusExperimentFactory.create(
                name=f"Experiment {num}",
                application=application,
                feature_configs=[feature_config],
                qa_status=NimbusExperiment.QAStatus.GREEN,
            )

        response_page_1 = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": application.value,
                "feature_configs": feature_config.id,
            },
        )
        self.assertEqual(response_page_1.status_code, 200)
        self.assertEqual(len(response_page_1.context["experiments_delivered"]), 5)
        self.assertEqual(len(response_page_1.context["experiments_with_qa_status"]), 5)

        self.assertEqual(len(response_page_1.context["feature_schemas"]), 5)
        self.assertTrue(response_page_1.context["feature_changes_page_obj"].has_next())

        response_page_2 = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": application.value,
                "feature_configs": feature_config.id,
                "feature_changes": 2,
            },
        )
        self.assertEqual(response_page_2.status_code, 200)
        self.assertEqual(len(response_page_2.context["feature_schemas"]), 1)

    @parameterized.expand(
        [
            (NimbusExperiment.Application.DESKTOP, "feature-desktop"),
            (NimbusExperiment.Application.IOS, "feature-mobile"),
            (NimbusExperiment.Application.EXPERIMENTER, "feature-web"),
        ]
    )
    def test_features_view_renders_table_with_correct_elements(
        self, application, feature_config
    ):
        experiment = f"Experiment {feature_config.replace('-', ' ')}"
        NimbusExperimentFactory.create(
            name=experiment,
            application=application,
            feature_configs=[self.feature_configs[feature_config]],
        )

        feature_id = self.feature_configs[feature_config].id
        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": application.value,
                "feature_configs": feature_id,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "deliveries-table")
        self.assertContains(response, "qa-info-table")
        self.assertContains(response, "feature-changes-table")
        self.assertContains(response, experiment)

    def test_features_view_deliveries_table_can_sort_by_recipe_name(self):
        experiment1 = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[self.feature_configs["feature-desktop"]],
            name="A Experiment",
        )
        experiment2 = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[self.feature_configs["feature-desktop"]],
            name="B Experiment",
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "sort": FeaturesPageSortChoices.Deliveries.NAME_UP,
                "application": NimbusExperiment.Application.DESKTOP.value,
                "feature_configs": self.feature_configs["feature-desktop"].id,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments_delivered"]],
            [experiment1.slug, experiment2.slug],
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "sort": FeaturesPageSortChoices.Deliveries.NAME_DOWN,
                "application": NimbusExperiment.Application.DESKTOP.value,
                "feature_configs": self.feature_configs["feature-desktop"].id,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments_delivered"]],
            [experiment2.slug, experiment1.slug],
        )

    def test_features_view_deliveries_table_can_sort_by_qa_run_date(self):
        experiment1 = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[self.feature_configs["feature-desktop"]],
            qa_run_date=datetime.date(2024, 1, 1),
        )
        experiment2 = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[self.feature_configs["feature-desktop"]],
            qa_run_date=datetime.date(2024, 1, 2),
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "sort": FeaturesPageSortChoices.QARuns.DATE_UP,
                "application": NimbusExperiment.Application.DESKTOP.value,
                "feature_configs": self.feature_configs["feature-desktop"].id,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments_delivered"]],
            [experiment1.slug, experiment2.slug],
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "sort": FeaturesPageSortChoices.QARuns.DATE_DOWN,
                "application": NimbusExperiment.Application.DESKTOP.value,
                "feature_configs": self.feature_configs["feature-desktop"].id,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments_delivered"]],
            [experiment2.slug, experiment1.slug],
        )

    def test_features_view_deliveries_table_can_sort_by_date(self):
        experiment1 = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle=NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[self.feature_configs["feature-desktop"]],
            start_date=datetime.date(2024, 1, 1),
        )
        experiment2 = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle=NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[self.feature_configs["feature-desktop"]],
            start_date=datetime.date(2024, 1, 2),
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "sort": FeaturesPageSortChoices.Deliveries.DATE_UP,
                "application": NimbusExperiment.Application.DESKTOP.value,
                "feature_configs": self.feature_configs["feature-desktop"].id,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments_delivered"]],
            [experiment1.slug, experiment2.slug],
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "sort": FeaturesPageSortChoices.Deliveries.DATE_DOWN,
                "application": NimbusExperiment.Application.DESKTOP.value,
                "feature_configs": self.feature_configs["feature-desktop"].id,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments_delivered"]],
            [experiment2.slug, experiment1.slug],
        )

    def test_features_view_deliveries_table_can_sort_by_experiment_type(self):
        experiment1 = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[self.feature_configs["feature-desktop"]],
            is_rollout=False,
        )
        experiment2 = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[self.feature_configs["feature-desktop"]],
            is_rollout=True,
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "sort": FeaturesPageSortChoices.Deliveries.TYPE_UP,
                "application": NimbusExperiment.Application.DESKTOP.value,
                "feature_configs": self.feature_configs["feature-desktop"].id,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments_delivered"]],
            [experiment1.slug, experiment2.slug],
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "sort": FeaturesPageSortChoices.Deliveries.TYPE_DOWN,
                "application": NimbusExperiment.Application.DESKTOP.value,
                "feature_configs": self.feature_configs["feature-desktop"].id,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments_delivered"]],
            [experiment2.slug, experiment1.slug],
        )

    def test_features_view_deliveries_table_can_sort_by_experiment_channel(self):
        experiment1 = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[self.feature_configs["feature-desktop"]],
            status=NimbusExperiment.Status.LIVE,
            channels=[NimbusExperiment.Channel.BETA],
            channel=NimbusExperiment.Channel.NO_CHANNEL,
        )
        experiment2 = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[self.feature_configs["feature-desktop"]],
            status=NimbusExperiment.Status.LIVE,
            channels=[NimbusExperiment.Channel.RELEASE],
            channel=NimbusExperiment.Channel.NO_CHANNEL,
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "sort": FeaturesPageSortChoices.Deliveries.CHANNEL_UP,
                "application": NimbusExperiment.Application.DESKTOP.value,
                "feature_configs": self.feature_configs["feature-desktop"].id,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments_delivered"]],
            [experiment1.slug, experiment2.slug],
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "sort": FeaturesPageSortChoices.Deliveries.CHANNEL_DOWN,
                "application": NimbusExperiment.Application.DESKTOP.value,
                "feature_configs": self.feature_configs["feature-desktop"].id,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments_delivered"]],
            [experiment2.slug, experiment1.slug],
        )

    def test_features_view_deliveries_table_can_sort_by_versions(self):
        experiment1 = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[self.feature_configs["feature-desktop"]],
            status=NimbusExperiment.Status.LIVE,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_100,
        )
        experiment2 = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[self.feature_configs["feature-desktop"]],
            status=NimbusExperiment.Status.LIVE,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_101,
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "sort": FeaturesPageSortChoices.Deliveries.VERSIONS_UP,
                "application": NimbusExperiment.Application.DESKTOP.value,
                "feature_configs": self.feature_configs["feature-desktop"].id,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments_delivered"]],
            [experiment1.slug, experiment2.slug],
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "sort": FeaturesPageSortChoices.Deliveries.VERSIONS_DOWN,
                "application": NimbusExperiment.Application.DESKTOP.value,
                "feature_configs": self.feature_configs["feature-desktop"].id,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments_delivered"]],
            [experiment2.slug, experiment1.slug],
        )

    def test_features_view_deliveries_table_can_sort_by_total_clients(self):
        experiment1 = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[self.feature_configs["feature-desktop"]],
            total_enrolled_clients=1500,
        )
        experiment2 = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[self.feature_configs["feature-desktop"]],
            total_enrolled_clients=200000,
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "sort": FeaturesPageSortChoices.Deliveries.SIZE_UP,
                "application": NimbusExperiment.Application.DESKTOP.value,
                "feature_configs": self.feature_configs["feature-desktop"].id,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments_delivered"]],
            [experiment1.slug, experiment2.slug],
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "sort": FeaturesPageSortChoices.Deliveries.SIZE_DOWN,
                "application": NimbusExperiment.Application.DESKTOP.value,
                "feature_configs": self.feature_configs["feature-desktop"].id,
            },
        )

        self.assertEqual(
            [e.slug for e in response.context["experiments_delivered"]],
            [experiment2.slug, experiment1.slug],
        )

    def test_features_view_gets_feature_schemas_with_diffs(self):
        application = NimbusExperiment.Application.DESKTOP

        version_123 = NimbusFeatureVersion.objects.create(major=123, minor=0, patch=0)
        version_122 = NimbusFeatureVersion.objects.create(major=122, minor=0, patch=0)
        version_121 = NimbusFeatureVersion.objects.create(major=121, minor=0, patch=0)
        version_120 = NimbusFeatureVersion.objects.create(major=120, minor=0, patch=0)

        schema_123 = '{"field1": "value1", "field2": "value2", "field3": "value3"}'
        schema_122 = '{"field1": "value1", "field2": "changed", "field3": "value3"}'
        schema_121 = '{"field1": "value1", "field2": "changed"}'
        schema_120 = '{"field1": "value1"}'

        feature_config = NimbusFeatureConfigFactory.create(
            application=application,
            slug="test-feature-diffs",
        )

        feature_config.schemas.all().delete()

        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_120,
            schema=schema_120,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_121,
            schema=schema_121,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_122,
            schema=schema_122,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_123,
            schema=schema_123,
        )

        NimbusExperimentFactory.create(
            name="Experiment with Feature",
            application=application,
            feature_configs=[feature_config],
            qa_status=NimbusExperiment.QAStatus.GREEN,
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": application.value,
                "feature_configs": feature_config.id,
            },
        )

        self.assertEqual(response.status_code, 200)
        feature_schemas = response.context["feature_schemas"]

        self.assertEqual(len(feature_schemas), 4)

        self.assertEqual(feature_schemas[0]["current_json"], schema_123)
        self.assertEqual(feature_schemas[0]["previous_json"], schema_122)

        self.assertEqual(feature_schemas[1]["current_json"], schema_122)
        self.assertEqual(feature_schemas[1]["previous_json"], schema_121)

        self.assertEqual(feature_schemas[2]["current_json"], schema_121)
        self.assertEqual(feature_schemas[2]["previous_json"], schema_120)

        self.assertEqual(feature_schemas[3]["current_json"], schema_120)
        self.assertEqual(feature_schemas[3]["previous_json"], '"{}"')

    def test_features_view_handles_null_schema(self):
        application = NimbusExperiment.Application.DESKTOP

        version_122 = NimbusFeatureVersion.objects.create(major=122, minor=0, patch=0)
        version_121 = NimbusFeatureVersion.objects.create(major=121, minor=0, patch=0)

        schema_122 = '{"field1": "value1"}'

        feature_config = NimbusFeatureConfigFactory.create(
            application=application,
            slug="test-feature-null-schema",
        )

        feature_config.schemas.all().delete()

        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_121,
            schema=None,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_122,
            schema=schema_122,
        )

        NimbusExperimentFactory.create(
            name="Experiment with Null Schema Feature",
            application=application,
            feature_configs=[feature_config],
            qa_status=NimbusExperiment.QAStatus.GREEN,
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": application.value,
                "feature_configs": feature_config.id,
            },
        )

        self.assertEqual(response.status_code, 200)
        feature_schemas = response.context["feature_schemas"]

        self.assertEqual(len(feature_schemas), 2)
        self.assertEqual(feature_schemas[0]["current_json"], schema_122)
        self.assertEqual(feature_schemas[0]["previous_json"], '"{}"')
        self.assertEqual(feature_schemas[1]["current_json"], '"{}"')
        self.assertEqual(feature_schemas[1]["previous_json"], '"{}"')

    def test_features_view_handles_unparseable_schema(self):
        application = NimbusExperiment.Application.DESKTOP

        version_122 = NimbusFeatureVersion.objects.create(major=122, minor=0, patch=0)
        version_121 = NimbusFeatureVersion.objects.create(major=121, minor=0, patch=0)

        schema_122 = '{"field1": "value1"}'

        feature_config = NimbusFeatureConfigFactory.create(
            application=application,
            slug="test-feature-invalid-schema",
        )

        feature_config.schemas.all().delete()

        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_121,
            schema="not valid json",
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_122,
            schema=schema_122,
        )

        NimbusExperimentFactory.create(
            name="Experiment with Invalid Schema Feature",
            application=application,
            feature_configs=[feature_config],
            qa_status=NimbusExperiment.QAStatus.GREEN,
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": application.value,
                "feature_configs": feature_config.id,
            },
        )

        self.assertEqual(response.status_code, 200)
        feature_schemas = response.context["feature_schemas"]

        self.assertEqual(len(feature_schemas), 2)
        self.assertEqual(feature_schemas[0]["current_json"], schema_122)
        self.assertEqual(feature_schemas[0]["previous_json"], '"{}"')
        self.assertEqual(feature_schemas[1]["current_json"], '"{}"')
        self.assertEqual(feature_schemas[1]["previous_json"], '"{}"')

    def test_features_view_feature_changes_loads_feature_versions(self):
        application = NimbusExperiment.Application.DESKTOP

        version_121 = NimbusFeatureVersion.objects.create(major=121, minor=0, patch=0)
        version_120 = NimbusFeatureVersion.objects.create(major=120, minor=0, patch=0)

        schema_121 = '{"field1": "value2"}'
        schema_120 = '{"field1": "value1"}'

        feature_config = NimbusFeatureConfigFactory.create(
            application=application,
            slug="test-feature-diffs",
        )

        feature_config.schemas.all().delete()

        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_120,
            schema=schema_120,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_121,
            schema=schema_121,
        )

        NimbusExperimentFactory.create(
            name="Experiment with Feature",
            application=application,
            feature_configs=[feature_config],
            qa_status=NimbusExperiment.QAStatus.GREEN,
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": application.value,
                "feature_configs": feature_config.id,
            },
        )

        self.assertEqual(response.status_code, 200)
        feature_schemas = response.context["feature_schemas"]

        self.assertEqual(len(feature_schemas), 2)

        self.assertEqual(feature_schemas[0]["schema"].version, version_121)
        self.assertEqual(feature_schemas[1]["schema"].version, version_120)

    def test_features_view_feature_changes_loads_feature_change_labels(self):
        application = NimbusExperiment.Application.DESKTOP

        version_124 = NimbusFeatureVersion.objects.create(major=124, minor=0, patch=0)
        version_123 = NimbusFeatureVersion.objects.create(major=123, minor=0, patch=0)
        version_122 = NimbusFeatureVersion.objects.create(major=122, minor=0, patch=0)
        version_121 = NimbusFeatureVersion.objects.create(major=121, minor=0, patch=0)
        version_120 = NimbusFeatureVersion.objects.create(major=120, minor=0, patch=0)

        # Start with a base schema
        base = '{"field1": "value1", "field2": "value2", "field3": "value3"}'

        # No Changes: identical to base
        schema_120 = base
        schema_121 = base

        # 2 fields changed
        schema_122 = '{"field1": "changed1", "field2": "changed2", "field3": "value3"}'

        # 5 new fields added to schema_122
        schema_123 = (
            '{"field1": "changed1", "field2": "changed2", "field3": "value3", '
            '"new1": 1, "new2": 2, "new3": 3, "new4": 4, "new5": 5}'
        )

        # 12 more fields added to schema_123
        schema_124 = (
            '{"field1": "changed1", "field2": "changed2", "field3": "value3", '
            '"new1": 1, "new2": 2, "new3": 3, "new4": 4, "new5": 5, '
            '"large1": 1, "large2": 2, "large3": 3, "large4": 4, "large5": 5, '
            '"large6": 6, "large7": 7, "large8": 8, "large9": 9, "large10": 10, '
            '"large11": 11, "large12": 12}'
        )

        feature_config = NimbusFeatureConfigFactory.create(
            application=application,
            slug="test-feature-change-labels",
        )

        feature_config.schemas.all().delete()

        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_120,
            schema=schema_120,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_121,
            schema=schema_121,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_122,
            schema=schema_122,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_123,
            schema=schema_123,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_124,
            schema=schema_124,
        )

        NimbusExperimentFactory.create(
            name="Experiment with Feature",
            application=application,
            feature_configs=[feature_config],
            qa_status=NimbusExperiment.QAStatus.GREEN,
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": application.value,
                "feature_configs": feature_config.id,
            },
        )

        self.assertEqual(response.status_code, 200)
        feature_schemas = response.context["feature_schemas"]

        self.assertEqual(len(feature_schemas), 5)

        # Start at version 124
        self.assertEqual(feature_schemas[0]["size_label"], "Large")
        self.assertEqual(feature_schemas[1]["size_label"], "Medium")
        self.assertEqual(feature_schemas[2]["size_label"], "Small")
        self.assertEqual(feature_schemas[3]["size_label"], "No Changes")
        self.assertEqual(feature_schemas[4]["size_label"], "First Version")

    def test_features_view_can_sort_feature_changes_by_version(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config = self.feature_configs["feature-desktop"]
        feature_config.schemas.all().delete()

        NimbusExperimentFactory.create(
            application=application,
            feature_configs=[feature_config],
        )

        version_125 = NimbusFeatureVersion.objects.create(major=125, minor=0, patch=0)
        version_123 = NimbusFeatureVersion.objects.create(major=123, minor=0, patch=0)
        version_121 = NimbusFeatureVersion.objects.create(major=121, minor=0, patch=0)

        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_121,
            schema='{"field": "v121"}',
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_123,
            schema='{"field": "v123"}',
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_125,
            schema='{"field": "v125"}',
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": application.value,
                "feature_configs": feature_config.id,
                "sort": "change_version",
            },
        )

        self.assertEqual(response.status_code, 200)
        feature_schemas = response.context["feature_schemas"]

        self.assertEqual(
            feature_schemas[0]["schema"].version.major,
            121,
        )
        self.assertEqual(
            feature_schemas[1]["schema"].version.major,
            123,
        )
        self.assertEqual(
            feature_schemas[2]["schema"].version.major,
            125,
        )

    def test_features_view_can_sort_feature_changes_by_version_descending(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config = self.feature_configs["feature-desktop"]
        feature_config.schemas.all().delete()

        NimbusExperimentFactory.create(
            application=application,
            feature_configs=[feature_config],
        )

        version_125 = NimbusFeatureVersion.objects.create(major=125, minor=0, patch=0)
        version_123 = NimbusFeatureVersion.objects.create(major=123, minor=0, patch=0)
        version_121 = NimbusFeatureVersion.objects.create(major=121, minor=0, patch=0)

        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_121,
            schema='{"field": "v121"}',
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_123,
            schema='{"field": "v123"}',
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_125,
            schema='{"field": "v125"}',
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": application.value,
                "feature_configs": feature_config.id,
                "sort": "-change_version",
            },
        )

        self.assertEqual(response.status_code, 200)
        feature_schemas = response.context["feature_schemas"]

        self.assertEqual(
            feature_schemas[0]["schema"].version.major,
            125,
        )
        self.assertEqual(
            feature_schemas[1]["schema"].version.major,
            123,
        )
        self.assertEqual(
            feature_schemas[2]["schema"].version.major,
            121,
        )

    def test_features_view_can_sort_feature_changes_by_size(self):
        application = NimbusExperiment.Application.DESKTOP

        version_124 = NimbusFeatureVersion.objects.create(major=124, minor=0, patch=0)
        version_123 = NimbusFeatureVersion.objects.create(major=123, minor=0, patch=0)
        version_122 = NimbusFeatureVersion.objects.create(major=122, minor=0, patch=0)
        version_121 = NimbusFeatureVersion.objects.create(major=121, minor=0, patch=0)
        version_120 = NimbusFeatureVersion.objects.create(major=120, minor=0, patch=0)

        base = '{"field1": "value1", "field2": "value2", "field3": "value3"}'
        schema_120 = base
        schema_121 = base
        schema_122 = '{"field1": "changed1", "field2": "changed2", "field3": "value3"}'
        schema_123 = (
            '{"field1": "changed1", "field2": "changed2", "field3": "value3", '
            '"new1": 1, "new2": 2, "new3": 3, "new4": 4, "new5": 5}'
        )
        schema_124 = (
            '{"field1": "changed1", "field2": "changed2", "field3": "value3", '
            '"new1": 1, "new2": 2, "new3": 3, "new4": 4, "new5": 5, '
            '"large1": 1, "large2": 2, "large3": 3, "large4": 4, "large5": 5, '
            '"large6": 6, "large7": 7, "large8": 8, "large9": 9, "large10": 10, '
            '"large11": 11, "large12": 12}'
        )

        feature_config = NimbusFeatureConfigFactory.create(
            application=application,
            slug="test-feature-change-labels",
        )

        feature_config.schemas.all().delete()

        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_120,
            schema=schema_120,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_121,
            schema=schema_121,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_122,
            schema=schema_122,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_123,
            schema=schema_123,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_124,
            schema=schema_124,
        )

        NimbusExperimentFactory.create(
            name="Experiment with Feature",
            application=application,
            feature_configs=[feature_config],
            qa_status=NimbusExperiment.QAStatus.GREEN,
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": application.value,
                "feature_configs": feature_config.id,
                "sort": "change_size",
            },
        )

        self.assertEqual(response.status_code, 200)
        feature_schemas = response.context["feature_schemas"]

        self.assertEqual(feature_schemas[4]["size_label"], "Large")
        self.assertEqual(feature_schemas[3]["size_label"], "Medium")
        self.assertEqual(feature_schemas[2]["size_label"], "Small")
        self.assertEqual(feature_schemas[1]["size_label"], "First Version")
        self.assertEqual(feature_schemas[0]["size_label"], "No Changes")

    def test_features_view_can_sort_feature_changes_by_size_descending(self):
        application = NimbusExperiment.Application.DESKTOP

        version_124 = NimbusFeatureVersion.objects.create(major=124, minor=0, patch=0)
        version_123 = NimbusFeatureVersion.objects.create(major=123, minor=0, patch=0)
        version_122 = NimbusFeatureVersion.objects.create(major=122, minor=0, patch=0)
        version_121 = NimbusFeatureVersion.objects.create(major=121, minor=0, patch=0)
        version_120 = NimbusFeatureVersion.objects.create(major=120, minor=0, patch=0)

        base = '{"field1": "value1", "field2": "value2", "field3": "value3"}'
        schema_120 = base
        schema_121 = base
        schema_122 = '{"field1": "changed1", "field2": "changed2", "field3": "value3"}'
        schema_123 = (
            '{"field1": "changed1", "field2": "changed2", "field3": "value3", '
            '"new1": 1, "new2": 2, "new3": 3, "new4": 4, "new5": 5}'
        )
        schema_124 = (
            '{"field1": "changed1", "field2": "changed2", "field3": "value3", '
            '"new1": 1, "new2": 2, "new3": 3, "new4": 4, "new5": 5, '
            '"large1": 1, "large2": 2, "large3": 3, "large4": 4, "large5": 5, '
            '"large6": 6, "large7": 7, "large8": 8, "large9": 9, "large10": 10, '
            '"large11": 11, "large12": 12}'
        )

        feature_config = NimbusFeatureConfigFactory.create(
            application=application,
            slug="test-feature-change-labels",
        )

        feature_config.schemas.all().delete()

        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_120,
            schema=schema_120,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_121,
            schema=schema_121,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_122,
            schema=schema_122,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_123,
            schema=schema_123,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_124,
            schema=schema_124,
        )

        NimbusExperimentFactory.create(
            name="Experiment with Feature",
            application=application,
            feature_configs=[feature_config],
            qa_status=NimbusExperiment.QAStatus.GREEN,
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": application.value,
                "feature_configs": feature_config.id,
                "sort": "-change_size",
            },
        )

        self.assertEqual(response.status_code, 200)
        feature_schemas = response.context["feature_schemas"]

        self.assertEqual(feature_schemas[0]["size_label"], "Large")
        self.assertEqual(feature_schemas[1]["size_label"], "Medium")
        self.assertEqual(feature_schemas[2]["size_label"], "Small")
        self.assertEqual(feature_schemas[3]["size_label"], "No Changes")
        self.assertEqual(feature_schemas[4]["size_label"], "First Version")

    def test_features_view_tables_reset_on_new_request_after_loading(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config = NimbusFeatureConfigFactory.create(
            application=application,
            slug="test-feature",
        )

        version_121 = NimbusFeatureVersion.objects.create(major=121, minor=0, patch=0)
        version_120 = NimbusFeatureVersion.objects.create(major=120, minor=0, patch=0)

        base = '{"field1": "value1", "field2": "value2", "field3": "value3"}'
        schema_120 = base
        schema_121 = base

        feature_config.schemas.all().delete()

        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_120,
            schema=schema_120,
        )
        NimbusVersionedSchemaFactory.create(
            feature_config=feature_config,
            version=version_121,
            schema=schema_121,
        )

        NimbusExperimentFactory.create(
            name="Experiment with Feature",
            application=application,
            feature_configs=[feature_config],
            qa_status=NimbusExperiment.QAStatus.GREEN,
        )
        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": application.value,
                "feature_configs": feature_config.id,
            },
        )

        self.assertEqual(response.status_code, 200)
        context = response.context
        self.assertIsNotNone(context["experiments_delivered"])
        self.assertIsNotNone(context["experiments_with_qa_status"])
        self.assertIsNotNone(context["feature_schemas"])

        new_application = NimbusExperiment.Application.IOS
        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": new_application.value,
            },
        )
        self.assertEqual(response.status_code, 200)
        context = response.context
        self.assertEqual(len(context["experiments_delivered"]), 0)
        self.assertEqual(len(context["experiments_with_qa_status"]), 0)
        self.assertEqual(len(context["feature_schemas"]), 0)

    def test_features_view_with_only_application_selected(self):
        application = NimbusExperiment.Application.DESKTOP
        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": application.value,
                "feature_configs": "",
            },
        )

        self.assertEqual(response.status_code, 200)
        context = response.context

        self.assertIsNone(context.get("selected_feature_config"))
        self.assertEqual(len(context["experiments_delivered"]), 0)
        self.assertEqual(len(context["experiments_with_qa_status"]), 0)
        self.assertEqual(len(context["feature_schemas"]), 0)

    def test_features_view_with_invalid_feature_id_does_not_crash_view(self):
        application = NimbusExperiment.Application.DESKTOP
        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": application.value,
                "feature_configs": "99999",
            },
        )

        self.assertEqual(response.status_code, 200)
        context = response.context
        self.assertEqual(len(context["experiments_delivered"]), 0)
        self.assertEqual(len(context["experiments_with_qa_status"]), 0)
        self.assertEqual(len(context["feature_schemas"]), 0)

    def test_features_view_with_mismatched_app_and_feature(self):
        desktop_feature = self.feature_configs["feature-desktop"]
        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": NimbusExperiment.Application.IOS.value,
                "feature_configs": desktop_feature.id,
            },
        )

        self.assertEqual(response.status_code, 200)
        context = response.context
        self.assertIsNone(response.context.get("selected_feature_config"))
        self.assertEqual(len(context["experiments_delivered"]), 0)
        self.assertEqual(len(context["experiments_with_qa_status"]), 0)
        self.assertEqual(len(context["feature_schemas"]), 0)

    def test_features_view_resets_when_nothing_selected(self):
        url = reverse("nimbus-ui-features")
        response = self.client.get(url, {"application": "", "feature_configs": ""})

        self.assertEqual(response.status_code, 200)
        context = response.context

        self.assertEqual(len(context["experiments_delivered"]), 0)
        self.assertEqual(len(context["experiments_with_qa_status"]), 0)
        self.assertEqual(len(context["feature_schemas"]), 0)
        self.assertIsNone(context.get("selected_feature_config"))

    def test_feature_update_subscribers_adds_users(self):
        feature = self.feature_configs["feature-desktop"]
        user1 = UserFactory.create()
        user2 = UserFactory.create()

        self.assertNotIn(user1, feature.subscribers.all())
        self.assertNotIn(user2, feature.subscribers.all())

        response = self.client.post(
            reverse("nimbus-ui-feature-update-subscribers", kwargs={"pk": feature.pk}),
            {"subscribers": [user1.id, user2.id]},
        )

        feature.refresh_from_db()
        self.assertIn(user1, feature.subscribers.all())
        self.assertIn(user2, feature.subscribers.all())
        self.assertEqual(response.status_code, 200)

    def test_feature_update_subscribers_removes_users(self):
        feature = self.feature_configs["feature-desktop"]
        user1 = UserFactory.create()
        user2 = UserFactory.create()
        feature.subscribers.set([user1, user2])

        response = self.client.post(
            reverse("nimbus-ui-feature-update-subscribers", kwargs={"pk": feature.pk}),
            {"subscribers": [user1.id]},
        )

        feature.refresh_from_db()
        self.assertIn(user1, feature.subscribers.all())
        self.assertNotIn(user2, feature.subscribers.all())
        self.assertEqual(response.status_code, 200)

    def test_feature_update_subscribers_clears_all_users(self):
        feature = self.feature_configs["feature-desktop"]
        user1 = UserFactory.create()
        user2 = UserFactory.create()
        feature.subscribers.set([user1, user2])

        response = self.client.post(
            reverse("nimbus-ui-feature-update-subscribers", kwargs={"pk": feature.pk}),
            {"subscribers": []},
        )

        feature.refresh_from_db()
        self.assertEqual(feature.subscribers.count(), 0)
        self.assertEqual(response.status_code, 200)

    def test_qa_runs_table_shows_experiments_with_testrail_urls_when_qa_status_not_set(
        self,
    ):
        feature = self.feature_configs["feature-desktop"]

        experiment_with_urls = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature],
            qa_status=NimbusExperiment.QAStatus.NOT_SET,
            qa_run_test_plan_url="https://testrail.example.com/testplan/1",
            qa_run_testrail_url="https://testrail.example.com/run/1",
        )

        experiment_without_urls = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature],
            qa_status=NimbusExperiment.QAStatus.NOT_SET,
            qa_run_test_plan_url=None,
            qa_run_testrail_url=None,
        )

        experiment_with_status = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature],
            qa_status=NimbusExperiment.QAStatus.GREEN,
            qa_run_test_plan_url=None,
            qa_run_testrail_url=None,
        )

        response = self.client.get(
            reverse("nimbus-ui-features"),
            {
                "application": NimbusExperiment.Application.DESKTOP.value,
                "feature_configs": feature.id,
            },
        )

        self.assertEqual(response.status_code, 200)
        qa_runs = response.context["experiments_with_qa_status"]

        self.assertIn(experiment_with_urls, qa_runs)
        self.assertNotIn(experiment_without_urls, qa_runs)
        self.assertIn(experiment_with_status, qa_runs)

    def _features_url_for(self, slug):
        feature = self.feature_configs[slug]
        url = reverse("nimbus-ui-features")
        return f"{url}?application={feature.application}&feature_configs={feature.pk}"

    @patch("experimenter.jetstream.client.get_featmon_slugs")
    def test_monitoring_card_shows_dashboard_and_info_when_monitored(self, mock_slugs):
        mock_slugs.return_value = frozenset({"feature-desktop"})

        response = self.client.get(self._features_url_for("feature-desktop"))

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("Open Grafana Dashboard", content)
        self.assertIn(NimbusUIConstants.FEATURE_MONITORING_DASHBOARD_INFO, content)
        self.assertIn(
            escape(self.feature_configs["feature-desktop"].feature_monitoring_url),
            content,
        )

    @patch("experimenter.jetstream.client.get_featmon_slugs")
    def test_monitoring_card_shows_docs_and_example_when_not_monitored(self, mock_slugs):
        mock_slugs.return_value = frozenset()

        response = self.client.get(self._features_url_for("feature-desktop"))

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("Grafana dashboard not available", content)
        self.assertIn(EXTERNAL_URLS["FEATURE_MONITORING_DOC"], content)
        self.assertIn(EXTERNAL_URLS["METRIC_HUB_FEATMON_CONFIG"], content)
        self.assertIn(escape(EXTERNAL_URLS["FEATURE_MONITORING_EXAMPLE"]), content)
        self.assertIn(escape(NimbusUIConstants.FEATURE_MONITORING_EXAMPLE_TEXT), content)


class TestTagsManageView(AuthTestCase):
    def test_tags_manage_view_renders(self):
        TagFactory.create(name="Tag 1")
        TagFactory.create(name="Tag 2")
        response = self.client.get(reverse("nimbus-ui-tags-manage"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Tag 1")
        self.assertContains(response, "Tag 2")


class TestTagCreateView(AuthTestCase):
    def test_create_tag(self):
        response = self.client.post(reverse("nimbus-ui-tags-create"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Tag.objects.count(), 1)
        self.assertEqual(Tag.objects.first().name, "Tag 1")


class TestTagSaveView(AuthTestCase):
    def test_save_valid_tags(self):
        tag = TagFactory.create(name="Tag 1", color="#ff0000")
        response = self.client.post(
            reverse("nimbus-ui-tags-save"),
            {
                "form-TOTAL_FORMS": "1",
                "form-INITIAL_FORMS": "1",
                "form-MIN_NUM_FORMS": "0",
                "form-MAX_NUM_FORMS": "1000",
                "form-0-id": tag.id,
                "form-0-name": "Updated Tag",
                "form-0-color": "#00ff00",
            },
        )
        self.assertEqual(response.status_code, 200)
        tag.refresh_from_db()
        self.assertEqual(tag.color, "#00ff00")

    def test_save_invalid_tags(self):
        tag = TagFactory.create(name="Tag 1", color="#ff0000")
        response = self.client.post(
            reverse("nimbus-ui-tags-save"),
            {
                "form-TOTAL_FORMS": "1",
                "form-INITIAL_FORMS": "1",
                "form-MIN_NUM_FORMS": "0",
                "form-MAX_NUM_FORMS": "1000",
                "form-0-id": tag.id,
                "form-0-name": "",
                "form-0-color": "#00ff00",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "This field is required.")

    def test_save_duplicate_tags(self):
        TagFactory.create(name="Existing Tag")
        tag = TagFactory.create(name="Tag 1", color="#ff0000")

        response = self.client.post(
            reverse("nimbus-ui-tags-save"),
            {
                "form-TOTAL_FORMS": "1",
                "form-INITIAL_FORMS": "1",
                "form-MIN_NUM_FORMS": "0",
                "form-MAX_NUM_FORMS": "1000",
                "form-0-id": tag.id,
                "form-0-name": "Existing Tag",
                "form-0-color": "#00ff00",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, NimbusUIConstants.ERROR_TAG_DUPLICATE_NAME)


class TestTagAssignView(AuthTestCase):
    url_name = "nimbus-ui-assign-tags"

    def test_post_assigns_tags_to_experiment(self):
        experiment = NimbusExperimentFactory.create()
        tag1 = TagFactory.create(name="Tag 1")
        tag2 = TagFactory.create(name="Tag 2")

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {"tags": [tag1.id, tag2.id]},
        )
        self.assertEqual(response.status_code, 200)
        experiment.refresh_from_db()
        self.assertEqual(set(experiment.tags.all()), {tag1, tag2})

    def test_post_removes_tags_from_experiment(self):
        experiment = NimbusExperimentFactory.create()
        tag1 = TagFactory.create(name="Tag 1")
        tag2 = TagFactory.create(name="Tag 2")
        experiment.tags.add(tag1, tag2)

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {"tags": [tag1.id]},
        )
        self.assertEqual(response.status_code, 200)

        experiment.refresh_from_db()
        self.assertEqual(list(experiment.tags.all()), [tag1])

    def test_post_clears_all_tags_when_none_selected(self):
        experiment = NimbusExperimentFactory.create()
        tag1 = TagFactory.create(name="Tag 1")
        experiment.tags.add(tag1)

        response = self.client.post(
            reverse(self.url_name, kwargs={"slug": experiment.slug}),
            {},
        )
        self.assertEqual(response.status_code, 200)

        experiment.refresh_from_db()
        self.assertEqual(experiment.tags.count(), 0)


class TestGrafanaProxyView(AuthTestCase):
    def _dashboard_url(self, slug):
        return reverse("nimbus-ui-grafana-proxy") + f"?slug={slug}"

    @patch("experimenter.nimbus_ui.views.requests.get")
    def test_proxy_returns_grafana_response(self, mock_get):
        feature = NimbusFeatureConfigFactory.create(
            slug="my-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        mock_get.return_value.status_code = 200
        mock_get.return_value.headers = {"Content-Type": "text/html; charset=utf-8"}
        mock_get.return_value.content = b"<html></html>"

        response = self.client.get(self._dashboard_url(feature.slug))

        self.assertEqual(response.status_code, 200)
        mock_get.assert_called_once()
        call_url = mock_get.call_args[0][0]
        self.assertIn("nimbus-feature-monitoring", call_url)
        call_params = mock_get.call_args[1]["params"]
        self.assertEqual(call_params["var-feature"], "my-feature")
        self.assertEqual(call_params["var-application"], "firefox_desktop")

    @patch(
        "experimenter.nimbus_ui.views.requests.get",
        side_effect=requests.exceptions.ConnectionError("connection refused"),
    )
    def test_proxy_returns_503_when_grafana_unavailable(self, mock_get):
        feature = NimbusFeatureConfigFactory.create(
            slug="my-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        response = self.client.get(self._dashboard_url(feature.slug))

        self.assertEqual(response.status_code, 503)

    def test_proxy_requires_login(self):
        self.client.defaults.pop(settings.OPENIDC_EMAIL_HEADER)
        response = self.client.get(reverse("nimbus-ui-grafana-proxy"))
        self.assertNotEqual(response.status_code, 200)

    @override_settings(GRAFANA_SERVICE_ACCOUNT_TOKEN="test-token")
    @patch("experimenter.nimbus_ui.views.requests.get")
    def test_proxy_sends_service_account_token(self, mock_get):
        feature = NimbusFeatureConfigFactory.create(
            slug="my-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        mock_get.return_value.status_code = 200
        mock_get.return_value.headers = {"Content-Type": "text/html"}
        mock_get.return_value.content = b""

        self.client.get(self._dashboard_url(feature.slug))

        call_headers = mock_get.call_args[1]["headers"]
        self.assertEqual(call_headers["Authorization"], "Bearer test-token")

    def test_proxy_returns_400_when_slug_missing(self):
        response = self.client.get(reverse("nimbus-ui-grafana-proxy"))
        self.assertEqual(response.status_code, 400)

    def test_proxy_returns_404_when_slug_invalid(self):
        response = self.client.get(self._dashboard_url("nonexistent-feature"))
        self.assertEqual(response.status_code, 404)


@mock_nimbus_metrics
class TestAnalysisConfigUpdateView(AuthTestCase):
    def setUp(self):
        super().setUp()
        NimbusMetrics.clear_cache()
        self.addCleanup(NimbusMetrics.clear_cache)
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.HIGHWIND_ANALYSIS.name, value=True
        )
        self.experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            outcomes=[],
            metrics=[],
            segments=[],
        )

    def url(self):
        return reverse(
            "nimbus-ui-update-analysis-config", kwargs={"slug": self.experiment.slug}
        )

    def test_the_card_offers_the_dates_and_the_metrics(self):
        response = self.client.get(self.url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Analysed from")
        self.assertContains(response, "Guardrails")
        self.assertContains(response, "Search metrics")

    def test_the_recorded_dates_are_named_until_overridden(self):
        response = self.client.get(self.url())

        self.assertContains(
            response,
            date_format(self.experiment.start_date, "N j, Y"),
        )

    def test_a_save_on_a_live_experiment_needs_no_review(self):
        publish_status = self.experiment.publish_status
        existing = list(self.experiment.changes.values_list("id", flat=True))

        response = self.client.post(
            self.url(),
            {
                "outcomes": ["search"],
                "metrics": ["uri_count"],
                "segments": [],
                "analysis_end_date": "2026-11-29",
            },
        )

        self.assertEqual(response.status_code, 200)
        experiment = NimbusExperiment.objects.get(slug=self.experiment.slug)
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertEqual(experiment.publish_status, publish_status)
        self.assertEqual(experiment.analysis_end_date, datetime.date(2026, 11, 29))
        self.assertEqual(experiment.outcomes, ["search"])
        self.assertTrue(experiment.changes.exclude(id__in=existing).exists())

    def test_saving_returns_the_card(self):
        response = self.client.post(
            self.url(), {"outcomes": [], "metrics": [], "segments": []}
        )

        self.assertTemplateUsed(response, "nimbus_experiments/analysis_config_card.html")

    def test_the_results_page_carries_the_card(self):
        response = self.client.get(
            reverse("nimbus-ui-highwind-results", kwargs={"slug": self.experiment.slug})
        )

        self.assertContains(response, "Analysis configuration")

    def test_the_results_page_leaves_it_out_until_the_switch(self):
        SiteFlag.objects.filter(name=SiteFlagNameChoices.HIGHWIND_ANALYSIS.name).update(
            value=False
        )

        response = self.client.get(
            reverse("nimbus-ui-highwind-results", kwargs={"slug": self.experiment.slug})
        )

        self.assertNotContains(response, "Analysis configuration")
