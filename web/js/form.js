import * as api from './api.js';
import { overlayOpened, dismissOverlay } from './overlay.js';
import { openRepoCreate } from './repo-form.js';
import { repoShortName } from './utils.js';

const FIELD_IDS = ['fTitle', 'fDesc', 'fRepo', 'fBranch', 'fModel', 'fEffort', 'fRetries', 'fCheckpoint', 'fLint', 'fCogBase'];
const EXTENSIBLE_SELECTS = new Set(['fModel', 'fEffort']);

let _containerEl = null;
let _editTaskId = null;
let _onSaved = null;
let _draft = null;
let _pendingFiles = [];      // File[] escolhidos e ainda não enviados
let _savedAttachments = [];  // nomes já gravados na run em edição
let _draftFiles = null;      // _pendingFiles da Nova Tarefa enquanto o formulário edita uma run
let _limits = null;          // limites de anexos do servidor (/api/health)
let _repos = [];             // repositórios cadastrados (GET /api/repos)
let _editIssue = null;       // issue de origem da tarefa em edição (o repositório fica bloqueado)
let _completing = false;     // modo "Completar tarefa": importada de uma issue e ainda incompleta

export function initForm(containerEl) {
  _containerEl = containerEl;
  containerEl.innerHTML = `
    <div class="modal-overlay" id="newTaskModal">
      <div class="new-task-drawer">
        <div class="ntd-header">
          <div class="ntd-title" id="formTitle">Nova Tarefa</div>
          <button class="ntd-close" id="formClose" title="Fechar (Esc)">✕</button>
        </div>
        <div class="ntd-body">
          <p class="field-hint form-issue-hint" id="fIssueHint" role="note" hidden></p>
          <div class="field field-repo">
            <div class="field-label-row">
              <label class="field-label" for="fRepo">Repositório</label>
              <button type="button" class="link-btn" id="fRepoNew">+ Cadastrar repositório</button>
            </div>
            <select id="fRepo"><option value="">Selecione um repositório</option></select>
            <p class="field-hint" id="fRepoHint" hidden>Os campos abaixo já vêm com os padrões do repositório.</p>
            <div class="repo-empty" id="fRepoEmpty" hidden>Nenhum repositório cadastrado. Cadastre o primeiro para criar tarefas.</div>
          </div>
          <div class="field">
            <label class="field-label" for="fTitle">Título</label>
            <input type="text" id="fTitle" placeholder="Nome da tarefa">
          </div>
          <div class="field">
            <label class="field-label" for="fDesc">Descrição</label>
            <textarea id="fDesc" placeholder="Descreva o que deve ser feito..."></textarea>
          </div>
          <div class="field-row">
            <div class="field">
              <label class="field-label" for="fBranch">Branch Base</label>
              <input type="text" autocapitalize="off" id="fBranch" value="main">
            </div>
            <div class="field">
              <label class="field-label" for="fModel">Modelo</label>
              <select id="fModel">
                <option value="default">Default</option>
                <option value="opus">Opus</option>
                <option value="sonnet">Sonnet</option>
                <option value="haiku">Haiku</option>
              </select>
            </div>
          </div>
          <div class="field-row">
            <div class="field">
              <label class="field-label" for="fEffort">Effort</label>
              <select id="fEffort">
                <option value="low">Low</option>
                <option value="medium" selected>Medium</option>
                <option value="high">High</option>
                <option value="xhigh">XHigh</option>
                <option value="max">Max</option>
              </select>
            </div>
            <div class="field">
              <label class="field-label" for="fRetries">Tentativas (máx.)</label>
              <input type="number" id="fRetries" value="3" min="1" max="10">
            </div>
          </div>
          <div class="field-row">
            <div class="field">
              <label class="field-label" for="fCheckpoint">Checkpoint</label>
              <select id="fCheckpoint">
                <option value="true" selected>Habilitado</option>
                <option value="false">Desabilitado</option>
              </select>
            </div>
            <div class="field">
              <label class="field-label" for="fLint">Lint</label>
              <select id="fLint">
                <option value="true" selected>Habilitado</option>
                <option value="false">Desabilitado</option>
              </select>
            </div>
          </div>
          <div class="field">
            <label class="field-label" for="fFiles">Anexos (opcional)</label>
            <input type="file" id="fFiles" multiple class="file-input">
            <ul class="attach-list" id="fFileList"></ul>
          </div>
          <div class="field">
            <label class="field-label" for="fCogBase">Base Cognitiva (URL opcional)</label>
            <input type="url" id="fCogBase" placeholder="https://...">
          </div>
        </div>
        <div class="ntd-footer">
          <button class="btn-cancel" id="formCancel">Cancelar</button>
          <button class="btn-start" id="formSubmit">Criar Tarefa</button>
        </div>
      </div>
    </div>
  `;

  containerEl.querySelector('#formClose').addEventListener('click', closeForm);
  containerEl.querySelector('#formCancel').addEventListener('click', closeForm);
  containerEl.querySelector('#formSubmit').addEventListener('click', submitForm);
  containerEl.querySelector('#fRepoNew').addEventListener('click', () => openRepoCreate());
  // Só em ação do usuário: abrir uma tarefa para edição não sobrescreve os valores dela.
  containerEl.querySelector('#fRepo').addEventListener('change', _applyRepoDefaults);

  const overlay = containerEl.querySelector('#newTaskModal');
  overlay.addEventListener('click', (e) => {
    if (e.target === overlay) closeForm();
  });

  const fileInput = containerEl.querySelector('#fFiles');
  fileInput.addEventListener('change', () => {
    _addPendingFiles(fileInput.files);
    fileInput.value = '';
    _renderFiles();
  });

  // Limites para validar antes do envio; sem eles, o servidor continua validando.
  api.fetchHealth()
    .then((health) => { _limits = health?.attachments || null; })
    .catch(() => {});
}

