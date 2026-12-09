from django.test import TestCase
from parameterized import parameterized

from experimenter.experiments.jexl_to_sql import (
    FENIX_APP,
    IOS_APP,
    JEXL_TO_BQ_COLUMN,
    KNOWN_UNTRANSLATABLE,
    ensure_bool_sql,
    jexl_to_sql,
)
from experimenter.targeting.constants import (
    FIRST_RUN_WINDOWS_1903_NEWER,
    FX95_DESKTOP_USERS,
    IOS_EXISTING_USERS,
    MOBILE_NEW_USER,
    MOBILE_RECENTLY_UPDATED,
    NO_ENTERPRISE_MAC_WINDOWS_ONLY,
    WIN11_ONLY,
)


def _ctx(key, cast=None):
    """Mirror of jexl_to_sql._ctx — every mobile attribute reads out of `context`."""
    expr = f"JSON_VALUE(context, '$.{key}')"
    return f"CAST({expr} AS {cast})" if cast else expr


_M_LOCALE = _ctx("locale")
_M_LANGUAGE = _ctx("language")
_M_REGION = f"COALESCE({_ctx('region')}, normalized_country_code)"
_M_APP_VERSION = _ctx("app_version")
_M_FIRST_RUN = _ctx("is_first_run", "BOOL")
_M_DAYS_INSTALL = _ctx("days_since_install", "INT64")
_M_DAYS_UPDATE = _ctx("days_since_update", "INT64")
_M_SDK = _ctx("android_sdk_version", "INT64")
_M_DEVICE_MANUF = _ctx("device_manufacturer")
_M_DEVICE_MODEL = _ctx("device_model")
_M_UTM_SOURCE = _ctx("install_referrer_response_utm_source")
_M_EVENT_QUERY = _ctx("event_query_values.days_opened_in_last_28", "INT64")
_M_DEFAULT_BROWSER = _ctx("is_default_browser", "BOOL")
_M_PHONE = _ctx("is_phone", "BOOL")
_M_ADDON_UBLOCK = (
    "('uBlock0@raymondhill.net' IN UNNEST(JSON_VALUE_ARRAY(context, '$.addon_ids')))"
)

_OS = "metrics.object.nimbus_targeting_context_os"
_BS = "metrics.object.nimbus_targeting_context_browser_settings"
_HP = "metrics.object.nimbus_targeting_context_home_page_settings"
_AI = "metrics.object.nimbus_targeting_context_addons_info"
_AD = "metrics.object.nimbus_targeting_context_attribution_data"
_PREF = "metrics.object.nimbus_targeting_environment_pref_values"
_USER_PREFS = "metrics.object.nimbus_targeting_environment_user_set_prefs"
_UMA = "metrics.object.nimbus_targeting_context_user_monthly_activity"
_FF = "metrics.quantity.nimbus_targeting_context_firefox_version"
_EM = "metrics.object.nimbus_targeting_context_enrollments_map"
_AE = "metrics.object.nimbus_targeting_context_active_experiments"
_AR = "metrics.object.nimbus_targeting_context_active_rollouts"


