import * as api from './api.js';
import { overlayOpened, dismissOverlay } from './overlay.js';

let _containerEl = null;

export function initForm(containerEl) {
  _containerEl = containerEl;
  containerEl.innerHTML = `
    <div class="modal-overlay" id="newTaskModal">
      <div class="new-task-drawer">
        <div class="ntd-header">
          <div class="ntd-title">Nova Tarefa</div>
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
}

export function openForm() {
  _containerEl.querySelector('#newTaskModal').classList.add('open');
  _containerEl.querySelector('#fTitle').focus();
  overlayOpened(hideForm);
}

export function closeForm() {
  dismissOverlay(hideForm);
}

/** Só esconde: fechar sem querer não perde o que foi digitado. */
function hideForm() {
  _containerEl.querySelector('#newTaskModal').classList.remove('open');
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
}

function _clearErrors() {
  _containerEl.querySelectorAll('.field.error').forEach(f => f.classList.remove('error'));
  _containerEl.querySelectorAll('.error-msg').forEach(m => m.remove());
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
  if (!validateForm()) return;
  const btn = _containerEl.querySelector('#formSubmit');
  btn.disabled = true;
  btn.textContent = 'Criando...';
  try {
    await api.createRun(collectFormData());
    resetForm();
    closeForm();
  } catch (e) {
    const footer = _containerEl.querySelector('.ntd-footer');
    let errEl = footer.querySelector('.error-msg');
    if (!errEl) {
      errEl = document.createElement('div');
      errEl.className = 'error-msg';
      footer.prepend(errEl);
    }
    errEl.textContent = `Erro: ${e.message}`;
  } finally {
    btn.disabled = false;
    btn.textContent = 'Criar Tarefa';
  }
}
