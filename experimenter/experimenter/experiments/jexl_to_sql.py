import contextvars
import dataclasses
import math
import re
from typing import Optional

from pyjexl.parser import (
    ArrayLiteral,
    BinaryExpression,
    FilterExpression,
    Identifier,
    Literal,
    ObjectLiteral,
    Transform,
    UnaryExpression,
)

from experimenter.experiments.jexl_utils import JEXLParser
from experimenter.targeting.targeting_context_parser import (
    RecordedPrefs,
    SettablePrefs,
)

_OS = "metrics.object.nimbus_targeting_context_os"
_BS = "metrics.object.nimbus_targeting_context_browser_settings"
_HP = "metrics.object.nimbus_targeting_context_home_page_settings"
_AD = "metrics.object.nimbus_targeting_context_attribution_data"
_AI = "metrics.object.nimbus_targeting_context_addons_info"
_PDF = "metrics.object.nimbus_targeting_context_default_pdf_handler"
_HANDLER = "metrics.object.nimbus_targeting_context_is_default_handler"
_NEWTAB = "metrics.object.nimbus_targeting_context_newtab_settings"
_SEARCH = "metrics.object.nimbus_targeting_context_search_engines"
_NEWTAB_ADDON_VERSION = "metrics.string.nimbus_targeting_context_newtab_addon_version"

# Firefox 164 reaches Beta on 7 Jan 2027 and Release on 26 Jan 2027. Until then only
# Nightly reports these, so an experiment that starts on an older version leaves
# them out of the estimate.
_FIREFOX_VERSION_REQUIRED = {
    "newtabSettings.isDefault": 164,
    "newtabSettings.isCustomUrl": 164,
    "newtabSettings.isWebExt": 164,
    "searchEngines.current": 164,
    "newtabAddonVersion": 164,
}
_firefox_min_version = contextvars.ContextVar("firefox_min_version", default=math.inf)


def _needs_newer_firefox(path: str) -> bool:
    return _FIREFOX_VERSION_REQUIRED.get(path, 0) > _firefox_min_version.get()


# Schema confirmed from: mozdata.firefox_desktop.nimbus_targeting_context
JEXL_TO_BQ_COLUMN = {
    "locale": "metrics.string.nimbus_targeting_context_locale",
    "region": "metrics.string.nimbus_targeting_context_region",
    "distributionId": "metrics.string.nimbus_targeting_context_distribution_id",
    "currentDate": "metrics.string.nimbus_targeting_context_current_date",
    "version": "metrics.string.nimbus_targeting_context_version",
    "firefoxVersion": "metrics.quantity.nimbus_targeting_context_firefox_version",
    "buildId": "metrics.quantity.nimbus_targeting_context_build_id",
    "archBits": "metrics.quantity.nimbus_targeting_context_arch_bits",
    "memoryMb": "metrics.quantity.nimbus_targeting_context_memory_mb",
    "memoryMB": "metrics.quantity.nimbus_targeting_context_memory_mb",
    "totalBookmarksCount": (
        "metrics.quantity.nimbus_targeting_context_total_bookmarks_count"
    ),
    "addressesSaved": "metrics.quantity.nimbus_targeting_context_addresses_saved",
    "allowedNotificationOrigins": (
        "metrics.quantity.nimbus_targeting_context_allowed_notification_origins"
    ),
    "activeWebPushSubscriptionCount": (
        "metrics.quantity.nimbus_targeting_context_active_web_push_subscription_count"
    ),
    # Recorded as the string "none" when the button is unplaced, but the JEXL
    # attribute is null, so map it back for `forgetButtonAreaType == null`.
    "forgetButtonAreaType": (
        "NULLIF(metrics.string.nimbus_targeting_context_forget_button_area_type, 'none')"
    ),
    "profileGroupProfileCount": (
        "metrics.quantity.nimbus_targeting_context_profile_group_profile_count"
    ),
    "profileAgeCreated": (
        "metrics.quantity.nimbus_targeting_context_profile_age_created"
    ),
    "profileLastUse": "metrics.quantity.nimbus_targeting_context_profile_last_use",
    "previousSessionEnd": (
        "metrics.quantity.nimbus_targeting_context_previous_session_end"
    ),
    "isFirstStartup": "metrics.boolean.nimbus_targeting_context_is_first_startup",
    "isDefaultBrowser": ("metrics.boolean.nimbus_targeting_context_is_default_browser"),
    "isFxAEnabled": "metrics.boolean.nimbus_targeting_context_is_fx_a_enabled",
    "isFxASignedIn": "metrics.boolean.nimbus_targeting_context_is_fx_a_signed_in",
    "isMSIX": "metrics.boolean.nimbus_targeting_context_is_msix",
    "doesAppNeedPin": "metrics.boolean.nimbus_targeting_context_does_app_need_pin",
    "hasActiveEnterprisePolicies": (
        "metrics.boolean.nimbus_targeting_context_has_active_enterprise_policies"
    ),
    "hasPinnedTabs": "metrics.boolean.nimbus_targeting_context_has_pinned_tabs",
    "userPrefersReducedMotion": (
        "metrics.boolean.nimbus_targeting_context_user_prefers_reduced_motion"
    ),
    "usesFirefoxSync": "metrics.boolean.nimbus_targeting_context_uses_firefox_sync",
    "launchOnLoginAllowedByPolicy": (
        "metrics.boolean.nimbus_targeting_context_launch_on_login_allowed_by_policy"
    ),
    "launchOnLoginEnabled": (
        "metrics.boolean.nimbus_targeting_context_launch_on_login_enabled"
    ),
    "userMonthlyActivity": (
        "metrics.object.nimbus_targeting_context_user_monthly_activity"
    ),
    # isWindows is not stored — derived from absence of isMac and isLinux
    "os.isWindows": (
        f"(NOT CAST(JSON_VALUE({_OS}, '$.isMac') AS BOOL)"
        f" AND NOT CAST(JSON_VALUE({_OS}, '$.isLinux') AS BOOL))"
    ),
    "os.isMac": f"CAST(JSON_VALUE({_OS}, '$.isMac') AS BOOL)",
    "os.isLinux": f"CAST(JSON_VALUE({_OS}, '$.isLinux') AS BOOL)",
    "os.windowsBuildNumber": (
        f"SAFE_CAST(JSON_VALUE({_OS}, '$.windowsBuildNumber') AS INT64)"
    ),
    "os.windowsVersion": (f"SAFE_CAST(JSON_VALUE({_OS}, '$.windowsVersion') AS FLOAT64)"),
    # The recorded update object only carries channel. autoDownload and enabled
    # are listed in KNOWN_UNTRANSLATABLE rather than mapped here.
    "browserSettings.update.channel": (f"JSON_VALUE({_BS}, '$.update.channel')"),
    "homePageSettings.isDefault": (f"CAST(JSON_VALUE({_HP}, '$.isDefault') AS BOOL)"),
    "homePageSettings.isCustomUrl": (f"CAST(JSON_VALUE({_HP}, '$.isCustomUrl') AS BOOL)"),
    "homePageSettings.isLocked": f"CAST(JSON_VALUE({_HP}, '$.isLocked') AS BOOL)",
    "homePageSettings.isWebExt": f"CAST(JSON_VALUE({_HP}, '$.isWebExt') AS BOOL)",
    "newtabSettings.isDefault": f"CAST(JSON_VALUE({_NEWTAB}, '$.isDefault') AS BOOL)",
    "newtabSettings.isCustomUrl": f"CAST(JSON_VALUE({_NEWTAB}, '$.isCustomUrl') AS BOOL)",
    "newtabSettings.isWebExt": f"CAST(JSON_VALUE({_NEWTAB}, '$.isWebExt') AS BOOL)",
    "searchEngines.current": f"JSON_VALUE({_SEARCH}, '$.current')",
    "newtabAddonVersion": _NEWTAB_ADDON_VERSION,
    "addonsInfo.hasInstalledAddons": (
        f"CAST(JSON_VALUE({_AI}, '$.hasInstalledAddons') AS BOOL)"
    ),
    "defaultPDFHandler.knownBrowser": (
        f"CAST(JSON_VALUE({_PDF}, '$.knownBrowser') AS BOOL)"
    ),
    "defaultPDFHandler.registered": (f"CAST(JSON_VALUE({_PDF}, '$.registered') AS BOOL)"),
    "isDefaultHandler.pdf": f"CAST(JSON_VALUE({_HANDLER}, '$.pdf') AS BOOL)",
    "isDefaultHandler.html": f"CAST(JSON_VALUE({_HANDLER}, '$.html') AS BOOL)",
    "primaryResolution.width": (
        "SAFE_CAST(JSON_VALUE("
        "metrics.object.nimbus_targeting_context_primary_resolution"
        ", '$.width') AS INT64)"
    ),
    "primaryResolution.height": (
        "SAFE_CAST(JSON_VALUE("
        "metrics.object.nimbus_targeting_context_primary_resolution"
        ", '$.height') AS INT64)"
    ),
    # The recorded object only carries source, medium and ua. campaign, content
    # and dltoken are listed in KNOWN_UNTRANSLATABLE rather than mapped here.
    "attributionData.medium": f"JSON_VALUE({_AD}, '$.medium')",
    "attributionData.source": f"JSON_VALUE({_AD}, '$.source')",
    "attributionData.ua": f"JSON_VALUE({_AD}, '$.ua')",
}

