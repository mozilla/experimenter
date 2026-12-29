import datetime
import json
from decimal import Decimal
from itertools import product
from pathlib import Path
from unittest import mock
from urllib.parse import urljoin

import packaging
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db.models import Q
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from parameterized import parameterized_class
from parameterized.parameterized import parameterized

import experimenter.experiments.constants
from experimenter.base.models import SiteFlag, SiteFlagNameChoices
from experimenter.base.tests.factories import (
    CountryFactory,
    LanguageFactory,
    LocaleFactory,
)
from experimenter.experiments.api.v6.serializers import NimbusExperimentSerializer
from experimenter.experiments.changelog_utils import generate_nimbus_changelog
from experimenter.experiments.constants import (
    APPLICATION_CONFIG_DESKTOP,
    APPLICATION_CONFIG_IOS,
    ApplicationConfig,
    BucketRandomizationUnit,
    ChangeEventType,
    NimbusConstants,
    TargetingMultipleKintoCollectionsError,
)
from experimenter.experiments.models import (
    NimbusAlert,
    NimbusBranch,
    NimbusBranchScreenshot,
    NimbusBucketRange,
    NimbusChangeLog,
    NimbusExperiment,
    NimbusExperimentBranchThroughExcluded,
    NimbusExperimentBranchThroughRequired,
    NimbusFeatureConfig,
    NimbusFeatureVersion,
    NimbusIsolationGroup,
    NimbusRolloutPlanTemplate,
    NimbusVersionedSchema,
    Tag,
)
from experimenter.experiments.tests.factories import (
    NimbusBranchFactory,
    NimbusBucketRangeFactory,
    NimbusChangeLogFactory,
    NimbusDocumentationLinkFactory,
    NimbusExperimentFactory,
    NimbusFeatureConfigFactory,
    NimbusIsolationGroupFactory,
    NimbusRolloutPhaseFactory,
    NimbusVersionedSchemaFactory,
)
from experimenter.experiments.tests.jexl_utils import validate_jexl_expr
from experimenter.features import Features
from experimenter.features.tests import mock_valid_features
from experimenter.jetstream.client import get_featmon_slugs
from experimenter.metrics import NimbusMetrics
from experimenter.metrics.tests import mock_nimbus_metrics
from experimenter.nimbus_ui.constants import NimbusUIConstants
from experimenter.openidc.tests.factories import UserFactory
from experimenter.projects.tests.factories import ProjectFactory


class TestNimbusBranchFeatureValue(TestCase):
    @mock_valid_features
    def setUp(self):
        Features.clear_cache()
        call_command("load_feature_configs")

    def test_feature_with_coenrollment(self):
        feature = NimbusFeatureConfig.objects.get(slug="someFeature")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            feature_configs=[feature],
        )
        self.assertTrue(
            experiment.reference_branch.feature_values.get(
                feature_config=feature
            ).allow_coenrollment
        )

    def test_feature_without_coenrollment(self):
        feature = NimbusFeatureConfig.objects.get(slug="missingVariables")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            feature_configs=[feature],
        )
        self.assertFalse(
            experiment.reference_branch.feature_values.get(
                feature_config=feature
            ).allow_coenrollment
        )

    def test_feature_with_max_version(self):
        feature = NimbusFeatureConfig.objects.get(slug="missingVariables")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            feature_configs=[feature],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_139,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_140,
        )
        self.assertFalse(
            experiment.reference_branch.feature_values.get(
                feature_config=feature
            ).allow_coenrollment
        )

    def test_unversioned_schema_returns_schema_when_exists(self):
        feature = NimbusFeatureConfig.objects.get(slug="someFeature")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            feature_configs=[feature],
        )
        branch_feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature
        )
        unversioned_schema = feature.schemas.get(version=None)
        self.assertEqual(
            branch_feature_value.unversioned_schema, unversioned_schema.schema
        )

    def test_unversioned_schema_returns_none_when_not_exists(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="feature-without-schema",
            name="Feature Without Schema",
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            feature_configs=[feature],
        )
        feature.schemas.filter(version=None).delete()

        branch_feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature
        )
        self.assertIsNone(branch_feature_value.unversioned_schema)


class TestNimbusExperimentManager(TestCase):
    def test_sorted_by_latest_change(self):
        older_experiment = NimbusExperimentFactory.create()
        newer_experiment = NimbusExperimentFactory.create()

        NimbusChangeLogFactory.create(
            experiment=older_experiment, changed_on=datetime.datetime(2021, 1, 1)
        )
        NimbusChangeLogFactory.create(
            experiment=newer_experiment, changed_on=datetime.datetime(2021, 1, 2)
        )

        self.assertEqual(
            list(NimbusExperiment.objects.latest_changed()),
            [newer_experiment, older_experiment],
        )

    def test_launch_queue_returns_queued_experiments_with_correct_application(self):
        experiment1 = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
            application=NimbusExperiment.Application.FENIX,
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
        )
        self.assertEqual(
            list(
                NimbusExperiment.objects.launch_queue(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_DESKTOP,
                )
            ),
            [experiment1],
        )

    def test_launch_queue_filters_by_collection(self):
        test_feature = NimbusFeatureConfigFactory.create(
            slug="test-feature",
            name="test-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()

        test_feature_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[test_feature],
        )
        prefflips_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[prefflips_feature],
        )

        self.assertEqual(
            list(
                NimbusExperiment.objects.launch_queue(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_DESKTOP,
                )
            ),
            [test_feature_experiment],
        )

        self.assertEqual(
            list(
                NimbusExperiment.objects.launch_queue(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_SECURE,
                )
            ),
            [prefflips_experiment],
        )

    def test_end_queue_returns_ending_experiments_with_correct_application(self):
        experiment1 = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            status_next=NimbusExperiment.Status.COMPLETE,
            application=NimbusExperiment.Application.FENIX,
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_REJECT,
            status_next=NimbusExperiment.Status.COMPLETE,
            application=NimbusExperiment.Application.DESKTOP,
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
            status_next=NimbusExperiment.Status.COMPLETE,
            application=NimbusExperiment.Application.DESKTOP,
        )
        self.assertEqual(
            list(
                NimbusExperiment.objects.end_queue(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_DESKTOP,
                )
            ),
            [experiment1],
        )

    def test_end_queue_filters_by_collection(self):
        test_feature = NimbusFeatureConfigFactory.create(
            slug="test-feature",
            name="test-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()

        test_feature_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[test_feature],
        )
        prefflips_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[prefflips_feature],
        )

        self.assertEqual(
            list(
                NimbusExperiment.objects.end_queue(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_DESKTOP,
                )
            ),
            [test_feature_experiment],
        )

        self.assertEqual(
            list(
                NimbusExperiment.objects.end_queue(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_SECURE,
                )
            ),
            [prefflips_experiment],
        )

    def test_update_queue_returns_experiments_that_should_update_by_application(self):
        # Should update, correct application
        experiment_should_update = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PAUSING_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
        )

        # Should update, but wrong application
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PAUSING_APPROVE,
            application=NimbusExperiment.Application.FENIX,
        )

        # Shouldn't update, correct application
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
        )

        self.assertEqual(
            list(
                NimbusExperiment.objects.update_queue(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_DESKTOP,
                )
            ),
            [experiment_should_update],
        )

    def test_end_queue_includes_disabling_rollouts(self):
        disabling_rollout = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.DISABLED,
            publish_status=NimbusExperiment.PublishStatus.APPROVED,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=True,
        )

        self.assertEqual(
            list(
                NimbusExperiment.objects.end_queue(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_DESKTOP,
                )
            ),
            [disabling_rollout],
        )

    def test_launch_queue_includes_reenabling_rollouts(self):
        reenabling_rollout = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DISABLED,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.APPROVED,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=True,
        )

        self.assertEqual(
            list(
                NimbusExperiment.objects.launch_queue(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_DESKTOP,
                )
            ),
            [reenabling_rollout],
        )

    def test_update_queue_filters_by_collection(self):
        test_feature = NimbusFeatureConfigFactory.create(
            slug="test-feature",
            name="test-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()

        test_feature_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PAUSING_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[test_feature],
        )
        prefflips_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PAUSING_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[prefflips_feature],
        )
        self.assertEqual(
            list(
                NimbusExperiment.objects.update_queue(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_DESKTOP,
                )
            ),
            [test_feature_experiment],
        )

        self.assertEqual(
            list(
                NimbusExperiment.objects.update_queue(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_SECURE,
                )
            ),
            [prefflips_experiment],
        )

    def test_waiting_returns_any_waiting_experiments(self):
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.IOS,
        )
        desktop_live_waiting = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_WAITING,
            application=NimbusExperiment.Application.DESKTOP,
        )
        self.assertEqual(
            list(
                NimbusExperiment.objects.waiting(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_DESKTOP,
                )
            ),
            [desktop_live_waiting],
        )

    def test_waiting_filters_by_collection(self):
        test_feature = NimbusFeatureConfigFactory.create(
            slug="test-feature",
            name="test-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()

        test_feature_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_WAITING,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[test_feature],
        )
        prefflips_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_WAITING,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[prefflips_feature],
        )

        self.assertEqual(
            list(
                NimbusExperiment.objects.waiting(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_DESKTOP,
                )
            ),
            [test_feature_experiment],
        )

        self.assertEqual(
            list(
                NimbusExperiment.objects.waiting(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_SECURE,
                )
            ),
            [prefflips_experiment],
        )

    def test_waiting_to_launch_only_returns_launching_experiments(self):
        launching = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_WAITING,
            name="launching",
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            name="created",
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            name="launch approve approve",
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_WAITING,
            name="ending approve waiting",
        )

        self.assertEqual(
            list(
                NimbusExperiment.objects.waiting_to_launch_queue(
                    [launching.application], settings.KINTO_COLLECTION_NIMBUS_DESKTOP
                )
            ),
            [launching],
        )

    def test_waiting_to_launch_filters_by_collection(self):
        test_feature = NimbusFeatureConfigFactory.create(
            slug="test-feature",
            name="test-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()

        test_feature_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_WAITING,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[test_feature],
        )
        prefflips_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_WAITING,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[prefflips_feature],
        )

        self.assertEqual(
            list(
                NimbusExperiment.objects.waiting_to_launch_queue(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_DESKTOP,
                )
            ),
            [test_feature_experiment],
        )
        self.assertEqual(
            list(
                NimbusExperiment.objects.waiting_to_launch_queue(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_SECURE,
                )
            ),
            [prefflips_experiment],
        )

    def test_waiting_to_update_only_returns_updating_experiments(self):
        application = NimbusExperiment.Application.DESKTOP

        pausing = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PAUSING_APPROVE_WAITING,
            application=application,
            name="pausing",
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            name="created",
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=application,
            name="launch approve approve",
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_WAITING,
            application=application,
            name="ending approve waiting",
        )

        self.assertEqual(
            list(
                NimbusExperiment.objects.waiting_to_update_queue(
                    [application], settings.KINTO_COLLECTION_NIMBUS_DESKTOP
                )
            ),
            [pausing],
        )

    def test_waiting_to_end_includes_disabling_rollouts(self):
        disabling_rollout = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=NimbusExperiment.Status.DISABLED,
            publish_status=NimbusExperiment.PublishStatus.WAITING,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=True,
        )

        self.assertEqual(
            list(
                NimbusExperiment.objects.waiting_to_end_queue(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_DESKTOP,
                )
            ),
            [disabling_rollout],
        )

    def test_waiting_to_launch_includes_reenabling_rollouts(self):
        reenabling_rollout = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DISABLED,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.WAITING,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=True,
        )

        self.assertEqual(
            list(
                NimbusExperiment.objects.waiting_to_launch_queue(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_DESKTOP,
                )
            ),
            [reenabling_rollout],
        )

    def test_waiting_to_update_filters_by_collection(self):
        test_feature = NimbusFeatureConfigFactory.create(
            slug="test-feature",
            name="test-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()

        test_feature_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PAUSING_APPROVE_WAITING,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[test_feature],
        )
        prefflips_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PAUSING_APPROVE_WAITING,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[prefflips_feature],
        )

        self.assertEqual(
            list(
                NimbusExperiment.objects.waiting_to_update_queue(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_DESKTOP,
                )
            ),
            [test_feature_experiment],
        )
        self.assertEqual(
            list(
                NimbusExperiment.objects.waiting_to_update_queue(
                    [NimbusExperiment.Application.DESKTOP],
                    settings.KINTO_COLLECTION_NIMBUS_SECURE,
                )
            ),
            [prefflips_experiment],
        )


