/**
 * Painel lateral de repositórios: lista, cadastro (com verificação no GitHub e escolha
 * das issues abertas que viram tarefas), edição dos padrões das tarefas (inclusive a
 * opção "Continuar trazendo issues novas") e remoção. Todo texto vindo do usuário ou do
 * GitHub entra só por ``textContent`` ou ``.value``, nunca como HTML.
 */
import * as api from './api.js';
import { overlayOpened, dismissOverlay } from './overlay.js';
import { confirmAction } from './confirm-modal.js';
import { showToast } from './utils.js';

const TITLES = {
  list: 'Repositórios cadastrados',
  create: 'Cadastrar repositório',
  edit: 'Editar repositório',
};
const VERIFY_LABEL = 'Verificar no GitHub';

let _containerEl = null;
let _onChanged = null;
let _mode = 'list';     // 'list' | 'create' | 'edit'
let _repo = null;       // repositório em edição
let _verified = null;   // resposta da última verificação ok para a URL atual
let _open = false;
let _autoBranch = '';   // última branch preenchida automaticamente pela verificação
let _issues = [];       // issues abertas devolvidas pela última verificação ok

function _el(id) {
  return _containerEl.querySelector(`#${id}`);
}

export function initRepoForm(containerEl, { onChanged } = {}) {
  _containerEl = containerEl;
  _onChanged = onChanged || null;
  containerEl.innerHTML = `
    <div class="modal-overlay repo-modal" id="repoModal">
      <div class="new-task-drawer" id="repoDrawer" role="dialog" aria-modal="true" aria-labelledby="repoFormTitle">
        <div class="ntd-header">
          <div class="ntd-title" id="repoFormTitle">Repositórios cadastrados</div>
          <button type="button" class="ntd-close" id="repoClose" title="Fechar (Esc)" aria-label="Fechar">✕</button>
        </div>
        <div class="ntd-body">
          <div id="repoListView">
            <ul class="repo-list" id="repoList"></ul>
            <p class="repo-empty" id="repoListEmpty" hidden>Nenhum repositório cadastrado ainda.</p>
            <button type="button" class="action-btn primary" id="repoListNew">+ Cadastrar repositório</button>
          </div>
          <div id="repoFormView" hidden>
            <div class="field">
              <label class="field-label" for="rUrl">URL do repositório</label>
              <div class="repo-verify-row">
                <input type="url" id="rUrl" autocapitalize="off" spellcheck="false" placeholder="https://github.com/dono/repositorio">
                <button type="button" class="action-btn" id="rVerify">Verificar no GitHub</button>
              </div>
            </div>
            <p class="repo-verify-result" id="rResult" role="status" aria-live="polite" hidden></p>
            <fieldset class="repo-issues" id="rIssues" hidden><legend id="rIssuesLegend"></legend><div id="rIssuesList"></div></fieldset>
            <h3 class="repo-section-title">Padrões das tarefas deste repositório</h3>
            <div class="field">
              <label class="repo-sync-toggle" for="rSync"><input type="checkbox" id="rSync" aria-describedby="rSyncHint"><span>Continuar trazendo issues novas</span></label>
              <p class="field-hint" id="rSyncHint">A esteira consulta o GitHub de tempos em tempos e coloca as issues novas no backlog, sem iniciar nenhuma tarefa.</p>
            </div>
            <div class="field-row">
              <div class="field">
                <label class="field-label" for="rBranch">Branch base</label>
                <input type="text" id="rBranch" autocapitalize="off" spellcheck="false">
              </div>
              <div class="field">
                <label class="field-label" for="rModel">Modelo</label>
                <select id="rModel">
                  <option value="default">Default</option>
                  <option value="opus">Opus</option>
                  <option value="sonnet">Sonnet</option>
                  <option value="haiku">Haiku</option>
                </select>
              </div>
            </div>
            <div class="field-row">
              <div class="field">
                <label class="field-label" for="rEffort">Effort</label>
                <select id="rEffort">
                  <option value="low">Low</option>
                  <option value="medium" selected>Medium</option>
                  <option value="high">High</option>
                  <option value="xhigh">XHigh</option>
                  <option value="max">Max</option>
                </select>
              </div>
              <div class="field">
                <label class="field-label" for="rRetries">Tentativas (máx.)</label>
                <input type="number" id="rRetries" min="1" max="10" value="3">
              </div>
            </div>
            <div class="field-row">
              <div class="field">
                <label class="field-label" for="rCheckpoint">Checkpoint</label>
                <select id="rCheckpoint">
                  <option value="true" selected>Habilitado</option>
                  <option value="false">Desabilitado</option>
                </select>
              </div>
              <div class="field">
                <label class="field-label" for="rLint">Lint</label>
                <select id="rLint">
                  <option value="true" selected>Habilitado</option>
                  <option value="false">Desabilitado</option>
                </select>
              </div>
            </div>
            <div class="field">
              <label class="field-label" for="rCogBase">Base cognitiva (URL opcional)</label>
              <input type="url" id="rCogBase" placeholder="https://...">
            </div>
          </div>
        </div>
        <div class="ntd-footer">
          <button type="button" class="action-btn danger" id="rRemove" hidden>Remover</button>
          <button type="button" class="btn-cancel" id="rCancel">Cancelar</button>
          <button type="button" class="btn-start" id="rSubmit">Cadastrar</button>
        </div>
      </div>
    </div>
  `;

  _el('repoClose').addEventListener('click', close);
  _el('rCancel').addEventListener('click', close);
  const overlay = _el('repoModal');
  overlay.addEventListener('click', (e) => {
    if (e.target === overlay) close();
  });
  _el('repoListNew').addEventListener('click', () => openRepoCreate());
  _el('rVerify').addEventListener('click', _verify);
  _el('rSubmit').addEventListener('click', _submit);
  _el('rRemove').addEventListener('click', _remove);

  const urlInput = _el('rUrl');
  urlInput.addEventListener('input', () => {
    if (_mode !== 'create') return;
    _verified = null;
    _setResult('', null);
    _clearIssues();
    _el('rSubmit').disabled = true;
  });
  urlInput.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    e.preventDefault();
    _verify();
  });
}