# Array of {experimentSlug, branchSlug}. Desktop only — mobile records no
# enrollment state, so these stay untranslatable there.
_ENROLLMENTS_MAP_COL = "metrics.object.nimbus_targeting_context_enrollments_map"


def _sql_string(value: str) -> str:
    escaped = value.replace("'", "\\'")
    return f"'{escaped}'"


def _enrollment_branch_sql(slug: str) -> str:
    """enrollmentsMap['slug'] — yields the branch, or NULL when not enrolled.

    A scalar subquery rather than EXISTS, so ==, != and == null all work
    through the normal comparison handling.
    """
    return (
        "(SELECT JSON_VALUE(e, '$.branchSlug')"
        f" FROM UNNEST(JSON_QUERY_ARRAY({_ENROLLMENTS_MAP_COL})) e"
        f" WHERE JSON_VALUE(e, '$.experimentSlug') = {_sql_string(slug)})"
    )


def _enrolled_in_sql(slug: str) -> str:
    """'slug' in enrollments — enrolled in that experiment at all."""
    return (
        "EXISTS(SELECT 1"
        f" FROM UNNEST(JSON_QUERY_ARRAY({_ENROLLMENTS_MAP_COL})) e"
        f" WHERE JSON_VALUE(e, '$.experimentSlug') = {_sql_string(slug)})"
    )


# Arrays of slug strings. Desktop only.
_ACTIVE_SLUG_COLS = {
    "activeExperiments": "metrics.object.nimbus_targeting_context_active_experiments",
    "activeRollouts": "metrics.object.nimbus_targeting_context_active_rollouts",
}


def _active_slug_in_sql(slug: str, attribute: str) -> str:
    """'slug' in activeExperiments / activeRollouts."""
    col = _ACTIVE_SLUG_COLS[attribute]
    return f"({_sql_string(slug)} IN UNNEST(JSON_VALUE_ARRAY({col})))"


_PREF_VALUES_COL = "metrics.object.nimbus_targeting_environment_pref_values"


def _normalize_pref_name(pref: str) -> str:
    # Mirror of normalizePrefName in TargetingContextRecorder.sys.mjs.
    return pref.replace("-", "_").replace(".", "__")


_USER_SET_PREFS_COL = "metrics.object.nimbus_targeting_environment_user_set_prefs"
_USER_MONTHLY_ACTIVITY_COL = (
    "metrics.object.nimbus_targeting_context_user_monthly_activity"
)

# The client sends [numberOfURLsVisited, date] pairs, and Glean records each as an
# object, so mapToProperty('0') and ('1') read these keys.
_MONTHLY_ACTIVITY_FIELDS = {"0": "numberOfURLsVisited", "1": "date"}


def _monthly_activity_field(node) -> Optional[str]:
    if (
        isinstance(node, Transform)
        and node.name == "mapToProperty"
        and _identifier_path(node.subject) == "userMonthlyActivity"
        and node.args
    ):
        return _MONTHLY_ACTIVITY_FIELDS.get(_literal_value(node.args[0]))
    return None