class TestNimbusExperiment(TestCase):
    maxDiff = None

    def test_str(self):
        experiment = NimbusExperimentFactory.create(slug="experiment-slug")
        self.assertEqual(str(experiment), experiment.name)

    def test_sizing_sql_translates_targeting(self):
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
        )
        self.assertEqual(
            experiment.sizing_sql_display,
            "(("
            "JSON_VALUE(metrics.object.nimbus_targeting_context_browser_settings,"
            " '$.update.channel') IN ('release'))\n"
            "AND metrics.quantity.nimbus_targeting_context_firefox_version >= 120)",
        )

    def test_sizing_sql_predicate_coerces_string_returning_expression(self):
        # urlbar_firefox_suggest uses bare 'pref'|preferenceValue which returns a
        # STRING from JSON_VALUE. sizing_sql_predicate must coerce it to BOOL so
        # it is safe to use in a BigQuery WHERE clause or COUNTIF.
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            targeting_config_slug="urlbar_firefox_suggest",
            channels=[],
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            locales=[],
            countries=[],
            languages=[],
        )
        _pref_col = "metrics.object.nimbus_targeting_environment_pref_values"
        raw = f"JSON_VALUE({_pref_col}, '$.browser__urlbar__showSearchSuggestionsFirst')"
        coerced = f"({raw} IS NOT NULL AND {raw} != '' AND {raw} != 'false')"
        self.assertEqual(experiment.sizing_sql_predicate, coerced)

    def test_sizing_full_sql_returns_none_when_no_predicate(self):
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            channels=[],
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            targeting_config_slug=NimbusExperiment.TargetingConfig.NO_TARGETING,
            locales=[],
            countries=[],
            languages=[],
            risk_ai=False,
        )
        self.assertIsNone(experiment.sizing_full_sql)

    def test_sizing_full_sql_fenix_uses_mobile_template(self):
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.FENIX,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MOBILE_NEW_USERS,
            channels=[],
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            locales=[],
            countries=[],
            languages=[],
        )
        sql = experiment.sizing_full_sql
        self.assertIsNotNone(sql)
        self.assertIn("moz-fx-data-shared-prod.fenix.nimbus_targeting_context", sql)
        # Mobile now reads the dedicated ping, so it shares desktop's sampling and
        # timestamp handling; the hand-rolled hash is gone.
        self.assertIn("sample_id <", sql)
        self.assertIn("submission_timestamp", sql)
        self.assertIn("client_info.client_id", sql)
        self.assertIn("nimbus_system_recorded_nimbus_context", sql)
        self.assertNotIn("FARM_FINGERPRINT", sql)
        self.assertNotIn("nimbus_recorded_targeting_context", sql)

    def test_sizing_full_sql_ios_uses_mobile_template(self):
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.IOS,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MOBILE_NEW_USERS,
            channels=[],
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            locales=[],
            countries=[],
            languages=[],
        )
        sql = experiment.sizing_full_sql
        self.assertIsNotNone(sql)
        self.assertIn("moz-fx-data-shared-prod.firefox_ios.nimbus_targeting_context", sql)
        self.assertIn("sample_id <", sql)
        self.assertIn("submission_timestamp", sql)
        self.assertIn("client_info.client_id", sql)
        self.assertIn("nimbus_system_recorded_nimbus_context", sql)
        self.assertNotIn("FARM_FINGERPRINT", sql)
        self.assertNotIn("nimbus_recorded_targeting_context", sql)

    def test_sizing_sql_none_for_match_all_targeting(self):
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            channels=[],
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            targeting_config_slug=NimbusExperiment.TargetingConfig.NO_TARGETING,
            locales=[],
            countries=[],
            languages=[],
            risk_ai=False,
        )
        self.assertEqual(experiment.targeting, "true")
        self.assertIsNone(experiment.sizing_sql_display)

    def test_get_detail_url_uses_legacy_url_for_experiment(self):
        experiment = NimbusExperimentFactory.create(slug="my-experiment")

        self.assertEqual(
            experiment.get_detail_url(),
            reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug}),
        )

    def test_get_detail_url_uses_legacy_url_for_rollout_when_flag_is_unset(self):
        experiment = NimbusExperimentFactory.create(slug="my-rollout", is_rollout=True)

        self.assertEqual(
            experiment.get_detail_url(),
            reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug}),
        )

    def test_get_detail_url_uses_new_url_for_rollout_when_flag_is_enabled(self):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        experiment = NimbusExperimentFactory.create(slug="my-rollout", is_rollout=True)

        self.assertEqual(
            experiment.get_detail_url(),
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": experiment.slug}),
        )

    def test_get_detail_url_uses_legacy_url_for_labs_when_flag_is_enabled(self):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        experiment = NimbusExperimentFactory.create(
            slug="my-labs",
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="test-fx-labs-title",
            firefox_labs_description="test-fx-labs-description",
            firefox_labs_group="group",
        )

        self.assertEqual(
            experiment.get_detail_url(),
            reverse("nimbus-ui-detail", kwargs={"slug": experiment.slug}),
        )

    @parameterized.expand(
        [
            (False, "new-nimbus-ui-experiment-detail"),
            (True, "new-nimbus-ui-rollout-detail"),
        ]
    )
    def test_get_new_ui_detail_url(self, is_rollout, url_name):
        experiment = NimbusExperimentFactory.create(is_rollout=is_rollout)

        self.assertEqual(
            experiment.get_new_ui_detail_url(),
            reverse(url_name, kwargs={"slug": experiment.slug}),
        )

    @parameterized.expand(
        [
            (False, False, True),
            (True, False, True),
            (True, True, False),
        ]
    )
    def test_uses_new_ui(self, is_rollout, is_labs, expected):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        if is_labs:
            labs_fields = {
                "firefox_labs_title": "test-fx-labs-title",
                "firefox_labs_description": "test-fx-labs-description",
                "firefox_labs_group": "group",
            }
        else:
            labs_fields = {}
        experiment = NimbusExperimentFactory.create(
            is_rollout=is_rollout, is_firefox_labs_opt_in=is_labs, **labs_fields
        )

        self.assertEqual(experiment.uses_new_ui, expected)

    def test_get_detail_url_caches_site_flag_query(self):
        experiment = NimbusExperimentFactory.create(slug="my-rollout", is_rollout=True)

        with self.assertNumQueries(1):
            experiment.get_detail_url()
            experiment.get_detail_url()

    def test_experiment_url_follows_the_new_rollout_ui_when_flag_is_enabled(self):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        rollout = NimbusExperimentFactory.create(slug="my-rollout", is_rollout=True)

        self.assertEqual(
            rollout.experiment_url,
            urljoin(f"https://{settings.HOSTNAME}", rollout.get_detail_url()),
        )
        self.assertIn(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": rollout.slug}),
            rollout.experiment_url,
        )

    def test_experiment_url_stays_legacy_when_flag_is_disabled(self):
        rollout = NimbusExperimentFactory.create(slug="my-rollout", is_rollout=True)

        self.assertIn(
            reverse("nimbus-ui-detail", kwargs={"slug": rollout.slug}),
            rollout.experiment_url,
        )
        self.assertNotIn(
            reverse("new-nimbus-ui-rollout-detail", kwargs={"slug": rollout.slug}),
            rollout.experiment_url,
        )

    def test_latest_change_returns_most_recent(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        latest = experiment.changes.order_by("-changed_on").first()
        self.assertEqual(experiment.latest_change, latest)

    def test_targeting_for_experiment_without_channels(self):
        experiment = NimbusExperimentFactory.create(
            firefox_min_version=NimbusExperiment.Version.FIREFOX_83,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_95,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[],
            countries=[],
            languages=[],
            projects=[],
        )

        self.assertEqual(
            experiment.targeting,
            (
                "(version|versionCompare('95.*') <= 0) "
                "&& (os.isMac) "
                "&& (version|versionCompare('83.!') >= 0)"
            ),
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_empty_targeting_for_mobile(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            application=NimbusExperiment.Application.FENIX,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[],
            countries=[],
            languages=[],
        )

        self.assertEqual(experiment.targeting, "true")
        validate_jexl_expr(experiment.targeting, experiment.application)

    @parameterized.expand(
        [
            (NimbusExperiment.Application.FENIX, NimbusExperiment.Version.FIREFOX_97),
            (NimbusExperiment.Application.IOS, NimbusExperiment.Version.FIREFOX_97),
        ]
    )
    def test_targeting_omits_version_for_unsupported_clients(self, application, version):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=application,
            firefox_min_version=version,
            firefox_max_version=version,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[],
            countries=[],
            languages=[],
        )

        self.assertEqual(experiment.targeting, "true")

    @parameterized.expand(
        [
            (NimbusExperiment.Application.FENIX, NimbusExperiment.Version.FIREFOX_98),
            (NimbusExperiment.Application.IOS, NimbusExperiment.Version.FIREFOX_98),
        ]
    )
    def test_targeting_includes_min_version_for_supported_clients(
        self, application, version
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=application,
            firefox_min_version=version,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[],
            countries=[],
            languages=[],
        )

        self.assertEqual(
            experiment.targeting, f"(app_version|versionCompare('{version}') >= 0)"
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_min_version_check_supports_semver_comparison(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=NimbusExperiment.Application.FENIX,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_100,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[],
            countries=[],
            languages=[],
        )

        self.assertEqual(
            experiment.targeting, "(app_version|versionCompare('100.!') >= 0)"
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_max_version_check_supports_semver_comparison(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=NimbusExperiment.Application.FENIX,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_100,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[],
            countries=[],
            languages=[],
        )

        self.assertEqual(
            experiment.targeting, "(app_version|versionCompare('100.*') <= 0)"
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    @parameterized.expand(
        [
            (NimbusExperiment.Application.FENIX, NimbusExperiment.Version.FIREFOX_98),
            (NimbusExperiment.Application.IOS, NimbusExperiment.Version.FIREFOX_98),
        ]
    )
    def test_targeting_includes_max_version_for_supported_clients(
        self, application, version
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=application,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=version,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[],
            countries=[],
            languages=[],
        )

        self.assertEqual(
            experiment.targeting,
            f"(app_version|versionCompare('{version.replace('!', '*')}') <= 0)",
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    @parameterized.expand(
        [
            (NimbusExperiment.Application.FENIX, NimbusExperiment.Version.FIREFOX_98),
            (NimbusExperiment.Application.IOS, NimbusExperiment.Version.FIREFOX_98),
        ]
    )
    def test_targeting_includes_min_and_max_version_for_supported_clients(
        self, application, version
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=application,
            firefox_min_version=version,
            firefox_max_version=version,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[],
            countries=[],
            languages=[],
        )

        self.assertEqual(
            experiment.targeting,
            (
                f"(app_version|versionCompare('{version.replace('!', '*')}') <= 0) "
                f"&& (app_version|versionCompare('{version}') >= 0)"
            ),
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_includes_newtab_addon_min_version_for_desktop(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_100,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            newtab_addon_min_version="153.3.20260605.21338",
            targeting_config_slug=NimbusExperiment.TargetingConfig.NO_TARGETING,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[],
            countries=[],
            languages=[],
            is_sticky=False,
        )

        self.assertEqual(
            experiment.targeting,
            (
                "(version|versionCompare('100.!') >= 0) "
                "&& (newtabAddonVersion|versionCompare('153.3.20260605.21338') >= 0)"
            ),
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_omits_newtab_addon_min_version_when_empty(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_100,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            newtab_addon_min_version="",
            targeting_config_slug=NimbusExperiment.TargetingConfig.NO_TARGETING,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[],
            countries=[],
            languages=[],
            is_sticky=False,
        )

        self.assertEqual(experiment.targeting, "(version|versionCompare('100.!') >= 0)")
        validate_jexl_expr(experiment.targeting, experiment.application)

    @parameterized.expand(
        [
            (application,)
            for application in NimbusExperiment.Application
            if application != NimbusExperiment.Application.DESKTOP
        ]
    )
    def test_targeting_omits_newtab_addon_min_version_for_non_desktop(self, application):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            newtab_addon_min_version="153.3.20260605.21338",
            targeting_config_slug=NimbusExperiment.TargetingConfig.NO_TARGETING,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[],
            countries=[],
            languages=[],
            is_sticky=False,
        )

        self.assertEqual(experiment.targeting, "true")

    def test_targeting_newtab_addon_min_version_is_sticky(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_100,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_101,
            newtab_addon_min_version="153.3.20260605.21338",
            targeting_config_slug=NimbusExperiment.TargetingConfig.NO_ENTERPRISE_USERS,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[],
            countries=[],
            languages=[],
            is_sticky=True,
            is_rollout=False,
        )

        sticky_expression = (
            "("
            "(experiment.slug in activeExperiments) "
            "|| "
            "("
            "(!hasActiveEnterprisePolicies) "
            "&& (version|versionCompare('100.!') >= 0) "
            "&& (newtabAddonVersion|versionCompare('153.3.20260605.21338') >= 0)"
            ")"
            ")"
        )
        self.assertEqual(
            experiment.targeting,
            (f"(version|versionCompare('101.*') <= 0) && {sticky_expression}"),
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_desktop_single_channel(
        self,
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            targeting_config_slug="",
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            locales=[],
            countries=[],
            languages=[],
        )

        self.assertEqual(
            experiment.targeting,
            ('(browserSettings.update.channel in ["nightly"])'),
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_desktop_multiple_channels(
        self,
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            targeting_config_slug="",
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[
                NimbusExperiment.Channel.NIGHTLY,
                NimbusExperiment.Channel.BETA,
            ],
            locales=[],
            countries=[],
            languages=[],
        )

        self.assertEqual(
            experiment.targeting,
            ('(browserSettings.update.channel in ["beta", "nightly"])'),
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_without_firefox_min_version(
        self,
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_95,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            locales=[],
            countries=[],
            languages=[],
        )

        self.assertEqual(
            experiment.targeting,
            (
                '(browserSettings.update.channel in ["nightly"]) '
                "&& (version|versionCompare('95.*') <= 0) "
                "&& (os.isMac)"
            ),
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_without_firefox_max_version(
        self,
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_83,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            locales=[],
            countries=[],
            languages=[],
        )

        self.assertEqual(
            experiment.targeting,
            (
                '(browserSettings.update.channel in ["nightly"]) '
                "&& (os.isMac) "
                "&& (version|versionCompare('83.!') >= 0)"
            ),
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_without_channel_version(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[],
            countries=[],
            languages=[],
        )
        self.assertEqual(
            experiment.targeting,
            "(os.isMac)",
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_with_locales(self):
        locale_ca = LocaleFactory.create(code="en-CA")
        locale_us = LocaleFactory.create(code="en-US")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[locale_ca, locale_us],
            countries=[],
            languages=[],
        )
        self.assertEqual(
            experiment.targeting,
            ("(os.isMac) && (locale in ['en-CA', 'en-US'])"),
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_with_exclude_locales(self):
        locale_ca = LocaleFactory.create(code="en-CA")
        locale_us = LocaleFactory.create(code="en-US")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[locale_ca, locale_us],
            exclude_locales=True,
            countries=[],
            languages=[],
        )
        self.assertEqual(
            experiment.targeting,
            ("(os.isMac) && ((locale in ['en-CA', 'en-US']) != true)"),
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_with_countries(self):
        country_ca = CountryFactory.create(code="CA")
        country_us = CountryFactory.create(code="US")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[],
            countries=[country_ca, country_us],
            languages=[],
        )
        self.assertEqual(
            experiment.targeting,
            ("(os.isMac) && (region in ['CA', 'US'])"),
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_with_exclude_countries(self):
        country_ca = CountryFactory.create(code="CA")
        country_us = CountryFactory.create(code="US")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[],
            countries=[country_ca, country_us],
            exclude_countries=True,
            languages=[],
        )
        self.assertEqual(
            experiment.targeting,
            ("(os.isMac) && ((region in ['CA', 'US']) != true)"),
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_with_locales_and_countries_desktop(self):
        locale_ca = LocaleFactory.create(code="en-CA")
        locale_us = LocaleFactory.create(code="en-US")
        country_ca = CountryFactory.create(code="CA")
        country_us = CountryFactory.create(code="US")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            locales=[locale_ca, locale_us],
            countries=[country_ca, country_us],
            languages=[],
        )
        self.assertEqual(
            experiment.targeting,
            ("(os.isMac) && (locale in ['en-CA', 'en-US']) && (region in ['CA', 'US'])"),
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_with_languages_mobile(self):
        language_en = LanguageFactory.create(code="en")
        language_fr = LanguageFactory.create(code="fr")
        language_es = LanguageFactory.create(code="es")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=NimbusExperiment.Application.FENIX,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MOBILE_NEW_USERS,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            languages=[language_en, language_es, language_fr],
        )
        self.assertEqual(
            experiment.targeting,
            "(days_since_install < 7) && (language in ['en', 'es', 'fr'])",
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_with_exclude_languages_mobile(self):
        language_en = LanguageFactory.create(code="en")
        language_fr = LanguageFactory.create(code="fr")
        language_es = LanguageFactory.create(code="es")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=NimbusExperiment.Application.FENIX,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MOBILE_NEW_USERS,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            languages=[language_en, language_es, language_fr],
            exclude_languages=True,
        )
        self.assertEqual(
            experiment.targeting,
            "(days_since_install < 7) && ((language in ['en', 'es', 'fr']) != true)",
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_with_projects(self):
        project_mdn = ProjectFactory.create(slug="mdn")

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=NimbusExperiment.Application.FENIX,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MOBILE_NEW_USERS,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            projects=[
                project_mdn,
            ],
        )
        for project in experiment.projects.all():
            self.assertEqual(
                {"slug": project.slug, "name": project.name},
                {"slug": project_mdn.slug, "name": project_mdn.name},
            )

    def test_targeting_with_sticky_desktop_experiment(self):
        locale_en = LocaleFactory.create(code="en")
        country_ca = CountryFactory.create(code="CA")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_100,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_101,
            targeting_config_slug=NimbusExperiment.TargetingConfig.NO_ENTERPRISE_USERS,
            channels=[NimbusExperiment.Channel.RELEASE],
            languages=[],
            locales=[locale_en],
            countries=[country_ca],
            is_sticky=True,
            is_rollout=False,
        )

        sticky_expression = (
            "("
            "(experiment.slug in activeExperiments) "
            "|| "
            "("
            "(!hasActiveEnterprisePolicies) "
            "&& "
            "(version|versionCompare('100.!') >= 0) "
            "&& (locale in ['en']) "
            "&& (region in ['CA'])"
            ")"
            ")"
        )
        self.assertEqual(
            experiment.targeting,
            (
                '(browserSettings.update.channel in ["release"]) '
                "&& (version|versionCompare('101.*') <= 0) "
                f"&& {sticky_expression}"
            ),
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_with_sticky_desktop_rollout(self):
        locale_en = LocaleFactory.create(code="en")
        country_ca = CountryFactory.create(code="CA")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_100,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_101,
            targeting_config_slug=NimbusExperiment.TargetingConfig.NO_ENTERPRISE_USERS,
            channels=[NimbusExperiment.Channel.RELEASE],
            languages=[],
            locales=[locale_en],
            countries=[country_ca],
            is_sticky=True,
            is_rollout=True,
        )

        sticky_expression = (
            "("
            "(experiment.slug in activeRollouts) "
            "|| "
            "("
            "(!hasActiveEnterprisePolicies) "
            "&& "
            "(version|versionCompare('100.!') >= 0) "
            "&& (locale in ['en']) "
            "&& (region in ['CA'])"
            ")"
            ")"
        )
        self.assertEqual(
            experiment.targeting,
            (
                '(browserSettings.update.channel in ["release"]) '
                "&& (version|versionCompare('101.*') <= 0) "
                f"&& {sticky_expression}"
            ),
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_with_sticky_mobile(self):
        language_en = LanguageFactory.create(code="en")
        country_ca = CountryFactory.create(code="CA")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_100,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_101,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MOBILE_NEW_USERS,
            channel=NimbusExperiment.Channel.RELEASE,
            channels=[],
            languages=[language_en],
            locales=[],
            countries=[country_ca],
            is_sticky=True,
        )

        sticky_expression = (
            "("
            f"('{experiment.slug}' in active_experiments) "
            "|| "
            "("
            "(days_since_install < 7) "
            "&& (app_version|versionCompare('100.!') >= 0) "
            "&& (language in ['en']) "
            "&& (region in ['CA'])"
            ")"
            ")"
        )
        self.assertEqual(
            experiment.targeting,
            f"(app_version|versionCompare('101.*') <= 0) && {sticky_expression}",
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_with_sticky_and_no_advanced_targeting_omits_sticky_expression(
        self,
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            channels=[NimbusExperiment.Channel.RELEASE],
            languages=[],
            locales=[],
            countries=[],
            is_sticky=True,
        )

        self.assertEqual(
            experiment.targeting,
            '(browserSettings.update.channel in ["release"])',
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    @mock_valid_features
    def test_targeting_with_prevent_pref_conflicts_set_prefs_from_feature_values(self):
        Features.clear_cache()
        call_command("load_feature_configs")

        feature = NimbusFeatureConfig.objects.get(
            application=NimbusExperiment.Application.DESKTOP,
            slug="setPrefFeature",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            channels=[NimbusExperiment.Channel.RELEASE],
            languages=[],
            locales=[],
            countries=[],
            prevent_pref_conflicts=True,
            feature_configs=[feature],
        )
        for branch in experiment.branches.all():
            branch.feature_values.all().delete()
            branch.feature_values.create(
                feature_config=feature,
                value=json.dumps({"user": "something"}),
            )

        self.assertEqual(
            experiment.targeting,
            (
                '(browserSettings.update.channel in ["release"]) && '
                "((experiment.slug in activeExperiments) || ("
                "(!('nimbus.user'|preferenceIsUserSet))))"
            ),
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    @mock_valid_features
    def test_targeting_with_prevent_pref_conflicts_invalid_json(self):
        Features.clear_cache()
        call_command("load_feature_configs")

        feature = NimbusFeatureConfig.objects.get(
            application=NimbusExperiment.Application.DESKTOP,
            slug="setPrefFeature",
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            channels=[NimbusExperiment.Channel.RELEASE],
            languages=[],
            locales=[],
            countries=[],
            prevent_pref_conflicts=True,
            feature_configs=[feature],
        )
        for branch in experiment.branches.all():
            branch.feature_values.all().delete()
            branch.feature_values.create(
                feature_config=feature,
                value="invalid json !@#$",
            )

        self.assertEqual(
            experiment.targeting,
            '(browserSettings.update.channel in ["release"])',
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    @mock_valid_features
    def test_targeting_without_prevent_pref_conflicts_sets_prefs(self):
        Features.clear_cache()
        call_command("load_feature_configs")

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            channels=[NimbusExperiment.Channel.RELEASE],
            languages=[],
            locales=[],
            countries=[],
            prevent_pref_conflicts=False,
            feature_configs=[
                NimbusFeatureConfig.objects.get(
                    application=NimbusExperiment.Application.DESKTOP,
                    slug="oldSetPrefFeature",
                )
            ],
        )

        self.assertEqual(
            experiment.targeting,
            ('(browserSettings.update.channel in ["release"])'),
        )
        validate_jexl_expr(experiment.targeting, experiment.application)

    @parameterized.expand(
        [
            ("not json",),
            (json.dumps(["list", "not", "dict"]),),
            (json.dumps({"prefs": "not a dict"}),),
        ]
    )
    def test_get_branch_pref_flips_prefs_ignores_malformed_values(self, value):
        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[prefflips_feature],
        )

        for branch in experiment.branches.all():
            feature_value = branch.feature_values.get(feature_config=prefflips_feature)
            feature_value.value = value
            feature_value.save()

        self.assertEqual(experiment.get_branch_pref_flips_prefs(), set())

    @parameterized.expand(
        [
            (application, require, exclude, expected_targeting)
            for (application, (require, exclude, expected_targeting)) in [
                *product(
                    list(NimbusExperiment.Application),
                    [
                        ([], [], "true"),
                        ([("foo", None)], [], "((('foo' in enrollments)))"),
                        ([], [("bar", None)], "(('bar' in enrollments) == false)"),
                        (
                            [("foo", None), ("bar", None)],
                            [("baz", None)],
                            (
                                "(('baz' in enrollments) == false) "
                                "&& ((('foo' in enrollments) || ('bar' in enrollments)))"
                            ),
                        ),
                    ],
                ),
                *[
                    (
                        NimbusExperiment.Application.DESKTOP,
                        (
                            [("foo", "control")],
                            [],
                            "(((enrollmentsMap['foo'] == 'control')))",
                        ),
                    ),
                    (
                        NimbusExperiment.Application.DESKTOP,
                        (
                            [],
                            [("foo", "control")],
                            "((enrollmentsMap['foo'] == 'control') == false)",
                        ),
                    ),
                ],
                *product(
                    [
                        app
                        for app in NimbusExperiment.Application
                        if app != NimbusExperiment.Application.DESKTOP
                    ],
                    [
                        (
                            [("foo", "control")],
                            [],
                            "(((enrollments_map['foo'] == 'control')))",
                        ),
                        (
                            [],
                            [("foo", "control")],
                            "((enrollments_map['foo'] == 'control') == false)",
                        ),
                    ],
                ),
            ]
        ]
    )
    def test_targeting_excluded_required_experiments_branches(
        self, application, require, exclude, expected_targeting
    ):
        experiments = {
            slug: NimbusExperimentFactory.create_with_lifecycle(
                NimbusExperimentFactory.Lifecycles.CREATED,
                application=application,
                slug=slug,
                firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            )
            for slug in ("foo", "bar", "baz")
        }

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            slug="slug",
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
        )
        for required_slug, required_branch_slug in require:
            NimbusExperimentBranchThroughRequired.objects.create(
                parent_experiment=experiment,
                child_experiment=experiments[required_slug],
                branch_slug=required_branch_slug,
            )
        for excluded_slug, excluded_branch_slug in exclude:
            NimbusExperimentBranchThroughExcluded.objects.create(
                parent_experiment=experiment,
                child_experiment=experiments[excluded_slug],
                branch_slug=excluded_branch_slug,
            )

        self.assertEqual(experiment.targeting, expected_targeting)
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_targeting_uses_published_targeting_string(self):
        published_targeting = "published targeting jexl"
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            published_dto={"targeting": published_targeting},
        )
        self.assertEqual(experiment.targeting, published_targeting)

    def test_targeting_with_missing_published_targeting(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            published_dto={"other_field": "some value"},
        )
        self.assertEqual(
            experiment.targeting, NimbusExperiment.PUBLISHED_TARGETING_MISSING
        )

    def test_targeting_config_returns_config_with_valid_slug(self):
        experiment = NimbusExperimentFactory.create()
        self.assertEqual(
            experiment.targeting_config,
            NimbusExperiment.TARGETING_CONFIGS[
                NimbusExperiment.TargetingConfig.NO_TARGETING
            ],
        )

    def test_targeting_config_returns_None_with_invalid_slug(self):
        experiment = NimbusExperimentFactory.create(targeting_config_slug="invalid slug")
        self.assertIsNone(experiment.targeting_config)

    @parameterized.expand(
        [
            (True, NimbusExperiment.Application.DESKTOP, True),
            (False, NimbusExperiment.Application.DESKTOP, False),
            (None, NimbusExperiment.Application.DESKTOP, False),
        ]
    )
    def test_targeting_with_risk_ai_desktop(
        self, risk_ai, application, should_include_targeting
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=application,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_148,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            risk_ai=risk_ai,
        )
        ai_targeting_expr = "'browser.ai.control.default'|preferenceValue == 'available'"
        if should_include_targeting:
            self.assertIn(ai_targeting_expr, experiment.targeting)
        else:
            self.assertNotIn(ai_targeting_expr, experiment.targeting)
        validate_jexl_expr(experiment.targeting, experiment.application)

    @parameterized.expand(
        [
            (True, NimbusExperiment.Application.FENIX, True),
            (True, NimbusExperiment.Application.IOS, True),
            (False, NimbusExperiment.Application.FENIX, False),
            (None, NimbusExperiment.Application.IOS, False),
        ]
    )
    def test_targeting_with_risk_ai_mobile(
        self, risk_ai, application, should_include_targeting
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=application,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_151,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            risk_ai=risk_ai,
        )
        mobile_ai_targeting_expr = "user_disabled_ai == false"
        desktop_ai_targeting_expr = (
            "'browser.ai.control.default'|preferenceValue == 'available'"
        )
        if should_include_targeting:
            self.assertIn(mobile_ai_targeting_expr, experiment.targeting)
        else:
            self.assertNotIn(mobile_ai_targeting_expr, experiment.targeting)
        self.assertNotIn(desktop_ai_targeting_expr, experiment.targeting)
        validate_jexl_expr(experiment.targeting, experiment.application)

    def test_start_date_returns_None_for_not_started_experiment(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        self.assertIsNone(experiment.start_date)

    def test_proposed_release_date_returns_None_for_not_started_experiment(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        self.assertIsNone(experiment.proposed_release_date)

    def test_end_date_returns_None_for_not_ended_experiment(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        self.assertIsNone(experiment.end_date)

    def test_launch_month_returns_release_date_month_for_started_first_run_experiment(
        self,
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            proposed_release_date=datetime.date.today() + datetime.timedelta(days=1),
            is_first_run=True,
        )

        self.assertIsNotNone(experiment.proposed_release_date)
        self.assertEqual(
            experiment.launch_month, experiment.proposed_release_date.strftime("%B")
        )

    @parameterized.expand([[True, datetime.date.today()], [False, None]])
    def test_release_date_for_first_run_experiment(self, first_run, expected_value):
        release_date = datetime.date.today()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            proposed_release_date=release_date,
            is_first_run=first_run,
        )

        self.assertEqual(experiment.release_date, expected_value)
        self.assertEqual(experiment.proposed_release_date, release_date)

    def test_launch_month_returns_enrollment_start_date(self):
        release_date = datetime.date.today()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            proposed_release_date=release_date,
            is_first_run=True,
        )

        self.assertEqual(experiment.release_date, release_date)
        self.assertEqual(experiment.launch_month, experiment.release_date.strftime("%B"))

    @parameterized.expand(
        [
            [NimbusExperiment.Status.LIVE],
            [NimbusExperiment.Status.COMPLETE],
        ]
    )
    def test_start_date_uses_most_recent_start_change_without_cache(self, status):
        experiment = NimbusExperimentFactory.create(status=status)
        NimbusChangeLogFactory(
            experiment=experiment,
            old_status=NimbusExperiment.Status.DRAFT,
            new_status=NimbusExperiment.Status.LIVE,
            changed_on=datetime.datetime.now() + datetime.timedelta(days=1),
        )
        start_change = NimbusChangeLogFactory(
            experiment=experiment,
            old_status=NimbusExperiment.Status.DRAFT,
            new_status=NimbusExperiment.Status.LIVE,
            changed_on=datetime.datetime.now() + datetime.timedelta(days=2),
        )
        self.assertEqual(experiment.start_date, start_change.changed_on.date())

    @parameterized.expand(
        [
            [NimbusExperiment.Status.LIVE],
            [NimbusExperiment.Status.COMPLETE],
        ]
    )
    def test_start_date_uses_cached_start_date(self, status):
        cached_date = datetime.date(2022, 1, 1)
        changelog_date = datetime.date(2022, 1, 2)

        experiment = NimbusExperimentFactory.create(status=status)
        experiment._start_date = cached_date
        experiment.save()

        NimbusChangeLogFactory(
            experiment=experiment,
            old_status=NimbusExperiment.Status.DRAFT,
            new_status=NimbusExperiment.Status.LIVE,
            changed_on=changelog_date,
        )

        self.assertEqual(experiment.start_date, cached_date)

    def test_end_date_uses_most_recent_end_change_without_cache(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.COMPLETE
        )
        NimbusChangeLogFactory(
            experiment=experiment,
            old_status=NimbusExperiment.Status.LIVE,
            new_status=NimbusExperiment.Status.COMPLETE,
            changed_on=datetime.datetime.now() + datetime.timedelta(days=1),
        )
        end_change = NimbusChangeLogFactory(
            experiment=experiment,
            old_status=NimbusExperiment.Status.LIVE,
            new_status=NimbusExperiment.Status.COMPLETE,
            changed_on=datetime.datetime.now() + datetime.timedelta(days=2),
        )
        self.assertEqual(experiment.end_date, end_change.changed_on.date())

    def test_end_date_uses_cached_end_date(self):
        cached_date = datetime.date(2022, 1, 1)
        changelog_date = datetime.date(2022, 1, 2)

        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.COMPLETE
        )
        experiment._end_date = cached_date
        experiment.save()

        NimbusChangeLogFactory(
            experiment=experiment,
            old_status=NimbusExperiment.Status.LIVE,
            new_status=NimbusExperiment.Status.COMPLETE,
            changed_on=changelog_date,
        )

        self.assertEqual(experiment.end_date, cached_date)

    def test_days_of_enrollment(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            start_date=datetime.date.today() - datetime.timedelta(days=2),
        )
        self.assertEqual(experiment.days_since_enrollment_start, 2)

    def test_enrollment_completion_percent(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            _enrollment_end_date=datetime.date.today() + datetime.timedelta(days=8),
            start_date=datetime.date.today() - datetime.timedelta(days=2),
        )
        self.assertEqual(experiment.enrollment_percent_completion, 20)

    def test_days_of_observation(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            _enrollment_end_date=datetime.date.today() - datetime.timedelta(days=4),
        )
        self.assertEqual(experiment.days_since_observation_start, 4)

    def test_observation_completion_percent(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            _computed_end_date=datetime.date.today() + datetime.timedelta(days=9),
            _enrollment_end_date=datetime.date.today() - datetime.timedelta(days=1),
        )
        self.assertEqual(experiment.observation_percent_completion, 10)

    def test_enrollment_duration_for_ended_experiment(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_first_run=True,
            proposed_release_date=datetime.date.today() + datetime.timedelta(days=1),
        )

        expected_enrollment_duration = "{start} to {end}".format(
            start=experiment.proposed_release_date.strftime("%Y-%m-%d"),
            end=experiment.computed_end_date.strftime("%Y-%m-%d"),
        )
        self.assertEqual(experiment.enrollment_duration, expected_enrollment_duration)

    def test_enrollment_duration_for_not_started_experiment(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )

        self.assertEqual(experiment.enrollment_duration, experiment.proposed_duration)

    def test_end_date_uses_most_recent_end_change(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.COMPLETE
        )
        NimbusChangeLogFactory(
            experiment=experiment,
            old_status=NimbusExperiment.Status.LIVE,
            new_status=NimbusExperiment.Status.COMPLETE,
            changed_on=datetime.datetime.now() + datetime.timedelta(days=1),
        )
        end_change = NimbusChangeLogFactory(
            experiment=experiment,
            old_status=NimbusExperiment.Status.LIVE,
            new_status=NimbusExperiment.Status.COMPLETE,
            changed_on=datetime.datetime.now() + datetime.timedelta(days=2),
        )
        self.assertEqual(experiment.end_date, end_change.changed_on.date())

    def test_proposed_end_date_returns_None_for_not_started_experiment(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        self.assertIsNone(experiment.proposed_end_date)

    def test_proposed_end_date_returns_start_date_plus_duration(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            proposed_duration=10,
            with_latest_change_now=True,
        )
        self.assertEqual(
            experiment.proposed_end_date,
            datetime.date.today() + datetime.timedelta(days=10),
        )

    def test_should_end_returns_False_before_proposed_end_date(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            proposed_duration=10,
            with_latest_change_now=True,
        )
        self.assertFalse(experiment.should_end)

    def test_should_end_returns_True_after_proposed_end_date(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            is_first_run=True,
            proposed_release_date=datetime.date.today() - datetime.timedelta(days=10),
            proposed_duration=10,
        )
        self.assertTrue(experiment.should_end)

    def test_should_end_enrollment_returns_False_before_proposed_enrollment_end_date(
        self,
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            proposed_enrollment=10,
            with_latest_change_now=True,
        )
        self.assertFalse(experiment.should_end_enrollment)

    def test_first_run_end_enrollment_returns_True_after_proposed_enrollment_end_date(
        self,
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            is_first_run=True,
            proposed_release_date=datetime.date.today() - datetime.timedelta(days=10),
            proposed_enrollment=10,
        )
        self.assertTrue(experiment.should_end_enrollment)

    def test_end_enrollment_returns_True_after_proposed_enrollment_end_date(
        self,
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            start_date=datetime.date.today() - datetime.timedelta(days=10),
            proposed_enrollment=10,
        )
        self.assertTrue(experiment.should_end_enrollment)

    def test_computed_enrollment_days_returns_changed_on_minus_start_date(self):
        expected_days = 3
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PAUSING_APPROVE_APPROVE,
            start_date=datetime.date.today() - datetime.timedelta(days=expected_days),
        )

        experiment.changes.filter(experiment_data__is_paused=True).update(
            changed_on=datetime.datetime.now()
        )

        self.assertEqual(
            experiment.computed_enrollment_days,
            expected_days,
        )

    def test_computed_enrollment_days_uses_end_date_without_pause_with_start_date(self):
        expected_days = 5
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE_WITHOUT_PAUSE,
            proposed_enrollment=99,
            start_date=datetime.date.today() - datetime.timedelta(days=expected_days),
            end_date=datetime.date.today(),
        )

        self.assertEqual(
            experiment.computed_enrollment_days,
            expected_days,
        )

    def test_computed_enrollment_days_returns_fallback(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )

        self.assertEqual(
            experiment.computed_enrollment_days,
            experiment.proposed_enrollment,
        )

    def test_computed_dates_on_stale_instance_do_not_overwrite_status(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PAUSING_APPROVE_WAITING,
            is_first_run=False,
        )
        stale_experiment = NimbusExperiment.objects.get(id=experiment.id)

        experiment.status_next = None
        experiment.publish_status = NimbusExperiment.PublishStatus.IDLE
        experiment.save()
        generate_nimbus_changelog(experiment, experiment.owner, "updated in kinto")

        self.assertIsNone(stale_experiment._enrollment_end_date)
        start_date = stale_experiment.start_date
        self.assertIsNotNone(start_date)
        self.assertEqual(
            stale_experiment.computed_enrollment_days,
            (timezone.now().date() - start_date).days,
        )
        self.assertFalse(stale_experiment.results_ready)
        self.assertIsNotNone(stale_experiment.computed_end_date)

        experiment.refresh_from_db()
        self.assertEqual(experiment.status, NimbusExperiment.Status.LIVE)
        self.assertIsNone(experiment.status_next)
        self.assertEqual(experiment.publish_status, NimbusExperiment.PublishStatus.IDLE)
        self.assertIsNone(experiment._enrollment_end_date)

    @parameterized.expand(
        [
            (NimbusExperimentFactory.Lifecycles.PAUSING_REVIEW_REQUESTED,),
            (NimbusExperimentFactory.Lifecycles.PAUSING_APPROVE,),
            (NimbusExperimentFactory.Lifecycles.PAUSING_APPROVE_WAITING,),
        ]
    )
    def test_computed_enrollment_days_returns_fallback_while_pause_pending_approval(
        self,
        lifecycle,
    ):
        expected_days = 99
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle,
            # Setting the span shouldn't apply while pending approval
            is_first_run=True,
            proposed_release_date=datetime.date.today() - datetime.timedelta(days=5),
            proposed_enrollment=expected_days,
        )

        experiment.changes.filter(experiment_data__is_paused=True).update(
            changed_on=datetime.datetime.now()
        )
        self.assertEqual(
            experiment.computed_enrollment_days,
            expected_days,
        )

    def test_computed_enrollment_days_returns_duration_if_is_paused_missing(self):
        expected_days = 99
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_PAUSED,
            proposed_enrollment=expected_days,
        )
        experiment.changes.filter(experiment_data__is_paused=True).update(
            experiment_data={}
        )
        self.assertEqual(
            experiment.computed_enrollment_days,
            expected_days,
        )

    def test_computed_enrollment_days_returns_duration_if_experiment_data_is_none(self):
        expected_days = 99
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_PAUSED,
            proposed_enrollment=expected_days,
        )
        experiment.changes.filter(experiment_data__is_paused=True).update(
            experiment_data=None
        )
        self.assertEqual(
            experiment.computed_enrollment_days,
            expected_days,
        )

    def test_computed_enrollment_end_date_returns_start_date_plus_enrollment_days(
        self,
    ):
        start_date = datetime.date(2022, 1, 1)
        enrollment_end_date = start_date + datetime.timedelta(days=7)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PAUSING_APPROVE_APPROVE,
            start_date=start_date,
            proposed_release_date=None,
            proposed_enrollment=7,
        )

        experiment.changes.filter(experiment_data__is_paused=True).update(
            changed_on=enrollment_end_date
        )

        self.assertEqual(
            experiment.computed_enrollment_end_date,
            enrollment_end_date,
        )

    def test_computed_enrollment_end_date_returns_fallback(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )

        self.assertIsNone(experiment.computed_enrollment_end_date)

    def test_actual_enrollment_end_date_returns_none_before_enrollment_end(self):
        start_date = datetime.date(2022, 1, 1)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            start_date=start_date,
            proposed_enrollment=2,
        )

        self.assertIsNone(experiment.actual_enrollment_end_date)

    def test_actual_enrollment_end_date_returns_date_after_enrollment_end(self):
        start_date = datetime.date(2022, 1, 1)
        enrollment_end_date = datetime.date(2022, 1, 5)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_PAUSED,
            start_date=start_date,
            proposed_enrollment=2,
            _enrollment_end_date=enrollment_end_date,
        )

        self.assertEqual(experiment.actual_enrollment_end_date, enrollment_end_date)

    def test_computed_duration_days_returns_end_date_minus_start_date(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            proposed_duration=10,
            start_date=datetime.date.today() - datetime.timedelta(days=7),
            proposed_release_date=None,
            end_date=datetime.date.today(),
        )

        self.assertEqual(
            experiment.computed_duration_days,
            7,
        )

    def test_computed_duration_days_returns_fallback(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )

        self.assertEqual(
            experiment.computed_duration_days,
            experiment.proposed_duration,
        )

    def test_computed_end_date_returns_None_for_draft(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )

        self.assertIsNone(experiment.computed_end_date)

    def test_computed_end_date_returns_proposed(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_PAUSED,
        )

        self.assertEqual(
            experiment.computed_end_date,
            experiment.proposed_end_date,
        )

    def test_computed_end_date_returns_actual(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
        )

        self.assertEqual(
            experiment.computed_end_date,
            experiment.end_date,
        )

    def test_computed_end_date_returns_proposed_with_actual_enrollment_duration(self):
        start_date = datetime.date(2022, 1, 1)
        enrollment_end_date = datetime.date(2022, 1, 5)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_PAUSED,
            start_date=start_date,
            proposed_enrollment=2,
            _enrollment_end_date=enrollment_end_date,
        )

        self.assertEqual(experiment.actual_enrollment_end_date, enrollment_end_date)
        additional_enrollment_days = (
            experiment.actual_enrollment_end_date - experiment.start_date
        ).days - experiment.proposed_enrollment

        self.assertEqual(
            experiment.computed_end_date,
            experiment.start_date
            + datetime.timedelta(
                days=(experiment.proposed_duration + additional_enrollment_days)
            ),
        )

    def test_computed_end_date_with_past_cached_date_recomputes(self):
        start_date = datetime.date(2022, 1, 1)
        enrollment_end_date = datetime.date(2022, 1, 5)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_PAUSED,
            start_date=start_date,
            proposed_enrollment=2,
            _enrollment_end_date=enrollment_end_date,
            _computed_end_date=(start_date - datetime.timedelta(days=1)),
        )

        self.assertEqual(experiment.actual_enrollment_end_date, enrollment_end_date)
        additional_enrollment_days = (
            experiment.actual_enrollment_end_date - experiment.start_date
        ).days - experiment.proposed_enrollment

        self.assertEqual(
            experiment.computed_end_date,
            experiment.start_date
            + datetime.timedelta(
                days=(experiment.proposed_duration + additional_enrollment_days)
            ),
        )

    def test_draft_date_uses_first_changelog_if_no_start_date(self):
        experiment = NimbusExperimentFactory.create(_start_date=None)
        first_changelog = NimbusChangeLogFactory.create(
            experiment=experiment, changed_on=datetime.datetime(2023, 2, 1)
        )
        self.assertEqual(experiment.draft_date, first_changelog.changed_on.date())

    def test_preview_date_returns_first_preview_change(self):
        experiment = NimbusExperimentFactory.create()
        preview_change = NimbusChangeLogFactory.create(
            experiment=experiment,
            old_status=NimbusExperiment.Status.DRAFT,
            new_status=NimbusExperiment.Status.PREVIEW,
            changed_on=datetime.datetime(2023, 3, 1),
        )
        self.assertEqual(experiment.preview_date, preview_change.changed_on.date())

    def test_preview_date_returns_none_if_no_preview_status(self):
        experiment = NimbusExperimentFactory.create()
        NimbusChangeLogFactory.create(
            experiment=experiment,
            old_status=NimbusExperiment.Status.DRAFT,
            new_status=NimbusExperiment.Status.DRAFT,
            changed_on=datetime.datetime(2023, 4, 1),
        )
        self.assertIsNone(experiment.preview_date)

    def test_review_date_returns_first_review_change(self):
        experiment = NimbusExperimentFactory.create()
        review_change = NimbusChangeLogFactory.create(
            experiment=experiment,
            old_publish_status=NimbusExperiment.Status.PREVIEW,
            new_publish_status=NimbusExperiment.PublishStatus.REVIEW,
            changed_on=datetime.datetime(2023, 5, 1),
        )
        self.assertEqual(experiment.review_date, review_change.changed_on.date())

    def test_review_date_returns_none_if_no_review_status(self):
        experiment = NimbusExperimentFactory.create()
        NimbusChangeLogFactory.create(
            experiment=experiment,
            old_publish_status=NimbusExperiment.Status.DRAFT,
            new_publish_status=NimbusExperiment.Status.PREVIEW,
            changed_on=datetime.datetime(2023, 6, 1),
        )
        self.assertIsNone(experiment.review_date)

    def test_computed_draft_and_preview_days_returns_correct_difference(self):
        experiment = NimbusExperimentFactory.create()
        NimbusChangeLogFactory.create(
            experiment=experiment,
            new_status=NimbusExperiment.Status.DRAFT,
            changed_on=datetime.datetime(2023, 1, 1),
        )
        NimbusChangeLogFactory.create(
            experiment=experiment,
            old_status=NimbusExperiment.Status.DRAFT,
            new_status=NimbusExperiment.Status.PREVIEW,
            changed_on=datetime.datetime(2023, 1, 5),
        )
        NimbusChangeLogFactory.create(
            experiment=experiment,
            old_publish_status=NimbusExperiment.Status.PREVIEW,
            new_publish_status=NimbusExperiment.PublishStatus.REVIEW,
            changed_on=datetime.datetime(2023, 1, 12),
        )

        self.assertEqual(experiment.computed_draft_days, 4)
        self.assertEqual(experiment.computed_preview_days, 7)

    def test_computed_draft_days_returns_correct_difference_if_preview_is_none(self):
        experiment = NimbusExperimentFactory.create()
        NimbusChangeLogFactory.create(
            experiment=experiment,
            new_status=NimbusExperiment.Status.DRAFT,
            changed_on=datetime.datetime(2023, 1, 1),
        )
        NimbusChangeLogFactory.create(
            experiment=experiment,
            old_publish_status=NimbusExperiment.Status.DRAFT,
            new_publish_status=NimbusExperiment.PublishStatus.REVIEW,
            changed_on=datetime.datetime(2023, 1, 8),
        )
        self.assertEqual(experiment.computed_draft_days, 7)

    def test_computed_preview_and_review_days_returns_none_if_none(self):
        experiment = NimbusExperimentFactory.create()
        NimbusChangeLogFactory.create(
            experiment=experiment,
            new_status=NimbusExperiment.Status.DRAFT,
            changed_on=datetime.datetime(2023, 1, 1),
        )
        self.assertIsNone(experiment.computed_preview_days)
        self.assertIsNone(experiment.computed_review_days)

    def test_computed_review_days_returns_correct_difference(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle=NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            start_date=datetime.date(2021, 1, 5),
        )
        self.assertEqual(experiment.computed_review_days, 3)

    def test_timeline_dates_includes_correct_status_dates_and_flags(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle=NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            proposed_enrollment=2,
            start_date=datetime.date(2021, 1, 4),
            _enrollment_end_date=datetime.date(2021, 1, 6),
            end_date=datetime.date(2021, 1, 8),
        )
        NimbusChangeLogFactory.create(
            experiment=experiment,
            new_status=NimbusExperiment.Status.DRAFT,
            changed_on=datetime.datetime(2021, 1, 1),
        )

        NimbusChangeLogFactory.create(
            experiment=experiment,
            old_status=NimbusExperiment.Status.DRAFT,
            new_status=NimbusExperiment.Status.PREVIEW,
            changed_on=datetime.datetime(2021, 1, 2),
        )

        NimbusChangeLogFactory.create(
            experiment=experiment,
            old_publish_status=NimbusExperiment.Status.PREVIEW,
            new_publish_status=NimbusExperiment.PublishStatus.REVIEW,
            changed_on=datetime.datetime(2021, 1, 2),
        )
        timeline = experiment.timeline()
        expected_timeline = [
            {
                "label": "Draft",
                "date": experiment.draft_date,
                "is_active": False,
                "days": 1,
                "tooltip": NimbusUIConstants.TIMELINE_TOOLTIPS["Draft"],
            },
            {
                "label": "Preview",
                "date": experiment.preview_date,
                "is_active": False,
                "days": 0,
                "tooltip": NimbusUIConstants.TIMELINE_TOOLTIPS["Preview"],
            },
            {
                "label": "Review",
                "date": experiment.review_date,
                "is_active": False,
                "days": 2,
                "tooltip": NimbusUIConstants.TIMELINE_TOOLTIPS["Review"],
            },
            {
                "label": NimbusConstants.ENROLLMENT,
                "date": experiment.start_date,
                "is_active": False,
                "days": 2,
                "tooltip": NimbusUIConstants.TIMELINE_TOOLTIPS["Enrollment"],
            },
            {
                "label": NimbusConstants.OBSERVATION,
                "date": experiment._enrollment_end_date,
                "is_active": False,
                "days": 2,
                "tooltip": NimbusUIConstants.TIMELINE_TOOLTIPS["Observation"],
            },
            {
                "label": "Complete",
                "date": experiment.computed_end_date,
                "is_active": True,
                "days": 4,
                "tooltip": NimbusUIConstants.TIMELINE_TOOLTIPS["Complete"],
            },
        ]

        for i, expected in enumerate(expected_timeline):
            self.assertEqual(timeline[i]["label"], expected["label"])
            self.assertEqual(timeline[i]["date"], expected["date"])
            self.assertEqual(timeline[i]["is_active"], expected["is_active"])
            self.assertEqual(timeline[i].get("days"), expected["days"])
            self.assertEqual(timeline[i].get("tooltip"), expected["tooltip"])

    @parameterized.expand(
        [
            # Draft
            (
                {
                    "status": NimbusConstants.Status.DRAFT,
                    "lifecycle": NimbusExperimentFactory.Lifecycles.CREATED,
                },
                1,
            ),
            # Preview
            (
                {
                    "status": NimbusConstants.Status.PREVIEW,
                    "lifecycle": NimbusExperimentFactory.Lifecycles.PREVIEW,
                },
                2,
            ),
            # Review
            (
                {
                    "status": NimbusConstants.Status.PREVIEW,
                    "publish_status": NimbusConstants.PublishStatus.REVIEW,
                    "lifecycle": NimbusExperimentFactory.Lifecycles.LAUNCH_REVIEW_REQUESTED,  # noqa E501
                },
                3,
            ),
            # Enrollment
            (
                {
                    "status": NimbusConstants.Status.LIVE,
                    "lifecycle": NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
                },
                4,
            ),
            # Observation
            (
                {
                    "status": NimbusConstants.Status.LIVE,
                    "published_dto": {"isEnrollmentPaused": True},
                    "lifecycle": NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
                },
                5,
            ),
            # Complete
            (
                {
                    "status": NimbusConstants.Status.COMPLETE,
                    "lifecycle": NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,  # noqa E501
                },
                6,
            ),
            # Rollout timeline items
            # Draft
            (
                {
                    "status": NimbusConstants.Status.DRAFT,
                    "lifecycle": NimbusExperimentFactory.Lifecycles.CREATED,
                    "is_rollout": True,
                },
                1,
            ),
            # Preview
            (
                {
                    "status": NimbusConstants.Status.PREVIEW,
                    "lifecycle": NimbusExperimentFactory.Lifecycles.PREVIEW,
                    "is_rollout": True,
                },
                2,
            ),
            # Review
            (
                {
                    "publish_status": NimbusConstants.PublishStatus.REVIEW,
                    "status": NimbusConstants.Status.PREVIEW,
                    "lifecycle": NimbusExperimentFactory.Lifecycles.LAUNCH_REVIEW_REQUESTED,  # noqa E501
                    "is_rollout": True,
                },
                3,
            ),
            # Enrollment
            (
                {
                    "status": NimbusConstants.Status.LIVE,
                    "lifecycle": NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
                    "is_rollout": True,
                },
                4,
            ),
            # Complete
            (
                {
                    "status": NimbusConstants.Status.COMPLETE,
                    "lifecycle": NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,  # noqa E501
                    "is_rollout": True,
                },
                6,
            ),
        ]
    )
    def test_experiment_active_status_returns_correct_timeline_state(
        self, experiment_kwargs, expected_step
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(**experiment_kwargs)

        self.assertEqual(experiment.experiment_active_status, expected_step)

    def test_timeline_dates_complete_is_active_when_status_is_complete(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle=NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            end_date=datetime.date(2023, 7, 1),
        )
        timeline = experiment.timeline()
        self.assertTrue(
            timeline[-1]["is_active"]
        )  # Check if the last status "Complete" is active
        self.assertEqual(timeline[-1]["date"], experiment.end_date)

    def test_get_sidebar_results_sections_with_no_available_metadata(self):
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment.results_data = {
            "v3": {
                "overall": {},
                "metadata": None,
            }
        }
        experiment.save()

        sections = experiment.results_sidebar_sections()
        base_expected_sections = {
            "title": "Overview",
            "subitems": [
                {"title": "Hypothesis"},
                {"title": "Branch overview"},
                {"title": "Key takeaways"},
                {"title": "Next steps"},
                {"title": "Project Impact"},
            ],
        }

        self.assertIn(base_expected_sections, sections)

    @parameterized.expand(
        [
            (
                "Draft",
                {
                    "status": NimbusExperiment.Status.DRAFT,
                    "proposed_enrollment": 2,
                    "_enrollment_end_date": None,
                },
                ["Overview", "Branches", "Metrics", "Audience"],
            ),
            (
                "Live Rollout (enrolling)",
                {
                    "lifecycle": (
                        NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE
                    ),
                    "proposed_enrollment": 2,
                    "_enrollment_end_date": timezone.now().date()
                    + datetime.timedelta(days=2),
                    "is_rollout": True,
                    "status": NimbusExperiment.Status.LIVE,
                },
                ["Audience"],
            ),
            (
                "Preview",
                {
                    "status": NimbusExperiment.Status.PREVIEW,
                    "proposed_enrollment": 2,
                    "_enrollment_end_date": None,
                },
                [],
            ),
            (
                "Complete",
                {
                    "lifecycle": (
                        NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE
                    ),
                    "proposed_enrollment": 2,
                    "_enrollment_end_date": datetime.date(2023, 12, 1),
                },
                [],
            ),
        ]
    )
    def test_sidebar_links_editable_states(
        self, label, experiment_kwargs, enabled_titles
    ):
        if "lifecycle" in experiment_kwargs:
            experiment = NimbusExperimentFactory.create_with_lifecycle(
                **experiment_kwargs
            )
        else:
            experiment = NimbusExperimentFactory.create(**experiment_kwargs)

        links = experiment.sidebar_links(current_path=experiment.get_detail_url())
        editable_titles = ["Overview", "Branches", "Metrics", "Audience"]

        for link in links:
            if link.get("is_header"):
                continue
            if link["title"] in editable_titles:
                if link["title"] in enabled_titles:
                    self.assertFalse(
                        link["disabled"], f"{label}: {link['title']} should be enabled"
                    )
                else:
                    self.assertTrue(
                        link["disabled"], f"{label}: {link['title']} should be disabled"
                    )

    def test_sidebar_links_sets_active_flag_correctly(self):
        experiment = NimbusExperimentFactory.create(status=NimbusExperiment.Status.DRAFT)
        all_paths = {
            "Summary": experiment.get_detail_url(),
            "History": experiment.get_history_url(),
            "Overview": experiment.get_update_overview_url(),
            "Branches": experiment.get_update_branches_url(),
            "Metrics": experiment.get_update_metrics_url(),
            "Audience": experiment.get_update_audience_url(),
        }

        for title, path in all_paths.items():
            links = experiment.sidebar_links(current_path=path)
            for link in links:
                if link.get("is_header"):
                    continue
                if link["title"] == title:
                    self.assertTrue(
                        link["active"], f"{title} should be active for path {path}"
                    )
                else:
                    self.assertFalse(
                        link["active"],
                        f"{link['title']} should not be active for path {path}",
                    )

    def test_conclusion_recommendation_labels(self):
        recommendations = list(NimbusConstants.ConclusionRecommendation)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle=NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            end_date=datetime.date(2023, 7, 1),
            conclusion_recommendations=recommendations,
        )

        expected_labels = [
            "Rerun",
            "Graduate",
            "Change course",
            "Stop",
            "Run follow ups",
            "None",
        ]

        self.assertEqual(experiment.conclusion_recommendation_labels, expected_labels)

    def test_empty_conclusion_recommendations(self):
        experiment = NimbusExperimentFactory.create(conclusion_recommendations=[])

        self.assertEqual(experiment.conclusion_recommendation_labels, [])

    def test_monitoring_dashboard_url_is_valid_when_experiment_not_begun(self):
        experiment = NimbusExperimentFactory.create(
            slug="experiment",
            status=NimbusExperiment.Status.DRAFT,
            is_rollout=False,
        )

        from_date = datetime.date.today() - datetime.timedelta(days=1)
        to_date = datetime.date.today() + datetime.timedelta(days=1)

        self.assertEqual(
            experiment.monitoring_dashboard_url,
            settings.MONITORING_URL.format(
                slug=experiment.slug,
                from_date=from_date.strftime("%Y-%m-%d"),
                to_date=to_date.strftime("%Y-%m-%d"),
            ),
        )

    @parameterized.expand(
        [
            NimbusExperiment.Status.DRAFT,
            NimbusExperiment.Status.COMPLETE,
            NimbusExperiment.Status.LIVE,
            NimbusExperiment.Status.PREVIEW,
        ]
    )
    def test_monitoring_dashboard_returns_url_when_rollout(self, status):
        experiment = NimbusExperimentFactory.create(
            slug="experiment",
            status=status,
            is_rollout=True,
        )

        from_date = datetime.date.today() - datetime.timedelta(days=1)
        to_date = datetime.date.today() + datetime.timedelta(days=1)

        self.assertEqual(
            experiment.monitoring_dashboard_url,
            settings.MONITORING_URL.format(
                slug=experiment.slug,
                from_date=from_date.strftime("%Y-%m-%d"),
                to_date=to_date.strftime("%Y-%m-%d"),
            ),
        )

    def test_monitoring_dashboard_url_returns_url_when_experiment_has_begun(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            slug="experiment",
            start_date=datetime.date(2019, 5, 1),
            status=NimbusExperiment.Status.LIVE,
            is_rollout=False,
        )

        from_date = datetime.date(2019, 4, 30)
        to_date = datetime.date.today() + datetime.timedelta(days=1)

        self.assertEqual(
            experiment.monitoring_dashboard_url,
            settings.MONITORING_URL.format(
                slug=experiment.slug,
                from_date=from_date.strftime("%Y-%m-%d"),
                to_date=to_date.strftime("%Y-%m-%d"),
            ),
        )

    def test_monitoring_dashboard_url_returns_url_when_experiment_is_complete(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            start_date=datetime.date(2019, 5, 1),
            end_date=datetime.date(2019, 5, 10),
            slug="experiment",
            status=NimbusExperiment.Status.COMPLETE,
            is_rollout=False,
        )

        from_date = datetime.date(2019, 4, 30)
        to_date = datetime.date(2019, 5, 12)

        self.assertEqual(
            experiment.monitoring_dashboard_url,
            settings.MONITORING_URL.format(
                slug=experiment.slug,
                from_date=from_date.strftime("%Y-%m-%d"),
                to_date=to_date.strftime("%Y-%m-%d"),
            ),
        )

    def test_rollouts_monitoring_dashboard_returns_correct_formatted_url(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            slug="rollout-1-slug",
            is_rollout=True,
            status=NimbusExperiment.Status.LIVE,
        )

        expected_slug = "rollout_1_slug"
        url = experiment.rollout_monitoring_dashboard_url
        assert url
        actual_slug = url[(url.index("::") + 2) :]  # take a slice of the url after '::'
        self.assertEqual(expected_slug, actual_slug)

        self.assertEqual(
            experiment.rollout_monitoring_dashboard_url,
            settings.ROLLOUT_MONITORING_URL.format(
                slug=expected_slug,
            ),
        )

    @parameterized.expand(
        [
            (False, NimbusExperimentFactory.Lifecycles.CREATED),
            (False, NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE),
            (True, NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING),
            (True, NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE),
            (False, NimbusExperimentFactory.Lifecycles.PREVIEW),
        ]
    )
    def test_rollouts_monitoring_dashboard_returns_url(self, valid_status, lifecycle):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle=lifecycle,
            slug="rollout-1-slug",
            is_rollout=True,
        )

        if valid_status:
            expected_slug = "rollout_1_slug"
            self.assertEqual(
                experiment.rollout_monitoring_dashboard_url,
                settings.ROLLOUT_MONITORING_URL.format(
                    slug=expected_slug,
                ),
            )
        else:
            self.assertIsNone(experiment.rollout_monitoring_dashboard_url)

    def test_rollouts_monitoring_dashboard_returns_none_when_not_rollout(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE,
            slug="rollout-1-slug",
            is_rollout=False,
            status=NimbusExperiment.Status.COMPLETE,
        )
        self.assertIsNone(experiment.rollout_monitoring_dashboard_url)

    def test_rollouts_monitoring_dashboard_returns_none_when_long_ended(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            slug="rollout-1-slug",
            is_rollout=True,
            status=NimbusExperiment.Status.COMPLETE,
            start_date=datetime.date(2019, 5, 1),
            end_date=datetime.date(2019, 5, 10),
        )
        self.assertIsNone(experiment.rollout_monitoring_dashboard_url)

    def test_review_url_should_return_simple_review_url(self):
        with override_settings(
            KINTO_ADMIN_URL="https://remote-settings.allizom.org/v1/admin/",
        ):
            expected = (
                "https://remote-settings.allizom.org/v1/admin/#/buckets/main-workspace"
                "/collections/nimbus-desktop-experiments/simple-review"
            )
            experiment = NimbusExperimentFactory.create_with_lifecycle(
                NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
                application=NimbusExperiment.Application.DESKTOP,
            )
            self.assertEqual(experiment.review_url, expected)

    def test_review_url_stage_should_return_simple_review_url_without_slash(self):
        with override_settings(
            KINTO_ADMIN_URL="http://localhost:8888/v1/admin",
        ):
            expected = (
                "http://localhost:8888/v1/admin#/buckets/main-workspace"
                "/collections/nimbus-desktop-experiments/simple-review"
            )
            experiment = NimbusExperimentFactory.create_with_lifecycle(
                NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
                application=NimbusExperiment.Application.DESKTOP,
            )
            self.assertEqual(experiment.review_url, expected)

    def test_review_url_prefflips_feature(self):
        feature_config = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()

        with override_settings(
            KINTO_ADMIN_URL="http://kinto/v1/admin/",
        ):
            experiment = NimbusExperimentFactory.create_with_lifecycle(
                NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
                application=NimbusExperiment.Application.DESKTOP,
                feature_configs=[feature_config],
            )

            self.assertEqual(
                experiment.review_url,
                "http://kinto/v1/admin/#/buckets/main-workspace/collections/nimbus-secure-experiments/simple-review",
            )

    def test_review_url_returns_none_for_multiple_kinto_collections(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
        )
        with mock.patch.object(
            type(experiment),
            "kinto_collection",
            new_callable=mock.PropertyMock,
            side_effect=TargetingMultipleKintoCollectionsError({"col-a", "col-b"}),
        ):
            self.assertIsNone(experiment.review_url)

    def test_can_publish_to_preview_returns_false_for_multiple_kinto_collections(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        with mock.patch.object(
            type(experiment),
            "kinto_collection",
            new_callable=mock.PropertyMock,
            side_effect=TargetingMultipleKintoCollectionsError({"col-a", "col-b"}),
        ):
            self.assertFalse(experiment.can_publish_to_preview)

    def test_uses_secure_collection_returns_false_for_multiple_kinto_collections(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
        )
        with mock.patch.object(
            type(experiment),
            "kinto_collection",
            new_callable=mock.PropertyMock,
            side_effect=TargetingMultipleKintoCollectionsError({"col-a", "col-b"}),
        ):
            self.assertFalse(experiment.uses_secure_collection)

    def test_uses_secure_collection_for_secure_feature(self):
        feature_config = NimbusFeatureConfigFactory.create(
            slug=NimbusExperiment.DESKTOP_PREFFLIPS_SLUG,
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature_config],
        )
        self.assertTrue(experiment.uses_secure_collection)

    def test_uses_secure_collection_false_for_default_collection(self):
        feature_config = NimbusFeatureConfigFactory.create(
            slug="abouthomecache",
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature_config],
        )
        self.assertFalse(experiment.uses_secure_collection)

    @parameterized.expand(
        [
            NimbusExperiment.DESKTOP_PREFFLIPS_SLUG,
            NimbusExperiment.DESKTOP_NEWTAB_ADDON_SLUG,
            NimbusExperiment.DESKTOP_NEWTAB_ADDON_LEGACY_SLUG,
        ]
    )
    def test_secure_features_target_secure_collection(self, feature_id):
        feature_config = NimbusFeatureConfigFactory.create(
            name=feature_id,
            slug=feature_id,
            description=feature_id,
            application=NimbusExperiment.Application.DESKTOP,
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature_config],
        )

        self.assertEqual(
            experiment.kinto_collection, settings.KINTO_COLLECTION_NIMBUS_SECURE
        )
        self.assertFalse(experiment.can_publish_to_preview)

    def test_audience_url(self):
        language1 = LanguageFactory.create(code="a")
        language2 = LanguageFactory.create(code="b")
        locale1 = LocaleFactory.create(code="a")
        locale2 = LocaleFactory.create(code="b")
        country1 = CountryFactory.create(code="a")
        country2 = CountryFactory.create(code="b")
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            languages=[language1, language2],
            locales=[locale1, locale2],
            countries=[country1, country2],
            targeting_config_slug="targeting",
        )
        self.assertEqual(
            experiment.audience_url,
            (
                "/nimbus/?application=firefox-desktop"
                f"&countries={country1.id}&countries={country2.id}"
                f"&locales={locale1.id}&locales={locale2.id}"
                f"&languages={language1.id}&languages={language2.id}"
                "&targeting_config_slug=targeting"
            ),
        )

    def test_collision_warnings_excluded(self):
        draft_feature = NimbusFeatureConfigFactory.create(
            slug="draft-only-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        excluded_feature = NimbusFeatureConfigFactory.create(
            slug="excluded-only-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        excluded_one = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="excluded-one",
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[excluded_feature],
        )
        excluded_two = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="excluded-two",
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[excluded_feature],
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="draft",
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[draft_feature],
        )
        for excluded in (excluded_one, excluded_two):
            NimbusExperimentBranchThroughExcluded.objects.create(
                parent_experiment=draft,
                child_experiment=excluded,
                branch_slug=None,
            )

        deliveries = draft.collision_warnings["deliveries"]
        self.assertEqual(
            [d["slug"] for d in deliveries], [excluded_one.slug, excluded_two.slug]
        )
        for delivery in deliveries:
            self.assertEqual(len(delivery["reasons"]), 1)
            self.assertEqual(
                delivery["reasons"][0]["label"], "Excluded by this experiment"
            )

    def test_collision_warnings_shares_feature_experiment(self):
        feature_a = NimbusFeatureConfigFactory.create(
            slug="feature-a",
            application=NimbusExperiment.Application.DESKTOP,
        )
        feature_b = NimbusFeatureConfigFactory.create(
            slug="feature-b",
            application=NimbusExperiment.Application.DESKTOP,
        )

        live_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="live-experiment",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature_a, feature_b],
            population_percent=Decimal("50"),
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="draft-experiment",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature_a],
        )

        result = draft.collision_warnings
        self.assertEqual(len(result["deliveries"]), 1)
        delivery = result["deliveries"][0]
        self.assertEqual(delivery["slug"], live_experiment.slug)
        feature_reason = next(
            (r for r in delivery["reasons"] if r.get("shared_features")), None
        )
        self.assertIsNotNone(feature_reason)
        self.assertEqual(
            [f["slug"] for f in feature_reason["shared_features"]], [feature_a.slug]
        )

    def test_collision_warnings_shares_feature_rollout(self):
        shared_feature = NimbusFeatureConfigFactory.create(
            slug="shared-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        live_blocker = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="live-blocker",
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            targeting_config_slug=NimbusExperiment.TargetingConfig.FIRST_RUN,
            feature_configs=[shared_feature],
        )
        draft_rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="draft-rollout",
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            targeting_config_slug=NimbusExperiment.TargetingConfig.NO_TARGETING,
            feature_configs=[shared_feature],
        )

        result = draft_rollout.collision_warnings
        self.assertEqual(len(result["deliveries"]), 1)
        delivery = result["deliveries"][0]
        self.assertEqual(delivery["slug"], live_blocker.slug)

    def test_collision_warnings_includes_same_namespace(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="shared-namespace-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        live_peer = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="live-peer",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="draft",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
        )

        deliveries = draft.collision_warnings["deliveries"]
        self.assertEqual(len(deliveries), 1)
        labels = [r["label"] for r in deliveries[0]["reasons"] if r.get("label")]
        self.assertIn("Shares an audience", labels)
        self.assertEqual(deliveries[0]["slug"], live_peer.slug)

    def test_collision_warnings_includes_matching_configuration(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="rollout-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="live-duplicate",
            is_rollout=True,
            channels=[NimbusExperiment.Channel.BETA],
            application=NimbusExperiment.Application.DESKTOP,
            targeting_config_slug=NimbusExperiment.TargetingConfig.FIRST_RUN,
            feature_configs=[feature],
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="draft-duplicate",
            is_rollout=True,
            channels=[NimbusExperiment.Channel.BETA],
            application=NimbusExperiment.Application.DESKTOP,
            targeting_config_slug=NimbusExperiment.TargetingConfig.FIRST_RUN,
            feature_configs=[feature],
        )

        deliveries = draft.collision_warnings["deliveries"]
        self.assertEqual(len(deliveries), 1)
        labels = [r["label"] for r in deliveries[0]["reasons"] if r.get("label")]
        self.assertIn("Has matching configuration", labels)

    @mock_valid_features
    def test_collision_warnings_sets_same_preference(self):
        Features.clear_cache()
        call_command("load_feature_configs")

        feature = NimbusFeatureConfig.objects.get(
            application=NimbusExperiment.Application.DESKTOP,
            slug="setPrefFeature",
        )
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            is_rollout=True,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
            is_rollout=False,
            prevent_pref_conflicts=True,
        )

        deliveries = experiment.collision_warnings["deliveries"]
        slugs = [d["slug"] for d in deliveries]
        self.assertIn(rollout.slug, slugs)
        rollout_entry = next(d for d in deliveries if d["slug"] == rollout.slug)
        labels = [r["label"] for r in rollout_entry["reasons"] if r.get("label")]
        self.assertIn("Sets the same preference", labels)

    def test_collision_warnings_skips_features_allowing_coenrollment(self):
        coenroll_feature = NimbusFeatureConfigFactory.create(
            slug="coenroll-feature",
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.create(version=None, allow_coenrollment=True)
            ],
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="live-coenroll",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[coenroll_feature],
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="draft-coenroll",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[coenroll_feature],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
        )

        self.assertEqual(draft.collision_warnings["deliveries"], [])

    def test_collision_warnings_excludes_self(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="self-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        live = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="self-live",
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="self-draft",
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
        )
        slugs = [d["slug"] for d in draft.collision_warnings["deliveries"]]
        self.assertNotIn(draft.slug, slugs)
        self.assertIn(live.slug, slugs)

    def test_collision_warnings_experiment_does_not_collide_with_rollout(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="cross-polarity-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="live-rollout",
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
        )
        draft_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="draft-experiment",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
        )

        self.assertEqual(draft_experiment.collision_warnings["deliveries"], [])

    def test_collision_warnings_returns_empty_for_complete_experiment(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="complete-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="live-conflict",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
        )
        complete = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            slug="complete-experiment",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
        )

        self.assertEqual(complete.collision_warnings["deliveries"], [])

    def test_audience_overlap_warnings_empty_when_no_collisions_or_self_issues(self):
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="clean-draft",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    slug="clean-feature",
                    application=NimbusExperiment.Application.DESKTOP,
                )
            ],
        )

        self.assertEqual(draft.audience_overlap_warnings, [])

    def test_audience_overlap_warnings_aggregates_collision_warnings(self):
        feature_a = NimbusFeatureConfigFactory.create(
            slug="agg-feature-a",
            application=NimbusExperiment.Application.DESKTOP,
        )
        feature_b = NimbusFeatureConfigFactory.create(
            slug="agg-feature-b",
            application=NimbusExperiment.Application.DESKTOP,
        )
        feature_c = NimbusFeatureConfigFactory.create(
            slug="agg-feature-c",
            application=NimbusExperiment.Application.DESKTOP,
        )

        excluded_live = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="agg-excluded-live",
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[feature_c],
        )
        same_namespace_live = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="agg-same-namespace-live",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature_a, feature_b],
            population_percent=Decimal("25"),
        )
        feature_overlap_live = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="agg-feature-overlap-live",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature_a],
            population_percent=Decimal("25"),
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="agg-draft",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature_a, feature_b],
        )
        NimbusExperimentBranchThroughExcluded.objects.create(
            parent_experiment=draft,
            child_experiment=excluded_live,
            branch_slug=None,
        )

        warnings = draft.audience_overlap_warnings
        self.assertEqual(len(warnings), 1)
        warning = warnings[0]
        self.assertIn("WARNING:", warning["text"])
        self.assertEqual(warning["variant"], "warning")
        self.assertEqual(
            warning["learn_more_link"], NimbusUIConstants.AUDIENCE_OVERLAP_WARNING
        )
        entry_slugs = [e["slug"] for e in warning["entries"]]
        self.assertEqual(
            entry_slugs,
            [
                excluded_live.slug,
                feature_overlap_live.slug,
                same_namespace_live.slug,
            ],
        )

    def test_audience_overlap_warning_entries_link_to_the_new_rollout_ui(self):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP
        )
        colliding_rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
        )

        entries = draft.audience_overlap_warnings[0]["entries"]
        entry = next(e for e in entries if e["slug"] == colliding_rollout.slug)

        self.assertEqual(entry["detail_url"], colliding_rollout.get_detail_url())
        self.assertEqual(
            entry["detail_url"],
            reverse(
                "new-nimbus-ui-rollout-detail",
                kwargs={"slug": colliding_rollout.slug},
            ),
        )

    def test_audience_overlap_warnings_combines_collisions_and_self_issues(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="combo-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        live = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="combo-live",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="combo-draft",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY, NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[feature],
        )

        warnings = draft.audience_overlap_warnings
        self.assertEqual(len(warnings), 1)
        warning = warnings[0]
        self.assertEqual([e["slug"] for e in warning["entries"]], [live.slug])
        self.assertEqual(
            warning["learn_more_link"], NimbusUIConstants.AUDIENCE_OVERLAP_WARNING
        )
        labels = [issue["label"] for issue in warning["self_issues"]]
        self.assertIn("Targeting multiple channels", labels)
        self.assertIn(
            "Issues that may affect enrollment for this experiment", warning["text"]
        )

    def test_audience_overlap_warnings_self_issues_only_omits_learn_more_link(self):
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="self-issues-only-draft",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY, NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    slug="self-issues-only-feature",
                    application=NimbusExperiment.Application.DESKTOP,
                )
            ],
        )

        warnings = draft.audience_overlap_warnings
        self.assertEqual(len(warnings), 1)
        warning = warnings[0]
        self.assertEqual(warning["entries"], [])
        self.assertNotEqual(warning["self_issues"], [])
        self.assertIsNone(warning["learn_more_link"])

    def test_collision_warnings_no_min_version_treats_feature_as_contesting(self):
        # Without firefox_min_version we can't resolve coenrollment schemas, so the
        # feature is treated as contesting (collision still surfaces).
        feature = NimbusFeatureConfigFactory.create(
            slug="no-version-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        live = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="no-version-live",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="no-version-draft",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
        )
        slugs = [d["slug"] for d in draft.collision_warnings["deliveries"]]
        self.assertEqual(slugs, [live.slug])

    def test_collision_warnings_pref_no_set_pref_features_returns_empty(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="non-pref-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="non-pref-live-rollout",
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="non-pref-draft",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
            prevent_pref_conflicts=True,
        )
        # Cross-polarity collision is not surfaced because the shared feature
        # doesn't set a pref.
        self.assertEqual(draft.collision_warnings["deliveries"], [])

    @parameterized.expand(
        [
            (
                "disjoint_draft_min_above_candidate_max",
                NimbusExperiment.Version.FIREFOX_161,
                NimbusExperiment.Version.NO_VERSION,
                NimbusExperiment.Version.FIREFOX_140,
                NimbusExperiment.Version.FIREFOX_142,
                False,
            ),
            (
                "disjoint_candidate_min_above_draft_max",
                NimbusExperiment.Version.FIREFOX_140,
                NimbusExperiment.Version.FIREFOX_142,
                NimbusExperiment.Version.FIREFOX_150,
                NimbusExperiment.Version.NO_VERSION,
                False,
            ),
            (
                "overlapping_ranges",
                NimbusExperiment.Version.FIREFOX_140,
                NimbusExperiment.Version.FIREFOX_150,
                NimbusExperiment.Version.FIREFOX_142,
                NimbusExperiment.Version.FIREFOX_160,
                True,
            ),
            (
                "touching_min_equals_max",
                NimbusExperiment.Version.FIREFOX_142,
                NimbusExperiment.Version.NO_VERSION,
                NimbusExperiment.Version.NO_VERSION,
                NimbusExperiment.Version.FIREFOX_142,
                True,
            ),
            (
                "unbounded_both_sides_overlap",
                NimbusExperiment.Version.NO_VERSION,
                NimbusExperiment.Version.NO_VERSION,
                NimbusExperiment.Version.FIREFOX_163,
                NimbusExperiment.Version.NO_VERSION,
                True,
            ),
            (
                "unbounded_max_covers_high_min",
                NimbusExperiment.Version.FIREFOX_140,
                NimbusExperiment.Version.NO_VERSION,
                NimbusExperiment.Version.FIREFOX_163,
                NimbusExperiment.Version.NO_VERSION,
                True,
            ),
            (
                "point_version_within_wildcard_major_overlaps",
                NimbusExperiment.Version.FIREFOX_163_1_0,
                NimbusExperiment.Version.NO_VERSION,
                NimbusExperiment.Version.NO_VERSION,
                NimbusExperiment.Version.FIREFOX_163,
                True,
            ),
            (
                "point_version_above_wildcard_major_disjoint",
                NimbusExperiment.Version.FIREFOX_164_0_1,
                NimbusExperiment.Version.NO_VERSION,
                NimbusExperiment.Version.NO_VERSION,
                NimbusExperiment.Version.FIREFOX_163,
                False,
            ),
            (
                "major_version_below_point_version_max_overlaps",
                NimbusExperiment.Version.FIREFOX_163,
                NimbusExperiment.Version.NO_VERSION,
                NimbusExperiment.Version.NO_VERSION,
                NimbusExperiment.Version.FIREFOX_163_1_0,
                True,
            ),
            (
                "point_version_above_point_version_max_disjoint",
                NimbusExperiment.Version.FIREFOX_164_0_1,
                NimbusExperiment.Version.NO_VERSION,
                NimbusExperiment.Version.NO_VERSION,
                NimbusExperiment.Version.FIREFOX_163_1_0,
                False,
            ),
        ]
    )
    def test_versions_overlap(
        self,
        _name,
        self_min_version,
        self_max_version,
        other_min_version,
        other_max_version,
        expected_overlap,
    ):
        self_experiment = NimbusExperimentFactory.create(
            slug="versions-self-exp",
            firefox_min_version=self_min_version,
            firefox_max_version=self_max_version,
        )
        other_experiment = NimbusExperimentFactory.create(
            slug="versions-other-exp",
            firefox_min_version=other_min_version,
            firefox_max_version=other_max_version,
        )
        self.assertEqual(
            self_experiment.versions_overlap(other_experiment),
            expected_overlap,
        )

    def test_slot_collisions_disjoint_versions_excluded(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="version-disjoint-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="version-disjoint-live",
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_140,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_142,
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="version-disjoint-draft",
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_161,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
        )
        self.assertEqual(draft.slot_collisions(), [])

    def test_slot_collisions_overlapping_versions_collide(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="version-overlap-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        live = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="version-overlap-live",
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_140,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_161,
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="version-overlap-draft",
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_150,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
        )
        slugs = [collision["slug"] for collision in draft.slot_collisions()]
        self.assertEqual(slugs, [live.slug])

    def test_multichannel_experiments_warning(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY, NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            is_rollout=False,
        )

        warnings = experiment.audience_overlap_warnings
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["entries"], [])
        labels = [issue["label"] for issue in warnings[0]["self_issues"]]
        self.assertIn("Targeting multiple channels", labels)

    def test_clear_branches_deletes_branches_without_deleting_experiment(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        self.assertIsNotNone(experiment.reference_branch)
        self.assertEqual(experiment.branches.count(), 2)
        self.assertEqual(experiment.changes.count(), 1)

        experiment.delete_branches()

        experiment = NimbusExperiment.objects.get(id=experiment.id)
        self.assertIsNone(experiment.reference_branch)
        self.assertEqual(experiment.branches.count(), 0)
        self.assertEqual(experiment.changes.count(), 1)

    @parameterized.expand(
        [
            (
                application,
                NimbusExperiment.Version.parse(min_version),
            )
            for application, min_version in (
                NimbusConstants.ROLLOUT_LIVE_RESIZE_MIN_SUPPORTED_VERSION.items()
            )
        ]
    )
    def test_audience_overlap_warnings_rollout_version_below_min_supported(
        self, application, min_version
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_10503,
            is_rollout=True,
        )

        warnings = experiment.audience_overlap_warnings
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["variant"], "warning")
        version_issues = [
            issue
            for issue in warnings[0]["self_issues"]
            if issue["label"]
            == NimbusUIConstants.REVIEW_WARNING_LABELS["firefox_min_version"]
        ]
        self.assertEqual(len(version_issues), 1)
        self.assertIn(str(min_version), version_issues[0]["detail"])
        self.assertIn(
            NimbusExperiment.Application(application).label,
            version_issues[0]["detail"],
        )
        self.assertEqual(
            version_issues[0]["learn_more_url"],
            NimbusUIConstants.REVIEW_WARNING_LEARN_MORE["firefox_min_version"],
        )

    @parameterized.expand(
        [
            (
                application,
                min_version,
            )
            for application, min_version in (
                NimbusConstants.ROLLOUT_LIVE_RESIZE_MIN_SUPPORTED_VERSION.items()
            )
        ]
    )
    def test_audience_overlap_warnings_rollout_version_meets_min_supported(
        self, application, min_version
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            firefox_min_version=min_version,
            is_rollout=True,
        )

        labels = [
            issue["label"]
            for warning in experiment.audience_overlap_warnings
            for issue in warning["self_issues"]
        ]
        self.assertNotIn(
            NimbusUIConstants.REVIEW_WARNING_LABELS["firefox_min_version"], labels
        )

    @parameterized.expand(
        [
            (NimbusExperiment.Status.LIVE,),
            (NimbusExperiment.Status.COMPLETE,),
        ]
    )
    def test_review_warnings_empty_for_non_draft_status(self, status):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[
                NimbusExperiment.Channel.NIGHTLY,
                NimbusExperiment.Channel.RELEASE,
            ],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            is_rollout=False,
        )
        self.assertNotEqual(experiment.review_warnings, [])

        experiment.status = status

        self.assertEqual(experiment.review_warnings, [])

    def test_review_warnings_pref_rollout_reenroll(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            is_rollout=True,
            prevent_pref_conflicts=False,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=None,
                            set_pref_vars={"baz": "foo.bar.baz"},
                        ),
                    ],
                ),
            ],
        )

        self.assertIn(
            {
                "label": NimbusUIConstants.REVIEW_WARNING_LABELS["pref_rollout_reenroll"],
                "detail": NimbusConstants.WARNING_ROLLOUT_PREF_REENROLL,
                "learn_more_url": (
                    NimbusUIConstants.COLLISION_LEARN_MORE_SETS_SAME_PREFERENCE
                ),
            },
            experiment.review_warnings,
        )

    def test_rollout_review_warnings_survive_blank_branch_description(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_10503,
            is_rollout=True,
        )
        NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=10, end_date=None
        )
        experiment.reference_branch.description = ""
        experiment.reference_branch.save()
        experiment = NimbusExperiment.objects.get(id=experiment.id)

        self.assertIn("reference_branch", experiment._review_serializer.errors)
        self.assertEqual(experiment.review_warnings, [])
        self.assertIn(
            NimbusUIConstants.REVIEW_WARNING_LABELS["firefox_min_version"],
            [issue["label"] for issue in experiment.rollout_review_warnings],
        )
        self.assertEqual(len(experiment.rollout_audience_overlap_warnings), 1)

    def test_rollout_review_warnings_empty_while_rollout_has_review_errors(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_10503,
            is_rollout=True,
        )

        self.assertIn("rollout_phases", experiment._rollout_review_serializer.errors)
        self.assertEqual(experiment.rollout_review_warnings, [])
        self.assertEqual(experiment.rollout_audience_overlap_warnings, [])

    def test_review_warnings_unchanged_for_rollout_without_phases(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_10503,
            is_rollout=True,
        )

        self.assertEqual(experiment.rollout_phases.count(), 0)
        self.assertIn(
            NimbusUIConstants.REVIEW_WARNING_LABELS["firefox_min_version"],
            [issue["label"] for issue in experiment.review_warnings],
        )
        self.assertEqual(len(experiment.audience_overlap_warnings), 1)

    def test_rollout_review_warnings_match_review_warnings_for_experiments(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[
                NimbusExperiment.Channel.NIGHTLY,
                NimbusExperiment.Channel.RELEASE,
            ],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            is_rollout=False,
        )

        self.assertIs(
            experiment._rollout_review_serializer, experiment._review_serializer
        )
        self.assertEqual(experiment.rollout_review_warnings, experiment.review_warnings)
        self.assertEqual(
            experiment.rollout_audience_overlap_warnings,
            experiment.audience_overlap_warnings,
        )

    def test_review_warnings_proposed_release_date(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            is_first_run=False,
            proposed_release_date=datetime.date(2026, 1, 1),
        )

        self.assertIn(
            {
                "label": NimbusUIConstants.REVIEW_WARNING_LABELS["proposed_release_date"],
                "detail": NimbusConstants.ERROR_FIRST_RUN_RELEASE_DATE,
                "learn_more_url": None,
            },
            experiment.review_warnings,
        )

    def test_review_warnings_flattens_nested_branch_warnings(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
        )
        experiment._review_serializer.warnings["treatment_branches"] = [
            {"feature_values": [{"value": ["shared message"]}, {}]},
            {"feature_values": [{"value": ["shared message", "other message"]}]},
        ]

        branch_issues = [
            issue
            for issue in experiment.review_warnings
            if issue["label"]
            == NimbusUIConstants.REVIEW_WARNING_LABELS["treatment_branches"]
        ]
        self.assertEqual(
            [issue["detail"] for issue in branch_issues],
            ["shared message", "other message"],
        )

    def test_review_warnings_humanizes_unmapped_warning_key(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
        )
        experiment._review_serializer.warnings["some_new_field"] = ["A new warning."]

        self.assertIn(
            {
                "label": "Some New Field",
                "detail": "A new warning.",
                "learn_more_url": None,
            },
            experiment.review_warnings,
        )

    def test_review_warnings_fxms_message_coenrollment(self):
        NimbusFeatureConfigFactory.create(
            slug="fxms-message",
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.build(
                    version=NimbusFeatureVersion.objects.create(
                        major=120, minor=0, patch=0
                    ),
                    schema=None,
                    allow_coenrollment=True,
                ),
            ],
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    slug="fxms-message-1",
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(version=None, schema=None),
                    ],
                ),
            ],
        )

        self.assertIn(
            {
                "label": (
                    "fxms-message-1 is deprecated. Please use fxms-message instead, "
                    "which allows multiple simultaneous enrollments."
                ),
                "detail": None,
                "learn_more_url": None,
            },
            experiment.review_warnings,
        )

    def test_review_warnings_messaging_control_no_message(self):
        feature_config = NimbusFeatureConfigFactory.create(
            slug="spotlight",
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.build(
                    version=None, schema=None, has_remote_schema=True
                ),
            ],
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[feature_config],
        )
        experiment.reference_branch.feature_values.update(value=json.dumps({}))
        for branch in experiment.treatment_branches:
            branch.feature_values.update(
                value=json.dumps(
                    {
                        "id": "treatment-message",
                        "template": "spotlight",
                        "content": {"id": "treatment-message"},
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "true",
                    }
                )
            )

        self.assertIn(
            {
                "label": (
                    NimbusConstants.WARNING_DESKTOP_MESSAGING_CONTROL_NO_MESSAGE.format(
                        feature_slugs="spotlight"
                    )
                ),
                "detail": None,
                "learn_more_url": None,
            },
            experiment.review_warnings,
        )

    def test_review_warnings_messaging_control_mismatch(self):
        feature_config = NimbusFeatureConfigFactory.create(
            slug="spotlight",
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.build(
                    version=None, schema=None, has_remote_schema=True
                ),
            ],
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[feature_config],
        )
        experiment.reference_branch.feature_values.update(
            value=json.dumps(
                {
                    "id": "control-message",
                    "trigger": {"id": "defaultBrowserCheck"},
                    "targeting": "false",
                }
            )
        )
        for branch in experiment.treatment_branches:
            branch.feature_values.update(
                value=json.dumps(
                    {
                        "id": "treatment-message",
                        "template": "spotlight",
                        "content": {"id": "treatment-message"},
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "true",
                    }
                )
            )

        self.assertIn(
            {
                "label": (
                    NimbusConstants.WARNING_DESKTOP_MESSAGING_CONTROL_MISMATCH.format(
                        feature_slug="spotlight",
                        noun="message",
                        message_ids="treatment-message",
                    )
                ),
                "detail": None,
                "learn_more_url": None,
            },
            experiment.review_warnings,
        )

    def test_review_warnings_messaging_frequency_group(self):
        feature_config = NimbusFeatureConfigFactory.create(
            slug="spotlight",
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.build(
                    version=None, schema=None, has_remote_schema=True
                ),
            ],
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[feature_config],
        )
        experiment.reference_branch.feature_values.update(value=json.dumps({}))
        for branch in experiment.treatment_branches:
            branch.feature_values.update(
                value=json.dumps(
                    {
                        "id": "welcome-1",
                        "template": "spotlight",
                        "content": {"id": "welcome-1"},
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "true",
                    }
                )
            )

        self.assertIn(
            {
                "label": (
                    "The spotlight message welcome-1 is not in a frequency group, "
                    "so nothing caps how often it shows alongside other messages. "
                    "Add it to a group such as cfr, or check the user's messaging "
                    "preference in its targeting."
                ),
                "detail": None,
                "learn_more_url": None,
            },
            experiment.review_warnings,
        )

    def test_audience_overlap_warnings_renders_each_warning_once(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="duplicate-rollout-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="live-duplicate",
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.BETA],
            targeting_config_slug=NimbusExperiment.TargetingConfig.FIRST_RUN,
            feature_configs=[feature],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_10503,
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="draft-duplicate",
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.BETA],
            targeting_config_slug=NimbusExperiment.TargetingConfig.FIRST_RUN,
            feature_configs=[feature],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_10503,
        )

        warnings = draft.audience_overlap_warnings
        self.assertEqual(len(warnings), 1)

        self_labels = [issue["label"] for issue in warnings[0]["self_issues"]]
        self.assertEqual(
            self_labels.count(
                NimbusUIConstants.REVIEW_WARNING_LABELS["firefox_min_version"]
            ),
            1,
        )

        reason_labels = [
            reason.get("label")
            for entry in warnings[0]["entries"]
            for reason in entry["reasons"]
        ]
        self.assertEqual(
            reason_labels.count(NimbusUIConstants.COLLISION_LABEL_MATCHING_CONFIGURATION),
            1,
        )
        self.assertNotIn(
            NimbusUIConstants.COLLISION_LABEL_MATCHING_CONFIGURATION, self_labels
        )

    # Firefox Desktop 156 is the first version that supports re-enabling a rollout
    # under the same slug, so anything below it cannot be re-enabled once disabled.
    @parameterized.expand(
        [
            (
                False,
                NimbusExperiment.Application.DESKTOP,
                NimbusExperiment.Version.FIREFOX_100,
                True,
            ),
            (
                True,
                NimbusExperiment.Application.FENIX,
                NimbusExperiment.Version.FIREFOX_100,
                True,
            ),
            (
                True,
                NimbusExperiment.Application.DESKTOP,
                NimbusExperiment.Version.NO_VERSION,
                False,
            ),
            (
                True,
                NimbusExperiment.Application.DESKTOP,
                NimbusExperiment.Version.FIREFOX_100,
                False,
            ),
            (
                True,
                NimbusExperiment.Application.DESKTOP,
                NimbusExperiment.Version.FIREFOX_156,
                True,
            ),
        ]
    )
    def test_supports_rollout_reenable(
        self, is_rollout, application, firefox_min_version, expected
    ):
        experiment = NimbusExperimentFactory.create(
            is_rollout=is_rollout,
            application=application,
            firefox_min_version=firefox_min_version,
        )

        self.assertEqual(experiment.supports_rollout_reenable, expected)

    @parameterized.expand(
        [
            (
                NimbusExperiment.Version.FIREFOX_100,
                NimbusExperiment.Status.DRAFT,
                True,
            ),
            (
                NimbusExperiment.Version.FIREFOX_100,
                NimbusExperiment.Status.LIVE,
                True,
            ),
            (
                NimbusExperiment.Version.FIREFOX_156,
                NimbusExperiment.Status.DRAFT,
                False,
            ),
            (
                NimbusExperiment.Version.NO_VERSION,
                NimbusExperiment.Status.DRAFT,
                False,
            ),
            (
                NimbusExperiment.Version.NO_VERSION,
                NimbusExperiment.Status.LIVE,
                False,
            ),
            (
                NimbusExperiment.Version.FIREFOX_100,
                NimbusExperiment.Status.DISABLED,
                False,
            ),
        ]
    )
    def test_show_rollout_reenable_warning(self, firefox_min_version, status, expected):
        experiment = NimbusExperimentFactory.create(
            status=status,
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=firefox_min_version,
        )

        self.assertEqual(experiment.show_rollout_reenable_warning, expected)

    def test_allocate_buckets_generates_bucket_range(self):
        feature = NimbusFeatureConfigFactory(slug="feature")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
            population_percent=Decimal("50.0"),
        )
        experiment.allocate_bucket_range()
        self.assertEqual(experiment.bucket_range.count, 5000)
        self.assertEqual(
            experiment.bucket_range.isolation_group.name,
            "firefox-desktop-feature-release-group_id",
        )

    def test_allocate_buckets_creates_new_bucket_range_if_population_changes(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            population_percent=Decimal("50.0"),
        )
        experiment.allocate_bucket_range()
        self.assertEqual(experiment.bucket_range.count, 5000)

        experiment.population_percent = Decimal("20.0")
        experiment.allocate_bucket_range()
        self.assertEqual(experiment.bucket_range.count, 2000)

    def test_allocate_buckets_for_live_approved_rollout(self):
        feature = NimbusFeatureConfigFactory(slug="feature")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE,
            population_percent=Decimal("50.0"),
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
            is_rollout=True,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
        )
        experiment.allocate_bucket_range()
        self.assertEqual(experiment.bucket_range.count, 5000)
        self.assertEqual(
            experiment.bucket_range.isolation_group.name,
            "firefox-desktop-feature-release-mac_only-rollout-group_id",
        )

    def test_allocate_buckets_deletes_buckets_and_empty_isolation_group(self):
        feature = NimbusFeatureConfigFactory(slug="feature")

        experiment1 = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
            population_percent=Decimal("50.0"),
        )
        experiment1.allocate_bucket_range()

        experiment2 = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
            population_percent=Decimal("100.0"),
        )
        experiment2.allocate_bucket_range()

        self.assertEqual(NimbusBucketRange.objects.count(), 2)
        self.assertEqual(NimbusIsolationGroup.objects.count(), 2)

        experiment2.population_percent = Decimal("50.0")
        experiment2.save()
        experiment2.allocate_bucket_range()

        self.assertEqual(NimbusBucketRange.objects.count(), 2)
        self.assertEqual(NimbusIsolationGroup.objects.count(), 1)

    def test_allocate_buckets_deletes_buckets_preserves_occupied_isolation_group(self):
        feature = NimbusFeatureConfigFactory(slug="feature")

        experiment1 = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
            population_percent=Decimal("50.0"),
        )
        experiment1.allocate_bucket_range()

        experiment2 = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
            population_percent=Decimal("25.0"),
        )
        experiment2.allocate_bucket_range()

        self.assertEqual(NimbusBucketRange.objects.count(), 2)
        self.assertEqual(NimbusIsolationGroup.objects.count(), 1)

        experiment2.population_percent = Decimal("30.0")
        experiment2.save()
        experiment2.allocate_bucket_range()

        self.assertEqual(NimbusBucketRange.objects.count(), 2)
        self.assertEqual(NimbusIsolationGroup.objects.count(), 1)

    def test_bucket_namespace_changes_for_rollout(self):
        feature = NimbusFeatureConfigFactory(slug="feature")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
            population_percent=Decimal("50.0"),
        )
        original_namespace = experiment.bucket_namespace

        experiment.is_rollout = True
        experiment.save()

        self.assertNotEqual(original_namespace, experiment.bucket_namespace)
        self.assertEqual(
            experiment.bucket_namespace,
            "firefox-desktop-feature-release-mac_only-rollout-group_id",
        )

    def test_required_experiments_branches(self):
        parent_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )
        child_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )

        NimbusExperimentBranchThroughRequired.objects.create(
            parent_experiment=parent_experiment,
            child_experiment=child_experiment,
            branch_slug="branch-test",
        )

        required_branches = parent_experiment.required_experiments_branches.all()
        self.assertEqual(len(required_branches), 1)
        self.assertEqual(required_branches[0].branch_slug, "branch-test")

    def test_excluded_experiments_branches(self):
        parent_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )
        child_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )

        NimbusExperimentBranchThroughExcluded.objects.create(
            parent_experiment=parent_experiment,
            child_experiment=child_experiment,
        )

        excluded_branches = parent_experiment.excluded_experiments_branches.all()
        self.assertEqual(len(excluded_branches), 1)
        self.assertIsNone(excluded_branches[0].branch_slug)

    def test_bucket_namespace_with_group_id(self):
        feature = NimbusFeatureConfigFactory(slug="feature")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
            population_percent=Decimal("50.0"),
            use_group_id=True,
        )

        self.assertEqual(
            experiment.bucket_namespace,
            "firefox-desktop-feature-release-group_id",
        )

    def test_bucket_namespace_includes_channels_for_desktop_experiment(self):
        feature = NimbusFeatureConfigFactory(slug="feature")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.BETA, NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
            population_percent=Decimal("50.0"),
        )

        self.assertEqual(
            experiment.bucket_namespace,
            "firefox-desktop-feature-beta-release-group_id",
        )

    def test_proposed_enrollment_end_date_without_start_date_is_None(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        self.assertIsNone(experiment.proposed_enrollment_end_date)

    def test_proposed_enrollment_end_date_with_start_date_returns_date(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            proposed_enrollment=10,
            with_latest_change_now=True,
        )
        self.assertEqual(
            experiment.proposed_enrollment_end_date,
            datetime.date.today() + datetime.timedelta(days=10),
        )

    def test_first_run_proposed_enrollment_end_date(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            is_first_run=True,
            start_date=datetime.date.today(),
            proposed_release_date=datetime.date.today() + datetime.timedelta(days=10),
            proposed_enrollment=10,
            with_latest_change_now=True,
        )
        self.assertEqual(
            experiment.proposed_enrollment_end_date,
            datetime.date.today() + datetime.timedelta(days=20),
        )

    def test_can_review_false_for_requesting_user(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        experiment.publish_status = NimbusExperiment.PublishStatus.REVIEW
        experiment.save()

        generate_nimbus_changelog(experiment, experiment.owner, "test message")

        self.assertFalse(experiment.can_review(experiment.owner))

    @parameterized.expand(
        (
            NimbusExperiment.PublishStatus.REVIEW,
            NimbusExperiment.PublishStatus.APPROVED,
            NimbusExperiment.PublishStatus.WAITING,
        )
    )
    def test_can_review_true_for_non_requesting_user(self, last_publish_status):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        for publish_status in (
            NimbusExperiment.PublishStatus.REVIEW,
            NimbusExperiment.PublishStatus.APPROVED,
            NimbusExperiment.PublishStatus.WAITING,
        ):
            experiment.publish_status = publish_status
            experiment.save()
            generate_nimbus_changelog(experiment, experiment.owner, "test message")
            if publish_status == last_publish_status:
                break

        self.assertTrue(experiment.can_review(UserFactory.create()))

    @parameterized.expand(
        [
            (NimbusExperiment.Status.DRAFT, NimbusExperiment.PublishStatus.IDLE, True),
            (NimbusExperiment.Status.DRAFT, NimbusExperiment.PublishStatus.REVIEW, False),
            (
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.PublishStatus.APPROVED,
                False,
            ),
            (NimbusExperiment.Status.PREVIEW, NimbusExperiment.PublishStatus.IDLE, False),
            (NimbusExperiment.Status.LIVE, NimbusExperiment.PublishStatus.IDLE, False),
            (
                NimbusExperiment.Status.COMPLETE,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
        ]
    )
    def test_can_draft_to_preview_flag(self, status, publish_status, expected):
        experiment = NimbusExperimentFactory.create(
            status=status, publish_status=publish_status
        )
        self.assertEqual(
            experiment.can_draft_to_preview,
            expected,
            f"Expected can_draft_to_preview={expected} for status={status},\
            publish_status={publish_status}",
        )

    @parameterized.expand(
        [
            (NimbusExperiment.Status.DRAFT, NimbusExperiment.PublishStatus.IDLE, True),
            (NimbusExperiment.Status.DRAFT, NimbusExperiment.PublishStatus.REVIEW, False),
            (
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.PublishStatus.APPROVED,
                False,
            ),
            (NimbusExperiment.Status.PREVIEW, NimbusExperiment.PublishStatus.IDLE, False),
            (NimbusExperiment.Status.LIVE, NimbusExperiment.PublishStatus.IDLE, False),
            (
                NimbusExperiment.Status.COMPLETE,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
        ]
    )
    def test_can_draft_to_review_flag(self, status, publish_status, expected):
        experiment = NimbusExperimentFactory.create(
            status=status, publish_status=publish_status
        )
        self.assertEqual(
            experiment.can_draft_to_review,
            expected,
            f"Expected can_draft_to_review={expected} for status={status},\
            publish_status={publish_status}",
        )

    @parameterized.expand(
        [
            ("live_rollout", NimbusExperiment.Status.LIVE, True, True),
            ("live_not_rollout", NimbusExperiment.Status.LIVE, False, False),
            ("draft_rollout", NimbusExperiment.Status.DRAFT, True, False),
            ("complete_rollout", NimbusExperiment.Status.COMPLETE, True, False),
        ]
    )
    def test_should_show_rollout_request_update(self, _, status, is_rollout, expected):
        experiment = NimbusExperimentFactory.create(
            status=status,
            is_rollout=is_rollout,
        )
        self.assertEqual(
            experiment.should_show_rollout_request_update,
            expected,
            f"Expected should_show_rollout_request_update={expected} "
            f"for status={status}, is_rollout={is_rollout}",
        )

    @parameterized.expand(
        [
            (
                "live_to_complete_in_review",
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.COMPLETE,
                NimbusExperiment.PublishStatus.REVIEW,
                True,
            ),
            (
                "live_to_complete_idle",
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.COMPLETE,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                "live_to_draft_in_review",
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.PublishStatus.REVIEW,
                False,
            ),
            (
                "complete_to_complete_in_review",
                NimbusExperiment.Status.COMPLETE,
                NimbusExperiment.Status.COMPLETE,
                NimbusExperiment.PublishStatus.REVIEW,
                False,
            ),
        ]
    )
    def test_is_end_experiment_requested(
        self, _, status, status_next, publish_status, expected
    ):
        experiment = NimbusExperimentFactory.create(
            status=status,
            status_next=status_next,
            publish_status=publish_status,
        )
        self.assertEqual(
            experiment.is_end_experiment_requested,
            expected,
            f"Expected is_end_experiment_requested={expected} for status={status}, "
            f"status_next={status_next}, publish_status={publish_status}",
        )

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                True,
                True,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                True,
                True,
                True,
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.COMPLETE,
                NimbusExperiment.PublishStatus.REVIEW,
                True,
                True,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.REVIEW,
                False,
                True,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.IDLE,
                True,
                True,
                False,
            ),
        ]
    )
    def test_is_rollout_update_requested(
        self, status, status_next, publish_status, is_rollout, is_rollout_dirty, expected
    ):
        experiment = NimbusExperimentFactory.create(
            status=status,
            status_next=status_next,
            publish_status=publish_status,
            is_rollout=is_rollout,
            is_rollout_dirty=is_rollout_dirty,
        )
        self.assertEqual(
            experiment.is_rollout_update_requested,
            expected,
            f"Expected is_rollout_update_requested={expected} for status={status}, "
            f"status_next={status_next}, publish_status={publish_status}",
        )

    def test_results_ready_true(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            start_date=datetime.date(2019, 5, 1),
        )

        self.assertTrue(experiment.results_ready)

    def test_results_ready_false(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            start_date=datetime.date.today() - datetime.timedelta(days=2),
        )

        self.assertFalse(experiment.results_ready)

    @parameterized.expand(
        [
            ({"v3": {"overall": {"enrollments": {"all": {}}}}},),
            ({"v3": {"weekly": {"enrollments": {"all": {}}}}},),
            ({"v3": {"daily": {"enrollments": {"all": {}}}}},),
        ]
    )
    def test_has_displayable_results_true(self, results_data):
        experiment = NimbusExperimentFactory.create()
        experiment.results_data = results_data
        experiment.save()

        self.assertTrue(experiment.has_displayable_results)

    def test_has_exposures_results_true(self):
        point = NimbusConstants.EXPOSURE_CLIENT_CUTOFF + 10
        results_data = {
            "v3": {
                "overall": {
                    "exposures": {
                        "all": {
                            "control": {
                                "branch_data": {
                                    "other_metrics": {
                                        "identity": {
                                            "absolute": {
                                                "first": {
                                                    "point": point,
                                                },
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
                                                    "point": point,
                                                },
                                            }
                                        }
                                    }
                                }
                            },
                        }
                    }
                }
            }
        }
        experiment = NimbusExperimentFactory.create()
        experiment.results_data = results_data
        experiment.save()

        self.assertEqual(
            experiment.has_exposures, NimbusUIConstants.ExposuresStatus.VALID
        )

    def test_has_exposures_results_false(self):
        results_data = {"v3": {"overall": {"exposures": {"all": {}}}}}
        experiment = NimbusExperimentFactory.create()
        experiment.results_data = results_data
        experiment.save()

        self.assertEqual(
            experiment.has_exposures, NimbusUIConstants.ExposuresStatus.NO_EXPOSURES
        )

    def test_has_exposures_daily_only(self):
        point = NimbusConstants.EXPOSURE_CLIENT_CUTOFF + 10
        results_data = {
            "v3": {
                "daily": {
                    "exposures": {
                        "all": {
                            "control": {
                                "branch_data": {
                                    "other_metrics": {
                                        "identity": {
                                            "absolute": {
                                                "first": {
                                                    "point": point,
                                                },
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
                                                    "point": point,
                                                },
                                            }
                                        }
                                    }
                                }
                            },
                        }
                    }
                }
            }
        }
        experiment = NimbusExperimentFactory.create()
        experiment.results_data = results_data
        experiment.save()

        self.assertEqual(
            experiment.has_exposures, NimbusUIConstants.ExposuresStatus.VALID
        )

    def test_has_exposures_missing_data(self):
        point = NimbusConstants.EXPOSURE_CLIENT_CUTOFF + 10
        results_data = {
            "v3": {
                "overall": {
                    "exposures": {
                        "all": {
                            "control": {
                                "branch_data": {
                                    "other_metrics": {
                                        "identity": {
                                            "absolute": {
                                                "first": {
                                                    "point": 0,
                                                },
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
                                                    "point": point,
                                                },
                                            }
                                        }
                                    }
                                }
                            },
                        }
                    }
                }
            }
        }
        experiment = NimbusExperimentFactory.create()
        experiment.results_data = results_data
        experiment.save()

        self.assertEqual(
            experiment.has_exposures, NimbusUIConstants.ExposuresStatus.INVALID
        )

    def test_has_exposures_below_jetstream_minimum(self):
        point = 50
        results_data = {
            "v3": {
                "overall": {
                    "exposures": {
                        "all": {
                            "control": {
                                "branch_data": {
                                    "other_metrics": {
                                        "identity": {
                                            "absolute": {
                                                "first": {
                                                    "point": point,
                                                },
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
                                                    "point": point,
                                                },
                                            }
                                        }
                                    }
                                }
                            },
                        }
                    }
                }
            }
        }
        experiment = NimbusExperimentFactory.create()
        experiment.results_data = results_data
        experiment.save()

        self.assertEqual(
            experiment.has_exposures, NimbusUIConstants.ExposuresStatus.NO_EXPOSURES
        )

    @parameterized.expand(
        [
            ({},),
            ({"v3": {}},),
            ({"v3": {"overall": {}}},),
            ({"v3": {"weekly": {}}},),
            ({"v3": {"daily": {}}},),
            ({"v3": {"overall": {"enrollments": {}}}},),
            ({"v3": {"weekly": {"enrollments": {}}}},),
            ({"v3": {"daily": {"enrollments": {}}}},),
            ({"v3": {"overall": {"enrollments": {"all": None}}}},),
            ({"v3": {"weekly": {"enrollments": {"all": None}}}},),
            ({"v3": {"daily": {"enrollments": {"all": None}}}},),
            ({"v3": {"overall": None}},),
            ({"v3": {"daily": None}},),
        ]
    )
    def test_has_displayable_results_false(self, results_data):
        experiment = NimbusExperimentFactory.create()
        experiment.results_data = results_data
        experiment.save()

        self.assertFalse(experiment.has_displayable_results)

    @parameterized.expand(
        [
            (
                {"v3": {"overall": {"enrollments": {"all": {}}}}},
                datetime.date.today(),
            ),
            (
                {"v3": {"weekly": {"exposures": {"all": {}}}}},
                datetime.date(2020, 1, 1),
            ),
        ]
    )
    def test_show_results_url_true(self, results_data, start_date):
        lifecycle = NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle, start_date=start_date, proposed_enrollment=2
        )
        experiment.results_data = results_data
        experiment.is_rollout = False
        experiment.save()

        self.assertTrue(experiment.show_results_url)

    @parameterized.expand(
        [
            ({}, datetime.date(2020, 1, 1), False),
            (
                {"v3": {"weekly": {}}},
                datetime.date.today(),
                False,
            ),
            (
                {"v3": {"overall": {"exposures": {"all": {}}}}},
                datetime.date(2020, 1, 1),
                True,
            ),
        ]
    )
    def test_show_results_url_false(self, results_data, start_date, is_rollout):
        lifecycle = NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle, start_date=start_date, proposed_enrollment=2
        )
        experiment.results_data = results_data
        experiment.is_rollout = is_rollout
        experiment.save()

        self.assertFalse(experiment.show_results_url)

    @parameterized.expand(
        [
            (
                NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
                datetime.date(2020, 1, 1),
                None,
                None,
            ),
            (
                NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
                datetime.date.today(),
                None,
                None,
            ),
            (
                NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
                datetime.date(2020, 1, 1),
                datetime.date(2020, 2, 3),
                datetime.date(2020, 1, 5),
            ),
        ]
    )
    def test_results_expected_date(
        self, lifecycle, start_date, end_date, enrollment_end_date
    ):
        proposed_enrollment = 2
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle=lifecycle,
            start_date=start_date,
            end_date=end_date,
            proposed_enrollment=proposed_enrollment,
        )
        if enrollment_end_date:
            experiment._enrollment_end_date = enrollment_end_date
            experiment.is_paused = True
            experiment.save()

            expected_date = enrollment_end_date + datetime.timedelta(
                days=NimbusConstants.DAYS_UNTIL_ANALYSIS
            )
        else:
            expected_date = (
                start_date
                + datetime.timedelta(days=proposed_enrollment)
                + datetime.timedelta(days=NimbusConstants.DAYS_UNTIL_ANALYSIS)
            )
        self.assertEqual(experiment.results_expected_date, expected_date)

    def test_results_expected_date_null(self):
        lifecycle = NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle, start_date=datetime.date(2020, 1, 1), proposed_enrollment=2
        )
        experiment.is_rollout = True
        experiment.save()

        self.assertIsNone(experiment.results_expected_date)

    @parameterized.expand(
        [
            (True, NimbusExperimentFactory.Lifecycles.CREATED),
            (True, NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_REJECT),
            (True, NimbusExperimentFactory.Lifecycles.LAUNCH_REJECT),
            (False, NimbusExperimentFactory.Lifecycles.PREVIEW),
            (False, NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE),
            (False, NimbusExperimentFactory.Lifecycles.LIVE_DIRTY),
            (False, NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE),
            (False, NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_REJECT),
            (False, NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_TIMEOUT),
            (False, NimbusExperimentFactory.Lifecycles.LIVE_REJECT),
            (False, NimbusExperimentFactory.Lifecycles.LIVE_REJECT_MANUAL_ROLLBACK),
            (False, NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE),
            (False, NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE),
            (False, NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_WAITING),
            (False, NimbusExperimentFactory.Lifecycles.LIVE_APPROVE),
            (False, NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_WAITING),
            (False, NimbusExperimentFactory.Lifecycles.LIVE_REVIEW_REQUESTED),
            (False, NimbusExperimentFactory.Lifecycles.LAUNCH_REVIEW_REQUESTED),
        ]
    )
    def test_experiment_can_edit(self, expected_can_edit, lifecycle):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle, is_rollout=False
        )
        self.assertEqual(experiment.can_edit, expected_can_edit)

    @parameterized.expand(
        [
            (NimbusExperimentFactory.Lifecycles.CREATED,),
            (NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,),
            (NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_REJECT,),
            (NimbusExperimentFactory.Lifecycles.LAUNCH_REJECT,),
            (NimbusExperimentFactory.Lifecycles.LIVE_DIRTY,),
            (NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,),
            (NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_REJECT,),
            (NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_TIMEOUT,),
            (NimbusExperimentFactory.Lifecycles.LIVE_REJECT,),
            (NimbusExperimentFactory.Lifecycles.LIVE_REJECT_MANUAL_ROLLBACK,),
            (NimbusExperimentFactory.Lifecycles.LIVE_DIRTY_ENDING_REJECT,),
            (NimbusExperimentFactory.Lifecycles.LIVE_DIRTY_ENDING_APPROVE_REJECT,),
        ]
    )
    def test_rollout_can_edit(self, lifecycle):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle, is_rollout=True
        )
        self.assertTrue(experiment.can_edit)

    @parameterized.expand(
        [
            (NimbusExperimentFactory.Lifecycles.PREVIEW,),
            (NimbusExperimentFactory.Lifecycles.LIVE_DIRTY_ENDING_APPROVE,),
            (NimbusExperimentFactory.Lifecycles.LIVE_DIRTY_ENDING_APPROVE_TIMEOUT,),
            (NimbusExperimentFactory.Lifecycles.LIVE_DIRTY_ENDING_APPROVE_WAITING,),
            (
                NimbusExperimentFactory.Lifecycles.LIVE_DIRTY_ENDING_REJECT_MANUAL_ROLLBACK,
            ),
            (NimbusExperimentFactory.Lifecycles.LIVE_DIRTY_ENDING_APPROVE_APPROVE,),
            (NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,),
            (NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_WAITING,),
            (NimbusExperimentFactory.Lifecycles.LIVE_APPROVE,),
            (NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_WAITING,),
            (NimbusExperimentFactory.Lifecycles.LIVE_REVIEW_REQUESTED,),
            (NimbusExperimentFactory.Lifecycles.LAUNCH_REVIEW_REQUESTED,),
        ]
    )
    def test_rollout_cannot_edit(self, lifecycle):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle, is_rollout=True
        )
        self.assertFalse(experiment.can_edit)

    @parameterized.expand(
        [
            (True, NimbusExperimentFactory.Lifecycles.CREATED),
            (False, NimbusExperimentFactory.Lifecycles.PREVIEW),
            (False, NimbusExperimentFactory.Lifecycles.LAUNCH_REVIEW_REQUESTED),
            (False, NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE),
            (False, NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_WAITING),
            (False, NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE),
            (True, NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE),
        ]
    )
    def test_can_archive(self, expected_can_archive, lifecycle):
        experiment = NimbusExperimentFactory.create_with_lifecycle(lifecycle)
        self.assertEqual(experiment.can_archive, expected_can_archive)

    def test_can_archive_disabled_rollout(self):
        rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING, is_rollout=True
        )
        self.assertFalse(rollout.can_archive)
        rollout.status = NimbusExperiment.Status.DISABLED
        rollout.publish_status = NimbusExperiment.PublishStatus.IDLE
        self.assertTrue(rollout.can_archive)
        rollout.publish_status = NimbusExperiment.PublishStatus.REVIEW
        self.assertFalse(rollout.can_archive)

    def test_tag_experiment_relationship(self):
        tag = Tag.objects.create(name="TestTag", color="#123456")
        experiment = NimbusExperimentFactory.create(tags=[])
        experiment.tags.add(tag)
        self.assertIn(tag, experiment.tags.all())
        self.assertIn(experiment, tag.experiments.all())
        self.assertEqual(experiment.tags.count(), 1)
        self.assertEqual(str(tag), str(experiment.tags.first()))

    @parameterized.expand([(settings.DEV_USER_EMAIL, True), ("jdoe@mozilla.org", False)])
    @override_settings(SKIP_REVIEW_ACCESS_CONTROL_FOR_DEV_USER=True)
    def test_can_review_for_requesting_user_if_dev_user_and_setting_enabled(
        self, email, is_allowed
    ):
        user = UserFactory.create(email=email)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            owner=user,
        )
        experiment.apply_lifecycle_state(
            NimbusExperimentFactory.LifecycleStates.DRAFT_REVIEW
        )
        experiment.save()

        generate_nimbus_changelog(experiment, experiment.owner, "test message")

        self.assertEqual(experiment.can_review(user), is_allowed)

    def test_can_review_false_for_non_review_publish_status(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        experiment.apply_lifecycle_state(
            NimbusExperimentFactory.LifecycleStates.DRAFT_REVIEW
        )
        experiment.save()

        generate_nimbus_changelog(experiment, experiment.owner, "test message")

        experiment.publish_status = NimbusExperiment.PublishStatus.IDLE

        experiment.save()

        self.assertFalse(experiment.can_review(UserFactory.create()))

    @parameterized.expand(
        [
            (
                NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
                NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_WAITING,
                NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_TIMEOUT,
            ),
            (
                NimbusExperimentFactory.Lifecycles.ENDING_APPROVE,
                NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_WAITING,
                NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_TIMEOUT,
            ),
        ]
    )
    def test_timeout_changelog_for_timedout_publish_flow(
        self, lifecycle_start, lifecycle_waiting, lifecycle_timeout
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(lifecycle_start)

        # Simulate waiting for approval in remote settings
        experiment.apply_lifecycle_state(lifecycle_waiting.value[-1])
        experiment.save()
        generate_nimbus_changelog(experiment, experiment.owner, "test message")

        # No timeout at first.
        self.assertIsNone(experiment.changes.latest_timeout())

        # Next, simulate a timeout.
        experiment.apply_lifecycle_state(lifecycle_timeout.value[-1])
        experiment.save()
        generate_nimbus_changelog(experiment, experiment.owner, "test message")

        # Timeout should be the latest changelog entry.
        self.assertEqual(
            experiment.changes.latest_timeout(), experiment.changes.latest_change()
        )

    def test_should_show_remote_settings_pending_true_for_reviewer(self):
        reviewer = UserFactory.create()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_WAITING
        )

        generate_nimbus_changelog(experiment, experiment.owner, "requested review")

        self.assertTrue(experiment.can_review(reviewer))
        self.assertTrue(experiment.should_show_remote_settings_pending(reviewer))

    def test_should_show_remote_settings_pending_false_for_requesting_user(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_WAITING
        )

        generate_nimbus_changelog(experiment, experiment.owner, "requested review")

        # Owner tries to review their own request
        self.assertFalse(experiment.can_review(experiment.owner))
        self.assertFalse(experiment.should_show_remote_settings_pending(experiment.owner))

    def test_should_show_timeout_message_true_with_real_timeout_changelog(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE
        )

        experiment.apply_lifecycle_state(
            NimbusExperimentFactory.LifecycleStates.DRAFT_WAITING
        )
        experiment.save()
        generate_nimbus_changelog(experiment, experiment.owner, "Waiting for review")

        self.assertFalse(experiment.should_show_timeout_message)

        experiment.apply_lifecycle_state(
            NimbusExperimentFactory.LifecycleStates.DRAFT_REVIEW
        )
        experiment.save()
        generate_nimbus_changelog(experiment, experiment.owner, "Timed out")

        self.assertTrue(experiment.should_show_timeout_message)

    def test_should_show_timeout_message_false_if_no_timeout(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE
        )

        generate_nimbus_changelog(experiment, experiment.owner, "normal change")

        self.assertFalse(experiment.should_show_timeout_message)

    def test_can_preview_to_draft_true_when_status_is_preview(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PREVIEW
        )
        self.assertEqual(experiment.status, NimbusExperiment.Status.PREVIEW)
        self.assertTrue(experiment.is_preview)
        self.assertTrue(experiment.can_preview_to_draft)
        self.assertTrue(experiment.can_preview_to_review)

    def test_can_preview_to_draft_false_when_status_is_not_preview(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )
        self.assertNotEqual(experiment.status, NimbusExperiment.Status.PREVIEW)
        self.assertFalse(experiment.is_preview)
        self.assertFalse(experiment.can_preview_to_draft)
        self.assertFalse(experiment.can_preview_to_review)

    def test_has_state_true(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_WAITING,
        )
        self.assertTrue(
            experiment.has_filter(
                Q(
                    status=NimbusExperiment.Status.DRAFT,
                    publish_status=NimbusExperiment.PublishStatus.WAITING,
                )
            )
        )

    def test_has_state_false(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_WAITING,
        )
        self.assertFalse(
            experiment.has_filter(
                Q(
                    status=NimbusExperiment.Status.DRAFT,
                    publish_status=NimbusExperiment.PublishStatus.IDLE,
                )
            )
        )

    @parameterized.expand(
        [
            [False, False, False, False, False, False],
            [True, False, False, False, True, False],
            [False, True, False, False, True, True],
            [False, False, True, False, True, True],
            [False, False, False, True, True, True],
        ]
    )
    def test_signoff_recommendations(
        self,
        risk_brand,
        risk_revenue,
        risk_partner_related,
        risk_ai,
        vp_recommended,
        legal_recommended,
    ):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            risk_brand=risk_brand,
            risk_revenue=risk_revenue,
            risk_partner_related=risk_partner_related,
            risk_ai=risk_ai,
        )
        self.assertEqual(experiment.signoff_recommendations["qa_signoff"], True)
        self.assertEqual(experiment.signoff_recommendations["vp_signoff"], vp_recommended)
        self.assertEqual(
            experiment.signoff_recommendations["legal_signoff"], legal_recommended
        )

    @parameterized.expand(
        [
            [False, 60, NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_WAITING],
            [False, 60, NimbusExperimentFactory.Lifecycles.PAUSING_APPROVE_WAITING],
            [False, 60, NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_WAITING],
            [True, 0, NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_WAITING],
            [True, 0, NimbusExperimentFactory.Lifecycles.PAUSING_APPROVE_WAITING],
            [True, 0, NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_WAITING],
        ]
    )
    def test_should_timeout(self, expected, timeout, lifecycle):
        with override_settings(KINTO_REVIEW_TIMEOUT=timeout):
            experiment = NimbusExperimentFactory.create_with_lifecycle(
                lifecycle, with_latest_change_now=True
            )
            self.assertEqual(experiment.should_timeout, expected)

    @parameterized.expand(
        [
            [NimbusExperiment.QAStatus.RED, "badge rounded-pill bg-danger"],
            [
                NimbusExperiment.QAStatus.YELLOW,
                "badge rounded-pill bg-warning text-dark",
            ],
            [NimbusExperiment.QAStatus.GREEN, "badge rounded-pill bg-success"],
            [NimbusExperiment.QAStatus.NOT_SET, "badge rounded-pill bg-secondary"],
        ]
    )
    def test_qa_status_badge_class(self, qa_status, expected_badge_class):
        experiment = NimbusExperimentFactory.create(
            name="Test Experiment", slug="test-experiment", qa_status=qa_status
        )
        self.assertEqual(experiment.qa_status_badge_class, expected_badge_class)

    def test_qa_run_date_accepts_valid_date(self):
        test_date = datetime.date(2024, 1, 15)
        experiment = NimbusExperimentFactory.create(qa_run_date=test_date)
        self.assertEqual(experiment.qa_run_date, test_date)

    def test_qa_run_test_plan_url_accepts_valid_url(self):
        test_url = "https://example.com/test-plan"
        experiment = NimbusExperimentFactory.create(qa_run_test_plan_url=test_url)
        self.assertEqual(experiment.qa_run_test_plan_url, test_url)

    def test_qa_run_testrail_url_accepts_valid_url(self):
        test_url = "https://testrail.example.com/index.php?/runs/view/12345"
        experiment = NimbusExperimentFactory.create(qa_run_testrail_url=test_url)
        self.assertEqual(experiment.qa_run_testrail_url, test_url)

    def test_clone_created_experiment(self):
        owner = UserFactory.create()
        required_experiment = NimbusExperimentFactory.create()
        excluded_experiment = NimbusExperimentFactory.create()
        parent = NimbusExperiment.objects.create(
            owner=owner,
            name="Parent Experiment",
            slug="parent-experiment",
            application=NimbusExperiment.Application.DESKTOP,
            conclusion_recommendations=["RERUN", "STOP"],
            takeaways_summary="takeaway",
            monitoring_data={"total_enrollments": 500, "total_unenrollments": 10},
        )
        NimbusExperimentBranchThroughRequired.objects.create(
            parent_experiment=parent,
            child_experiment=required_experiment,
            branch_slug=required_experiment.reference_branch.slug,
        )
        NimbusExperimentBranchThroughExcluded.objects.create(
            parent_experiment=parent,
            child_experiment=excluded_experiment,
            branch_slug=excluded_experiment.reference_branch.slug,
        )

        child = self._clone_experiment_and_assert_common_expectations(parent)

        # Specifically assert default values for a clone of a newly-created experiment
        self.assertEqual(child.public_description, "")
        self.assertEqual(child.risk_mitigation_link, "")
        self.assertEqual(
            child.proposed_duration, NimbusExperiment.DEFAULT_PROPOSED_DURATION
        )
        self.assertEqual(
            child.proposed_enrollment, NimbusExperiment.DEFAULT_PROPOSED_ENROLLMENT
        )
        self.assertEqual(child.population_percent, 0)
        self.assertEqual(child.total_enrolled_clients, 0)
        self.assertEqual(child.firefox_min_version, NimbusExperiment.Version.NO_VERSION)
        self.assertEqual(child.firefox_max_version, NimbusExperiment.Version.NO_VERSION)
        self.assertEqual(child.application, NimbusExperiment.Application.DESKTOP)
        self.assertEqual(child.channel, NimbusExperiment.Channel.NO_CHANNEL)
        self.assertEqual(child.channels, [])
        self.assertEqual(child.hypothesis, NimbusExperiment.HYPOTHESIS_DEFAULT)
        self.assertEqual(child.outcomes, [])
        self.assertEqual(child.segments, [])
        self.assertEqual(child.feature_configs.count(), 0)
        self.assertEqual(
            child.targeting_config_slug, NimbusExperiment.TargetingConfig.NO_TARGETING
        )

        self.assertIsNone(child.risk_ai)
        self.assertIsNone(child.risk_brand)
        self.assertIsNone(child.risk_message)
        self.assertIsNone(child.risk_partner_related)
        self.assertIsNone(child.risk_revenue)
        self.assertFalse(NimbusBucketRange.objects.filter(experiment=child).exists())
        self.assertFalse(child.is_rollout_dirty)
        self.assertFalse(child.takeaways_metric_gain)
        self.assertFalse(child.takeaways_qbr_learning)
        self.assertEqual(child.locales.all().count(), 0)
        self.assertEqual(child.countries.all().count(), 0)
        self.assertEqual(child.languages.all().count(), 0)
        self.assertEqual(child.projects.all().count(), 0)
        self.assertEqual(child.branches.all().count(), 0)
        self.assertEqual(child.subscribers.all().count(), 0)
        self.assertEqual(child.changes.all().count(), 1)
        self.assertEqual(child.conclusion_recommendations, [])
        self.assertIsNone(child.takeaways_gain_amount)
        self.assertIsNone(child.takeaways_summary)

    def test_clone_completed_experiment(self):
        parent = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE
        )
        self._clone_experiment_and_assert_common_expectations(parent)

    def test_clone_archived_experiment(self):
        parent = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE
        )
        parent.is_archived = True
        generate_nimbus_changelog(parent, parent.owner, "Archiving experiment")
        self._clone_experiment_and_assert_common_expectations(parent)

    def test_clone_with_rollout_branch_slug(self):
        parent = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE
        )
        rollout_branch = parent.branches.first()
        parent.is_rollout = True
        self._clone_experiment_and_assert_common_expectations(parent, rollout_branch.slug)

    def test_clone_with_rollout_branch_slug_invalid(self):
        parent = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE
        )
        parent.is_rollout = True
        with self.assertRaises(NimbusBranch.DoesNotExist):
            self._clone_experiment_and_assert_common_expectations(parent, "BAD SLUG")

    def test_clone_dirty_rollout(self):
        parent = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_DIRTY,
            is_rollout=True,
            is_rollout_dirty=True,
            use_group_id=False,
        )
        rollout_branch = parent.branches.first()
        child = self._clone_experiment_and_assert_common_expectations(
            parent,
            rollout_branch.slug,
        )
        self.assertFalse(child.is_rollout_dirty)

    def test_clone_resets_enable_review_slack_notifications(self):
        parent = NimbusExperimentFactory.create(
            enable_review_slack_notifications=False,
        )
        child = parent.clone("Child Experiment", parent.owner)
        self.assertTrue(child.enable_review_slack_notifications)

    def test_clone_resets_analysis_data(self):
        parent = NimbusExperimentFactory.create(
            analysis_data={"metadata": {"experiment_slug": "parent"}},
            analysis_last_updated=timezone.now(),
        )
        child = parent.clone("Child Experiment", parent.owner)
        self.assertIsNone(child.analysis_data)
        self.assertIsNone(child.analysis_last_updated)

    def _clone_experiment_and_assert_common_expectations(
        self, parent, rollout_branch_slug=None
    ):
        child = parent.clone("Child Experiment", parent.owner, rollout_branch_slug)

        # Explicitly set fields
        self.assertEqual(child.status, NimbusExperiment.Status.DRAFT)
        self.assertEqual(child.status_next, None)
        self.assertEqual(child.publish_status, NimbusExperiment.PublishStatus.IDLE)
        self.assertEqual(child.owner, parent.owner)
        self.assertEqual(child.parent, parent)
        self.assertEqual(child.is_archived, False)
        self.assertEqual(child.is_paused, False)
        self.assertEqual(child.is_rollout_dirty, False)
        self.assertEqual(child.proposed_release_date, None)
        self.assertEqual(child.release_date, None)
        self.assertEqual(child.enrollment_start_date, None)
        self.assertEqual(child.published_dto, None)
        self.assertEqual(child.published_date, None)
        self.assertEqual(child.results_data, None)
        self.assertEqual(child.analysis_data, None)
        self.assertEqual(child.analysis_last_updated, None)
        self.assertEqual(child.monitoring_data, None)
        self.assertEqual(child.takeaways_gain_amount, None)
        self.assertEqual(child.takeaways_metric_gain, False)
        self.assertEqual(child.takeaways_qbr_learning, False)
        self.assertEqual(child.takeaways_summary, None)
        self.assertEqual(child.use_group_id, True)
        self.assertEqual(child.conclusion_recommendations, [])
        self.assertEqual(child.qa_status, NimbusExperiment.QAStatus.NOT_SET)
        self.assertEqual(child.qa_comment, None)
        self.assertEqual(child.enable_review_slack_notifications, True)
        self.assertEqual(child.qa_run_date, None)
        self.assertEqual(child.qa_run_test_plan_url, None)
        self.assertEqual(child.qa_run_testrail_url, None)
        self.assertEqual(child._start_date, None)
        self.assertEqual(child._end_date, None)
        self.assertEqual(child._enrollment_end_date, None)
        self.assertEqual(child._computed_end_date, None)
        # Cloned fields
        self.assertEqual(child.name, "Child Experiment")
        self.assertEqual(child.slug, "child-experiment")
        self.assertEqual(child.public_description, parent.public_description)
        self.assertEqual(child.application, parent.application)
        self.assertEqual(child.channel, parent.channel)
        self.assertEqual(child.channels, parent.channels)
        self.assertEqual(child.hypothesis, parent.hypothesis)
        self.assertEqual(child.firefox_min_version, parent.firefox_min_version)
        self.assertEqual(child.firefox_max_version, parent.firefox_max_version)
        self.assertEqual(child.risk_mitigation_link, parent.risk_mitigation_link)
        self.assertEqual(child.outcomes, parent.outcomes)
        self.assertEqual(child.segments, parent.segments)
        self.assertEqual(child.targeting_config_slug, parent.targeting_config_slug)
        self.assertIsNone(child.risk_ai)
        self.assertIsNone(child.risk_brand)
        self.assertIsNone(child.risk_message)
        self.assertIsNone(child.risk_partner_related)
        self.assertIsNone(child.risk_revenue)

        self.assertFalse(NimbusBucketRange.objects.filter(experiment=child).exists())

        self.assertEqual(
            set(child.feature_configs.all().values_list("slug", flat=True)),
            set(parent.feature_configs.all().values_list("slug", flat=True)),
        )
        self.assertEqual(
            set(child.locales.all().values_list("code", flat=True)),
            set(parent.locales.all().values_list("code", flat=True)),
        )
        self.assertEqual(
            set(child.countries.all().values_list("code", flat=True)),
            set(parent.countries.all().values_list("code", flat=True)),
        )

        self.assertEqual(
            set(child.languages.all().values_list("code", flat=True)),
            set(parent.languages.all().values_list("code", flat=True)),
        )
        self.assertEqual(
            set(child.projects.all().values_list("slug", flat=True)),
            set(parent.projects.all().values_list("slug", flat=True)),
        )
        self.assertEqual(
            set(child.subscribers.all().values_list("id", flat=True)),
            set(),
        )

        self.assertEqual(child.is_rollout, parent.is_rollout)

        self.assertEqual(
            {
                (eb.child_experiment.slug, eb.branch_slug)
                for eb in NimbusExperimentBranchThroughRequired.objects.filter(
                    parent_experiment=parent
                )
            },
            {
                (eb.child_experiment.slug, eb.branch_slug)
                for eb in NimbusExperimentBranchThroughRequired.objects.filter(
                    parent_experiment=child
                )
            },
        )
        self.assertEqual(
            {
                (eb.child_experiment.slug, eb.branch_slug)
                for eb in NimbusExperimentBranchThroughExcluded.objects.filter(
                    parent_experiment=parent
                )
            },
            {
                (eb.child_experiment.slug, eb.branch_slug)
                for eb in NimbusExperimentBranchThroughExcluded.objects.filter(
                    parent_experiment=child
                )
            },
        )

        for parent_link in parent.documentation_links.all():
            child_link = child.documentation_links.get(title=parent_link.title)
            self.assertEqual(child_link.link, parent_link.link)

        self.assertEqual(child.changes.all().count(), 1)

        if rollout_branch_slug:
            self.assertTrue(child.is_rollout)
            self.assertEqual(
                child.proposed_duration, NimbusExperiment.DEFAULT_PROPOSED_DURATION
            )
            self.assertEqual(
                child.proposed_enrollment, NimbusExperiment.DEFAULT_PROPOSED_ENROLLMENT
            )
            self.assertEqual(child.population_percent, 0)
            self.assertEqual(child.total_enrolled_clients, 0)

            self.assertEqual(child.branches.count(), 1)
            child_branch = child.branches.first()
            parent_branch = parent.branches.get(slug=rollout_branch_slug)

            self.assertEqual(child.reference_branch.id, child_branch.id)
            self.assertEqual(child.reference_branch.slug, child_branch.slug)

            self.assertEqual(child_branch.name, parent_branch.name)
            self.assertEqual(child_branch.description, parent_branch.description)
            self.assertEqual(child_branch.ratio, parent_branch.ratio)
            self.assertEqual(
                set(child_branch.feature_values.values_list("value", flat=True)),
                set(parent_branch.feature_values.values_list("value", flat=True)),
            )
        else:
            self.assertFalse(child.is_rollout)
            self.assertEqual(child.proposed_duration, parent.proposed_duration)
            self.assertEqual(child.proposed_enrollment, parent.proposed_enrollment)
            self.assertEqual(child.population_percent, parent.population_percent)
            self.assertEqual(child.total_enrolled_clients, parent.total_enrolled_clients)
            if parent.reference_branch:
                self.assertEqual(
                    child.reference_branch.slug, parent.reference_branch.slug
                )
                self.assertNotEqual(child.reference_branch.id, parent.reference_branch.id)

            for parent_branch in parent.branches.all():
                child_branch = child.branches.get(slug=parent_branch.slug)
                self.assertEqual(child_branch.name, parent_branch.name)
                self.assertEqual(child_branch.description, parent_branch.description)
                self.assertEqual(child_branch.ratio, parent_branch.ratio)
                self.assertEqual(
                    set(child_branch.feature_values.values_list("value", flat=True)),
                    set(parent_branch.feature_values.values_list("value", flat=True)),
                )
        return child

    def test_get_changelogs_without_prior_change(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED
        )
        current_datetime = datetime.datetime(2021, 1, 1).date()
        timestamp = timezone.make_aware(
            datetime.datetime.combine(current_datetime, datetime.datetime.min.time())
        )
        time_format = "%I:%M %p %Z"
        local_timestamp = timezone.localtime(timestamp)
        formatted_timestamp = local_timestamp.strftime(time_format)

        experiment_changelogs = experiment.get_changelogs_by_date()

        self.assertEqual(len(experiment_changelogs[0]["changes"]), 1)
        self.assertEqual(
            experiment_changelogs,
            [
                {
                    "date": current_datetime,
                    "changes": [
                        {
                            "event": ChangeEventType.CREATION.name,
                            "event_message": (
                                f"{experiment.owner} created this experiment"
                            ),
                            "changed_by": experiment.owner,
                            "timestamp": formatted_timestamp,
                        },
                    ],
                }
            ],
        )

    def test_initial_log_of_cloned_experiment(self):
        experiment = NimbusExperimentFactory.create(
            slug="test-experiment",
            published_dto={"id": "experiment", "test": False},
        )
        user = UserFactory.create()
        current_date = timezone.now().date()
        timestamp = timezone.make_aware(
            datetime.datetime.combine(current_date, datetime.datetime.min.time())
        )
        time_format = "%I:%M %p %Z"
        local_timestamp = timezone.localtime(timestamp)
        formatted_timestamp = local_timestamp.strftime(time_format)

        cloned_experiment = experiment.clone(
            "test experiment clone", user, changed_on=timestamp
        )

        experiment_changelogs = cloned_experiment.get_changelogs_by_date()

        self.assertEqual(len(experiment_changelogs[0]["changes"]), 1)
        self.assertEqual(
            experiment_changelogs,
            [
                {
                    "date": current_date,
                    "changes": [
                        {
                            "event": ChangeEventType.CREATION.name,
                            "event_message": (
                                f"{user} cloned this experiment from "
                                f"{cloned_experiment.parent.name}"
                            ),
                            "changed_by": user,
                            "timestamp": formatted_timestamp,
                        },
                    ],
                }
            ],
        )

    def test_get_changelogs(self):
        experiment = NimbusExperimentFactory.create(
            slug="experiment-1",
            published_dto={"id": "experiment", "test": False},
        )
        user = UserFactory.create()
        time_format = "%I:%M %p %Z"
        current_date = timezone.now().date()

        timestamp_1 = timezone.make_aware(
            datetime.datetime.combine(current_date, datetime.datetime.min.time())
        )
        local_timestamp_1 = timezone.localtime(timestamp_1)
        formatted_timestamp_1 = local_timestamp_1.strftime(time_format)

        timestamp_2 = timestamp_1 + timezone.timedelta(hours=2)
        local_timestamp_2 = timezone.localtime(timestamp_2)
        formatted_timestamp_2 = local_timestamp_2.strftime(time_format)

        timestamp_3 = timestamp_2 + timezone.timedelta(hours=2)
        local_timestamp_3 = timezone.localtime(timestamp_3)
        formatted_timestamp_3 = local_timestamp_3.strftime(time_format)

        generate_nimbus_changelog(experiment, user, "created", timestamp_1)

        experiment.publish_status = NimbusExperiment.PublishStatus.REVIEW
        experiment.save()

        generate_nimbus_changelog(experiment, user, "publish_status change", timestamp_2)

        experiment.status = NimbusExperiment.Status.PREVIEW
        experiment.save()

        generate_nimbus_changelog(experiment, user, "status_next change", timestamp_3)

        experiment_changelogs = experiment.get_changelogs_by_date()

        self.assertEqual(len(experiment_changelogs[0]["changes"]), 3)

        self.assertEqual(
            experiment_changelogs,
            [
                {
                    "date": current_date,
                    "changes": [
                        {
                            "id": experiment_changelogs[0]["changes"][0]["id"],
                            "event": ChangeEventType.STATE.name,
                            "event_message": (
                                f"{user} changed value of Status from Draft to Preview"
                            ),
                            "changed_by": user,
                            "timestamp": formatted_timestamp_3,
                            "old_value": "Draft",
                            "new_value": "Preview",
                        },
                        {
                            "id": experiment_changelogs[0]["changes"][1]["id"],
                            "event": ChangeEventType.STATE.name,
                            "event_message": (
                                f"{user} changed value of Publish Status from "
                                f"Idle to Review"
                            ),
                            "changed_by": user,
                            "timestamp": formatted_timestamp_2,
                            "old_value": "Idle",
                            "new_value": "Review",
                        },
                        {
                            "event": ChangeEventType.CREATION.name,
                            "event_message": f"{user} created this experiment",
                            "changed_by": user,
                            "timestamp": formatted_timestamp_1,
                        },
                    ],
                }
            ],
        )

    def test_get_live_excluded_experiments(self):
        experiments = {
            slug: NimbusExperimentFactory.create_with_lifecycle(
                NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
                application=NimbusExperiment.Application.DESKTOP,
            )
            for slug in ("foo", "bar", "baz")
        }
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            slug="slug",
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
        )

        for excluded_slug, excluded_branch_slug in [("foo", "control")]:
            NimbusExperimentBranchThroughExcluded.objects.create(
                parent_experiment=experiment,
                child_experiment=experiments[excluded_slug],
                branch_slug=excluded_branch_slug,
            )

        excluded_live_experiments = experiment.excluded_live_deliveries
        self.assertEqual(len(excluded_live_experiments), 1)
        self.assertEqual(excluded_live_experiments.first(), experiments["foo"].slug)

    def test_get_no_live_excluded_experiments(self):
        for slug in ("foo", "bar", "baz"):
            NimbusExperimentFactory.create_with_lifecycle(
                NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
                slug=slug,
                application=NimbusExperiment.Application.DESKTOP,
            )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="slug",
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.NO_VERSION,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
        )

        excluded_live_experiments = experiment.excluded_live_deliveries
        self.assertEqual(len(excluded_live_experiments), 0)
        self.assertEqual(excluded_live_experiments, [])

    @parameterized.expand(
        [
            ("both_empty_locales", LocaleFactory, "locales", [], False, [], False, True),
            (
                "self_empty_countries",
                CountryFactory,
                "countries",
                [],
                False,
                ["US"],
                False,
                True,
            ),
            (
                "other_empty_languages",
                LanguageFactory,
                "languages",
                ["en"],
                False,
                [],
                False,
                True,
            ),
            (
                "include_match_locales",
                LocaleFactory,
                "locales",
                ["en-US"],
                False,
                ["en-US"],
                False,
                True,
            ),
            (
                "include_disjoint_countries",
                CountryFactory,
                "countries",
                ["US"],
                False,
                ["DE"],
                False,
                False,
            ),
            (
                "self_exclude_covers_other_locales",
                LocaleFactory,
                "locales",
                ["en-US", "fr"],
                True,
                ["en-US"],
                False,
                False,
            ),
            (
                "self_exclude_partial_languages",
                LanguageFactory,
                "languages",
                ["en"],
                True,
                ["en", "fr"],
                False,
                True,
            ),
            (
                "other_exclude_covers_self_countries",
                CountryFactory,
                "countries",
                ["US"],
                False,
                ["US", "DE"],
                True,
                False,
            ),
            (
                "both_exclude_languages",
                LanguageFactory,
                "languages",
                ["en"],
                True,
                ["fr"],
                True,
                True,
            ),
        ]
    )
    def test_audience_overlap(
        self,
        _name,
        factory,
        field,
        self_codes,
        self_exclude,
        other_codes,
        other_exclude,
        expected_overlap,
    ):
        self_experiment = NimbusExperimentFactory.create(
            slug="self-exp",
            **{field: [factory.create(code=code) for code in self_codes]},
            **{f"exclude_{field}": self_exclude},
        )
        other_experiment = NimbusExperimentFactory.create(
            slug="other-exp",
            **{field: [factory.create(code=code) for code in other_codes]},
            **{f"exclude_{field}": other_exclude},
        )
        candidates = NimbusExperiment.objects.filter(id=other_experiment.id)
        self.assertEqual(
            self_experiment.audience_overlap(candidates),
            ["other-exp"] if expected_overlap else [],
        )

    @parameterized.expand(
        [
            ("locale", LocaleFactory, "locales", "en-US", "fr"),
            ("country", CountryFactory, "countries", "US", "DE"),
            ("language", LanguageFactory, "languages", "en", "fr"),
        ]
    )
    def test_collision_warnings_skips_disjoint_audience(
        self, _name, factory, field, live_code, draft_code
    ):
        feature = NimbusFeatureConfigFactory.create(
            slug="disjoint-audience-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="peer",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_129,
            feature_configs=[feature],
            **{field: [factory.create(code=live_code)]},
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="draft",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_129,
            feature_configs=[feature],
            **{field: [factory.create(code=draft_code)]},
        )
        self.assertEqual(draft.collision_warnings["deliveries"], [])

    def test_collision_warnings_skips_disjoint_channels_non_desktop(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="fenix-disjoint-channels-feature",
            application=NimbusExperiment.Application.FENIX,
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="fenix-nightly-live",
            is_rollout=False,
            application=NimbusExperiment.Application.FENIX,
            channel=NimbusExperiment.Channel.NIGHTLY,
            feature_configs=[feature],
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="fenix-release-draft",
            is_rollout=False,
            application=NimbusExperiment.Application.FENIX,
            channel=NimbusExperiment.Channel.RELEASE,
            feature_configs=[feature],
        )
        self.assertEqual(draft.collision_warnings["deliveries"], [])

    def test_collision_warnings_empty_channels_intersects_anything(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="empty-channels-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        live = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="release-only-live",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="all-channels-draft",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[],
            feature_configs=[feature],
        )
        slugs = [d["slug"] for d in draft.collision_warnings["deliveries"]]
        self.assertIn(live.slug, slugs)

    def test_collision_warnings_skips_disjoint_channels(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="disjoint-channels-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="release-only-live",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[feature],
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="nightly-only-draft",
            is_rollout=False,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            feature_configs=[feature],
        )
        self.assertEqual(draft.collision_warnings["deliveries"], [])

    def test_collision_warnings_skips_disjoint_targeting_configs(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="disjoint-targeting-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="mac-only-live",
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
            feature_configs=[feature],
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="first-run-draft",
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            targeting_config_slug=NimbusExperiment.TargetingConfig.FIRST_RUN,
            feature_configs=[feature],
        )
        # Different non-empty targeting_config_slug — treated as disjoint.
        self.assertEqual(draft.collision_warnings["deliveries"], [])

    def test_collision_warnings_targeting_config_no_targeting_intersects_anything(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="no-targeting-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        live = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_APPROVE,
            slug="mac-only-live",
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
            feature_configs=[feature],
        )
        draft = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            slug="no-targeting-draft",
            is_rollout=True,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.RELEASE],
            targeting_config_slug=NimbusExperiment.TargetingConfig.NO_TARGETING,
            feature_configs=[feature],
        )
        # Draft has no targeting constraint → its audience is a superset, so
        # the live recipe's audience is wholly contained.
        slugs = [d["slug"] for d in draft.collision_warnings["deliveries"]]
        self.assertIn(live.slug, slugs)

    @parameterized.expand(
        [
            (
                NimbusExperiment.Application.DESKTOP,
                NimbusExperiment.Channel.NO_CHANNEL,
                [NimbusExperiment.Channel.RELEASE],
                "Release",
            ),
            (
                NimbusExperiment.Application.DESKTOP,
                NimbusExperiment.Channel.NO_CHANNEL,
                [NimbusExperiment.Channel.NIGHTLY, NimbusExperiment.Channel.BETA],
                "Beta, Nightly",
            ),
            (
                NimbusExperiment.Application.FENIX,
                NimbusExperiment.Channel.NIGHTLY,
                [],
                "Nightly",
            ),
        ]
    )
    def test_get_channel_display(self, application, channel, channels, expected):
        experiment = NimbusExperimentFactory.create(
            application=application,
            channel=channel,
            channels=channels,
        )
        self.assertEqual(experiment.get_channel_display, expected)

    def test_get_firefox_min_version_display(self):
        experiment = NimbusExperimentFactory.create(
            firefox_min_version=NimbusExperiment.Version.FIREFOX_100
        )
        self.assertEqual(experiment.get_firefox_min_version_display, "100.0")

    def test_get_firefox_max_version_display(self):
        experiment = NimbusExperimentFactory.create(
            firefox_max_version=NimbusExperiment.Version.FIREFOX_100
        )
        self.assertEqual(experiment.get_firefox_max_version_display, "100.0")

    def test_recipe_json_renders_published_dto(self):
        published_dto = {"published": "dto"}
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED, published_dto=published_dto
        )
        self.assertEqual(experiment.recipe_json, '{\n  "published": "dto"\n}')

    def test_recipe_json_renders_nimbus_experiment_serializer(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        serialized_keys = sorted(NimbusExperimentSerializer(experiment).data.keys())
        recipe_json_keys = sorted(json.loads(experiment.recipe_json.replace("\n", "")))
        self.assertEqual(serialized_keys, recipe_json_keys)

    def test_get_invalid_fields_errors(self):
        experiment_1 = NimbusExperimentFactory.create(
            name="test-experiment-1",
            public_description="",
        )
        errors = experiment_1.get_invalid_fields_errors()
        self.assertIn("This field may not be blank.", errors["public_description"])

        experiment_2 = NimbusExperimentFactory.create(
            name="test-experiment-2",
            feature_configs=[],
            population_percent=0,
        )
        errors = experiment_2.get_invalid_fields_errors()
        self.assertIn(
            "You must select a feature configuration from the drop down.",
            errors["feature_configs"],
        )
        self.assertIn(
            "Ensure this value is greater than or equal to 0.0001.",
            errors["population_percent"],
        )

        experiment_3 = NimbusExperimentFactory.create(
            name="test-experiment-3",
            public_description="",
            population_percent=0,
        )
        experiment_3.excluded_experiments.set([experiment_3])
        experiment_3.required_experiments.set([experiment_3])

        errors = experiment_3.get_invalid_fields_errors()
        self.assertIn("This field may not be blank.", errors["public_description"])
        self.assertIn(
            "This experiment cannot be included "
            "in the list of required or excluded experiments",
            errors["excluded_experiments_branches"],
        )
        self.assertIn(
            "This experiment cannot be included in the list of required or "
            "excluded experiments",
            errors["required_experiments_branches"],
        )

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.PublishStatus.IDLE,
                False,
                False,
            ),
            (
                NimbusExperiment.Status.PREVIEW,
                NimbusExperiment.PublishStatus.IDLE,
                False,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.IDLE,
                False,
                True,
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.IDLE,
                True,
                False,
            ),
            (
                NimbusExperiment.Status.COMPLETE,
                NimbusExperiment.PublishStatus.IDLE,
                False,
                False,
            ),
            (
                NimbusExperiment.Status.COMPLETE,
                NimbusExperiment.PublishStatus.IDLE,
                True,
                False,
            ),
        ]
    )
    def test_should_show_end_enrollment_experiment(
        self, status, publish_status, is_paused, expected
    ):
        published_dto = None
        if is_paused:
            published_dto = {"isEnrollmentPaused": True}
        experiment = NimbusExperimentFactory.create(
            status=status,
            publish_status=publish_status,
            is_rollout=False,
            published_dto=published_dto,
        )
        self.assertEqual(experiment.should_show_end_enrollment, expected)

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.PREVIEW,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.COMPLETE,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
        ]
    )
    def test_should_show_end_enrollment_rollout(self, status, publish_status, expected):
        experiment = NimbusExperimentFactory.create(
            status=status,
            publish_status=publish_status,
            is_rollout=True,
        )
        self.assertEqual(experiment.should_show_end_enrollment, expected)

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.PREVIEW,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.PublishStatus.IDLE,
                True,
            ),
            (
                NimbusExperiment.Status.COMPLETE,
                NimbusExperiment.PublishStatus.IDLE,
                False,
            ),
        ]
    )
    def test_should_show_end_experiment(self, status, publish_status, expected):
        experiment = NimbusExperimentFactory.create(
            status=status,
            publish_status=publish_status,
        )
        self.assertEqual(experiment.should_show_end_experiment, expected)

    @parameterized.expand(
        [
            (
                NimbusExperimentFactory.Lifecycles.LIVE_APPROVE,
                NimbusUIConstants.ReviewRequestMessages.LAUNCH_EXPERIMENT.value,
                False,
            ),
            (
                NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
                NimbusUIConstants.ReviewRequestMessages.LAUNCH_ROLLOUT.value,
                True,
            ),
            (
                NimbusExperimentFactory.Lifecycles.ENDING_APPROVE,
                NimbusUIConstants.ReviewRequestMessages.END_EXPERIMENT.value,
                False,
            ),
            (
                NimbusExperimentFactory.Lifecycles.PAUSING_APPROVE,
                NimbusUIConstants.ReviewRequestMessages.END_ENROLLMENT.value,
                False,
            ),
        ]
    )
    def test_remote_settings_pending_message_with_lifecycless(
        self, lifecycle, expected_message, is_rollout
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle, is_rollout=is_rollout
        )
        self.assertEqual(experiment.remote_settings_pending_message, expected_message)

    @parameterized.expand(
        [
            (
                NimbusExperimentFactory.Lifecycles.LIVE_APPROVE,
                NimbusUIConstants.ReviewRequestMessages.LAUNCH_EXPERIMENT.value,
                False,
            ),
            (
                NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE,
                NimbusUIConstants.ReviewRequestMessages.LAUNCH_ROLLOUT.value,
                True,
            ),
            (
                NimbusExperimentFactory.Lifecycles.ENDING_APPROVE,
                NimbusUIConstants.ReviewRequestMessages.END_EXPERIMENT.value,
                False,
            ),
            (
                NimbusExperimentFactory.Lifecycles.PAUSING_APPROVE,
                NimbusUIConstants.ReviewRequestMessages.END_ENROLLMENT.value,
                False,
            ),
            (
                NimbusExperimentFactory.Lifecycles.LIVE_DIRTY_ENDING_REVIEW_REQUESTED,
                NimbusUIConstants.ReviewRequestMessages.END_ROLLOUT.value,
                True,
            ),
            (
                NimbusExperimentFactory.Lifecycles.LIVE_DIRTY,
                NimbusUIConstants.ReviewRequestMessages.UPDATE_ROLLOUT.value,
                True,
            ),
        ]
    )
    def test_review_messages_and_action_type(
        self, lifecycle, expected_message, is_rollout
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle, is_rollout=is_rollout
        )
        self.assertEqual(experiment.review_messages(), expected_message)

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.DRAFT,
                None,
                False,
                False,
                "LAUNCH_EXPERIMENT",
            ),
            (
                NimbusExperiment.Status.DRAFT,
                None,
                True,
                False,
                "LAUNCH_ROLLOUT",
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                False,
                False,
                "END_ENROLLMENT",
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.COMPLETE,
                False,
                False,
                "END_EXPERIMENT",
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                True,
                True,
                "ADVANCE_ROLLOUT_PHASE",
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.DISABLED,
                True,
                True,
                "DISABLE_ROLLOUT",
            ),
            (
                NimbusExperiment.Status.DISABLED,
                NimbusExperiment.Status.LIVE,
                True,
                True,
                "START_ROLLOUT_PHASE",
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.COMPLETE,
                True,
                False,
                "END_EXPERIMENT",
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                True,
                False,
                "END_ENROLLMENT",
            ),
        ]
    )
    def test_rejection_block_from_rejection_changelog(
        self,
        status,
        status_next,
        is_rollout,
        with_phases,
        expected_flow_key,
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=is_rollout,
        )
        if with_phases:
            NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)

        experiment.status = status
        experiment.status_next = status_next

        for publish_status in (
            NimbusExperiment.PublishStatus.REVIEW,
            NimbusExperiment.PublishStatus.IDLE,
        ):
            experiment.publish_status = publish_status
            experiment.save()
            generate_nimbus_changelog(experiment, experiment.owner, "test message")

        block = experiment.rejection_block
        self.assertIsNotNone(block)
        self.assertEqual(
            block["action"],
            NimbusUIConstants.ReviewRequestMessages[expected_flow_key].value,
        )
        self.assertEqual(
            block["email"], experiment.changes.latest_rejection().changed_by.email
        )
        self.assertEqual(block["date"], experiment.changes.latest_rejection().changed_on)
        self.assertEqual(block["message"], "test message")

    def test_rejection_block_is_none_for_unmapped_status(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=False,
        )
        experiment.status = NimbusExperiment.Status.DISABLED
        experiment.status_next = None

        for publish_status in (
            NimbusExperiment.PublishStatus.REVIEW,
            NimbusExperiment.PublishStatus.IDLE,
        ):
            experiment.publish_status = publish_status
            experiment.save()
            generate_nimbus_changelog(experiment, experiment.owner, "test message")

        self.assertIsNotNone(experiment.changes.latest_rejection())
        self.assertIsNone(experiment.rejection_block)

    def test_save_populates_firefox_min_version_parsed_with_bang_notation(self):
        experiment = NimbusExperimentFactory.create(firefox_min_version="95.!")
        self.assertEqual(experiment._firefox_min_version_parsed, [95, 0, 0])

    def test_save_populates_firefox_min_version_parsed_with_semver(self):
        experiment = NimbusExperimentFactory.create(firefox_min_version="92.0.1")
        self.assertEqual(experiment._firefox_min_version_parsed, [92, 0, 1])

    def test_save_populates_firefox_min_version_parsed_with_empty_version(self):
        experiment = NimbusExperimentFactory.create(firefox_min_version="")
        self.assertEqual(experiment._firefox_min_version_parsed, [0, 0, 0])

    def test_save_populates_firefox_min_version_parsed_with_no_version(self):
        experiment = NimbusExperimentFactory.create(
            firefox_min_version=NimbusExperiment.Version.NO_VERSION
        )
        self.assertEqual(experiment._firefox_min_version_parsed, [0, 0, 0])

    def test_save_updates_firefox_min_version_parsed_on_version_change(self):
        experiment = NimbusExperimentFactory.create(firefox_min_version="95.!")
        self.assertEqual(experiment._firefox_min_version_parsed, [95, 0, 0])

        experiment.firefox_min_version = "100.1.0"
        experiment.save()
        self.assertEqual(experiment._firefox_min_version_parsed, [100, 1, 0])

    def test_save_handles_invalid_version_gracefully(self):
        experiment = NimbusExperimentFactory.create(firefox_min_version="invalid")
        self.assertEqual(experiment._firefox_min_version_parsed, [0, 0, 0])

    def test_all_version_constants_parse_correctly(self):
        for version_string, version_label in NimbusExperiment.Version.choices:
            if version_string == NimbusExperiment.Version.NO_VERSION:
                continue

            try:
                parsed = NimbusExperiment.Version.parse(version_string.replace("!", "0"))
                self.assertIsInstance(parsed.major, int)
                self.assertIsInstance(parsed.minor, int)
                self.assertIsInstance(parsed.micro, int)
                self.assertGreaterEqual(parsed.major, 0)
                self.assertGreaterEqual(parsed.minor, 0)
                self.assertGreaterEqual(parsed.micro, 0)
            except Exception as e:
                self.fail(
                    f"Failed to parse version constant {version_label} "
                    f"('{version_string}'): {e}"
                )

    @parameterized.expand(
        [
            (
                {
                    "v3": {
                        "errors": {
                            "ad_clicks": [
                                {"analysis_basis": "enrollments", "segment": "all"}
                            ],
                            "experiment": [],
                        },
                    }
                },
                True,
            ),
            (
                {
                    "v3": {
                        "errors": {"experiment": []},
                    }
                },
                False,
            ),
        ]
    )
    def test_check_experiment_has_results_errors(self, results_data, expected_results):
        experiment = NimbusExperimentFactory.create()

        experiment.results_data = results_data
        experiment.save()

        self.assertEqual(experiment.has_results_errors, expected_results)

    @parameterized.expand(
        [
            (None, {}, 0),
            ({"other_key": {}}, {}, 0),
            ({"v3": {"errors": {"experiment": []}}}, {}, 0),
            (
                {
                    "v3": {
                        "errors": {
                            "ad_clicks": [
                                {"analysis_basis": "enrollments", "segment": "all"},
                                {"analysis_basis": "exposures", "segment": "all"},
                            ],
                            "retained": [],
                            "experiment": [{"analysis_basis": "enrollments"}],
                        },
                    }
                },
                {"ad_clicks": 2, "experiment": 1},
                3,
            ),
        ]
    )
    def test_analysis_errors(self, results_data, expected_by_key, expected_count):
        experiment = NimbusExperimentFactory.create(results_data=results_data)

        self.assertEqual(experiment.analysis_errors_by_key, expected_by_key)
        self.assertEqual(experiment.analysis_errors_count, expected_count)

    @parameterized.expand(
        [
            (None, 0),
            ({"other_key": {}}, 0),
            ({"v3": {"errors": {"experiment": []}}}, 0),
            (
                {
                    "v3": {
                        "errors": {
                            "ad_clicks": [
                                {"analysis_basis": "enrollments"},
                                {"analysis_basis": "exposures"},
                            ],
                            "retained": [],
                            "experiment": [
                                {"analysis_basis": "enrollments"},
                                {"analysis_basis": "exposures"},
                            ],
                        },
                    }
                },
                3,
            ),
        ]
    )
    def test_results_errors_displayed_count(self, results_data, expected_count):
        experiment = NimbusExperimentFactory.create(results_data=results_data)

        self.assertEqual(experiment.results_errors_displayed_count, expected_count)

    def test_reviewer_emails_returns_sorted_distinct_approvers(self):
        experiment = NimbusExperimentFactory.create()
        approver = UserFactory.create(email="zoe@example.com")

        for changed_by, old_publish_status, new_publish_status in [
            (
                approver,
                NimbusExperiment.PublishStatus.REVIEW,
                NimbusExperiment.PublishStatus.APPROVED,
            ),
            (
                approver,
                NimbusExperiment.PublishStatus.REVIEW,
                NimbusExperiment.PublishStatus.APPROVED,
            ),
            (
                UserFactory.create(email="amy@example.com"),
                NimbusExperiment.PublishStatus.REVIEW,
                NimbusExperiment.PublishStatus.APPROVED,
            ),
            (
                UserFactory.create(email="requester@example.com"),
                NimbusExperiment.PublishStatus.IDLE,
                NimbusExperiment.PublishStatus.REVIEW,
            ),
            (
                UserFactory.create(email="rejecter@example.com"),
                NimbusExperiment.PublishStatus.REVIEW,
                NimbusExperiment.PublishStatus.IDLE,
            ),
        ]:
            NimbusChangeLogFactory.create(
                experiment=experiment,
                changed_by=changed_by,
                old_publish_status=old_publish_status,
                new_publish_status=new_publish_status,
            )

        self.assertEqual(
            experiment.reviewer_emails, ["amy@example.com", "zoe@example.com"]
        )

    def test_editor_emails_excludes_automated_changelog_user(self):
        experiment = NimbusExperimentFactory.create()
        editor = UserFactory.create(email="zoe@example.com")

        for changed_by in [
            editor,
            editor,
            UserFactory.create(email="amy@example.com"),
            UserFactory.create(email=settings.KINTO_DEFAULT_CHANGELOG_USER),
        ]:
            NimbusChangeLogFactory.create(
                experiment=experiment,
                changed_by=changed_by,
                old_publish_status=NimbusExperiment.PublishStatus.IDLE,
                new_publish_status=NimbusExperiment.PublishStatus.IDLE,
            )

        self.assertEqual(experiment.editor_emails, ["amy@example.com", "zoe@example.com"])

    def test_monitoring_summary_returns_none_when_no_monitoring_data(self):
        experiment = NimbusExperimentFactory.create(monitoring_data=None)
        self.assertIsNone(experiment.monitoring_summary)

    def test_monitoring_summary_returns_none_when_monitoring_data_empty(self):
        experiment = NimbusExperimentFactory.create(monitoring_data={})
        self.assertIsNone(experiment.monitoring_summary)

    def test_monitoring_summary_healthy(self):
        experiment = NimbusExperimentFactory.create(
            monitoring_data={
                "total_enrollments": 1000,
                "total_unenrollments": 50,
                "branches": {
                    "control": {"enrollments": 500, "unenrollments": 25},
                    "treatment": {"enrollments": 500, "unenrollments": 25},
                },
                "reasons_by_branch": {},
            }
        )
        summary = experiment.monitoring_summary
        self.assertIsNotNone(summary)
        self.assertEqual(summary["total_enrollments"], 1000)
        self.assertEqual(summary["total_unenrollments"], 50)
        self.assertAlmostEqual(summary["unenrollment_rate"], 5.0)
        self.assertFalse(summary["is_unenrollment_spike"])
        self.assertFalse(summary["is_srm"])
        for branch in summary["branches"]:
            self.assertIsNone(branch["top_reason"])

    def test_monitoring_summary_unenrollment_spike_detected(self):
        experiment = NimbusExperimentFactory.create(
            monitoring_data={
                "total_enrollments": 1000,
                "total_unenrollments": 150,
                "branches": {
                    "control": {"enrollments": 500, "unenrollments": 75},
                    "treatment": {"enrollments": 500, "unenrollments": 75},
                },
                "reasons_by_branch": {},
            }
        )
        summary = experiment.monitoring_summary
        self.assertTrue(summary["is_unenrollment_spike"])
        self.assertFalse(summary["is_srm"])

    def test_monitoring_summary_srm_detected(self):
        experiment = NimbusExperimentFactory.create(
            monitoring_data={
                "total_enrollments": 1000,
                "total_unenrollments": 50,
                "branches": {
                    "control": {"enrollments": 900},
                    "treatment": {"enrollments": 100},
                },
                "reasons_by_branch": {},
            }
        )
        summary = experiment.monitoring_summary
        self.assertFalse(summary["is_unenrollment_spike"])
        self.assertTrue(summary["is_srm"])

    def test_monitoring_summary_no_srm_for_configured_unequal_ratio(self):
        # A 95/5 split that matches the experiment's configured branch ratios
        # must not be flagged as SRM, even though it looks imbalanced versus an
        # equal distribution. Fails if branch_ratios isn't passed through.
        experiment = NimbusExperimentFactory.create(
            monitoring_data={
                "total_enrollments": 1000000,
                "total_unenrollments": 0,
                "branches": {
                    "control": {"enrollments": 950000},
                    "treatment": {"enrollments": 50000},
                },
                "reasons_by_branch": {},
            }
        )
        experiment.reference_branch.ratio = 95
        experiment.reference_branch.save()
        treatment = experiment.branches.get(slug="treatment")
        treatment.ratio = 5
        treatment.save()

        summary = experiment.monitoring_summary
        self.assertFalse(summary["is_srm"])

    def test_monitoring_summary_returns_top_reason_for_branches_with_reasons(self):
        experiment = NimbusExperimentFactory.create(
            monitoring_data={
                "total_enrollments": 1000,
                "total_unenrollments": 50,
                "branches": {
                    "control": {"enrollments": 500, "unenrollments": 25},
                },
                "reasons_by_branch": {
                    "control": {
                        "targeting_mismatch": {"1pct_count": 50},
                        "recipe-not-seen": {"1pct_count": 25},
                    }
                },
            }
        )
        summary = experiment.monitoring_summary
        self.assertIsNotNone(summary)
        branch = summary["branches"][0]
        self.assertEqual(branch["top_reason"], "targeting_mismatch")

    def test_monitoring_health_warnings_feature_conflict(self):
        experiment = NimbusExperimentFactory.create(
            _start_date=datetime.date.today()
            - datetime.timedelta(days=NimbusConstants.ZERO_ENROLLMENT_DAYS_THRESHOLD),
            monitoring_data={
                "total_enrollments": 2000,
                "enrollment_funnel": [
                    {
                        "status": NimbusExperiment.FunnelStatus.NOT_ENROLLED,
                        "reason": NimbusExperiment.FunnelReason.FEATURE_CONFLICT,
                        "app_name": APPLICATION_CONFIG_DESKTOP.app_name,
                        "branch": "control",
                        "conflict_slug": "other-slug",
                        "client_count": 8000,
                    },
                    {
                        "status": NimbusExperiment.FunnelStatus.ENROLLED,
                        "reason": NimbusExperiment.FunnelReason.QUALIFIED,
                        "app_name": APPLICATION_CONFIG_DESKTOP.app_name,
                        "branch": "control",
                        "conflict_slug": None,
                        "client_count": 2000,
                    },
                ],
            },
        )
        warnings = experiment.monitoring_health_warnings
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["type"], NimbusConstants.AlertType.FEATURE_CONFLICT)

    def test_monitoring_health_warnings_low_enrollment(self):
        experiment = NimbusExperimentFactory.create(
            _start_date=datetime.date.today()
            - datetime.timedelta(days=NimbusConstants.ZERO_ENROLLMENT_DAYS_THRESHOLD),
            monitoring_data={
                "total_enrollments": 0,
                "enrollment_funnel": [],
            },
        )
        warnings = experiment.monitoring_health_warnings
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["type"], NimbusConstants.AlertType.ZERO_ENROLLMENT)

    def test_enrollment_funnel_stages_returns_none_when_no_monitoring_data(self):
        experiment = NimbusExperimentFactory.create(monitoring_data=None)
        self.assertIsNone(experiment.enrollment_funnel_stages)

    def test_enrollment_funnel_stages_returns_none_when_funnel_empty(self):
        experiment = NimbusExperimentFactory.create(
            monitoring_data={"enrollment_funnel": []}
        )
        self.assertIsNone(experiment.enrollment_funnel_stages)

    def test_enrollment_funnel_stages_aggregates_counts(self):
        experiment = NimbusExperimentFactory.create(
            monitoring_data={
                "enrollment_funnel": [
                    {
                        "app_name": APPLICATION_CONFIG_DESKTOP.app_name,
                        "branch": "control",
                        "status": NimbusExperiment.FunnelStatus.ENROLLED,
                        "reason": NimbusExperiment.FunnelReason.QUALIFIED,
                        "conflict_slug": None,
                        "client_count": 750000,
                    },
                    {
                        "app_name": APPLICATION_CONFIG_DESKTOP.app_name,
                        "branch": None,
                        "status": NimbusExperiment.FunnelStatus.NOT_ENROLLED,
                        "reason": NimbusExperiment.FunnelReason.NOT_TARGETED,
                        "conflict_slug": None,
                        "client_count": 250000,
                    },
                ]
            }
        )
        result = experiment.enrollment_funnel_stages
        self.assertIsNotNone(result)
        self.assertEqual(result["total"], 1000000)
        labels = {s["label"] for s in result["stages"]}
        self.assertIn("Enrolled", labels)
        self.assertIn("Not Targeted", labels)
        enrolled = next(s for s in result["stages"] if s["label"] == "Enrolled")
        self.assertEqual(enrolled["client_count"], 750000)
        self.assertAlmostEqual(enrolled["pct"], 75.0)

    def test_enrollment_funnel_stages_links_conflict_slugs(self):
        NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            slug="other-experiment",
        )
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            monitoring_data={
                "enrollment_funnel": [
                    {
                        "app_name": APPLICATION_CONFIG_DESKTOP.app_name,
                        "branch": None,
                        "status": NimbusExperiment.FunnelStatus.NOT_ENROLLED,
                        "reason": NimbusExperiment.FunnelReason.FEATURE_CONFLICT,
                        "conflict_slug": "other-experiment",
                        "client_count": 100000,
                    },
                ]
            },
        )
        result = experiment.enrollment_funnel_stages
        conflict_stage = next(
            s
            for s in result["stages"]
            if s["reason"] == NimbusExperiment.FunnelReason.FEATURE_CONFLICT
        )
        self.assertIn(
            "other-experiment", [c["slug"] for c in conflict_stage["conflicts"]]
        )
        self.assertFalse(conflict_stage["has_null_conflict"])

    def test_enrollment_funnel_stage_conflicts_link_to_the_new_rollout_ui(self):
        SiteFlag.objects.create(
            name=SiteFlagNameChoices.NEW_DELIVERY_MENU.name,
            value=True,
        )
        conflicting_rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            slug="conflicting-rollout",
            is_rollout=True,
        )
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            monitoring_data={
                "enrollment_funnel": [
                    {
                        "app_name": APPLICATION_CONFIG_DESKTOP.app_name,
                        "branch": None,
                        "status": NimbusExperiment.FunnelStatus.NOT_ENROLLED,
                        "reason": NimbusExperiment.FunnelReason.FEATURE_CONFLICT,
                        "conflict_slug": conflicting_rollout.slug,
                        "client_count": 100,
                    },
                ]
            },
        )

        conflict_stage = next(
            s
            for s in experiment.enrollment_funnel_stages["stages"]
            if s["reason"] == NimbusExperiment.FunnelReason.FEATURE_CONFLICT
        )

        self.assertEqual(
            conflict_stage["conflicts"],
            [
                {
                    "slug": conflicting_rollout.slug,
                    "detail_url": reverse(
                        "new-nimbus-ui-rollout-detail",
                        kwargs={"slug": conflicting_rollout.slug},
                    ),
                }
            ],
        )

    def test_enrollment_funnel_stages_multiple_conflict_slugs(self):
        for i in (0, 1, 2):
            NimbusExperimentFactory.create_with_lifecycle(
                NimbusExperimentFactory.Lifecycles.CREATED,
                application=NimbusExperiment.Application.DESKTOP,
                slug=f"conflict-{i}",
            )

        experiment = NimbusExperimentFactory.create(
            monitoring_data={
                "enrollment_funnel": [
                    {
                        "app_name": APPLICATION_CONFIG_DESKTOP.app_name,
                        "branch": None,
                        "status": NimbusConstants.FunnelStatus.NOT_ENROLLED,
                        "reason": NimbusConstants.FunnelReason.FEATURE_CONFLICT,
                        "conflict_slug": "conflict-0,conflict-1,conflict-2,conflict-3",
                        "client_count": 100,
                    }
                ]
            }
        )

        result = experiment.enrollment_funnel_stages
        conflict_stage = next(
            s
            for s in result["stages"]
            if s["reason"] == NimbusExperiment.FunnelReason.FEATURE_CONFLICT
        )

        self.assertEqual(
            {c["slug"] for c in conflict_stage["conflicts"]},
            {"conflict-0", "conflict-1", "conflict-2"},
        )

    def test_enrollment_funnel_stages_flags_null_conflict_on_mobile(self):
        experiment = NimbusExperimentFactory.create(
            monitoring_data={
                "enrollment_funnel": [
                    {
                        "app_name": APPLICATION_CONFIG_IOS.app_name,
                        "branch": None,
                        "status": NimbusExperiment.FunnelStatus.NOT_ENROLLED,
                        "reason": NimbusExperiment.FunnelReason.FEATURE_CONFLICT,
                        "conflict_slug": None,
                        "client_count": 50000,
                    },
                ]
            }
        )
        result = experiment.enrollment_funnel_stages
        conflict_stage = next(
            s
            for s in result["stages"]
            if s["reason"] == NimbusExperiment.FunnelReason.FEATURE_CONFLICT
        )
        self.assertTrue(conflict_stage["has_null_conflict"])
        self.assertEqual(conflict_stage["conflicts"], [])