/**
 * Abre o formulário de Nova Tarefa.
 *
 * Com ``repoId`` (aba de repositório escolhida no quadro), o repositório já vem
 * selecionado. Se o rascunho estava sem repositório ou com outro, vale o da aba e só
 * os padrões do repositório são trocados (branch, modelo, effort, tentativas,
 * checkpoint, lint e base cognitiva); título, descrição e anexos do rascunho ficam.
 * Se o rascunho já está com esse repositório, nada muda, para não perder ajustes
 * manuais nos padrões. O modo edição nunca é afetado.
 */
export function openForm(repoId = null) {
  _containerEl.querySelector('#newTaskModal').classList.add('open');
  _containerEl.querySelector('#fRepo').focus();
  overlayOpened(hideForm);
  _loadRepos().then((loaded) => {
    if (loaded && !_repos.length && _isOpen()) _containerEl.querySelector('#fRepoNew').focus();
    if (!loaded || repoId === null || repoId === undefined) return;
    if (_editTaskId !== null || !_isOpen() || !_repoById(repoId)) return;
    const select = _containerEl.querySelector('#fRepo');
    if (select.value !== String(repoId)) {
      select.value = String(repoId);
      _applyRepoDefaults();
    }
  });
}

/**
 * Abre o formulário em modo edição, preenchido com o ``task_input`` de uma run não iniciada.
 *
 * Numa tarefa trazida de uma issue, mostra o aviso de que o GitHub não muda e bloqueia o
 * repositório. Enquanto ela estiver incompleta, o formulário vira "Completar tarefa".
 */
export async function openEditForm(taskId, taskInput, onSaved) {
  if (_editTaskId === null) {
    _draft = _readValues();
    _draftFiles = _pendingFiles;
  }
  _editTaskId = taskId;
  _onSaved = onSaved;
  _editIssue = taskInput.issue || null;
  _completing = Boolean(taskInput.issue && taskInput.needs_completion);
  _clearErrors();
  const settings = taskInput.settings || {};
  _writeValues({
    fTitle: taskInput.title ?? '',
    fDesc: taskInput.description ?? '',
    fRepo: String(taskInput.repo_id ?? ''),
    fBranch: taskInput.base_branch || 'main',
    fModel: taskInput.model ?? 'default',
    fEffort: taskInput.effort ?? 'medium',
    fRetries: String(settings.retry_max ?? 3),
    fCheckpoint: String(settings.checkpoint_enabled ?? true),
    fLint: String(settings.lint_enabled ?? true),
    fCogBase: taskInput.cognitive_base_url || '',
  });
  _setRepoHint(false);
  _applyIssueLock();
  _pendingFiles = [];
  _savedAttachments = [...(taskInput.attachments || [])];
  _renderFiles();
  _setMode(true);
  _containerEl.querySelector('#newTaskModal').classList.add('open');
  _containerEl.querySelector(_completing ? '#fDesc' : '#fTitle').focus();
  overlayOpened(hideForm);

  await _loadRepos();
  if (_editTaskId !== taskId) return;   // o formulário foi fechado ou trocou de tarefa
  let repo = _repoById(taskInput.repo_id);
  if (!repo && taskInput.repo_url) {
    // Runs migradas: o task_input.json antigo não tem repo_id; vale a URL da tarefa.
    const short = repoShortName(taskInput.repo_url).replace(/\/+$/, '').toLowerCase();
    repo = _repos.find(r => String(r.full_name).toLowerCase() === short) || null;
  }
  const select = _containerEl.querySelector('#fRepo');
  select.value = repo ? String(repo.id) : '';
  if (_editIssue !== null) select.disabled = true;   // o reload das opções não desbloqueia
  _setRepoHint(Boolean(repo));
}