def _is_monthly_activity_item(node) -> bool:
    return isinstance(node, FilterExpression) and bool(
        _monthly_activity_field(node.subject)
    )


FENIX_APP = "fenix"
IOS_APP = "ios"

# Mobile sizing pools carry the Nimbus context verbatim as a JSON column, so every
# mobile attribute resolves out of `context` rather than a typed column. Keeping the
# mapping here means adding a targeting attribute is an Experimenter-only change --
# no bigquery-etl PR, no pool schema migration, no backfill.
#
# Context keys are snake_case. BOOL expressions are wrapped in CAST(... AS BOOL) so
# _is_boolean_sql() detects them and _coerce_to_bool() does not compare them against
# '' or 'false'.


def _ctx(key: str, cast: Optional[str] = None) -> str:
    """Build a BigQuery expression reading `key` out of the mobile context blob."""
    expr = f"JSON_VALUE(context, '$.{key}')"
    return f"CAST({expr} AS {cast})" if cast else expr


def _both(camel: str, snake: str, cast: Optional[str] = None) -> dict[str, str]:
    """Map both JEXL spellings of an attribute onto the same context lookup."""
    expr = _ctx(snake, cast)
    return {camel: expr, snake: expr}


# appVersion is a dotted string ("155.0.1"); versionCompare extracts the major part.
_APP_VERSION_SQL = _ctx("app_version")

# The region key is only present in the context on some builds, so
# normalized_country_code — derived server-side and always set — backstops it.
# (Do not start this comment with the word "region": pyright reads a leading
# "# region" as a code-folding marker and demands a matching "# endregion".)
_REGION_SQL = f"COALESCE({_ctx('region')}, normalized_country_code)"

# Recorded by both Fenix and iOS.
_SHARED_MOBILE_COLUMNS = {
    "locale": _ctx("locale"),
    "region": _REGION_SQL,
    "language": _ctx("language"),
    "appVersion": _APP_VERSION_SQL,
    "app_version": _APP_VERSION_SQL,
    **_both("isFirstRun", "is_first_run", "BOOL"),
    **_both("daysSinceInstall", "days_since_install", "INT64"),
    **_both("daysSinceUpdate", "days_since_update", "INT64"),
    **_both("userDisabledAi", "user_disabled_ai", "BOOL"),
    "eventQueryValues.daysOpenedInLast28": _ctx(
        "event_query_values.days_opened_in_last_28", "INT64"
    ),
    "event_query_values.days_opened_in_last_28": _ctx(
        "event_query_values.days_opened_in_last_28", "INT64"
    ),
}

# Fenix (Android)
JEXL_TO_BQ_COLUMN_FENIX = {
    **_SHARED_MOBILE_COLUMNS,
    **_both("androidSdkVersion", "android_sdk_version", "INT64"),
    **_both("deviceManufacturer", "device_manufacturer"),
    **_both("deviceModel", "device_model"),
    **_both("installReferrerResponseUtmSource", "install_referrer_response_utm_source"),
    **_both(
        "installReferrerResponseUtmCampaign", "install_referrer_response_utm_campaign"
    ),
    **_both("installReferrerResponseUtmMedium", "install_referrer_response_utm_medium"),
    **_both("installReferrerResponseUtmContent", "install_referrer_response_utm_content"),
    **_both("installReferrerResponseUtmTerm", "install_referrer_response_utm_term"),
    **_both("userAcceptedTou", "user_accepted_tou", "BOOL"),
    **_both("touPoints", "tou_points", "INT64"),
    **_both("areNotificationsEnabled", "are_notifications_enabled", "BOOL"),
    **_both(
        "areMarketingNotificationsEnabled",
        "are_marketing_notifications_enabled",
        "BOOL",
    ),
    **_both("noShortcutsOrStoriesOptOuts", "no_shortcuts_or_stories_opt_outs", "BOOL"),
}


def _addon_installed_sql(addon_id: str) -> str:
    """'addon-id' in addon_ids — Fenix records installed add-on IDs as an array."""
    return (
        f"({_sql_string(addon_id)} IN UNNEST(JSON_VALUE_ARRAY(context, '$.addon_ids')))"
    )


# iOS (Firefox for iOS)
JEXL_TO_BQ_COLUMN_IOS = {
    **_SHARED_MOBILE_COLUMNS,
    **_both("isDefaultBrowser", "is_default_browser", "BOOL"),
    **_both("isPhone", "is_phone", "BOOL"),
    **_both("hasAcceptedTermsOfUse", "has_accepted_terms_of_use", "BOOL"),
    **_both("touExperiencePoints", "tou_experience_points", "INT64"),
    **_both("isBottomToolbarUser", "is_bottom_toolbar_user", "BOOL"),
    **_both("hasEnabledTipsNotifications", "has_enabled_tips_notifications", "BOOL"),
    **_both("isAppleIntelligenceAvailable", "is_apple_intelligence_available", "BOOL"),
    **_both("cannotUseAppleIntelligence", "cannot_use_apple_intelligence", "BOOL"),
}

# isReviewCheckerEnabled is deliberately NOT mapped. The dedicated
# nimbus-targeting-context ping records it on neither platform, so a mapping
# would resolve to NULL and match nothing without telling anyone. Leaving it
# untranslatable surfaces a warning instead. The old metrics-ping-derived iOS
# table did expose it, always false. See EXP-7326.

