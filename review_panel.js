(() => {
  const langfuseCloud = new Set([
    "cloud.langfuse.com", "us.cloud.langfuse.com", "jp.cloud.langfuse.com", "hipaa.cloud.langfuse.com"
  ]);

  function traceLink(status, href, label) {
    const link = document.createElement("a");
    link.href = href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = label;
    status.append(" · ", link);
  }

  function showTrace(status, result) {
    if (result.trace_status === "accepted" &&
        typeof result.trace_id === "string" && /^trace_[a-f0-9]{32}$/.test(result.trace_id)) {
      traceLink(status, "https://platform.openai.com/logs/trace?trace_id=" + result.trace_id,
                "View trace on OpenAI");
    } else if (result.trace_status === "disabled") {
      status.append(" · OpenAI tracing was off for this run.");
    } else if (result.trace_status) {
      status.append(" · OpenAI trace unavailable.");
    } else if (result.status === "ready" && !result.langfuse_status) {
      status.append(" · This cached review has no trace.");
    }

    const id = result.langfuse_trace_id;
    if (result.langfuse_status === "accepted" &&
        typeof id === "string" && /^[a-f0-9]{32}$/.test(id)) {
      if (langfuseCloud.has(result.langfuse_host)) {
        traceLink(status, "https://" + result.langfuse_host + "/trace/" + id, "View trace on Langfuse");
      } else {
        status.append(" · Langfuse trace ID · " + id);
      }
    } else if (result.langfuse_status) {
      status.append(" · Langfuse trace unavailable.");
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
        } else if (result.status === "pending" && ++attempts <= 120) {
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