// ── abrir, alternar e fechar ──
function _openOverlay() {
  _el('repoModal').classList.add('open');
  _open = true;
  overlayOpened(_hide);
}

/** Só esconde o painel (chamado pelo overlay.js no Esc e no Voltar). */
function _hide() {
  _el('repoModal').classList.remove('open');
  _open = false;
  _clearErrors();
}

function close() {
  dismissOverlay(_hide);
}

function _show(mode) {
  _mode = mode;
  const isList = mode === 'list';
  _el('repoListView').hidden = !isList;
  _el('repoFormView').hidden = isList;
  _el('repoFormTitle').textContent = TITLES[mode];
  _el('rSubmit').textContent = _submitLabel();
  _el('rSubmit').hidden = isList;
  _el('rCancel').hidden = isList;
  _el('rRemove').hidden = mode !== 'edit';
  _el('rVerify').hidden = mode !== 'create';
  _el('rUrl').readOnly = mode === 'edit';
  _clearErrors();
  if (!_open) _openOverlay();   // trocar de view com o painel aberto não empilha outro overlay
}

function _submitLabel() {
  if (_mode === 'edit') return 'Salvar alterações';
  const n = _checkedIssues().length;
  return n > 0 ? 'Cadastrar e trazer ' + n + (n === 1 ? ' issue' : ' issues') : 'Cadastrar';
}

function _updateSubmitLabel() {
  _el('rSubmit').textContent = _submitLabel();
}

// ── mensagens ──
function _setResult(text, kind) {
  const el = _el('rResult');
  el.textContent = text;
  el.classList.toggle('ok', kind === 'ok');
  el.classList.toggle('err', kind === 'err');
  el.hidden = !text;
}

function _clearErrors() {
  _containerEl.querySelectorAll('.field.error').forEach(f => f.classList.remove('error'));
  _containerEl.querySelectorAll('.error-msg').forEach(m => m.remove());
}

function _showFooterError(text) {
  const footer = _containerEl.querySelector('.ntd-footer');
  let errEl = footer.querySelector('.error-msg');
  if (!errEl) {
    errEl = document.createElement('div');
    errEl.className = 'error-msg';
    errEl.setAttribute('role', 'alert');
    footer.prepend(errEl);
  }
  errEl.textContent = text;
}

function _fieldError(id, text) {
  const el = _el(id);
  el.closest('.field').classList.add('error');
  const errEl = document.createElement('div');
  errEl.className = 'error-msg';
  errEl.textContent = text;
  el.after(errEl);
}