# Attributes with no corresponding column in nimbus_targeting_context.
KNOWN_UNTRANSLATABLE = {
    "attachedFxAOAuthClients",  # privacy-sensitive, will never be recorded
    "isFxASignedInMozilla",  # privacy-sensitive, will never be recorded
    # Sub-fields the client does not record. Measured at 0% populated on every
    # day of a 30-day window. These were previously mapped, which meant they
    # resolved to NULL and matched nobody *without* raising a warning -- a
    # silent wrong answer. Listing them here surfaces the dropped clause
    # instead. The recorded attribution object carries only source, medium and
    # ua; the recorded update object carries only channel.
    "attributionData.campaign",
    "attributionData.content",
    "attributionData.dltoken",
    "browserSettings.update.autoDownload",
    "browserSettings.update.enabled",
    "isFirstRun",  # Desktop uses isFirstStartup; also mobile-only
    "is_first_run",
    "isNonStubFirstRun",
    # These four are handled as membership tests before the warning path. They
    # stay listed because a bare reference, outside `x in <attr>`, has no column.
    "enrollments",
    "enrollmentsMap",
    "activeExperiments",
    "activeRollouts",
    "newtabSettings",  # parent blocked; boolean sub-fields mapped above
    "searchEngines",  # parent blocked; current mapped above
    "addonsInfo",  # parent blocked; specific sub-fields mapped above
    "isBackgroundTaskMode",
    "defaultProfile",  # background task context only
    "defaultPDFHandler",  # parent blocked; boolean sub-fields mapped above
    "isDefaultHandler",  # parent blocked; boolean sub-fields mapped above
    "localeLanguageCode",  # derived from locale, not recorded separately
    "homePageSettings",  # parent blocked; simple sub-fields mapped above
    # Mobile-only attributes. Those mapped in JEXL_TO_BQ_COLUMN_FENIX /
    # JEXL_TO_BQ_COLUMN_IOS are listed here too so the Desktop validation
    # test recognises them; the column map takes priority for mobile.
    "androidSdkVersion",
    "android_sdk_version",
    "installReferrerResponseUtmSource",
    "install_referrer_response_utm_source",
    "installReferrerResponseUtmCampaign",
    "install_referrer_response_utm_campaign",
    "installReferrerResponseUtmMedium",
    "install_referrer_response_utm_medium",
    "installReferrerResponseUtmContent",
    "install_referrer_response_utm_content",
    "installReferrerResponseUtmTerm",
    "install_referrer_response_utm_term",
    "deviceManufacturer",
    "device_manufacturer",
    "deviceModel",
    "device_model",
    "isReviewCheckerEnabled",
    "is_review_checker_enabled",
    "is_default_browser",
    "isPhone",
    "is_phone",
    "days_since_install",
    "days_since_update",
    "userDisabledAi",
    "user_disabled_ai",
    "areNotificationsEnabled",
    "are_notifications_enabled",
    "areMarketingNotificationsEnabled",
    "are_marketing_notifications_enabled",
    "addonIds",
    "addon_ids",
    "userAcceptedTou",
    "user_accepted_tou",
    "noShortcutsOrStoriesOptOuts",
    "no_shortcuts_or_stories_opt_outs",
    "touPoints",
    "tou_points",
    "isBottomToolbarUser",
    "is_bottom_toolbar_user",
    "hasEnabledTipsNotifications",
    "has_enabled_tips_notifications",
    "hasAcceptedTermsOfUse",
    "has_accepted_terms_of_use",
    "isAppleIntelligenceAvailable",
    "is_apple_intelligence_available",
    "cannotUseAppleIntelligence",
    "cannot_use_apple_intelligence",
    "touExperiencePoints",
    "tou_experience_points",
    # Standalone sub-fields accessed without parent (default PDF handler context)
    "pdf",
    "knownBrowser",
    "registered",
}

APP_NAME_TO_JEXL_APP: dict[str, str] = {
    "fenix": FENIX_APP,
    "firefox_ios": IOS_APP,
}

_APP_COLUMN_MAP: dict[str, dict[str, str]] = {
    FENIX_APP: JEXL_TO_BQ_COLUMN_FENIX,
    IOS_APP: JEXL_TO_BQ_COLUMN_IOS,
}

_VERSION_PATTERN = re.compile(r"^(\d+)")


@dataclasses.dataclass
class JEXLToSQLResult:
    sql: Optional[str]
    warnings: list[str]


def jexl_to_sql(
    jexl_expression: str,
    app: Optional[str] = None,
    firefox_min_version: float = math.inf,
) -> JEXLToSQLResult:
    """
    Translate a JEXL targeting expression into a BigQuery SQL WHERE clause.

    Pass app="fenix" or app="ios" to use the mobile column mappings.
    Returns sql=None with a warnings list when nothing can be translated.
    Returns partial sql with warnings when only some clauses translate.
    """
    column_map = _APP_COLUMN_MAP.get(app, JEXL_TO_BQ_COLUMN)

    if not jexl_expression or jexl_expression == "true":
        return JEXLToSQLResult(sql=None, warnings=[])

    warnings: list[str] = []
    token = _firefox_min_version.set(firefox_min_version)
    try:
        ast = JEXLParser().parse(jexl_expression)
        sql = _node_to_sql(ast, warnings, column_map)
    except Exception:
        return JEXLToSQLResult(sql=None, warnings=["__parse_error__"])
    finally:
        _firefox_min_version.reset(token)

    return JEXLToSQLResult(sql=sql or None, warnings=warnings)


def _node_to_sql(node, warnings: list[str], column_map: dict[str, str]) -> Optional[str]:
    if isinstance(node, BinaryExpression):
        return _binary_to_sql(node, warnings, column_map)
    if isinstance(node, UnaryExpression):
        return _unary_to_sql(node, warnings, column_map)
    if isinstance(node, Identifier):
        return _identifier_to_sql(node, warnings, column_map)
    if isinstance(node, Literal):
        return _literal_to_sql(node)
    if isinstance(node, ArrayLiteral):
        return _array_to_sql(node, warnings, column_map)
    if isinstance(node, Transform):
        return _transform_to_sql(node, warnings, column_map)
    if isinstance(node, FilterExpression):
        subject_path = _identifier_path(node.subject)
        # enrollmentsMap['slug'] — Desktop only.
        if (
            subject_path == "enrollmentsMap"
            and column_map is JEXL_TO_BQ_COLUMN
            and isinstance(node.expression, Literal)
            and isinstance(node.expression.value, str)
        ):
            return _enrollment_branch_sql(node.expression.value)
        # userMonthlyActivity|mapToProperty('1')[i] — Desktop only.
        field = _monthly_activity_field(node.subject)
        if field and column_map is JEXL_TO_BQ_COLUMN:
            index = _node_to_sql(node.expression, warnings, column_map)
            if index:
                return (
                    f"JSON_VALUE(JSON_QUERY_ARRAY({_USER_MONTHLY_ACTIVITY_COL})"
                    f"[SAFE_OFFSET({index})], '$.{field}')"
                )
        # addonsInfo.addons['addon-id'] — check addon ID membership in BQ array
        if subject_path == "addonsInfo.addons" and isinstance(node.expression, Literal):
            addon_id = node.expression.value
            if isinstance(addon_id, str):
                # Wrap in parens so result can be used in comparisons: (...) != NULL
                return f"('{addon_id}' IN UNNEST(JSON_VALUE_ARRAY({_AI}, '$.addons')))"
        # subject_path is empty unless the subject is an identifier chain, and
        # _add_warning ignores an empty attribute, so fall back to a real name.
        if subject_path:
            _add_warning(warnings, subject_path)
        elif isinstance(node.subject, Transform):
            _add_warning(warnings, f"|{node.subject.name}")
        else:
            _add_warning(warnings, "filter expression")
        return None
    return None


