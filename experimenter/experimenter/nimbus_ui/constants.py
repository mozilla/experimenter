from enum import Enum, IntEnum

from django.conf import settings

from experimenter.experiments.constants import NimbusConstants


class NimbusUIConstants:
    DELIVERY_ROLLOUT = "rollout"
    DELIVERY_EXPERIMENT = "experiment"

    HYPOTHESIS_PLACEHOLDER = """
Hypothesis: If we <do this/build this/create this change in the experiment> for <these users>, then we will see <this outcome>.

We believe this because we have observed <this> via <data source, UR, survey>.

Optional - We believe this outcome will <describe impact> on <core metric>

    """.strip()  # noqa: E501

    ROLLOUT_HYPOTHESIS_PLACEHOLDER = """
Observations: We have observed <this> for <these users> via <data source, UR, survey>.

Context: <describe the problem, opportunity, or change in direction behind this rollout>.

We are rolling out <this change> to <these users>.

Optional - We expect this to <describe impact> on <core metric>.

    """.strip()

    ERROR_NAME_INVALID = "This is not a valid name."
    ERROR_NAME_TOO_LONG = (
        f"This name is too long, please shorten it to fit within "
        f"{NimbusConstants.MAX_SLUG_LEN} characters when converted to a slug."
    )
    ERROR_SLUG_DUPLICATE = "An experiment with this slug already exists."
    ERROR_SLUG_DUPLICATE_BRANCH = "A branch with this slug already exists."

    ERROR_HYPOTHESIS_PLACEHOLDER = "Please enter a hypothesis."
    ERROR_NAME_MAPS_TO_EXISTING_SLUG = (
        "Name maps to a pre-existing slug, please choose another name."
    )
    ERROR_TAG_DUPLICATE_NAME = "Tag with this Name already exists."
    ERROR_INVALID_STATE_TRANSITION = (
        "Cannot perform this action: experiment must be in state {required_state}, "
        "but is currently in state {current_state}."
    )
    ERROR_INVALID_ROLLOUT_LAUNCH = (
        "Resolve all rollout setup issues before requesting or approving this change."
    )
    ERROR_INVALID_DISABLED_TRANSITION = (
        "Cannot perform this action: only rollouts may be disabled."
    )
    ERROR_INVALID_PHASELESS_ROLLOUT_DISABLED_TRANSITION = (
        "Cannot perform this action: only rollouts with phases may be disabled."
    )
    ERROR_ROLLOUT_REENABLE_REQUIRES_CURRENT_PHASE = (
        "Cannot duplicate the final phase because this rollout has no current phase."
    )
    ERROR_ROLLOUT_REENABLE_UNSUPPORTED_VERSION = (
        "Cannot perform this action: this rollout targets Firefox versions that do "
        "not support re-enabling a rollout that has been disabled."
    )

    RISK_MESSAGE_URL = "https://mozilla-hub.atlassian.net/wiki/spaces/FIREFOX/pages/208308555/Message+Consult+Creation"
    REVIEW_URL = "https://experimenter.info/getting-started/for-reviewers"
    REVIEWER_ONBOARDING_URL = (
        "https://experimenter.info/getting-started/for-reviewers/"
        "#onboarding-for-new-reviewers-l3"
    )
    REVIEW_PRIVILEGES_REQUIRED_TEXT = (
        "Review privileges are required to approve or reject requests."
    )
    VALIDATING_EXPERIMENTS_URL = (
        "https://experimenter.info/data-analysis/validating-experiments/"
    )
    UNENROLLMENT_SPIKE_THRESHOLD_DISPLAY = "10%"
    SRM_P_VALUE_THRESHOLD_DISPLAY = "0.001"

    SLACK_NIMBUS_CHANNEL = settings.SLACK_NIMBUS_CHANNEL
    ASK_EXPERIMENTER_SLACK_CHANNEL = "ask-experimenter"

    ARCHIVE_DISABLED_TOOLTIP = (
        "Rollouts can only be archived when in Draft, Disabled, or Complete."
    )

    PUBLIC_DESCRIPTION_TEXT = "This description will be public to users on about:studies"
    RISK_AI_TEXT = (
        "Note: Selecting Yes will exclude all users that have opted out of "
        "AI functionality."
    )

    MONITORING_CARD_TITLE = "Enrollment Monitoring"
    MONITORING_ROLLOUT_ENDED_MESSAGE = (
        "This rollout has ended. Monitoring data reflects the last update "
        "before the rollout concluded."
    )
    MONITORING_ENDED_MESSAGE = {
        DELIVERY_ROLLOUT: MONITORING_ROLLOUT_ENDED_MESSAGE,
        DELIVERY_EXPERIMENT: (
            "This experiment has ended. Monitoring data reflects the last update "
            "before the experiment concluded."
        ),
    }
    MONITORING_SECTION_UNENROLLMENT = "Unenrollment"
    MONITORING_SECTION_SRM = "Sample Ratio Mismatch (SRM)"
    MONITORING_SRM_SUBTITLE = "branches enrolling at unexpected ratios may indicate a bug"
    MONITORING_DASHBOARD_LINK_TEXT = "Check the Live Monitoring Dashboard."
    MONITORING_SRM_SPIKE_DETAIL = (
        "Branches are not at the expected distribution. Please review the experiment."
    )
    MONITORING_SRM_HEALTHY_DETAIL = "Branches are at the expected distribution."
    MONITORING_UNENROLLMENT_HEALTHY_DETAIL = (
        "within a healthy range — below the alert threshold."
    )

    POPULATION_SIZING_CARD_TITLE = "Audience Size Estimate"
    AUDIENCE_OVERLAP_WARNING = (
        "https://experimenter.info/advanced/warnings#audience-overlap"
    )

    # --- collision_warnings card headers ---
    COLLISION_CARD_HEADER_COLLISIONS_ONLY = (
        "WARNING: The following live {target}s may conflict with this {target}:"
    )
    COLLISION_CARD_HEADER_SELF_AND_COLLISIONS = (
        "WARNING: Issues that may affect enrollment for this {target}:"
    )
    COLLISION_CARD_HEADER_SELF_ONLY = "WARNING: Issues with this {target}:"

    # --- collision_warnings reason labels ---
    COLLISION_LABEL_EXCLUDED_BY_ROLLOUT = "Excluded by this rollout"
    COLLISION_LABEL_EXCLUDED_BY_EXPERIMENT = "Excluded by this experiment"
    COLLISION_LABEL_SHARES_FEATURE = "Shares feature"
    COLLISION_LABEL_SHARES_AUDIENCE = "Shares an audience"
    COLLISION_LABEL_MATCHING_CONFIGURATION = "Has matching configuration"
    COLLISION_LABEL_SETS_SAME_PREFERENCE = "Sets the same preference"

    # --- collision_warnings reason detail tooltips ---
    COLLISION_DETAIL_EXCLUDED = (
        "Clients enrolled in this delivery are filtered out of the eligible "
        "population, which may reduce statistical power and precision. Verify "
        "the configured population proportion accounts for this."
    )
    COLLISION_DETAIL_SHARES_FEATURE = (
        "This live delivery already holds the feature slot for contested "
        "clients; this delivery will not enroll them."
    )
    COLLISION_DETAIL_SHARES_AUDIENCE = (
        "This live delivery shares the same audience, so each client can only "
        "be enrolled in one of these. This reduces the eligible population "
        "and may reduce statistical power and precision. Verify the "
        "configured population proportion accounts for this."
    )
    COLLISION_DETAIL_MATCHING_CONFIGURATION = (
        "A live rollout already exists with the same application, feature, "
        "channel, and advanced targeting. Clients meeting the targeting will "
        "enroll in one or the other, and the sizing for this rollout cannot "
        "be adjusted."
    )
    COLLISION_DETAIL_SETS_SAME_PREFERENCE = (
        "This live rollout sets the same Firefox preference as this "
        "delivery. The collision may reduce the eligible population or "
        "prevent enrollment entirely. Verify the configured population "
        "proportion accounts for this."
    )

    # --- collision_warnings per-reason learn-more URLs ---
    # Only set where the doc page directly addresses the warning. Reasons
    # without a tight-fit doc page (Shares feature, Shares an audience,
    # Targeting multiple channels) have no link until the docs are updated.
    COLLISION_LEARN_MORE_EXCLUDED = (
        "https://experimenter.info/advanced/warnings"
        "#an-experiment-excludes-other-live-deliveries"
    )
    COLLISION_LEARN_MORE_MATCHING_CONFIGURATION = (
        "https://experimenter.info/advanced/warnings#rollout-bucketing-warning"
    )
    COLLISION_LEARN_MORE_SETS_SAME_PREFERENCE = (
        "https://experimenter.info/advanced/warnings"
        "#rollouts-and-setpref-interaction-(desktop)"
    )

    # --- review serializer warning labels and learn-more URLs ---
    REVIEW_WARNING_LABELS = {
        "firefox_min_version": "Firefox version below the rollout minimum",
        "channels": "Targeting multiple channels",
        "pref_rollout_reenroll": "Rollout may re-enroll and override user pref changes",
        "reference_branch": "Feature value warning",
        "treatment_branches": "Feature value warning",
        "targeting_config_slug": "Targeting field unsupported in some versions",
        "proposed_release_date": "Release date set on a non-first-run experiment",
    }

    REVIEW_WARNING_MESSAGE_AS_LABEL = {
        "fxms_message_coenrollment",
        "messaging_control_no_message",
        "messaging_control_mismatch",
        "messaging_active_notifications",
        "messaging_frequency_group",
        "nightly_beta_history",
    }

    REVIEW_WARNING_LEARN_MORE = {
        "firefox_min_version": (
            "https://experimenter.info/advanced/rollouts"
            "#supported-platforms-and-minimum-versions"
        ),
        "pref_rollout_reenroll": COLLISION_LEARN_MORE_SETS_SAME_PREFERENCE,
    }

    TARGETING_CRITERIA_REQUEST_INFO = """If the option you need is not in the advanced
    targeting list - file a new targeting request with this link, and share the created
    request with either your feature engineering team or in #ask-experimenter
    so the new targeting can be added."""
    STICKY_ENROLLMENT_DESCRIPTION = (
        "Clients remain enrolled even if they no longer meet the targeting."
    )
    LOCALIZED_LABEL = "Does this delivery use off-train localizations?"
    ANALYSIS_INTRO = (
        "Every experiment analysis automatically includes how your experiment has "
        "impacted Retention, Search Count, and Ad Click metrics. Get more information on"
    )
    ANALYSIS_OUTCOMES_TOOLTIP = (
        "Specific metrics you would like to impact in your experiment, "
        "which will be part of the analysis."
    )
    ANALYSIS_OUTCOMES_HELP = (
        "Select the user action or feature that you are measuring with this experiment."
    )
    ANALYSIS_SEGMENTS_TOOLTIP = (
        "Select user segments if you want to view your results sliced by "
        "specific sub-groups of users."
    )
    ANALYSIS_SEGMENTS_HELP = "Select the user segments you wish to analyze."

    LOCALIZED_DESCRIPTION = (
        "For deliveries with user-facing text that Firefox doesn't already translate."
    )
    TIMELINE_TOOLTIPS = {
        "Draft": (
            "The duration from the initial draft of the experiment to its entry "
            "into either the preview or review stage."
        ),
        "Preview": ("The number of days the experiment has spent in the preview stage."),
        "Review": ("The number of days the experiment has spent in the review stage."),
        "Enrollment": (
            "The duration from the start to the end of the participant enrollment period."
        ),
        "Complete": (
            "The total number of days from the start of participant enrollment "
            "to the end of the experiment."
        ),
        "Observation": (
            "The number of days the experiment was observed after the enrollment "
            "period ended."
        ),
    }
    EXPERIMENT_ORDERING = {
        "Draft": 1,
        "Preview": 2,
        "Review": 3,
        "Enrollment": 4,
        "Observation": 5,
        "Complete": 6,
    }
    HOME_PAGE_LINKS = {
        "welcome_learn_more_url": "https://experimenter.info/workflow/overview/"
    }
    AUDIENCE_PAGE_LINKS = {
        "custom_audiences_url": "https://experimenter.info/advanced/custom-audiences#how-to-add-new-advanced-targeting",
        "targeting_criteria_request_url": "https://github.com/mozilla/experimenter/issues/new?template=targeting_request_template.yml&title=Targeting%20criteria%20request",
        "sticky_targeting_url": "https://experimenter.info/advanced/custom-audiences#sticky-targeting",
        "experimentation_office_hours_url": "https://mozilla-hub.atlassian.net/wiki/spaces/DATA/pages/6849684/Experimentation+Office+Hours",
        "population_sizing_learn_more_url": "https://experimenter.info/advanced/population-sizing#automatic-population-sizing-in-experimenter",
        "localization_url": "https://experimenter.info/workflow/localization",
    }
    OVERVIEW_PAGE_LINKS = {
        "risk_link": "https://mana.mozilla.org/wiki/display/FIREFOX/Pref-Flip+and+Add-On+Experiments#PrefFlipandAddOnExperiments-Doesthishavehighrisktothebrand?",
        "message_consult_link": "https://mozilla-hub.atlassian.net/wiki/spaces/FIREFOX/pages/208308555/Message+Consult+Creation",
        "revenue_risk_link": "https://experimenter.info/workflow/risk-mitigation#vp-sign-off",
        "partner_related_risk_link": "https://experimenter.info/workflow/risk-mitigation#legal-sign-off",
    }
    METRICS_PAGE_LINKS = {
        "metrics_hub_url": "https://mozilla.github.io/metric-hub/metrics/firefox_desktop/",
        "segment_metrics_hub_url": "https://mozilla.github.io/metric-hub/segments/firefox_desktop/",
    }
    HOME_PAGE_TOOLTIPS = {
        "draft_or_preview": """This is anything that you own or are subscribed
            to follow - which are in Draft or Preview states. Go to the link to
            check the message for the next actions needed.
        """,
        "ready_for_attention": """This is anything that you own or are subscribed to
            follow when they are in a Review state; have a change due for ending
            enrollment or ending entirely; or have ended and have no information in
            the take-aways section.
        """,
        "my_deliveries": """
            Shows all deliveries (experiments, rollouts, etc) that you are the owner of,
            subscribed to or where you are a collaborator.
            <a href="https://experimenter.info/getting-started/for-experiment-owners">Learn</a>
            how to get started.
        """,
    }
    SIDEBAR_COMMON_LINKS = {
        "Performance Reports": {
            "url": "https://protosaur.dev/perf-reports/",
            "tooltip": """Performance Reports are only created for experiments that have
            ended.""",
            "icon": "fa-solid fa-chart-line",
        },
        "Messaging Skylight": {
            "url": "https://fxms-skylight.netlify.app/complete#complete_experiments",
            "tooltip": """Messaging Skylight takes you to Skylight - the messaging team's
            tool to show message interaction details.""",
            "icon": "fa-solid fa-envelope-open-text",
        },
    }
    LIVE_MONITOR_TOOLTIP = """Live Monitoring shows enrollment/unenrollment for this
    delivery"""

    KPI_AREA = "KPI Metrics"
    OTHER_METRICS_AREA = "Other Metrics"
    NOTABLE_METRIC_AREA = "Notable Changes"
    NOTABLE_CHANGES_PRESENT_TEXT = (
        "All statistically significant changes that have occurred in the experiment"
    )
    NOTABLE_CHANGES_ABSENT_TEXT = "There are no notable changes in this experiment"
    METRIC_ERRORS_TOOLTIP = "No data available"
    METRIC_ERRORS_TITLE = "Metric unavailable"
    METRIC_ERRORS_TEXT = "Other metrics may not be affected."
    METRIC_NO_DATA_TOOLTIP = "Not available yet"
    METRIC_NO_DATA_TITLE = "Not available yet"
    METRIC_NO_DATA_TEXT = (
        "The analysis window for this metric has not been computed yet. "
        "Results will appear once it has."
    )
    FEATURE_MONITORING_CARD_TITLE = "Feature Monitoring"
    FEATURE_MONITORING_OPEN_DASHBOARD_TEXT = "Open in Grafana"
    FEATURE_MONITORING_DASHBOARD_INFO = (
        "This dashboard shows aggregate health and enrollment metrics for this "
        "feature across all live and completed rollouts."
    )
    FEATURE_MONITORING_EXAMPLE_TEXT = "Once configured, you'll get a dashboard like"
    FEATURE_MONITORING_EXAMPLE_LINK_TEXT = "this example"

    FEATURE_PAGE_LINKS = {
        "feature_learn_more_url": "https://experimenter.info/getting-started/for-experiment-owners",
        "deliveries_table_tooltip": """This shows all Nimbus experiments, rollouts, Labs
        experiences, etc. associated with your selected feature.""",
    }

    FEATURE_PAGE_TOOLTIPS = {
        "feature_changes_tooltip": """This shows any changes made to the Nimbus feature
        manifest such as code changes for the feature you have chosen.""",
        "subscribers_tooltip": """Manage users who receive notifications when this feature
        configuration changes or when experiments use this feature.""",
    }

    OVERVIEW_REFLECTION_PROMPTS = {
        "key_takeaways": """Highlight the most important learnings or patterns from this
        experiment.""",
        "next_steps": """Outline what should happen next based on these results — fixes,
        follow-ups, or future tests.""",
        "project_impact": """Set an impact rating so others can understand the scale of
        this experiment's effect.""",
    }
    HOLDBACK_LABEL = "Is this a holdback experiment?"
    HOLDBACK_HELP_TEXT = (
        "Holdback experiments continuously enroll users and run for an extended period. "
        "Analysis will automatically run each week based on a 21-day observation period, "
        "and an enrollment period encompassing the rest of the time between launch and "
        "21 days from the run date."
    )

    COENROLLMENT_NOTE = (
        "Note: This feature supports co-enrollment with other experiments/rollouts "
        "for the selected versions."
    )

    NEW_DELIVERY_LABS_DESCRIPTION = (
        "Give users early access to your experimental feature. Start a foxfooding "
        "campaign to get qualitative external feedback sooner."
    )

    KEY_TAKEAWAYS_EMPTY_TEXT = """Was your hypothesis right, wrong, or somewhere in
    between? Call out what changed in a meaningful way (ideally things that were
    statistically significant)."""

    NEXT_STEPS_EMPTY_TEXT = """Ship, stop, or iterate? If shipping, how do we roll it
    out? If iterating, what signals suggest it's worth more testing?"""

    PROJECT_IMPACT_EMPTY_TEXT = """Rate the overall business impact of this project. Did
    it shift key company metrics, or did it mainly deliver targeted learnings? Your
    rating helps teams filter, compare, and learn from experiments across the org."""

    PROJECT_IMPACT_SUBTITLES = {
        NimbusConstants.ProjectImpact.HIGH: (
            "Moved key company metrics or made visible progress toward "
            "broader goals. Worth sharing across teams or with leadership."
        ),
        NimbusConstants.ProjectImpact.MODERATE: (
            "Provided meaningful progress or insights, with impact more "
            "localized than company-wide."
        ),
        NimbusConstants.ProjectImpact.TARGETED: (
            "Met intended goals and delivered useful learnings, though "
            "it didn't shift broader metrics."
        ),
    }

    # An icon per state, so a row can be read without stopping to read the words.
    HIGHWIND_STATE_ICONS = {
        "not_started": "fa-regular fa-clock",
        "insufficient_data": "fa-solid fa-circle-info",
        "forming": "fa-solid fa-hourglass-half",
        "confident": "fa-solid fa-circle-check",
        "error": "fa-solid fa-triangle-exclamation",
    }

    # What each Highwind cell state means, since the words are not self-explanatory.
    HIGHWIND_STATE_LABELS = {
        "not_started": (
            "Not started",
            "This window has no data yet. It covers days the experiment has not reached.",
        ),
        "insufficient_data": (
            "Insufficient data",
            (
                "This window matured but there was too little data to estimate a change. "
                "A later run may still produce one."
            ),
        ),
        "forming": (
            "Forming",
            (
                "This window has matured and a change is being estimated, but the "
                "interval is still too wide to call. It narrows with each run."
            ),
        ),
        "confident": (
            "Confident",
            (
                "This window has matured and the interval no longer includes no change, "
                "so the direction can be relied on."
            ),
        ),
        "error": (
            "Error",
            "This window could not be computed and will not resolve on its own.",
        ),
    }

    HIGHWIND_HEADLINE_TOOLTIP = (
        "This metric's windows all measure the same thing, so the deepest confident "
        "one is the best answer so far. Where none is confident, the most recently "
        "matured window stands in."
    )

    # How each window's values were clipped before the statistics ran. The job derives
    # the threshold from the reference branch, so it belongs with the window rather than
    # with the metric's definition.
    HIGHWIND_WINSORIZE_LABELS = {
        "off": (
            "Not clipped",
            "Every value was used as recorded.",
        ),
        "fraction": (
            "Clipped at a quantile",
            (
                "Values above the reference branch's cut point were replaced by it, in "
                "every branch, before the statistics ran."
            ),
        ),
        "fixed": (
            "Clipped at a fixed bound",
            (
                "Values above a bound set on the metric, scaled to the window's length, "
                "were replaced by it before the statistics ran."
            ),
        ),
        "skipped": (
            "Clipping skipped",
            (
                "This metric is configured to be clipped, but the reference branch held "
                "too few units to derive a threshold, so nothing was clipped."
            ),
        ),
    }

    HIGHWIND_VALIDATION_MESSAGE = """Do not rely on these results. They come from an
    analysis pipeline that is still being validated against Jetstream, and any figure on
    this page may change or turn out to be wrong. Jetstream remains the system of
    record."""

    COMPLETE_EXPERIMENT_ERROR_MESSAGE = """Your experiment is complete, but there were
    issues computing some results. Contact Experimenter support using the button below
    for help resolving analysis errors."""

    INCOMPLETE_EXPERIMENT_ERROR_MESSAGE = """Your experiment is still running &mdash;
    some metrics aren't available yet. This usually affects early results but may
    indicate a configuration issue; see error details on the right or Contact
    Experimenter Support using the button below."""

    INVALID_EXPOSURE_DATA_MESSAGE = """Some branches are missing exposure data while
    others have them. Exposure-based analysis may be incomplete. You can still view
    available results — try switching the analysis basis to "Exposures" to inspect what's
    present, or contact Experimenter Support if you need help fixing the data.
    <a href="https://experimenter.info/data-analysis/data-topics/missing_exposures/">
    Learn more</a>"""

    CONFIG_OVERRIDES_MESSAGE = """The results shown on this page are from an analysis ran
    with at least one experiment override that affects only the analysis. The original
    <b>experiment details and description on the Summary page will not reflect this.</b>
    """

    ENROLLMENT_PHASE_MESSAGE = """Enrollment is when participants can join your
    experiment. You'll need to end it yourself once enough people have joined, or when
    the time you set for enrollment has passed — it won't close automatically."""

    OBSERVATION_PHASE_MESSAGE = """Your experiment is officially in progress, and early
    numbers are starting to come in. These results are just for checking that
    everything's running correctly — they aren't reliable for decisions until the
    monitoring period is complete.
    <a href="https://experimenter.info/workflow/monitoring">Learn more</a>"""

    MISSING_METRIC_DATA_MESSAGE = """Results for this metric are unavailable because
    some or all of the required metric data is missing."""

    HIDDEN_DAILY_METRICS = [
        NimbusConstants.RETENTION_3_DAYS,
        NimbusConstants.RETENTION_3_DAYS_DESKTOP,
    ]
    HIDDEN_WEEKLY_METRICS = [
        NimbusConstants.RETENTION_3_DAYS,
        NimbusConstants.RETENTION_3_DAYS_DESKTOP,
    ]

    QA_CARD_DESCRIPTION = {
        DELIVERY_ROLLOUT: (
            "Before launch, confirm your rollout works as expected. QA ensures your "
            "setup runs correctly through Nimbus and targets the right users."
        ),
        DELIVERY_EXPERIMENT: (
            "Before launch, confirm your experiment works as expected. QA ensures your "
            "setup runs correctly through Nimbus and targets the right users."
        ),
    }
    QA_METHOD_DESCRIPTION = """For new or complex work, request a QA review from the
    team by submitting a Jira ticket so QA can validate your setup and catch issues
    early. For smaller or low-risk changes, you can run your own check using the QA
    checklist."""
    QA_TICKET_URL = "https://mozilla-hub.atlassian.net/secure/CreateIssueDetails!init.jspa?pid=10212&issuetype=11290"

    ERROR_ROLLOUT_PLAN_NAME_REQUIRED = "Please name this rollout plan before saving it."
    ERROR_ROLLOUT_PLAN_NAME_DUPLICATE = "A rollout plan with this name already exists."
    ERROR_ROLLOUT_PLAN_PHASES_DUPLICATE = (
        "These phases are already saved as the rollout plan '{name}'."
    )
    ERROR_ROLLOUT_PLAN_FIX_ERRORS = (
        "Resolve the highlighted errors above before saving this plan."
    )
    APPLICATION_TOOLTIP = (
        "Deliveries can only target one Application at a time. Application can "
        "not be changed after a delivery is created."
    )
    ROLLOUT_REVIEW_PENDING_TOOLTIP = "A review is currently pending."
    ROLLOUT_NO_NEXT_PHASE_TOOLTIP = "There is no further phase to start."
    ROLLOUT_HAS_ISSUES_TOOLTIP = "All rollout issues must be resolved first."
    ROLLOUT_TEMPLATE_PLANS = {
        "Low risk": [100],
        "Medium risk": [1, 10, 50, 100],
        "High risk": [1, 2, 5, 10, 25, 50, 100],
    }
    ROLLOUT_ADVANCE_OBSERVATIONS_LABEL = (
        "Move to next phase of rollout if these observations occur"
    )
    ROLLOUT_PAUSE_OBSERVATIONS_LABEL = "Pause rollout if these observations occur"
    ROLLOUT_PHASE_FIELDS = ("start_date", "end_date", "population_percent")
    ROLLOUT_SCHEDULE_DATES_NOTE = (
        "Phase dates are used for planning and reminders only. Phases do not start or "
        "end automatically, so these dates are optional."
    )
    ROLLOUT_PLAN_VISIBILITY_NOTE = (
        "Saved plans are shared, so this plan will be visible to everyone creating a "
        "rollout."
    )
    ROLLOUT_PREVIEW_MESSAGE = (
        "This rollout is in Preview mode and is live for testing now. It can take up "
        "to an hour before clients receive the preview. When you're ready, request "
        "enrollment to launch."
    )
    ROLLOUT_PREVIEW_BLOCKED_TOOLTIP = (
        "Resolve the detected setup issues before previewing or launching"
    )
    ROLLOUT_ARCHIVED_TOOLTIP = (
        "This rollout is archived. Unarchive it before previewing or launching."
    )
    ROLLOUT_ARCHIVED_EDIT_TOOLTIP = (
        "This rollout is archived. Unarchive it before editing."
    )
    ARCHIVED_EDIT_TOOLTIP = {
        DELIVERY_ROLLOUT: ROLLOUT_ARCHIVED_EDIT_TOOLTIP,
        DELIVERY_EXPERIMENT: "This experiment is archived. Unarchive it before editing.",
    }
    ROLLOUT_PREVIEW_UNSUPPORTED_TOOLTIP = (
        "This rollout uses features that prevent it from being launched to preview. "
        "We highly recommend QAing this rollout on stage first."
    )
    EXPERIMENT_PREVIEW_MESSAGE = (
        "This experiment is in Preview mode and is live for testing now. It can "
        "take up to an hour before clients receive the preview."
    )
    EXPERIMENT_ARCHIVED_TOOLTIP = (
        "This experiment is archived. Unarchive it before previewing or launching."
    )
    EXPERIMENT_PREVIEW_UNSUPPORTED_TOOLTIP = (
        "This experiment uses features that prevent it from being launched to "
        "preview. We highly recommend QAing this experiment on stage first."
    )
    ROLLOUT_LIVE_MESSAGE = (
        "This rollout is live. You can advance to the next phase to adjust its "
        "population sizing, or disable it."
    )
    ROLLOUT_DISABLED_MESSAGE = (
        "This rollout is currently disabled. You can re-enable it by starting the "
        "next phase."
    )
    ROLLOUT_REENABLE_UNSUPPORTED_MESSAGE = (
        "This rollout cannot be re-enabled because Firefox Desktop versions under "
        "156 do not support re-enabling a rollout that has been disabled."
    )
    ROLLOUT_REENABLE_VERSION_WARNING = (
        "Firefox Desktop versions under 156 do not support re-enabling a rollout "
        "once it has been disabled. If this rollout is disabled, it cannot be "
        "started again."
    )
    ROLLOUT_DUPLICATE_PHASE_MESSAGE = (
        "There is no next phase to start. Accept to copy and launch the current "
        "phase again, or cancel and add a new phase in the rollout schedule."
    )
    ROLLOUT_PROMOTE_TO_EXPERIMENT_WARNING = (
        "Rollout phases, plan and observations will not be copied to the experiment."
    )

    TOAST_SAVED = "toast-saved"
    TOAST_SUBSCRIBED = "toast-subscribed"
    TOAST_UNSUBSCRIBED = "toast-unsubscribed"
    TOAST_SLACK_ENABLED = "toast-slack-enabled"
    TOAST_SLACK_DISABLED = "toast-slack-disabled"
    TOAST_EDIT_CANCELLED = "toast-edit-cancelled"
    TOAST_PREVIEW_LINK_COPIED = "toast-preview-link-copied"
    TOAST_STATUS_CHANGED = "toast-status-changed"

    TOASTS = {
        TOAST_SAVED: "Changes saved",
        TOAST_SUBSCRIBED: "Subscribed to this delivery",
        TOAST_UNSUBSCRIBED: "Unsubscribed from this delivery",
        TOAST_SLACK_ENABLED: "Review Slack notifications enabled",
        TOAST_SLACK_DISABLED: "Review Slack notifications disabled",
        TOAST_EDIT_CANCELLED: "Edit cancelled",
        TOAST_PREVIEW_LINK_COPIED: "Preview link copied to clipboard",
        TOAST_STATUS_CHANGED: (
            "This action could not be completed because the status of this "
            "delivery has changed."
        ),
    }

    ROLLOUT_CARD_FIELDS = {
        "overview": {
            "section": "Overview",
            "rows": (
                ("Name", ("name",)),
                ("Observations & Problem Space", ("hypothesis",)),
                ("Public Description", ("public_description",)),
                ("Important Links", ("documentation_links",)),
                ("Subscribers", ()),
            ),
        },
        "risks": {
            "section": "Risks",
            "rows": (
                ("AI Risk", ("risk_ai",)),
                ("Brand Perception", ("risk_brand",)),
                ("Revenue", ("risk_revenue",)),
                ("External Vendor", ("risk_partner_related",)),
                ("Messaging", ("risk_message",)),
            ),
        },
        "rollout-features": {
            "section": "Features",
            "rows": (
                ("Feature Configuration", ("feature_configs", "reference_branch")),
                ("Warn On Schema Failure", ("warn_feature_schema",)),
                ("Prevent Pref Conflicts", ("prevent_pref_conflicts",)),
                ("Screenshots", ("reference_branch_screenshots",)),
            ),
        },
        "audience": {
            "section": "Audience",
            "rows": (
                ("Channel", ("channel", "channels")),
                ("Min Version", ("firefox_min_version",)),
                ("Max Version", ("firefox_max_version",)),
                (
                    "Locales & Languages",
                    ("locales", "exclude_locales", "languages", "exclude_languages"),
                ),
                ("Countries", ("countries", "exclude_countries")),
                ("Advanced Targeting", ("targeting_config_slug",)),
                ("Targeting Expression", ("targeting",)),
                ("Required Experiments", ("required_experiments_branches",)),
                ("Excluded Experiments", ("excluded_experiments_branches",)),
                ("Sticky Enrollment", ("is_sticky",)),
                ("Localized Rollout", ("is_localized", "localizations")),
            ),
        },
        "schedule": {
            "section": "Rollout schedule",
            "rows": (
                ("Rollout Schedule", ("rollout_phases",)),
                ("Advance Observations", ("rollout_advance_observations",)),
                ("Pause Observations", ("rollout_pause_observations",)),
            ),
        },
        "signoff": {
            "section": "Sign-Offs",
            "tracked": False,
            "rows": (
                ("QA Sign-off", ("qa_signoff",)),
                ("VP Sign-off", ("vp_signoff",)),
                ("Legal Sign-off", ("legal_signoff",)),
            ),
        },
        "qa": {
            "section": "Quality Assurance",
            "tracked": False,
            "rows": (
                ("QA Status", ("qa_status",)),
                ("QA Notes", ("qa_comment",)),
            ),
        },
    }

    EXPERIMENT_CARD_FIELDS = {
        "overview": {
            "section": "Overview",
            "rows": (
                ("Name", ("name",)),
                ("Hypothesis", ("hypothesis",)),
                ("Public Description", ("public_description",)),
                ("Important Links", ("documentation_links",)),
                ("Subscribers", ()),
            ),
        },
        "plan": {
            "section": "Experiment plan",
            "rows": (
                ("Population Percent", ("population_percent",)),
                ("Expected Enrolled Clients", ("total_enrolled_clients",)),
                ("Enrollment Period", ("proposed_enrollment",)),
                ("Experiment Duration", ("proposed_duration",)),
            ),
        },
        "audience": {
            "section": "Audience",
            "rows": (
                ("Channel", ("channel", "channels")),
                ("Min Version", ("firefox_min_version",)),
                ("Max Version", ("firefox_max_version",)),
                ("New Tab Addon Minimum Version", ("newtab_addon_min_version",)),
                (
                    "Locales & Languages",
                    ("locales", "exclude_locales", "languages", "exclude_languages"),
                ),
                ("Countries", ("countries", "exclude_countries")),
                ("Advanced Targeting", ("targeting_config_slug",)),
                ("Targeting Expression", ("targeting",)),
                ("Required Experiments", ("required_experiments_branches",)),
                ("Excluded Experiments", ("excluded_experiments_branches",)),
                ("Sticky Enrollment", ("is_sticky",)),
                ("Localized Experiment", ("is_localized", "localizations")),
            ),
        },
        "branches": {
            "section": "Features & Branches",
            "rows": (
                ("Features", ("feature_configs",)),
                ("Control Branch", ("reference_branch",)),
                ("Treatment Branches", ("treatment_branches",)),
                ("Warn On Schema Failure", ("warn_feature_schema",)),
                ("Equal Branch Ratio", ("equal_branch_ratio",)),
                ("Prevent Pref Conflicts", ("prevent_pref_conflicts",)),
                ("Holdback", ("is_holdback",)),
            ),
        },
        "analysis": {
            "section": "Analysis",
            "rows": (
                ("Outcomes", ("outcomes",)),
                ("Segments", ("segments",)),
            ),
        },
        "signoff": ROLLOUT_CARD_FIELDS["signoff"],
        "risks": ROLLOUT_CARD_FIELDS["risks"],
        "qa": ROLLOUT_CARD_FIELDS["qa"],
    }

    CARD_ICONS = {
        "monitoring": "fa-regular fa-chart-bar",
        "population_sizing": "fa-solid fa-user-group",
        "schedule": "fa-regular fa-calendar-days",
        "plan": "fa-regular fa-calendar-days",
        "preview": "fa-regular fa-eye",
        "overview": "fa-regular fa-file-lines",
        "risks": "fa-regular fa-flag",
        "signoff": "fa-regular fa-square-check",
        "audience": "fa-regular fa-circle-user",
        "analysis": "fa-solid fa-chart-line",
        "rollout-features": "fa-regular fa-lightbulb",
        "branches": "fa-solid fa-code-branch",
        "qa": "fa-regular fa-clipboard",
    }

    class RolloutPhaseStatus:
        NOT_STARTED = "not_started"
        IN_PROGRESS = "in_progress"
        DISABLED = "disabled"
        COMPLETE = "complete"

        CURRENT = (IN_PROGRESS, DISABLED)
        LOCKED = (IN_PROGRESS, DISABLED, COMPLETE)

    ROLLOUT_PHASE_STATUS_DISPLAY = {
        RolloutPhaseStatus.NOT_STARTED: {
            "label": "Not started",
            "color": "secondary",
        },
        RolloutPhaseStatus.IN_PROGRESS: {
            "label": "In progress",
            "color": "primary",
        },
        RolloutPhaseStatus.DISABLED: {
            "label": "Disabled",
            "color": "dark",
        },
        RolloutPhaseStatus.COMPLETE: {
            "label": "Complete",
            "color": "success",
        },
    }

    class MetricAreaType:
        USER_SELECTED = {
            "label": "User-Selected Metric",
            "badge": "bg-primary",
            "tooltip": "Metrics selected by the experiment owner for this experiment",
        }
        DEFAULT_SECONDARY = {
            "label": "Default Secondary Metric",
            "badge": "bg-primary-subtle text-dark",
            "tooltip": """Additional metrics processed by default for all experiments.
            Not expected to be impacted as primary metrics.t""",
        }
        GUARDRAIL = {
            "label": "Guardrail Metric",
            "badge": "bg-warning text-dark",
            "tooltip": "Metrics that are expected not to be regressed by this experiment",
        }

    class ReviewRequestMessages(Enum):
        END_EXPERIMENT = "end this experiment"
        END_ENROLLMENT = "end enrollment for this experiment"
        LAUNCH_EXPERIMENT = "launch this experiment"
        LAUNCH_ROLLOUT = "launch this rollout"
        UPDATE_ROLLOUT = "update this rollout"
        END_ROLLOUT = "end this rollout"
        ADVANCE_ROLLOUT_PHASE = "advance this rollout to the next phase"
        START_ROLLOUT_PHASE = "start the next phase of this rollout"
        DISABLE_ROLLOUT = "disable this rollout"

    class CancelRequestMessages(Enum):
        END_ENROLLMENT = "Cancelled end enrollment request."
        END_EXPERIMENT = "Cancelled end experiment request."
        UPDATE_ROLLOUT = "Cancelled update rollout."

    class ExposuresStatus(IntEnum):
        NO_EXPOSURES = 0
        VALID = 1
        INVALID = 2


