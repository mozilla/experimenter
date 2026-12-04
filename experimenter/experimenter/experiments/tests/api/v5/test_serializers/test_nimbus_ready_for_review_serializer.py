import datetime
import json
from itertools import chain, product
from typing import Literal, Optional, Union
from unittest.mock import patch

import packaging.version
from django.test import TestCase
from parameterized import parameterized

import experimenter.experiments.constants
from experimenter.base.tests.factories import (
    LocaleFactory,
)
from experimenter.experiments.api.v5.serializers import (
    NimbusReviewSerializer,
    NimbusRolloutReviewSerializer,
)
from experimenter.experiments.constants import (
    ApplicationConfig,
    FirefoxLabs,
    NimbusConstants,
)
from experimenter.experiments.models import NimbusExperiment, NimbusFeatureVersion
from experimenter.experiments.tests.api.v5.test_serializers import (
    mock_targeting_manifests,
)
from experimenter.experiments.tests.api.v5.test_serializers.mixins import (
    MockFmlErrorMixin,
)
from experimenter.experiments.tests.factories import (
    TEST_LOCALIZATIONS,
    NimbusBranchFactory,
    NimbusExperimentFactory,
    NimbusFeatureConfigFactory,
    NimbusFmlErrorDataClass,
    NimbusRolloutPhaseFactory,
    NimbusVersionedSchemaFactory,
)
from experimenter.openidc.tests.factories import UserFactory
from experimenter.targeting.constants import FX_153_3_TRAINHOP
from experimenter.targeting.targeting_context_parser import TargetingContextFields

BASIC_JSON_SCHEMA = """\
{
"$schema": "http://json-schema.org/draft-07/schema#",
"description": "Password autocomplete",
"type": "object",
"properties": {
    "directMigrateSingleProfile": {
    "description": "Should we directly migrate a single profile?",
    "type": "boolean"
    }
},
"additionalProperties": false
}
"""

REF_JSON_SCHEMA = """\
{
  "$id": "resource://test.schema.json",
  "$ref": "resource://test.schema.json#/$defs/Foo",
  "$defs": {
    "Foo": {
      "$id": "file:///foo.schema.json",
      "type": "object",
      "properties": {
        "bar": {
          "$ref": "file:///foo.schema.json#/$defs/Bar"
        }
      },
      "$defs": {
        "Bar": {
          "type": "object",
          "properties": {
            "baz": {
              "type": "string"
            },
            "qux": {
              "type": "integer"
            }
          }
        }
      }
    }
  }
}
"""


TREATMENT_MESSAGE = {
    "id": "treatment-message",
    "template": "spotlight",
    "content": {"id": "treatment-message"},
    "trigger": {"id": "defaultBrowserCheck"},
    "targeting": "true",
}

CONTROL_DUMMY_MESSAGE = {
    "id": "control-message",
    "trigger": {"id": "defaultBrowserCheck"},
    "targeting": "true",
}


class GetReviewSerializerMixin:
    def get_review_serializer(self, experiment):
        return NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

    def get_rollout_review_serializer(self, experiment):
        return NimbusRolloutReviewSerializer(
            experiment,
            data=NimbusRolloutReviewSerializer(
                experiment, context={"user": self.user}
            ).data,
            context={"user": self.user},
        )