def _binary_to_sql(
    node: BinaryExpression, warnings: list[str], column_map: dict[str, str]
) -> Optional[str]:
    op = node.operator.symbol

    if _is_version_compare_node(node.left) and isinstance(node.right, Literal):
        return _version_compare_binary_to_sql(node, warnings, column_map)
    if _is_version_compare_node(node.right) and isinstance(node.left, Literal):
        return _version_compare_binary_to_sql_reversed(node, warnings, column_map)

    # 'slug' in enrollments — intercepted before translating operands, since
    # `enrollments` has no column of its own and would otherwise warn.
    if (
        op == "in"
        and column_map is JEXL_TO_BQ_COLUMN
        and _identifier_path(node.right) == "enrollments"
        and isinstance(node.left, Literal)
        and isinstance(node.left.value, str)
    ):
        return _enrolled_in_sql(node.left.value)

    # 'addon-id' in addon_ids — Fenix only; iOS does not record add-on IDs.
    if (
        op == "in"
        and column_map is JEXL_TO_BQ_COLUMN_FENIX
        and _identifier_path(node.right) == "addon_ids"
        and isinstance(node.left, Literal)
        and isinstance(node.left.value, str)
    ):
        return _addon_installed_sql(node.left.value)

    # x in activeExperiments / activeRollouts — Desktop only.
    if op == "in" and column_map is JEXL_TO_BQ_COLUMN:
        attribute = _identifier_path(node.right)
        if attribute in _ACTIVE_SLUG_COLS:
            # experiment.slug is the slug being sized, and sizing runs only on
            # Drafts, so nobody is enrolled and the sticky-enrollment idiom
            # `(experiment.slug in activeExperiments) || (<targeting>)` reduces
            # to the targeting. Two things this relies on, both verified:
            # no use sits under a pure AND, where FALSE would force the estimate
            # to zero; and no Draft slug appears in the recorded arrays.
            #
            # Only valid while sizing is Draft-only. Extended to a live
            # experiment this silently undercounts, dropping the clients who
            # enrolled, drifted out of the targeting, and stay enrolled.
            if _identifier_path(node.left) == "experiment.slug":
                return "FALSE"
            if isinstance(node.left, Literal) and isinstance(node.left.value, str):
                return _active_slug_in_sql(node.left.value, attribute)

    if op in ("&&", "||"):
        left = _node_to_sql(node.left, warnings, column_map)
        right = _node_to_sql(node.right, warnings, column_map)
        if left and right:
            sql_op = "AND" if op == "&&" else "OR"
            # BigQuery requires BOOL operands for AND/OR.
            # Pref value strings and JSON_VALUE results are STRING — coerce to BOOL.
            left = _coerce_to_bool(left)
            right = _coerce_to_bool(right)
            return f"({left} {sql_op} {right})"
        return left or right

    left = _node_to_sql(node.left, warnings, column_map)
    right = _node_to_sql(node.right, warnings, column_map)
    if left is None or right is None:
        return None

    if op == "in" and _identifier_path(node.right) == "searchEngines.current":
        # JEXL `in` on a string is a substring test.
        return f"(STRPOS(COALESCE({right}, ''), {left}) > 0)"

    if op == "in":
        # Wrap in parens so the result can be safely used in outer comparisons
        # e.g. (region IN ('US', 'CA')) != TRUE — without parens BQ errors
        return f"({left} IN {right})"

    comparison_ops = {
        "==": "=",
        "!=": "!=",
        "<": "<",
        "<=": "<=",
        ">": ">",
        ">=": ">=",
    }
    arithmetic_ops = {"+": "+", "-": "-", "*": "*", "/": "/", "%": "%"}

    # JSON_VALUE (from preferenceValue) returns STRING. When used in numeric
    # comparisons or arithmetic, cast to FLOAT64 so BigQuery accepts it.
    # e.g. 'pref'|preferenceValue >= 4  →  SAFE_CAST(JSON_VALUE(...) AS FLOAT64) >= 4
    # e.g. 'pref'|preferenceValue * 1   →  SAFE_CAST(JSON_VALUE(...) AS FLOAT64) * 1
    def _is_numeric_literal(sql):
        try:
            float(sql)
            return True
        except (ValueError, TypeError):
            return False

    if _is_json_string_expr(left) and _is_numeric_literal(right):
        left = f"SAFE_CAST({left} AS FLOAT64)"
    elif _is_json_string_expr(right) and _is_numeric_literal(left):
        right = f"SAFE_CAST({right} AS FLOAT64)"

    if op in comparison_ops:
        sql_op = comparison_ops[op]

        # (a == 'y') == false would emit `a = 'y' = FALSE`, which BigQuery
        # rejects. Parenthesise nested comparisons. Detected from the AST, not
        # the rendered string: an expression may begin with "(" without being
        # wrapped, as the enrollmentsMap subquery does.
        def _is_comparison_node(n) -> bool:
            return (
                isinstance(n, BinaryExpression)
                and getattr(n.operator, "symbol", None) in comparison_ops
            )

        if _is_comparison_node(node.left):
            left = f"({left})"
        if _is_comparison_node(node.right):
            right = f"({right})"
        # JEXL uses == null / != null; BigQuery requires IS NULL / IS NOT NULL.
        # FilterExpression results (IN UNNEST) represent "found/not found":
        #   filter == null  →  NOT (filter)   [addon/pref not present]
        #   filter != null  →  filter          [addon/pref present]
        # For all other expressions use IS NULL / IS NOT NULL.
        if right == "NULL" or left == "NULL":
            expr = left if right == "NULL" else right
            is_filter_result = " IN UNNEST(" in expr.upper() or expr.startswith(
                "REGEXP_CONTAINS("
            )
            if sql_op == "=":
                return f"NOT ({expr})" if is_filter_result else f"{expr} IS NULL"
            if sql_op == "!=":
                return expr if is_filter_result else f"{expr} IS NOT NULL"
        # JSON_VALUE returns STRING; comparing to a BOOL literal is invalid.
        # 'pref'|preferenceValue == false → JSON_VALUE(...) = 'false'.
        if right in ("TRUE", "FALSE") and _is_json_string_expr(left):
            right = f"'{right.lower()}'"
        elif left in ("TRUE", "FALSE") and _is_json_string_expr(right):
            left = f"'{left.lower()}'"
        # CAST(col AS BOOL) = 'true'/'false' → CAST(col AS BOOL) = TRUE/FALSE.
        # Mobile column maps wrap BOOL columns in CAST(...AS BOOL). Comparing the
        # result to a JEXL string literal 'true'/'false' produces BOOL = STRING,
        # which BigQuery rejects. Convert the string literal back to a BOOL.
        _str_to_bool = {"'true'": "TRUE", "'false'": "FALSE"}
        if (
            right in _str_to_bool
            and _is_boolean_sql(left)
            and not _is_json_string_expr(left)
        ):
            right = _str_to_bool[right]
        elif (
            left in _str_to_bool
            and _is_boolean_sql(right)
            and not _is_json_string_expr(right)
        ):
            left = _str_to_bool[left]
        # In JEXL, pref|preferenceValue returns null when the pref is not explicitly set.
        # null != 'false' is true in JEXL — unset prefs should pass a != false check.
        # JSON_VALUE returns NULL for unset prefs; NULL != 'false' is NULL in SQL (falsy),
        # which would incorrectly exclude users on the browser default.
        # Fix: (col IS NULL OR col != 'false') matches JEXL semantics.
        _bool_strs = ("'false'", "'true'")
        if sql_op == "!=" and right in _bool_strs and _is_json_string_expr(left):
            return f"({left} IS NULL OR {left} != {right})"
        if sql_op == "!=" and left in _bool_strs and _is_json_string_expr(right):
            return f"({right} IS NULL OR {left} != {right})"
        return f"{left} {sql_op} {right}"
    if op in arithmetic_ops:
        # BigQuery has no BOOL arithmetic — cast BOOL operands to INT64.
        # Avoid double-casting if already CAST(...AS INT64).
        if _is_boolean_sql(left) and not left.upper().endswith("AS INT64)"):
            left = f"CAST({left} AS INT64)"
        if _is_boolean_sql(right) and not right.upper().endswith("AS INT64)"):
            right = f"CAST({right} AS INT64)"
        return f"({left} {arithmetic_ops[op]} {right})"
    return None


