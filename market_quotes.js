(() => {
  async function refresh(cell) {
    const symbol = cell.dataset.quoteSymbol;
    const note = cell.nextElementSibling;
    try {
      const response = await fetch("/market-quote?symbol=" + encodeURIComponent(symbol),
        {cache: "no-store", signal: AbortSignal.timeout(18000)});
      if (!response.ok) throw Error();
      const quote = await response.json();
      if (quote.symbol !== symbol || !Number.isFinite(quote.price)) throw Error();
      const stamp = new Date(quote.quote_time * 1000).toISOString().slice(0, 19).replace("T", " ");
      cell.textContent = new Intl.NumberFormat("en-US", {style: "currency", currency: quote.currency}).format(quote.price);
      note.textContent = stamp + " UTC" + (quote.source === "saved" ? " · saved quote" : "");
    } catch {
      if (!note.textContent) cell.textContent = "Unavailable";
      else if (!note.textContent.endsWith(" · refresh unavailable")) note.textContent += " · refresh unavailable";
    }
  }
  function update() {
    document.querySelectorAll("[data-quote-symbol]").forEach(refresh);
  }
  update();
  document.addEventListener("quotes-changed", update);
  window.setInterval(update, 60000);
})();