class TestNimbusBranch(TestCase):
    def test_str(self):
        experiment = NimbusExperimentFactory.create(name="experiment")
        branch = NimbusBranchFactory.create(experiment=experiment, name="branch")
        self.assertEqual(str(branch), "experiment: branch")


class TestNimbusDocumentLink(TestCase):
    def test_str(self):
        doco_link = NimbusDocumentationLinkFactory.create(
            title="doc", link="www.example.com"
        )
        self.assertEqual(str(doco_link), "doc (www.example.com)")


@parameterized_class(("application",), [list(NimbusExperiment.Application)])
class TestNimbusIsolationGroup(TestCase):
    def test_empty_isolation_group_creates_isolation_group_and_bucket_range(self):
        """
        Common case: A new empty isolation group for an experiment
        that is orthogonal to all other current experiments.  This will
        likely describe most experiment launches.
        """
        experiment = NimbusExperimentFactory.create(application=self.application)
        bucket = NimbusIsolationGroup.request_isolation_group_buckets(
            experiment.slug, experiment, 100
        )
        self.assertEqual(bucket.start, 0)
        self.assertEqual(bucket.end, 99)
        self.assertEqual(bucket.count, 100)
        self.assertEqual(bucket.isolation_group.name, experiment.slug)
        self.assertEqual(bucket.isolation_group.instance, 1)
        self.assertEqual(bucket.isolation_group.total, NimbusExperiment.BUCKET_TOTAL)
        if experiment.is_desktop:
            self.assertEqual(
                bucket.isolation_group.randomization_unit,
                BucketRandomizationUnit.GROUP_ID,
            )
        else:
            self.assertEqual(
                bucket.isolation_group.randomization_unit,
                experiment.application_config.randomization_unit,
            )

    def test_existing_isolation_group_adds_bucket_range(self):
        """
        Rare case: An isolation group with no buckets allocated already exists.
        This may become common when users can create their own isolation groups
        and then later assign experiments to them.
        """
        experiment = NimbusExperimentFactory.create(application=self.application)
        isolation_group = NimbusIsolationGroupFactory.create(
            name=experiment.slug, application=self.application
        )
        bucket = NimbusIsolationGroup.request_isolation_group_buckets(
            experiment.slug, experiment, 100
        )
        self.assertEqual(bucket.start, 0)
        self.assertEqual(bucket.end, 99)
        self.assertEqual(bucket.count, 100)
        self.assertEqual(bucket.isolation_group, isolation_group)
        if experiment.is_desktop:
            self.assertEqual(
                bucket.isolation_group.randomization_unit,
                BucketRandomizationUnit.GROUP_ID,
            )
        else:
            self.assertEqual(
                bucket.isolation_group.randomization_unit,
                experiment.application_config.randomization_unit,
            )

    def test_existing_isolation_group_with_buckets_adds_next_bucket_range(self):
        """
        Common case: An isolation group with experiment bucket allocations exists,
        and a subsequent bucket allocation is requested.  This will be the common case
        for any experiments that share an isolation group.
        """
        experiment = NimbusExperimentFactory.create(application=self.application)
        isolation_group = NimbusIsolationGroupFactory.create(
            name=experiment.slug, application=self.application
        )
        NimbusBucketRangeFactory.create(
            isolation_group=isolation_group, start=0, count=100
        )
        bucket = NimbusIsolationGroup.request_isolation_group_buckets(
            experiment.slug, experiment, 100
        )
        self.assertEqual(bucket.start, 100)
        self.assertEqual(bucket.end, 199)
        self.assertEqual(bucket.count, 100)
        self.assertEqual(bucket.isolation_group, isolation_group)
        if experiment.is_desktop:
            self.assertEqual(
                bucket.isolation_group.randomization_unit,
                BucketRandomizationUnit.GROUP_ID,
            )
        else:
            self.assertEqual(
                bucket.isolation_group.randomization_unit,
                experiment.application_config.randomization_unit,
            )

    def test_full_isolation_group_creates_next_isolation_group_adds_bucket_range(
        self,
    ):
        """
        Rare case:  An isolation group with experiment bucket allocations exists, and the
        next requested bucket allocation would overflow its total bucket range, and so a
        an isolation group with the same name but subsequent instance ID is created.

        This is currently treated naively, ie does not account for possible collisions and
        overlaps.  When this case becomes more common this will likely need to be given
        more thought.
        """
        experiment = NimbusExperimentFactory.create(application=self.application)
        isolation_group = NimbusIsolationGroupFactory.create(
            name=experiment.slug, application=self.application, total=100
        )
        NimbusBucketRangeFactory(isolation_group=isolation_group, count=100)
        bucket = NimbusIsolationGroup.request_isolation_group_buckets(
            experiment.slug, experiment, 100
        )
        self.assertEqual(bucket.start, 0)
        self.assertEqual(bucket.end, 99)
        self.assertEqual(bucket.count, 100)
        self.assertEqual(bucket.isolation_group.name, isolation_group.name)
        self.assertEqual(bucket.isolation_group.instance, isolation_group.instance + 1)

        if experiment.is_desktop:
            self.assertEqual(
                bucket.isolation_group.randomization_unit,
                BucketRandomizationUnit.GROUP_ID,
            )
        else:
            self.assertEqual(
                bucket.isolation_group.randomization_unit,
                experiment.application_config.randomization_unit,
            )

    def test_isolation_group_with_group_id(
        self,
    ):
        experiment = NimbusExperimentFactory.create(
            application=self.application, use_group_id=True
        )
        bucket = NimbusIsolationGroup.request_isolation_group_buckets(
            experiment.slug, experiment, 100
        )
        self.assertEqual(
            bucket.isolation_group.randomization_unit,
            BucketRandomizationUnit.GROUP_ID,
        )

    def test_existing_isolation_group_with_matching_name_but_not_application_is_filtered(
        self,
    ):
        """
        Now that isolation groups are bound to applications, we have to check for the
        case where isolation groups with the same name but different applications are
        treated separately.
        """
        name = "isolation group name"
        NimbusIsolationGroupFactory.create(
            name=name, application=NimbusExperiment.Application.DESKTOP
        )
        experiment = NimbusExperimentFactory.create(
            name=name, slug=name, application=NimbusExperiment.Application.FENIX
        )
        bucket = NimbusIsolationGroup.request_isolation_group_buckets(
            name, experiment, 100
        )
        self.assertEqual(bucket.isolation_group.name, name)
        self.assertEqual(
            bucket.isolation_group.application, NimbusExperiment.Application.FENIX
        )


