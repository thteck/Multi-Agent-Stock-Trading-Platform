(() => {
  const toolbar = document.querySelector('.learning-toolbar');
  const buttons = toolbar.querySelectorAll('button');
  const state = document.getElementById('learning-state');
  const warning = document.getElementById('learning-error');
  let panel = document.getElementById('learning-status');
  let timer, pending, lastFragment;

  function controls() {
    const name = panel.dataset.state;
    const label = name === 'empty' ? 'No data' : name[0].toUpperCase() + name.slice(1);
    if (state.textContent !== label) state.textContent = label;
    state.dataset.state = name;
    const actions = panel.dataset.actions.split(' ');
    const toggle = buttons[1];
    toggle.value = actions.includes('resume') ? 'resume' : 'pause';
    toggle.textContent = toggle.value === 'resume' ? 'Resume' : 'Pause';
    for (const button of buttons) button.disabled = !actions.includes(button.value);
  }

  function showBreakdown(select) {
    const rows = select.closest('section').querySelectorAll('[data-group]');
    for (const row of rows) row.hidden = row.dataset.group !== select.value;
    select.parentElement.hidden = false;
  }

  function updatePanel(next) {
    // Keep the same filters, disclosures, table scroll offsets and keyboard focus after a poll.
    const previous = new Map();
    const elements = '[data-preserve], .account-scroll';
    const key = node => node.dataset.preserve || node.getAttribute('aria-label');
    const focusTarget = node => node.tagName === 'DETAILS' ? node.querySelector('summary') : node;
    for (const node of panel.querySelectorAll(elements)) {
      previous.set(key(node), {checked: node.checked, open: node.open, value: node.value,
        left: node.scrollLeft, top: node.scrollTop, focused: document.activeElement === focusTarget(node)});
    }
    panel.replaceWith(next);
    panel = next;
    for (const node of panel.querySelectorAll(elements)) {
      const old = previous.get(key(node));
      if (node.matches('[data-breakdown]')) {
        if (old) node.value = old.value;
        if (!node.value) node.selectedIndex = 0;
        showBreakdown(node);
      }
      if (!old) continue;
      if (node.tagName === 'INPUT') node.checked = old.checked;
      else if (node.tagName === 'DETAILS') node.open = old.open;
      else if (node.classList.contains('account-scroll')) node.scrollTo(old.left, old.top);
      if (old.focused) focusTarget(node).focus({preventScroll: true});
    }
  }

  async function refresh() {
    const controller = new AbortController();
    pending = controller;
    const deadline = setTimeout(() => controller.abort(), 12000);
    try {
      const response = await fetch('/learning/status', {cache: 'no-store', signal: controller.signal});
      if (!response.ok) throw Error();
      const fragment = await response.text();
      if (pending !== controller) return;
      if (fragment !== lastFragment) {
        const doc = new DOMParser().parseFromString(fragment, 'text/html');
        const next = doc.getElementById('learning-status');
        if (!next) throw Error();
        updatePanel(next);
        lastFragment = fragment;
      }
      controls();
      if (warning.dataset.stale) {
        warning.textContent = '';
        delete warning.dataset.stale;
      }
    } catch {
      if (pending !== controller) return;
      warning.textContent = 'Update unavailable. Showing the last snapshot. Retrying automatically.';
      warning.dataset.stale = 'true';
      for (const button of buttons) button.disabled = true;
    } finally {
      clearTimeout(deadline);
      if (pending === controller) timer = setTimeout(refresh, 5000);
    }
  }

  toolbar.addEventListener('click', async event => {
    const button = event.target.closest('button');
    if (!button || button.disabled || button.hidden) return;
    if (button.value === 'test' && !window.confirm(
      'Test run ' + panel.dataset.run + ' at cycle ' + panel.dataset.cycle +
      '? This opens the reserved period once and permanently freezes training for this run. ' +
      'A qualifying model becomes the Backtesting default.')) return;
    if (button.value === 'start' && panel.dataset.state === 'completed' &&
        !window.confirm('Start a new experiment? This run will remain in the archive.')) return;
    clearTimeout(timer);
    if (pending) pending.abort();
    pending = null;
    for (const control of buttons) control.disabled = true;
    warning.textContent = '';
    delete warning.dataset.stale;
    try {
      const response = await fetch('/learning', {
        method: 'POST', signal: AbortSignal.timeout(15000),
        headers: {'X-Learning-Token': toolbar.dataset.token, 'X-Learning-Action': button.value,
                  'X-Learning-Run': panel.dataset.run, 'X-Learning-Cycle': panel.dataset.cycle}
      });
      if (response.status === 403) {
        warning.textContent = 'The control session expired. Reload this page to reconnect.';
      } else {
        const result = await response.json();
        if (!result.ok) warning.textContent = result.error || 'Training action failed.';
      }
    } catch {
      warning.textContent = 'Unable to confirm the action. Check the run status before trying again.';
    }
    await refresh();
  });
  for (const select of panel.querySelectorAll('[data-breakdown]')) showBreakdown(select);
  document.addEventListener('change', event => {
    if (event.target.matches('[data-breakdown]')) showBreakdown(event.target);
  });
  controls();
  timer = setTimeout(refresh, 5000);
})();