export function closeForm() {
  dismissOverlay(hideForm);
}

/** Recarrega o select de repositórios; com ``selectId``, escolhe esse e aplica os padrões. */
export async function reloadRepos(selectId = null) {
  await _loadRepos();
  if (selectId === null || selectId === undefined) return;
  _containerEl.querySelector('#fRepo').value = String(selectId);
  _applyRepoDefaults();
}

function _isOpen() {
  return _containerEl.querySelector('#newTaskModal').classList.contains('open');
}

/** Só esconde: fechar sem querer não perde o que foi digitado. Na edição, volta ao rascunho de Nova Tarefa. */
function hideForm() {
  _containerEl.querySelector('#newTaskModal').classList.remove('open');
  if (_editTaskId !== null) _leaveEditMode();
}

function _leaveEditMode() {
  _clearErrors();
  _containerEl.querySelectorAll('option[data-extra]').forEach(o => o.remove());
  if (_draft) _writeValues(_draft);
  _draft = null;
  _pendingFiles = _draftFiles || [];
  _draftFiles = null;
  _savedAttachments = [];
  _renderFiles();
  _editTaskId = null;
  _onSaved = null;
  _editIssue = null;
  _completing = false;
  _applyIssueLock();
  _setMode(false);
  _setRepoHint(Boolean(_repoById(_containerEl.querySelector('#fRepo').value)));
}

/**
 * Aviso da issue e bloqueio do repositório. O texto da issue entra só por ``textContent``.
 * Sem issue, esconde o aviso, mostra "+ Cadastrar repositório" e libera o select.
 */
function _applyIssueLock() {
  const hint = _containerEl.querySelector('#fIssueHint');
  const select = _containerEl.querySelector('#fRepo');
  const newRepoBtn = _containerEl.querySelector('#fRepoNew');
  if (_editIssue) {
    hint.textContent = `Título e descrição vieram da issue #${Number(_editIssue.number)}. O que você mudar aqui não altera o GitHub.`;
    hint.hidden = false;
    select.disabled = true;
    newRepoBtn.hidden = true;
    return;
  }
  hint.textContent = '';
  hint.hidden = true;
  newRepoBtn.hidden = false;
  select.disabled = _repos.length === 0;
}

function _setMode(edit) {
  let title = edit ? 'Editar Tarefa' : 'Nova Tarefa';
  if (_completing) title = 'Completar tarefa';
  _containerEl.querySelector('#formTitle').textContent = title;
  _containerEl.querySelector('#formSubmit').textContent = _submitLabel();
}

function _submitLabel() {
  if (_completing) return 'Salvar no backlog';
  return _editTaskId !== null ? 'Salvar alterações' : 'Criar Tarefa';
}

/** Valores crus (sem trim) dos campos, para guardar e restaurar o rascunho. */
function _readValues() {
  const values = {};
  for (const id of FIELD_IDS) values[id] = _containerEl.querySelector(`#${id}`).value;
  return values;
}

/** Preenche os campos só por ``.value``: dados do usuário nunca viram HTML. */
function _writeValues(values) {
  for (const id of FIELD_IDS) {
    const el = _containerEl.querySelector(`#${id}`);
    const value = values[id] ?? '';
    if (EXTENSIBLE_SELECTS.has(id)) _ensureOption(el, value);
    el.value = value;
  }
}

function _ensureOption(select, value) {
  if (!value || [...select.options].some(o => o.value === value)) return;
  const option = document.createElement('option');
  option.value = value;
  option.textContent = value;
  option.dataset.extra = '1';
  select.appendChild(option);
}

// ── repositório ──
function _repoById(id) {
  if (id === null || id === undefined || id === '') return null;
  return _repos.find(r => String(r.id) === String(id)) || null;
}

function _setRepoHint(visible) {
  _containerEl.querySelector('#fRepoHint').hidden = !visible;
}