def _get_qa_status_icon_map():
    from experimenter.experiments.constants import NimbusConstants

    return {
        NimbusConstants.QAStatus.NOT_SET: {
            "icon": "fa-regular fa-circle-question",
            "color": "",
        },
        NimbusConstants.QAStatus.GREEN: {
            "icon": "fa-regular fa-circle-check",
            "color": "text-success",
        },
        NimbusConstants.QAStatus.SELF_GREEN: {
            "icon": "fa-solid fa-check",
            "color": "text-success",
        },
        NimbusConstants.QAStatus.YELLOW: {
            "icon": "fa-regular fa-circle-pause",
            "color": "text-warning",
        },
        NimbusConstants.QAStatus.SELF_YELLOW: {
            "icon": "fa-regular fa-circle-pause",
            "color": "text-warning",
        },
        NimbusConstants.QAStatus.RED: {
            "icon": "fa-regular fa-circle-xmark",
            "color": "text-danger",
        },
        NimbusConstants.QAStatus.SELF_RED: {
            "icon": "fa-regular fa-circle-xmark",
            "color": "text-danger",
        },
    }


def _get_channel_icon_map():
    from experimenter.experiments.constants import NimbusConstants

    return {
        NimbusConstants.Channel.NO_CHANNEL: {
            "icon": "fa-regular fa-circle-question",
            "color": "text-muted",
        },
        NimbusConstants.Channel.UNBRANDED: {
            "icon": "fa-solid fa-globe",
            "color": "text-secondary",
        },
        NimbusConstants.Channel.NIGHTLY: {
            "icon": "fa-brands fa-firefox",
            "color": "text-info",
        },
        NimbusConstants.Channel.BETA: {
            "icon": "fa-brands fa-firefox",
            "color": "text-primary",
        },
        NimbusConstants.Channel.RELEASE: {
            "icon": "fa-brands fa-firefox",
            "color": "text-success",
        },
        NimbusConstants.Channel.ESR: {
            "icon": "fa-brands fa-firefox",
            "color": "text-info",
        },
        NimbusConstants.Channel.TESTFLIGHT: {
            "icon": "fa-solid fa-plane",
            "color": "text-primary",
        },
        NimbusConstants.Channel.AURORA: {
            "icon": "fa-solid fa-bolt",
            "color": "text-warning",
        },
        NimbusConstants.Channel.DEVELOPER: {
            "icon": "fa-solid fa-code",
            "color": "text-secondary",
        },
        NimbusConstants.Channel.STAGING: {
            "icon": "fa-solid fa-cog",
            "color": "text-muted",
        },
        NimbusConstants.Channel.PRODUCTION: {
            "icon": "fa-solid fa-star",
            "color": "text-success",
        },
    }