class TestNimbusChangeLogManager(TestCase):
    def test_latest_review_request_returns_none_for_no_review_request(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        self.assertIsNone(experiment.changes.latest_review_request())

    def test_latest_review_request_returns_change_for_idle_to_review(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )

        experiment.publish_status = NimbusExperiment.PublishStatus.REVIEW
        experiment.save()

        change = generate_nimbus_changelog(experiment, experiment.owner, "test message")

        self.assertEqual(experiment.changes.latest_review_request(), change)

    def test_latest_review_request_returns_email_change_for_idle_to_review(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )

        experiment.publish_status = NimbusExperiment.PublishStatus.REVIEW
        experiment.save()

        generate_nimbus_changelog(experiment, experiment.owner, "test message")
        self.assertEqual(experiment.latest_review_requested_by, experiment.owner.email)

    def test_latest_review_request_returns_change_for_dirty_to_review(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_DIRTY,
            is_rollout=True,
        )

        experiment.publish_status = NimbusExperiment.PublishStatus.REVIEW
        experiment.save()

        change = generate_nimbus_changelog(experiment, experiment.owner, "test message")

        self.assertEqual(experiment.changes.latest_review_request(), change)

    def test_latest_review_request_returns_most_recent_review_request(self):
        reviewer = UserFactory()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        experiment.publish_status = NimbusExperiment.PublishStatus.REVIEW
        experiment.save()

        generate_nimbus_changelog(experiment, experiment.owner, "test message")

        experiment.publish_status = NimbusExperiment.PublishStatus.IDLE
        experiment.save()
        generate_nimbus_changelog(experiment, reviewer, "test message")

        experiment.publish_status = NimbusExperiment.PublishStatus.REVIEW
        experiment.save()

        second_request = generate_nimbus_changelog(
            experiment, experiment.owner, "test message"
        )

        self.assertEqual(experiment.changes.latest_review_request(), second_request)

    def test_latest_rejection_returns_none_for_no_rejection(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        self.assertIsNone(experiment.changes.latest_rejection())

    def test_latest_rejection_returns_rejection_for_review_to_idle(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )

        changes = []
        for publish_status in (
            NimbusExperiment.PublishStatus.REVIEW,
            NimbusExperiment.PublishStatus.IDLE,
        ):
            experiment.publish_status = publish_status
            experiment.save()
            changes.append(
                generate_nimbus_changelog(experiment, experiment.owner, "test message")
            )

        self.assertEqual(experiment.changes.latest_review_request(), changes[0])
        self.assertEqual(experiment.changes.latest_rejection(), changes[1])

    def test_latest_rejection_returns_rejection_for_review_to_dirty(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_DIRTY,
            is_rollout=True,
        )

        changes = []
        for publish_status in (
            NimbusExperiment.PublishStatus.REVIEW,
            NimbusExperiment.PublishStatus.IDLE,
        ):
            experiment.publish_status = publish_status
            experiment.save()
            changes.append(
                generate_nimbus_changelog(experiment, experiment.owner, "test message")
            )

        self.assertEqual(experiment.changes.latest_review_request(), changes[0])
        self.assertEqual(experiment.changes.latest_rejection(), changes[1])

    def test_latest_rejection_returns_rejection_for_waiting_to_idle(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )

        changes = []
        for publish_status in (
            NimbusExperiment.PublishStatus.REVIEW,
            NimbusExperiment.PublishStatus.APPROVED,
            NimbusExperiment.PublishStatus.WAITING,
            NimbusExperiment.PublishStatus.IDLE,
        ):
            experiment.publish_status = publish_status
            experiment.save()
            changes.append(
                generate_nimbus_changelog(experiment, experiment.owner, "test message")
            )

        self.assertEqual(experiment.changes.latest_review_request(), changes[0])
        self.assertEqual(experiment.changes.latest_rejection(), changes[3])

    def test_launch_to_live_is_not_considered_latest_rejection(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
        )

        experiment.status = NimbusExperiment.Status.LIVE
        experiment.publish_status = NimbusExperiment.PublishStatus.IDLE
        experiment.save()
        generate_nimbus_changelog(experiment, experiment.owner, "test message")

        self.assertIsNone(experiment.changes.latest_rejection())

    def test_update_live_is_not_considered_latest_rejection(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_WAITING,
            is_rollout=True,
            published_dto={"id": "cool-cat", "test": False},
        )

        experiment.status = NimbusExperiment.Status.LIVE
        experiment.publish_status = NimbusExperiment.PublishStatus.IDLE
        experiment.published_dto = {"id": "cool-cat", "test": True}

        experiment.save()
        generate_nimbus_changelog(experiment, experiment.owner, "test message")

        self.assertIsNone(experiment.changes.latest_rejection())

    def test_unchanged_published_dto_update_is_not_considered_latest_rejection(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_APPROVE_WAITING,
            is_rollout=True,
            published_dto={"id": "cool-cat", "test": False},
        )

        experiment.status = NimbusExperiment.Status.LIVE
        experiment.publish_status = NimbusExperiment.PublishStatus.IDLE
        experiment.save()
        generate_nimbus_changelog(
            experiment,
            experiment.owner,
            NimbusChangeLog.Messages.UPDATED_IN_KINTO,
        )

        self.assertIsNone(experiment.changes.latest_rejection())
        self.assertIsNone(experiment.rejection_block)

    def test_stale_timeout_not_returned(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        for publish_status in (
            NimbusExperiment.PublishStatus.REVIEW,
            NimbusExperiment.PublishStatus.APPROVED,
            NimbusExperiment.PublishStatus.WAITING,
            NimbusExperiment.PublishStatus.REVIEW,
            NimbusExperiment.PublishStatus.APPROVED,
        ):
            experiment.publish_status = publish_status
            experiment.save()
            generate_nimbus_changelog(experiment, experiment.owner, "test message")

        self.assertIsNone(experiment.changes.latest_timeout())

    def test_stale_rejection_not_returned(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        for publish_status in (
            NimbusExperiment.PublishStatus.REVIEW,
            NimbusExperiment.PublishStatus.APPROVED,
            NimbusExperiment.PublishStatus.WAITING,
            NimbusExperiment.PublishStatus.IDLE,
            NimbusExperiment.PublishStatus.REVIEW,
            NimbusExperiment.PublishStatus.APPROVED,
        ):
            experiment.publish_status = publish_status
            experiment.save()
            generate_nimbus_changelog(experiment, experiment.owner, "test message")

        self.assertIsNone(experiment.changes.latest_rejection())


class TestNimbusChangeLog(TestCase):
    def test_uses_message_if_set(self):
        changelog = NimbusChangeLogFactory.create()
        self.assertEqual(str(changelog), changelog.message)

    def test_formats_str_if_no_message_set(self):
        now = datetime.datetime.now()
        user = UserFactory.create()
        changelog = NimbusChangeLogFactory.create(
            changed_by=user,
            changed_on=now,
            old_status=NimbusExperiment.Status.DRAFT,
            new_status=NimbusExperiment.Status.PREVIEW,
            message=None,
        )
        self.assertEqual(str(changelog), f"Draft > Preview by {user.email} on {now}")


class TestNimbusBranchScreenshot(TestCase):
    def setUp(self):
        self.experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        self.branch = self.experiment.branches.first()
        self.image = SimpleUploadedFile("Capture.PNG", b"this is not a real image")
        self.screenshot = NimbusBranchScreenshot(
            branch=self.branch, description="Test description", image=self.image
        )

    @mock.patch("experimenter.experiments.models.uuid4")
    def test_nimbus_branch_screenshot_upload_to(self, mock_uuid4):
        with mock.patch.object(self.screenshot.image.storage, "save") as mock_save:
            mock_uuid4.return_value = "predictable"
            mock_save.return_value = "saved/path/dontcare"
            expected_filename = str(
                Path(self.experiment.slug, f"{mock_uuid4.return_value}.png"),
            )
            max_length = NimbusBranchScreenshot._meta.get_field("image").max_length
            self.screenshot.save()
            mock_save.assert_called_with(
                expected_filename, self.image, max_length=max_length
            )

    @mock.patch("experimenter.experiments.models.uuid4")
    def test_nimbus_branch_screenshot_delete_previous_on_save_change(self, mock_uuid4):
        with mock.patch.object(self.screenshot.image.storage, "delete") as mock_delete:
            mock_uuid4.return_value = "predictable"
            expected_filename = str(
                Path(self.experiment.slug, f"{mock_uuid4.return_value}.png"),
            )
            self.screenshot.save()
            new_image = SimpleUploadedFile("Capture2.PNG", b"fake new image")
            self.screenshot.image = new_image
            self.screenshot.save()
            mock_delete.assert_called_with(expected_filename)

    @mock.patch("experimenter.experiments.models.uuid4")
    def test_nimbus_branch_screenshot_preserve_previous_on_save_without_change(
        self, mock_uuid4
    ):
        with mock.patch.object(self.screenshot.image.storage, "delete") as mock_delete:
            self.screenshot.save()
            mock_delete.reset_mock()
            self.description = "different screenshot"
            self.screenshot.save()
            mock_delete.assert_not_called()

    @mock.patch("experimenter.experiments.models.uuid4")
    def test_nimbus_branch_screenshot_delete(self, mock_uuid4):
        with mock.patch.object(self.screenshot.image.storage, "delete") as mock_delete:
            mock_uuid4.return_value = "predictable"
            expected_filename = str(
                Path(self.experiment.slug, f"{mock_uuid4.return_value}.png"),
            )
            self.screenshot.save()
            self.screenshot.delete()
            mock_delete.assert_called_with(expected_filename)

    def test_clone_screenshot_with_missing_image_skips(self):
        self.screenshot.save()
        # Simulate a screenshot record whose image field has no file associated
        # (e.g., file was removed from storage or field was cleared)
        NimbusBranchScreenshot.objects.filter(id=self.screenshot.id).update(image="")
        self.screenshot.refresh_from_db()

        target_experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
        )
        target_branch = target_experiment.branches.first()
        initial_count = target_branch.screenshots.count()

        # Should not raise ValueError — just skip the broken screenshot
        result = self.screenshot.clone(target_branch)
        self.assertIsNone(result)
        self.assertEqual(target_branch.screenshots.count(), initial_count)


class NimbusFeatureConfigTests(TestCase):
    def test_feature_monitoring_url(self):
        feature = NimbusFeatureConfigFactory.create(
            slug="my-feature",
            application=NimbusExperiment.Application.DESKTOP,
        )
        self.assertEqual(
            feature.feature_monitoring_url,
            settings.FEATURE_MONITORING_URL.format(
                slug="my-feature", application="firefox_desktop"
            ),
        )

    def setUp(self):
        super().setUp()
        get_featmon_slugs.cache_clear()

    def tearDown(self):
        super().tearDown()
        get_featmon_slugs.cache_clear()

    def test_has_metric_hub_monitoring_true_when_slug_in_toml(self):
        toml = '[features.my_feature]\nslug = "my-feature"\n'
        feature = NimbusFeatureConfigFactory.create(slug="my-feature")
        with mock.patch("pathlib.Path.read_text", return_value=toml):
            self.assertTrue(feature.has_metric_hub_monitoring)

    def test_has_metric_hub_monitoring_false_when_slug_not_in_toml(self):
        toml = '[features.other_feature]\nslug = "other-feature"\n'
        feature = NimbusFeatureConfigFactory.create(slug="my-feature")
        with mock.patch("pathlib.Path.read_text", return_value=toml):
            self.assertFalse(feature.has_metric_hub_monitoring)

    def test_has_metric_hub_monitoring_false_when_file_not_found(self):
        feature = NimbusFeatureConfigFactory.create(slug="my-feature")
        with mock.patch("pathlib.Path.read_text", side_effect=FileNotFoundError):
            self.assertFalse(feature.has_metric_hub_monitoring)

    def test_has_metric_hub_monitoring_uses_key_as_slug_when_no_slug_field(self):
        toml = "[features.my_feature]\n"
        feature = NimbusFeatureConfigFactory.create(slug="my-feature")
        with mock.patch("pathlib.Path.read_text", return_value=toml):
            self.assertTrue(feature.has_metric_hub_monitoring)

    def test_schemas_between_versions(self):
        feature = NimbusFeatureConfigFactory.create()

        versions = {
            (v.major, v.minor, v.patch): v
            for v in NimbusFeatureVersion.objects.bulk_create(
                NimbusFeatureVersion(
                    major=major,
                    minor=minor,
                    patch=patch,
                )
                for major in range(1, 4)
                for minor in range(3)
                for patch in range(3)
            )
        }

        schemas = {
            schema.version: schema
            for schema in NimbusVersionedSchema.objects.bulk_create(
                NimbusVersionedSchemaFactory.build(
                    feature_config=feature,
                    version=versions[(major, minor, patch)],
                )
                for major in range(1, 4)
                for minor in range(3)
                for patch in range(3)
            )
        }

        results = feature.schemas_between_versions(
            packaging.version.Version("1.2"),
            packaging.version.Version("2.1.1"),
        )

        self.assertEqual(
            set(results),
            {
                schemas[versions[v]]
                for v in (
                    (1, 2, 0),
                    (1, 2, 1),
                    (1, 2, 2),
                    (2, 0, 0),
                    (2, 0, 1),
                    (2, 0, 2),
                    (2, 1, 0),
                    (2, 1, 1),
                )
            },
        )

    def test_get_versioned_schema_range_min_version_max_version_unsupported(self):
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusConstants.Application.DESKTOP
        )
        version = NimbusFeatureVersion.objects.create(major=121, minor=0, patch=0)
        unversioned_schema = NimbusVersionedSchema.objects.get(
            feature_config=feature, version=None
        )
        NimbusVersionedSchemaFactory.create(feature_config=feature, version=version)

        schemas_in_range = feature.get_versioned_schema_range(
            packaging.version.Version("111.0.0"), packaging.version.Version("112.0.0")
        )
        self.assertEqual(
            schemas_in_range,
            NimbusFeatureConfig.VersionedSchemaRange(
                min_version=packaging.version.Version("111.0.0"),
                max_version=packaging.version.Version("112.0.0"),
                schemas=[unversioned_schema],
                unsupported_in_range=False,
                unsupported_versions=[],
            ),
        )

    @parameterized.expand(
        [
            None,
            packaging.version.Version("122.0.0"),
        ]
    )
    def test_get_versioned_schema_range_min_version_unsupported(self, max_version):
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusConstants.Application.DESKTOP
        )
        version = NimbusFeatureVersion.objects.create(major=121, minor=0, patch=0)
        versioned_schema = NimbusVersionedSchemaFactory.create(
            feature_config=feature, version=version
        )

        info = feature.get_versioned_schema_range(
            packaging.version.Version("111.0.0"), max_version
        )
        self.assertEqual(
            info,
            NimbusFeatureConfig.VersionedSchemaRange(
                min_version=NimbusExperiment.Version.parse(
                    NimbusConstants.MIN_VERSIONED_FEATURE_VERSION[
                        NimbusExperiment.Application.DESKTOP
                    ]
                ),
                max_version=max_version,
                schemas=[versioned_schema],
                unsupported_in_range=False,
                unsupported_versions=[],
            ),
        )

    def test_get_versioned_schema_range_unsupported_app(self):
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusConstants.Application.DEMO_APP
        )
        unversioned_schema = feature.schemas.get(version=None)
        info = feature.get_versioned_schema_range(
            packaging.version.Version("1.0.0"), None
        )

        self.assertEqual(
            info,
            NimbusFeatureConfig.VersionedSchemaRange(
                min_version=packaging.version.Version("1.0.0"),
                max_version=None,
                schemas=[unversioned_schema],
                unsupported_in_range=False,
                unsupported_versions=[],
            ),
        )

    def test_get_versioned_schema_range_unsupported_in_range(self):
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusConstants.Application.DESKTOP
        )
        version = NimbusFeatureVersion.objects.create(major=123, minor=0, patch=0)
        NimbusVersionedSchemaFactory.create(feature_config=feature, version=version)
        schemas_in_range = feature.get_versioned_schema_range(
            packaging.version.Version("121.0.0"), packaging.version.Version("122.0.0")
        )

        self.assertEqual(
            schemas_in_range,
            NimbusFeatureConfig.VersionedSchemaRange(
                min_version=packaging.version.Version("121.0.0"),
                max_version=packaging.version.Version("122.0.0"),
                schemas=[],
                unsupported_in_range=True,
                unsupported_versions=[],
            ),
        )

    def test_get_versioned_schema_range_unsupported_versions(self):
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusConstants.Application.DESKTOP
        )
        versions = {
            (v.major, v.minor, v.patch): v
            for v in NimbusFeatureVersion.objects.bulk_create(
                NimbusFeatureVersion(major=major, minor=minor, patch=0)
                for major in (121, 122, 123)
                for minor in (0, 1)
            )
        }
        # There needs to exist another feature for the same app with versioned
        # schemas so that we can infer the application supports those versions.
        feature_2 = NimbusFeatureConfigFactory.create(
            application=NimbusConstants.Application.DESKTOP
        )
        NimbusVersionedSchema.objects.bulk_create(
            NimbusVersionedSchemaFactory.build(
                feature_config=feature_2,
                version=version,
            )
            for version in versions.values()
        )

        schema = NimbusVersionedSchemaFactory.create(
            feature_config=feature, version=versions[(122, 1, 0)]
        )
        schemas_in_range = feature.get_versioned_schema_range(
            packaging.version.Version("121.0.0"), packaging.version.Version("124.0.0")
        )

        self.assertEqual(
            schemas_in_range,
            NimbusFeatureConfig.VersionedSchemaRange(
                min_version=packaging.version.Version("121.0.0"),
                max_version=packaging.version.Version("124.0.0"),
                schemas=[schema],
                unsupported_in_range=False,
                unsupported_versions=[
                    versions[v]
                    for v in (
                        (123, 1, 0),
                        (123, 0, 0),
                        (122, 0, 0),
                        (121, 1, 0),
                        (121, 0, 0),
                    )
                ],
            ),
        )

    def test_get_versioned_schema_range(self):
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusConstants.Application.DESKTOP
        )
        versions = {
            (v.major, v.minor, v.patch): v
            for v in NimbusFeatureVersion.objects.bulk_create(
                NimbusFeatureVersion(major=major, minor=minor, patch=0)
                for major in (121, 122, 123)
                for minor in (0, 1)
            )
        }
        schemas = {
            schema.version: schema
            for schema in NimbusVersionedSchema.objects.bulk_create(
                NimbusVersionedSchemaFactory.build(
                    feature_config=feature,
                    version=version,
                )
                for version in versions.values()
            )
        }

        schemas_in_range = feature.get_versioned_schema_range(
            packaging.version.Version("122.0.0"), packaging.version.Version("123.1.0")
        )

        self.assertEqual(
            schemas_in_range,
            NimbusFeatureConfig.VersionedSchemaRange(
                min_version=packaging.version.Version("122.0.0"),
                max_version=packaging.version.Version("123.1.0"),
                schemas=[
                    schemas[versions[v]]
                    for v in (
                        (123, 1, 0),
                        (123, 0, 0),
                        (122, 1, 0),
                        (122, 0, 0),
                    )
                ],
                unsupported_in_range=False,
                unsupported_versions=[],
            ),
        )

    def test_feature_config_can_have_subscribers(self):
        user1 = UserFactory.create()
        user2 = UserFactory.create()
        feature = NimbusFeatureConfigFactory.create()
        feature.subscribers.add(user1, user2)

        self.assertEqual(feature.subscribers.count(), 5)
        self.assertIn(user1, feature.subscribers.all())
        self.assertIn(user2, feature.subscribers.all())

    def test_user_can_subscribe_to_multiple_feature_configs(self):
        user = UserFactory.create()
        feature1 = NimbusFeatureConfigFactory.create()
        feature2 = NimbusFeatureConfigFactory.create()
        feature1.subscribers.add(user)
        feature2.subscribers.add(user)

        self.assertEqual(user.subscribed_nimbus_features.count(), 2)
        self.assertIn(feature1, user.subscribed_nimbus_features.all())
        self.assertIn(feature2, user.subscribed_nimbus_features.all())


