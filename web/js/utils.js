export function formatElapsed(startedAt, endedAt = null) {
  if (!startedAt) return '--';
  const secs = Math.floor((endedAt || Date.now() / 1000) - startedAt);
  if (secs < 0) return '--';
  if (secs < 3600) {
    const m = Math.floor(secs / 60);
    const s = secs % 60;
    return `${m}m ${s}s`;
  }
  const h = Math.floor(secs / 3600);
  const m = Math.floor((secs % 3600) / 60);
  return `${h}h ${m}m`;
}

export function truncate(text, maxLen) {
  if (!text) return '';
  return text.length > maxLen ? text.slice(0, maxLen) + '...' : text;
}

export function repoShortName(url) {
  if (!url) return '';
  const m = url.match(/github\.com\/(.+?)(?:\.git)?$/);
  return m ? m[1] : url;
}

export function escapeHtml(str) {
  if (!str) return '';
  const el = document.createElement('span');
  el.textContent = str;
  return el.innerHTML.replace(/"/g, '&quot;');
}

/** Botão para o Pull Request; vazio enquanto ele não existe. */
export function prLink(url, className) {
  if (!/^https:\/\//.test(url || '')) return '';
  const number = (url.match(/\/pull\/(\d+)/) || [])[1];
  return `<a class="${className}" href="${escapeHtml(url)}" target="_blank" rel="noopener">Abrir PR${number ? ' #' + number : ''} \u2197</a>`;
}

/** Faz Enter e Espaço valerem como clique em ``el`` (não nos botões dentro dele). */
export function clickOnKeys(el, selector) {
  el.addEventListener('keydown', (e) => {
    if ((e.key !== 'Enter' && e.key !== ' ') || !e.target.matches(selector)) return;
    e.preventDefault();
    e.target.click();
  });
}

export function showToast(message) {
  const el = document.createElement('div');
  el.className = 'toast';
  el.setAttribute('role', 'alert');
  el.textContent = message;
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 6000);
}