// ── issues abertas ──
/** Item da lista: checkbox marcado, título e número. Texto do GitHub só por ``textContent``. */
function _issueItem(issue) {
  const number = Number(issue.number);
  const label = document.createElement('label');
  label.className = 'repo-issue-item';
  const input = document.createElement('input');
  input.type = 'checkbox';
  input.checked = true;
  input.value = String(number);
  input.addEventListener('change', _updateSubmitLabel);
  const title = document.createElement('span');
  title.className = 'repo-issue-title';
  title.textContent = issue.title || `Issue #${number}`;
  const numberEl = document.createElement('span');
  numberEl.className = 'repo-issue-number';
  numberEl.textContent = `#${number}`;
  label.append(input, title, numberEl);
  return label;
}

function _renderIssues(issues) {
  const n = issues.length;
  _el('rIssuesList').replaceChildren(...issues.map(_issueItem));
  _el('rIssuesLegend').textContent = n === 1
    ? '1 issue aberta para trazer ao backlog'
    : `${n} issues abertas para trazer ao backlog`;
  _el('rIssues').hidden = n === 0;
  _updateSubmitLabel();
}

function _clearIssues() {
  _issues = [];
  _renderIssues([]);
}

/** Números das issues marcadas para virar tarefa. */
function _checkedIssues() {
  return [..._el('rIssuesList').querySelectorAll('input[type="checkbox"]:checked')]
    .map(input => Number(input.value));
}

/**
 * Números das issues mostradas na lista. O servidor só registra como ignoradas as
 * mostradas e desmarcadas: uma issue aberta depois da verificação não fica escondida.
 */
function _offeredIssues() {
  return _issues.map(issue => Number(issue.number));
}

// ── campos ──
function _removeExtraOptions() {
  _containerEl.querySelectorAll('option[data-extra]').forEach(o => o.remove());
}

function _setSelect(id, value) {
  const select = _el(id);
  if (value && ![...select.options].some(o => o.value === value)) {
    const option = document.createElement('option');
    option.value = value;
    option.textContent = value;
    option.dataset.extra = '1';
    select.appendChild(option);
  }
  select.value = value;
}

function _writeDefaults(values) {
  _removeExtraOptions();
  _el('rSync').checked = Boolean(values.sync_issues);
  _el('rBranch').value = values.base_branch ?? '';
  _setSelect('rModel', values.model || 'default');
  _setSelect('rEffort', values.effort || 'medium');
  _el('rRetries').value = String(values.retry_max ?? 3);
  _el('rCheckpoint').value = String(values.checkpoint_enabled ?? true);
  _el('rLint').value = String(values.lint_enabled ?? true);
  _el('rCogBase').value = values.cognitive_base_url || '';
}

/** Lê e valida os padrões; marca os campos inválidos e devolve ``null`` se houver erro. */
function _readDefaults() {
  const branch = _el('rBranch').value.trim();
  const retries = Number(_el('rRetries').value);
  let valid = true;
  if (!branch) {
    _fieldError('rBranch', 'Informe a branch base.');
    valid = false;
  }
  if (!Number.isInteger(retries) || retries < 1 || retries > 10) {
    _fieldError('rRetries', 'Use um número de 1 a 10.');
    valid = false;
  }
  if (!valid) {
    _containerEl.querySelector('#repoFormView .field.error')?.querySelector('input, select')?.focus();
    return null;
  }
  return {
    base_branch: branch,
    model: _el('rModel').value,
    effort: _el('rEffort').value,
    checkpoint_enabled: _el('rCheckpoint').value === 'true',
    lint_enabled: _el('rLint').value === 'true',
    retry_max: retries,
    cognitive_base_url: _el('rCogBase').value.trim(),
    sync_issues: _el('rSync').checked,
  };
}

// ── lista ──
function _repoItem(repo) {
  const item = document.createElement('li');
  item.className = 'repo-item';
  const info = document.createElement('div');
  info.className = 'repo-item-info';
  const name = document.createElement('div');
  name.className = 'repo-item-name';
  name.textContent = repo.full_name;
  const meta = document.createElement('div');
  meta.className = 'repo-item-meta';
  meta.textContent = `branch ${repo.base_branch} · ${repo.task_count ?? 0} tarefa(s)`;
  info.append(name, meta);
  const editBtn = document.createElement('button');
  editBtn.type = 'button';
  editBtn.className = 'action-btn';
  editBtn.textContent = 'Editar';
  editBtn.setAttribute('aria-label', `Editar ${repo.full_name}`);
  editBtn.addEventListener('click', () => openRepoEdit(repo));
  item.append(info, editBtn);
  return item;
}