def _get_application_icon_map():
    from experimenter.experiments.constants import NimbusConstants

    return {
        NimbusConstants.Application.DESKTOP: {
            "icon": "fa-fw fa-solid fa-computer",
            "color": "text-primary",
        },
        NimbusConstants.Application.FENIX: {
            "icon": "fa-fw fa-brands fa-android",
            "color": "text-success",
        },
        NimbusConstants.Application.IOS: {
            "icon": "fa-fw fa-brands fa-apple",
            "color": "text-secondary",
        },
        NimbusConstants.Application.MONITOR: {
            "icon": "fa-fw fa-solid fa-shield-alt",
            "color": "text-info",
        },
        NimbusConstants.Application.FXA: {
            "icon": "fa-fw fa-solid fa-user-circle",
            "color": "text-primary",
        },
        NimbusConstants.Application.DEMO_APP: {
            "icon": "fa-fw fa-solid fa-flask",
            "color": "text-danger",
        },
        NimbusConstants.Application.EXPERIMENTER: {
            "icon": "fa-fw fa-solid fa-vial",
            "color": "text-purple",
        },
    }


def _get_status_icon_map():
    from experimenter.experiments.constants import NimbusConstants

    return {
        NimbusConstants.Status.DRAFT: {
            "icon": "fa-regular fa-file-lines",
            "color": "text-muted",
        },
        NimbusConstants.Status.PREVIEW: {
            "icon": "fa-regular fa-eye",
            "color": "text-info",
        },
        NimbusConstants.Status.LIVE: {
            "icon": "fa-solid fa-play",
            "color": "text-success",
        },
        NimbusConstants.Status.COMPLETE: {
            "icon": "fa-solid fa-flag-checkered",
            "color": "text-primary",
        },
        NimbusConstants.PublishStatus.REVIEW: {
            "icon": "fa-regular fa-hourglass-half",
            "color": "text-warning",
        },
    }