/** Busca os repositórios e recria as opções do select. Devolve se deu certo. */
async function _loadRepos() {
  let repos;
  try {
    ({ repos } = await api.fetchRepos());
  } catch (e) {
    _showFooterError(`Erro ao carregar repositórios: ${e.message}`);
    return false;
  }
  _repos = repos || [];
  const select = _containerEl.querySelector('#fRepo');
  const current = select.value;
  const placeholder = document.createElement('option');
  placeholder.value = '';
  placeholder.textContent = 'Selecione um repositório';
  const options = _repos.map((repo) => {
    const option = document.createElement('option');
    option.value = String(repo.id);
    option.textContent = repo.full_name;
    return option;
  });
  select.replaceChildren(placeholder, ...options);
  select.value = _repoById(current) ? current : '';
  const empty = _repos.length === 0;
  select.disabled = empty || _editIssue !== null;
  _containerEl.querySelector('#fRepoEmpty').hidden = !empty;
  if (!select.value) _setRepoHint(false);
  return true;
}

/** Preenche os campos com os padrões do repositório escolhido (continuam editáveis). */
function _applyRepoDefaults() {
  const repo = _repoById(_containerEl.querySelector('#fRepo').value);
  if (!repo) {
    _setRepoHint(false);
    return;
  }
  const model = repo.model || 'default';
  const effort = repo.effort || 'medium';
  _containerEl.querySelector('#fBranch').value = repo.base_branch || 'main';
  _ensureOption(_containerEl.querySelector('#fModel'), model);
  _containerEl.querySelector('#fModel').value = model;
  _ensureOption(_containerEl.querySelector('#fEffort'), effort);
  _containerEl.querySelector('#fEffort').value = effort;
  _containerEl.querySelector('#fRetries').value = String(repo.retry_max ?? 3);
  _containerEl.querySelector('#fCheckpoint').value = String(repo.checkpoint_enabled ?? true);
  _containerEl.querySelector('#fLint').value = String(repo.lint_enabled ?? true);
  _containerEl.querySelector('#fCogBase').value = repo.cognitive_base_url || '';
  _setRepoHint(true);
}

// ── anexos ──
function _addPendingFiles(fileList) {
  for (const file of fileList) {
    const repeated = _pendingFiles.some(f => f.name === file.name && f.size === file.size);
    if (!repeated) _pendingFiles = [..._pendingFiles, file];
  }
}

function _formatSize(bytes) {
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${bytes} B`;
}

/** Item da lista de anexos. Nomes vêm do usuário: só ``textContent``, nunca HTML. */
function _fileItem(name, detail, onRemove) {
  const item = document.createElement('li');
  item.className = 'attach-item';
  const nameEl = document.createElement('span');
  nameEl.className = 'attach-name';
  nameEl.textContent = name;
  nameEl.title = name;
  const sizeEl = document.createElement('span');
  sizeEl.className = 'attach-size';
  sizeEl.textContent = detail;
  const removeBtn = document.createElement('button');
  removeBtn.type = 'button';
  removeBtn.className = 'attach-remove';
  removeBtn.textContent = '✕';
  removeBtn.title = 'Remover anexo';
  removeBtn.setAttribute('aria-label', `Remover ${name}`);
  removeBtn.addEventListener('click', onRemove);
  item.append(nameEl, sizeEl, removeBtn);
  return item;
}

function _renderFiles() {
  const list = _containerEl.querySelector('#fFileList');
  list.replaceChildren();
  for (const name of _savedAttachments) {
    list.appendChild(_fileItem(name, 'enviado', () => _removeSaved(name)));
  }
  for (const file of _pendingFiles) {
    list.appendChild(_fileItem(file.name, _formatSize(file.size), () => {
      _pendingFiles = _pendingFiles.filter(f => f !== file);
      _renderFiles();
    }));
  }
}

async function _removeSaved(name) {
  const taskId = _editTaskId;
  if (taskId === null) return;
  try {
    const result = await api.deleteAttachment(taskId, name);
    if (_editTaskId !== taskId) return;
    _savedAttachments = [...(result.attachments || [])];
    _renderFiles();
  } catch (e) {
    _showFooterError(`Erro: ${e.message}`);
  }
}

/** Confere os limites do servidor antes de enviar; marca o campo quando algum estoura. */
function _validateFiles() {
  if (!_limits) return true;
  let msg = '';
  const count = _savedAttachments.length + _pendingFiles.length;
  const tooBig = _pendingFiles.find(f => f.size > _limits.max_file_bytes);
  const total = _pendingFiles.reduce((sum, f) => sum + f.size, 0);
  if (count > _limits.max_files) {
    msg = `Máximo de ${_limits.max_files} anexo(s) por tarefa`;
  } else if (tooBig) {
    msg = `${tooBig.name} passa do limite de ${_formatSize(_limits.max_file_bytes)} por arquivo`;
  } else if (total > _limits.max_total_bytes) {
    msg = `Os anexos passam do limite total de ${_formatSize(_limits.max_total_bytes)}`;
  }
  if (!msg) return true;
  const field = _containerEl.querySelector('#fFiles').closest('.field');
  field.classList.add('error');
  const errEl = document.createElement('div');
  errEl.className = 'error-msg';
  errEl.textContent = msg;
  _containerEl.querySelector('#fFileList').after(errEl);
  return false;
}

function resetForm() {
  _clearErrors();
  _containerEl.querySelector('#fTitle').value = '';
  _containerEl.querySelector('#fDesc').value = '';
  _containerEl.querySelector('#fRepo').value = '';
  _setRepoHint(false);
  _containerEl.querySelector('#fBranch').value = 'main';
  _containerEl.querySelector('#fModel').value = 'default';
  _containerEl.querySelector('#fEffort').value = 'medium';
  _containerEl.querySelector('#fRetries').value = '3';
  _containerEl.querySelector('#fCheckpoint').value = 'true';
  _containerEl.querySelector('#fLint').value = 'true';
  _containerEl.querySelector('#fCogBase').value = '';
  _pendingFiles = [];
  _savedAttachments = [];
  _renderFiles();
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
    footer.prepend(errEl);
  }
  errEl.textContent = text;
}

function validateForm() {
  _clearErrors();
  let valid = true;
  const fields = [
    { id: 'fRepo', msg: 'Escolha um repositório' },
    { id: 'fTitle', msg: 'Título é obrigatório' },
    { id: 'fDesc', msg: 'Descrição é obrigatória' },
  ];
  for (const f of fields) {
    const el = _containerEl.querySelector(`#${f.id}`);
    if (!el.value.trim()) {
      el.closest('.field').classList.add('error');
      el.insertAdjacentHTML('afterend', `<div class="error-msg">${f.msg}</div>`);
      valid = false;
    }
  }
  _containerEl.querySelector('.field.error')?.querySelector('input, textarea, select').focus();
  return valid;
}

