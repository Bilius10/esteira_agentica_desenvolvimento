const BASE = '/api';

async function _fetch(path, opts = {}) {
  const res = await fetch(BASE + path, opts);
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    const error = new Error(typeof body.detail === 'string' ? body.detail : `Erro ${res.status} no servidor`);
    error.status = res.status;
    throw error;
  }
  return res.json();
}

export async function fetchHealth() {
  return _fetch('/health');
}

export async function fetchRuns(filters = {}) {
  const p = new URLSearchParams();
  if (filters.status) p.set('status', filters.status);
  if (filters.phase) p.set('phase', filters.phase);
  if (filters.repoId !== undefined && filters.repoId !== null) p.set('repo_id', String(filters.repoId));
  if (filters.limit) p.set('limit', String(filters.limit));
  if (filters.offset) p.set('offset', String(filters.offset));
  const qs = p.toString();
  return _fetch('/runs' + (qs ? '?' + qs : ''));
}

export async function fetchRunDetail(taskId) {
  return _fetch(`/runs/${taskId}`);
}

export async function fetchSummary() {
  return _fetch('/runs/summary');
}

export async function fetchContextFiles(taskId) {
  return _fetch(`/runs/${taskId}/context`);
}

export async function createRun(data) {
  return _fetch('/runs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
}

export async function updateRun(taskId, data) {
  return _fetch(`/runs/${taskId}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
}

/** Envia anexos em multipart. O navegador define o Content-Type com o boundary. */
export async function uploadAttachments(taskId, files) {
  const fd = new FormData();
  for (const file of files) fd.append('files', file, file.name);
  return _fetch(`/runs/${taskId}/attachments`, { method: 'POST', body: fd });
}

export async function deleteAttachment(taskId, name) {
  return _fetch(`/runs/${taskId}/attachments/${encodeURIComponent(name)}`, { method: 'DELETE' });
}

export async function startRun(taskId) {
  return _fetch(`/runs/${taskId}/start`, { method: 'POST' });
}

export async function stopRun(taskId) {
  return _fetch(`/runs/${taskId}/stop`, { method: 'POST' });
}

export async function resolveCheckpoint(taskId, decision, feedback = '') {
  return _fetch(`/runs/${taskId}/checkpoint`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ decision, feedback }),
  });
}

export async function retryRun(taskId) {
  return _fetch(`/runs/${taskId}/retry`, { method: 'POST' });
}

export async function deleteRun(taskId) {
  return _fetch(`/runs/${taskId}`, { method: 'DELETE' });
}

// ── repositórios cadastrados ──

/** Lista os repositórios cadastrados: ``{ repos }``. */
export async function fetchRepos() {
  return _fetch('/repos');
}

/** Confere no GitHub, sem cadastrar, se o repositório existe e aceita escrita. */
export async function verifyRepo(url) {
  return _fetch('/repos/verify', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ url }),
  });
}

export async function createRepo(data) {
  return _fetch('/repos', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
}

export async function updateRepo(repoId, data) {
  return _fetch(`/repos/${repoId}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
}

export async function deleteRepo(repoId) {
  return _fetch(`/repos/${repoId}`, {
    method: 'DELETE',
    headers: { 'Content-Type': 'application/json' },
  });
}

/** Busca agora as issues novas do repositório: ``{ imported, repo }``. */
export async function syncRepo(repoId) {
  return _fetch(`/repos/${repoId}/sync`, { method: 'POST' });
}
