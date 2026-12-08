(() => {
  const list = document.querySelector(".signal-scroll");
  const detail = document.getElementById("setup");
  const message = document.getElementById("signal-status");
  const rows = Array.from(list.querySelectorAll(".signal-row"));
  let request;
  let saveTimer;
  let refreshTimer;

  async function loadSummary() {
    const paragraph = detail.querySelector("[data-selector-summary]");
    if (!paragraph) return;
    try {
      while (paragraph.isConnected) {
        const response = await fetch("/selector-summary", {
          method: "POST",
          headers: {"X-Selector-Decision": paragraph.dataset.selectorSummary},
          cache: "no-store",
        });
        if (!response.ok || !paragraph.isConnected) return;
        const result = await response.json();
        if (!result.pending) {
          paragraph.textContent = result.text;
          return;
        }
        await new Promise(resolve => setTimeout(resolve, 1500));
      }
    } catch {
      // The saved decision is already visible if the summary request fails.
    }
  }

  function listPosition() {
    const top = list.getBoundingClientRect().top;
    const first = rows.find(row => row.getBoundingClientRect().bottom > top);
    return {
      top: list.scrollTop,
      symbol: first?.dataset.symbol,
      offset: first ? first.getBoundingClientRect().top - top : 0,
    };
  }

  function remember() {
    clearTimeout(saveTimer);
    history.replaceState({...history.state, tickerList: listPosition()}, "");
  }

  function scheduleRefresh() {
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(() => {
      remember();
      location.reload();
    }, 60000);
  }

  function restore(view) {
    if (view) {
      const first = rows.find(row => row.dataset.symbol === view.symbol);
      list.scrollTop = first
        ? list.scrollTop + first.getBoundingClientRect().top - list.getBoundingClientRect().top - view.offset
        : view.top;
    } else {
      const selected = list.querySelector("[aria-current]");
      if (selected && selected.getBoundingClientRect().bottom > list.getBoundingClientRect().bottom) {
        list.scrollTop += selected.getBoundingClientRect().top - list.getBoundingClientRect().top;
      }
    }
  }

  restore(history.state?.tickerList);
  loadSummary();
  scheduleRefresh();
  list.addEventListener("scroll", () => {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(remember, 150);
  }, {passive: true});
  window.addEventListener("pagehide", remember);
  window.addEventListener("pageshow", () => restore(history.state?.tickerList));

  async function select(url, push) {
    scheduleRefresh();
    request?.abort();
    const controller = new AbortController();
    request = controller;
    message.textContent = "";
    try {
      const response = await fetch(url, {signal: controller.signal, cache: "no-store"});
      if (!response.ok) throw Error("Request failed");
      const next = new DOMParser().parseFromString(await response.text(), "text/html");
      const chart = next.getElementById("setup");
      if (!chart) throw Error("Missing chart");
      if (controller.signal.aborted) return;
      // The member lists, mode and removal history must match the displayed decision.
      if (chart.dataset.snapshot !== detail.dataset.snapshot) {
        if (push) location.assign(url);
        else location.reload();
        return;
      }
      if (push) {
        remember();
        history.pushState({tickerList: listPosition()}, "", url);
      }
      // Keep the list and its focused link mounted while replacing the selected chart.
      detail.replaceChildren(...chart.childNodes);
      loadSummary();
      const tabs = next.querySelector(".watchlist-tabs");
      if (tabs) document.querySelector(".watchlist-tabs").replaceWith(tabs);
      const status = next.querySelector(".selector-status");
      if (status) document.querySelector(".selector-status")?.replaceWith(status);
      detail.dispatchEvent(new Event("quotes-changed", {bubbles: true}));
      const selected = next.querySelector(".signal-row[aria-current]")?.dataset.symbol;
      for (const row of rows) {
        if (row.dataset.symbol === selected) row.setAttribute("aria-current", "true");
        else row.removeAttribute("aria-current");
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      if (!push) location.reload();
      else message.textContent = "The chart could not load. Select the symbol again to retry.";
    }
  }

  list.addEventListener("click", event => {
    const link = event.target.closest(".signal-row");
    if (!link || event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey ||
        event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (link.href !== location.href) select(link.href, true);
    else request?.abort();
  });
  window.addEventListener("popstate", () => {
    clearTimeout(saveTimer);
    restore(history.state?.tickerList);
    select(location.href, false);
  });
})();