class ApplicationConfigTests(TestCase):
    application_config = experimenter.experiments.constants.APPLICATION_CONFIG_DESKTOP

    def setUp(self):
        super().setUp()

        self.features = {
            slug: NimbusFeatureConfigFactory.create(
                slug=slug, name=slug, application=NimbusExperiment.Application.DESKTOP
            )
            for slug in ("feature-1", "feature-2")
        }

    def _create_experiment(self, feature_ids, firefox_min_version):
        return NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=firefox_min_version,
            feature_configs=[self.features[feature_id] for feature_id in feature_ids],
        )

    @parameterized.expand(
        [
            (None,),
            ({"feature-2": "bogus-collection"},),
        ]
    )
    def test_get_kinto_collection_for_default(self, kinto_collections_by_feature_id):
        with mock.patch.object(
            self.application_config,
            "kinto_collections_by_feature_id",
            kinto_collections_by_feature_id,
        ):
            experiment = self._create_experiment(
                ["feature-1"], NimbusExperiment.Version.FIREFOX_100
            )
            self.assertEqual(
                experiment.kinto_collection,
                self.application_config.default_kinto_collection,
            )

    @parameterized.expand(
        [
            ({"feature-1": "collection-1"}, NimbusExperiment.Version.FIREFOX_141, None),
            (
                {"feature-1": "collection-1"},
                NimbusExperiment.Version.FIREFOX_142,
                "collection-1",
            ),
            (
                {"feature-1": "collection-1", "feature-2": "collection-2"},
                NimbusExperiment.Version.FIREFOX_141,
                None,
            ),
            (
                {"feature-1": "collection-1", "feature-2": "collection-2"},
                NimbusExperiment.Version.FIREFOX_142,
                None,
            ),
        ]
    )
    def test_get_kinto_collection_for_multiple(
        self, kinto_collections_by_feature_id, firefox_min_version, kinto_collection
    ):
        with mock.patch.object(
            self.application_config,
            "kinto_collections_by_feature_id",
            kinto_collections_by_feature_id,
        ):
            experiment = self._create_experiment(
                ["feature-1", "feature-2"], firefox_min_version
            )

            if kinto_collection is None:
                with self.assertRaisesRegex(
                    TargetingMultipleKintoCollectionsError,
                    "Experiment targets multiple collections",
                ):
                    experiment.kinto_collection  # noqa: B018
            else:
                self.assertEqual(experiment.kinto_collection, kinto_collection)

    @parameterized.expand(
        [
            (None, {"default-collection"}),
            (
                {
                    "feature-1": "collection-1",
                    "feature-2": "collection-2",
                    "feature-3": "collection-1",
                },
                {"default-collection", "collection-1", "collection-2"},
            ),
        ]
    )
    def test_kinto_collections(
        self, kinto_collections_by_feature_id, expected_collections
    ):
        application_config = ApplicationConfig(
            name="Bogus App",
            slug="bogus-app",
            app_name="bogus_app",
            channel_app_id={},
            default_kinto_collection="default-collection",
            randomization_unit=BucketRandomizationUnit.NORMANDY,
            is_web=False,
            kinto_collections_by_feature_id=kinto_collections_by_feature_id,
            preview_collection="nimbus-preview",
        )

        self.assertEqual(
            application_config.kinto_collections,
            expected_collections,
        )

    def test_targeting_formatted_with_complex_expression(self):
        locale_ca = LocaleFactory.create(code="en-CA")
        locale_us = LocaleFactory.create(code="en-US")
        country_us = CountryFactory.create(code="US")
        country_ca = CountryFactory.create(code="CA")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_100,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_110,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
            channels=[NimbusExperiment.Channel.RELEASE],
            locales=[locale_ca, locale_us],
            countries=[country_us, country_ca],
        )
        result = experiment.targeting_formatted
        expected = """browserSettings.update.channel in ["release"] &&
version|versionCompare("110.*") <= 0 &&
os.isMac &&
version|versionCompare("100.!") >= 0 &&
locale in ["en-CA", "en-US"] &&
region in ["CA", "US"]"""
        self.assertEqual(result, expected)