class TestNimbusReviewSerializerSingleFeature(
    GetReviewSerializerMixin, MockFmlErrorMixin, TestCase
):
    maxDiff = None
    longMessage = True

    def setUp(self):
        super().setUp()
        self.user = UserFactory()
        self.setup_fml_no_errors()

    def create_rollout(self, **overrides):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            population_percent=0.0,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[
                NimbusFeatureConfigFactory(
                    application=NimbusExperiment.Application.DESKTOP
                )
            ],
            is_rollout=True,
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
            **overrides,
        )
        for branch in experiment.treatment_branches:
            branch.delete()
        experiment.save()
        return experiment

    def test_valid_experiment_with_single_feature(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[
                NimbusFeatureConfigFactory(
                    application=NimbusExperiment.Application.DESKTOP
                )
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid())

    def test_valid_experiment_with_multiple_features(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[
                NimbusFeatureConfigFactory(
                    application=NimbusExperiment.Application.DESKTOP
                ),
                NimbusFeatureConfigFactory(
                    application=NimbusExperiment.Application.DESKTOP
                ),
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_invalid_experiment_default_hypothesis(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[
                NimbusFeatureConfigFactory(
                    application=NimbusExperiment.Application.DESKTOP
                )
            ],
            is_sticky=True,
        )
        experiment.hypothesis = NimbusExperiment.HYPOTHESIS_DEFAULT
        experiment.save()
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {"hypothesis": ["Hypothesis cannot be the default value."]},
        )

    def test_invalid_experiment_requires_reference_branch(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[
                NimbusFeatureConfigFactory(
                    application=NimbusExperiment.Application.DESKTOP
                )
            ],
            is_sticky=True,
        )
        experiment.reference_branch = None
        experiment.save()
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {"reference_branch": ["This field may not be null."]},
        )

    def test_invalid_experiment_reference_branch_requires_description(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[
                NimbusFeatureConfigFactory(
                    application=NimbusExperiment.Application.DESKTOP
                )
            ],
            is_sticky=True,
        )
        experiment.reference_branch.description = ""
        experiment.save()
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "reference_branch": {
                    "description": [NimbusExperiment.ERROR_REQUIRED_FIELD]
                }
            },
        )

    def test_invalid_experiment_requires_min_version_less_than_max_version(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_115,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_116,
            is_sticky=True,
        )
        experiment.save()
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "firefox_min_version": [NimbusExperiment.ERROR_FIREFOX_VERSION_MIN],
                "firefox_max_version": [NimbusExperiment.ERROR_FIREFOX_VERSION_MAX],
            },
        )

    @parameterized.expand(
        [
            NimbusExperiment.Application.DESKTOP,
            NimbusExperiment.Application.FENIX,
            NimbusExperiment.Application.IOS,
        ]
    )
    def test_rollout_min_version_under_115_shows_warning(self, application):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_114,
            application=application,
            channels=(
                [NimbusExperiment.Channel.NIGHTLY]
                if application == NimbusExperiment.Application.DESKTOP
                else []
            ),
            is_rollout=True,
            is_sticky=True,
        )
        for branch in experiment.treatment_branches:
            branch.delete()
        experiment.save()
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid())
        self.assertEqual(
            serializer.warnings,
            {
                "firefox_min_version": [
                    NimbusExperiment.ERROR_ROLLOUT_VERSION.format(
                        application=NimbusExperiment.Application(application).label,
                        version=NimbusExperiment.Version.parse(
                            NimbusConstants.ROLLOUT_LIVE_RESIZE_MIN_SUPPORTED_VERSION[
                                application
                            ]
                        ),
                    )
                ],
            },
        )

    @parameterized.expand(
        [
            NimbusExperiment.Application.DESKTOP,
            NimbusExperiment.Application.FENIX,
            NimbusExperiment.Application.IOS,
        ]
    )
    def test_rollout_min_version_over_115_no_warning(self, application):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            channels=(
                [NimbusExperiment.Channel.NIGHTLY]
                if application == NimbusExperiment.Application.DESKTOP
                else []
            ),
            firefox_min_version=NimbusExperiment.Version.FIREFOX_116,
            is_rollout=True,
            is_sticky=True,
        )
        for branch in experiment.treatment_branches:
            branch.delete()
        experiment.save()
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid())
        self.assertEqual(serializer.warnings, {})

    def test_valid_experiment_min_dot_version_less_than_max_version(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_10501,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_106,
            is_sticky=True,
        )
        experiment.save()
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid())

    @parameterized.expand(
        [
            (
                NimbusExperiment.TargetingConfig.MAC_ONLY,
                True,
                True,
                0,
            ),
            (
                NimbusExperiment.TargetingConfig.MAC_ONLY,
                False,
                True,
                0,
            ),
        ]
    )
    def test_experiments_with_is_sticky_error_desktop(
        self, targeting_config, is_sticky, serializer_result, errors
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            targeting_config_slug=targeting_config,
            channels=[NimbusExperiment.Channel.RELEASE],
            is_sticky=is_sticky,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertEqual(serializer_result, serializer.is_valid())

        self.assertEqual(len(serializer.errors), errors)
        if not serializer_result:
            self.assertIn("is_sticky", serializer.errors)

    @parameterized.expand(
        [
            (
                NimbusExperiment.TargetingConfig.MOBILE_NEW_USERS,
                False,
                False,
                1,
            ),
            (
                NimbusExperiment.TargetingConfig.MOBILE_NEW_USERS,
                True,
                True,
                0,
            ),
        ]
    )
    def test_experiments_with_is_sticky_error_non_desktop(
        self, targeting_config, is_sticky, serializer_result, errors
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            targeting_config_slug=targeting_config,
            channel=NimbusExperiment.Channel.RELEASE,
            is_sticky=is_sticky,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertEqual(serializer_result, serializer.is_valid())

        self.assertEqual(len(serializer.errors), errors)
        if not serializer_result:
            self.assertIn("is_sticky", serializer.errors)

    URLBAR_FIREFOX_SUGGEST_PREF = "browser.urlbar.showSearchSuggestionsFirst"
    URLBAR_FIREFOX_SUGGEST_NAME = "Urlbar (Firefox Suggest)"

    @parameterized.expand(
        [
            (URLBAR_FIREFOX_SUGGEST_PREF, "variable", False, False, 1),
            (URLBAR_FIREFOX_SUGGEST_PREF, "variable", True, True, 0),
            ("unrelated.pref", "variable", False, True, 0),
            (URLBAR_FIREFOX_SUGGEST_PREF, "other_variable", False, True, 0),
        ]
    )
    def test_experiments_with_sticky_pref_conflict(
        self, pref, variable, is_sticky, serializer_result, errors
    ):
        feature_config = NimbusFeatureConfigFactory.create(
            name="test-feature",
            slug="test-feature",
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.build(
                    version=None,
                    schema=None,
                    set_pref_vars={variable: pref},
                ),
            ],
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            targeting_config_slug=(
                NimbusExperiment.TargetingConfig.URLBAR_FIREFOX_SUGGEST
            ),
            channels=[NimbusExperiment.Channel.RELEASE],
            is_sticky=is_sticky,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
            feature_configs=[feature_config],
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertEqual(serializer_result, serializer.is_valid())
        self.assertEqual(len(serializer.errors), errors)
        if not serializer_result:
            self.assertIn("is_sticky", serializer.errors)
            error_message = str(serializer.errors["is_sticky"])
            self.assertIn(feature_config.slug, error_message)
            self.assertIn(pref, error_message)
            self.assertIn(variable, error_message)
            self.assertIn(self.URLBAR_FIREFOX_SUGGEST_NAME, error_message)

    SMART_WINDOW_ENABLED_PREF = "browser.smartwindow.enabled"
    SMART_WINDOW_ONBOARDING_PREF = "browser.smartwindow.firstrun.hasCompleted"

    def test_experiments_with_multiple_sticky_pref_conflicts(self):
        first_feature = NimbusFeatureConfigFactory.create(
            name="first-feature",
            slug="first-feature",
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.build(
                    version=None,
                    schema=None,
                    set_pref_vars={"smartWindowEnabled": self.SMART_WINDOW_ENABLED_PREF},
                ),
            ],
        )
        second_feature = NimbusFeatureConfigFactory.create(
            name="second-feature",
            slug="second-feature",
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.build(
                    version=None,
                    schema=None,
                    set_pref_vars={
                        "onboardingComplete": self.SMART_WINDOW_ONBOARDING_PREF
                    },
                ),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            targeting_config_slug=(
                NimbusExperiment.TargetingConfig.SMART_WINDOW_ONBOARDING_COMPLETE
            ),
            channels=[NimbusExperiment.Channel.RELEASE],
            is_sticky=False,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
            feature_configs=[first_feature, second_feature],
        )

        for branch in experiment.branches.all():
            branch.feature_values.all().delete()
            branch.feature_values.create(
                feature_config=first_feature,
                value=json.dumps({"smartWindowEnabled": True}),
            )
            branch.feature_values.create(
                feature_config=second_feature,
                value=json.dumps({"onboardingComplete": True}),
            )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("is_sticky", serializer.errors)
        error_message = str(serializer.errors["is_sticky"])
        self.assertIn("first-feature", error_message)
        self.assertIn(self.SMART_WINDOW_ENABLED_PREF, error_message)
        self.assertIn("smartWindowEnabled", error_message)
        self.assertIn("second-feature", error_message)
        self.assertIn(self.SMART_WINDOW_ONBOARDING_PREF, error_message)
        self.assertIn("onboardingComplete", error_message)
        self.assertLess(
            error_message.index("first-feature"),
            error_message.index("second-feature"),
        )

    @parameterized.expand(
        [
            (URLBAR_FIREFOX_SUGGEST_PREF, False, False, 1),
            ("unrelated.pref", False, True, 0),
            (URLBAR_FIREFOX_SUGGEST_PREF, True, True, 0),
        ]
    )
    def test_experiments_with_sticky_prefflips_conflict(
        self, pref, is_sticky, serializer_result, errors
    ):
        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            targeting_config_slug=(
                NimbusExperiment.TargetingConfig.URLBAR_FIREFOX_SUGGEST
            ),
            firefox_min_version=NimbusExperiment.Version.FIREFOX_129,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            is_sticky=is_sticky,
            feature_configs=[prefflips_feature],
        )

        for branch in experiment.branches.all():
            feature_value = branch.feature_values.get(feature_config=prefflips_feature)
            feature_value.value = json.dumps(
                {"prefs": {pref: {"branch": "user", "value": True}}}
            )
            feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertEqual(serializer_result, serializer.is_valid())
        self.assertEqual(len(serializer.errors), errors)
        if not serializer_result:
            self.assertIn("is_sticky", serializer.errors)
            error_message = str(serializer.errors["is_sticky"])
            self.assertIn(NimbusExperiment.DESKTOP_PREFFLIPS_SLUG, error_message)
            self.assertIn(pref, error_message)

    def test_valid_experiment_allows_min_version_equal_to_max_version(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
            firefox_max_version=NimbusExperiment.MIN_REQUIRED_VERSION,
            is_sticky=True,
        )
        experiment.save()
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid())

    def test_invalid_experiment_requires_non_zero_population_percent(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            population_percent=0.0,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[
                NimbusFeatureConfigFactory(
                    application=NimbusExperiment.Application.DESKTOP
                )
            ],
            is_sticky=True,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            str(serializer.errors["population_percent"][0]),
            "Ensure this value is greater than or equal to 0.0001.",
        )

    def test_valid_experiment_minimum_population_percent(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            population_percent=0.0001,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[
                NimbusFeatureConfigFactory(
                    application=NimbusExperiment.Application.DESKTOP
                )
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_rollout_serializer_allows_relaxed_fields(self):
        experiment = self.create_rollout(total_enrolled_clients=0)
        experiment.reference_branch.description = ""
        experiment.reference_branch.save()
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=10)
        serializer = self.get_rollout_review_serializer(experiment)
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_base_serializer_rejects_relaxed_rollout_fields(self):
        experiment = self.create_rollout(total_enrolled_clients=0)
        experiment.reference_branch.description = ""
        experiment.reference_branch.save()
        serializer = self.get_review_serializer(experiment)
        self.assertFalse(serializer.is_valid())
        self.assertIn("population_percent", serializer.errors)
        self.assertIn("total_enrolled_clients", serializer.errors)
        self.assertIn("reference_branch", serializer.errors)

    def test_rollout_serializer_requires_phases(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            is_rollout=True,
            public_description="",
        )
        serializer = self.get_rollout_review_serializer(experiment)
        self.assertFalse(serializer.is_valid())
        self.assertGreater(len(serializer.errors), 1)
        self.assertEqual(
            serializer.errors["rollout_phases"],
            [NimbusConstants.ERROR_ROLLOUT_NO_PHASES],
        )

    def test_rollout_serializer_requires_nonzero_first_phase(self):
        experiment = self.create_rollout()
        NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=0, start_date=None, end_date=None
        )
        NimbusRolloutPhaseFactory.create(
            experiment=experiment, population_percent=50, start_date=None, end_date=None
        )
        serializer = self.get_rollout_review_serializer(experiment)
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors["rollout_phases"],
            {0: [NimbusConstants.ERROR_ROLLOUT_FIRST_PHASE_ZERO]},
        )

    def test_rollout_serializer_rejects_phase_end_before_start(self):
        experiment = self.create_rollout()
        NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=10,
            start_date=datetime.date(2026, 2, 1),
            end_date=datetime.date(2026, 1, 1),
        )
        serializer = self.get_rollout_review_serializer(experiment)
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors["rollout_phases"],
            {0: [NimbusConstants.ERROR_ROLLOUT_PHASE_DATE_ORDER]},
        )

    def test_rollout_serializer_uses_actual_start_date_for_phase_sequence(self):
        experiment = self.create_rollout()
        NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=10,
            start_date=datetime.date(2026, 9, 29),
            end_date=datetime.date(2026, 10, 8),
        )
        NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=20,
            start_date=datetime.date(2026, 10, 7),
            actual_start_date=datetime.date(2026, 10, 8),
            end_date=datetime.date(2026, 11, 10),
        )
        serializer = self.get_rollout_review_serializer(experiment)
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_rollout_serializer_rejects_phases_out_of_sequence(self):
        experiment = self.create_rollout()
        NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=10,
            start_date=datetime.date(2026, 2, 1),
            end_date=datetime.date(2026, 3, 1),
        )
        NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=20,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 1, 15),
        )
        serializer = self.get_rollout_review_serializer(experiment)
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors["rollout_phases"],
            {1: [NimbusConstants.ERROR_ROLLOUT_PHASE_SEQUENCE]},
        )

    def test_rollout_serializer_reports_every_failing_phase(self):
        experiment = self.create_rollout()
        NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=10,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 1, 10),
        )
        NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=150,
            start_date=datetime.date(2026, 1, 20),
            end_date=datetime.date(2026, 1, 15),
        )
        NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=60,
            start_date=datetime.date(2026, 1, 12),
            end_date=datetime.date(2026, 1, 30),
        )
        serializer = self.get_rollout_review_serializer(experiment)
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors["rollout_phases"],
            {
                1: [
                    NimbusConstants.ERROR_ROLLOUT_PHASE_POPULATION_RANGE,
                    NimbusConstants.ERROR_ROLLOUT_PHASE_DATE_ORDER,
                ],
                2: [NimbusConstants.ERROR_ROLLOUT_PHASE_SEQUENCE],
            },
        )

    def test_rollout_serializer_accepts_contiguous_phases(self):
        experiment = self.create_rollout()
        NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=10,
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 2, 1),
        )
        NimbusRolloutPhaseFactory.create(
            experiment=experiment,
            population_percent=20,
            start_date=datetime.date(2026, 2, 1),
            end_date=datetime.date(2026, 3, 1),
        )
        serializer = self.get_rollout_review_serializer(experiment)
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_rollout_serializer_rejects_phase_population_out_of_range(self):
        experiment = self.create_rollout()
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=150)
        serializer = self.get_rollout_review_serializer(experiment)
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors["rollout_phases"],
            {0: [NimbusConstants.ERROR_ROLLOUT_PHASE_POPULATION_RANGE]},
        )

    def test_invalid_experiment_treatment_branch_requires_description(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[
                NimbusFeatureConfigFactory(
                    application=NimbusExperiment.Application.DESKTOP
                )
            ],
            is_sticky=True,
        )
        treatment_branch = NimbusBranchFactory.create(
            experiment=experiment, description=""
        )
        experiment.branches.add(treatment_branch)
        experiment.save()
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors["treatment_branches"][1],
            {"description": [NimbusExperiment.ERROR_REQUIRED_FIELD]},
        )

    def test_invalid_experiment_missing_feature_config(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[],
            is_sticky=True,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors["feature_configs"],
            [NimbusExperiment.ERROR_REQUIRED_FEATURE_CONFIG],
        )

    def test_invalid_experiment_risk_questions(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            risk_partner_related=None,
            risk_revenue=None,
            risk_brand=None,
            risk_message=None,
            risk_ai=None,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[
                NimbusFeatureConfigFactory(
                    application=NimbusExperiment.Application.DESKTOP
                )
            ],
            is_sticky=True,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            str(serializer.errors["risk_partner_related"][0]),
            NimbusExperiment.ERROR_REQUIRED_QUESTION,
        )
        self.assertEqual(
            str(serializer.errors["risk_revenue"][0]),
            NimbusExperiment.ERROR_REQUIRED_QUESTION,
        )
        self.assertEqual(
            str(serializer.errors["risk_brand"][0]),
            NimbusExperiment.ERROR_REQUIRED_QUESTION,
        )
        self.assertEqual(
            str(serializer.errors["risk_message"][0]),
            NimbusExperiment.ERROR_REQUIRED_QUESTION,
        )
        self.assertEqual(
            str(serializer.errors["risk_ai"][0]),
            NimbusExperiment.ERROR_REQUIRED_QUESTION,
        )

    @parameterized.expand(
        [
            (True, NimbusExperiment.Application.DESKTOP),
            (False, NimbusExperiment.Application.FENIX),
            (False, NimbusExperiment.Application.IOS),
        ]
    )
    def test_channel_required_for_mobile(self, expected_valid, application):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            feature_configs=[NimbusFeatureConfigFactory(application=application)],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertEqual(serializer.is_valid(), expected_valid, serializer.errors)
        if not expected_valid:
            self.assertIn("channel", serializer.errors)

    def test_channels_supported_for_desktop(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[
                NimbusExperiment.Channel.NIGHTLY,
                NimbusExperiment.Channel.RELEASE,
            ],
            feature_configs=[
                NimbusFeatureConfigFactory(
                    application=NimbusExperiment.Application.DESKTOP
                )
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_desktop_experiments_require_channels(self):
        """Test that desktop experiments must select at least one channel."""
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[],
            feature_configs=[
                NimbusFeatureConfigFactory(
                    application=NimbusExperiment.Application.DESKTOP
                )
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors["channels"], ["Please select at least one channel."]
        )

    def test_serializer_feature_config_validation_application_mismatches_error(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.FENIX,
            channel=NimbusExperiment.Channel.RELEASE,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.IOS,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=BASIC_JSON_SCHEMA,
                        ),
                    ],
                )
            ],
            is_sticky=True,
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors["feature_configs"],
            [
                (
                    "Feature Config application ios does not "
                    "match experiment application fenix."
                )
            ],
        )

    def test_serializer_feature_config_validation_missing_feature_config(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.FENIX,
            feature_configs=[],
            is_sticky=True,
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors["feature_configs"],
            ["You must select a feature configuration from the drop down."],
        )

    def test_serializer_feature_config_validation_bad_json_value(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=BASIC_JSON_SCHEMA,
                        ),
                    ],
                )
            ],
            is_sticky=True,
        )

        reference_feature_value = experiment.reference_branch.feature_values.get()
        reference_feature_value.value = """\
            {"directMigrateSingleProfile: true
        """.strip()
        reference_feature_value.save()

        treatment_branch_value = experiment.treatment_branches[0].feature_values.get()
        treatment_branch_value.value = """\
            {"directMigrateSingleProfile": true}
        """.strip()
        treatment_branch_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn(
            "Unterminated string",
            serializer.errors["reference_branch"]["feature_values"][0]["value"][0],
        )
        self.assertEqual(len(serializer.errors), 1)

    def test_serializer_feature_config_validation_reference_value_schema_error(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=BASIC_JSON_SCHEMA,
                        ),
                    ],
                )
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        reference_feature_value = experiment.reference_branch.feature_values.get()
        reference_feature_value.value = """\
            {"DDirectMigrateSingleProfile": true}
        """.strip()
        reference_feature_value.save()

        treatment_feature_value = experiment.treatment_branches[0].feature_values.get()
        treatment_feature_value.value = """\
            {"directMigrateSingleProfile": true}
        """.strip()
        treatment_feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertTrue(
            serializer.errors["reference_branch"]["feature_values"][0]["value"][
                0
            ].startswith("Additional properties are not allowed"),
            serializer.errors,
        )
        self.assertEqual(len(serializer.errors), 1)

    def test_serializer_feature_config_validation_reference_value_schema_warn(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            warn_feature_schema=True,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=BASIC_JSON_SCHEMA,
                        )
                    ],
                )
            ],
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        reference_feature_value = experiment.reference_branch.feature_values.get()
        reference_feature_value.value = """\
            {"DDirectMigrateSingleProfile": true, "directMigrateSingleProfile": true}
        """.strip()
        reference_feature_value.save()

        treatment_feature_value = experiment.treatment_branches[0].feature_values.get()
        treatment_feature_value.value = """\
            {"DDirectMigrateSingleProfile": true, "directMigrateSingleProfile": true}
        """.strip()
        treatment_feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertTrue(
            serializer.warnings["reference_branch"]["feature_values"][0]["value"][
                0
            ].startswith("Additional properties are not allowed"),
            serializer.warnings,
        )
        self.assertEqual(len(serializer.warnings), 2, serializer.warnings)

    def test_serializer_feature_config_validation_treatment_value_schema_error(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=BASIC_JSON_SCHEMA,
                        )
                    ],
                )
            ],
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
            is_sticky=True,
        )
        reference_feature_value = experiment.reference_branch.feature_values.get()
        reference_feature_value.value = """\
            {"directMigrateSingleProfile": true}
        """.strip()
        reference_feature_value.save()

        treatment_feature_value = experiment.treatment_branches[0].feature_values.get()
        treatment_feature_value.value = """\
            {"DDirectMigrateSingleProfile": true}
        """.strip()
        treatment_feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertTrue(
            serializer.errors["treatment_branches"][0]["feature_values"][0]["value"][
                0
            ].startswith("Additional properties are not allowed"),
            serializer.errors,
        )
        self.assertEqual(len(serializer.errors), 1)

    def test_serializer_feature_config_validation_treatment_value_schema_warn(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            warn_feature_schema=True,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=BASIC_JSON_SCHEMA,
                        ),
                    ],
                )
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )
        reference_feature_value = experiment.reference_branch.feature_values.get()
        reference_feature_value.value = """\
            {"directMigrateSingleProfile": true, "DDirectMigrateSingleProfile": true}
        """.strip()
        reference_feature_value.save()

        treatment_feature_value = experiment.treatment_branches[0].feature_values.get()
        treatment_feature_value.value = """\
            {"directMigrateSingleProfile": true, "DDirectMigrateSingleProfile": true}
        """.strip()
        treatment_feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(len(serializer.warnings), 2, serializer.warnings)
        self.assertTrue(
            serializer.warnings["treatment_branches"][0]["feature_values"][0]["value"][
                0
            ].startswith("Additional properties are not allowed"),
            serializer.warnings,
        )

    def test_serializer_feature_config_validation_treatment_value_warn_returns_object(
        self,
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            warn_feature_schema=True,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=BASIC_JSON_SCHEMA,
                        ),
                    ],
                )
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )
        reference_feature_value = experiment.reference_branch.feature_values.get()
        reference_feature_value.value = """\
            {"directMigrateSingleProfile": true, "DDirectMigrateSingleProfile": true}
        """.strip()
        reference_feature_value.save()

        treatment_feature_value = experiment.treatment_branches[0].feature_values.get()
        treatment_feature_value.value = """\
            {"directMigrateSingleProfile": true, "DDirectMigrateSingleProfile": true}
        """.strip()
        treatment_feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid())
        self.assertEqual(len(serializer.warnings), 2, serializer.warnings)
        self.assertTrue(
            serializer.warnings["treatment_branches"][0]["feature_values"][0]["value"][
                0
            ].startswith("Additional properties are not allowed"),
            serializer.warnings,
        )

    def test_serializer_feature_config_validation_supports_ref_json_schema(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            warn_feature_schema=False,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=REF_JSON_SCHEMA,
                        )
                    ],
                )
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )
        reference_feature_value = experiment.reference_branch.feature_values.get()
        reference_feature_value.value = """\
            {
            "bar": {
                "baz": "baz",
                "qux": 123
            }
            }
        """.strip()
        reference_feature_value.save()

        experiment.branches.exclude(id=experiment.reference_branch.id).delete()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid())

    def test_serializer_feature_config_validation_treatment_value_no_schema(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=None,
                        )
                    ],
                )
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid())

    def test_serializer_fml_validation(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.FENIX,
            channel=NimbusExperiment.Channel.RELEASE,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.FENIX,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=None,
                        )
                    ],
                )
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )
        reference_feature_value = experiment.reference_branch.feature_values.get()
        reference_feature_value.value = json.dumps({"bar": {"baz": "baz", "qux": 123}})

        reference_feature_value.save()

        experiment.branches.exclude(id=experiment.reference_branch.id).delete()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid())

    def test_serializer_no_fml_validation_on_desktop(self):
        fml_errors = [
            NimbusFmlErrorDataClass(
                line=0,
                col=0,
                message="Incorrect value",
                highlight="enabled",
            ),
            NimbusFmlErrorDataClass(
                line=0,
                col=0,
                message="Type not allowed",
                highlight="record",
            ),
        ]
        self.setup_get_fml_errors(fml_errors)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=None,
                        )
                    ],
                )
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )
        reference_feature_value = experiment.reference_branch.feature_values.get()
        reference_feature_value.value = json.dumps({"bar": {"baz": "baz", "qux": 123}})
        reference_feature_value.save()

        experiment.branches.exclude(id=experiment.reference_branch.id).delete()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid())
        self.mock_fml_errors.assert_not_called()

    def test_serializer_fml_validation_on_cirrus(self):
        fml_errors = [
            NimbusFmlErrorDataClass(
                line=0,
                col=0,
                message="Incorrect value",
                highlight="enabled",
            ),
            NimbusFmlErrorDataClass(
                line=0,
                col=0,
                message="Type not allowed",
                highlight="record",
            ),
        ]
        self.setup_get_fml_errors(fml_errors)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DEMO_APP,
            channel=NimbusExperiment.Channel.RELEASE,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.DEMO_APP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=None,
                        )
                    ],
                )
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )
        reference_feature_value = experiment.reference_branch.feature_values.get()
        reference_feature_value.value = json.dumps({"bar": {"baz": "baz", "qux": 123}})
        reference_feature_value.save()

        for branch in experiment.treatment_branches:
            branch.delete()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            set(serializer.errors["reference_branch"]["feature_values"][0]["value"]),
            {
                "In versions None-None: Incorrect value",
                "In versions None-None: Type not allowed",
            },
        )
        self.mock_fml_errors.assert_called()

    def test_serializer_fml_does_not_validate_desktop(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            warn_feature_schema=False,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=REF_JSON_SCHEMA,
                        )
                    ],
                )
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )
        reference_feature_value = experiment.reference_branch.feature_values.get()
        reference_feature_value.value = json.dumps(
            {"bang": {"bong": "boom", "bing": "blang"}}
        )
        reference_feature_value.save()

        experiment.branches.exclude(id=experiment.reference_branch.id).delete()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid())
        self.mock_fml_errors.assert_not_called()
        self.assertEqual(len(serializer.errors), 0)

    def test_valid_branches_for_rollout(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_108,
            is_sticky=True,
            is_rollout=True,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
        )
        experiment.save()
        for branch in experiment.treatment_branches:
            branch.delete()
        data = {
            "application": NimbusExperiment.Application.DESKTOP,
            "is_sticky": "true",
            "is_rollout": "true",
            "targeting_config_slug": NimbusExperiment.TargetingConfig.MAC_ONLY,
            "firefox_min_version": NimbusExperiment.Version.FIREFOX_108,
            "changelog_message": "test changelog message",
            "channels": [NimbusExperiment.Channel.NIGHTLY],
        }
        serializer = NimbusReviewSerializer(
            experiment, data=data, partial=True, context={"user": self.user}
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_valid_branches_for_rollout_with_channels(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_108,
            is_sticky=True,
            is_rollout=True,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
        )
        experiment.save()
        for branch in experiment.treatment_branches:
            branch.delete()
        data = {
            "application": NimbusExperiment.Application.DESKTOP,
            "is_sticky": "true",
            "is_rollout": "true",
            "targeting_config_slug": NimbusExperiment.TargetingConfig.MAC_ONLY,
            "firefox_min_version": NimbusExperiment.Version.FIREFOX_108,
            "changelog_message": "test changelog message",
            "channel": "",
            "channels": [
                NimbusExperiment.Channel.NIGHTLY,
                NimbusExperiment.Channel.RELEASE,
            ],
        }
        serializer = NimbusReviewSerializer(
            experiment, data=data, partial=True, context={"user": self.user}
        )

        self.assertTrue(serializer.is_valid())

    def test_no_treatment_branches_for_rollout(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            feature_configs=[
                NimbusFeatureConfigFactory(
                    application=NimbusExperiment.Application.DESKTOP
                )
            ],
            is_sticky=True,
            targeting_config_slug=NimbusExperiment.TargetingConfig.MAC_ONLY,
        )

        experiment.is_rollout = True
        experiment.save()

        for branch in experiment.treatment_branches:
            branch.delete()

        data = {
            "application": NimbusExperiment.Application.DESKTOP,
            "is_sticky": "false",
            "is_rollout": "true",
            "targeting_config_slug": NimbusExperiment.TargetingConfig.MAC_ONLY,
            "treatment_branches": [
                {"name": "treatment A", "description": "desc1", "ratio": 1},
                {"name": "treatment B", "description": "desc2", "ratio": 1},
            ],
            "changelog_message": "test changelog message",
            "channel": "",
        }
        serializer = NimbusReviewSerializer(
            experiment, data=data, partial=True, context={"user": self.user}
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors["treatment_branches"][0]["name"],
            [NimbusExperiment.ERROR_SINGLE_BRANCH_FOR_ROLLOUT],
        )

    @parameterized.expand(
        [
            (
                NimbusExperiment.Application.DESKTOP,
                NimbusExperiment.Version.FIREFOX_105,
                NimbusExperiment.Channel.NO_CHANNEL,
                [NimbusExperiment.Channel.RELEASE],
                NimbusExperiment.TargetingConfig.NEW_PROFILE_CREATED,
            ),
            (
                NimbusExperiment.Application.FENIX,
                NimbusExperiment.Version.FIREFOX_105,
                NimbusExperiment.Channel.RELEASE,
                [],
                NimbusExperiment.TargetingConfig.MOBILE_NEW_USERS,
            ),
            (
                NimbusExperiment.Application.IOS,
                NimbusExperiment.Version.FIREFOX_105,
                NimbusExperiment.Channel.RELEASE,
                [],
                NimbusExperiment.TargetingConfig.MOBILE_NEW_USERS,
            ),
        ]
    )
    def test_rollout_valid_version_support(
        self, application, firefox_version, channel, channels, targeting_config
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            channel=channel,
            channels=channels,
            firefox_min_version=firefox_version,
            feature_configs=[NimbusFeatureConfigFactory(application=application)],
            is_sticky=True,
            is_rollout=True,
            targeting_config_slug=targeting_config,
        )

        experiment.save()
        for branch in experiment.treatment_branches:
            branch.delete()

        data = {
            "application": application,
            "is_sticky": "true",
            "is_rollout": "true",
            "targeting_config_slug": targeting_config,
            "changelog_message": "test changelog message",
            "channel": NimbusExperiment.Channel.RELEASE,
            "channels": [NimbusExperiment.Channel.RELEASE],
            "firefox_min_version": firefox_version,
        }
        serializer = NimbusReviewSerializer(
            experiment, data=data, partial=True, context={"user": self.user}
        )

        self.assertTrue(serializer.is_valid())

    def test_invalid_experiment_with_branch_missing_feature_value(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=None,
                        )
                    ],
                )
            ],
        )
        for feature_value in experiment.reference_branch.feature_values.all():
            feature_value.value = ""
            feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "reference_branch": {
                    "feature_values": {0: {"value": ["This field may not be blank."]}}
                }
            },
        )

    @parameterized.expand(
        [
            (True, [NimbusExperiment.Channel.RELEASE], False),
            (False, [NimbusExperiment.Channel.RELEASE], False),
            (
                True,
                [NimbusExperiment.Channel.RELEASE, NimbusExperiment.Channel.BETA],
                False,
            ),
            (
                False,
                [NimbusExperiment.Channel.RELEASE, NimbusExperiment.Channel.BETA],
                True,
            ),
        ]
    )
    def test_desktop_multichannel_warning(self, is_rollout, channels, expected):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=channels,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            is_rollout=is_rollout,
        )

        if is_rollout:
            for branch in experiment.treatment_branches:
                branch.delete()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        if expected:
            self.assertEqual(
                serializer.warnings["channels"],
                [NimbusConstants.EXPERIMENT_MULTICHANNEL_WARNING],
            )
        else:
            self.assertNotIn("channels", serializer.warnings)

    def test_fxms_message_coenrollment_warning(self):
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
                    slug="fxms-message-2",
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(version=None, schema=None),
                    ],
                ),
                NimbusFeatureConfigFactory.create(
                    slug="fxms-message-1",
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(version=None, schema=None),
                    ],
                ),
            ],
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(
            serializer.warnings["fxms_message_coenrollment"],
            [
                (
                    "fxms-message-1, fxms-message-2 are deprecated. Please use "
                    "fxms-message instead, which allows multiple simultaneous "
                    "enrollments."
                )
            ],
        )

    def test_fxms_message_coenrollment_no_warning_below_min_versioned_version(self):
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
            firefox_min_version=NimbusExperiment.Version.FIREFOX_105,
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

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn("fxms_message_coenrollment", serializer.warnings)

    def test_fxms_message_coenrollment_no_warning_without_replacement_feature(self):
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

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn("fxms_message_coenrollment", serializer.warnings)

    def test_fxms_message_coenrollment_no_warning_without_placeholder_feature(self):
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
                    slug="some-other-feature",
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(version=None, schema=None),
                    ],
                ),
            ],
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn("fxms_message_coenrollment", serializer.warnings)

    def test_fxms_message_coenrollment_no_warning_when_range_has_unsupported_version(
        self,
    ):
        NimbusFeatureConfigFactory.create(
            slug="fxms-message",
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.build(
                    version=NimbusFeatureVersion.objects.create(
                        major=152, minor=0, patch=0
                    ),
                    schema=None,
                    allow_coenrollment=True,
                ),
            ],
        )
        NimbusFeatureConfigFactory.create(
            slug="older-versioned-feature",
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.build(
                    version=NimbusFeatureVersion.objects.create(
                        major=150, minor=0, patch=0
                    ),
                    schema=None,
                ),
            ],
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_150,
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

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn("fxms_message_coenrollment", serializer.warnings)

    def _messaging_control_warnings(self, feature_values, is_rollout=False):
        feature_configs = [
            NimbusFeatureConfigFactory.create(
                slug=slug,
                application=NimbusExperiment.Application.DESKTOP,
                schemas=[
                    NimbusVersionedSchemaFactory.build(
                        version=None, schema=None, has_remote_schema=True
                    ),
                ],
            )
            for slug in feature_values
        ]
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            is_rollout=is_rollout,
            feature_configs=feature_configs,
        )

        if is_rollout:
            for branch in experiment.treatment_branches:
                branch.delete()

        for feature_config in feature_configs:
            control_value, treatment_value = feature_values[feature_config.slug]
            experiment.reference_branch.feature_values.filter(
                feature_config=feature_config
            ).update(value=json.dumps(control_value))
            for branch in experiment.treatment_branches:
                branch.feature_values.filter(feature_config=feature_config).update(
                    value=json.dumps(treatment_value)
                )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        return serializer.warnings

    @parameterized.expand(
        [
            ("fxms-message-1", {}, TREATMENT_MESSAGE),
            ("spotlight", {}, TREATMENT_MESSAGE),
            (
                "fxms-message",
                {"template": "multi", "messages": []},
                {"template": "multi", "messages": [TREATMENT_MESSAGE]},
            ),
            (
                "featureCallout",
                {"template": "multi"},
                {"template": "multi", "messages": [TREATMENT_MESSAGE]},
            ),
        ]
    )
    def test_messaging_control_no_message_warning(
        self, feature_slug, control_value, treatment_value
    ):
        warnings = self._messaging_control_warnings(
            {feature_slug: (control_value, treatment_value)}
        )

        self.assertEqual(
            warnings["messaging_control_no_message"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_CONTROL_NO_MESSAGE.format(
                    feature_slugs=feature_slug
                )
            ],
        )

    def test_messaging_control_no_message_warning_lists_each_feature(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": ({}, TREATMENT_MESSAGE),
                "cfr": ({}, TREATMENT_MESSAGE),
                "infobar": (CONTROL_DUMMY_MESSAGE, TREATMENT_MESSAGE),
            }
        )

        self.assertEqual(
            warnings["messaging_control_no_message"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_CONTROL_NO_MESSAGE.format(
                    feature_slugs="cfr, spotlight"
                )
            ],
        )

    @parameterized.expand(
        [
            ("fxms-message-1", CONTROL_DUMMY_MESSAGE, TREATMENT_MESSAGE),
            (
                "fxms-message",
                {"template": "multi", "messages": [CONTROL_DUMMY_MESSAGE]},
                {"template": "multi", "messages": [TREATMENT_MESSAGE]},
            ),
            ("some-other-feature", {}, TREATMENT_MESSAGE),
            ("spotlight", {}, {}),
            ("spotlight", {}, {"template": "multi", "messages": []}),
        ]
    )
    def test_messaging_control_no_message_no_warning(
        self, feature_slug, control_value, treatment_value
    ):
        warnings = self._messaging_control_warnings(
            {feature_slug: (control_value, treatment_value)}
        )

        self.assertNotIn("messaging_control_no_message", warnings)

    def test_messaging_control_no_message_no_warning_for_rollout(self):
        warnings = self._messaging_control_warnings(
            {"spotlight": ({}, TREATMENT_MESSAGE)}, is_rollout=True
        )

        self.assertNotIn("messaging_control_no_message", warnings)

    @parameterized.expand(
        [
            (
                "targeting",
                {**CONTROL_DUMMY_MESSAGE, "targeting": "false"},
            ),
            (
                "trigger",
                {**CONTROL_DUMMY_MESSAGE, "trigger": {"id": "openURL"}},
            ),
        ]
    )
    def test_messaging_control_mismatch_warning(self, _field, control_value):
        warnings = self._messaging_control_warnings(
            {"spotlight": (control_value, TREATMENT_MESSAGE)}
        )

        self.assertEqual(
            warnings["messaging_control_mismatch"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_CONTROL_MISMATCH.format(
                    feature_slug="spotlight",
                    noun="message",
                    message_ids="treatment-message",
                )
            ],
        )

    def test_messaging_control_mismatch_warning_groups_by_feature(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    CONTROL_DUMMY_MESSAGE,
                    {
                        "template": "multi",
                        "messages": [
                            {**TREATMENT_MESSAGE, "id": "treatment-b", "targeting": "b"},
                            {**TREATMENT_MESSAGE, "id": "treatment-a", "targeting": "a"},
                            TREATMENT_MESSAGE,
                        ],
                    },
                ),
                "cfr": (
                    {**CONTROL_DUMMY_MESSAGE, "targeting": "false"},
                    TREATMENT_MESSAGE,
                ),
                "infobar": (CONTROL_DUMMY_MESSAGE, TREATMENT_MESSAGE),
            }
        )

        self.assertEqual(
            warnings["messaging_control_mismatch"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_CONTROL_MISMATCH.format(
                    feature_slug="cfr",
                    noun="message",
                    message_ids="treatment-message",
                ),
                NimbusConstants.WARNING_DESKTOP_MESSAGING_CONTROL_MISMATCH.format(
                    feature_slug="spotlight",
                    noun="messages",
                    message_ids="treatment-a, treatment-b",
                ),
            ],
        )

    @parameterized.expand(
        [
            ("spotlight", CONTROL_DUMMY_MESSAGE, TREATMENT_MESSAGE),
            (
                "fxms-message",
                {
                    "template": "multi",
                    "messages": [
                        {**CONTROL_DUMMY_MESSAGE, "id": "control-a", "targeting": "a"},
                        {**CONTROL_DUMMY_MESSAGE, "id": "control-b", "targeting": "b"},
                    ],
                },
                {
                    "template": "multi",
                    "messages": [
                        {**TREATMENT_MESSAGE, "id": "treatment-b", "targeting": "b"},
                        {**TREATMENT_MESSAGE, "id": "treatment-a", "targeting": "a"},
                    ],
                },
            ),
            (
                "cfr",
                {"id": "control-message", "targeting": "true"},
                {
                    "id": "treatment-message",
                    "template": "cfr_doorhanger",
                    "targeting": "true",
                },
            ),
            (
                "some-other-feature",
                {**CONTROL_DUMMY_MESSAGE, "targeting": "false"},
                TREATMENT_MESSAGE,
            ),
        ]
    )
    def test_messaging_control_mismatch_no_warning(
        self, feature_slug, control_value, treatment_value
    ):
        warnings = self._messaging_control_warnings(
            {feature_slug: (control_value, treatment_value)}
        )

        self.assertNotIn("messaging_control_mismatch", warnings)

    def test_messaging_control_mismatch_no_warning_without_control_message(self):
        warnings = self._messaging_control_warnings(
            {"spotlight": ({}, TREATMENT_MESSAGE)}
        )

        self.assertNotIn("messaging_control_mismatch", warnings)
        self.assertIn("messaging_control_no_message", warnings)

    def test_messaging_control_mismatch_no_warning_for_rollout(self):
        warnings = self._messaging_control_warnings(
            {"spotlight": ({**CONTROL_DUMMY_MESSAGE, "targeting": "false"}, {})},
            is_rollout=True,
        )

        self.assertNotIn("messaging_control_mismatch", warnings)

    def test_messaging_active_notifications_warning(self):
        warnings = self._messaging_control_warnings(
            {"spotlight": ({}, TREATMENT_MESSAGE)}
        )

        self.assertEqual(
            warnings["messaging_active_notifications"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_ACTIVE_NOTIFICATIONS.format(
                    feature_slug="spotlight",
                    noun="message",
                    message_ids="treatment-message",
                )
            ],
        )

    def test_messaging_active_notifications_warning_missing_targeting(self):
        treatment_value = {
            key: value for key, value in TREATMENT_MESSAGE.items() if key != "targeting"
        }
        warnings = self._messaging_control_warnings({"spotlight": ({}, treatment_value)})

        self.assertEqual(
            warnings["messaging_active_notifications"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_ACTIVE_NOTIFICATIONS.format(
                    feature_slug="spotlight",
                    noun="message",
                    message_ids="treatment-message",
                )
            ],
        )

    def test_messaging_active_notifications_no_warning_with_active_notifications(self):
        treatment_value = {**TREATMENT_MESSAGE, "targeting": "!activeNotifications"}
        warnings = self._messaging_control_warnings({"spotlight": ({}, treatment_value)})

        self.assertNotIn("messaging_active_notifications", warnings)

    @parameterized.expand(
        [
            ("toast_notification",),
            ("menu_message",),
        ]
    )
    def test_messaging_active_notifications_no_warning_for_skipped_template(
        self, template
    ):
        treatment_value = {**TREATMENT_MESSAGE, "template": template}
        warnings = self._messaging_control_warnings({"spotlight": ({}, treatment_value)})

        self.assertNotIn("messaging_active_notifications", warnings)

    def test_messaging_active_notifications_no_warning_without_template(self):
        warnings = self._messaging_control_warnings(
            {"spotlight": ({}, CONTROL_DUMMY_MESSAGE)}
        )

        self.assertNotIn("messaging_active_notifications", warnings)

    def test_messaging_active_notifications_no_warning_for_non_messaging_feature(self):
        warnings = self._messaging_control_warnings(
            {"some-other-feature": ({}, TREATMENT_MESSAGE)}
        )

        self.assertNotIn("messaging_active_notifications", warnings)

    def test_messaging_active_notifications_warning_for_rollout(self):
        warnings = self._messaging_control_warnings(
            {"spotlight": (TREATMENT_MESSAGE, {})},
            is_rollout=True,
        )

        self.assertEqual(
            warnings["messaging_active_notifications"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_ACTIVE_NOTIFICATIONS.format(
                    feature_slug="spotlight",
                    noun="message",
                    message_ids="treatment-message",
                )
            ],
        )

    def test_messaging_active_notifications_warning_multi_lists_offenders_only(self):
        warnings = self._messaging_control_warnings(
            {
                "fxms-message": (
                    {},
                    {
                        "template": "multi",
                        "messages": [
                            {**TREATMENT_MESSAGE, "id": "treatment-a"},
                            {
                                **TREATMENT_MESSAGE,
                                "id": "treatment-b",
                                "targeting": "!activeNotifications",
                            },
                            {**TREATMENT_MESSAGE, "id": "treatment-c"},
                        ],
                    },
                )
            }
        )

        self.assertEqual(
            warnings["messaging_active_notifications"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_ACTIVE_NOTIFICATIONS.format(
                    feature_slug="fxms-message",
                    noun="messages",
                    message_ids="treatment-a, treatment-c",
                )
            ],
        )

    def test_messaging_active_notifications_warning_lists_each_feature(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": ({}, TREATMENT_MESSAGE),
                "cfr": (
                    {},
                    {**TREATMENT_MESSAGE, "id": "cfr-message", "template": "cfr"},
                ),
                "infobar": (
                    {},
                    {**TREATMENT_MESSAGE, "targeting": "!activeNotifications"},
                ),
            }
        )

        self.assertEqual(
            warnings["messaging_active_notifications"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_ACTIVE_NOTIFICATIONS.format(
                    feature_slug="cfr",
                    noun="message",
                    message_ids="cfr-message",
                ),
                NimbusConstants.WARNING_DESKTOP_MESSAGING_ACTIVE_NOTIFICATIONS.format(
                    feature_slug="spotlight",
                    noun="message",
                    message_ids="treatment-message",
                ),
            ],
        )

    def test_messaging_frequency_group_warning_no_groups(self):
        warnings = self._messaging_control_warnings(
            {"spotlight": ({}, TREATMENT_MESSAGE)}
        )

        self.assertEqual(
            warnings["messaging_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_FREQUENCY_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="treatment-message",
                )
            ],
        )

    def test_messaging_frequency_group_warning_empty_groups(self):
        treatment_value = {**TREATMENT_MESSAGE, "groups": []}
        warnings = self._messaging_control_warnings({"spotlight": ({}, treatment_value)})

        self.assertEqual(
            warnings["messaging_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_FREQUENCY_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="treatment-message",
                )
            ],
        )

    def test_messaging_frequency_group_no_warning_with_group(self):
        treatment_value = {**TREATMENT_MESSAGE, "groups": ["cfr"]}
        warnings = self._messaging_control_warnings({"spotlight": ({}, treatment_value)})

        self.assertNotIn("messaging_frequency_group", warnings)

    @parameterized.expand(
        [
            ("userPrefs.cfrFeatures",),
            ("userPrefs.cfrAddons",),
            ("messaging-system.askForFeedback",),
        ]
    )
    def test_messaging_frequency_group_no_warning_with_preference_check(
        self, preference_check
    ):
        treatment_value = {**TREATMENT_MESSAGE, "targeting": preference_check}
        warnings = self._messaging_control_warnings({"spotlight": ({}, treatment_value)})

        self.assertNotIn("messaging_frequency_group", warnings)

    def test_messaging_frequency_group_no_warning_without_template(self):
        warnings = self._messaging_control_warnings(
            {"spotlight": ({}, CONTROL_DUMMY_MESSAGE)}
        )

        self.assertNotIn("messaging_frequency_group", warnings)

    def test_messaging_frequency_group_no_warning_for_non_messaging_feature(self):
        warnings = self._messaging_control_warnings(
            {"some-other-feature": ({}, TREATMENT_MESSAGE)}
        )

        self.assertNotIn("messaging_frequency_group", warnings)

    def test_messaging_frequency_group_warning_for_rollout(self):
        warnings = self._messaging_control_warnings(
            {"spotlight": (TREATMENT_MESSAGE, {})},
            is_rollout=True,
        )

        self.assertEqual(
            warnings["messaging_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_FREQUENCY_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="treatment-message",
                )
            ],
        )

    def test_messaging_frequency_group_warning_multi_lists_offenders_only(self):
        warnings = self._messaging_control_warnings(
            {
                "fxms-message": (
                    {},
                    {
                        "template": "multi",
                        "messages": [
                            {**TREATMENT_MESSAGE, "id": "treatment-a"},
                            {
                                **TREATMENT_MESSAGE,
                                "id": "treatment-b",
                                "groups": ["cfr"],
                            },
                            {**TREATMENT_MESSAGE, "id": "treatment-c"},
                        ],
                    },
                )
            }
        )

        self.assertEqual(
            warnings["messaging_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_FREQUENCY_GROUP_PLURAL.format(
                    feature_slug="fxms-message",
                    message_ids="treatment-a, treatment-c",
                )
            ],
        )

    def test_messaging_frequency_group_warning_lists_each_feature(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": ({}, TREATMENT_MESSAGE),
                "cfr": (
                    {},
                    {**TREATMENT_MESSAGE, "id": "cfr-message", "template": "cfr"},
                ),
                "infobar": (
                    {},
                    {**TREATMENT_MESSAGE, "groups": ["cfr"]},
                ),
            }
        )

        self.assertEqual(
            warnings["messaging_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_FREQUENCY_GROUP_SINGULAR.format(
                    feature_slug="cfr",
                    message_ids="cfr-message",
                ),
                NimbusConstants.WARNING_DESKTOP_MESSAGING_FREQUENCY_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="treatment-message",
                ),
            ],
        )

    def test_messaging_frequency_group_warning_wording_singular(self):
        treatment_value = {**TREATMENT_MESSAGE, "id": "welcome-1"}
        warnings = self._messaging_control_warnings({"spotlight": ({}, treatment_value)})

        self.assertEqual(
            warnings["messaging_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_FREQUENCY_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="welcome-1",
                )
            ],
        )

    def test_messaging_frequency_group_warning_wording_plural(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "template": "multi",
                        "messages": [
                            {**TREATMENT_MESSAGE, "id": "a"},
                            {**TREATMENT_MESSAGE, "id": "b"},
                        ],
                    },
                )
            }
        )

        self.assertEqual(
            warnings["messaging_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_FREQUENCY_GROUP_PLURAL.format(
                    feature_slug="spotlight",
                    message_ids="a, b",
                )
            ],
        )

    @parameterized.expand(
        [
            ("feature_callout", "cfr"),
            ("spotlight", "eco"),
            ("newtab_message", "hnt-message"),
            ("smart_window_newtab_promo", "smart-window-message"),
        ]
    )
    def test_messaging_required_group_warning_for_template(self, template, group):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "id": "treatment-message",
                        "template": template,
                        "content": {"id": "treatment-message"},
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "true",
                        "groups": ["wrong-group"],
                    },
                )
            }
        )

        self.assertEqual(
            warnings["messaging_required_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_REQUIRED_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="treatment-message",
                    group=group,
                )
            ],
        )

    def test_messaging_required_group_warning_for_ai_window_targeting(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "id": "treatment-message",
                        "template": "cfr_doorhanger",
                        "content": {"id": "treatment-message"},
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "isAIWindow",
                        "groups": ["wrong-group"],
                    },
                )
            }
        )

        self.assertEqual(
            warnings["messaging_required_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_REQUIRED_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="treatment-message",
                    group="smart-window-message",
                )
            ],
        )

    def test_messaging_required_group_warning_for_background_task_trigger(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "id": "treatment-message",
                        "template": "cfr_doorhanger",
                        "content": {"id": "treatment-message"},
                        "trigger": {"id": "backgroundTask"},
                        "targeting": "true",
                        "groups": ["wrong-group"],
                    },
                )
            }
        )

        self.assertEqual(
            warnings["messaging_required_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_REQUIRED_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="treatment-message",
                    group="background-task-message",
                )
            ],
        )

    @parameterized.expand(
        [
            ("SET_DEFAULT_BROWSER", "set-to-default"),
            ("SET_DEFAULT_BROWSER_OPEN_WITH", "set-to-default"),
            ("PIN_FIREFOX_TO_TASKBAR", "pin-to-taskbar"),
            ("PIN_FIREFOX_TO_START_MENU", "pin-to-taskbar"),
            ("CREATE_TASKBAR_TAB", "taskbar-tabs-messages"),
            ("PIN_TASKBAR_TAB", "taskbar-tabs-messages"),
        ]
    )
    def test_messaging_required_group_warning_for_button_action(self, action_type, group):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "id": "treatment-message",
                        "template": "cfr_doorhanger",
                        "content": {
                            "id": "treatment-message",
                            "buttons": {
                                "primary": {"action": {"type": action_type}},
                            },
                        },
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "true",
                        "groups": ["wrong-group"],
                    },
                )
            }
        )

        self.assertEqual(
            warnings["messaging_required_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_REQUIRED_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="treatment-message",
                    group=group,
                )
            ],
        )

    def test_messaging_required_group_warning_for_nested_screen_button_action(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "id": "treatment-message",
                        "template": "cfr_doorhanger",
                        "content": {
                            "id": "treatment-message",
                            "screens": [
                                {
                                    "id": "SCREEN_ONE",
                                    "content": {
                                        "primary_button": {
                                            "action": {
                                                "type": "PIN_FIREFOX_TO_START_MENU"
                                            },
                                        },
                                    },
                                },
                            ],
                        },
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "true",
                        "groups": ["wrong-group"],
                    },
                )
            }
        )

        self.assertEqual(
            warnings["messaging_required_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_REQUIRED_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="treatment-message",
                    group="pin-to-taskbar",
                )
            ],
        )

    def test_messaging_required_group_warning_for_multi_action_nested_action(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "id": "treatment-message",
                        "template": "cfr_doorhanger",
                        "content": {
                            "id": "treatment-message",
                            "primary_button": {
                                "action": {
                                    "type": "MULTI_ACTION",
                                    "data": {
                                        "actions": [
                                            {"type": "CREATE_TASKBAR_TAB"},
                                        ],
                                    },
                                },
                            },
                        },
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "true",
                        "groups": ["wrong-group"],
                    },
                )
            }
        )

        self.assertEqual(
            warnings["messaging_required_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_REQUIRED_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="treatment-message",
                    group="taskbar-tabs-messages",
                )
            ],
        )

    def test_messaging_required_group_warning_for_pin_and_default_missing_both(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "id": "treatment-message",
                        "template": "cfr_doorhanger",
                        "content": {
                            "id": "treatment-message",
                            "primary_button": {
                                "action": {"type": "PIN_AND_DEFAULT"},
                            },
                        },
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "true",
                        "groups": ["wrong-group"],
                    },
                )
            }
        )

        self.assertEqual(
            warnings["messaging_required_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_REQUIRED_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="treatment-message",
                    group="pin-to-taskbar",
                ),
                NimbusConstants.WARNING_DESKTOP_MESSAGING_REQUIRED_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="treatment-message",
                    group="set-to-default",
                ),
            ],
        )

    def test_messaging_required_group_no_warning_with_required_group_present(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "id": "treatment-message",
                        "template": "feature_callout",
                        "content": {"id": "treatment-message"},
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "true",
                        "groups": ["cfr"],
                    },
                )
            }
        )

        self.assertNotIn("messaging_required_frequency_group", warnings)

    def test_messaging_required_group_no_warning_without_groups(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "id": "treatment-message",
                        "template": "feature_callout",
                        "content": {"id": "treatment-message"},
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "true",
                    },
                )
            }
        )

        self.assertNotIn("messaging_required_frequency_group", warnings)

    def test_messaging_required_group_no_warning_without_template(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "id": "control-message",
                        "trigger": {"id": "backgroundTask"},
                        "targeting": "true",
                        "groups": ["wrong-group"],
                    },
                )
            }
        )

        self.assertNotIn("messaging_required_frequency_group", warnings)

    def test_messaging_required_group_no_warning_for_non_messaging_feature(self):
        warnings = self._messaging_control_warnings(
            {
                "some-other-feature": (
                    {},
                    {
                        "id": "treatment-message",
                        "template": "feature_callout",
                        "content": {"id": "treatment-message"},
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "true",
                        "groups": ["wrong-group"],
                    },
                )
            }
        )

        self.assertNotIn("messaging_required_frequency_group", warnings)

    def test_messaging_required_group_warning_for_rollout(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {
                        "id": "treatment-message",
                        "template": "feature_callout",
                        "content": {"id": "treatment-message"},
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "true",
                        "groups": ["wrong-group"],
                    },
                    {},
                )
            },
            is_rollout=True,
        )

        self.assertEqual(
            warnings["messaging_required_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_REQUIRED_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="treatment-message",
                    group="cfr",
                )
            ],
        )

    def test_messaging_required_group_warning_multi_lists_offenders_only(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "template": "multi",
                        "messages": [
                            {
                                "id": "treatment-a",
                                "template": "feature_callout",
                                "content": {"id": "treatment-a"},
                                "trigger": {"id": "defaultBrowserCheck"},
                                "targeting": "true",
                                "groups": ["wrong-group"],
                            },
                            {
                                "id": "treatment-b",
                                "template": "feature_callout",
                                "content": {"id": "treatment-b"},
                                "trigger": {"id": "defaultBrowserCheck"},
                                "targeting": "true",
                                "groups": ["cfr"],
                            },
                            {
                                "id": "treatment-c",
                                "template": "feature_callout",
                                "content": {"id": "treatment-c"},
                                "trigger": {"id": "defaultBrowserCheck"},
                                "targeting": "true",
                                "groups": ["wrong-group"],
                            },
                        ],
                    },
                )
            }
        )

        self.assertEqual(
            warnings["messaging_required_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_REQUIRED_GROUP_PLURAL.format(
                    feature_slug="spotlight",
                    message_ids="treatment-a, treatment-c",
                    group="cfr",
                )
            ],
        )

    def test_messaging_required_group_warning_wording_singular(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "id": "welcome-1",
                        "template": "feature_callout",
                        "content": {"id": "welcome-1"},
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "true",
                        "groups": ["wrong-group"],
                    },
                )
            }
        )

        self.assertEqual(
            warnings["messaging_required_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_REQUIRED_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="welcome-1",
                    group="cfr",
                )
            ],
        )

    def test_messaging_required_group_warning_wording_plural(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "template": "multi",
                        "messages": [
                            {
                                "id": "a",
                                "template": "feature_callout",
                                "content": {"id": "a"},
                                "trigger": {"id": "defaultBrowserCheck"},
                                "targeting": "true",
                                "groups": ["wrong-group"],
                            },
                            {
                                "id": "b",
                                "template": "feature_callout",
                                "content": {"id": "b"},
                                "trigger": {"id": "defaultBrowserCheck"},
                                "targeting": "true",
                                "groups": ["wrong-group"],
                            },
                        ],
                    },
                )
            }
        )

        self.assertEqual(
            warnings["messaging_required_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_REQUIRED_GROUP_PLURAL.format(
                    feature_slug="spotlight",
                    message_ids="a, b",
                    group="cfr",
                )
            ],
        )

    def test_messaging_required_group_warning_without_trigger(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "id": "treatment-message",
                        "template": "feature_callout",
                        "content": {"id": "treatment-message"},
                        "targeting": "true",
                        "groups": ["wrong-group"],
                    },
                )
            }
        )

        self.assertEqual(
            warnings["messaging_required_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_REQUIRED_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="treatment-message",
                    group="cfr",
                )
            ],
        )

    def test_messaging_required_group_warning_without_content(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "id": "treatment-message",
                        "template": "feature_callout",
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "true",
                        "groups": ["wrong-group"],
                    },
                )
            }
        )

        self.assertEqual(
            warnings["messaging_required_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_REQUIRED_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="treatment-message",
                    group="cfr",
                )
            ],
        )

    def test_messaging_required_group_warning_for_infobar_buttons_list_action(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "id": "treatment-message",
                        "template": "infobar",
                        "content": {
                            "id": "treatment-message",
                            "buttons": [
                                {"action": {"type": "SET_DEFAULT_BROWSER"}},
                            ],
                        },
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "true",
                        "groups": ["wrong-group"],
                    },
                )
            }
        )

        self.assertEqual(
            warnings["messaging_required_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_REQUIRED_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="treatment-message",
                    group="set-to-default",
                )
            ],
        )

    def test_messaging_required_group_warning_for_cfr_secondary_action(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "id": "treatment-message",
                        "template": "cfr_doorhanger",
                        "content": {
                            "id": "treatment-message",
                            "buttons": {
                                "secondary": [
                                    {"action": {"type": "PIN_FIREFOX_TO_TASKBAR"}},
                                ],
                            },
                        },
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "true",
                        "groups": ["wrong-group"],
                    },
                )
            }
        )

        self.assertEqual(
            warnings["messaging_required_frequency_group"],
            [
                NimbusConstants.WARNING_DESKTOP_MESSAGING_REQUIRED_GROUP_SINGULAR.format(
                    feature_slug="spotlight",
                    message_ids="treatment-message",
                    group="pin-to-taskbar",
                )
            ],
        )

    def test_desktop_messages_non_dict_value_has_no_messages(self):
        self.assertEqual(NimbusReviewSerializer._desktop_messages("[]"), [])

    def test_messaging_required_group_no_warning_for_invalid_message_shape(self):
        warnings = self._messaging_control_warnings(
            {
                "spotlight": (
                    {},
                    {
                        "id": "treatment-message",
                        "template": "feature_callout",
                        "trigger": {"id": "defaultBrowserCheck"},
                        "targeting": "true",
                        "groups": "not-a-list",
                    },
                )
            }
        )

        self.assertNotIn("messaging_required_frequency_group", warnings)
        self.assertNotIn("messaging_frequency_group", warnings)

    def test_substitute_localizations(self):
        value = {
            "foo": {
                "$l10n": {
                    "id": "foo-string",
                    "text": "foo text",
                    "comment": "foo comment",
                }
            },
            "bar": [
                {
                    "$l10n": {
                        "id": "bar-string",
                        "text": "bar text",
                        "comment": "bar comment",
                    },
                },
                "baz",
            ],
            "qux": {
                "quux": {
                    "$l10n": {
                        "id": "quux-string",
                        "text": "quux text",
                        "comment": "quux comment",
                    }
                },
                "corge": "corge",
            },
            "grault": "grault",
            "garply": None,
        }

        substitutions = {
            "foo-string": "localized foo",
            "bar-string": "localized bar",
            "quux-string": "localized quux",
        }

        result = NimbusReviewSerializer._substitute_localizations(
            value, substitutions, "en-US"
        )

        self.assertDictEqual(
            result,
            {
                "foo": "localized foo",
                "bar": ["localized bar", "baz"],
                "qux": {
                    "quux": "localized quux",
                    "corge": "corge",
                },
                "grault": "grault",
                "garply": None,
            },
        )

    def test_localized_valid(self):
        locale_en_us = LocaleFactory.create(code="en-US")
        locale_en_ca = LocaleFactory.create(code="en-CA")
        locale_fr = LocaleFactory.create(code="fr")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            locales=[locale_en_us, locale_en_ca, locale_fr],
            is_localized=True,
            localizations=TEST_LOCALIZATIONS,
            is_sticky=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_113,
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get()
        feature_value.value = json.dumps(
            {
                "foo": {
                    "$l10n": {
                        "id": "foo-string",
                        "text": "foo text",
                        "comment": "foo comment",
                    }
                },
                "bar": {
                    "$l10n": {
                        "id": "bar-string",
                        "text": "bar text",
                        "comment": "bar comment",
                    }
                },
            }
        )
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_localized_with_invalid_json(self):
        locale_en_us = LocaleFactory.create(code="en-US")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            locales=[locale_en_us],
            is_localized=True,
            localizations="""{"en-US": {"error": "missing quote}}""",
            is_sticky=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_113,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
            partial=True,
        )
        self.assertFalse(serializer.is_valid())

        self.assertEqual(list(serializer.errors.keys()), ["localizations"])
        self.assertEqual(len(serializer.errors["localizations"]), 1)
        self.assertTrue(
            serializer.errors["localizations"][0].startswith("Invalid JSON: ")
        )

    def test_localized_with_null_localizations(self):
        locale_en_us = LocaleFactory.create(code="en-US")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            locales=[locale_en_us],
            is_localized=True,
            localizations=None,
            is_sticky=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_113,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
            partial=True,
        )
        self.assertFalse(serializer.is_valid())

        self.assertEqual(list(serializer.errors.keys()), ["localizations"])
        self.assertEqual(len(serializer.errors["localizations"]), 1)
        self.assertTrue(
            serializer.errors["localizations"][0].startswith("Invalid JSON: ")
        )

    def test_localized_with_invalid_localization_locales(self):
        locale_en_us = LocaleFactory.create(code="en-US")
        locale_en_ca = LocaleFactory.create(code="en-CA")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            locales=[locale_en_us, locale_en_ca],
            is_sticky=True,
            is_localized=True,
            localizations="""{"en-US": {}}""",
            firefox_min_version=NimbusExperiment.Version.FIREFOX_113,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            partial=True,
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {"localizations": ["Experiment locale en-CA not present in localizations."]},
        )

    def test_localized_with_invalid_targeting_locales(self):
        locale_en_us = LocaleFactory.create(code="en-US")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            locales=[locale_en_us],
            is_sticky=True,
            is_localized=True,
            localizations="""{"en-US": {}, "en-CA": {}}""",
            firefox_min_version=NimbusExperiment.Version.FIREFOX_113,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            partial=True,
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "localizations": [
                    "Localization locale en-CA does not exist in experiment locales.",
                ]
            },
        )

    def test_localized_with_invalid_localization_payload(self):
        locale_en_us = LocaleFactory.create(code="en-US")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            locales=[locale_en_us],
            is_sticky=True,
            is_localized=True,
            localizations="""{"en-US": []}""",
            firefox_min_version=NimbusExperiment.Version.FIREFOX_113,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            partial=True,
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(list(serializer.errors.keys()), ["localizations"])
        self.assertEqual(len(serializer.errors["localizations"]), 1)
        self.assertTrue(
            serializer.errors["localizations"][0].startswith(
                "Localization schema validation error: "
            )
        )

    def test_localized_experiment_with_empty_locales(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            locales=[],
            is_sticky=True,
            is_localized=True,
            localizations="""{"en-US": {}}""",
            firefox_min_version=NimbusExperiment.Version.FIREFOX_113,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            partial=True,
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {"locales": ["Locales must not be empty for a localized experiment."]},
        )

    def test_localized_with_invalid_min_version(self):
        locale_en_us = LocaleFactory.create(code="en-US")
        locale_en_ca = LocaleFactory.create(code="en-CA")
        locale_fr = LocaleFactory.create(code="fr")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            locales=[locale_en_us, locale_en_ca, locale_fr],
            is_localized=True,
            is_sticky=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_112,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
            partial=True,
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "firefox_min_version": [
                    NimbusConstants.ERROR_DESKTOP_LOCALIZATION_VERSION,
                ]
            },
        )

    @parameterized.expand(
        [
            (NimbusExperiment.Application.DESKTOP, True),
            (NimbusExperiment.Application.FENIX, False),
            (NimbusExperiment.Application.IOS, False),
        ]
    )
    def test_localized_with_application(self, application, valid):
        locale_en_us = LocaleFactory.create(code="en-US")
        locale_en_ca = LocaleFactory.create(code="en-CA")
        locale_fr = LocaleFactory.create(code="fr")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            locales=[locale_en_us, locale_en_ca, locale_fr],
            is_localized=True,
            localizations=TEST_LOCALIZATIONS,
            is_sticky=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_113,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
            partial=True,
        )
        self.assertEqual(serializer.is_valid(), valid, serializer.errors)
        if not valid:
            self.assertEqual(
                serializer.errors,
                {
                    "application": [
                        "Localized experiments are only supported for Firefox Desktop."
                    ]
                },
            )

    def test_localized_with_missing_substitutions(self):
        locale_en_us = LocaleFactory.create(code="en-US")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            locales=[locale_en_us],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_113,
            is_sticky=True,
            is_localized=True,
            localizations=json.dumps({"en-US": {}}),
        )
        feature_value = experiment.reference_branch.feature_values.get()
        feature_value.value = json.dumps(
            {
                "foo": {
                    "$l10n": {
                        "id": "foo-string",
                        "text": "foo text",
                        "comment": "foo comment",
                    }
                },
                "bar": {
                    "$l10n": {
                        "id": "bar-string",
                        "text": "bar text",
                        "comment": "bar comment",
                    }
                },
            }
        )
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
            partial=True,
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "localizations": [
                    (
                        "Locale en-US is missing substitutions for IDs: bar-string, "
                        "foo-string"
                    )
                ]
            },
        )

    def test_localized_with_invalid_substitutions(self):
        locale_en_us = LocaleFactory.create(code="en-US")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            locales=[locale_en_us],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_113,
            is_sticky=True,
            is_localized=True,
            localizations=json.dumps(
                {
                    "en-US": {
                        "foo-string": "foo text",
                    }
                }
            ),
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            schema=BASIC_JSON_SCHEMA,
                            version=None,
                        ),
                    ],
                ),
            ],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get()
        feature_value.value = json.dumps(
            {
                "directMigrateSingleProfile": {
                    "$l10n": {
                        "id": "foo-string",
                        "text": "foo text",
                        "comment": "foo comment",
                    }
                }
            }
        )
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
            partial=True,
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "reference_branch": {
                    "feature_values": [
                        {
                            "value": [
                                (
                                    "Schema validation errors occured during locale "
                                    "substitution for locale en-US"
                                ),
                                "'foo text' is not of type 'boolean'",
                            ]
                        }
                    ]
                }
            },
        )

    @parameterized.expand(
        [
            (
                {},
                "$l10n object is missing 'id'",
            ),
            (
                {"id": "foo"},
                "$l10n id 'foo' must be at least 9 characters long",
            ),
            (
                {"id": "&&&&&&&&&"},
                (
                    "$l10n id '&&&&&&&&&' contains invalid characters; only alphanumeric "
                    "characters and dashes are permitted"
                ),
            ),
            (
                {"id": "foo-string"},
                "$l10n object with id 'foo-string' is missing 'text'",
            ),
            (
                {"id": "foo-string", "text": "foo text"},
                "$l10n object with id 'foo-string' is missing 'comment'",
            ),
        ]
    )
    def test_localized_value_missing_keys(self, l10n_obj, error_msg):
        locale_en_us = LocaleFactory.create(code="en-US")
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            locales=[locale_en_us],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_113,
            is_sticky=True,
            is_localized=True,
            localizations=json.dumps(
                {
                    "en-US": {
                        "foo": "foo text",
                    }
                }
            ),
        )
        feature_value = experiment.reference_branch.feature_values.get()
        feature_value.value = json.dumps(
            {
                "foo": {
                    "$l10n": l10n_obj,
                },
            }
        )
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
            partial=True,
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {"reference_branch": {"feature_values": [{"value": [error_msg]}]}},
            serializer.errors,
        )

    def test_not_localized_with_localizations(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            is_sticky=True,
            is_localized=False,
            localizations="",
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
            partial=True,
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_return_warning_for_proposed_release_date_when_not_first_run(self):
        release_date = datetime.date.today()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            channel=NimbusExperiment.Channel.RELEASE,
            is_sticky=True,
            is_first_run=False,
            proposed_release_date=release_date,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid())
        self.assertEqual(
            serializer.warnings,
            {
                "proposed_release_date": [NimbusExperiment.ERROR_FIRST_RUN_RELEASE_DATE],
            },
        )

    def test_return_valid_for_proposed_release_date_when_first_run(self):
        release_date = datetime.date.today()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            channel=NimbusExperiment.Channel.RELEASE,
            is_sticky=True,
            is_first_run=True,
            proposed_release_date=release_date,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid())
        self.assertEqual(serializer.warnings, {})

    @parameterized.expand([("excluded_experiments",), ("required_experiments",)])
    def test_targeting_exclude_require_self(self, field):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            firefox_min_version=NimbusExperiment.EXCLUDED_REQUIRED_MIN_VERSION,
        )

        getattr(experiment, field).set([experiment])

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                field: [NimbusExperiment.ERROR_EXCLUDED_REQUIRED_INCLUDES_SELF],
            },
        )

    @parameterized.expand(
        product(
            ("excluded_experiments", "required_experiments"),
            list(NimbusExperiment.Application),
            list(NimbusExperiment.Application),
        )
    )
    def test_targeting_exclude_require_application(self, field, app1, app2):
        other = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=app1,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=app2,
            firefox_min_version=NimbusExperiment.EXCLUDED_REQUIRED_MIN_VERSION,
            **{field: [other]},
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertEqual(
            serializer.is_valid(),
            app1 == app2,
            serializer.errors,
        )
        if app1 != app2:
            expected_error = (
                NimbusExperiment.ERROR_EXCLUDED_REQUIRED_DIFFERENT_APPLICATION
            )
            self.assertEqual(
                serializer.errors,
                {field: [expected_error.format(slug=other.slug)]},
            )

    @parameterized.expand(
        product(
            list(NimbusExperiment.Application),
            ("excluded_experiments", "required_experiments"),
        )
    )
    def test_targeting_exclude_require_min_version(self, application, field):
        other = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_115,
            **{field: [other]},
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        if NimbusExperiment.Application.is_web(application):
            self.assertTrue(serializer.is_valid())
        else:
            self.assertFalse(serializer.is_valid())

            self.assertEqual(
                serializer.errors,
                {
                    "firefox_min_version": [
                        NimbusExperiment.ERROR_EXCLUDED_REQUIRED_MIN_VERSION
                    ],
                },
            )

    def test_targeting_exclude_require_mutally_exclusive(self):
        other = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            firefox_min_version=NimbusExperiment.EXCLUDED_REQUIRED_MIN_VERSION,
            excluded_experiments=[other],
            required_experiments=[other],
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "excluded_experiments": [
                    NimbusExperiment.ERROR_EXCLUDED_REQUIRED_MUTUALLY_EXCLUSIVE,
                ],
                "required_experiments": [
                    NimbusExperiment.ERROR_EXCLUDED_REQUIRED_MUTUALLY_EXCLUSIVE,
                ],
            },
        )

    @parameterized.expand((False, True))
    def test_setpref_rollout_warning(self, prevent_pref_conflicts):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_105,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            is_rollout=True,
            prevent_pref_conflicts=prevent_pref_conflicts,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.DESKTOP,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=None,
                            set_pref_vars={
                                "baz": "foo.bar.baz",
                            },
                        ),
                    ],
                ),
            ],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        if prevent_pref_conflicts:
            self.assertNotIn("pref_rollout_reenroll", serializer.warnings)
        else:
            self.assertEqual(
                serializer.warnings["pref_rollout_reenroll"],
                [NimbusExperiment.WARNING_ROLLOUT_PREF_REENROLL],
            )

    SET_PREF_WARNING_MSG = NimbusConstants.WARNING_LARGE_PREF.format(
        variable="foo",
        reason=NimbusConstants.SET_PREF_REASON,
    )
    SET_PREF_ERROR_MSG = NimbusConstants.ERROR_LARGE_PREF.format(
        variable="foo",
        reason=NimbusConstants.SET_PREF_REASON,
    )

    IS_EARLY_STARTUP_WARNING_MSG = NimbusConstants.WARNING_LARGE_PREF.format(
        variable="foo",
        reason=NimbusConstants.IS_EARLY_STARTUP_REASON.format(feature="feature"),
    )
    IS_EARLY_STARTUP_ERROR_MSG = NimbusConstants.ERROR_LARGE_PREF.format(
        variable="foo",
        reason=NimbusConstants.IS_EARLY_STARTUP_REASON.format(feature="feature"),
    )

    @parameterized.expand(
        [
            # No prefs set
            *(
                (None, schema_version, pref_type, pref_len, False, True, None, None)
                for schema_version in (None, 120)
                for pref_type in (str, list, dict)
                for pref_len in (0, 4097, 1024 * 1024 + 1)
            ),
            # Prefs <= 4kB do not cause any warnings or errors.
            *(
                (mode, schema_version, pref_type, 4096, False, True, None, None)
                for mode in ("setPref", "isEarlyStartup", "both")
                for schema_version in (None, 120)
                for pref_type in (str, list, dict)
            ),
            # Prefs > 4kB <= 1 mB cause errors when errors are not supressed.
            *(
                (mode, schema_version, pref_type, pref_len, False, False, None, msg)
                for mode, msg in (
                    ("setPref", SET_PREF_WARNING_MSG),
                    ("isEarlyStartup", IS_EARLY_STARTUP_WARNING_MSG),
                    ("both", IS_EARLY_STARTUP_WARNING_MSG),
                )
                for schema_version in (None, 120)
                for pref_type in (str, list, dict)
                for pref_len in (4097, 1024 * 1024)
            ),
            # Prefs > 4kB <= 1mB cause warnings when errors are suppressed.
            *(
                (mode, schema_version, pref_type, pref_len, True, True, msg, None)
                for mode, msg in (
                    ("setPref", SET_PREF_WARNING_MSG),
                    ("isEarlyStartup", IS_EARLY_STARTUP_WARNING_MSG),
                    ("both", IS_EARLY_STARTUP_WARNING_MSG),
                )
                for schema_version in (None, 120)
                for pref_type in (str, list, dict)
                for pref_len in (4097, 1024 * 1024)
            ),
            # Prefs > 1mB cause errors when errors are not supressed and cannot
            # be suppressed.
            *(
                (
                    mode,
                    schema_version,
                    pref_type,
                    1024 * 1024 + 1,
                    supress_errors,
                    False,
                    None,
                    msg,
                )
                for mode, msg in (
                    ("setPref", SET_PREF_ERROR_MSG),
                    ("isEarlyStartup", IS_EARLY_STARTUP_ERROR_MSG),
                    ("both", IS_EARLY_STARTUP_ERROR_MSG),
                )
                for schema_version in (None, 120)
                for pref_type in (str, list, dict)
                for supress_errors in (True, False)
            ),
        ]
    )
    def test_desktop_large_prefs(
        self,
        mode: Optional[
            Union[Literal["setPref"], Literal["isEarlyStartup"], Literal["both"]]
        ],
        schema_version: Optional[int],
        pref_type: type,
        value_len: int,
        suppress_errors: bool,
        expected_valid: bool,
        expected_warning: Optional[str],
        expected_error: Optional[str],
    ):
        self.assertIn(mode, (None, "setPref", "isEarlyStartup", "both"))

        set_pref_vars = {"bar": "pref.bar", "baz": "pref.baz"}
        if mode in ("setPref", "both"):
            set_pref_vars["foo"] = "pref.foo"

        is_early_startup = mode in ("isEarlyStartup", "both")
        schemas = [
            # An unversioned schema always exists.
            NimbusVersionedSchemaFactory.build(
                version=None,
                schema=None,
                is_early_startup=is_early_startup,
                set_pref_vars=set_pref_vars,
            ),
        ]

        if schema_version is not None:
            schemas.append(
                NimbusVersionedSchemaFactory.build(
                    version=NimbusFeatureVersion.objects.create(
                        major=schema_version,
                        minor=0,
                        patch=0,
                    ),
                    schema=None,
                    is_early_startup=is_early_startup,
                    set_pref_vars=set_pref_vars,
                ),
            )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            warn_feature_schema=suppress_errors,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.DESKTOP,
                    slug="feature",
                    name="feature",
                    schemas=schemas,
                ),
            ],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        # Ensure the serialized value is *exactly* value_len in length because
        # we are testing different thresholds
        if pref_type is str:
            foo_value = "a" * value_len
        else:
            self.assertIn(
                pref_type, (list, dict), "only str, list, dict supported for pref_type"
            )

            if pref_type is list:
                # But for values this short, we're always going to be under the
                # warning threshold, so it is ok if we bump it up slightly.
                if value_len <= 4:
                    value_len = 4

                foo_value = ["a" * (value_len - 4)]
            elif pref_type is dict:
                if value_len <= 9:
                    value_len = 9

                foo_value = {"a": "a" * (value_len - 9)}

            self.assertEqual(len(json.dumps(foo_value)), value_len)

        feature_value = experiment.reference_branch.feature_values.get()
        feature_value.value = json.dumps(
            {
                "foo": foo_value,
                "bar": 1,
                "baz": True,
            }
        )
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        if expected_valid:
            self.assertTrue(serializer.is_valid(), serializer.errors)
        else:
            self.assertFalse(serializer.is_valid())

        if expected_error is None:
            self.assertEqual(serializer.errors, {})
        else:
            if schema_version is not None:
                expected_error += f" at version {schema_version}.0.0"

            self.assertEqual(
                serializer.errors,
                {
                    "reference_branch": {
                        "feature_values": [
                            {
                                "value": [expected_error],
                            }
                        ],
                    },
                },
            )

        if expected_warning is None:
            self.assertEqual(serializer.warnings, {})
        else:
            if schema_version is not None:
                expected_warning += f" at version {schema_version}.0.0"

            self.assertEqual(
                serializer.warnings,
                {
                    "reference_branch": {
                        "feature_values": [
                            {
                                "value": [expected_warning],
                            }
                        ]
                    },
                },
            )

    def test_desktop_prefflips_channels_supported(self):
        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_129,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            feature_configs=[prefflips_feature],
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY, NimbusExperiment.Channel.RELEASE],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=prefflips_feature
        )
        feature_value.value = json.dumps({"prefs": {}})
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    @parameterized.expand(
        (
            json.dumps({"prefs": True}),
            json.dumps({"prefs": "enabled"}),
            json.dumps({"prefs": []}),
            json.dumps(True),
        )
    )
    def test_rollout_prefflips_non_object_prefs_reports_errors(self, value):
        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_129,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            feature_configs=[prefflips_feature],
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            is_rollout=True,
            is_sticky=True,
        )
        for branch in experiment.treatment_branches:
            branch.delete()
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=100)

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=prefflips_feature
        )
        feature_value.value = value
        feature_value.save()

        serializer = self.get_rollout_review_serializer(experiment)

        self.assertFalse(serializer.is_valid())
        self.assertIn("reference_branch", serializer.errors)

    def test_rollout_prefflips_object_prefs_is_validated(self):
        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_129,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            feature_configs=[prefflips_feature],
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            is_rollout=True,
            is_sticky=True,
        )
        for branch in experiment.treatment_branches:
            branch.delete()
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=100)

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=prefflips_feature
        )
        feature_value.value = json.dumps(
            {"prefs": {"browser.test.pref": {"branch": "user", "value": True}}}
        )
        feature_value.save()

        serializer = self.get_rollout_review_serializer(experiment)

        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_rollout_prefflips_unexpected_type_error_is_reraised(self):
        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_129,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            feature_configs=[prefflips_feature],
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            is_rollout=True,
            is_sticky=True,
        )
        for branch in experiment.treatment_branches:
            branch.delete()
        NimbusRolloutPhaseFactory.create(experiment=experiment, population_percent=100)

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=prefflips_feature
        )
        feature_value.value = json.dumps(
            {"prefs": {"browser.test.pref": {"branch": "user", "value": True}}}
        )
        feature_value.save()

        with patch.object(
            NimbusReviewSerializer,
            "_validate_desktop_pref_flips_value",
            side_effect=TypeError("unrelated failure"),
        ):
            serializer = self.get_rollout_review_serializer(experiment)
            with self.assertRaises(TypeError):
                serializer.is_valid()

    @parameterized.expand(
        (
            NimbusExperiment.Channel.UNBRANDED,
            NimbusExperiment.Channel.NIGHTLY,
            NimbusExperiment.Channel.BETA,
            NimbusExperiment.Channel.RELEASE,
            NimbusExperiment.Channel.ESR,
            NimbusExperiment.Channel.AURORA,
        )
    )
    def test_desktop_prefflips_feature_allowed_on_v128_esr_only(self, channel):
        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_128,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            feature_configs=[prefflips_feature],
            channels=[channel],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=prefflips_feature
        )
        feature_value.value = json.dumps({"prefs": {}})
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        if channel == NimbusExperiment.Channel.ESR:
            self.assertTrue(serializer.is_valid(), serializer.errors)
        else:
            self.assertFalse(serializer.is_valid())
            self.assertEqual(
                serializer.errors,
                {
                    "firefox_min_version": [
                        NimbusExperiment.ERROR_DESKTOP_PREFFLIPS_128_ESR_ONLY
                    ],
                },
            )

    @parameterized.expand(
        (
            NimbusExperiment.Channel.UNBRANDED,
            NimbusExperiment.Channel.NIGHTLY,
            NimbusExperiment.Channel.BETA,
            NimbusExperiment.Channel.RELEASE,
            NimbusExperiment.Channel.ESR,
            NimbusExperiment.Channel.AURORA,
        )
    )
    def test_desktop_prefflips_feature_allowed_on_v129(self, channel):
        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_129,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            feature_configs=[prefflips_feature],
            channels=[channel],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=prefflips_feature
        )
        feature_value.value = json.dumps({"prefs": {}})
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    @parameterized.expand(
        (
            NimbusExperiment.Channel.UNBRANDED,
            NimbusExperiment.Channel.NIGHTLY,
            NimbusExperiment.Channel.BETA,
            NimbusExperiment.Channel.RELEASE,
            NimbusExperiment.Channel.ESR,
            NimbusExperiment.Channel.AURORA,
        )
    )
    def test_desktop_prefflips_channels_allowed_on_v128_esr_only(self, channel):
        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_128,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            feature_configs=[prefflips_feature],
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[channel],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=prefflips_feature
        )
        feature_value.value = json.dumps({"prefs": {}})
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        if channel == NimbusExperiment.Channel.ESR:
            self.assertTrue(serializer.is_valid(), serializer.errors)
        else:
            self.assertFalse(serializer.is_valid())
            self.assertEqual(
                serializer.errors,
                {
                    "firefox_min_version": [
                        NimbusExperiment.ERROR_DESKTOP_PREFFLIPS_128_ESR_ONLY
                    ],
                },
            )

    @parameterized.expand(
        (
            NimbusExperiment.Channel.UNBRANDED,
            NimbusExperiment.Channel.NIGHTLY,
            NimbusExperiment.Channel.BETA,
            NimbusExperiment.Channel.RELEASE,
            NimbusExperiment.Channel.ESR,
            NimbusExperiment.Channel.AURORA,
        )
    )
    def test_desktop_prefflips_channels_allowed_on_v129(self, channel):
        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_129,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            feature_configs=[prefflips_feature],
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[channel],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=prefflips_feature
        )
        feature_value.value = json.dumps({"prefs": {}})
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    @parameterized.expand(
        [
            ([NimbusExperiment.Channel.ESR], True),
            ([NimbusExperiment.Channel.ESR, NimbusExperiment.Channel.NIGHTLY], False),
            ([NimbusExperiment.Channel.ESR, NimbusExperiment.Channel.BETA], False),
        ]
    )
    def test_desktop_prefflips_v128_esr_only_validation(self, channels, should_pass):
        """Test ESR-only channels pass on Firefox 128, but ESR mixed with others fails."""
        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_128,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            feature_configs=[prefflips_feature],
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=channels,
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=prefflips_feature
        )
        feature_value.value = json.dumps({"prefs": {}})
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        if should_pass:
            self.assertTrue(serializer.is_valid(), serializer.errors)
        else:
            self.assertFalse(serializer.is_valid())
            self.assertEqual(
                serializer.errors,
                {
                    "firefox_min_version": [
                        NimbusExperiment.ERROR_DESKTOP_PREFFLIPS_128_ESR_ONLY
                    ],
                },
            )

    @parameterized.expand(
        [
            ([(126, 0, 0)], None),
            ([(129, 1, 2)], "129.1.2"),
            ([(129, 0, 0), (129, 0, 1), (130, 0, 0)], "129.0.0-130.0.0"),
        ]
    )
    def test_desktop_prefflips_warns_setpref_conflicts(
        self, versions, formatted_versions
    ):
        pref = "foo.bar.baz"

        NimbusFeatureConfigFactory.create(
            name="test-feature",
            slug="test-feature",
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.build(
                    set_pref_vars={"variable": pref},
                    version=NimbusFeatureVersion.objects.create(
                        major=major, minor=minor, patch=patch
                    ),
                )
                for (major, minor, patch) in versions
            ],
        )

        prefflips_feature = NimbusFeatureConfigFactory.create_desktop_prefflips_feature()
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_129,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            feature_configs=[prefflips_feature],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=prefflips_feature
        )
        feature_value.value = json.dumps(
            {"prefs": {pref: {"branch": "user", "value": "hello, world"}}}
        )
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        if formatted_versions is None:
            self.assertEqual(serializer.warnings, {})
        else:
            self.assertEqual(
                serializer.warnings,
                {
                    "reference_branch": {
                        "feature_values": [
                            {
                                "value": [
                                    NimbusConstants.WARNING_FEATURE_VALUE_IN_VERSIONS.format(
                                        versions=formatted_versions,
                                        warning=NimbusConstants.WARNING_PREF_FLIPS_PREF_CONTROLLED_BY_FEATURE.format(
                                            pref=pref, feature_config_slug="test-feature"
                                        ),
                                    )
                                ]
                            }
                        ]
                    }
                },
            )

    def test_empty_segments(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusConstants.MIN_REQUIRED_VERSION,
            segments=[],
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    @parameterized.expand(
        NimbusConstants.APPLICATION_CONFIGS[application]
        for application in sorted(
            set(NimbusConstants.APPLICATION_CONFIGS)
            - {NimbusConstants.Application.DESKTOP, NimbusConstants.Application.FENIX}
        )
    )
    def test_firefox_labs_unsupported_applications(
        self, application_config: ApplicationConfig
    ):
        experiment_kwargs = {}

        if not application_config.is_web:
            experiment_kwargs["firefox_min_version"] = NimbusConstants.Version.FIREFOX_137

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application_config.slug,
            is_rollout=True,
            **experiment_kwargs,
        )

        # We cannot pass experiment_fields to the factory due to it enforcing
        # Firefox Labs support at an application level.
        experiment.is_firefox_labs_opt_in = True
        experiment.firefox_labs_title = "title"
        experiment.firefox_labs_description = "desc"
        experiment.firefox_labs_group = FirefoxLabs.Groups.CUSTOMIZE_BROWSING
        experiment.save()

        serializer = self.get_review_serializer(experiment)

        self.assertFalse(serializer.is_valid())
        self.assertDictEqual(
            serializer.errors,
            {
                "is_firefox_labs_opt_in": [
                    NimbusExperiment.ERROR_FIREFOX_LABS_UNSUPPORTED_APPLICATION,
                ]
            },
        )

    @parameterized.expand(
        [
            (
                NimbusConstants.Application.DESKTOP,
                NimbusConstants.Version.FIREFOX_136,
                FirefoxLabs.Groups.CUSTOMIZE_BROWSING,
                False,
            ),
            (
                NimbusConstants.Application.DESKTOP,
                NimbusConstants.Version.FIREFOX_137,
                FirefoxLabs.Groups.CUSTOMIZE_BROWSING,
                True,
            ),
            (
                NimbusConstants.Application.FENIX,
                NimbusConstants.Version.FIREFOX_153,
                None,
                False,
            ),
            (
                NimbusConstants.Application.FENIX,
                NimbusConstants.Version.FIREFOX_154,
                None,
                True,
            ),
        ]
    )
    def test_firefox_labs_supported_applications(
        self,
        application: str,
        firefox_min_version: str,
        firefox_labs_group: str | None,
        expected_valid: bool,
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            firefox_min_version=firefox_min_version,
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="title",
            firefox_labs_description="desc",
            firefox_labs_group=firefox_labs_group,
        )

        serializer = self.get_review_serializer(experiment)

        self.assertEqual(serializer.is_valid(), expected_valid, serializer.errors)
        if not expected_valid:
            firefox_labs = experiment.application_config.firefox_labs
            self.assertDictEqual(
                serializer.errors,
                {
                    "firefox_min_version": [
                        NimbusConstants.ERROR_FIREFOX_LABS_MIN_VERSION.format(
                            version=firefox_labs.min_supported_version,
                        )
                    ]
                },
            )

    @parameterized.expand(
        [
            (
                application,
                application_config.firefox_labs,
                is_rollout,
                expected_errors,
            )
            for (
                application,
                application_config,
            ) in NimbusExperiment.APPLICATION_CONFIGS.items()
            if application_config.firefox_labs
            for (is_rollout, expected_errors) in (
                (True, None),
                (
                    False,
                    {
                        "is_rollout": [
                            NimbusExperiment.ERROR_FIREFOX_LABS_ROLLOUT_REQUIRED
                        ]
                    },
                ),
            )
        ]
    )
    def test_firefox_labs_rollout_required(
        self,
        application: str,
        firefox_labs: FirefoxLabs,
        is_rollout: bool,
        expected_errors: dict[str, list[str]] | None,
    ):
        experiment_kwargs = {}
        if firefox_labs.supports_groups:
            experiment_kwargs["firefox_labs_group"] = (
                firefox_labs.available_groups_in_version(
                    firefox_labs.min_supported_version
                )[0]
            )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            firefox_min_version=firefox_labs._unparsed_min_supported_version,
            firefox_labs_title="title",
            firefox_labs_description="description",
            is_firefox_labs_opt_in=True,
            is_rollout=is_rollout,
            **experiment_kwargs,
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertEqual(
            not bool(expected_errors),
            serializer.is_valid(),
            serializer.errors,
        )
        if expected_errors:
            self.assertEqual(serializer.errors, expected_errors)

    @parameterized.expand(
        [
            (
                {
                    "is_firefox_labs_opt_in": True,
                    "firefox_labs_title": "title",
                    "firefox_labs_description": "description",
                    "firefox_labs_group": FirefoxLabs.Groups.CUSTOMIZE_BROWSING,
                },
                None,
            ),
            (
                {
                    "is_firefox_labs_opt_in": True,
                    "firefox_labs_description": "description",
                    "firefox_labs_group": FirefoxLabs.Groups.CUSTOMIZE_BROWSING,
                },
                ["firefox_labs_title"],
            ),
            (
                {
                    "is_firefox_labs_opt_in": True,
                    "firefox_labs_title": "title",
                    "firefox_labs_group": FirefoxLabs.Groups.CUSTOMIZE_BROWSING,
                },
                ["firefox_labs_description"],
            ),
            (
                {
                    "is_firefox_labs_opt_in": True,
                    "firefox_labs_title": "title",
                    "firefox_labs_description": "description",
                },
                ["firefox_labs_group"],
            ),
            (
                {
                    "is_firefox_labs_opt_in": True,
                    "firefox_labs_title": "",
                    "firefox_labs_description": "",
                    "firefox_labs_group": FirefoxLabs.Groups.CUSTOMIZE_BROWSING,
                },
                ["firefox_labs_title", "firefox_labs_description"],
            ),
            (
                {
                    "is_firefox_labs_opt_in": True,
                    "firefox_labs_title": " ",
                    "firefox_labs_description": " ",
                    "firefox_labs_group": FirefoxLabs.Groups.CUSTOMIZE_BROWSING,
                },
                ["firefox_labs_title", "firefox_labs_description"],
            ),
        ]
    )
    def test_firefox_labs_desktop_required_fields(
        self,
        experiment_fields: dict[str, str],
        expected_required_fields: list[str],
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_137,
            is_rollout=True,
        )

        # We cannot pass experiment_fields to the factory due to it enforcing
        # required fields when is_firefox_labs=True.
        experiment.is_firefox_labs_opt_in = True
        for field, value in experiment_fields.items():
            setattr(experiment, field, value)

        experiment.save()

        serializer = self.get_review_serializer(experiment)

        self.assertEqual(
            not bool(expected_required_fields),
            serializer.is_valid(),
            serializer.errors,
        )
        if expected_required_fields:
            expected_errors = {
                field: [NimbusExperiment.ERROR_FIREFOX_LABS_REQUIRED_FIELD]
                for field in expected_required_fields
            }
            self.assertDictEqual(expected_errors, serializer.errors)

    @parameterized.expand(
        chain.from_iterable(
            [
                (
                    application,
                    firefox_min_version,
                    {
                        "is_firefox_labs_opt_in": True,
                        "firefox_labs_title": "title",
                        "firefox_labs_description": "description",
                    },
                    None,
                ),
                (
                    application,
                    firefox_min_version,
                    {
                        "is_firefox_labs_opt_in": True,
                        "firefox_labs_description": "description",
                    },
                    ["firefox_labs_title"],
                ),
                (
                    application,
                    firefox_min_version,
                    {
                        "is_firefox_labs_opt_in": True,
                        "firefox_labs_title": "title",
                    },
                    ["firefox_labs_description"],
                ),
                (
                    application,
                    firefox_min_version,
                    {
                        "is_firefox_labs_opt_in": True,
                        "firefox_labs_title": "title",
                        "firefox_labs_description": "description",
                    },
                    [],
                ),
                (
                    application,
                    firefox_min_version,
                    {
                        "is_firefox_labs_opt_in": True,
                        "firefox_labs_title": "",
                        "firefox_labs_description": "",
                    },
                    ["firefox_labs_title", "firefox_labs_description"],
                ),
                (
                    application,
                    firefox_min_version,
                    {
                        "is_firefox_labs_opt_in": True,
                        "firefox_labs_title": " ",
                        "firefox_labs_description": " ",
                    },
                    ["firefox_labs_title", "firefox_labs_description"],
                ),
            ]
            for (application, firefox_min_version) in (
                (NimbusConstants.Application.FENIX, NimbusConstants.Version.FIREFOX_154),
            )
        )
    )
    def test_firefox_labs_sdk_required_fields(
        self,
        application: str,
        firefox_min_version: str,
        experiment_fields: dict[str, str],
        expected_required_fields: list[str],
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            firefox_min_version=firefox_min_version,
            is_rollout=True,
        )

        # We cannot pass experiment_fields to the factory due to it enforcing
        # required fields when is_firefox_labs=True.
        experiment.is_firefox_labs_opt_in = True
        for field, value in experiment_fields.items():
            setattr(experiment, field, value)

        experiment.save()

        serializer = self.get_review_serializer(experiment)

        self.assertEqual(
            not bool(expected_required_fields),
            serializer.is_valid(),
            serializer.errors,
        )
        if expected_required_fields:
            expected_errors = {
                field: [NimbusExperiment.ERROR_FIREFOX_LABS_REQUIRED_FIELD]
                for field in expected_required_fields
            }
            self.assertDictEqual(expected_errors, serializer.errors)

    @parameterized.expand(
        chain(
            # All available groups work at their mimimum supported version.
            (
                (group, required_version, None)
                for (group, required_version) in (
                    NimbusConstants.APPLICATION_CONFIGS[
                        NimbusConstants.Application.DESKTOP
                    ].firefox_labs._unparsed_groups.items()
                )
            ),
            # Groups added after 137 will throw an error when used before their
            # minimum supported version.
            (
                (group, NimbusConstants.Version.FIREFOX_137, required_version)
                for (group, required_version) in (
                    NimbusConstants.APPLICATION_CONFIGS[
                        NimbusConstants.Application.DESKTOP
                    ].firefox_labs.groups.items()
                )
                if required_version
                > NimbusConstants.Version.parse(NimbusConstants.Version.FIREFOX_137)
            ),
        ),
    )
    def test_firefox_labs_desktop_group_availability(
        self,
        firefox_labs_group: str,
        firefox_min_version: str,
        error_required_version: packaging.version.Version | None,
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=firefox_min_version,
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="title",
            firefox_labs_description="description",
            firefox_labs_group=firefox_labs_group,
        )

        serializer = self.get_review_serializer(experiment)
        self.assertEqual(
            not bool(error_required_version), serializer.is_valid(), serializer.errors
        )

        if error_required_version:
            self.assertDictEqual(
                serializer.errors,
                {
                    "firefox_labs_group": [
                        NimbusConstants.ERROR_FIREFOX_LABS_GROUP_MIN_VERSION.format(
                            version=error_required_version
                        ),
                    ]
                },
            )

    @parameterized.expand(
        (
            application,
            application_config.firefox_labs,
            firefox_labs_description_links,
            expected_error,
        )
        for (
            application,
            application_config,
        ) in NimbusConstants.APPLICATION_CONFIGS.items()
        if application_config.firefox_labs
        for (firefox_labs_description_links, expected_error) in [
            (None, None),
            ("", None),
            ("null", None),
            ("{}", None),
            (
                json.dumps({"feedback": "https://mozilla.org"}),
                None,
            ),
            ("1", NimbusExperiment.ERROR_FIREFOX_LABS_DESCRIPTION_LINKS_JSON),
            ("hello", NimbusExperiment.ERROR_FIREFOX_LABS_DESCRIPTION_LINKS_JSON),
            ("[]", NimbusExperiment.ERROR_FIREFOX_LABS_DESCRIPTION_LINKS_JSON),
            (
                json.dumps({"feedback": "hello, world"}),
                NimbusExperiment.ERROR_FIREFOX_LABS_DESCRIPTION_LINKS_HTTP_URLS,
            ),
            (
                json.dumps({"feedback": "chrome:///bogus.xhtml"}),
                NimbusExperiment.ERROR_FIREFOX_LABS_DESCRIPTION_LINKS_HTTP_URLS,
            ),
            (
                json.dumps({"feedback": "resource:///bogus.xhtml"}),
                NimbusExperiment.ERROR_FIREFOX_LABS_DESCRIPTION_LINKS_HTTP_URLS,
            ),
            (
                json.dumps({"feedback": "about:blank"}),
                NimbusExperiment.ERROR_FIREFOX_LABS_DESCRIPTION_LINKS_HTTP_URLS,
            ),
            (
                json.dumps({"feedback": 1}),
                NimbusExperiment.ERROR_FIREFOX_LABS_DESCRIPTION_LINKS_HTTP_URLS,
            ),
        ]
    )
    def test_firefox_labs_description_links(
        self,
        application: str,
        firefox_labs: FirefoxLabs,
        firefox_labs_description_links: str,
        expected_error: str | None,
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            firefox_min_version=firefox_labs._unparsed_min_supported_version,
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="title",
            firefox_labs_description="description",
            firefox_labs_group=(
                FirefoxLabs.Groups.CUSTOMIZE_BROWSING
                if firefox_labs.supports_groups
                else None
            ),
            firefox_labs_description_links=firefox_labs_description_links,
        )

        serializer = self.get_review_serializer(experiment)

        self.assertEqual(
            not bool(expected_error),
            serializer.is_valid(),
            serializer.errors,
        )
        if expected_error:
            self.assertDictEqual(
                serializer.errors,
                {
                    "firefox_labs_description_links": [expected_error],
                },
            )

    @parameterized.expand(
        (
            application,
            NimbusConstants.APPLICATION_CONFIGS[application].firefox_labs,
            key,
            expected_error,
        )
        for application in (NimbusConstants.Application.FENIX,)
        for (key, expected_error) in (
            ("feedback", True),
            ("connect", False),
            ("unsupported", False),
        )
    )
    def test_firefox_labs_sdk_description_links_keys(
        self,
        application: str,
        firefox_labs: FirefoxLabs,
        key: str,
        expected_valid: bool,
    ):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            firefox_min_version=firefox_labs._unparsed_min_supported_version,
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="title",
            firefox_labs_description="description",
            firefox_labs_description_links=json.dumps(
                {
                    key: "https://mozilla.org",
                }
            ),
        )

        serializer = self.get_review_serializer(experiment)

        self.assertEqual(
            serializer.is_valid(),
            expected_valid,
            serializer.errors,
        )
        if not expected_valid:
            self.assertDictEqual(
                serializer.errors,
                {
                    "firefox_labs_description_links": [
                        NimbusConstants.ERROR_FIREFOX_LABS_DESCRIPTION_LINKS_UNSUPPORTED_KEYS.format(
                            keys=",".join(
                                sorted(firefox_labs.supported_description_links)
                            )
                        ),
                    ]
                },
            )

    def test_invalid_targeting_expr(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_137,
            is_rollout=False,
        )

        experiment.published_dto = {
            "targeting": "))))))",
        }

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "non_field_errors": [NimbusConstants.ERROR_CANNOT_PARSE_TARGETING],
            },
        )

    def test_newtab_trainhop_targeting_without_trainhop_feature_is_invalid(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[
                NimbusFeatureConfigFactory(
                    application=NimbusExperiment.Application.DESKTOP
                )
            ],
            targeting_config_slug=FX_153_3_TRAINHOP.slug,
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "feature_configs": [
                    NimbusConstants.ERROR_NEWTAB_TRAINHOP_TARGETING_REQUIRES_FEATURE
                ]
            },
        )

    def test_newtab_trainhop_targeting_with_trainhop_feature_is_valid(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[
                NimbusFeatureConfigFactory(
                    application=NimbusExperiment.Application.DESKTOP,
                    slug=NimbusConstants.DESKTOP_NEWTAB_TRAINHOP_SLUG,
                )
            ],
            targeting_config_slug=FX_153_3_TRAINHOP.slug,
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_non_trainhop_targeting_without_trainhop_feature_is_valid(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            feature_configs=[
                NimbusFeatureConfigFactory(
                    application=NimbusExperiment.Application.DESKTOP
                )
            ],
            targeting_config_slug=NimbusExperiment.TargetingConfig.NO_TARGETING,
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    @parameterized.expand(
        [
            NimbusExperiment.Application.FENIX,
            NimbusExperiment.Application.IOS,
        ]
    )
    def test_mobile_messaging_requires_experiment_placeholder(self, application):
        messaging_feature = NimbusFeatureConfigFactory.create_mobile_messaging_feature(
            application
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_140,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_150,
            feature_configs=[messaging_feature],
            channel=NimbusExperiment.Channel.RELEASE,
            channels=[],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=messaging_feature
        )
        feature_value.value = json.dumps(
            {
                "messages": {
                    "invalid-message-missing": {},
                    "invalid-message-value": {
                        "experiment": experiment.slug,
                    },
                    "valid-message": {
                        "experiment": "{experiment}",
                    },
                }
            }
        )
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "reference_branch": {
                    "feature_values": [
                        {
                            "value": [
                                NimbusConstants.ERROR_MOBILE_MESSAGING_EXPERIMENT_FIELD.format(
                                    message_id="invalid-message-missing"
                                ),
                                NimbusConstants.ERROR_MOBILE_MESSAGING_EXPERIMENT_FIELD.format(
                                    message_id="invalid-message-value"
                                ),
                            ]
                        }
                    ]
                }
            },
        )

    def test_nightly_beta_history_warns_without_launched_match(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[NimbusVersionedSchemaFactory.build(version=None, schema=None)],
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        experiment.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps({"enabled": True}))

        serializer = self.get_review_serializer(experiment)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(
            serializer.warnings["nightly_beta_history"],
            [
                NimbusConstants.WARNING_DESKTOP_RELEASE_NIGHTLY_BETA_HISTORY.format(
                    feature_slug=feature_config.slug,
                    branch_name="Control",
                )
            ],
        )

    @parameterized.expand(
        [
            (NimbusExperiment.Channel.NIGHTLY,),
            (NimbusExperiment.Channel.BETA,),
        ]
    )
    def test_nightly_beta_history_no_warning_with_live_match(self, channel):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[NimbusVersionedSchemaFactory.build(version=None, schema=None)],
        )
        value = {"enabled": True}

        other = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[channel],
            feature_configs=[feature_config],
            is_rollout=True,
        )
        other.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps(value))

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        experiment.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps(value))

        serializer = self.get_review_serializer(experiment)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn("nightly_beta_history", serializer.warnings)

    def test_nightly_beta_history_no_warning_with_complete_match(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[NimbusVersionedSchemaFactory.build(version=None, schema=None)],
        )
        value = {"enabled": True}

        other = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.ENDING_APPROVE_APPROVE_WITHOUT_PAUSE,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.BETA],
            feature_configs=[feature_config],
            is_rollout=True,
        )
        other.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps(value))

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        experiment.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps(value))

        serializer = self.get_review_serializer(experiment)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn("nightly_beta_history", serializer.warnings)

    @parameterized.expand(
        [
            (NimbusExperimentFactory.Lifecycles.CREATED,),
            (NimbusExperimentFactory.Lifecycles.PREVIEW,),
        ]
    )
    def test_nightly_beta_history_warns_when_only_match_is_not_launched(self, lifecycle):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[NimbusVersionedSchemaFactory.build(version=None, schema=None)],
        )
        value = {"enabled": True}

        other = NimbusExperimentFactory.create_with_lifecycle(
            lifecycle,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            feature_configs=[feature_config],
            is_rollout=True,
        )
        other.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps(value))

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        experiment.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps(value))

        serializer = self.get_review_serializer(experiment)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertIn("nightly_beta_history", serializer.warnings)

    @parameterized.expand(
        [
            ("different_value", {"enabled": True}, {"enabled": False}),
            ("superset_value", {"enabled": True}, {"enabled": True, "rollout": "x"}),
        ]
    )
    def test_nightly_beta_history_warns_on_non_exact_value_match(
        self, _, launched_value, branch_value
    ):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[NimbusVersionedSchemaFactory.build(version=None, schema=None)],
        )

        other = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            feature_configs=[feature_config],
            is_rollout=True,
        )
        other.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps(launched_value))

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        experiment.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps(branch_value))

        serializer = self.get_review_serializer(experiment)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertIn("nightly_beta_history", serializer.warnings)

    def test_nightly_beta_history_no_warning_when_key_order_differs(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[NimbusVersionedSchemaFactory.build(version=None, schema=None)],
        )

        other = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            feature_configs=[feature_config],
            is_rollout=True,
        )
        other.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps({"a": 1, "b": 2}))

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        experiment.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps({"b": 2, "a": 1}))

        serializer = self.get_review_serializer(experiment)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn("nightly_beta_history", serializer.warnings)

    def test_nightly_beta_history_no_warning_when_channels_exclude_release(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[NimbusVersionedSchemaFactory.build(version=None, schema=None)],
        )

        other = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            feature_configs=[feature_config],
            is_rollout=True,
        )
        other.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps({"enabled": True}))

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.BETA],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        experiment.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps({"enabled": False}))

        serializer = self.get_review_serializer(experiment)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn("nightly_beta_history", serializer.warnings)

    def test_nightly_beta_history_no_warning_for_firefox_labs_opt_in(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[NimbusVersionedSchemaFactory.build(version=None, schema=None)],
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_137,
            feature_configs=[feature_config],
            is_rollout=True,
            is_firefox_labs_opt_in=True,
            firefox_labs_title="title",
            firefox_labs_description="desc",
            firefox_labs_group=FirefoxLabs.Groups.CUSTOMIZE_BROWSING,
        )
        experiment.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps({"enabled": True}))

        serializer = self.get_review_serializer(experiment)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn("nightly_beta_history", serializer.warnings)

    @parameterized.expand(
        [
            ("cfr",),
            (NimbusConstants.DESKTOP_FXMS_MESSAGE_SLUG,),
            (NimbusConstants.DESKTOP_NEWTAB_TRAINHOP_SLUG,),
            (NimbusConstants.DESKTOP_NEWTAB_ADDON_SLUG,),
        ]
    )
    def test_nightly_beta_history_excludes_messaging_and_newtab_trainhop_features(
        self, feature_slug
    ):
        feature_config = NimbusFeatureConfigFactory.create(
            slug=feature_slug,
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[NimbusVersionedSchemaFactory.build(version=None, schema=None)],
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        experiment.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps({"enabled": True}))

        serializer = self.get_review_serializer(experiment)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn("nightly_beta_history", serializer.warnings)

    def test_nightly_beta_history_warns_for_other_newtab_trainhop_feature(self):
        feature_slug = "newtabTrainhopFirstStartup"
        feature_config = NimbusFeatureConfigFactory.create(
            slug=feature_slug,
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[NimbusVersionedSchemaFactory.build(version=None, schema=None)],
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        experiment.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps({"enabled": True}))

        serializer = self.get_review_serializer(experiment)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(
            serializer.warnings["nightly_beta_history"],
            [
                NimbusConstants.WARNING_DESKTOP_RELEASE_NIGHTLY_BETA_HISTORY.format(
                    feature_slug=feature_slug,
                    branch_name="Control",
                )
            ],
        )

    def test_nightly_beta_history_only_warns_for_mismatched_branch(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[NimbusVersionedSchemaFactory.build(version=None, schema=None)],
        )
        matching_value = {"enabled": True}

        other = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            feature_configs=[feature_config],
            is_rollout=True,
        )
        other.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps(matching_value))

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[feature_config],
            is_rollout=False,
        )
        experiment.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps(matching_value))
        for branch in experiment.treatment_branches:
            branch.feature_values.filter(feature_config=feature_config).update(
                value=json.dumps({"enabled": False})
            )

        serializer = self.get_review_serializer(experiment)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(
            serializer.warnings["nightly_beta_history"],
            [
                NimbusConstants.WARNING_DESKTOP_RELEASE_NIGHTLY_BETA_HISTORY.format(
                    feature_slug=feature_config.slug,
                    branch_name="Treatment",
                )
            ],
        )

    def test_nightly_beta_history_ignores_empty_launched_value(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[NimbusVersionedSchemaFactory.build(version=None, schema=None)],
        )

        other = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            feature_configs=[feature_config],
            is_rollout=True,
        )
        other.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value="")

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        experiment.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps({"enabled": True}))

        serializer = self.get_review_serializer(experiment)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertIn("nightly_beta_history", serializer.warnings)

    def test_nightly_beta_history_ignores_non_json_launched_value(self):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[NimbusVersionedSchemaFactory.build(version=None, schema=None)],
        )

        other = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            feature_configs=[feature_config],
            is_rollout=True,
        )
        other.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value="not json")

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        experiment.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps({"enabled": True}))

        serializer = self.get_review_serializer(experiment)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertIn("nightly_beta_history", serializer.warnings)

    def test_nightly_beta_history_no_warning_when_unparseable_value_has_matching_sibling(
        self,
    ):
        feature_config = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[NimbusVersionedSchemaFactory.build(version=None, schema=None)],
        )
        matching_value = {"enabled": True}

        unparseable = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            feature_configs=[feature_config],
            is_rollout=True,
        )
        unparseable.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value="")

        matching = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.LIVE_ENROLLING,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.BETA],
            feature_configs=[feature_config],
            is_rollout=True,
        )
        matching.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps(matching_value))

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            feature_configs=[feature_config],
            is_rollout=True,
        )
        experiment.reference_branch.feature_values.filter(
            feature_config=feature_config
        ).update(value=json.dumps(matching_value))

        serializer = self.get_review_serializer(experiment)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn("nightly_beta_history", serializer.warnings)

    def test_nightly_beta_history_not_evaluated_for_non_desktop(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            channel=NimbusExperiment.Channel.RELEASE,
            channels=[],
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        serializer = self.get_review_serializer(experiment)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn("nightly_beta_history", serializer.warnings)


@mock_targeting_manifests
class VersionedFeatureValidationTests(MockFmlErrorMixin, TestCase):
    maxDiff = None

    def setUp(self):
        super().setUp()
        TargetingContextFields.clear_cache()

        self.user = UserFactory()

        self.versions = {
            (v.major, v.minor, v.patch): v
            for v in NimbusFeatureVersion.objects.bulk_create(
                NimbusFeatureVersion(major=major, minor=minor, patch=patch)
                for (major, minor, patch) in (
                    (120, 0, 0),
                    (121, 0, 0),
                    (122, 0, 0),
                    (123, 0, 0),
                )
            )
        }

    @parameterized.expand(
        [
            # min == max
            (NimbusExperiment.Version.FIREFOX_120, NimbusExperiment.Version.FIREFOX_120),
            (NimbusExperiment.Version.FIREFOX_121, NimbusExperiment.Version.FIREFOX_121),
            (NimbusExperiment.Version.FIREFOX_122, NimbusExperiment.Version.FIREFOX_122),
            # min <= max (bounded)
            (NimbusExperiment.Version.FIREFOX_120, NimbusExperiment.Version.FIREFOX_121),
            (NimbusExperiment.Version.FIREFOX_120, NimbusExperiment.Version.FIREFOX_122),
            (NimbusExperiment.Version.FIREFOX_121, NimbusExperiment.Version.FIREFOX_122),
            # min <= max (unbounded)
            (NimbusExperiment.Version.FIREFOX_120, NimbusExperiment.Version.NO_VERSION),
            (NimbusExperiment.Version.FIREFOX_121, NimbusExperiment.Version.NO_VERSION),
            (NimbusExperiment.Version.FIREFOX_122, NimbusExperiment.Version.NO_VERSION),
        ]
    )
    def test_validate_feature_range_valid(self, min_version, max_version):
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="FEATURE",
            name="FEATURE",
            schemas=[
                NimbusVersionedSchemaFactory.build(version=None, schema=None),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(120, 0, 0)],
                    schema=BASIC_JSON_SCHEMA,
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(121, 0, 0)],
                    schema=BASIC_JSON_SCHEMA,
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(122, 0, 0)],
                    schema=BASIC_JSON_SCHEMA,
                ),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=min_version,
            firefox_max_version=max_version,
            feature_configs=[feature],
            warn_feature_schema=False,
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature,
        )
        feature_value.value = json.dumps({"directMigrateSingleProfile": True})
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    @parameterized.expand(
        chain(
            *(
                (
                    (
                        NimbusExperiment.Version.FIREFOX_120,
                        NimbusExperiment.Version.NO_VERSION,
                        NimbusConstants.ERROR_FEATURE_CONFIG_UNSUPPORTED_IN_VERSIONS.format(
                            feature_config="FEATURE",
                            versions="121.0.0",
                        ),
                        as_warning,
                    ),
                    (
                        NimbusExperiment.Version.FIREFOX_121,
                        NimbusExperiment.Version.FIREFOX_121,
                        NimbusConstants.ERROR_FEATURE_CONFIG_UNSUPPORTED_IN_RANGE.format(
                            feature_config="FEATURE",
                        ),
                        as_warning,
                    ),
                )
                for as_warning in (True, False)
            )
        )
    )
    def test_validate_feature_versioned_unsupported_versions(
        self, min_version, max_version, expected_error, as_warning
    ):
        """Testing feature validation with unsupported versions when using the
        warn_feature_schema compared to not using it
        """
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="FEATURE",
            name="FEATURE",
            schemas=[
                NimbusVersionedSchemaFactory.build(version=None, schema=None),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(120, 0, 0)], schema=None
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(122, 0, 0)], schema=None
                ),
            ],
        )

        NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.build(version=None, schema=None),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(120, 0, 0)], schema=None
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(121, 0, 0)], schema=None
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(122, 0, 0)], schema=None
                ),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            firefox_min_version=min_version,
            firefox_max_version=max_version,
            feature_configs=[feature],
            warn_feature_schema=as_warning,
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        if as_warning:
            self.assertTrue(serializer.is_valid(), serializer.errors)
            target = serializer.warnings
        else:
            self.assertFalse(serializer.is_valid())
            target = serializer.errors

        self.assertEqual(
            target,
            {
                "reference_branch": {
                    "feature_values": [
                        {
                            "value": [expected_error],
                        }
                    ]
                }
            },
            target,
        )

    def test_validate_feature_versioned_unsupported_multiple_versions(self):
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="FEATURE",
            name="FEATURE",
            schemas=[
                NimbusVersionedSchemaFactory.build(version=None, schema=None),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(120, 0, 0)], schema=None
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(123, 0, 0)], schema=None
                ),
            ],
        )

        NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.build(version=None, schema=None),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(120, 0, 0)], schema=None
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(121, 0, 0)], schema=None
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(122, 0, 0)], schema=None
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(123, 0, 0)], schema=None
                ),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_123,
            feature_configs=[feature],
            warn_feature_schema=False,
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        error = NimbusConstants.ERROR_FEATURE_CONFIG_UNSUPPORTED_IN_VERSIONS.format(
            feature_config="FEATURE",
            versions="121.0.0-122.0.0",
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "reference_branch": {
                    "feature_values": [
                        {
                            "value": [error],
                        }
                    ]
                }
            },
        )

    @parameterized.expand(
        [
            (
                NimbusExperiment.Version.FIREFOX_110,
                NimbusExperiment.Version.NO_VERSION,
                [(122, 0, 0), (121, 0, 0), (120, 0, 0)],
            ),
            (
                NimbusExperiment.Version.FIREFOX_110,
                NimbusExperiment.Version.FIREFOX_120,
                [(120, 0, 0)],
            ),
        ]
    )
    def test_validate_feature_versioned_truncated_range_schema_errors(
        self, min_version, max_version, expected_versions
    ):
        schema = json.dumps(
            {
                "type": "object",
                "properties": {
                    "enabled": {
                        "type": "boolean",
                    },
                },
                "additionalProperties": False,
            }
        )
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="FEATURE",
            name="FEATURE",
            schemas=[
                NimbusVersionedSchemaFactory.build(version=None, schema=None),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(120, 0, 0)],
                    schema=schema,
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(121, 0, 0)],
                    schema=schema,
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(122, 0, 0)],
                    schema=schema,
                ),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=min_version,
            firefox_max_version=max_version,
            feature_configs=[feature],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature,
        )
        feature_value.value = json.dumps({"enabled": 1})
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "reference_branch": {
                    "feature_values": [
                        {
                            "value": [
                                "1 is not of type 'boolean' at version "
                                f"{major}.{minor}.{patch}"
                                for (major, minor, patch) in expected_versions
                            ]
                        }
                    ]
                }
            },
        )

    def test_validate_feature_versioned_before_versioned_range_valid(self):
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="FEATURE",
            name="FEATURE",
            schemas=[
                NimbusVersionedSchemaFactory.build(
                    version=None,
                    schema=json.dumps(
                        {
                            "type": "object",
                            "properties": {"kind": {"const": "unversioned"}},
                            "additionalProperties": False,
                        }
                    ),
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(120, 0, 0)],
                    schema=json.dumps(
                        {
                            "type": "object",
                            "properties": {"kind": {"const": "versioned"}},
                            "additionalProperties": False,
                        }
                    ),
                ),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_110,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_111,
            feature_configs=[feature],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature
        )
        feature_value.value = json.dumps({"kind": "unversioned"})
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    @parameterized.expand(
        [
            (
                NimbusExperiment.Version.FIREFOX_120,
                NimbusExperiment.Version.FIREFOX_120,
                ["120.0.0"],
            ),
            (
                NimbusExperiment.Version.FIREFOX_121,
                NimbusExperiment.Version.FIREFOX_121,
                ["121.0.0"],
            ),
            (
                NimbusExperiment.Version.FIREFOX_122,
                NimbusExperiment.Version.FIREFOX_122,
                ["122.0.0"],
            ),
            (
                NimbusExperiment.Version.FIREFOX_120,
                NimbusExperiment.Version.FIREFOX_121,
                ["121.0.0", "120.0.0"],
            ),
            (
                NimbusExperiment.Version.FIREFOX_120,
                NimbusExperiment.Version.NO_VERSION,
                ["122.0.0", "121.0.0", "120.0.0"],
            ),
            (
                NimbusExperiment.Version.FIREFOX_121,
                NimbusExperiment.Version.NO_VERSION,
                ["122.0.0", "121.0.0"],
            ),
            (
                NimbusExperiment.Version.FIREFOX_122,
                NimbusExperiment.Version.NO_VERSION,
                ["122.0.0"],
            ),
        ]
    )
    def test_validate_feature_versioned_schema_errors(
        self, min_version, max_version, error_versions
    ):
        json_schema = json.dumps(
            {
                "type": "object",
                "properties": {
                    "enabled": {
                        "type": "boolean",
                    },
                },
                "additionalProperties": False,
            }
        )

        feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="FEATURE",
            name="FEATURE",
            schemas=[
                NimbusVersionedSchemaFactory.build(version=None, schema=None),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(120, 0, 0)], schema=json_schema
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(121, 0, 0)], schema=json_schema
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(122, 0, 0)], schema=json_schema
                ),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=min_version,
            firefox_max_version=max_version,
            feature_configs=[feature],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature
        )
        feature_value.value = json.dumps({"enabled": 1})
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "reference_branch": {
                    "feature_values": [
                        {
                            "value": [
                                f"1 is not of type 'boolean' at version {error_version}"
                                for error_version in error_versions
                            ],
                        }
                    ]
                }
            },
        )

    def test_validate_feature_versioned_localized_schema_errors(self):
        json_schema = json.dumps(
            {
                "type": "object",
                "properties": {
                    "enabled": {
                        "type": "boolean",
                    },
                },
                "additionalProperties": False,
            }
        )

        feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            slug="FEATURE",
            name="FEATURE",
            schemas=[
                NimbusVersionedSchemaFactory.build(version=None, schema=None),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(120, 0, 0)], schema=json_schema
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(121, 0, 0)], schema=json_schema
                ),
            ],
        )

        locale_en_us = LocaleFactory.create(code="en-US")
        locale_en_ca = LocaleFactory.create(code="en-CA")

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_122,
            feature_configs=[feature],
            locales=[locale_en_us, locale_en_ca],
            is_localized=True,
            localizations=json.dumps(
                {
                    "en-US": {"enabled-value": "true"},
                    "en-CA": {"enabled-value": "true"},
                }
            ),
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature
        )
        feature_value.value = json.dumps(
            {
                "enabled": {
                    "$l10n": {
                        "id": "enabled-value",
                        "text": "enabled",
                        "comment": "comment",
                    },
                }
            }
        )
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "reference_branch": {
                    "feature_values": [
                        {
                            "value": [
                                (
                                    "Schema validation errors occured during locale "
                                    "substitution for locale en-US at version 121.0.0"
                                ),
                                "'true' is not of type 'boolean' at version 121.0.0",
                                (
                                    "Schema validation errors occured during locale "
                                    "substitution for locale en-US at version 120.0.0"
                                ),
                                "'true' is not of type 'boolean' at version 120.0.0",
                                (
                                    "Schema validation errors occured during locale "
                                    "substitution for locale en-CA at version 121.0.0"
                                ),
                                "'true' is not of type 'boolean' at version 121.0.0",
                                (
                                    "Schema validation errors occured during locale "
                                    "substitution for locale en-CA at version 120.0.0"
                                ),
                                "'true' is not of type 'boolean' at version 120.0.0",
                            ]
                        }
                    ]
                }
            },
        )

    @parameterized.expand(
        [
            (
                NimbusExperiment.Version.FIREFOX_120,
                NimbusExperiment.Version.NO_VERSION,
                NimbusConstants.ERROR_FEATURE_CONFIG_UNSUPPORTED_IN_VERSIONS.format(
                    feature_config="FEATURE",
                    versions="121.0.0",
                ),
            ),
            (
                NimbusExperiment.Version.FIREFOX_121,
                NimbusExperiment.Version.FIREFOX_121,
                NimbusConstants.ERROR_FEATURE_CONFIG_UNSUPPORTED_IN_RANGE.format(
                    feature_config="FEATURE",
                ),
            ),
        ]
    )
    def test_fml_validate_feature_versioned_unsupported_versions_error(
        self,
        min_version,
        max_version,
        expected_error,
    ):
        application = NimbusExperiment.Application.FENIX

        feature = NimbusFeatureConfigFactory.create(
            application=application,
            slug="FEATURE",
            name="FEATURE",
            schemas=[
                NimbusVersionedSchemaFactory.build(version=None, schema=None),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(120, 0, 0)], schema=None
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(122, 0, 0)], schema=None
                ),
            ],
        )

        NimbusFeatureConfigFactory.create(
            application=application,
            schemas=[
                NimbusVersionedSchemaFactory.build(version=None, schema=None),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(120, 0, 0)], schema=None
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(121, 0, 0)], schema=None
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(122, 0, 0)], schema=None
                ),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            firefox_min_version=min_version,
            firefox_max_version=max_version,
            feature_configs=[feature],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertTrue(
            serializer.errors["reference_branch"]["feature_values"][0]["value"][
                0
            ].startswith(expected_error),
            serializer.errors,
        )

    def test_fml_validate_feature_versioned_truncated_range_fml_error(self):
        self.setup_get_fml_errors(
            [
                NimbusFmlErrorDataClass(
                    line=1,
                    col=0,
                    message="Incorrect value!",
                    highlight="enabled",
                ),
            ]
        )
        application = NimbusExperiment.Application.IOS
        min_version = NimbusExperiment.Version.FIREFOX_110
        max_version = NimbusExperiment.Version.NO_VERSION

        schema = json.dumps(
            {
                "type": "object",
                "properties": {
                    "enabled": {
                        "type": "boolean",
                    },
                },
                "additionalProperties": False,
            }
        )

        feature = NimbusFeatureConfigFactory.create(
            application=application,
            slug="FEATURE",
            name="FEATURE",
            schemas=[
                NimbusVersionedSchemaFactory.build(version=None, schema=None),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(120, 0, 0)],
                    schema=schema,
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(121, 0, 0)],
                    schema=schema,
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(122, 0, 0)],
                    schema=schema,
                ),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            firefox_min_version=min_version,
            firefox_max_version=max_version,
            feature_configs=[feature],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature,
        )
        feature_value.value = json.dumps({"enabled": 1})
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "reference_branch": {
                    "feature_values": [
                        {"value": ["In versions 120.0.0-122.0.0: Incorrect value!"]}
                    ]
                }
            },
            serializer.errors,
        )

    def test_fml_validate_feature_versioned_before_versioned_range_valid(self):
        feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.FENIX,
            slug="FEATURE",
            name="FEATURE",
            schemas=[
                NimbusVersionedSchemaFactory.build(
                    version=None,
                    schema=json.dumps(
                        {
                            "type": "object",
                            "properties": {"kind": {"const": "unversioned"}},
                            "additionalProperties": False,
                        }
                    ),
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[(120, 0, 0)],
                    schema=json.dumps(
                        {
                            "type": "object",
                            "properties": {"kind": {"const": "versioned"}},
                            "additionalProperties": False,
                        }
                    ),
                ),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_110,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_111,
            feature_configs=[feature],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature
        )
        feature_value.value = json.dumps({"kind": "unversioned"})
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_fml_validate_feature_versioned_fml_error(self):
        fml_errors = [
            NimbusFmlErrorDataClass(
                line=2,
                col=0,
                message="Incorrect value",
                highlight="enabled",
            ),
            NimbusFmlErrorDataClass(
                line=0,
                col=1,
                message="Incorrect value again",
                highlight="enabled",
            ),
        ]
        self.setup_get_fml_errors(fml_errors)

        versions = [(120, 0, 0), (121, 0, 0)]

        schema = json.dumps(
            {
                "type": "object",
                "properties": {
                    "enabled": {
                        "type": "boolean",
                    },
                },
                "additionalProperties": False,
            }
        )

        feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.FENIX,
            slug="FEATURE",
            name="FEATURE",
            schemas=[
                NimbusVersionedSchemaFactory.build(version=None, schema=None),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[versions[0]], schema=schema
                ),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[versions[1]], schema=schema
                ),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_122,
            feature_configs=[feature],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature
        )
        feature_value.value = json.dumps({"enabled": 123})
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            set(serializer.errors["reference_branch"]["feature_values"][0]["value"]),
            {
                "In versions 120.0.0-121.0.0: Incorrect value",
                "In versions 120.0.0-121.0.0: Incorrect value again",
            },
            serializer.errors,
        )

    def test_fml_validate_feature_versioned_range_treatment_branch_fml_errors(self):
        fml_errors = [
            NimbusFmlErrorDataClass(
                line=2,
                col=10,
                message="Incorrect value in the treatment branch!",
                highlight="disabled",
            ),
        ]
        self.setup_get_fml_errors(fml_errors)

        versions = [(120, 0, 0)]
        feature = "FEATURE"
        expected_errors = [
            NimbusExperiment.ERROR_FEATURE_CONFIG_UNSUPPORTED_IN_RANGE.format(
                feature_config=feature,
            )
        ]

        schema = json.dumps(
            {
                "type": "object",
                "properties": {
                    "enabled": {
                        "type": "boolean",
                    },
                },
                "additionalProperties": False,
            }
        )

        feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.FENIX,
            slug="FEATURE",
            name=feature,
            schemas=[
                NimbusVersionedSchemaFactory.build(version=None, schema=None),
                NimbusVersionedSchemaFactory.build(
                    version=self.versions[versions[0]], schema=schema
                ),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_121,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_121,
            feature_configs=[feature],
        )

        treatment_feature_value = experiment.treatment_branches[0].feature_values.get()
        treatment_feature_value.value = json.dumps({"bang": {"bong": "boom"}})
        treatment_feature_value.save()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature
        )
        feature_value.value = json.dumps({"enabled": 123})
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn(
            expected_errors[0],
            serializer.errors["treatment_branches"][0]["feature_values"][0]["value"][0],
        )

    def test_fml_validate_feature_versioned_unbounded_range_valid(self):
        self.setup_fml_no_errors()

        feature = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.FENIX,
            slug="FEATURE",
            name="FEATURE",
            schemas=[
                NimbusVersionedSchemaFactory.build(version=None, schema=None),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            firefox_max_version=NimbusExperiment.Version.NO_VERSION,
            feature_configs=[feature],
        )

        for branch in experiment.treatment_branches:
            branch.delete()

        feature_value = experiment.reference_branch.feature_values.get(
            feature_config=feature
        )
        feature_value.value = json.dumps({"enabled": 123})
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid())
        self.assertEqual(serializer.errors, {})

    @parameterized.expand(
        [
            (False, False),
            (True, True),
        ]
    )
    def test_validate_targeting_configs_unknown_field_is_error_or_warning(
        self,
        warn_feature_schema,
        expected_valid,
    ):
        NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.build(version=self.versions[(120, 0, 0)]),
                NimbusVersionedSchemaFactory.build(version=self.versions[(121, 0, 0)]),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_121,
            targeting_config_slug=NimbusExperiment.TargetingConfig.ATTRIBUTION_MEDIUM_EMAIL,
            warn_feature_schema=warn_feature_schema,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        with patch(
            "experimenter.experiments.api.v5.serializers.extract_targeting_fields",
            return_value={"knownField", "unknownField"},
        ):
            self.assertEqual(serializer.is_valid(), expected_valid, serializer.errors)

        if expected_valid:
            self.assertEqual(len(serializer.warnings["targeting_config_slug"]), 1)
            self.assertIn("unknownField", serializer.warnings["targeting_config_slug"][0])
        else:
            self.assertEqual(len(serializer.errors["targeting_config_slug"]), 1)
            self.assertIn("unknownField", serializer.errors["targeting_config_slug"][0])

    @parameterized.expand(
        [
            # min == max
            (NimbusExperiment.Version.FIREFOX_120, NimbusExperiment.Version.FIREFOX_120),
            (NimbusExperiment.Version.FIREFOX_121, NimbusExperiment.Version.FIREFOX_121),
            (NimbusExperiment.Version.FIREFOX_122, NimbusExperiment.Version.FIREFOX_122),
            # min <= max (bounded)
            (NimbusExperiment.Version.FIREFOX_120, NimbusExperiment.Version.FIREFOX_121),
            (NimbusExperiment.Version.FIREFOX_120, NimbusExperiment.Version.FIREFOX_122),
            (NimbusExperiment.Version.FIREFOX_121, NimbusExperiment.Version.FIREFOX_122),
            # min <= max (unbounded)
            (NimbusExperiment.Version.FIREFOX_120, NimbusExperiment.Version.NO_VERSION),
            (NimbusExperiment.Version.FIREFOX_121, NimbusExperiment.Version.NO_VERSION),
            (NimbusExperiment.Version.FIREFOX_122, NimbusExperiment.Version.NO_VERSION),
        ]
    )
    def test_validate_targeting_configs_valid_version_ranges(
        self,
        min_version,
        max_version,
    ):
        NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.build(version=self.versions[(120, 0, 0)]),
                NimbusVersionedSchemaFactory.build(version=self.versions[(121, 0, 0)]),
                NimbusVersionedSchemaFactory.build(version=self.versions[(122, 0, 0)]),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            firefox_min_version=min_version,
            firefox_max_version=max_version,
            targeting_config_slug=NimbusExperiment.TargetingConfig.ATTRIBUTION_MEDIUM_EMAIL,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        with (
            patch(
                "experimenter.experiments.api.v5.serializers.extract_targeting_fields",
                return_value={"knownField"},
            ),
        ):
            self.assertTrue(serializer.is_valid(), serializer.errors)

        self.assertEqual(serializer.warnings, {})

    def test_validate_targeting_configs_assume_unversioned_uses_unversioned_context(self):
        NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.build(version=self.versions[(120, 0, 0)]),
                NimbusVersionedSchemaFactory.build(version=self.versions[(121, 0, 0)]),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.NIGHTLY],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_119,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_119,
            targeting_config_slug=NimbusExperiment.TargetingConfig.ATTRIBUTION_MEDIUM_EMAIL,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        with patch(
            "experimenter.experiments.api.v5.serializers.extract_targeting_fields",
            return_value={"knownField"},
        ):
            self.assertTrue(serializer.is_valid(), serializer.errors)

        self.assertEqual(serializer.warnings, {})

    @parameterized.expand(
        [
            (
                NimbusExperiment.Application.DESKTOP,
                NimbusExperiment.TargetingConfig.ATTRIBUTION_MEDIUM_EMAIL,
                {"knownField", "newtabAddonVersion", "defaultProfile", "userId"},
            ),
            (
                NimbusExperiment.Application.FENIX,
                NimbusExperiment.TargetingConfig.MOBILE_FIRST_RUN,
                {
                    "knownField",
                    "nimbus_id",
                    "isFirstRun",
                    "is_large_device",
                    "number_of_app_launches",
                },
            ),
            (
                NimbusExperiment.Application.IOS,
                NimbusExperiment.TargetingConfig.MOBILE_FIRST_RUN,
                {"knownField", "current_date", "nimbus_id"},
            ),
        ]
    )
    def test_validate_targeting_config_uses_preserved_targeting_keys(
        self, app, targeting_config, extracted_fields
    ):
        NimbusFeatureConfigFactory.create(
            application=app,
            schemas=[
                NimbusVersionedSchemaFactory.build(version=self.versions[(120, 0, 0)]),
                NimbusVersionedSchemaFactory.build(version=self.versions[(121, 0, 0)]),
            ],
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=app,
            channels=(
                [NimbusExperiment.Channel.NIGHTLY]
                if app == NimbusExperiment.Application.DESKTOP
                else []
            ),
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            firefox_max_version=NimbusExperiment.Version.FIREFOX_121,
            targeting_config_slug=targeting_config,
            is_sticky=True,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(experiment, context={"user": self.user}).data,
            context={"user": self.user},
        )

        with patch(
            "experimenter.experiments.api.v5.serializers.extract_targeting_fields",
            return_value=extracted_fields,
        ):
            self.assertTrue(serializer.is_valid(), serializer.errors)

        self.assertEqual(serializer.warnings, {})


