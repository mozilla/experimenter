import json

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from parameterized import parameterized

from experimenter.experiments.api.v9.serializers import NimbusExperimentSerializer
from experimenter.experiments.models import NimbusExperiment
from experimenter.experiments.tests.factories import NimbusExperimentFactory
from experimenter.metrics import NimbusMetrics
from experimenter.metrics.tests import mock_nimbus_metrics


@mock_nimbus_metrics
@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
)
class TestNimbusExperimentViewSet(TestCase):
    maxDiff = None
    LIST_VIEW = "nimbus-experiment-rest-v9-list"
    DETAIL_VIEW = "nimbus-experiment-rest-v9-detail"

    def setUp(self):
        super().setUp()
        cache.clear()
        NimbusMetrics.clear_cache()
        self.addCleanup(NimbusMetrics.clear_cache)

    def test_it_lists_the_experiments_highwind_analyses(self):
        expected_slugs = []

        for lifecycle in NimbusExperimentFactory.Lifecycles:
            experiment = NimbusExperimentFactory.create_with_lifecycle(
                lifecycle, slug=lifecycle.name
            )
            if experiment.status in [
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.COMPLETE,
            ]:
                expected_slugs.append(experiment.slug)

        response = self.client.get(reverse(self.LIST_VIEW))

        self.assertEqual(response.status_code, 200)
        returned = [e["slug"] for e in json.loads(response.content)]
        self.assertEqual(sorted(returned), sorted(expected_slugs))

    def test_a_complete_experiment_is_still_served(self):
        # A run can be asked for again long after an experiment ends.
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            slug="finished-last-month",
        )

        response = self.client.get(reverse(self.LIST_VIEW))

        self.assertIn("finished-last-month", response.content.decode())

    @parameterized.expand(
        [
            NimbusExperiment.Application.DESKTOP,
            NimbusExperiment.Application.FENIX,
            NimbusExperiment.Application.IOS,
            NimbusExperiment.Application.MONITOR,
        ]
    )
    def test_it_serves_every_application(self, application):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=application,
            slug=f"an-experiment-on-{application}",
        )

        response = self.client.get(
            reverse(self.DETAIL_VIEW, kwargs={"slug": experiment.slug}),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            NimbusExperimentSerializer(experiment).data, json.loads(response.content)
        )

    def test_a_draft_experiment_is_not_analysed(self):
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, slug="still-a-draft"
        )

        response = self.client.get(reverse(self.LIST_VIEW))

        self.assertNotIn("still-a-draft", response.content.decode())

    def test_it_serves_one_experiment(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            slug="test-v9-detail",
        )

        response = self.client.get(
            reverse(self.DETAIL_VIEW, kwargs={"slug": experiment.slug}),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            NimbusExperimentSerializer(experiment).data, json.loads(response.content)
        )