class TestJEXLToSQL(TestCase):
    @parameterized.expand(
        [
            ("locale", "locale", "metrics.string.nimbus_targeting_context_locale"),
            ("region", "region", "metrics.string.nimbus_targeting_context_region"),
            (
                "is_first_startup",
                "isFirstStartup",
                "metrics.boolean.nimbus_targeting_context_is_first_startup",
            ),
            (
                "is_default_browser",
                "isDefaultBrowser",
                "metrics.boolean.nimbus_targeting_context_is_default_browser",
            ),
            (
                "is_fx_a_signed_in",
                "isFxASignedIn",
                "metrics.boolean.nimbus_targeting_context_is_fx_a_signed_in",
            ),
            (
                "firefox_version",
                "firefoxVersion",
                "metrics.quantity.nimbus_targeting_context_firefox_version",
            ),
            (
                "memory_mb",
                "memoryMb",
                "metrics.quantity.nimbus_targeting_context_memory_mb",
            ),
            (
                "memory_MB_alias",
                "memoryMB",
                "metrics.quantity.nimbus_targeting_context_memory_mb",
            ),
            (
                "allowed_notification_origins",
                "allowedNotificationOrigins",
                "metrics.quantity.nimbus_targeting_context_allowed_notification_origins",
            ),
            (
                "profile_last_use",
                "profileLastUse",
                "metrics.quantity.nimbus_targeting_context_profile_last_use",
            ),
            (
                "previous_session_end",
                "previousSessionEnd",
                "metrics.quantity.nimbus_targeting_context_previous_session_end",
            ),
            (
                "os_is_mac",
                "os.isMac",
                f"CAST(JSON_VALUE({_OS}, '$.isMac') AS BOOL)",
            ),
            (
                "os_is_linux",
                "os.isLinux",
                f"CAST(JSON_VALUE({_OS}, '$.isLinux') AS BOOL)",
            ),
            (
                "homepage_is_default",
                "homePageSettings.isDefault",
                f"CAST(JSON_VALUE({_HP}, '$.isDefault') AS BOOL)",
            ),
            (
                "homepage_is_custom_url",
                "homePageSettings.isCustomUrl",
                f"CAST(JSON_VALUE({_HP}, '$.isCustomUrl') AS BOOL)",
            ),
            (
                "addons_has_installed",
                "addonsInfo.hasInstalledAddons",
                f"CAST(JSON_VALUE({_AI}, '$.hasInstalledAddons') AS BOOL)",
            ),
            (
                "attribution_medium",
                "attributionData.medium",
                f"JSON_VALUE({_AD}, '$.medium')",
            ),
            (
                "browser_channel",
                "browserSettings.update.channel",
                f"JSON_VALUE({_BS}, '$.update.channel')",
            ),
        ]
    )
    def test_attribute_translates_to_column(self, _name, jexl, expected_sql):
        result = jexl_to_sql(jexl)
        self.assertEqual(result.sql, expected_sql)
        self.assertEqual(result.warnings, [])

    @parameterized.expand(
        [
            (
                "defaultPDFHandler.knownBrowser",
                "metrics.object.nimbus_targeting_context_default_pdf_handler",
                "knownBrowser",
            ),
            (
                "defaultPDFHandler.registered",
                "metrics.object.nimbus_targeting_context_default_pdf_handler",
                "registered",
            ),
            (
                "isDefaultHandler.pdf",
                "metrics.object.nimbus_targeting_context_is_default_handler",
                "pdf",
            ),
            (
                "isDefaultHandler.html",
                "metrics.object.nimbus_targeting_context_is_default_handler",
                "html",
            ),
        ]
    )
    def test_default_handler_boolean_subfields(self, attribute, column, field):
        sql = f"CAST(JSON_VALUE({column}, '$.{field}') AS BOOL)"
        for expression, expected_sql in [
            (attribute, sql),
            (f"{attribute} == true", f"{sql} = TRUE"),
            (f"{attribute} == false", f"{sql} = FALSE"),
            (f"!{attribute}", f"NOT ({sql})"),
            (
                f"{attribute} && region == 'US'",
                f"({sql} AND metrics.string.nimbus_targeting_context_region = 'US')",
            ),
        ]:
            with self.subTest(expression=expression):
                result = jexl_to_sql(expression)
                self.assertEqual(result.sql, expected_sql)
                self.assertEqual(result.warnings, [])

    @parameterized.expand(
        [
            ("pdf", "isDefaultHandler", "pdf"),
            ("known_browser", "defaultPDFHandler", "knownBrowser"),
        ]
    )
    def test_null_guarded_object_reads_like_the_plain_path(self, _name, obj, field):
        guarded = jexl_to_sql(f"!({obj} || {{}}).{field}")
        plain = jexl_to_sql(f"!{obj}.{field}")
        self.assertEqual(guarded.sql, plain.sql)
        self.assertEqual(guarded.warnings, [])

    def test_null_guard_on_a_non_empty_fallback_is_not_unwrapped(self):
        result = jexl_to_sql("(isDefaultHandler || {pdf: true}).pdf")
        self.assertIsNone(result.sql)

    @parameterized.expand(
        [
            (
                "locale_eq",
                'locale == "en-US"',
                "metrics.string.nimbus_targeting_context_locale = 'en-US'",
            ),
            (
                "locale_in_array",
                'locale in ["en-US", "en-CA"]',
                "(metrics.string.nimbus_targeting_context_locale IN ('en-US', 'en-CA'))",
            ),
            (
                "firefox_version_gte",
                "firefoxVersion >= 120",
                f"{_FF} >= 120",
            ),
            (
                "bool_true",
                "isFirstStartup == true",
                "metrics.boolean.nimbus_targeting_context_is_first_startup = TRUE",
            ),
            (
                "bool_false",
                "isFirstStartup == false",
                "metrics.boolean.nimbus_targeting_context_is_first_startup = FALSE",
            ),
            (
                "null_check",
                "isFxASignedIn != null",
                "metrics.boolean.nimbus_targeting_context_is_fx_a_signed_in IS NOT NULL",
            ),
            (
                "pref_value_eq_bool_false",
                "'browser.newtabpage.enabled'|preferenceValue == false",
                f"JSON_VALUE({_PREF}, '$.browser__newtabpage__enabled') = 'false'",
            ),
            (
                "pref_value_eq_bool_true",
                "'browser.profiles.created'|preferenceValue == true",
                f"JSON_VALUE({_PREF}, '$.browser__profiles__created') = 'true'",
            ),
            (
                # The recorder maps - to _ as well as . to __, so a hyphenated
                # pref looked up under its raw name matches nobody.
                "pref_value_hyphenated_name",
                "'browser.newtabpage.activity-stream.feeds.topsites'|preferenceValue",
                (
                    f"JSON_VALUE({_PREF},"
                    " '$.browser__newtabpage__activity_stream__feeds__topsites')"
                ),
            ),
            (
                "pref_value_hyphen_only",
                "'nimbus.qa.pref-1'|preferenceValue == 'x'",
                f"JSON_VALUE({_PREF}, '$.nimbus__qa__pref_1') = 'x'",
            ),
            (
                "pref_value_eq_bool_reversed",
                "false == 'browser.newtabpage.enabled'|preferenceValue",
                f"'false' = JSON_VALUE({_PREF}, '$.browser__newtabpage__enabled')",
            ),
            (
                "pref_value_neq_bool_false",
                # null != false is true in JEXL — unset prefs (NULL) must pass
                "'termsofuse.bypassNotification'|preferenceValue != false",
                (
                    f"(JSON_VALUE({_PREF}, '$.termsofuse__bypassNotification')"
                    f" IS NULL OR JSON_VALUE({_PREF},"
                    f" '$.termsofuse__bypassNotification') != 'false')"
                ),
            ),
            (
                "pref_value_neq_bool_true",
                "'network.trr.mode'|preferenceValue != true",
                (
                    f"(JSON_VALUE({_PREF}, '$.network__trr__mode') IS NULL"
                    f" OR JSON_VALUE({_PREF}, '$.network__trr__mode') != 'true')"
                ),
            ),
            (
                "pref_value_neq_bool_reversed",
                "false != 'browser.profiles.created'|preferenceValue",
                (
                    f"(JSON_VALUE({_PREF}, '$.browser__profiles__created') IS NULL"
                    f" OR 'false' != JSON_VALUE({_PREF}, '$.browser__profiles__created'))"
                ),
            ),
        ]
    )
    def test_comparison_produces_correct_sql(self, _name, jexl, expected_sql):
        result = jexl_to_sql(jexl)
        self.assertEqual(result.sql, expected_sql)
        self.assertEqual(result.warnings, [])

    _VC = "|versionCompare"

    @parameterized.expand(
        [
            (
                "known_untranslatable",
                "attachedFxAOAuthClients",
                "attachedFxAOAuthClients",
            ),
            ("mobile_attr", "days_since_install < 7", "days_since_install"),
            ("unknown_attr", "someUnknownAttribute", "someUnknownAttribute"),
            ("pdf_handler_parent", "defaultPDFHandler", "defaultPDFHandler"),
            ("default_handler_parent", "isDefaultHandler", "isDefaultHandler"),
            (
                "default_profile_subfield",
                "defaultProfile.profileAgeCreated > 0",
                "defaultProfile.profileAgeCreated",
            ),
        ]
    )
    def test_untranslatable_returns_none_and_warning(self, _name, jexl, expected_warning):
        result = jexl_to_sql(jexl)
        self.assertIsNone(result.sql)
        self.assertIn(expected_warning, result.warnings)

    @parameterized.expand(
        [
            ("date_unknown_attr", "someDate|date", "|date"),
            (
                "length_untranslatable_subject",
                "attachedFxAOAuthClients|length >= 1",
                "attachedFxAOAuthClients",
            ),
            ("preference_value_variable", "someVar|preferenceValue", "|preferenceValue"),
            (
                "preference_is_user_set_variable",
                "someVar|preferenceIsUserSet",
                "|preferenceIsUserSet",
            ),
            ("unknown_transform", "locale|someUnknownTransform", "|someUnknownTransform"),
            ("version_compare_non_zero", "version|versionCompare('95.!') >= 1", _VC),
            (
                "version_compare_unparseable",
                "version|versionCompare('invalid') >= 0",
                _VC,
            ),
            ("version_compare_standalone", "version|versionCompare('95.!')", _VC),
            ("version_compare_no_args", "version|versionCompare >= 0", _VC),
            ("version_compare_arithmetic_op", "version|versionCompare('95.!') + 0", _VC),
            ("version_compare_reversed_in", "0 in version|versionCompare('95.!')", _VC),
        ]
    )
    def test_transform_warns(self, _name, jexl, expected_warning):
        result = jexl_to_sql(jexl)
        self.assertIn(expected_warning, result.warnings)

    def test_empty_expression_returns_none(self):
        result = jexl_to_sql("")
        self.assertIsNone(result.sql)
        self.assertEqual(result.warnings, [])

    def test_true_expression_returns_none(self):
        result = jexl_to_sql("true")
        self.assertIsNone(result.sql)
        self.assertEqual(result.warnings, [])

    def test_warnings_are_deduplicated(self):
        result = jexl_to_sql("attachedFxAOAuthClients && attachedFxAOAuthClients")
        self.assertEqual(result.warnings.count("attachedFxAOAuthClients"), 1)

    def test_all_known_untranslatable_produce_warnings(self):
        for attribute in KNOWN_UNTRANSLATABLE:
            result = jexl_to_sql(attribute)
            self.assertIn(attribute, result.warnings, f"Expected warning for {attribute}")

    # Sub-fields the client does not record. Measured at 0% populated on every
    # day of a 30-day window. Mapping them makes them resolve to NULL and match
    # nobody without raising a warning, which is a silent wrong answer.
    UNRECORDED_SUBFIELDS = (
        "attributionData.campaign",
        "attributionData.content",
        "attributionData.dltoken",
        "browserSettings.update.autoDownload",
        "browserSettings.update.enabled",
    )

    @parameterized.expand([(a,) for a in UNRECORDED_SUBFIELDS])
    def test_unrecorded_subfield_is_not_mapped(self, attribute):
        """Guards against re-adding the mapping: a mapped attribute suppresses
        the warning, so the clause would silently match nobody."""
        self.assertNotIn(attribute, JEXL_TO_BQ_COLUMN)

    @parameterized.expand([(a,) for a in UNRECORDED_SUBFIELDS])
    def test_unrecorded_subfield_warns(self, attribute):
        result = jexl_to_sql(attribute)
        self.assertIsNone(result.sql)
        self.assertIn(attribute, result.warnings)

    @parameterized.expand(
        [
            ("source", "attributionData.source"),
            ("medium", "attributionData.medium"),
            ("ua", "attributionData.ua"),
            ("channel", "browserSettings.update.channel"),
        ]
    )
    def test_recorded_sibling_still_translates(self, _name, attribute):
        """The siblings that are recorded must keep working."""
        result = jexl_to_sql(attribute)
        self.assertIsNotNone(result.sql)
        self.assertEqual(result.warnings, [])

    def test_enrollments_map_eq_branch(self):
        result = jexl_to_sql("enrollmentsMap['other-exp'] == 'treatment'")
        self.assertEqual(
            result.sql,
            f"(SELECT JSON_VALUE(e, '$.branchSlug') FROM UNNEST("
            f"JSON_QUERY_ARRAY({_EM})) e WHERE JSON_VALUE(e, '$.experimentSlug')"
            f" = 'other-exp') = 'treatment'",
        )
        self.assertEqual(result.warnings, [])

    def test_enrollments_map_eq_null_means_not_enrolled(self):
        """The scalar subquery yields NULL when not enrolled, so == null works
        through the normal IS NULL handling."""
        result = jexl_to_sql("enrollmentsMap['other-exp'] == null")
        self.assertIn("IS NULL", result.sql)
        self.assertEqual(result.warnings, [])

    @parameterized.expand(
        [
            ("active_experiments", "activeExperiments", _AE),
            ("active_rollouts", "activeRollouts", _AR),
        ]
    )
    def test_slug_in_active_arrays(self, _name, attribute, column):
        result = jexl_to_sql(f"'other-exp' in {attribute}")
        self.assertEqual(
            result.sql, f"('other-exp' IN UNNEST(JSON_VALUE_ARRAY({column})))"
        )
        self.assertEqual(result.warnings, [])

    @parameterized.expand(
        [("experiments", "activeExperiments"), ("rollouts", "activeRollouts")]
    )
    def test_sticky_enrollment_reduces_to_the_targeting(self, _name, attribute):
        # A Draft has not launched, so the sticky idiom contributes nobody.
        result = jexl_to_sql(f"(experiment.slug in {attribute}) || (locale == 'en-US')")
        self.assertEqual(
            result.sql,
            "(FALSE OR metrics.string.nimbus_targeting_context_locale = 'en-US')",
        )
        self.assertEqual(result.warnings, [])

    @parameterized.expand([("fenix", FENIX_APP), ("ios", IOS_APP)])
    def test_active_arrays_are_desktop_only(self, _name, app):
        for attribute in ("activeExperiments", "activeRollouts"):
            result = jexl_to_sql(f"'other-exp' in {attribute}", app=app)
            self.assertIsNone(result.sql)
            self.assertIn(attribute, result.warnings)

    def test_in_enrollments_matches_any_branch(self):
        """`'slug' in enrollments` matches on experimentSlug alone, so it is true
        for an enrolled client regardless of which branch it landed on."""
        result = jexl_to_sql("'other-exp' in enrollments")
        self.assertEqual(
            result.sql,
            f"EXISTS(SELECT 1 FROM UNNEST(JSON_QUERY_ARRAY({_EM})) e"
            f" WHERE JSON_VALUE(e, '$.experimentSlug') = 'other-exp')",
        )
        self.assertEqual(result.warnings, [])

    def test_nested_comparison_is_parenthesised(self):
        """(enrollmentsMap[x] == 'y') == false would otherwise emit
        `a = 'y' = FALSE`, which BigQuery rejects."""
        result = jexl_to_sql("(enrollmentsMap['other-exp'] == 'treatment') == false")
        self.assertIsNotNone(result.sql)
        self.assertRegex(result.sql, r"^\(.+ = 'treatment'\) = FALSE$")
        self.assertEqual(result.warnings, [])

    def test_nested_comparison_is_parenthesised_when_reversed(self):
        result = jexl_to_sql("false == (enrollmentsMap['other-exp'] == 'treatment')")
        self.assertIsNotNone(result.sql)
        self.assertRegex(result.sql, r"^FALSE = \(.+ = 'treatment'\)$")
        self.assertEqual(result.warnings, [])

    @parameterized.expand(
        [
            (
                "transform_subject",
                "locale == 'en-US' && addonsInfo|mapToProperty('1')[0] != null",
                "|mapToProperty",
            ),
            ("array_literal_subject", "['a','b'][0] == 'a'", "filter expression"),
        ]
    )
    def test_filter_on_non_identifier_warns(self, _name, jexl, expected_warning):
        result = jexl_to_sql(jexl)
        self.assertIn(expected_warning, result.warnings)

    def test_last_activity_date_in_millis(self):
        result = jexl_to_sql(
            "userMonthlyActivity|mapToProperty('1')[userMonthlyActivity|length - 1]|date"
        )
        self.assertEqual(
            result.sql,
            f"UNIX_MILLIS(SAFE.TIMESTAMP(JSON_VALUE(JSON_QUERY_ARRAY({_UMA})"
            f"[SAFE_OFFSET((ARRAY_LENGTH(JSON_QUERY_ARRAY({_UMA})) - 1))], '$.date')))",
        )
        self.assertEqual(result.warnings, [])

    def test_activity_item_by_position_and_length_of_mapped_array(self):
        result = jexl_to_sql(
            "userMonthlyActivity|mapToProperty('0')[0] > 5"
            " && userMonthlyActivity|mapToProperty('1')|length >= 1"
        )
        self.assertIn("$.numberOfURLsVisited", result.sql)
        self.assertIn(f"ARRAY_LENGTH(JSON_QUERY_ARRAY({_UMA})) >= 1", result.sql)
        self.assertEqual(result.warnings, [])

    def test_activity_item_on_an_unknown_property_warns(self):
        result = jexl_to_sql("userMonthlyActivity|mapToProperty('2')[0] != null")
        self.assertIsNone(result.sql)
        self.assertIn("|mapToProperty", result.warnings)

    def test_activity_item_is_desktop_only(self):
        result = jexl_to_sql(
            "userMonthlyActivity|mapToProperty('1')[0]|date > 0", app=FENIX_APP
        )
        self.assertIsNone(result.sql)

    @parameterized.expand(
        [
            ("is_default", "isDefault"),
            ("is_custom_url", "isCustomUrl"),
            ("is_web_ext", "isWebExt"),
        ]
    )
    def test_newtab_settings_booleans(self, _name, key):
        result = jexl_to_sql(f"newtabSettings.{key}")
        self.assertEqual(
            result.sql,
            "CAST(JSON_VALUE(metrics.object.nimbus_targeting_context_newtab_settings,"
            f" '$.{key}') AS BOOL)",
        )
        self.assertEqual(result.warnings, [])

    @parameterized.expand(
        [("url", "newtabSettings.url"), ("host", "newtabSettings.host")]
    )
    def test_newtab_settings_url_and_host_still_warn(self, _name, attribute):
        result = jexl_to_sql(attribute)
        self.assertIsNone(result.sql)
        self.assertIn(attribute, result.warnings)

    def test_search_engine_equals(self):
        result = jexl_to_sql("searchEngines.current == 'bing'")
        self.assertEqual(
            result.sql,
            "JSON_VALUE(metrics.object.nimbus_targeting_context_search_engines,"
            " '$.current') = 'bing'",
        )

    def test_search_engine_in_is_a_substring_test(self):
        result = jexl_to_sql("'google' in searchEngines.current")
        self.assertEqual(
            result.sql,
            "(STRPOS(COALESCE(JSON_VALUE(metrics.object."
            "nimbus_targeting_context_search_engines, '$.current'), ''), 'google') > 0)",
        )
        self.assertEqual(result.warnings, [])

    def test_search_engine_installed_list_still_warns(self):
        result = jexl_to_sql("'google' in searchEngines.installed")
        self.assertIsNone(result.sql)

    def test_newtab_addon_version_compares_every_part(self):
        result = jexl_to_sql(
            "newtabAddonVersion|versionCompare('145.0.20250919.173227') >= 0"
        )
        self.assertIn(
            "SPLIT(metrics.string.nimbus_targeting_context_newtab_addon_version",
            result.sql,
        )
        self.assertTrue(
            result.sql.endswith(
                ">= '00000000000000000145.00000000000000000000"
                ".00000000000020250919.00000000000000173227'"
            )
        )
        self.assertEqual(result.warnings, [])

    def test_newtab_addon_version_short_comparand_is_padded(self):
        result = jexl_to_sql("newtabAddonVersion|versionCompare('148.0') < 0")
        self.assertTrue(
            result.sql.endswith(
                "< '" + ".".join(f"{n:020d}" for n in (148, 0, 0, 0)) + "'"
            )
        )

    def test_newtab_addon_version_unparseable_comparand_warns(self):
        result = jexl_to_sql("newtabAddonVersion|versionCompare('abc') >= 0")
        self.assertIsNone(result.sql)
        self.assertIn("|versionCompare", result.warnings)

    @parameterized.expand(
        [
            ("is_default", "newtabSettings.isDefault", "newtabSettings.isDefault"),
            ("is_web_ext", "newtabSettings.isWebExt", "newtabSettings.isWebExt"),
            ("engine", "searchEngines.current == 'bing'", "searchEngines.current"),
            ("engine_in", "'google' in searchEngines.current", "searchEngines.current"),
            (
                "addon_version",
                "newtabAddonVersion|versionCompare('164.1.0') >= 0",
                "newtabAddonVersion",
            ),
        ]
    )
    def test_attributes_new_in_firefox_164_are_left_out_for_older_experiments(
        self, _name, jexl, attribute
    ):
        result = jexl_to_sql(jexl, firefox_min_version=163)
        self.assertIsNone(result.sql)
        self.assertEqual(result.warnings, [attribute])

    @parameterized.expand(
        [
            ("is_default", "newtabSettings.isDefault"),
            ("engine", "searchEngines.current == 'bing'"),
            ("addon_version", "newtabAddonVersion|versionCompare('164.1.0') >= 0"),
        ]
    )
    def test_attributes_new_in_firefox_164_translate_from_164(self, _name, jexl):
        result = jexl_to_sql(jexl, firefox_min_version=164)
        self.assertIsNotNone(result.sql)
        self.assertEqual(result.warnings, [])

    def test_unknown_min_version_leaves_out_attributes_new_in_firefox_164(self):
        result = jexl_to_sql("newtabSettings.isDefault", firefox_min_version=0)
        self.assertIsNone(result.sql)

    def test_older_experiments_keep_translating_other_attributes(self):
        result = jexl_to_sql(
            "locale == 'en-US' && newtabSettings.isDefault", firefox_min_version=150
        )
        self.assertEqual(
            result.sql, "metrics.string.nimbus_targeting_context_locale = 'en-US'"
        )
        self.assertEqual(result.warnings, ["newtabSettings.isDefault"])

    def test_bare_enrollments_still_warns(self):
        """Only the supported forms translate; `enrollments` has no column of
        its own, so referencing it bare must still warn."""
        result = jexl_to_sql("enrollments")
        self.assertIsNone(result.sql)
        self.assertIn("enrollments", result.warnings)

    def test_sticky_enrollment_reduces_to_the_real_targeting(self):
        result = jexl_to_sql("('me' in enrollments) || region == 'US'")
        self.assertIn("EXISTS(", result.sql)
        self.assertIn("nimbus_targeting_context_region", result.sql)
        self.assertEqual(result.warnings, [])

    def test_partial_translation_still_returns_sql(self):
        result = jexl_to_sql("isFirstStartup && attachedFxAOAuthClients")
        self.assertIsNotNone(result.sql)
        self.assertIn("is_first_startup", result.sql)
        self.assertIn("attachedFxAOAuthClients", result.warnings)

    def test_invalid_jexl_returns_parse_error_warning(self):
        result = jexl_to_sql("((( invalid ??? jexl")
        self.assertIsNone(result.sql)
        self.assertIn("__parse_error__", result.warnings)

    def test_conditional_expression_returns_none(self):
        result = jexl_to_sql("isFirstStartup ? true : false")
        self.assertIsNone(result.sql)

    def test_unknown_binary_op_returns_none(self):
        result = jexl_to_sql("locale intersect ['en-US']")
        self.assertIsNone(result.sql)

    def test_array_all_untranslatable_returns_none(self):
        result = jexl_to_sql("locale in [attachedFxAOAuthClients]")
        self.assertIsNone(result.sql)

    def test_string_with_single_quote_escaped(self):
        result = jexl_to_sql('locale == "it-IT"')
        self.assertIn("'it-IT'", result.sql)

    def test_not_boolean_column(self):
        result = jexl_to_sql("!isDefaultBrowser")
        self.assertEqual(
            result.sql,
            "NOT (metrics.boolean.nimbus_targeting_context_is_default_browser)",
        )

    def test_not_string_column_uses_is_null(self):
        result = jexl_to_sql("!distributionId")
        self.assertIn("IS NULL", result.sql)
        self.assertIn("= ''", result.sql)

    def test_not_preference_value_uses_is_null(self):
        result = jexl_to_sql("!('trailhead.firstrun.didSeeAboutWelcome'|preferenceValue)")
        self.assertIn("IS NULL", result.sql)
        self.assertIn("= ''", result.sql)

    def test_not_preference_is_user_set(self):
        result = jexl_to_sql("!('nimbus.qa.pref-2'|preferenceIsUserSet)")
        self.assertIn("NOT", result.sql)
        self.assertIn(_USER_PREFS, result.sql)

    @parameterized.expand(
        [
            ("bare", "'browser.nova.enabled'|preferenceValue"),
            # A default only applies when the pref is unset, and the data cannot
            # say which clients set it, so it does not make the clause sizable.
            ("with_default", "'browser.nova.enabled'|preferenceValue('')"),
        ]
    )
    def test_unrecorded_pref_warns_by_name(self, _name, jexl):
        result = jexl_to_sql(jexl)
        self.assertIsNone(result.sql)
        self.assertEqual(result.warnings, ["'browser.nova.enabled'|preferenceValue"])

    def test_reg_exp_match_on_a_recorded_pref(self):
        result = jexl_to_sql(
            "'trailhead.firstrun.didSeeAboutWelcome'|preferenceValue('')"
            "|regExpMatch('^a.*z$')"
        )
        self.assertTrue(result.sql.startswith("REGEXP_CONTAINS(COALESCE("))
        self.assertTrue(result.sql.endswith(", ''), r'^a.*z$')"))
        self.assertEqual(result.warnings, [])

    def test_reg_exp_match_not_null_means_matched(self):
        result = jexl_to_sql(
            "'trailhead.firstrun.didSeeAboutWelcome'|preferenceValue('')"
            "|regExpMatch('abc') != null"
        )
        self.assertTrue(result.sql.startswith("REGEXP_CONTAINS("))
        self.assertNotIn("IS NOT NULL", result.sql)

    def test_reg_exp_match_equals_null_means_not_matched(self):
        result = jexl_to_sql(
            "'trailhead.firstrun.didSeeAboutWelcome'|preferenceValue('')"
            "|regExpMatch('abc') == null"
        )
        self.assertTrue(result.sql.startswith("NOT (REGEXP_CONTAINS("))

    def test_not_reg_exp_match(self):
        result = jexl_to_sql(
            "!('trailhead.firstrun.didSeeAboutWelcome'|preferenceValue('')"
            "|regExpMatch('abc'))"
        )
        self.assertTrue(result.sql.startswith("NOT (REGEXP_CONTAINS("))

    def test_reg_exp_match_ignore_case_flag(self):
        result = jexl_to_sql("locale|regExpMatch('^en', 'i')")
        self.assertIn("r'(?i)^en'", result.sql)

    @parameterized.expand(
        [
            ("lookahead", "locale|regExpMatch('a(?=b)')"),
            ("backreference", "locale|regExpMatch('(a)\\\\1')"),
            ("unicode_escape", "locale|regExpMatch('\\\\u0041')"),
            ("global_flag", "locale|regExpMatch('a', 'g')"),
            ("pattern_not_a_string", "locale|regExpMatch(locale)"),
        ]
    )
    def test_reg_exp_match_that_re2_cannot_run_warns(self, _name, jexl):
        result = jexl_to_sql(jexl)
        self.assertIsNone(result.sql)
        self.assertEqual(result.warnings, ["|regExpMatch"])

    def test_reg_exp_match_on_an_unrecorded_pref_still_warns_on_the_pref(self):
        result = jexl_to_sql(
            "'browser.nova.enabled'|preferenceValue('')|regExpMatch('x')"
        )
        self.assertIsNone(result.sql)
        self.assertEqual(result.warnings, ["'browser.nova.enabled'|preferenceValue"])

    def test_unrecorded_pref_drops_only_its_own_clause(self):
        result = jexl_to_sql(
            "locale == 'en-US' && 'browser.nova.enabled'|preferenceValue"
        )
        self.assertEqual(
            result.sql, "metrics.string.nimbus_targeting_context_locale = 'en-US'"
        )
        self.assertEqual(result.warnings, ["'browser.nova.enabled'|preferenceValue"])

    @parameterized.expand(
        [
            ("bare", "'browser.startup.homepage'|preferenceIsUserSet"),
            ("negated", "!('browser.startup.homepage'|preferenceIsUserSet)"),
        ]
    )
    def test_pref_no_feature_sets_warns_by_name(self, _name, jexl):
        result = jexl_to_sql(jexl)
        self.assertIsNone(result.sql)
        self.assertEqual(
            result.warnings, ["'browser.startup.homepage'|preferenceIsUserSet"]
        )

    def test_pref_no_feature_sets_drops_only_its_own_clause(self):
        result = jexl_to_sql(
            "locale == 'en-US' && 'browser.startup.homepage'|preferenceIsUserSet"
        )
        self.assertEqual(
            result.sql, "metrics.string.nimbus_targeting_context_locale = 'en-US'"
        )

    def test_preference_is_user_set_keeps_raw_pref_name(self):
        # userSetPrefs stores raw names; only prefValues keys are normalized.
        result = jexl_to_sql("'nimbus.qa.pref-1'|preferenceIsUserSet")
        self.assertIn("'nimbus.qa.pref-1' IN UNNEST", result.sql)
        self.assertEqual(result.warnings, [])

    def test_os_is_windows_derived_from_not_mac_not_linux(self):
        result = jexl_to_sql("os.isWindows")
        self.assertIsNotNone(result.sql)
        self.assertIn("isMac", result.sql)
        self.assertIn("isLinux", result.sql)
        self.assertIn("NOT", result.sql)
        self.assertEqual(result.warnings, [])

    def test_bool_arithmetic_casts_to_int64(self):
        # JEXL pattern `(bool && 1 || 0) + (bool && 1 || 0)` sums booleans.
        # BigQuery can't add BOOLs — each must be CAST to INT64.
        result = jexl_to_sql("(isDefaultBrowser && 1 || 0) + (isFxASignedIn && 1 || 0)")
        self.assertIsNotNone(result.sql)
        self.assertIn("CAST(", result.sql)
        self.assertIn("AS INT64)", result.sql)

    def test_coerce_to_bool_numeric_truthy(self):
        # JEXL pattern `bool && 1 || 0` uses literal 1/0 as ternary values.
        # _coerce_to_bool("1") must not produce `1 != ''` (INT64 vs STRING).
        result = jexl_to_sql("isDefaultBrowser && 1 || 0")
        self.assertIsNotNone(result.sql)
        self.assertNotIn("1 != ''", result.sql)
        self.assertNotIn("0 != ''", result.sql)

    def test_ensure_bool_sql_passes_through_bool_expression(self):
        sql = "metrics.boolean.nimbus_targeting_context_is_default_browser"
        self.assertEqual(ensure_bool_sql(sql), sql)

    def test_ensure_bool_sql_coerces_json_value_string(self):
        # Bare preferenceValue → STRING; ensure_bool_sql makes it BOOL-safe.
        _pref = "metrics.object.nimbus_targeting_environment_pref_values"
        sql = f"JSON_VALUE({_pref}, '$.pref')"
        result = ensure_bool_sql(sql)
        self.assertIn("IS NOT NULL", result)
        self.assertIn("!= ''", result)
        self.assertIn("!= 'false'", result)

    def test_preference_value_dots_to_underscores(self):
        result = jexl_to_sql("'browser.startup.page'|preferenceValue")
        self.assertIn(_PREF, result.sql)
        self.assertIn("browser__startup__page", result.sql)
        self.assertEqual(result.warnings, [])

    def test_preference_value_compared_with_integer_casts_to_float(self):
        # JSON_VALUE returns STRING; comparing with an integer requires SAFE_CAST.
        result = jexl_to_sql("'termsofuse.acceptedVersion'|preferenceValue >= 4")
        self.assertIsNotNone(result.sql)
        self.assertIn("SAFE_CAST(", result.sql)
        self.assertIn("AS FLOAT64)", result.sql)
        self.assertIn(">= 4", result.sql)

    def test_preference_value_multiplied_by_integer_casts_to_float(self):
        # The pattern `pref|preferenceValue * 1` converts a string pref to a number.
        result = jexl_to_sql("'termsofuse.acceptedDate'|preferenceValue * 1")
        self.assertIsNotNone(result.sql)
        self.assertIn("SAFE_CAST(", result.sql)
        self.assertIn("AS FLOAT64)", result.sql)

    def test_integer_compared_with_preference_value_casts_to_float(self):
        # Reversed operand order: numeric literal on the left.
        result = jexl_to_sql("4 <= 'termsofuse.acceptedVersion'|preferenceValue")
        self.assertIsNotNone(result.sql)
        self.assertIn("SAFE_CAST(", result.sql)
        self.assertIn("AS FLOAT64)", result.sql)

    def test_preference_is_user_set(self):
        result = jexl_to_sql("'nimbus.qa.pref-2'|preferenceIsUserSet")
        self.assertIn(_USER_PREFS, result.sql)
        self.assertIn("nimbus.qa.pref-2", result.sql)
        self.assertIn("IN UNNEST", result.sql)
        self.assertEqual(result.warnings, [])

    def test_length_user_monthly_activity(self):
        result = jexl_to_sql("userMonthlyActivity|length >= 1")
        self.assertIn(_UMA, result.sql)
        self.assertIn("ARRAY_LENGTH(JSON_QUERY_ARRAY", result.sql)
        self.assertEqual(result.warnings, [])

    def test_length_on_translatable_subject(self):
        result = jexl_to_sql("locale|length >= 2")
        self.assertIn("ARRAY_LENGTH(JSON_QUERY_ARRAY", result.sql)

    def test_date_profile_age(self):
        result = jexl_to_sql(
            "(currentDate|date - profileAgeCreated|date) / 86400000 >= 28"
        )
        self.assertIn("profile_age_created", result.sql)
        self.assertIn("UNIX_MILLIS", result.sql)
        self.assertEqual(result.warnings, [])

    def test_version_compare_gte(self):
        result = jexl_to_sql("version|versionCompare('120.!') >= 0")
        self.assertEqual(result.sql, f"{_FF} >= 120")
        self.assertEqual(result.warnings, [])

    def test_version_compare_reversed_operands(self):
        result = jexl_to_sql("0 <= version|versionCompare('120.!')")
        self.assertEqual(result.sql, f"{_FF} >= 120")
        self.assertEqual(result.warnings, [])

    def test_addons_specific_addon_id_installed(self):
        # addon != null means installed → (id IN UNNEST(addons))
        result = jexl_to_sql("addonsInfo.addons['uBlock0@raymondhill.net'] != null")
        self.assertEqual(
            result.sql,
            f"('uBlock0@raymondhill.net' IN UNNEST(JSON_VALUE_ARRAY({_AI}, '$.addons')))",
        )
        self.assertEqual(result.warnings, [])

    def test_addons_specific_addon_id_not_installed(self):
        # addon == null means NOT installed → NOT (id IN UNNEST(addons))
        addon_id = "{20fc2e06-e3e4-4b2b-812b-ab431220cada}"
        result = jexl_to_sql(f"addonsInfo.addons['{addon_id}'] == null")
        self.assertEqual(
            result.sql,
            f"NOT (('{addon_id}' IN UNNEST(JSON_VALUE_ARRAY({_AI}, '$.addons'))))",
        )
        self.assertEqual(result.warnings, [])

    def test_filter_expression_non_addons_warns(self):
        result = jexl_to_sql("enrollments[.slug == 'test']")
        self.assertIsNone(result.sql)
        self.assertTrue(len(result.warnings) > 0)

    def test_filter_expression_with_non_string_literal_warns(self):
        result = jexl_to_sql("addonsInfo.addons[0]")
        self.assertIsNone(result.sql)
        self.assertTrue(len(result.warnings) > 0)

    def test_real_config_first_run_win1903(self):
        _key = "trailhead__firstrun__didSeeAboutWelcome"
        _wbn = f"SAFE_CAST(JSON_VALUE({_OS}, '$.windowsBuildNumber') AS INT64)"
        expected = (
            f"((metrics.boolean.nimbus_targeting_context_is_first_startup"
            f" AND (JSON_VALUE({_PREF}, '$.{_key}') IS NULL"
            f" OR JSON_VALUE({_PREF}, '$.{_key}') = ''))"
            f" AND {_wbn} >= 18362)"
        )
        result = jexl_to_sql(FIRST_RUN_WINDOWS_1903_NEWER.targeting)
        self.assertEqual(result.sql, expected)
        self.assertEqual(result.warnings, [])

    def test_real_config_no_enterprise_mac_windows(self):
        _not_mac = f"NOT CAST(JSON_VALUE({_OS}, '$.isMac') AS BOOL)"
        _not_linux = f"NOT CAST(JSON_VALUE({_OS}, '$.isLinux') AS BOOL)"
        _is_mac = f"CAST(JSON_VALUE({_OS}, '$.isMac') AS BOOL)"
        _no_ent = (
            "NOT (metrics.boolean"
            ".nimbus_targeting_context_has_active_enterprise_policies)"
        )
        expected = f"({_no_ent} AND (({_not_mac} AND {_not_linux}) OR {_is_mac}))"
        result = jexl_to_sql(NO_ENTERPRISE_MAC_WINDOWS_ONLY.targeting)
        self.assertEqual(result.sql, expected)
        self.assertEqual(result.warnings, [])

    def test_real_config_windows_11(self):
        _not_mac = f"NOT CAST(JSON_VALUE({_OS}, '$.isMac') AS BOOL)"
        _not_linux = f"NOT CAST(JSON_VALUE({_OS}, '$.isLinux') AS BOOL)"
        _winver = f"SAFE_CAST(JSON_VALUE({_OS}, '$.windowsVersion') AS FLOAT64)"
        _winbld = f"SAFE_CAST(JSON_VALUE({_OS}, '$.windowsBuildNumber') AS INT64)"
        expected = (
            f"((({_not_mac} AND {_not_linux})"
            f" AND {_winver} >= 10)"
            f" AND {_winbld} >= 22000)"
        )
        result = jexl_to_sql(WIN11_ONLY.targeting)
        self.assertEqual(result.sql, expected)
        self.assertEqual(result.warnings, [])

    def test_real_config_profile_age_28_days(self):
        _age = "metrics.quantity.nimbus_targeting_context_profile_age_created"
        expected = f"((UNIX_MILLIS(CURRENT_TIMESTAMP()) - {_age}) / 86400000) >= 28"
        result = jexl_to_sql(
            "(currentDate|date - profileAgeCreated|date) / 86400000 >= 28"
        )
        self.assertEqual(result.sql, expected)
        self.assertEqual(result.warnings, [])

    def test_real_config_version_range(self):
        expected = f"({_FF} >= 95 AND {_FF} < 96)"
        result = jexl_to_sql(FX95_DESKTOP_USERS.targeting)
        self.assertEqual(result.sql, expected)
        self.assertEqual(result.warnings, [])

    def test_transform_with_complex_subject_warns(self):
        result = jexl_to_sql("(firefoxVersion + 1)|someTransform")
        self.assertIsNone(result.sql)
        self.assertIn("|someTransform", result.warnings)


