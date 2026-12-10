import datetime
import json
from typing import Any

from django.conf import settings
from django.test import TestCase
from parameterized import parameterized

from experimenter.base.tests.factories import LocaleFactory
from experimenter.experiments.api.v9.serializers import NimbusExperimentSerializer
from experimenter.experiments.models import NimbusBranchFeatureValue, NimbusExperiment
from experimenter.experiments.tests.factories import (
    TEST_LOCALIZATIONS,
    NimbusBranchFactory,
    NimbusExperimentFactory,
    NimbusFeatureConfigFactory,
)
from experimenter.metrics import NimbusMetrics
from experimenter.metrics.tests import mock_nimbus_metrics


@mock_nimbus_metrics
class TestNimbusExperimentSerializer(TestCase):
    maxDiff = None

    def setUp(self):
        NimbusMetrics.clear_cache()
        self.addCleanup(NimbusMetrics.clear_cache)

    def experiment(self, **kwargs):
        return NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            **kwargs,
        )

    def test_expected_schema_with_desktop(self):
        locale_en_us = LocaleFactory.create(code="en-US")
        application = NimbusExperiment.Application.DESKTOP
        feature1 = NimbusFeatureConfigFactory.create(application=application)
        feature2 = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            application=application,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
            feature_configs=[feature1, feature2],
            channels=[NimbusExperiment.Channel.NIGHTLY],
            outcomes=["foo", "bar", "baz", "quux", "xyzzy"],
            segments=["segment1", "segment2"],
            locales=[locale_en_us],
            _enrollment_end_date=datetime.date(2022, 1, 5),
            is_firefox_labs_opt_in=False,
            firefox_labs_title=None,
            firefox_labs_description=None,
        )
        serializer = NimbusExperimentSerializer(experiment)
        experiment_data = serializer.data.copy()
        bucket_data = dict(experiment_data.pop("bucketConfig"))
        branches_data = [dict(b) for b in experiment_data.pop("branches")]
        feature_ids_data = experiment_data.pop("featureIds")

        self.assertIsNotNone(experiment.start_date)
        self.assertIsNotNone(experiment.actual_enrollment_end_date)
        self.assertIsNotNone(experiment.end_date)

        min_required_version = NimbusExperiment.MIN_REQUIRED_VERSION
        expected_experiment_data = self._experiment_data_without_branches_and_featureIds(
            experiment, min_required_version
        )
        self.assertDictEqual(experiment_data, expected_experiment_data)

        self.assertEqual(set(feature_ids_data), {feature1.slug, feature2.slug})

        self.assertEqual(
            bucket_data,
            {
                "randomizationUnit": (
                    experiment.bucket_range.isolation_group.randomization_unit
                ),
                "namespace": experiment.bucket_range.isolation_group.namespace,
                "start": experiment.bucket_range.start,
                "count": experiment.bucket_range.count,
                "total": experiment.bucket_range.isolation_group.total,
            },
        )

        self.assertEqual(len(branches_data), 2)
        for branch in experiment.branches.all():
            self.assertIn(
                {
                    "slug": branch.slug,
                    "ratio": branch.ratio,
                    "feature": {
                        "featureId": "this-is-included-for-desktop-pre-95-support",
                        "enabled": False,
                        "value": {},
                    },
                    "features": [
                        {
                            "featureId": fv.feature_config.slug,
                            "value": json.loads(fv.value),
                        }
                        for fv in branch.feature_values.all()
                    ],
                },
                branches_data,
            )

    @parameterized.expand(
        [
            NimbusExperiment.Application.FENIX,
            NimbusExperiment.Application.IOS,
            NimbusExperiment.Application.MONITOR,
        ]
    )
    def test_expected_schema_with_mobile(self, application):
        # The view serves every application, so the shape has to hold for the
        # mobile branch serializer as well as the desktop one.
        feature = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            application=application,
            feature_configs=[feature],
            channels=[],
            outcomes=[],
            segments=["segment1"],
            metrics=["uri_count"],
        )

        data = NimbusExperimentSerializer(experiment).data

        self.assertEqual(data["appName"], experiment.application_config.app_name)
        self.assertEqual(
            data["appId"],
            experiment.application_config.channel_app_id.get(experiment.channel, ""),
        )
        self.assertEqual(data["segments"], [{"slug": "segment1"}])
        self.assertEqual(data["metrics"], experiment.resolved_metrics)
        self.assertEqual(
            data["analysisStartDate"], str(experiment.effective_analysis_start_date)
        )
        for branch in data["branches"]:
            if NimbusExperiment.Application.is_mobile(application):
                # A mobile branch carries its own feature block, not the desktop one.
                self.assertEqual(set(branch), {"slug", "ratio", "feature", "features"})
            else:
                self.assertEqual(set(branch), {"slug", "ratio", "features"})

    def test_enrollment_end_date_none_while_live_enrolling(self):
        locale_en_us = LocaleFactory.create(code="en-US")
        application = NimbusExperiment.Application.DESKTOP
        feature1 = NimbusFeatureConfigFactory.create(application=application)
        feature2 = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            application=application,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
            feature_configs=[feature1, feature2],
            channels=[NimbusExperiment.Channel.NIGHTLY],
            outcomes=["foo", "bar", "baz", "quux", "xyzzy"],
            segments=["segment1", "segment2"],
            locales=[locale_en_us],
        )
        serializer = NimbusExperimentSerializer(experiment)
        experiment_data = serializer.data.copy()

        self.assertIsNotNone(experiment.start_date)
        self.assertIsNone(experiment.actual_enrollment_end_date)
        self.assertIsNone(experiment.end_date)

        self.assertEqual(
            experiment_data.get("enrollmentEndDate"),
            experiment.actual_enrollment_end_date,
        )

    def test_list_includes_single_and_multi_feature_schemas(self):
        feature1 = NimbusFeatureConfigFactory.create()
        feature2 = NimbusFeatureConfigFactory.create()
        single_feature_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature1],
        )
        multi_feature_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature1, feature2],
        )

        serializer = NimbusExperimentSerializer(NimbusExperiment.objects.all(), many=True)
        experiments_data = {e["slug"]: e for e in serializer.data.copy()}

        self.assertIn(
            "feature", experiments_data[single_feature_experiment.slug]["branches"][0]
        )
        self.assertIn(
            "features", experiments_data[single_feature_experiment.slug]["branches"][0]
        )
        self.assertIn(
            "feature", experiments_data[multi_feature_experiment.slug]["branches"][0]
        )
        self.assertIn(
            "features", experiments_data[multi_feature_experiment.slug]["branches"][0]
        )

    @parameterized.expand(list(NimbusExperiment.Application))
    def test_serializers_with_missing_feature_value(self, application):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
            application=application,
        )
        experiment.delete_branches()
        experiment.reference_branch = NimbusBranchFactory(
            experiment=experiment, feature_values=[]
        )
        experiment.save()
        serializer = NimbusExperimentSerializer(experiment)
        self.assertEqual(serializer.data["branches"][0]["features"], [])

    def test_serializers_with_empty_feature_value(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
            application=application,
            feature_configs=[feature_config],
        )
        experiment.delete_branches()
        experiment.reference_branch = NimbusBranchFactory(
            experiment=experiment, feature_values=[]
        )
        experiment.save()
        NimbusBranchFeatureValue.objects.create(
            branch=experiment.reference_branch, feature_config=feature_config, value=""
        )
        serializer = NimbusExperimentSerializer(experiment)
        self.assertEqual(serializer.data["branches"][0]["features"][0]["value"], {})

    def test_serializer_with_branch_invalid_feature_value(self):
        application = NimbusExperiment.Application.DESKTOP
        feature_config = NimbusFeatureConfigFactory.create(application=application)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature_config],
        )
        feature_value = experiment.reference_branch.feature_values.get()
        feature_value.value = "this is not json"
        feature_value.save()
        serializer = NimbusExperimentSerializer(experiment)
        branch_slug = serializer.data["referenceBranch"]
        branch = next(x for x in serializer.data["branches"] if x["slug"] == branch_slug)
        self.assertEqual(branch["features"][0]["value"], {})

    @parameterized.expand(
        [
            (channel, channel_app_id)
            for (channel, channel_app_id) in NimbusExperiment.APPLICATION_CONFIGS[
                NimbusExperiment.Application.DESKTOP
            ].channel_app_id.items()
        ]
    )
    def test_sets_app_id_name_channel_for_desktop(
        self,
        channel,
        channel_app_id,
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[channel],
        )

        serializer = NimbusExperimentSerializer(experiment)
        self.assertEqual(serializer.data["channel"], "")
        self.assertIn(channel.value, serializer.data["channels"])

        self.assertEqual(
            serializer.data["appName"],
            NimbusExperiment.APPLICATION_CONFIGS[
                NimbusExperiment.Application.DESKTOP
            ].app_name,
        )
        self.assertEqual(serializer.data["appId"], channel_app_id)

    @parameterized.expand(
        [
            (application, channel, channel_app_id)
            for application in NimbusExperiment.Application
            if application != NimbusExperiment.Application.DESKTOP
            for (channel, channel_app_id) in NimbusExperiment.APPLICATION_CONFIGS[
                application
            ].channel_app_id.items()
        ]
    )
    def test_sets_app_id_name_channel_for_application(
        self,
        application,
        channel,
        channel_app_id,
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
            application=application,
            channel=channel,
        )

        serializer = NimbusExperimentSerializer(experiment)
        self.assertEqual(serializer.data["channel"], channel)
        self.assertEqual(
            serializer.data["appName"],
            NimbusExperiment.APPLICATION_CONFIGS[application].app_name,
        )
        self.assertEqual(serializer.data["appId"], channel_app_id)

    def test_localized_desktop(self):
        locale_en_us = LocaleFactory.create(code="en-US")
        locale_en_ca = LocaleFactory.create(code="en-CA")
        locale_fr = LocaleFactory.create(code="fr")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            outcomes=["foo", "bar", "baz", "qux", "quux"],
            segments=["segment1", "segment2"],
            is_localized=True,
            localizations=TEST_LOCALIZATIONS,
            locales=[locale_en_us, locale_en_ca, locale_fr],
        )

        serializer = NimbusExperimentSerializer(experiment)

        self.assertIn("localizations", serializer.data)
        self.assertEqual(serializer.data["localizations"], json.loads(TEST_LOCALIZATIONS))

    def test_multiple_locales(self):
        locale_en_us = LocaleFactory.create(code="en-US")
        locale_en_ca = LocaleFactory.create(code="en-CA")
        locale_fr = LocaleFactory.create(code="fr")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            locales=[locale_en_us, locale_en_ca, locale_fr],
        )

        serializer = NimbusExperimentSerializer(experiment)

        self.assertIn("locales", serializer.data)
        self.assertEqual(set(serializer.data["locales"]), {"en-US", "en-CA", "fr"})

    def test_all_locales(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
        )

        serializer = NimbusExperimentSerializer(experiment)

        self.assertIn("locales", serializer.data)
        self.assertIsNone(serializer.data["locales"])

    def test_serializer_no_channel(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
        )

        serializer = NimbusExperimentSerializer(experiment)
        self.assertEqual(serializer.data["channels"], [])

    @parameterized.expand(
        [
            ("invalid json", None),
            (json.dumps({}), {}),
        ]
    )
    def test_localized_localizations_json(self, l10n_json, expected):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            is_localized=True,
            localizations=l10n_json,
        )

        serializer = NimbusExperimentSerializer(experiment)

        self.assertIn("localizations", serializer.data)
        if expected is None:
            self.assertIsNone(serializer.data["localizations"])
        else:
            self.assertEqual(serializer.data["localizations"], expected)

    def _experiment_data_without_branches_and_featureIds(
        self, experiment_data, min_required_version
    ) -> dict[str, Any]:
        return {
            "appName": "firefox_desktop",
            "appId": "firefox-desktop",
            "channel": "",
            "channels": ["nightly"],
            # DRF manually replaces the isoformat suffix so we have to do the same
            "startDate": experiment_data.start_date.isoformat().replace("+00:00", "Z"),
            "enrollmentEndDate": (
                experiment_data.actual_enrollment_end_date.isoformat().replace(
                    "+00:00", "Z"
                )
            ),
            "endDate": experiment_data.end_date.isoformat().replace("+00:00", "Z"),
            "id": experiment_data.slug,
            "isEnrollmentPaused": True,
            "isRollout": False,
            "proposedDuration": experiment_data.proposed_duration,
            "proposedEnrollment": experiment_data.proposed_enrollment,
            "referenceBranch": experiment_data.reference_branch.slug,
            "schemaVersion": settings.NIMBUS_SCHEMA_VERSION,
            "slug": experiment_data.slug,
            "userFacingDescription": experiment_data.public_description,
            "userFacingName": experiment_data.name,
            "outcomes": [
                {"priority": "primary", "slug": "foo"},
                {"priority": "primary", "slug": "bar"},
                {"priority": "primary", "slug": "baz"},
                {"priority": "primary", "slug": "quux"},
                {"priority": "primary", "slug": "xyzzy"},
            ],
            "segments": [{"slug": "segment1"}, {"slug": "segment2"}],
            "localizations": None,
            "locales": ["en-US"],
            "publishedDate": experiment_data.published_date,
            "requiresRestart": False,
            "analysisStartDate": str(experiment_data.effective_analysis_start_date),
            "analysisEndDate": str(experiment_data.effective_analysis_end_date),
            "metrics": experiment_data.resolved_metrics,
        }

    def test_a_branch_carries_only_what_highwind_reads(self):
        data = NimbusExperimentSerializer(self.experiment()).data

        for branch in data["branches"]:
            with self.subTest(branch=branch["slug"]):
                self.assertEqual(set(branch), {"slug", "ratio", "feature", "features"})

    def test_the_analysis_dates_are_the_effective_ones(self):
        experiment = self.experiment(
            _start_date=datetime.date(2026, 10, 1),
            _end_date=datetime.date(2026, 11, 1),
            analysis_start_date=datetime.date(2026, 10, 8),
            analysis_end_date=None,
        )

        data = NimbusExperimentSerializer(experiment).data

        self.assertEqual(data["analysisStartDate"], "2026-10-08")
        self.assertEqual(data["analysisEndDate"], "2026-11-01")

    def test_an_experiment_with_no_end_date_reports_none(self):
        experiment = self.experiment(_end_date=None, analysis_end_date=None)

        self.assertIsNone(NimbusExperimentSerializer(experiment).data["analysisEndDate"])

    def test_the_metrics_are_the_resolved_ones(self):
        experiment = self.experiment(outcomes=["search"], metrics=["uri_count"])

        data = NimbusExperimentSerializer(experiment).data

        self.assertEqual(
            data["metrics"],
            ["active_hours", "ad_clicks", "days_of_use", "search_count", "uri_count"],
        )

    def test_the_segments_are_the_ones_the_experiment_chose(self):
        experiment = self.experiment(segments=["desktop_segment_1"])

        data = NimbusExperimentSerializer(experiment).data

        self.assertEqual(data["segments"], [{"slug": "desktop_segment_1"}])
