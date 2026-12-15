import time

import pytest

from nimbus.pages.experimenter.home import HomePage
from nimbus.pages.experimenter.summary import SummaryPage
from nimbus.pages.rollouts.overview import OverviewSection
from nimbus.utils import helpers


@pytest.mark.remote_settings_launch
def test_create_new_experiment_approve_remote_settings(
    selenium,
    experiment_url,
    kinto_client,
    base_url,
    application,
    experiment_slug,
):
    helpers.create_experiment(experiment_slug, application)

    summary = SummaryPage(selenium, experiment_url).open()
    summary.launch_and_approve()

    kinto_client().approve()

    SummaryPage(selenium, experiment_url).open().wait_for_live_status()

    HomePage(selenium, base_url).open().find_in_table(experiment_slug)


@pytest.mark.remote_settings_rollouts
def test_create_new_rollout_approve_remote_settings(
    selenium,
    rollout_url,
    kinto_client,
    base_url,
    application,
    experiment_slug,
):
    helpers.create_experiment(experiment_slug, application, is_rollout=True)
    helpers.create_rollout_phases(experiment_slug)

    rollout = OverviewSection(selenium, rollout_url).open()
    rollout.transition_to_preview()
    rollout.request_enrollment()
    rollout.approve_review()

    kinto_client().approve()

    rollout.wait_for_live_status()
    rollout.wait_for_rollout_phase(1)

    HomePage(selenium, base_url).open().find_in_table(experiment_slug)


@pytest.mark.remote_settings_experiments
def test_create_new_experiment_reject_remote_settings(
    selenium,
    experiment_url,
    kinto_client,
    application,
    experiment_slug,
):
    helpers.create_experiment(experiment_slug, application)

    summary = SummaryPage(selenium, experiment_url).open()
    summary.launch_and_approve()

    kinto_client().reject()

    SummaryPage(selenium, experiment_url).open().wait_for_rejected_alert()


@pytest.mark.remote_settings_rollouts
def test_create_new_rollout_reject_remote_settings(
    selenium,
    rollout_url,
    kinto_client,
    application,
    experiment_slug,
):
    helpers.create_experiment(experiment_slug, application, is_rollout=True)
    helpers.create_rollout_phases(experiment_slug)

    rollout = OverviewSection(selenium, rollout_url).open()
    rollout.transition_to_preview()
    rollout.request_enrollment()
    rollout.approve_review()

    kinto_client().reject()

    rollout.wait_for_rejected_alert()


@pytest.mark.remote_settings_experiments
def test_end_experiment_and_approve_end_set_takeaways(
    selenium,
    experiment_url,
    kinto_client,
    application,
    experiment_slug,
):
    helpers.create_experiment(experiment_slug, application)

    summary = SummaryPage(selenium, experiment_url).open()
    summary.launch_and_approve()

    kinto_client().approve()

    summary = SummaryPage(selenium, experiment_url).open()
    summary.wait_for_live_status()
    summary.end_and_approve()

    kinto_client().approve()

    summary = SummaryPage(selenium, experiment_url).open()
    summary.wait_for_complete_status()

    takeaways = "Example takeaways summary text"
    summary.set_takeaways(takeaways, "CHANGE_COURSE")

    assert summary.takeaways_summary_text == takeaways
    assert summary.takeaways_recommendation_badge_text == "Change course"


@pytest.mark.remote_settings_rollouts
def test_end_rollout_and_approve_end(
    selenium,
    rollout_url,
    kinto_client,
    application,
    experiment_slug,
):
    helpers.create_experiment(
        experiment_slug,
        application,
        data={"firefox_min_version": helpers.ROLLOUT_REENABLE_MIN_VERSION},
        is_rollout=True,
    )
    helpers.create_rollout_phases(experiment_slug)

    rollout = OverviewSection(selenium, rollout_url).open()
    rollout.transition_to_preview()
    rollout.request_enrollment()
    rollout.approve_review()

    kinto_client().approve()

    rollout.wait_for_live_status()
    rollout.wait_for_rollout_phase(1)
    rollout.request_disable()
    rollout.approve_review()

    kinto_client().approve()

    rollout.wait_for_disabled_status()


@pytest.mark.remote_settings_experiments
def test_end_experiment_and_reject_end(
    selenium,
    experiment_url,
    kinto_client,
    application,
    experiment_slug,
):
    helpers.create_experiment(experiment_slug, application)

    summary = SummaryPage(selenium, experiment_url).open()
    summary.launch_and_approve()

    kinto_client().approve()

    summary = SummaryPage(selenium, experiment_url).open()
    summary.wait_for_live_status()
    summary.end_and_approve()

    kinto_client().reject()

    SummaryPage(selenium, experiment_url).open().wait_for_rejected_alert()


