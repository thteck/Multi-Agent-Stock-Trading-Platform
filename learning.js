(() => {
  const toolbar = document.querySelector('.learning-toolbar');
  const buttons = toolbar.querySelectorAll('button');
  const state = document.getElementById('learning-state');
  const warning = document.getElementById('learning-error');
  let panel = document.getElementById('learning-status');
  let timer, pending;

  const windows = document.querySelector('.learning-commands input');
  windows.parentElement.hidden = false;
  for (const row of document.querySelectorAll('.learning-command')) {
    const code = row.querySelector('code');
    const copy = row.querySelector('button');
    const args = code.textContent.slice('python'.length);
    let reset;
    function updateCommand() {
      code.textContent = (windows.checked ? windows.value : 'python') + args;
      copy.textContent = 'Copy';
    }
    windows.addEventListener('change', updateCommand);
    updateCommand();
    copy.hidden = false;
    copy.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(code.textContent);
        copy.textContent = 'Copied';
      } catch {
        window.getSelection().selectAllChildren(code);
        copy.textContent = 'Ctrl+C';
      }
      clearTimeout(reset);
      reset = setTimeout(() => { copy.textContent = 'Copy'; }, 2500);
    });
  }

  function controls() {
    const name = panel.dataset.state;
    const label = name === 'empty' ? 'No data' : name[0].toUpperCase() + name.slice(1);
    if (state.textContent !== label) state.textContent = label;
    state.dataset.state = name;
    const actions = panel.dataset.actions.split(' ');
    for (const button of buttons) {
      button.hidden = !actions.includes(button.value);
      button.disabled = false;
    }
  }

  async function refresh() {
    const controller = new AbortController();
    pending = controller;
    const deadline = setTimeout(() => controller.abort(), 12000);
    try {
      const response = await fetch('/learning/status', {cache: 'no-store', signal: controller.signal});
      if (!response.ok) throw Error();
      const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
      const next = doc.getElementById('learning-status');
      if (!next) throw Error();
      if (pending !== controller) return;
      if (!panel.isEqualNode(next)) {
        const offsets = new Map();
        for (const table of panel.querySelectorAll('.account-scroll')) {
          offsets.set(table.ariaLabel, [table.scrollLeft, table.scrollTop, document.activeElement === table]);
        }
        panel.replaceWith(next);
        panel = next;
        for (const table of panel.querySelectorAll('.account-scroll')) {
          const [left, top, focused] = offsets.get(table.ariaLabel) || [0, 0, false];
          table.scrollTo(left, top);
          if (focused) table.focus({preventScroll: true});
        }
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
    clearTimeout(timer);
    if (pending) pending.abort();
    pending = null;
    for (const control of buttons) control.disabled = true;
    warning.textContent = '';
    delete warning.dataset.stale;
    try {
      const response = await fetch('/learning', {
        method: 'POST', signal: AbortSignal.timeout(15000),
        headers: {'X-Learning-Token': toolbar.dataset.token, 'X-Learning-Action': button.value}
      });
      if (response.status === 403) {
        warning.textContent = 'The control session expired. Reload this page to reconnect.';
      } else {
        const result = await response.json();
        if (!result.ok) warning.textContent = result.error || 'Training command failed.';
      }
    } catch {
      warning.textContent = 'Unable to confirm the command. Check the run status before trying again.';
    }
    await refresh();
  });
  controls();
  timer = setTimeout(refresh, 5000);
})();