class TestNimbusReviewSerializerMultiFeature(MockFmlErrorMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = UserFactory()
        self.feature_without_schema = NimbusFeatureConfigFactory.create(
            slug="feature_without_schema",
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.build(
                    version=None,
                    schema=None,
                )
            ],
        )
        self.feature_with_schema = NimbusFeatureConfigFactory.create(
            slug="feature_with_schema",
            application=NimbusExperiment.Application.DESKTOP,
            schemas=[
                NimbusVersionedSchemaFactory.build(
                    version=None,
                    schema=BASIC_JSON_SCHEMA,
                )
            ],
        )
        self.setup_fml_no_errors()

    def test_feature_configs_application_mismatches_error(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.FENIX,
            channel=NimbusExperiment.Channel.RELEASE,
            feature_configs=[
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.FENIX,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=None,
                        )
                    ],
                ),
                NimbusFeatureConfigFactory.create(
                    application=NimbusExperiment.Application.IOS,
                    schemas=[
                        NimbusVersionedSchemaFactory.build(
                            version=None,
                            schema=None,
                        )
                    ],
                ),
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors["feature_configs"],
            [
                (
                    "Feature Config application ios does not "
                    "match experiment application fenix."
                )
            ],
        )

    def test_feature_configs_missing_feature_config(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.FENIX,
            feature_configs=[],
            is_sticky=True,
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors["feature_configs"],
            [
                "You must select a feature configuration from the drop down.",
            ],
        )

    def test_feature_configs_reference_bad_json_value(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            feature_configs=[
                self.feature_without_schema,
                self.feature_with_schema,
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_95,
        )

        reference_feature_value = experiment.reference_branch.feature_values.get(
            feature_config=self.feature_with_schema
        )
        reference_feature_value.value = """\
            {"directMigrateSingleProfile: true
        """.strip()
        reference_feature_value.save()

        treatment_branch_value = experiment.treatment_branches[0].feature_values.get(
            feature_config=self.feature_with_schema
        )
        treatment_branch_value.value = """\
            {"directMigrateSingleProfile": true}
        """.strip()
        treatment_branch_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(len(serializer.errors), 1)
        self.assertIn(
            "Unterminated string",
            serializer.errors["reference_branch"]["feature_values"][1]["value"][0],
        )

    def test_feature_configs_treatment_bad_json_value(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            feature_configs=[
                self.feature_without_schema,
                self.feature_with_schema,
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_95,
        )

        reference_feature_value = experiment.reference_branch.feature_values.get(
            feature_config=self.feature_with_schema
        )
        reference_feature_value.value = """\
            {"directMigrateSingleProfile": true}
        """.strip()
        reference_feature_value.save()

        treatment_branch_value = experiment.treatment_branches[0].feature_values.get(
            feature_config=self.feature_with_schema
        )
        treatment_branch_value.value = """\
            {"directMigrateSingleProfile: true}
        """.strip()
        treatment_branch_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(len(serializer.errors), 1, serializer.errors)
        self.assertIn(
            "Unterminated string",
            serializer.errors["treatment_branches"][0]["feature_values"][1]["value"][0],
        )

    def test_feature_configs_reference_value_schema_error(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            feature_configs=[
                self.feature_without_schema,
                self.feature_with_schema,
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        reference_feature_value = experiment.reference_branch.feature_values.get(
            feature_config=self.feature_with_schema
        )
        reference_feature_value.value = """\
            {"DDirectMigrateSingleProfile": true}
        """.strip()
        reference_feature_value.save()

        treatment_feature_value = experiment.treatment_branches[0].feature_values.get(
            feature_config=self.feature_with_schema
        )
        treatment_feature_value.value = """\
            {"directMigrateSingleProfile": true}
        """.strip()
        treatment_feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(len(serializer.errors), 1)
        self.assertTrue(
            serializer.errors["reference_branch"]["feature_values"][1]["value"][
                0
            ].startswith("Additional properties are not allowed"),
            serializer.errors,
        )

    def test_feature_configs_treatment_value_schema_error(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            feature_configs=[
                self.feature_without_schema,
                self.feature_with_schema,
            ],
            is_sticky=True,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )
        reference_feature_value = experiment.reference_branch.feature_values.get(
            feature_config=self.feature_with_schema
        )
        reference_feature_value.value = """\
            {"directMigrateSingleProfile": true}
        """.strip()
        reference_feature_value.save()

        treatment_feature_value = experiment.treatment_branches[0].feature_values.get(
            feature_config=self.feature_with_schema
        )
        treatment_feature_value.value = """\
            {"DDirectMigrateSingleProfile": true}
        """.strip()
        treatment_feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertFalse(serializer.is_valid())
        self.assertEqual(len(serializer.errors), 1)
        self.assertTrue(
            serializer.errors["treatment_branches"][0]["feature_values"][1]["value"][
                0
            ].startswith("Additional properties are not allowed"),
            serializer.errors,
        )

    def test_feature_configs_no_errors(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            warn_feature_schema=False,
            feature_configs=[
                self.feature_without_schema,
                self.feature_with_schema,
            ],
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )
        reference_feature_value = experiment.reference_branch.feature_values.get(
            feature_config=self.feature_with_schema
        )
        reference_feature_value.value = """\
            {"directMigrateSingleProfile": false}
        """.strip()
        reference_feature_value.save()

        treatment_feature_value = experiment.treatment_branches[0].feature_values.get(
            feature_config=self.feature_with_schema
        )
        treatment_feature_value.value = """\
            {"directMigrateSingleProfile": true}
        """.strip()
        treatment_feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_feature_configs_value_schema_warn(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            warn_feature_schema=True,
            feature_configs=[
                self.feature_without_schema,
                self.feature_with_schema,
            ],
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        reference_feature_value = experiment.reference_branch.feature_values.get(
            feature_config=self.feature_with_schema
        )
        reference_feature_value.value = """\
            {"directMigrateSingleProfile": true, "DDirectMigrateSingleProfile": true}
        """.strip()
        reference_feature_value.save()

        treatment_feature_value = experiment.treatment_branches[0].feature_values.get(
            feature_config=self.feature_with_schema
        )
        treatment_feature_value.value = """\
            {"directMigrateSingleProfile": true, "DDirectMigrateSingleProfile": true}
        """.strip()
        treatment_feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertTrue(
            serializer.warnings["reference_branch"]["feature_values"][1]["value"][
                0
            ].startswith("Additional properties are not allowed"),
            serializer.warnings,
        )
        self.assertTrue(
            serializer.warnings["treatment_branches"][0]["feature_values"][1]["value"][
                0
            ].startswith("Additional properties are not allowed"),
            serializer.warnings,
        )

    def test_feature_configs_no_warnings(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            status=NimbusExperiment.Status.DRAFT,
            application=NimbusExperiment.Application.DESKTOP,
            channel=NimbusExperiment.Channel.NO_CHANNEL,
            channels=[NimbusExperiment.Channel.RELEASE],
            warn_feature_schema=True,
            feature_configs=[
                self.feature_without_schema,
                self.feature_with_schema,
            ],
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )
        reference_feature_value = experiment.reference_branch.feature_values.get(
            feature_config=self.feature_with_schema
        )
        reference_feature_value.value = """\
            {"directMigrateSingleProfile": false}
        """.strip()
        reference_feature_value.save()

        treatment_feature_value = experiment.treatment_branches[0].feature_values.get(
            feature_config=self.feature_with_schema
        )
        treatment_feature_value.value = """\
            {"directMigrateSingleProfile": true}
        """.strip()
        treatment_feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn("reference_branch", serializer.warnings)
        self.assertNotIn("treatment_branch", serializer.warnings)

    def test_localized_valid(self):
        locale_en_us = LocaleFactory.create(code="en-US")
        locale_en_ca = LocaleFactory.create(code="en-CA")
        locale_fr = LocaleFactory.create(code="fr")

        feature_a = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP
        )
        feature_b = NimbusFeatureConfigFactory.create(
            application=NimbusExperiment.Application.DESKTOP
        )

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            locales=[locale_en_us, locale_en_ca, locale_fr],
            is_localized=True,
            localizations=TEST_LOCALIZATIONS,
            is_sticky=True,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_113,
            feature_configs=[feature_a, feature_b],
        )
        for branch in experiment.treatment_branches:
            branch.delete()

        feature_a_value = experiment.reference_branch.feature_values.get(
            feature_config=feature_a
        )
        feature_a_value.value = json.dumps(
            {
                "foo": {
                    "$l10n": {
                        "id": "foo-string",
                        "text": "foo text",
                        "comment": "foo comment",
                    }
                },
            }
        )
        feature_a_value.save()

        feature_b_value = experiment.reference_branch.feature_values.get(
            feature_config=feature_b
        )
        feature_b_value.value = json.dumps(
            {
                "bar": {
                    "$l10n": {
                        "id": "bar-string",
                        "text": "bar text",
                        "comment": "bar comment",
                    }
                },
            }
        )
        feature_b_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
            partial=True,
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    @parameterized.expand(
        product(
            list(NimbusExperiment.Application),
            (
                NimbusExperiment.Version.NO_VERSION,
                NimbusExperiment.Version.FIREFOX_95,
                NimbusExperiment.Version.FIREFOX_106,
            ),
        )
    )
    def test_minimum_version(self, application, firefox_min_version):
        valid_version = NimbusExperiment.Version.parse(
            firefox_min_version
        ) >= NimbusExperiment.Version.parse(
            NimbusExperiment.MIN_REQUIRED_VERSION
        ) or NimbusExperiment.Application.is_web(application)

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            firefox_min_version=firefox_min_version,
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
            partial=True,
        )

        self.assertEqual(
            serializer.is_valid(),
            valid_version,
            serializer.errors if valid_version else "Experiment is invalid",
        )

        if not valid_version:
            self.assertEqual(
                serializer.errors,
                {
                    "firefox_min_version": [
                        NimbusExperiment.ERROR_FIREFOX_VERSION_MIN_SUPPORTED
                    ],
                },
            )

    @parameterized.expand(
        [
            (
                {
                    "toplevel": 1.2,
                },
            ),
            (
                {
                    "nested_list": [{"nested_value": 1.2}],
                },
            ),
            (
                {
                    "nested_dict": {"list": [1.2]},
                },
            ),
        ]
    )
    def test_feature_value_with_float_is_invalid(self, value):
        application = NimbusExperiment.Application.DESKTOP
        feature = NimbusFeatureConfigFactory.create(
            application=application,
            schemas=[
                NimbusVersionedSchemaFactory.build(
                    version=None,
                    schema=None,
                )
            ],
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_106,
        )
        feature_value = experiment.reference_branch.feature_values.get()
        feature_value.value = json.dumps(value)
        feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
            partial=True,
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn(
            NimbusExperiment.ERROR_NO_FLOATS_IN_FEATURE_VALUE,
            serializer.errors["reference_branch"]["feature_values"][0]["value"],
        )

    @parameterized.expand(
        [
            (20, True),
            (21, False),
        ]
    )
    def test_multifeature_max_features(self, feature_count, expected_valid):
        application = NimbusExperiment.Application.DESKTOP
        features = [
            NimbusFeatureConfigFactory(application=application)
            for _ in range(feature_count)
        ]

        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=features,
            firefox_min_version=NimbusExperiment.MIN_REQUIRED_VERSION,
        )

        for fv in experiment.reference_branch.feature_values.all():
            fv.value = "{}"
            fv.save()

        experiment.branches.exclude(id=experiment.reference_branch.id).delete()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
            partial=True,
        )

        if expected_valid:
            self.assertTrue(serializer.is_valid(), serializer.errors)
        else:
            self.assertFalse(serializer.is_valid())
            self.assertEqual(
                serializer.errors,
                {
                    "feature_configs": [
                        NimbusExperiment.ERROR_MULTIFEATURE_TOO_MANY_FEATURES
                    ]
                },
            )

    @parameterized.expand(
        [
            ({"feature-1": "bogus-collection"},),
            (
                {
                    "feature-1": "bogus-collection",
                    "feature-2": "bogus-collection",
                },
            ),
        ]
    )
    def test_validate_feature_configs_alternate_collection(
        self, kinto_collections_by_feature_id
    ):
        with patch.object(
            experimenter.experiments.constants.APPLICATION_CONFIG_DESKTOP,
            "kinto_collections_by_feature_id",
            kinto_collections_by_feature_id,
        ):
            experiment = NimbusExperimentFactory.create_with_lifecycle(
                NimbusExperimentFactory.Lifecycles.CREATED,
                firefox_min_version=NimbusExperiment.Version.FIREFOX_106,
                feature_configs=[
                    NimbusFeatureConfigFactory.create(
                        name="feature-1",
                        slug="feature-1",
                        application=NimbusExperiment.Application.DESKTOP,
                    ),
                ],
            )

            serializer = NimbusReviewSerializer(
                experiment,
                data=NimbusReviewSerializer(
                    experiment,
                    context={"user": self.user},
                ).data,
                context={"user": self.user},
            )

            self.assertTrue(serializer.is_valid(), serializer.errors)

    @parameterized.expand(
        [
            ({"feature-1": "collection-1"},),
            ({"feature-1": "collection-1", "feature-2": "collection-2"},),
        ]
    )
    def test_validate_feature_configs_multiple_alternate_collections(
        self, kinto_collections_by_feature_id
    ):
        default_collection = experimenter.experiments.constants.APPLICATION_CONFIG_DESKTOP.default_kinto_collection  # noqa: E501

        with patch.object(
            experimenter.experiments.constants.APPLICATION_CONFIG_DESKTOP,
            "kinto_collections_by_feature_id",
            kinto_collections_by_feature_id,
        ):
            experiment = NimbusExperimentFactory.create_with_lifecycle(
                NimbusExperimentFactory.Lifecycles.CREATED,
                firefox_min_version=NimbusExperiment.Version.FIREFOX_106,
                feature_configs=[
                    NimbusFeatureConfigFactory.create(
                        name=slug,
                        slug=slug,
                        application=NimbusExperiment.Application.DESKTOP,
                    )
                    for slug in ("feature-1", "feature-2")
                ],
            )

            serializer = NimbusReviewSerializer(
                experiment,
                data=NimbusReviewSerializer(
                    experiment,
                    context={"user": self.user},
                ).data,
                context={"user": self.user},
            )

            self.assertFalse(serializer.is_valid())
            self.assertEqual(
                serializer.errors,
                {
                    "feature_configs": [
                        NimbusConstants.ERROR_INCOMPATIBLE_FEATURES,
                        NimbusConstants.ERROR_FEATURE_TARGET_COLLECTION.format(
                            feature_id="feature-1",
                            collection="collection-1",
                        ),
                        NimbusConstants.ERROR_FEATURE_TARGET_COLLECTION.format(
                            feature_id="feature-2",
                            collection=kinto_collections_by_feature_id.get(
                                "feature-2", default_collection
                            ),
                        ),
                    ]
                },
            )

    def test_feature_values_with_different_variables_is_invalid(self):
        application = NimbusExperiment.Application.DESKTOP
        feature = NimbusFeatureConfigFactory.create(
            application=application,
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_106,
            warn_feature_schema=False,
        )
        feature_value = experiment.reference_branch.feature_values.get()
        feature_value.value = json.dumps({"a": "x", "b": "y"})
        feature_value.save()

        treatment_feature_value = experiment.treatment_branches[0].feature_values.get()
        treatment_feature_value.value = json.dumps({"b": "y", "c": "z"})
        treatment_feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
            partial=True,
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn(
            NimbusConstants.ERROR_FEATURE_VALUE_DIFFERENT_VARIABLES.format(variables="c"),
            serializer.errors["reference_branch"]["feature_values"][0]["value"],
        )
        self.assertIn(
            NimbusConstants.ERROR_FEATURE_VALUE_DIFFERENT_VARIABLES.format(variables="a"),
            serializer.errors["treatment_branches"][0]["feature_values"][0]["value"],
        )

    def test_feature_values_with_different_variables_external_schema_is_valid(self):
        application = NimbusExperiment.Application.DESKTOP
        feature = NimbusFeatureConfigFactory.create(
            application=application,
        )
        feature.schemas.update(has_remote_schema=True)
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_106,
            warn_feature_schema=False,
        )
        feature_value = experiment.reference_branch.feature_values.get()
        feature_value.value = json.dumps({"a": "x", "b": "y"})
        feature_value.save()

        treatment_feature_value = experiment.treatment_branches[0].feature_values.get()
        treatment_feature_value.value = json.dumps({"b": "y", "c": "z"})
        treatment_feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
            partial=True,
        )

        self.assertTrue(serializer.is_valid())

    def test_feature_values_with_different_variables_warns(self):
        application = NimbusExperiment.Application.DESKTOP
        feature = NimbusFeatureConfigFactory.create(
            application=application,
        )
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            feature_configs=[feature],
            firefox_min_version=NimbusExperiment.Version.FIREFOX_106,
            warn_feature_schema=True,
        )
        feature_value = experiment.reference_branch.feature_values.get()
        feature_value.value = json.dumps({"a": "x", "b": "y"})
        feature_value.save()

        treatment_feature_value = experiment.treatment_branches[0].feature_values.get()
        treatment_feature_value.value = json.dumps({"b": "y", "c": "z"})
        treatment_feature_value.save()

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
            partial=True,
        )

        self.assertTrue(serializer.is_valid())
        self.assertIn(
            NimbusConstants.ERROR_FEATURE_VALUE_DIFFERENT_VARIABLES.format(variables="c"),
            serializer.warnings["reference_branch"]["feature_values"][0]["value"],
        )
        self.assertIn(
            NimbusConstants.ERROR_FEATURE_VALUE_DIFFERENT_VARIABLES.format(variables="a"),
            serializer.warnings["treatment_branches"][0]["feature_values"][0]["value"],
        )

    @parameterized.expand(
        [
            (application,)
            for application in NimbusExperiment.Application
            if application != NimbusExperiment.Application.DESKTOP
        ]
    )
    def test_allows_empty_channels(self, application):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=application,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_106,
            targeting_config_slug=NimbusExperiment.TargetingConfig.NO_TARGETING,
            channel=NimbusExperiment.Channel.NIGHTLY,
            channels=[],
        )

        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_risk_ai_requires_firefox_148_desktop(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_147,
            risk_ai=True,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "firefox_min_version": [
                    NimbusConstants.ERROR_FIREFOX_VERSION_MIN_148_FOR_AI_RISK
                ],
            },
        )

    def test_risk_ai_accepts_firefox_148_desktop(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_148,
            risk_ai=True,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_risk_ai_false_allows_any_version(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.DESKTOP,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_120,
            risk_ai=False,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_risk_ai_requires_firefox_151_mobile(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_150,
            risk_ai=True,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertFalse(serializer.is_valid())
        self.assertEqual(
            serializer.errors,
            {
                "firefox_min_version": [
                    NimbusConstants.ERROR_FIREFOX_VERSION_MIN_151_FOR_AI_RISK_MOBILE
                ],
            },
        )

    def test_risk_ai_accepts_firefox_151_mobile(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.FENIX,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_151,
            risk_ai=True,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_risk_ai_accepts_firefox_151_ios(self):
        experiment = NimbusExperimentFactory.create_with_lifecycle(
            NimbusExperimentFactory.Lifecycles.CREATED,
            application=NimbusExperiment.Application.IOS,
            firefox_min_version=NimbusExperiment.Version.FIREFOX_151,
            risk_ai=True,
        )
        serializer = NimbusReviewSerializer(
            experiment,
            data=NimbusReviewSerializer(
                experiment,
                context={"user": self.user},
            ).data,
            context={"user": self.user},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