def _unary_to_sql(
    node: UnaryExpression, warnings: list[str], column_map: dict[str, str]
) -> Optional[str]:
    if node.operator.symbol == "!":
        inner = _node_to_sql(node.right, warnings, column_map)
        if inner:
            if _is_boolean_sql(inner):
                return f"NOT ({inner})"
            # NOT (string) is invalid in BigQuery — JEXL falsy means null or empty
            return f"({inner} IS NULL OR {inner} = '')"
    return None  # pragma: no cover — pyjexl only produces UnaryExpression for "!"


def _identifier_to_sql(
    node: Identifier, warnings: list[str], column_map: dict[str, str]
) -> Optional[str]:
    path = _identifier_path(node)

    if path == "null":
        return "NULL"

    # column_map takes priority — covers both direct columns and JSON_VALUE expressions.
    # KNOWN_UNTRANSLATABLE is a secondary hint for Desktop paths we know will never map.
    if _needs_newer_firefox(path):
        _add_warning(warnings, path)
        return None

    if path in column_map:
        return column_map[path]

    if _is_untranslatable(path):
        _add_warning(warnings, path)
        return None

    _add_warning(warnings, path)
    return None


def _literal_to_sql(node: Literal) -> str:
    value = node.value
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, str):
        escaped = value.replace("'", "\\'")
        return f"'{escaped}'"
    return str(value)


def _array_to_sql(
    node: ArrayLiteral, warnings: list[str], column_map: dict[str, str]
) -> Optional[str]:
    items = [_node_to_sql(item, warnings, column_map) for item in node.value]
    items = [i for i in items if i is not None]
    if not items:
        return None
    return f"({', '.join(items)})"