class TestNimbusAlert(TestCase):
    def test_str_representation(self):
        experiment = NimbusExperimentFactory.create(slug="test-experiment")
        alert = NimbusAlert.objects.create(
            experiment=experiment,
            alert_type=NimbusConstants.AlertType.EXPERIMENT_LAUNCHED,
            message="🚀 Experiment is now live",
        )
        expected = f"{experiment.slug} - {alert.alert_type} - {alert.sent_on}"
        self.assertEqual(str(alert), expected)

    def test_was_sent_recently_returns_true_for_recent_alert(self):
        experiment = NimbusExperimentFactory.create()
        NimbusAlert.objects.create(
            experiment=experiment,
            alert_type=NimbusConstants.AlertType.ANALYSIS_ERROR,
            message="Recent error",
        )
        self.assertTrue(
            NimbusAlert.was_sent_recently(
                experiment,
                NimbusConstants.AlertType.ANALYSIS_ERROR,
                within_hours=24,
            )
        )

    def test_was_sent_recently_returns_false_for_old_alert(self):
        experiment = NimbusExperimentFactory.create()
        alert = NimbusAlert.objects.create(
            experiment=experiment,
            alert_type=NimbusConstants.AlertType.ANALYSIS_ERROR,
            message="Old error",
        )
        NimbusAlert.objects.filter(id=alert.id).update(
            sent_on=timezone.now() - datetime.timedelta(days=2)
        )
        self.assertFalse(
            NimbusAlert.was_sent_recently(
                experiment,
                NimbusConstants.AlertType.ANALYSIS_ERROR,
                within_hours=24,
            )
        )

    def test_was_sent_recently_returns_false_when_no_alert(self):
        experiment = NimbusExperimentFactory.create()

        self.assertFalse(
            NimbusAlert.was_sent_recently(
                experiment, NimbusConstants.AlertType.ANALYSIS_ERROR
            )
        )


