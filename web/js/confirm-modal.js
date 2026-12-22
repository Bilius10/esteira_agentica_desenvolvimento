import { overlayOpened, dismissOverlay } from './overlay.js';

let _overlay = null;
let _answer = null;

export function initConfirmModal() {
  _overlay = document.createElement('div');
  _overlay.className = 'plan-overlay confirm-overlay';
  _overlay.innerHTML = `
    <div class="plan-box confirm-box" role="alertdialog" aria-modal="true" aria-labelledby="confirmTitle" aria-describedby="confirmText">
      <div class="plan-title" id="confirmTitle"></div>
      <p class="confirm-text" id="confirmText"></p>
      <div class="plan-buttons">
        <button class="action-btn" id="confirmNo">Cancelar</button>
        <button class="action-btn danger" id="confirmYes"></button>
      </div>
    </div>`;
  document.body.appendChild(_overlay);
  _overlay.addEventListener('click', (e) => { if (e.target === _overlay) dismissOverlay(hide); });
  _overlay.querySelector('#confirmNo').addEventListener('click', () => dismissOverlay(hide));
  _overlay.querySelector('#confirmYes').addEventListener('click', () => {
    settle(true);
    dismissOverlay(hide);
  });
}

/** Pergunta antes de uma ação sem volta. Resolve ``true`` só se o usuário confirmar. */
export function confirmAction({ title, text, confirmLabel }) {
  _overlay.querySelector('#confirmTitle').textContent = title;
  _overlay.querySelector('#confirmText').textContent = text;
  _overlay.querySelector('#confirmYes').textContent = confirmLabel;
  _overlay.classList.add('open');
  overlayOpened(hide);
  _overlay.querySelector('#confirmNo').focus();
  return new Promise(resolve => { _answer = resolve; });
}

function settle(answer) {
  if (_answer) _answer(answer);
  _answer = null;
}

function hide() {
  _overlay.classList.remove('open');
  settle(false);
}