def _transform_to_sql(
    node: Transform, warnings: list[str], column_map: dict[str, str]
) -> Optional[str]:
    subject_path = _identifier_path(node.subject)

    # If the subject itself is untranslatable, warn about it rather than the transform
    if (
        subject_path
        and subject_path not in column_map
        and _is_untranslatable(subject_path)
    ):
        _add_warning(warnings, subject_path)
        return None

    if node.name == "date":
        # profileAgeCreated is epoch ms — return column directly for arithmetic
        if subject_path == "profileAgeCreated" and "profileAgeCreated" in column_map:
            return column_map["profileAgeCreated"]
        if subject_path == "currentDate":
            return "UNIX_MILLIS(CURRENT_TIMESTAMP())"
        if _is_monthly_activity_item(node.subject):
            item = _node_to_sql(node.subject, warnings, column_map)
            if item:
                return f"UNIX_MILLIS(SAFE.TIMESTAMP({item}))"
        _add_warning(warnings, "|date")
        return None

    if node.name == "length":
        # Mapping every item to one property keeps the array length.
        if _monthly_activity_field(node.subject) and column_map is JEXL_TO_BQ_COLUMN:
            return f"ARRAY_LENGTH(JSON_QUERY_ARRAY({_USER_MONTHLY_ACTIVITY_COL}))"
        # BigQuery has no JSON_ARRAY_LENGTH for STRING columns — metrics.object.*
        # columns are JSON strings, so use ARRAY_LENGTH(JSON_QUERY_ARRAY(...)).
        subject_sql = _node_to_sql(node.subject, warnings, column_map)
        if subject_sql:
            return f"ARRAY_LENGTH(JSON_QUERY_ARRAY({subject_sql}))"
        _add_warning(warnings, "|length")
        return None

    if node.name == "preferenceValue":
        # Desktop-only: pref data lives in a Glean metrics column that does not exist
        # in mobile BQ tables. Warn and bail when running against a mobile column map.
        if column_map is not JEXL_TO_BQ_COLUMN:
            _add_warning(warnings, "|preferenceValue")
            return None
        pref_name = _literal_value(node.subject)
        if pref_name:
            # Only the prefs in the recorder's PREFS list are written to
            # pref_values. Any other resolves to NULL and matches nobody, so
            # surface it rather than returning a confident zero. A supplied
            # default does not help: it only applies when the pref is unset,
            # and we cannot tell which clients have set it.
            if pref_name not in RecordedPrefs.for_desktop():
                _add_warning(warnings, f"'{pref_name}'|preferenceValue")
                return None
            return (
                f"JSON_VALUE({_PREF_VALUES_COL}, '$.{_normalize_pref_name(pref_name)}')"
            )
        _add_warning(warnings, "|preferenceValue")
        return None

    if node.name == "preferenceIsUserSet":
        # Desktop-only: same reasoning as preferenceValue above.
        if column_map is not JEXL_TO_BQ_COLUMN:
            _add_warning(warnings, "|preferenceIsUserSet")
            return None
        # user_set_prefs is a JSON array of pref names (using original dot notation)
        pref_name = _literal_value(node.subject)
        if pref_name:
            # Firefox only reports a pref here if a Nimbus feature can set it. For
            # any other pref this is false for every client, so warn instead.
            if pref_name not in SettablePrefs.for_desktop():
                _add_warning(warnings, f"'{pref_name}'|preferenceIsUserSet")
                return None
            return f"'{pref_name}' IN UNNEST(JSON_VALUE_ARRAY({_USER_SET_PREFS_COL}))"
        _add_warning(warnings, "|preferenceIsUserSet")
        return None

    if node.name == "regExpMatch":
        return _reg_exp_match_to_sql(node, warnings, column_map)

    if node.name == "versionCompare":
        _add_warning(warnings, "|versionCompare")
        return None

    _add_warning(warnings, f"|{node.name}")
    return None


# Lookaround, backreferences and \u escapes: JavaScript has them, RE2 does not.
_NON_RE2_REGEX = re.compile(r"\(\?<?[=!]|\\[1-9]|\\k<|\\u")


def _reg_exp_match_to_sql(
    node: Transform, warnings: list[str], column_map: dict[str, str]
) -> Optional[str]:
    args = node.args
    pattern = _literal_value(args[0]) if args else None
    flags = _literal_value(args[1]) if len(args) > 1 else ""
    if (
        not isinstance(pattern, str)
        or flags not in ("", "i")
        or _NON_RE2_REGEX.search(pattern)
        or ("'" in pattern and '"' in pattern)
    ):
        _add_warning(warnings, "|regExpMatch")
        return None
    subject = _node_to_sql(node.subject, warnings, column_map)
    if subject is None:
        return None
    if flags == "i":
        pattern = f"(?i){pattern}"
    quote = '"' if "'" in pattern else "'"
    # COALESCE: an unset value is treated as an empty string, so it never matches.
    return f"REGEXP_CONTAINS(COALESCE({subject}, ''), r{quote}{pattern}{quote})"


def _is_version_compare_node(node) -> bool:
    return isinstance(node, Transform) and node.name == "versionCompare"


def _extract_major_version(version_str: str) -> Optional[int]:
    m = _VERSION_PATTERN.match(str(version_str).strip("'\""))
    return int(m.group(1)) if m else None


def _version_compare_binary_to_sql(
    node: BinaryExpression, warnings: list[str], column_map: dict[str, str]
) -> Optional[str]:
    """version|versionCompare('X.!') <op> 0 → firefox_version <op> X"""
    return _version_compare_binary_to_sql_with(
        transform=node.left,
        op_symbol=node.operator.symbol,
        comparand_value=node.right.value,
        warnings=warnings,
        column_map=column_map,
    )


def _version_compare_binary_to_sql_reversed(
    node: BinaryExpression, warnings: list[str], column_map: dict[str, str]
) -> Optional[str]:
    # 0 <= version|versionCompare('X') → flip operands and operator, reuse same logic
    reverse_op = {
        ">=": "<=",
        ">": "<",
        "<=": ">=",
        "<": ">",
        "==": "=",
        "!=": "!=",
    }
    flipped_op = reverse_op.get(node.operator.symbol)
    if not flipped_op:
        _add_warning(warnings, "|versionCompare")
        return None

    # node.right is the versionCompare transform, node.left is the literal (e.g. 0)
    # Swap so the transform is on the left and the literal on the right
    return _version_compare_binary_to_sql_with(
        transform=node.right,
        op_symbol=flipped_op,
        comparand_value=node.left.value,
        warnings=warnings,
        column_map=column_map,
    )


