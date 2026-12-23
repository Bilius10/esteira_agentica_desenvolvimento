import * as api from './api.js';
import { overlayOpened, dismissOverlay } from './overlay.js';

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
          <div class="field">
            <label class="field-label" for="fTitle">Título</label>
            <input type="text" id="fTitle" placeholder="Nome da tarefa">
          </div>
          <div class="field">
            <label class="field-label" for="fDesc">Descrição</label>
            <textarea id="fDesc" placeholder="Descreva o que deve ser feito..."></textarea>
          </div>
          <div class="field">
            <label class="field-label" for="fRepo">URL do Repositório</label>
            <input type="url" id="fRepo" placeholder="https://github.com/org/repo">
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

export function openForm() {
  _containerEl.querySelector('#newTaskModal').classList.add('open');
  _containerEl.querySelector('#fTitle').focus();
  overlayOpened(hideForm);
}

/** Abre o formulário em modo edição, preenchido com o ``task_input`` de uma run não iniciada. */
export function openEditForm(taskId, taskInput, onSaved) {
  if (_editTaskId === null) {
    _draft = _readValues();
    _draftFiles = _pendingFiles;
  }
  _editTaskId = taskId;
  _onSaved = onSaved;
  _clearErrors();
  const settings = taskInput.settings || {};
  _writeValues({
    fTitle: taskInput.title ?? '',
    fDesc: taskInput.description ?? '',
    fRepo: taskInput.repo_url ?? '',
    fBranch: taskInput.base_branch || 'main',
    fModel: taskInput.model ?? 'default',
    fEffort: taskInput.effort ?? 'medium',
    fRetries: String(settings.retry_max ?? 3),
    fCheckpoint: String(settings.checkpoint_enabled ?? true),
    fLint: String(settings.lint_enabled ?? true),
    fCogBase: taskInput.cognitive_base_url || '',
  });
  _pendingFiles = [];
  _savedAttachments = [...(taskInput.attachments || [])];
  _renderFiles();
  _setMode(true);
  _containerEl.querySelector('#newTaskModal').classList.add('open');
  _containerEl.querySelector('#fTitle').focus();
  overlayOpened(hideForm);
}

export function closeForm() {
  dismissOverlay(hideForm);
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
  _setMode(false);
}

function _setMode(edit) {
  _containerEl.querySelector('#formTitle').textContent = edit ? 'Editar Tarefa' : 'Nova Tarefa';
  _containerEl.querySelector('#formSubmit').textContent = edit ? 'Salvar alterações' : 'Criar Tarefa';
}

function _submitLabel() {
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
    { id: 'fTitle', msg: 'Título é obrigatório' },
    { id: 'fDesc', msg: 'Descrição é obrigatória' },
    { id: 'fRepo', msg: 'URL do repositório é obrigatória' },
  ];
  for (const f of fields) {
    const el = _containerEl.querySelector(`#${f.id}`);
    if (!el.value.trim()) {
      el.closest('.field').classList.add('error');
      el.insertAdjacentHTML('afterend', `<div class="error-msg">${f.msg}</div>`);
      valid = false;
    }
  }
  _containerEl.querySelector('.field.error')?.querySelector('input, textarea').focus();
  return valid;
}

function collectFormData() {
  return {
    title: _containerEl.querySelector('#fTitle').value.trim(),
    description: _containerEl.querySelector('#fDesc').value.trim(),
    repo_url: _containerEl.querySelector('#fRepo').value.trim(),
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