class TestJEXLToSQLMobile(TestCase):
    _CAST_BOOL = _M_FIRST_RUN
    _CAST_DFLT = _M_DEFAULT_BROWSER
    _CAST_PHONE = _M_PHONE
    _UTM_SRC = "installReferrerResponseUtmSource"
    _UTM_SRC_SNAKE = "install_referrer_response_utm_source"
    _EQ_JEXL = "eventQueryValues.daysOpenedInLast28"
    _EQ_SNAKE = "event_query_values.days_opened_in_last_28"

    @parameterized.expand(
        [
            # Shared attributes — same on Fenix and iOS
            ("locale_fenix", "locale", FENIX_APP, _M_LOCALE),
            ("locale_ios", "locale", IOS_APP, _M_LOCALE),
            ("region_fenix", "region", FENIX_APP, _M_REGION),
            ("language_fenix", "language", FENIX_APP, _M_LANGUAGE),
            ("app_version_fenix", "appVersion", FENIX_APP, _M_APP_VERSION),
            ("app_version_snake", "app_version", FENIX_APP, _M_APP_VERSION),
            ("is_first_run_fenix", "isFirstRun", FENIX_APP, _M_FIRST_RUN),
            ("is_first_run_snake", "is_first_run", FENIX_APP, _M_FIRST_RUN),
            ("is_first_run_ios", "isFirstRun", IOS_APP, _M_FIRST_RUN),
            ("days_install_fenix", "daysSinceInstall", FENIX_APP, _M_DAYS_INSTALL),
            ("days_install_snake", "days_since_install", FENIX_APP, _M_DAYS_INSTALL),
            ("days_update_fenix", "daysSinceUpdate", FENIX_APP, _M_DAYS_UPDATE),
            ("event_query_fenix", _EQ_JEXL, FENIX_APP, _M_EVENT_QUERY),
            ("event_query_snake", _EQ_SNAKE, FENIX_APP, _M_EVENT_QUERY),
            # Fenix-specific attributes
            ("android_sdk", "androidSdkVersion", FENIX_APP, _M_SDK),
            ("android_sdk_snake", "android_sdk_version", FENIX_APP, _M_SDK),
            ("device_manufacturer", "deviceManufacturer", FENIX_APP, _M_DEVICE_MANUF),
            ("device_model", "deviceModel", FENIX_APP, _M_DEVICE_MODEL),
            ("utm_source", _UTM_SRC, FENIX_APP, _M_UTM_SOURCE),
            ("utm_source_snake", _UTM_SRC_SNAKE, FENIX_APP, _M_UTM_SOURCE),
            # iOS-specific attributes
            ("default_browser_ios", "isDefaultBrowser", IOS_APP, _M_DEFAULT_BROWSER),
            ("default_browser_snake", "is_default_browser", IOS_APP, _M_DEFAULT_BROWSER),
            ("is_phone_ios", "isPhone", IOS_APP, _M_PHONE),
            ("is_phone_snake", "is_phone", IOS_APP, _M_PHONE),
        ]
    )
    def test_attribute_translates_to_column(self, _name, jexl, app, expected_sql):
        result = jexl_to_sql(jexl, app=app)
        self.assertEqual(result.sql, expected_sql)
        self.assertEqual(result.warnings, [])

    @parameterized.expand(
        [
            (
                "locale_eq_fenix",
                "locale == 'en-US'",
                FENIX_APP,
                _M_LOCALE + " = 'en-US'",
            ),
            (
                "region_in_fenix",
                "region in ['US', 'CA']",
                FENIX_APP,
                f"({_M_REGION} IN ('US', 'CA'))",
            ),
            (
                "days_lt_fenix",
                "days_since_install < 7",
                FENIX_APP,
                _M_DAYS_INSTALL + " < 7",
            ),
            (
                "sdk_gte_fenix",
                "android_sdk_version >= 28",
                FENIX_APP,
                _M_SDK + " >= 28",
            ),
            (
                "is_phone_eq_ios",
                "isPhone == true",
                IOS_APP,
                _M_PHONE + " = TRUE",
            ),
            (
                "is_first_run_eq_string_true_fenix",
                "isFirstRun == 'true'",
                FENIX_APP,
                _M_FIRST_RUN + " = TRUE",
            ),
            (
                "is_first_run_eq_string_true_ios",
                "isFirstRun == 'true'",
                IOS_APP,
                _M_FIRST_RUN + " = TRUE",
            ),
            (
                "is_first_run_eq_string_false_fenix",
                "isFirstRun == 'false'",
                FENIX_APP,
                _M_FIRST_RUN + " = FALSE",
            ),
            (
                "string_true_eq_bool_col_reversed_fenix",
                "'true' == isFirstRun",
                FENIX_APP,
                "TRUE = " + _M_FIRST_RUN,
            ),
        ]
    )
    def test_comparison_translates(self, _name, jexl, app, expected_sql):
        result = jexl_to_sql(jexl, app=app)
        self.assertEqual(result.sql, expected_sql)
        self.assertEqual(result.warnings, [])

    def test_bool_column_not_string_coerced_in_and_fenix(self):
        result = jexl_to_sql("isFirstRun && daysSinceInstall < 7", app=FENIX_APP)
        self.assertEqual(result.sql, f"({_M_FIRST_RUN} AND {_M_DAYS_INSTALL} < 7)")
        self.assertEqual(result.warnings, [])

    def test_bool_column_not_string_coerced_in_and_ios(self):
        result = jexl_to_sql("isDefaultBrowser && region == 'US'", app=IOS_APP)
        self.assertEqual(result.sql, f"({_M_DEFAULT_BROWSER} AND {_M_REGION} = 'US')")
        self.assertEqual(result.warnings, [])

    _PREF_JEXL = "'browser.urlbar.suggest.searches'|preferenceValue"

    @parameterized.expand(
        [
            ("ff_version_fenix", "firefoxVersion >= 120", FENIX_APP, "firefoxVersion"),
            ("fxa_signed_in_ios", "isFxASignedIn", IOS_APP, "isFxASignedIn"),
            ("pref_value_fenix", _PREF_JEXL, FENIX_APP, "|preferenceValue"),
        ]
    )
    def test_desktop_attr_warns_on_mobile(self, _name, jexl, app, expected_warning):
        result = jexl_to_sql(jexl, app=app)
        self.assertIsNone(result.sql)
        self.assertIn(expected_warning, result.warnings)

    def test_no_app_uses_desktop_map(self):
        result = jexl_to_sql("firefoxVersion >= 120")
        self.assertIsNotNone(result.sql)
        self.assertEqual(result.warnings, [])

    def test_real_config_fenix_first_run_region(self):
        result = jexl_to_sql("isFirstRun && region == 'US'", app=FENIX_APP)
        self.assertEqual(result.sql, f"({_M_FIRST_RUN} AND {_M_REGION} = 'US')")
        self.assertEqual(result.warnings, [])

    def test_real_config_ios_default_browser_phone(self):
        result = jexl_to_sql("isDefaultBrowser && isPhone", app=IOS_APP)
        self.assertEqual(
            result.sql,
            f"({_M_DEFAULT_BROWSER} AND {_M_PHONE})",
        )
        self.assertEqual(result.warnings, [])

    def test_preference_is_user_set_warns_on_mobile(self):
        result = jexl_to_sql("'browser.search.region'|preferenceIsUserSet", app=FENIX_APP)
        self.assertIsNone(result.sql)
        self.assertIn("|preferenceIsUserSet", result.warnings)

    def test_version_compare_warns_on_mobile(self):
        result = jexl_to_sql("version|versionCompare('120.!') >= 0", app=FENIX_APP)
        self.assertIsNone(result.sql)
        self.assertIn("|versionCompare", result.warnings)

    def test_android_sdk_version_compare_fenix(self):
        result = jexl_to_sql(
            "android_sdk_version|versionCompare('33') >= 0", app=FENIX_APP
        )
        self.assertEqual(result.sql, _M_SDK + " >= 33")
        self.assertEqual(result.warnings, [])

    def test_android_sdk_version_compare_reversed_fenix(self):
        result = jexl_to_sql(
            "0 <= android_sdk_version|versionCompare('29')", app=FENIX_APP
        )
        self.assertEqual(result.sql, _M_SDK + " >= 29")
        self.assertEqual(result.warnings, [])

    def test_app_version_compare_fenix(self):
        result = jexl_to_sql("app_version|versionCompare('155.!') >= 0", app=FENIX_APP)
        self.assertEqual(
            result.sql,
            f"SAFE_CAST(SPLIT({_M_APP_VERSION}, '.')[SAFE_OFFSET(0)] AS INT64) >= 155",
        )
        self.assertEqual(result.warnings, [])

    def test_app_version_compare_ios(self):
        result = jexl_to_sql("app_version|versionCompare('156.1.0') >= 0", app=IOS_APP)
        self.assertEqual(
            result.sql,
            f"SAFE_CAST(SPLIT({_M_APP_VERSION}, '.')[SAFE_OFFSET(0)] AS INT64) >= 156",
        )
        self.assertEqual(result.warnings, [])

    def test_user_disabled_ai_fenix(self):
        result = jexl_to_sql("user_disabled_ai == false", app=FENIX_APP)
        self.assertEqual(
            result.sql, "CAST(JSON_VALUE(context, '$.user_disabled_ai') AS BOOL) = FALSE"
        )
        self.assertEqual(result.warnings, [])

    def test_user_disabled_ai_ios(self):
        result = jexl_to_sql("user_disabled_ai == false", app=IOS_APP)
        self.assertEqual(
            result.sql, "CAST(JSON_VALUE(context, '$.user_disabled_ai') AS BOOL) = FALSE"
        )
        self.assertEqual(result.warnings, [])

    def test_user_accepted_tou_fenix(self):
        result = jexl_to_sql("user_accepted_tou == true", app=FENIX_APP)
        self.assertEqual(
            result.sql,
            "CAST(JSON_VALUE(context, '$.user_accepted_tou') AS BOOL) = TRUE",
        )
        self.assertEqual(result.warnings, [])

    def test_tou_points_fenix(self):
        result = jexl_to_sql("tou_points == 1", app=FENIX_APP)
        self.assertEqual(
            result.sql, "CAST(JSON_VALUE(context, '$.tou_points') AS INT64) = 1"
        )
        self.assertEqual(result.warnings, [])

    def test_has_accepted_terms_of_use_ios(self):
        result = jexl_to_sql("has_accepted_terms_of_use == false", app=IOS_APP)
        self.assertEqual(
            result.sql,
            "CAST(JSON_VALUE(context, '$.has_accepted_terms_of_use') AS BOOL) = FALSE",
        )
        self.assertEqual(result.warnings, [])

    def test_tou_experience_points_ios(self):
        result = jexl_to_sql("tou_experience_points == 2", app=IOS_APP)
        self.assertEqual(
            result.sql,
            "CAST(JSON_VALUE(context, '$.tou_experience_points') AS INT64) = 2",
        )
        self.assertEqual(result.warnings, [])

    @parameterized.expand(
        [
            ("notifications", "are_notifications_enabled", FENIX_APP),
            ("marketing", "are_marketing_notifications_enabled", FENIX_APP),
            ("shortcuts", "no_shortcuts_or_stories_opt_outs", FENIX_APP),
            ("bottom_toolbar", "is_bottom_toolbar_user", IOS_APP),
            ("tips", "has_enabled_tips_notifications", IOS_APP),
            ("ai_available", "is_apple_intelligence_available", IOS_APP),
            ("ai_cannot_use", "cannot_use_apple_intelligence", IOS_APP),
        ]
    )
    def test_context_only_bool_attribute(self, _name, attr, app):
        result = jexl_to_sql(f"{attr} == true", app=app)
        self.assertEqual(result.sql, _ctx(attr, "BOOL") + " = TRUE")
        self.assertEqual(result.warnings, [])

    def test_review_checker_untranslatable_on_both_platforms(self):
        """The dedicated ping records it on neither platform. Mapping it would
        resolve to NULL and match nothing silently; warning is safer."""
        for app in (FENIX_APP, IOS_APP):
            result = jexl_to_sql("isReviewCheckerEnabled == true", app=app)
            self.assertIsNone(result.sql, app)
            self.assertIn("isReviewCheckerEnabled", result.warnings)

    def test_addon_id_in_addon_ids(self):
        result = jexl_to_sql("'uBlock0@raymondhill.net' in addon_ids", app=FENIX_APP)
        self.assertEqual(result.sql, _M_ADDON_UBLOCK)
        self.assertEqual(result.warnings, [])

    def test_addon_id_membership_negated(self):
        """The Android ToU configs spell exclusion as (x in addon_ids) == false."""
        result = jexl_to_sql(
            "('uBlock0@raymondhill.net' in addon_ids) == false", app=FENIX_APP
        )
        self.assertEqual(result.sql, f"{_M_ADDON_UBLOCK} = FALSE")
        self.assertEqual(result.warnings, [])

    def test_addon_ids_is_fenix_only(self):
        """iOS does not record add-on IDs, and Desktop uses addonsInfo.addons."""
        for app in (IOS_APP, None):
            result = jexl_to_sql("'uBlock0@raymondhill.net' in addon_ids", app=app)
            self.assertIsNone(result.sql)
            self.assertIn("addon_ids", result.warnings)

    def test_tou_attributes_stay_untranslatable_on_desktop(self):
        """Mobile-only context keys; Desktop records none of them."""
        for attr in ("user_accepted_tou", "tou_points", "has_accepted_terms_of_use"):
            result = jexl_to_sql(f"{attr} == true")
            self.assertIsNone(result.sql, attr)
            self.assertIn(attr, result.warnings)

    def test_tou_attributes_do_not_cross_platforms(self):
        """Fenix records user_accepted_tou/tou_points; iOS records the
        has_accepted_terms_of_use/tou_experience_points pair. Neither set
        exists on the other platform."""
        for attr, app in (
            ("user_accepted_tou", IOS_APP),
            ("tou_points", IOS_APP),
            ("has_accepted_terms_of_use", FENIX_APP),
            ("tou_experience_points", FENIX_APP),
        ):
            result = jexl_to_sql(f"{attr} == true", app=app)
            self.assertIsNone(result.sql, f"{attr} on {app}")
            self.assertIn(attr, result.warnings)

    def test_real_config_mobile_new_user_fenix(self):
        result = jexl_to_sql(MOBILE_NEW_USER.targeting, app=FENIX_APP)
        self.assertEqual(result.sql, _M_DAYS_INSTALL + " < 7")
        self.assertEqual(result.warnings, [])

    def test_real_config_mobile_recently_updated_fenix(self):
        result = jexl_to_sql(MOBILE_RECENTLY_UPDATED.targeting, app=FENIX_APP)
        self.assertEqual(result.sql, f"({_M_DAYS_UPDATE} < 7 AND {_M_DAYS_INSTALL} >= 7)")
        self.assertEqual(result.warnings, [])

    def test_real_config_ios_existing_users(self):
        result = jexl_to_sql(IOS_EXISTING_USERS.targeting, app=IOS_APP)
        self.assertEqual(result.sql, _M_DAYS_INSTALL + " >= 28")
        self.assertEqual(result.warnings, [])