async function _renderList() {
  try {
    const { repos } = await api.fetchRepos();
    const items = repos || [];
    _el('repoList').replaceChildren(...items.map(_repoItem));
    _el('repoListEmpty').hidden = items.length > 0;
  } catch (e) {
    _showFooterError(`Erro ao carregar repositórios: ${e.message}`);
  }
}

export function openRepoList() {
  _repo = null;
  _show('list');
  _renderList();
  _el('repoListNew').focus();
}

// ── cadastro ──
export function openRepoCreate() {
  _repo = null;
  _verified = null;
  _autoBranch = '';
  _el('rUrl').value = '';
  _writeDefaults({
    base_branch: '', model: 'default', effort: 'medium', retry_max: 3,
    checkpoint_enabled: true, lint_enabled: true, cognitive_base_url: '',
    sync_issues: true,
  });
  _setResult('', null);
  _clearIssues();
  _el('rSubmit').disabled = true;
  _show('create');
  _el('rUrl').focus();
}

async function _verify() {
  if (_mode !== 'create') return;
  _clearErrors();
  const url = _el('rUrl').value.trim();
  if (!url) {
    _verified = null;
    _setResult('Informe a URL do repositório.', 'err');
    _clearIssues();
    _el('rSubmit').disabled = true;
    return;
  }
  const btn = _el('rVerify');
  btn.disabled = true;
  btn.textContent = 'Verificando...';
  try {
    const info = await api.verifyRepo(url);
    if (_mode !== 'create' || _el('rUrl').value.trim() !== url) return;  // a URL mudou no meio
    _verified = info;
    _setResult(`Repositório ${info.full_name} encontrado, com acesso de escrita.`, 'ok');
    const branch = _el('rBranch');
    if (!branch.value.trim() || branch.value === _autoBranch) {
      branch.value = info.default_branch || '';
      _autoBranch = branch.value;
    }
    _issues = Array.isArray(info.issues) ? info.issues : [];
    _renderIssues(_issues);
    _el('rSubmit').disabled = false;
  } catch (e) {
    if (_mode !== 'create' || _el('rUrl').value.trim() !== url) return;
    _verified = null;
    _setResult(e.message, 'err');
    _clearIssues();
    _el('rSubmit').disabled = true;
  } finally {
    btn.disabled = false;
    btn.textContent = VERIFY_LABEL;
  }
}

async function _submit() {
  _clearErrors();
  if (_mode === 'create' && !_verified) {
    _setResult('Verifique o repositório no GitHub antes de cadastrar.', 'err');
    return;
  }
  const defaults = _readDefaults();
  if (!defaults) return;
  const mode = _mode;
  const editing = _repo;
  const btn = _el('rSubmit');
  btn.disabled = true;
  btn.textContent = mode === 'edit' ? 'Salvando...' : 'Cadastrando...';
  try {
    if (mode === 'create') {
      const repo = await api.createRepo({
        url: _el('rUrl').value.trim(),
        ...defaults,
        import_issues: _checkedIssues(),
        offered_issues: _offeredIssues(),
      });
      close();
      _onChanged?.(repo, 'created');
      if (repo.imported_issues > 0) {
        showToast(`${repo.imported_issues} tarefa(s) trazida(s) para o backlog`);
      }
    } else if (editing) {
      const repo = await api.updateRepo(editing.id, defaults);
      close();
      _onChanged?.(repo, 'updated');
    }
  } catch (e) {
    _showFooterError(e.message);
  } finally {
    btn.disabled = _mode === 'create' && !_verified;
    btn.textContent = _submitLabel();
  }
}

// ── edição e remoção ──
export function openRepoEdit(repo) {
  _repo = repo;
  _verified = null;
  _el('rUrl').value = repo.url || '';
  _writeDefaults(repo);
  _setResult('', null);
  _clearIssues();   // na edição a lista de issues nunca aparece
  _el('rSubmit').disabled = false;
  _show('edit');
  _el('rBranch').focus();
}

async function _remove() {
  const repo = _repo;
  if (!repo) return;
  const confirmed = await confirmAction({
    title: 'Remover repositório',
    text: `Remover ${repo.full_name} da esteira? Nada é apagado no GitHub.`,
    confirmLabel: 'Remover',
  });
  if (!confirmed) return;
  const btn = _el('rRemove');
  btn.disabled = true;
  try {
    await api.deleteRepo(repo.id);
    openRepoList();
    _onChanged?.(repo, 'deleted');
  } catch (e) {
    _showFooterError(e.message);
  } finally {
    btn.disabled = false;
  }
}