def _get_type_icon_map():
    from experimenter.experiments.constants import NimbusConstants

    return {
        NimbusConstants.HomeTypeChoices.EXPERIMENT: {
            "icon": "fa-solid fa-chart-line",
            "color": "text-primary",
            "bg": "bg-primary-subtle",
            "label": NimbusConstants.HomeTypeChoices.EXPERIMENT.value,
        },
        NimbusConstants.HomeTypeChoices.ROLLOUT: {
            "icon": "fa-solid fa-rocket",
            "color": "text-success",
            "bg": "bg-success-subtle",
            "label": NimbusConstants.HomeTypeChoices.ROLLOUT.value,
        },
        NimbusConstants.HomeTypeChoices.LABS: {
            "icon": "fa-solid fa-flask",
            "color": "text-warning-emphasis",
            "bg": "bg-warning-subtle",
            "label": NimbusConstants.HomeTypeChoices.LABS.value,
        },
    }


def _get_schema_diff_size_config():
    return {
        "thresholds": {
            "small": 3,
            "medium": 10,
        },
        "labels": {
            "no_changes": {
                "text": "No Changes",
                "badge_class": "badge bg-success",
            },
            "small": {
                "text": "Small",
                "badge_class": "badge bg-primary",
            },
            "medium": {
                "text": "Medium",
                "badge_class": "badge bg-warning",
            },
            "large": {
                "text": "Large",
                "badge_class": "badge bg-danger",
            },
            "first_version": {
                "text": "First Version",
                "badge_class": "badge bg-secondary",
            },
        },
    }


QA_STATUS_ICON_MAP = _get_qa_status_icon_map()
CHANNEL_ICON_MAP = _get_channel_icon_map()
APPLICATION_ICON_MAP = _get_application_icon_map()
STATUS_ICON_MAP = _get_status_icon_map()
TYPE_ICON_MAP = _get_type_icon_map()
SCHEMA_DIFF_SIZE_CONFIG = _get_schema_diff_size_config()

# Icon filter type constants for template tags
QA_ICON_FILTER_TYPE = "qa_icon_info"
CHANNEL_ICON_FILTER_TYPE = "channel_icon_info"
APPLICATION_ICON_FILTER_TYPE = "application_icon_info"
STATUS_ICON_FILTER_TYPE = "status_icon_info"

# Represents the minimum width percentage for the bar in metric popout cards to
# adjust number bounds and prevent overlapping
METRICS_MIN_BOUNDS_WIDTH = 22