function collectFormData() {
  // ``.value`` vale mesmo com o select desabilitado (tarefa trazida de uma issue).
  const repoValue = _containerEl.querySelector('#fRepo').value;
  return {
    title: _containerEl.querySelector('#fTitle').value.trim(),
    description: _containerEl.querySelector('#fDesc').value.trim(),
    repo_id: Number(repoValue),
    repo_url: _repoById(repoValue)?.url || '',
    base_branch: _containerEl.querySelector('#fBranch').value.trim() || 'main',
    model: _containerEl.querySelector('#fModel').value,
    effort: _containerEl.querySelector('#fEffort').value,
    cognitive_base_url: _containerEl.querySelector('#fCogBase').value.trim(),
    settings: {
      checkpoint_enabled: _containerEl.querySelector('#fCheckpoint').value === 'true',
      lint_enabled: _containerEl.querySelector('#fLint').value === 'true',
      retry_max: parseInt(_containerEl.querySelector('#fRetries').value, 10) || 3,
    },
  };
}

async function submitForm() {
  const fieldsOk = validateForm();
  const filesOk = _validateFiles();
  if (!fieldsOk || !filesOk) return;
  const editId = _editTaskId;
  const onSaved = _onSaved;
  const btn = _containerEl.querySelector('#formSubmit');
  btn.disabled = true;
  btn.textContent = editId !== null ? 'Salvando...' : 'Criando...';
  try {
    if (editId !== null) {
      await api.updateRun(editId, collectFormData());
      const files = _pendingFiles;
      if (files.length) {
        const result = await api.uploadAttachments(editId, files);
        if (_editTaskId === editId) {
          _pendingFiles = [];
          _savedAttachments = [...(result.attachments || [])];
          _renderFiles();
        }
      }
      if (_editTaskId === editId) closeForm();   // o hide restaura o rascunho de Nova Tarefa
      onSaved?.();
    } else {
      const { task_id } = await api.createRun(collectFormData());
      const files = _pendingFiles;
      if (files.length) {
        try {
          await api.uploadAttachments(task_id, files);
        } catch (e) {
          // A tarefa já existe: limpar o formulário evita que um novo clique a duplique.
          resetForm();
          _showFooterError(`Tarefa criada, mas os anexos não foram enviados: ${e.message}. Edite a tarefa para anexar de novo.`);
          return;
        }
      }
      resetForm();
      closeForm();
    }
  } catch (e) {
    _showFooterError(`Erro: ${e.message}`);
  } finally {
    btn.disabled = false;
    btn.textContent = _submitLabel();
  }
}