class TestNimbusRolloutPhase(TestCase):
    def test_str(self):
        phase = NimbusRolloutPhaseFactory.create(population_percent=25)
        phase.refresh_from_db()
        self.assertEqual(str(phase), "Rollout phase (25.0000%)")

    def test_duration_days_and_display(self):
        phase = NimbusRolloutPhaseFactory.build(
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 1, 15),
        )
        self.assertEqual(phase.duration_days, 14)
        self.assertEqual(phase.duration_display, "14 days")

        phase.end_date = datetime.date(2026, 1, 6)
        self.assertEqual(phase.duration_days, 5)
        self.assertEqual(phase.duration_display, "5 days")

    def test_days_elapsed_capped(self):
        today = timezone.now().date()
        day = datetime.timedelta(days=1)

        phase = NimbusRolloutPhaseFactory.build(
            start_date=today - 3 * day, end_date=today + 3 * day
        )
        self.assertEqual(phase.days_elapsed_capped, 3)

        phase = NimbusRolloutPhaseFactory.build(
            start_date=today - 10 * day, end_date=today - day
        )
        self.assertEqual(phase.days_elapsed_capped, 9)

        phase = NimbusRolloutPhaseFactory.build(start_date=today - 2 * day, end_date=None)
        self.assertEqual(phase.days_elapsed_capped, 2)

    def test_effective_start_date_prefers_actual_start_date(self):
        phase = NimbusRolloutPhaseFactory.build(
            start_date=datetime.date(2026, 1, 1),
            actual_start_date=datetime.date(2026, 1, 5),
        )
        self.assertEqual(phase.effective_start_date, datetime.date(2026, 1, 5))

        phase.actual_start_date = None
        self.assertEqual(phase.effective_start_date, datetime.date(2026, 1, 1))

    def test_duration_and_days_elapsed_use_actual_start_date(self):
        today = timezone.now().date()
        day = datetime.timedelta(days=1)

        phase = NimbusRolloutPhaseFactory.build(
            start_date=today - 10 * day,
            actual_start_date=today - 4 * day,
            end_date=today + 3 * day,
        )
        self.assertEqual(phase.duration_days, 7)
        self.assertEqual(phase.days_elapsed, 4)

    def test_duration_none_without_dates(self):
        phase = NimbusRolloutPhaseFactory.build(start_date=None, end_date=None)
        self.assertIsNone(phase.duration_days)
        self.assertIsNone(phase.duration_display)

    def test_days_elapsed(self):
        today = timezone.now().date()
        day = datetime.timedelta(days=1)

        phase = NimbusRolloutPhaseFactory.build(
            start_date=today - 3 * day, end_date=today + 3 * day
        )
        self.assertEqual(phase.days_elapsed, 3)

        phase = NimbusRolloutPhaseFactory.build(
            start_date=today - 10 * day, end_date=today - day
        )
        self.assertEqual(phase.days_elapsed, 10)

        phase = NimbusRolloutPhaseFactory.build(start_date=None, end_date=None)
        self.assertEqual(phase.days_elapsed, 0)

    def test_clone_copies_rollout_phases(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=100)

        cloned = experiment.clone("Cloned Schedule", experiment.owner)

        self.assertEqual(cloned.rollout_phases.count(), 2)
        self.assertEqual(
            list(cloned.rollout_phases.values_list("population_percent", flat=True)),
            [Decimal("10.0000"), Decimal("100.0000")],
        )

    def test_clone_clears_rollout_phase_actual_start_date(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            start_date=datetime.date(2025, 12, 1),
            actual_start_date=datetime.date(2025, 12, 15),
        )

        cloned = experiment.clone("Cloned Schedule", experiment.owner)
        phase = cloned.rollout_phases.get()
        phase.start_date = datetime.date(2026, 12, 15)
        phase.save()

        phase.refresh_from_db()
        self.assertIsNone(phase.actual_start_date)
        self.assertEqual(phase.effective_start_date, datetime.date(2026, 12, 15))


class TestNimbusRolloutPlanTemplate(TestCase):
    def test_str(self):
        template = NimbusRolloutPlanTemplate.objects.create(name="High risk", phases=[])
        self.assertEqual(str(template), "High risk")

    def test_summary(self):
        self.assertEqual(
            NimbusRolloutPlanTemplate.summary([1, 10, 50, 100]),
            "1% → 10% → 50% → 100%",
        )

    def test_summary_trims_trailing_zeros(self):
        self.assertEqual(NimbusRolloutPlanTemplate.summary([2.5, 100.0]), "2.5% → 100%")


class TestRolloutPhaseProgress(TestCase):
    def test_annotated_rollout_phases_marks_progress(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment, population_percent=percent
            )
            for percent in (1, 10, 50, 100)
        ]
        experiment.rollout_phase = phases[2]
        experiment.save()
        statuses = [p.card_status for p in experiment.annotated_rollout_phases()]
        self.assertEqual(statuses, ["complete", "complete", "in_progress", "not_started"])

    def test_annotated_rollout_phases_marks_progress_after_step_down(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment, population_percent=percent
            )
            for percent in (50, 100, 25)
        ]
        experiment.rollout_phase = phases[1]
        experiment.save()
        statuses = [p.card_status for p in experiment.annotated_rollout_phases()]
        self.assertEqual(statuses, ["complete", "in_progress", "not_started"])

    def test_annotated_rollout_phases_all_not_started_when_no_current_phase(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        for percent in (1, 10):
            NimbusRolloutPhaseFactory.create(
                experiment=experiment, population_percent=percent
            )
        statuses = [p.card_status for p in experiment.annotated_rollout_phases()]
        self.assertEqual(statuses, ["not_started", "not_started"])

    def test_annotated_rollout_phases_annotates_status_display_and_number(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment, population_percent=percent
            )
            for percent in (10, 50, 100)
        ]
        experiment.rollout_phase = phases[1]
        experiment.save()

        annotated = experiment.annotated_rollout_phases()
        self.assertEqual([p.number for p in annotated], [1, 2, 3])
        self.assertEqual(
            [p.card_status_display for p in annotated],
            [
                NimbusUIConstants.ROLLOUT_PHASE_STATUS_DISPLAY[status]
                for status in (
                    NimbusUIConstants.RolloutPhaseStatus.COMPLETE,
                    NimbusUIConstants.RolloutPhaseStatus.IN_PROGRESS,
                    NimbusUIConstants.RolloutPhaseStatus.NOT_STARTED,
                )
            ],
        )

    def test_annotated_rollout_phases_marks_current_phase_disabled(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment, population_percent=percent
            )
            for percent in (10, 50, 100)
        ]
        experiment.rollout_phase = phases[1]
        experiment.status = NimbusExperiment.Status.DISABLED
        experiment.save()

        annotated = experiment.annotated_rollout_phases()
        self.assertEqual(
            [p.card_status for p in annotated],
            ["complete", "disabled", "not_started"],
        )
        self.assertEqual(
            [p.card_status_display["label"] for p in annotated],
            ["Complete", "Disabled", "Not started"],
        )
        self.assertEqual([p.is_current for p in annotated], [False, True, False])

    def test_annotated_rollout_phases_marks_current_phase_in_progress_when_live(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment, population_percent=percent
            )
            for percent in (10, 50)
        ]
        experiment.rollout_phase = phases[1]
        experiment.save()

        annotated = experiment.annotated_rollout_phases()
        self.assertEqual([p.card_status for p in annotated], ["complete", "in_progress"])
        self.assertEqual([p.is_current for p in annotated], [False, True])

    def test_annotated_rollout_phases_marks_current_phase_complete_when_complete(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
            is_rollout=True,
        )
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment, population_percent=percent
            )
            for percent in (10, 50)
        ]
        experiment.rollout_phase = phases[1]
        experiment.save()

        annotated = experiment.annotated_rollout_phases()
        self.assertEqual([p.card_status for p in annotated], ["complete", "complete"])
        self.assertEqual([p.is_current for p in annotated], [False, False])

    def test_current_rollout_phase_display_returns_disabled_phase(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )
        phase = NimbusRolloutPhaseFactory.create(experiment=experiment)
        experiment.rollout_phase = phase
        experiment.status = NimbusExperiment.Status.DISABLED
        experiment.save()

        current = experiment.current_rollout_phase_display
        self.assertEqual(current, phase)
        self.assertEqual(
            current.card_status, NimbusUIConstants.RolloutPhaseStatus.DISABLED
        )


