(() => {
  function showTrace(status, result) {
    if (result.trace_status === "accepted" &&
        typeof result.trace_id === "string" && /^trace_[a-f0-9]{32}$/.test(result.trace_id)) {
      const link = document.createElement("a");
      link.href = "https://platform.openai.com/logs/trace?trace_id=" + result.trace_id;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = "View trace on OpenAI";
      status.append(" · ", link);
    } else if (result.trace_status === "disabled") {
      status.append(" · Tracing was off for this run.");
    } else if (result.trace_status) {
      status.append(" · OpenAI trace unavailable.");
    } else if (result.status === "ready") {
      status.append(" · This cached review has no trace.");
    }
  }

  function mountReview() {
    const panel = document.querySelector("[data-review]");
    if (!panel || panel.dataset.mounted) return;
    panel.dataset.mounted = "1";
    const status = panel.querySelector("[role=status]");
    const button = panel.querySelector("button");
    let attempts = 0;
    async function load() {
      if (!panel.isConnected) return;
      button.hidden = true;
      status.textContent = "Reviewing the daily and weekly evidence…";
      try {
        const response = await fetch("/strategy-review", {
          method: "POST",
          mode: "same-origin",
          headers: {"X-Strategy-Review": panel.dataset.review}
        });
        if (!response.ok) throw Error();
        const result = await response.json();
        if (!panel.isConnected) return;
        if (result.status === "ready") {
          for (const key of ["daily", "weekly", "reviewer"]) {
            panel.querySelector('[data-note="' + key + '"]').textContent =
              (key === "reviewer" ? "Reviewer · " : "OpenAI analyst · ") + result[key];
          }
          status.textContent = "Model · " + result.model;
        } else if (result.status === "pending" && ++attempts <= 40) {
          setTimeout(load, 3000);
        } else {
          status.textContent = ({
            disabled: "OpenAI is disabled or unconfigured. The Python results are available above.",
            busy: "Other reviews are running. Try again shortly.",
            invalid: "The evidence or explanation could not be validated.",
            pending: "The review is still running. Check again shortly."
          })[result.status] || "OpenAI review unavailable. The Python results are available above.";
          button.hidden = false;
        }
        showTrace(status, result);
      } catch {
        status.textContent = "Review unavailable. Refresh the page to try again.";
      }
    }
    button.addEventListener("click", () => { attempts = 0; load(); });
    if (panel.dataset.auto === "1") load();
    else button.hidden = false;
  }
  document.addEventListener("quotes-changed", mountReview);
  mountReview();
})();