@pytest.mark.remote_settings_rollouts
def test_end_rollout_and_reject_end(
    selenium,
    rollout_url,
    kinto_client,
    application,
    experiment_slug,
):
    helpers.create_experiment(experiment_slug, application, is_rollout=True)
    helpers.create_rollout_phases(experiment_slug)

    rollout = OverviewSection(selenium, rollout_url).open()
    rollout.transition_to_preview()
    rollout.request_enrollment()
    rollout.approve_review()

    kinto_client().approve()

    rollout.wait_for_live_status()
    rollout.wait_for_rollout_phase(1)
    rollout.request_disable()
    rollout.approve_review()

    kinto_client().reject()

    rollout.wait_for_rejected_alert()


@pytest.mark.remote_settings_live_updates
def test_rollout_live_update_approve(
    selenium,
    rollout_url,
    kinto_client,
    application,
    experiment_slug,
):
    helpers.create_experiment(experiment_slug, application, is_rollout=True)
    helpers.create_rollout_phases(experiment_slug, population_percents=(50, 100))

    rollout = OverviewSection(selenium, rollout_url).open()
    rollout.transition_to_preview()
    rollout.request_enrollment()
    rollout.approve_review()

    kinto_client().approve()

    rollout.wait_for_live_status()
    rollout.wait_for_rollout_phase(1)

    rollout.request_phase_advance()
    rollout.approve_review()
    kinto_client().approve()

    rollout.wait_for_rollout_phase(2)


@pytest.mark.remote_settings_live_updates
def test_rollout_live_update_approve_and_reject(
    selenium,
    rollout_url,
    kinto_client,
    application,
    experiment_slug,
):
    helpers.create_experiment(experiment_slug, application, is_rollout=True)
    helpers.create_rollout_phases(experiment_slug, population_percents=(50, 100))

    rollout = OverviewSection(selenium, rollout_url).open()
    rollout.transition_to_preview()
    rollout.request_enrollment()
    rollout.approve_review()

    kinto_client().approve()

    rollout.wait_for_live_status()
    rollout.wait_for_rollout_phase(1)

    rollout.request_phase_advance()
    rollout.approve_review()
    kinto_client().reject()

    rollout.wait_for_rejected_alert()


@pytest.mark.remote_settings_live_updates
def test_rollout_live_update_reject_on_experimenter(
    selenium,
    rollout_url,
    kinto_client,
    application,
    experiment_slug,
):
    helpers.create_experiment(experiment_slug, application, is_rollout=True)
    helpers.create_rollout_phases(experiment_slug, population_percents=(50, 100))

    rollout = OverviewSection(selenium, rollout_url).open()
    rollout.transition_to_preview()
    rollout.request_enrollment()
    rollout.approve_review()

    kinto_client().approve()

    rollout.wait_for_live_status()
    rollout.wait_for_rollout_phase(1)

    rollout.request_phase_advance()
    rollout.reject_review("oh no")

    rollout.wait_for_rejected_alert()


@pytest.mark.remote_settings_experiments
def test_create_new_experiment_timeout_remote_settings(
    selenium,
    application,
    experiment_slug,
    experiment_url,
):
    helpers.create_experiment(experiment_slug, application)

    summary = SummaryPage(selenium, experiment_url).open()
    summary.launch_and_approve()
    summary.wait_for_timeout_alert()


@pytest.mark.remote_settings_launch
def test_create_new_experiment_publish_to_preview_and_unpublish(
    selenium,
    experiment_url,
    kinto_client,
    base_url,
    application,
    experiment_slug,
):
    timeout = time.time() + 120
    records_before = len(kinto_client(collection="nimbus-preview").get_record_data())

    helpers.create_experiment(experiment_slug, application)

    summary = SummaryPage(selenium, experiment_url).open()
    summary.launch_to_preview()

    while time.time() < timeout:
        preview_data = kinto_client(collection="nimbus-preview").get_record_data()
        if any(record.get("slug") == experiment_slug for record in preview_data):
            break
        time.sleep(15)
    else:
        pytest.fail("Experiment not published to preview in time")

    summary = SummaryPage(selenium, experiment_url).open()
    summary.back_to_draft()

    while time.time() < timeout:
        records_after = kinto_client(collection="nimbus-preview").get_record_data()
        if len(records_after) == records_before:
            break
        time.sleep(15)
    else:
        pytest.fail("Experiment not unpublished from preview in time")