class TestAdvanceRolloutPhase(TestCase):
    def setUp(self):
        self.experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )
        self.phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=self.experiment,
                population_percent=percent,
                start_date=None,
                end_date=None,
            )
            for percent in (1, 10, 100)
        ]

    def test_advance_from_no_phase_starts_first_phase(self):
        today = timezone.now().date()
        self.experiment.stage_rollout_phase_advance()
        self.experiment.advance_rollout_phase()
        self.experiment.refresh_from_db()
        self.phases[0].refresh_from_db()

        self.assertEqual(self.experiment.rollout_phase, self.phases[0])
        self.assertIsNone(self.experiment.rollout_phase_next)
        self.assertEqual(
            self.experiment.population_percent, self.phases[0].population_percent
        )
        self.assertEqual(self.phases[0].actual_start_date, today)
        self.assertIsNone(self.phases[0].start_date)

    def test_stage_advance_updates_proposed_population_without_advancing_phase(self):
        self.experiment.rollout_phase = self.phases[0]
        self.experiment.population_percent = self.phases[0].population_percent
        self.experiment.save()

        next_phase = self.experiment.stage_rollout_phase_advance()
        self.experiment.refresh_from_db()
        self.phases[0].refresh_from_db()
        self.phases[1].refresh_from_db()

        self.assertEqual(next_phase, self.phases[1])
        self.assertEqual(self.experiment.rollout_phase, self.phases[0])
        self.assertEqual(self.experiment.rollout_phase_next, self.phases[1])
        self.assertEqual(
            self.experiment.population_percent, self.phases[1].population_percent
        )
        self.assertIsNone(self.phases[0].end_date)
        self.assertIsNone(self.phases[1].actual_start_date)

    def test_advance_commits_staged_phase(self):
        self.experiment.rollout_phase = self.phases[0]
        self.experiment.save()
        self.experiment.stage_rollout_phase_advance()

        self.experiment.advance_rollout_phase()
        self.experiment.refresh_from_db()
        self.phases[0].refresh_from_db()
        self.phases[1].refresh_from_db()

        self.assertEqual(self.experiment.rollout_phase, self.phases[1])
        self.assertIsNone(self.experiment.rollout_phase_next)
        self.assertEqual(self.phases[0].end_date, timezone.now().date())
        self.assertEqual(self.phases[1].actual_start_date, timezone.now().date())

    def test_advance_stamps_dates_and_moves_pointer(self):
        today = timezone.now().date()
        planned_start = datetime.date(2026, 1, 1)
        self.phases[1].start_date = planned_start
        self.phases[1].save()
        self.experiment.rollout_phase = self.phases[0]
        self.experiment.save()
        self.experiment.stage_rollout_phase_advance()

        self.experiment.advance_rollout_phase()
        self.experiment.refresh_from_db()
        self.phases[0].refresh_from_db()
        self.phases[1].refresh_from_db()

        self.assertEqual(self.phases[0].end_date, today)
        self.assertEqual(self.phases[1].actual_start_date, today)
        self.assertEqual(self.phases[1].start_date, planned_start)
        self.assertEqual(self.experiment.rollout_phase, self.phases[1])
        self.assertIsNone(self.experiment.rollout_phase_next)
        self.assertEqual(
            self.experiment.population_percent, self.phases[1].population_percent
        )

    def test_advance_starts_subsequent_phase_with_zero_population(self):
        today = timezone.now().date()
        self.phases[1].population_percent = 0
        self.phases[1].save()
        self.experiment.rollout_phase = self.phases[0]
        self.experiment.rollout_phase_next = self.phases[1]
        self.experiment.save()

        self.experiment.advance_rollout_phase()
        self.experiment.refresh_from_db()
        self.phases[0].refresh_from_db()
        self.phases[1].refresh_from_db()

        self.assertEqual(self.experiment.rollout_phase, self.phases[1])
        self.assertEqual(self.phases[0].end_date, today)
        self.assertEqual(self.phases[1].actual_start_date, today)
        self.assertEqual(
            self.experiment.population_percent, self.phases[1].population_percent
        )

    def test_advance_does_not_start_first_phase_with_zero_population(self):
        self.phases[0].population_percent = 0
        self.phases[0].save()
        self.experiment.rollout_phase_next = self.phases[0]
        self.experiment.save()

        self.experiment.advance_rollout_phase()
        self.experiment.refresh_from_db()
        self.phases[0].refresh_from_db()

        self.assertIsNone(self.experiment.rollout_phase)
        self.assertIsNone(self.phases[0].actual_start_date)

    def test_completing_phase_finalizes_start_to_actual(self):
        today = timezone.now().date()
        self.phases[0].start_date = datetime.date(2099, 1, 1)
        self.phases[0].save()

        self.experiment.stage_rollout_phase_advance()
        self.experiment.advance_rollout_phase()
        self.experiment.stage_rollout_phase_advance()
        self.experiment.advance_rollout_phase()
        self.phases[0].refresh_from_db()

        self.assertEqual(self.phases[0].actual_start_date, today)
        self.assertEqual(self.phases[0].start_date, today)
        self.assertEqual(self.phases[0].end_date, today)

    def test_advance_past_last_phase_without_staged_phase_is_noop(self):
        self.experiment.rollout_phase = self.phases[2]
        self.experiment.save()

        self.experiment.advance_rollout_phase()
        self.experiment.refresh_from_db()
        self.phases[2].refresh_from_db()

        self.assertIsNone(self.phases[2].end_date)
        self.assertEqual(self.experiment.rollout_phase, self.phases[2])
        self.assertIsNone(self.experiment.rollout_phase_next)

    def test_advance_with_no_phases_is_noop(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        experiment.advance_rollout_phase()
        experiment.refresh_from_db()
        self.assertIsNone(experiment.rollout_phase)
        self.assertIsNone(experiment.rollout_phase_next)

    def test_stage_advance_with_no_phases_is_noop(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )

        next_phase = experiment.stage_rollout_phase_advance()

        self.assertIsNone(next_phase)
        self.assertIsNone(experiment.rollout_phase_next)

    def test_stage_advance_from_no_current_phase_stages_first_phase(self):
        next_phase = self.experiment.stage_rollout_phase_advance()
        self.experiment.refresh_from_db()

        self.assertEqual(next_phase, self.phases[0])
        self.assertIsNone(self.experiment.rollout_phase)
        self.assertEqual(self.experiment.rollout_phase_next, self.phases[0])
        self.assertEqual(
            self.experiment.population_percent, self.phases[0].population_percent
        )

    def test_stage_advance_reuses_already_staged_phase(self):
        self.experiment.rollout_phase = self.phases[0]
        self.experiment.rollout_phase_next = self.phases[2]
        self.experiment.save()

        next_phase = self.experiment.stage_rollout_phase_advance()

        self.assertEqual(next_phase, self.phases[2])
        self.assertEqual(self.experiment.rollout_phase_next, self.phases[2])
        self.assertEqual(
            self.experiment.population_percent, self.phases[2].population_percent
        )

    def test_stage_advance_past_last_phase_is_noop(self):
        self.experiment.rollout_phase = self.phases[2]
        self.experiment.save()

        next_phase = self.experiment.stage_rollout_phase_advance()

        self.assertIsNone(next_phase)
        self.assertIsNone(self.experiment.rollout_phase_next)
        self.assertEqual(self.experiment.rollout_phases.count(), 3)

    def test_stage_advance_stages_subsequent_zero_population_phase(self):
        self.phases[1].population_percent = 0
        self.phases[1].save()
        self.experiment.rollout_phase = self.phases[0]
        self.experiment.save()

        next_phase = self.experiment.stage_rollout_phase_advance()
        self.experiment.refresh_from_db()

        self.assertEqual(next_phase, self.phases[1])
        self.assertEqual(self.experiment.rollout_phase_next, self.phases[1])
        self.assertEqual(
            self.experiment.population_percent, self.phases[1].population_percent
        )

    def test_stage_advance_does_not_stage_first_phase_with_zero_population(self):
        self.phases[0].population_percent = 0
        self.phases[0].save()

        next_phase = self.experiment.stage_rollout_phase_advance()
        self.experiment.refresh_from_db()

        self.assertIsNone(next_phase)
        self.assertIsNone(self.experiment.rollout_phase_next)

    def test_advance_replaces_estimated_current_phase_end_date(self):
        previous_end_date = timezone.now().date() - datetime.timedelta(days=1)
        self.phases[0].end_date = previous_end_date
        self.phases[0].save()
        self.experiment.rollout_phase = self.phases[0]
        self.experiment.rollout_phase_next = self.phases[1]
        self.experiment.save()

        self.experiment.advance_rollout_phase()
        self.phases[0].refresh_from_db()

        self.assertEqual(self.phases[0].end_date, timezone.now().date())

    def test_resuming_disabled_rollout_preserves_previous_phase_end_date(self):
        previous_end_date = timezone.now().date() - datetime.timedelta(days=3)
        self.phases[0].end_date = previous_end_date
        self.phases[0].save()
        self.experiment.status = NimbusExperiment.Status.DISABLED
        self.experiment.rollout_phase = self.phases[0]
        self.experiment.rollout_phase_next = self.phases[1]
        self.experiment.save()

        self.experiment.advance_rollout_phase()
        self.experiment.refresh_from_db()
        self.phases[0].refresh_from_db()
        self.phases[1].refresh_from_db()

        self.assertEqual(self.phases[0].end_date, previous_end_date)
        self.assertEqual(
            self.phases[1].actual_start_date,
            timezone.now().date(),
        )
        self.assertEqual(self.experiment.rollout_phase, self.phases[1])

    def test_end_current_rollout_phase_is_noop_without_current_phase(self):
        self.experiment.rollout_phase = None
        self.experiment.save()

        self.experiment.end_current_rollout_phase()

        self.assertIsNone(self.experiment.rollout_phase)

    def test_end_current_rollout_phase_is_noop_without_phases(self):
        legacy_rollout = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )

        legacy_rollout.end_current_rollout_phase()

        self.assertFalse(legacy_rollout.rollout_phases.exists())

    def test_end_current_rollout_phase_replaces_estimated_end_date(self):
        previous_end_date = timezone.now().date() - datetime.timedelta(days=1)
        self.phases[0].end_date = previous_end_date
        self.phases[0].save()
        self.experiment.rollout_phase = self.phases[0]
        self.experiment.save()

        self.experiment.end_current_rollout_phase()
        self.phases[0].refresh_from_db()

        self.assertEqual(self.phases[0].end_date, timezone.now().date())

    def test_end_current_rollout_phase_sets_dates(self):
        actual_start_date = timezone.now().date() - datetime.timedelta(days=7)
        self.phases[0].actual_start_date = actual_start_date
        self.phases[0].save()
        self.experiment.rollout_phase = self.phases[0]
        self.experiment.save()

        self.experiment.end_current_rollout_phase()
        self.phases[0].refresh_from_db()

        self.assertEqual(self.phases[0].start_date, actual_start_date)
        self.assertEqual(self.phases[0].end_date, timezone.now().date())

    def test_clone_resets_phase_pointers(self):
        self.experiment.rollout_phase = self.phases[1]
        self.experiment.rollout_phase_next = self.phases[2]
        self.experiment.save()

        cloned = self.experiment.clone("Cloned Phase Pointers", self.experiment.owner)

        self.assertIsNone(cloned.rollout_phase)
        self.assertIsNone(cloned.rollout_phase_next)


class TestIsPreviewComplete(TestCase):
    @parameterized.expand(
        [
            (NimbusExperiment.Status.DRAFT, True, False),
            (NimbusExperiment.Status.PREVIEW, True, False),
            (NimbusExperiment.Status.LIVE, True, True),
            (NimbusExperiment.Status.COMPLETE, True, True),
            (NimbusExperiment.Status.DISABLED, True, True),
            (NimbusExperiment.Status.LIVE, False, True),
        ]
    )
    def test_is_preview_complete(self, status, has_preview_change, expected):
        experiment = NimbusExperimentFactory.create(
            status=status,
            is_rollout=True,
        )
        if has_preview_change:
            NimbusChangeLogFactory.create(
                experiment=experiment,
                new_status=NimbusExperiment.Status.PREVIEW,
            )

        self.assertEqual(experiment.is_preview_complete, expected)


class TestRolloutReviewControls(TestCase):
    def test_rollout_review_controls_none_when_not_in_review(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
        )
        self.assertIsNone(experiment.rollout_review_controls)

    def test_rollout_review_controls_none_for_unmatched_review_state(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_rollout=True,
        )
        self.assertIsNone(experiment.rollout_review_controls)

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.DRAFT,
                NimbusExperiment.Status.LIVE,
                "nimbus-ui-new-draft-review-to-approve-rollout",
                "nimbus-ui-new-draft-review-to-reject-rollout",
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.LIVE,
                "nimbus-ui-new-approve-advance-phase-review-rollout",
                "nimbus-ui-new-reject-advance-phase-review-rollout",
            ),
            (
                NimbusExperiment.Status.LIVE,
                NimbusExperiment.Status.DISABLED,
                "nimbus-ui-new-live-to-disabled-review-approve-rollout",
                "nimbus-ui-new-live-to-disabled-review-reject-rollout",
            ),
            (
                NimbusExperiment.Status.DISABLED,
                NimbusExperiment.Status.LIVE,
                "nimbus-ui-new-disabled-to-live-review-approve-rollout",
                "nimbus-ui-new-disabled-to-live-review-reject-rollout",
            ),
        ]
    )
    def test_rollout_review_controls_maps_state_to_urls(
        self, status, status_next, approve_url, reject_url
    ):
        experiment = NimbusExperimentFactory.create(
            status=status,
            status_next=status_next,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
            is_rollout=True,
        )
        controls = experiment.rollout_review_controls
        self.assertEqual(controls["approve_url"], approve_url)
        self.assertEqual(controls["reject_url"], reject_url)


class TestExperimentReviewControls(TestCase):
    def test_experiment_review_controls_for_launch_review(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
        )
        controls = experiment.sidebar_review_controls
        self.assertEqual(controls["approve_url"], "nimbus-ui-new-review-to-approve")
        self.assertEqual(controls["reject_url"], "nimbus-ui-new-review-to-draft")

    @parameterized.expand(
        [
            (
                NimbusExperiment.Status.LIVE,
                "nimbus-ui-new-approve-end-enrollment",
                "nimbus-ui-new-cancel-end-enrollment",
            ),
            (
                NimbusExperiment.Status.COMPLETE,
                "nimbus-ui-new-approve-end-experiment",
                "nimbus-ui-new-cancel-end-experiment",
            ),
        ]
    )
    def test_experiment_review_controls_for_live_review(
        self, status_next, approve_url, reject_url
    ):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.LIVE,
            status_next=status_next,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
        )
        controls = experiment.sidebar_review_controls
        self.assertEqual(controls["approve_url"], approve_url)
        self.assertEqual(controls["reject_url"], reject_url)

    @parameterized.expand(
        [
            (NimbusExperiment.Status.COMPLETE, datetime.date(2026, 1, 8), True),
            (NimbusExperiment.Status.COMPLETE, None, False),
            (NimbusExperiment.Status.LIVE, datetime.date(2026, 1, 8), False),
        ]
    )
    def test_has_observed(self, status, enrollment_end_date, expected):
        experiment = NimbusExperimentFactory.create(
            status=status,
            _enrollment_end_date=enrollment_end_date,
        )
        self.assertEqual(experiment.has_observed, expected)

    def test_experiment_review_controls_none_when_not_in_review(self):
        experiment = NimbusExperimentFactory.create(
            status=NimbusExperiment.Status.DRAFT,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
        )
        self.assertIsNone(experiment.sidebar_review_controls)


class TestRolloutSidebarStateHelpers(TestCase):
    def live_rollout(self):
        return NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=True,
        )

    def disabled_rollout(self):
        experiment = self.live_rollout()
        experiment.status = NimbusExperiment.Status.DISABLED
        experiment.save()
        return experiment

    def test_is_rolling_out_when_live_rollout(self):
        self.assertTrue(self.live_rollout().is_rolling_out)

    def test_is_rolling_out_when_disabled_rollout(self):
        self.assertTrue(self.disabled_rollout().is_rolling_out)

    def test_is_rolling_out_false_when_draft(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        self.assertFalse(experiment.is_rolling_out)

    def test_has_pending_rollout_transition_false_when_idle(self):
        experiment = NimbusExperimentFactory.create(
            publish_status=NimbusExperiment.PublishStatus.IDLE,
            is_rollout=True,
        )
        self.assertFalse(experiment.has_pending_rollout_transition)

    @parameterized.expand(
        [
            (NimbusExperiment.PublishStatus.REVIEW,),
            (NimbusExperiment.PublishStatus.APPROVED,),
            (NimbusExperiment.PublishStatus.WAITING,),
        ]
    )
    def test_has_pending_rollout_transition_true_while_not_idle(self, publish_status):
        experiment = NimbusExperimentFactory.create(
            publish_status=publish_status,
            is_rollout=True,
        )
        self.assertTrue(experiment.has_pending_rollout_transition)

    def test_current_rollout_phase_display_returns_in_progress_phase(self):
        experiment = self.live_rollout()
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment, population_percent=percent
            )
            for percent in (1, 10, 50)
        ]
        experiment.rollout_phase = phases[1]
        experiment.save()

        current = experiment.current_rollout_phase_display
        self.assertEqual(current, phases[1])
        self.assertEqual(current.number, 2)

    def test_current_rollout_phase_display_none_when_no_current_phase(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        self.assertIsNone(experiment.current_rollout_phase_display)

    def test_next_rollout_phase_none_when_no_phases(self):
        self.assertIsNone(self.live_rollout().next_rollout_phase)

    def test_next_rollout_phase_returns_following_phase(self):
        experiment = self.live_rollout()
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment, population_percent=percent
            )
            for percent in (1, 10)
        ]
        experiment.rollout_phase = phases[0]
        experiment.save()
        self.assertEqual(experiment.next_rollout_phase, phases[1])

    def test_next_rollout_phase_none_on_last_phase(self):
        experiment = self.live_rollout()
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment, population_percent=percent
            )
            for percent in (1, 10)
        ]
        experiment.rollout_phase = phases[1]
        experiment.save()
        self.assertIsNone(experiment.next_rollout_phase)

    def test_next_rollout_phase_returns_following_phase_with_zero_population(self):
        experiment = self.live_rollout()
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment, population_percent=percent
            )
            for percent in (10, 0)
        ]
        experiment.rollout_phase = phases[0]
        experiment.save()
        self.assertEqual(experiment.next_rollout_phase, phases[1])

    def test_next_rollout_phase_number_returns_position_of_next_phase(self):
        experiment = self.live_rollout()
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment, population_percent=percent
            )
            for percent in (1, 10, 50)
        ]
        experiment.rollout_phase = phases[1]
        experiment.save()
        self.assertEqual(experiment.next_rollout_phase_number, 3)

    def test_next_rollout_phase_number_none_on_last_phase(self):
        experiment = self.live_rollout()
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment, population_percent=percent
            )
            for percent in (1, 10)
        ]
        experiment.rollout_phase = phases[1]
        experiment.save()
        self.assertIsNone(experiment.next_rollout_phase_number)

    def test_should_advance_rollout_phase_true_on_next_phase_start_date(self):
        experiment = self.live_rollout()
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment,
                population_percent=percent,
                start_date=datetime.date.today(),
            )
            for percent in (10, 50)
        ]
        experiment.rollout_phase = phases[0]
        experiment.save()
        self.assertTrue(experiment.should_advance_rollout_phase)

    def test_should_advance_rollout_phase_false_before_next_phase_start_date(self):
        experiment = self.live_rollout()
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment,
                population_percent=percent,
                start_date=datetime.date.today() + datetime.timedelta(days=1),
            )
            for percent in (10, 50)
        ]
        experiment.rollout_phase = phases[0]
        experiment.save()
        self.assertFalse(experiment.should_advance_rollout_phase)

    def test_should_advance_rollout_phase_false_without_next_phase_start_date(self):
        experiment = self.live_rollout()
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment, population_percent=percent, start_date=None
            )
            for percent in (10, 50)
        ]
        experiment.rollout_phase = phases[0]
        experiment.save()
        self.assertFalse(experiment.should_advance_rollout_phase)

    def test_should_advance_rollout_phase_false_when_not_rolling_out(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=10,
            start_date=datetime.date.today(),
        )
        self.assertFalse(experiment.should_advance_rollout_phase)

    def test_should_advance_rollout_phase_false_when_advance_already_staged(self):
        experiment = self.live_rollout()
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment,
                population_percent=percent,
                start_date=datetime.date.today(),
            )
            for percent in (10, 50)
        ]
        experiment.rollout_phase = phases[0]
        experiment.save()
        experiment.stage_rollout_phase_advance()
        self.assertFalse(experiment.should_advance_rollout_phase)

    def test_should_advance_rollout_phase_true_when_next_has_zero_population(self):
        experiment = self.live_rollout()
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment,
                population_percent=percent,
                start_date=datetime.date.today(),
            )
            for percent in (10, 0)
        ]
        experiment.rollout_phase = phases[0]
        experiment.save()
        self.assertTrue(experiment.should_advance_rollout_phase)

    def test_should_advance_rollout_phase_false_on_last_phase(self):
        experiment = self.live_rollout()
        phases = [
            NimbusRolloutPhaseFactory.create(
                experiment=experiment,
                population_percent=percent,
                start_date=datetime.date.today(),
            )
            for percent in (10, 50)
        ]
        experiment.rollout_phase = phases[1]
        experiment.save()
        self.assertFalse(experiment.should_advance_rollout_phase)

    def test_active_rollout_stage_setup_when_draft(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
        )
        self.assertEqual(experiment.active_rollout_stage, "setup")

    def test_active_rollout_stage_preview_when_previewing(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.PREVIEW,
            is_rollout=True,
        )
        self.assertEqual(experiment.active_rollout_stage, "preview")

    def test_active_rollout_stage_setup_when_review_requested_from_draft(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LAUNCH_REVIEW_REQUESTED,
            is_rollout=True,
        )
        self.assertTrue(experiment.is_review_timeline)
        self.assertEqual(experiment.active_rollout_stage, "setup")

    def test_active_rollout_stage_setup_when_review_requested_from_preview(self):
        experiment = NimbusExperimentFactory.create(
            is_rollout=True,
            status=NimbusExperiment.Status.DRAFT,
            status_next=NimbusExperiment.Status.LIVE,
            publish_status=NimbusExperiment.PublishStatus.REVIEW,
        )
        NimbusChangeLogFactory.create(
            experiment=experiment,
            old_status=NimbusExperiment.Status.PREVIEW,
            new_status=NimbusExperiment.Status.DRAFT,
            new_publish_status=NimbusExperiment.PublishStatus.REVIEW,
            changed_on=datetime.datetime(2099, 1, 1),
        )
        self.assertTrue(experiment.is_review_timeline)
        self.assertEqual(experiment.active_rollout_stage, "setup")

    def test_active_rollout_stage_rollout_when_live(self):
        self.assertEqual(self.live_rollout().active_rollout_stage, "rollout")

    def test_active_rollout_stage_rollout_when_disabled(self):
        self.assertEqual(self.disabled_rollout().active_rollout_stage, "rollout")

    def test_active_rollout_stage_none_when_complete(self):
        experiment = NimbusExperimentFactory.create(
            is_rollout=True,
            status=NimbusExperiment.Status.COMPLETE,
            status_next=None,
            publish_status=NimbusExperiment.PublishStatus.IDLE,
        )
        self.assertIsNone(experiment.active_rollout_stage)

    @parameterized.expand(
        [
            [NimbusExperimentFactory.Lifecycles.CREATED, False],
            [NimbusExperimentFactory.Lifecycles.LAUNCH_REVIEW_REQUESTED, False],
            [NimbusExperimentFactory.Lifecycles.PREVIEW, False],
            [NimbusExperimentFactory.Lifecycles.LAUNCH_APPROVE_APPROVE, True],
        ]
    )
    def test_has_launched(self, lifecycle, expected):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle, is_rollout=True
        )
        self.assertEqual(experiment.has_launched, expected)


@mock_nimbus_metrics
class TestNimbusExperimentAnalysisConfiguration(TestCase):
    # The catalog fixtures: guardrails active_hours and days_of_use, a search
    # outcome holding ad_clicks and search_count, an onboarding outcome holding
    # first_run_retention.
    def setUp(self):
        NimbusMetrics.clear_cache()
        self.addCleanup(NimbusMetrics.clear_cache)

    def experiment(self, **kwargs):
        return NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.DESKTOP, **kwargs
        )

    def test_the_guardrails_are_resolved_even_when_nothing_is_chosen(self):
        experiment = self.experiment(outcomes=[], metrics=[])

        self.assertEqual(experiment.resolved_metrics, ["active_hours", "days_of_use"])

    def test_an_outcome_brings_its_own_metrics(self):
        experiment = self.experiment(outcomes=["search"], metrics=[])

        self.assertEqual(
            experiment.resolved_metrics,
            ["active_hours", "ad_clicks", "days_of_use", "search_count"],
        )

    def test_metrics_chosen_one_at_a_time_are_resolved_too(self):
        experiment = self.experiment(outcomes=[], metrics=["uri_count"])

        self.assertEqual(
            experiment.resolved_metrics, ["active_hours", "days_of_use", "uri_count"]
        )

    def test_a_metric_named_twice_is_resolved_once(self):
        # Chosen on its own and brought in by an outcome, and a guardrail chosen again.
        experiment = self.experiment(
            outcomes=["search"], metrics=["search_count", "days_of_use"]
        )

        self.assertEqual(
            experiment.resolved_metrics,
            ["active_hours", "ad_clicks", "days_of_use", "search_count"],
        )

    def test_an_outcome_the_catalog_does_not_know_brings_nothing(self):
        experiment = self.experiment(outcomes=["not-an-outcome"], metrics=[])

        self.assertEqual(experiment.resolved_metrics, ["active_hours", "days_of_use"])

    def test_an_application_with_no_catalog_resolves_what_was_chosen(self):
        experiment = NimbusExperimentFactory.create(
            application=NimbusExperiment.Application.IOS,
            outcomes=[],
            metrics=["uri_count"],
        )

        self.assertEqual(experiment.resolved_metrics, ["uri_count"])

    def test_the_analysis_dates_fall_back_to_the_recorded_ones(self):
        experiment = self.experiment(
            _start_date=datetime.date(2026, 10, 1),
            _end_date=datetime.date(2026, 11, 1),
            analysis_start_date=None,
            analysis_end_date=None,
        )

        self.assertEqual(
            experiment.effective_analysis_start_date, datetime.date(2026, 10, 1)
        )
        self.assertEqual(
            experiment.effective_analysis_end_date, datetime.date(2026, 11, 1)
        )

    def test_an_override_wins_over_the_recorded_date(self):
        experiment = self.experiment(
            _start_date=datetime.date(2026, 10, 1),
            _end_date=datetime.date(2026, 11, 1),
            analysis_start_date=datetime.date(2026, 10, 8),
            analysis_end_date=datetime.date(2026, 10, 29),
        )

        self.assertEqual(
            experiment.effective_analysis_start_date, datetime.date(2026, 10, 8)
        )
        self.assertEqual(
            experiment.effective_analysis_end_date, datetime.date(2026, 10, 29)
        )

    def test_each_date_falls_back_on_its_own(self):
        experiment = self.experiment(
            _start_date=datetime.date(2026, 10, 1),
            _end_date=datetime.date(2026, 11, 1),
            analysis_start_date=datetime.date(2026, 10, 8),
            analysis_end_date=None,
        )

        self.assertEqual(
            experiment.effective_analysis_start_date, datetime.date(2026, 10, 8)
        )
        self.assertEqual(
            experiment.effective_analysis_end_date, datetime.date(2026, 11, 1)
        )

    def test_an_experiment_that_never_started_has_no_analysis_dates(self):
        experiment = self.experiment(
            _start_date=None,
            _end_date=None,
            analysis_start_date=None,
            analysis_end_date=None,
        )

        self.assertIsNone(experiment.effective_analysis_start_date)
        self.assertIsNone(experiment.effective_analysis_end_date)


class TestNimbusExperimentPlanPhases(TestCase):
    @parameterized.expand(
        [
            (
                NimbusExperimentFactory.Lifecycles.CREATED,
                NimbusUIConstants.RolloutPhaseStatus.NOT_STARTED,
                NimbusUIConstants.RolloutPhaseStatus.NOT_STARTED,
            ),
            (
                NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
                NimbusUIConstants.RolloutPhaseStatus.IN_PROGRESS,
                NimbusUIConstants.RolloutPhaseStatus.NOT_STARTED,
            ),
            (
                NimbusExperimentFactory.Lifecycles.LIVE_PAUSED,
                NimbusUIConstants.RolloutPhaseStatus.COMPLETE,
                NimbusUIConstants.RolloutPhaseStatus.IN_PROGRESS,
            ),
            (
                NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE,
                NimbusUIConstants.RolloutPhaseStatus.COMPLETE,
                NimbusUIConstants.RolloutPhaseStatus.COMPLETE,
            ),
        ]
    )
    def test_phase_statuses(self, lifecycle, enrollment_status, observation_status):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle, is_rollout=False
        )

        enrollment, observation = experiment.experiment_plan_phases()

        self.assertEqual(enrollment.card_status, enrollment_status)
        self.assertEqual(observation.card_status, observation_status)
        self.assertEqual(
            enrollment.card_status_display,
            NimbusUIConstants.ROLLOUT_PHASE_STATUS_DISPLAY[enrollment_status],
        )
        self.assertEqual(
            enrollment.is_current,
            enrollment_status == NimbusUIConstants.RolloutPhaseStatus.IN_PROGRESS,
        )

    def test_not_started_phases_use_planned_days(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=False,
            proposed_enrollment=7,
            proposed_duration=28,
        )

        enrollment, observation = experiment.experiment_plan_phases()

        self.assertIsNone(enrollment.effective_start_date)
        self.assertIsNone(enrollment.end_date)
        self.assertEqual(enrollment.duration_days, 7)
        self.assertEqual(enrollment.duration_display, "7 days")
        self.assertEqual(enrollment.days_elapsed, 0)
        self.assertEqual(observation.duration_days, 21)
        self.assertEqual(observation.duration_display, "21 days")

    def test_in_progress_phase_elapsed_days_like_rollout_phases(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            is_rollout=False,
            is_first_run=False,
            proposed_enrollment=7,
            proposed_duration=28,
        )
        start_date = datetime.date.today() - datetime.timedelta(days=9)
        experiment._start_date = start_date
        experiment.save()

        enrollment, observation = experiment.experiment_plan_phases()

        self.assertEqual(enrollment.effective_start_date, start_date)
        self.assertEqual(enrollment.end_date, start_date + datetime.timedelta(days=7))
        self.assertEqual(enrollment.duration_days, 7)
        self.assertEqual(enrollment.days_elapsed, 9)
        self.assertEqual(enrollment.days_elapsed_capped, 7)
        self.assertEqual(
            observation.effective_start_date, start_date + datetime.timedelta(days=7)
        )
        self.assertEqual(observation.end_date, start_date + datetime.timedelta(days=28))

    def test_length_shorter_than_enrollment_has_zero_observation_days(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=False,
            proposed_enrollment=14,
            proposed_duration=7,
        )

        enrollment, observation = experiment.experiment_plan_phases()

        self.assertEqual(enrollment.duration_days, 14)
        self.assertEqual(observation.duration_days, 0)
        self.assertEqual(observation.duration_display, "0 days")
