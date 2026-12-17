// The metrics page: filter the metric list, and keep the outcomes and the metrics
// they cover in step with one another. The form applies the same rules on save, so
// this is for immediate feedback rather than correctness.
export const setupMetricsForm = () => {
  const outcomeMetricsScript = document.getElementById("outcome-metrics");
  const metricList = document.getElementById("metric-list");
  const search = document.getElementById("metric-search");
  const outcomes = document.getElementById("id_outcomes");

  if (!metricList) {
    return;
  }

  const outcomeMetrics = outcomeMetricsScript
    ? JSON.parse(outcomeMetricsScript.textContent)
    : {};

  const metricBox = (slug) =>
    metricList.querySelector(`input[type="checkbox"][value="${slug}"]`);

  const chosenOutcomes = () =>
    outcomes ? Array.from(outcomes.selectedOptions).map((o) => o.value) : [];

  const setOutcomeMetrics = (outcome, checked) => {
    (outcomeMetrics[outcome] || []).forEach((slug) => {
      const box = metricBox(slug);
      if (box) {
        box.checked = checked;
      }
    });
  };

  if (search) {
    search.addEventListener("input", () => {
      const term = search.value.trim().toLowerCase();
      metricList.querySelectorAll("[data-metric-name]").forEach((row) => {
        const name = row.dataset.metricName || "";
        row.classList.toggle("d-none", term !== "" && !name.includes(term));
      });
    });
  }

  if (outcomes) {
    let previous = chosenOutcomes();

    const outcomesChanged = () => {
      const current = chosenOutcomes();
      current
        .filter((outcome) => !previous.includes(outcome))
        .forEach((outcome) => setOutcomeMetrics(outcome, true));
      previous
        .filter((outcome) => !current.includes(outcome))
        .forEach((outcome) => setOutcomeMetrics(outcome, false));
      previous = current;
    };

    outcomes.addEventListener("change", outcomesChanged);
    // bootstrap-select hides the real element, so listen to its own event too.
    if (window.jQuery) {
      window.jQuery(outcomes).on("changed.bs.select", outcomesChanged);
    }
  }

  // Unchecking every metric an outcome covers drops the outcome.
  metricList.addEventListener("change", (event) => {
    if (!event.target.matches('input[type="checkbox"]') || !outcomes) {
      return;
    }
    chosenOutcomes().forEach((outcome) => {
      const covered = outcomeMetrics[outcome] || [];
      if (!covered.length) {
        return;
      }
      const anyChecked = covered.some((slug) => metricBox(slug)?.checked);
      if (!anyChecked) {
        Array.from(outcomes.options)
          .filter((option) => option.value === outcome)
          .forEach((option) => {
            option.selected = false;
          });
        if (window.jQuery) {
          window.jQuery(outcomes).selectpicker("refresh");
        }
      }
    });
  });
};