def _version_compare_binary_to_sql_with(
    transform,
    op_symbol: str,
    comparand_value,
    warnings: list[str],
    column_map: dict[str, str],
) -> Optional[str]:
    if comparand_value != 0:
        _add_warning(warnings, "|versionCompare")
        return None

    subject_path = _identifier_path(transform.subject)
    if _needs_newer_firefox(subject_path):
        _add_warning(warnings, subject_path)
        return None
    if subject_path == "version":
        version_col = column_map.get("firefoxVersion")
    elif subject_path and subject_path in column_map:
        version_col = column_map[subject_path]
    else:
        _add_warning(warnings, subject_path or "|versionCompare")
        return None

    if version_col is None:
        _add_warning(warnings, "|versionCompare")
        return None

    if not transform.args:
        _add_warning(warnings, "|versionCompare")
        return None

    version_arg = transform.args[0]
    version_str = version_arg.value if isinstance(version_arg, Literal) else None
    if subject_path == "newtabAddonVersion":
        sql = _full_version_compare_sql(version_col, op_symbol, version_str)
        if sql is None:
            _add_warning(warnings, "|versionCompare")
        return sql

    major = _extract_major_version(version_str) if version_str else None

    if major is None:
        _add_warning(warnings, "|versionCompare")
        return None

    op_map = {">=": ">=", ">": ">", "<=": "<=", "<": "<", "==": "=", "!=": "!="}
    sql_op = op_map.get(op_symbol)
    if sql_op is None:
        _add_warning(warnings, "|versionCompare")
        return None

    # appVersion is a dotted STRING (e.g. "155.0.1") on mobile; extract the major
    # version as INT64 so the comparison is type-safe in BigQuery. Compared against
    # the mapped expression rather than a column name, since mobile attributes
    # resolve to JSON_VALUE(...) lookups rather than bare columns.
    if version_col == _APP_VERSION_SQL:
        lhs = f"SAFE_CAST(SPLIT({version_col}, '.')[SAFE_OFFSET(0)] AS INT64)"
    else:
        lhs = version_col
    return f"{lhs} {sql_op} {major}"


_FULL_VERSION_PARTS = 4


def _full_version_compare_sql(
    version_col: str, op_symbol: str, version_str: Optional[str]
) -> Optional[str]:
    # Compared part by part, not by major version. Zero-padding makes the strings
    # sort in version order.
    parts = str(version_str or "").split(".")
    sql_op = {">=": ">=", ">": ">", "<=": "<=", "<": "<", "==": "=", "!=": "!="}.get(
        op_symbol
    )
    if (
        sql_op is None
        or not 0 < len(parts) <= _FULL_VERSION_PARTS
        or not all(part.isdigit() for part in parts)
    ):
        return None
    padded = [*parts, *["0"] * (_FULL_VERSION_PARTS - len(parts))]
    literal = ".".join(f"{int(part):020d}" for part in padded)
    column = (
        "ARRAY_TO_STRING(ARRAY(SELECT FORMAT('%020d', COALESCE(SAFE_CAST("
        f"SPLIT({version_col}, '.')[SAFE_OFFSET(i)] AS INT64), 0))"
        f" FROM UNNEST(GENERATE_ARRAY(0, {_FULL_VERSION_PARTS - 1})) i ORDER BY i), '.')"
    )
    return f"{column} {sql_op} '{literal}'"


def _null_guarded_path(node) -> str:
    """`X` for `(X || {})`, the null-safe wrapper targeting puts around an object."""
    if (
        isinstance(node, BinaryExpression)
        and node.operator.symbol == "||"
        and isinstance(node.right, ObjectLiteral)
        and not node.right.value
    ):
        return _identifier_path(node.left)
    return ""


def _identifier_path(node) -> str:
    if node is None:
        return ""
    if isinstance(node, Identifier):
        subject = _identifier_path(node.subject) or _null_guarded_path(node.subject)
        return f"{subject}.{node.value}" if subject else node.value
    if isinstance(node, Literal):
        return str(node.value)
    return ""


def _literal_value(node) -> Optional[str]:
    if isinstance(node, Literal) and isinstance(node.value, str):
        return node.value
    return None


def ensure_bool_sql(sql: str) -> str:
    """Coerce a SQL expression to BOOL if it is a STRING (e.g. from preferenceValue).

    Used when the expression must be a BOOL, e.g. as the argument to COUNTIF.
    """
    if _is_boolean_sql(sql):
        return sql
    return _coerce_to_bool(sql)


def _is_json_string_expr(sql: str) -> bool:
    """Returns True if the SQL expression produces a STRING value.

    Used to detect when a boolean literal (TRUE/FALSE) would cause a type mismatch
    in a comparison — e.g. JSON_VALUE(...) = FALSE should become = 'false'.
    """
    return sql.startswith(("JSON_VALUE(", "metrics.string."))


def _is_untranslatable(path: str) -> bool:
    if path in KNOWN_UNTRANSLATABLE:
        return True
    parts = path.split(".")
    return any(".".join(parts[:i]) in KNOWN_UNTRANSLATABLE for i in range(1, len(parts)))


def _coerce_to_bool(sql: str) -> str:
    """Wrap a STRING SQL expression as BOOL for use in AND/OR.

    JSON_VALUE always returns STRING. When a pref value is used as a bare
    boolean in JEXL (truthy = non-null, non-empty, non-'false'), convert it
    to a BQ BOOL comparison so AND/OR don't error on STRING types.

    Numeric literals (e.g. from JEXL patterns like `bool && 1 || 0`) are
    converted to TRUE/FALSE so they don't produce INT64 != STRING comparisons.
    """
    if _is_boolean_sql(sql):
        return sql
    # Numeric literal: non-zero is truthy in JEXL, zero is falsy.
    try:
        return "TRUE" if float(sql) != 0 else "FALSE"
    except (ValueError, TypeError):
        pass
    # For STRING expressions: treat null/empty/'false' as falsy, anything else truthy
    return f"({sql} IS NOT NULL AND {sql} != '' AND {sql} != 'false')"


def _is_boolean_sql(sql: str) -> bool:
    sql_upper = sql.upper()
    return (
        sql_upper in ("TRUE", "FALSE")
        or sql.startswith("metrics.boolean.")
        or sql_upper.endswith(("AS BOOL)", "AS BOOLEAN)"))
        or " IN UNNEST(" in sql_upper
        or " IN (" in sql_upper  # X IN (list) returns BOOL
        or " IS NULL" in sql_upper
        or " IS NOT NULL" in sql_upper
        or sql_upper.startswith(("NOT (", "REGEXP_CONTAINS("))
        or " AND " in sql_upper
        or " OR " in sql_upper
        or " = " in sql
        or " != " in sql
        or " >= " in sql
        or " <= " in sql
        or " > " in sql
        or " < " in sql
    )


def _add_warning(warnings: list[str], attribute: str):
    if attribute and attribute not in warnings:
        warnings.append(attribute)
