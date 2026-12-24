// The browser side of Vesper on umbrelOS: calls to the engine, and the file and
// clipboard access that the desktop app gets from the operating system.
window.vesper = (() => {
  // Browsers open at most six connections to a site. The latency sweep would
  // take them all, and every click would wait for it, so it only gets three.
  const maxProbes = 3;
  const waitingProbes = [];
  let probes = 0;

  async function rpc(name, body) {
    if (name !== 'ping_nodes') return call(name, body);
    if (probes === maxProbes) await new Promise((resume) => waitingProbes.push(resume));
    else probes += 1;
    try {
      return await call(name, body);
    } finally {
      // Hand the slot to the next probe, or give it back.
      const next = waitingProbes.shift();
      next ? next() : probes -= 1;
    }
  }

  async function call(name, body) {
    let response;
    try {
      response = await fetch(`api/rpc/${name}`, {
        method: 'POST',
        headers: { 'content-type': 'application/json', 'x-vesper': '1' },
        body,
      });
    } catch {
      return JSON.stringify({ error: 'Your Umbrel did not answer. Check your connection to it.' });
    }
    const type = response.headers.get('content-type') || '';
    if (type.includes('application/json')) return response.text();
    // Umbrel's app proxy answers with a login page once the session expired.
    return JSON.stringify({
      error: response.ok || response.status === 401
        ? 'Your Umbrel session expired. Reload this page to sign in again.'
        : `The Vesper engine answered with an error (${response.status}).`,
    });
  }

  const readImage = (file) => new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });

  function pickImage() {
    return new Promise((resolve, reject) => {
      const input = document.createElement('input');
      input.type = 'file';
      input.accept = 'image/png,image/jpeg,image/bmp';
      input.hidden = true;
      input.addEventListener('change', () => {
        const file = input.files[0];
        input.remove();
        file ? readImage(file).then(resolve, reject) : resolve(null);
      });
      input.addEventListener('cancel', () => { input.remove(); resolve(null); });
      document.body.append(input);
      input.click();
    });
  }

  async function clipboard(kind) {
    if (kind === 'text') return navigator.clipboard.readText();
    for (const item of await navigator.clipboard.read()) {
      const type = item.types.find((name) => name.startsWith('image/'));
      if (type) return readImage(await item.getType(type));
    }
    return null;
  }

  function pasteDialog(kind) {
    const image = kind === 'image';
    const dialog = document.createElement('dialog');
    dialog.className = 'vesper-paste';
    dialog.innerHTML = `
      <h2>${image ? 'Paste a QR picture' : 'Paste your server link'}</h2>
      <p>${image
    ? 'Copy a picture of the QR code, then press Ctrl+V (⌘V on a Mac) here.'
    : 'Press Ctrl+V (⌘V on a Mac) in the box, then choose Import.'}</p>
      <textarea spellcheck="false" autocomplete="off" aria-label="Paste here"></textarea>
      <footer>
        <button type="button" value="cancel">Cancel</button>
        ${image ? '' : '<button type="button" class="primary" value="ok">Import</button>'}
      </footer>`;
    const area = dialog.querySelector('textarea');
    // Flutter listens for keys on the window and would swallow them.
    for (const type of ['keydown', 'keyup', 'keypress']) {
      dialog.addEventListener(type, (event) => event.stopPropagation());
    }
    return new Promise((resolve) => {
      const finish = (value) => { resolve(value); dialog.close(); dialog.remove(); };
      dialog.addEventListener('cancel', () => finish(null));
      dialog.addEventListener('click', (event) => {
        if (event.target.value === 'cancel') finish(null);
        if (event.target.value === 'ok') finish(area.value);
      });
      area.addEventListener('paste', (event) => {
        if (!image) return;
        event.preventDefault();
        const file = [...event.clipboardData.files].find((f) => f.type.startsWith('image/'));
        if (file) readImage(file).then(finish);
      });
      document.body.append(dialog);
      dialog.showModal();
      area.focus();
    });
  }

  async function paste(kind) {
    if (window.isSecureContext && navigator.clipboard) {
      try {
        return await clipboard(kind);
      } catch {
        // Permission denied: ask for a manual paste instead.
      }
    }
    return pasteDialog(kind);
  }

  return { rpc, pickImage, paste };
})();
