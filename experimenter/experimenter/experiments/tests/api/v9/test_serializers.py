import datetime
import json
from typing import Any

from django.conf import settings
from django.test import TestCase
from django.utils import timezone
from parameterized import parameterized

from experimenter.base.tests.factories import LocaleFactory
from experimenter.experiments.api.v8.serializers import (
    NimbusExperimentSerializer as NimbusExperimentV8Serializer,
)
from experimenter.experiments.api.v9.serializers import NimbusExperimentSerializer
from experimenter.experiments.jexl_to_sql import jexl_to_sql
from experimenter.experiments.models import NimbusBranchFeatureValue, NimbusExperiment
from experimenter.experiments.tests.factories import (
    TEST_LOCALIZATIONS,
    NimbusBranchFactory,
    NimbusExperimentFactory,
    NimbusFeatureConfigFactory,
)
from experimenter.metrics import NimbusMetrics
from experimenter.metrics.tests import mock_nimbus_metrics
from experimenter.targeting.constants import WINDOWS_ONLY


@mock_nimbus_metrics
class TestNimbusExperimentSerializerSharedWithV8(TestCase):
    maxDiff = None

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
                    "firefoxLabsTitle": branch.firefox_labs_title,
                },
                branches_data,
            )

    def test_expected_schema_with_desktop_with_non_default_fxlabs_fields(self):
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
            is_firefox_labs_opt_in=True,
            firefox_labs_title="test-fx-labs-title",
            firefox_labs_description="test-fx-labs-description",
            firefox_labs_description_links=json.dumps(
                {
                    "foo": "https://example.com",
                }
            ),
            firefox_labs_group="group",
            requires_restart=True,
        )
        serializer = NimbusExperimentSerializer(experiment)
        experiment_data = serializer.data.copy()
        min_required_version = NimbusExperiment.MIN_REQUIRED_VERSION

        expected_experiment_data = self._experiment_data_without_branches_and_featureIds(
            experiment, min_required_version
        )
        expected_experiment_data.update(
            {
                "isFirefoxLabsOptIn": True,
                "firefoxLabsTitle": "test-fx-labs-title",
                "firefoxLabsDescription": "test-fx-labs-description",
                "firefoxLabsDescriptionLinks": {
                    "foo": "https://example.com",
                },
                "firefoxLabsGroup": "group",
                "requiresRestart": True,
            }
        )

        # popping these since this test is not asserting on these
        experiment_data.pop("bucketConfig")
        experiment_data.pop("branches")
        experiment_data.pop("featureIds")

        self.assertDictEqual(experiment_data, expected_experiment_data)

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

    def test_serializer_outputs_targeting(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            targeting_config_slug=NimbusExperiment.TargetingConfig.FIRST_RUN,
            channels=[],
        )
        serializer = NimbusExperimentSerializer(experiment)
        self.assertEqual(serializer.data["targeting"], experiment.targeting)

    def test_serializer_outputs_empty_targeting(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
            publish_status=NimbusExperiment.PublishStatus.APPROVED,
            application=NimbusExperiment.Application.FENIX,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_94,
        )

        serializer = NimbusExperimentSerializer(experiment)
        self.assertEqual(serializer.data["targeting"], "true")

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

    def test_holdback_serializer_overrides(self):
        # The window is anchored on the weekly rerun (do_rerun_timestamp), not on
        # today. A holdback 35 days in (its 5th weekly rerun) reports a 14-day
        # enrollment (35 - 21 observation), and endDate is the rerun date.
        rerun = timezone.now()
        rerun_date = rerun.date()
        start = rerun_date - datetime.timedelta(days=35)
        expected_enrollment_end = rerun_date - datetime.timedelta(days=21)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_holdback=True,
            _start_date=start,
        )
        experiment.do_rerun = True
        experiment.do_rerun_timestamp = rerun
        experiment.save()

        serializer = NimbusExperimentSerializer(experiment)
        data = serializer.data

        self.assertEqual(data["enrollmentEndDate"], expected_enrollment_end.isoformat())
        self.assertEqual(data["endDate"], rerun_date.isoformat())
        self.assertEqual(data["proposedEnrollment"], 14)

    def test_holdback_serializer_no_window_before_first_rerun(self):
        # Until the first weekly rerun is triggered (do_rerun_timestamp is None),
        # the serializer emits no enrollment/end window so jetstream does not
        # analyze the holdback (or compute overall) prematurely.
        start = timezone.now().date() - datetime.timedelta(days=20)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_holdback=True,
            _start_date=start,
        )
        self.assertIsNone(experiment.do_rerun_timestamp)

        data = NimbusExperimentSerializer(experiment).data

        self.assertIsNone(data["enrollmentEndDate"])
        self.assertIsNone(data["endDate"])

    def test_non_holdback_proposed_enrollment_uses_model_value(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_holdback=False,
            proposed_enrollment=14,
        )
        serializer = NimbusExperimentSerializer(experiment)
        self.assertEqual(serializer.data["proposedEnrollment"], 14)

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
            "isHoldback": False,
            "doRerun": False,
            "doRerunTimestamp": None,
            "proposedDuration": experiment_data.proposed_duration,
            "proposedEnrollment": experiment_data.proposed_enrollment,
            "referenceBranch": experiment_data.reference_branch.slug,
            "schemaVersion": settings.NIMBUS_SCHEMA_VERSION,
            "slug": experiment_data.slug,
            "targeting": (
                f'(browserSettings.update.channel in ["nightly"]) '
                f"&& (version|versionCompare('{min_required_version}') >= 0) "
                f"&& (locale in ['en-US'])"
            ),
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
            "featureValidationOptOut": experiment_data.is_client_schema_disabled,
            "localizations": None,
            "locales": ["en-US"],
            "publishedDate": experiment_data.published_date,
            "isFirefoxLabsOptIn": False,
            "firefoxLabsTitle": None,
            "firefoxLabsDescription": None,
            "firefoxLabsDescriptionLinks": None,
            "firefoxLabsGroup": None,
            "requiresRestart": False,
            "targetingSql": None,  # None for non-Draft experiments
            "analysisStartDate": str(experiment_data.effective_analysis_start_date),
            "analysisEndDate": str(experiment_data.effective_analysis_end_date),
            "metrics": experiment_data.resolved_metrics,
        }

    def test_targeting_sql_populated_for_draft(self):
        _os = "metrics.object.nimbus_targeting_context_os"
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            targeting_config_slug=WINDOWS_ONLY.slug,
            channels=[],
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
        )
        experiment.locales.clear()
        experiment.countries.clear()
        experiment.languages.clear()

        expected_sql = (
            f"(NOT CAST(JSON_VALUE({_os}, '$.isMac') AS BOOL)"
            f" AND NOT CAST(JSON_VALUE({_os}, '$.isLinux') AS BOOL))"
        )

        jexl_result = jexl_to_sql(experiment.targeting)
        self.assertEqual(jexl_result.sql, expected_sql)
        self.assertEqual(jexl_result.warnings, [])

        # Validate the serializer returns the same SQL in the correct shape
        # New experiment has no sizing_data_updated_at → needsUpdate is True
        serializer = NimbusExperimentSerializer(experiment)
        self.assertEqual(
            serializer.data["targetingSql"],
            {"sql": expected_sql, "warnings": [], "needsUpdate": True},
        )

    def test_targeting_sql_coerces_string_returning_expression(self):
        # urlbar_firefox_suggest uses bare 'pref'|preferenceValue which returns STRING.
        # The serializer must return the ensure_bool_sql-coerced version so the ETL
        # query and the CI dry-run validate the same SQL.
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            targeting_config_slug="urlbar_firefox_suggest",
            channels=[],
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
        )
        experiment.locales.clear()
        experiment.countries.clear()
        experiment.languages.clear()

        _pref_col = "metrics.object.nimbus_targeting_environment_pref_values"
        raw = f"JSON_VALUE({_pref_col}, '$.browser__urlbar__showSearchSuggestionsFirst')"
        coerced = f"({raw} IS NOT NULL AND {raw} != '' AND {raw} != 'false')"

        serializer = NimbusExperimentSerializer(experiment)
        self.assertEqual(
            serializer.data["targetingSql"],
            {"sql": coerced, "warnings": [], "needsUpdate": True},
        )

    def test_targeting_sql_with_warnings_for_draft(self):
        # relay_user uses attachedFxAOAuthClients which is KNOWN_UNTRANSLATABLE
        # → sql is None, warning is attachedFxAOAuthClients
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            targeting_config_slug="relay_user",
            channels=[],
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
        )
        experiment.locales.clear()
        experiment.countries.clear()
        experiment.languages.clear()

        # relay_user uses attachedFxAOAuthClients (KNOWN_UNTRANSLATABLE) → sql=None
        jexl_result = jexl_to_sql(experiment.targeting)
        self.assertIsNone(jexl_result.sql)
        self.assertEqual(jexl_result.warnings, ["attachedFxAOAuthClients"])

        # Serializer should produce the same result as jexl_to_sql
        # New experiment has no sizing_data_updated_at → needsUpdate is True
        serializer = NimbusExperimentSerializer(experiment)
        self.assertEqual(
            serializer.data["targetingSql"],
            {
                "sql": jexl_result.sql,
                "warnings": jexl_result.warnings,
                "needsUpdate": True,
            },
        )

    def test_targeting_sql_needs_update_false_when_already_sized(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            targeting_config_slug=WINDOWS_ONLY.slug,
            channels=[],
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
        )
        experiment.locales.clear()
        experiment.countries.clear()
        experiment.languages.clear()
        # Simulate sizing already ran AFTER the last experiment update
        experiment.sizing_data_updated_at = (
            experiment._updated_date_time + datetime.timedelta(seconds=1)
        )
        experiment.save(update_fields=["sizing_data_updated_at"])

        serializer = NimbusExperimentSerializer(experiment)
        self.assertFalse(serializer.data["targetingSql"]["needsUpdate"])

    def test_targeting_sql_none_for_live_experiment(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
        )
        serializer = NimbusExperimentSerializer(experiment)
        self.assertIsNone(serializer.data["targetingSql"])

    def test_targeting_sql_uses_fenix_column_map_for_fenix_experiment(self):
        # days_since_install is KNOWN_UNTRANSLATABLE on Desktop but maps to
        # daysSinceInstall in the Fenix column map. Verify the serializer routes
        # Fenix experiments through jexl_to_sql(app="fenix").
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            targeting_config_slug="mobile_14_day_users",
            channels=[],
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
        )
        serializer = NimbusExperimentSerializer(experiment)
        data = serializer.data["targetingSql"]
        self.assertIsNotNone(data)
        # days_since_install < 15, read out of the Fenix context blob
        self.assertEqual(
            data["sql"],
            "CAST(JSON_VALUE(context, '$.days_since_install') AS INT64) < 15",
        )
        self.assertEqual(data["warnings"], [])

    def test_targeting_sql_uses_ios_column_map_for_ios_experiment(self):
        # days_since_update is KNOWN_UNTRANSLATABLE on Desktop but maps to
        # daysSinceUpdate in the iOS column map. Verify the serializer routes
        # iOS experiments through jexl_to_sql(app="ios").
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.IOS,
            targeting_config_slug="mobile_recently_updated_users",
            channels=[],
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
        )
        serializer = NimbusExperimentSerializer(experiment)
        data = serializer.data["targetingSql"]
        self.assertIsNotNone(data)
        # days_since_update < 7 && days_since_install >= 7, read out of the
        # iOS context blob
        self.assertEqual(
            data["sql"],
            "(CAST(JSON_VALUE(context, '$.days_since_update') AS INT64) < 7 AND "
            "CAST(JSON_VALUE(context, '$.days_since_install') AS INT64) >= 7)",
        )
        self.assertEqual(data["warnings"], [])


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

    def test_it_carries_everything_v8_does(self):
        # v9 is its own copy of v8 rather than a subclass, so this is what keeps the
        # two from drifting apart by accident.
        experiment = self.experiment()

        data = NimbusExperimentSerializer(experiment).data
        v8_data = NimbusExperimentV8Serializer(experiment).data

        self.assertEqual({key: data[key] for key in v8_data}, dict(v8_data))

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
