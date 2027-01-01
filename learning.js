(() => {
  const toolbar = document.querySelector('.learning-toolbar');
  const buttons = toolbar.querySelectorAll('button');
  const state = document.getElementById('learning-state');
  const warning = document.getElementById('learning-error');
  let panel = document.getElementById('learning-status');
  let timer, pending, lastFragment;

  const windows = document.getElementById('learning-venv');
  const pyenv = document.getElementById('learning-pyenv');
  const offline = document.getElementById('learning-offline');
  if (pyenv) {
    pyenv.parentElement.hidden = false;
    pyenv.addEventListener('change', () => { if (pyenv.checked) windows.checked = false; });
    windows.addEventListener('change', () => { if (windows.checked) pyenv.checked = false; });
  }
  if (offline) offline.parentElement.hidden = false;
  windows.parentElement.hidden = false;
  for (const row of document.querySelectorAll('.learning-command')) {
    const code = row.querySelector('code');
    const copy = row.querySelector('button');
    const args = code.textContent.slice('python'.length);
    let reset;
    function updateCommand() {
      const useCache = offline?.checked && args.startsWith(' learning.py prepare ');
      const command = useCache ? ' learning.py ' + offline.value : args;
      const python = windows.checked ? windows.value : pyenv?.checked ? pyenv.value : 'python';
      code.textContent = python + command;
      copy.textContent = 'Copy';
    }
    windows.addEventListener('change', updateCommand);
    pyenv?.addEventListener('change', updateCommand);
    offline?.addEventListener('change', updateCommand);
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
    document.getElementById('learning-workflow').hidden = name === 'archived';
    if (state.textContent !== label) state.textContent = label;
    state.dataset.state = name;
    const actions = panel.dataset.actions.split(' ');
    for (const button of buttons) {
      button.hidden = !actions.includes(button.value);
      button.disabled = false;
    }
  }

  function updatePanel(next) {
    // Keep the same filters, disclosures, table scroll offsets and keyboard focus after a poll.
    const previous = new Map();
    const elements = '[data-preserve], .account-scroll';
    const key = node => node.dataset.preserve || node.getAttribute('aria-label');
    const focusTarget = node => node.tagName === 'DETAILS' ? node.querySelector('summary') : node;
    for (const node of panel.querySelectorAll(elements)) {
      previous.set(key(node), {checked: node.checked, open: node.open,
        left: node.scrollLeft, top: node.scrollTop, focused: document.activeElement === focusTarget(node)});
    }
    panel.replaceWith(next);
    panel = next;
    for (const node of panel.querySelectorAll(elements)) {
      const old = previous.get(key(node));
      if (!old) continue;
      if (node.tagName === 'INPUT') node.checked = old.checked;
      else if (node.tagName === 'DETAILS') node.open = old.open;
      else node.scrollTo(old.left, old.top);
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
