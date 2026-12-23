/**
 * Linha de abas por repositório e linha de contexto do quadro.
 *
 * As abas vêm de /api/repos ("Todos" + uma por repositório) e ficam antes do botão
 * "+ Cadastrar repositório" (#btnNewRepo), que continua sendo o último item da linha.
 * A aba escolhida é lembrada no localStorage; se o repositório deixar de existir, volta
 * para "Todos". Dados externos entram só por ``textContent``, nunca como HTML.
 */

const STORAGE_KEY = 'esteira.repoTab';

let _nav = null;
let _ctx = null;
let _newBtn = null;
let _repos = [];
let _total = 0;
let _selected = null;     // id do repositório escolhido; null = "Todos"
let _onSelect = null;
let _onEditRepo = null;

function _readStored() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw === null || raw === '') return null;
    const id = Number(raw);
    return Number.isInteger(id) && id > 0 ? id : null;
  } catch {
    return null;
  }
}

function _persist() {
  try {
    if (_selected === null) localStorage.removeItem(STORAGE_KEY);
    else localStorage.setItem(STORAGE_KEY, String(_selected));
  } catch {
    // Sem localStorage (modo privado, cota): a aba só não é lembrada.
  }
}

function _normalize(repoId) {
  if (repoId === null || repoId === undefined || repoId === '') return null;
  const id = Number(repoId);
  return Number.isFinite(id) ? id : null;
}

export function initRepoTabs(navEl, contextEl, { onSelect, onEditRepo } = {}) {
  _nav = navEl;
  _ctx = contextEl;
  _newBtn = navEl.querySelector('#btnNewRepo');
  _onSelect = onSelect || null;
  _onEditRepo = onEditRepo || null;
  _selected = _readStored();

  // Um só listener delegado; Enter e Espaço já disparam click por serem <button>.
  navEl.addEventListener('click', (e) => {
    const tab = e.target.closest('button.repo-tab');
    if (!tab || !navEl.contains(tab)) return;
    selectRepoTab(_normalize(tab.dataset.repoId));
  });
  _render();
}

/** Atualiza repositórios e total; volta para "Todos" se o repo escolhido sumiu. Devolve se a seleção mudou. */
export function setRepos(repos, total) {
  _repos = Array.isArray(repos) ? repos : [];
  _total = Number(total) || 0;
  let changed = false;
  if (_selected !== null && !hasRepo(_selected)) {
    _selected = null;
    _persist();
    changed = true;
  }
  _render();
  if (changed) _onSelect?.(null);
  return changed;
}

/** Escolhe a aba (``null`` = "Todos"); um id que não está cadastrado também vira "Todos". */
export function selectRepoTab(repoId) {
  const id = _normalize(repoId);
  _selected = id !== null && hasRepo(id) ? id : null;
  _persist();
  _updatePressed();
  _renderContext();
  _nav?.querySelector('.repo-tab[aria-pressed="true"]')
    ?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  _onSelect?.(_selected);
}

export function getSelectedRepoId() {
  return _selected;
}

export function getRepo(id) {
  if (id === null || id === undefined || id === '') return null;
  return _repos.find(r => String(r.id) === String(id)) || null;
}

export function hasRepo(id) {
  return Boolean(getRepo(id));
}

// ── internos ──
function _isSelected(repoId) {
  if (repoId === null) return _selected === null;
  return _selected !== null && String(_selected) === String(repoId);
}

function _shortName(repo) {
  const full = String(repo.full_name || repo.slug || '');
  return full.split('/').pop() || full;
}

function _tab(repoId, label, count, title) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'repo-tab';
  btn.dataset.repoId = repoId === null ? '' : String(repoId);
  btn.setAttribute('aria-pressed', String(_isSelected(repoId)));
  if (title) btn.title = title;
  const name = document.createElement('span');
  name.className = 'repo-tab-name';
  name.textContent = label;
  const countEl = document.createElement('span');
  countEl.className = 'repo-tab-count';
  countEl.textContent = String(count ?? 0);
  btn.append(name, countEl);
  return btn;
}

function _render() {
  if (!_nav) return;
  // Redesenhar não pode tirar o foco de quem navega pelas abas com o teclado.
  const focused = document.activeElement?.closest?.('.repo-tab');
  const focusedId = focused && _nav.contains(focused) ? focused.dataset.repoId : undefined;

  _nav.querySelectorAll('.repo-tab').forEach(el => el.remove());
  const tabs = [
    _tab(null, 'Todos', _total, 'Tarefas de todos os repositórios'),
    ..._repos.map(repo => _tab(repo.id, _shortName(repo), repo.task_count, repo.full_name)),
  ];
  for (const tab of tabs) {
    if (_newBtn && _newBtn.parentElement === _nav) _nav.insertBefore(tab, _newBtn);
    else _nav.appendChild(tab);
  }

  if (focusedId !== undefined) {
    const again = [..._nav.querySelectorAll('.repo-tab')].find(el => el.dataset.repoId === focusedId);
    again?.focus({ preventScroll: true });
  }
  _renderContext();
}

function _updatePressed() {
  _nav?.querySelectorAll('.repo-tab').forEach((tab) => {
    tab.setAttribute('aria-pressed', String(_isSelected(_normalize(tab.dataset.repoId))));
  });
}

function _renderContext() {
  if (!_ctx) return;
  const repo = _selected === null ? null : getRepo(_selected);
  const text = document.createElement('span');
  if (!repo) {
    text.textContent = 'Tarefas de todos os repositórios cadastrados';
    _ctx.replaceChildren(text);
    return;
  }
  text.textContent = `${repo.full_name} · branch base ${repo.base_branch || 'main'}`;
  const edit = document.createElement('button');
  edit.type = 'button';
  edit.className = 'btn-repo';
  edit.textContent = 'Editar repositório';
  edit.addEventListener('click', () => _onEditRepo?.(repo));
  _ctx.replaceChildren(text, edit);
}
