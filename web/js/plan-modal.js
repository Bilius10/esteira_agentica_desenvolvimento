import { overlayOpened, dismissOverlay } from './overlay.js';
import { escapeHtml } from './utils.js';

let _overlay = null;

/** ``onDecision(decision, feedback)`` recebe 'approve' ou 'reject'. */
export function initPlanModal(onDecision) {
  _overlay = document.createElement('div');
  _overlay.className = 'plan-overlay';
  _overlay.innerHTML = `
    <div class="plan-box" role="dialog" aria-modal="true" aria-labelledby="planTitle">
      <div class="plan-header">
        <div>
          <div class="plan-title" id="planTitle">Aprovação do plano</div>
          <div class="plan-sub" id="planBranch"></div>
        </div>
        <button class="detail-close" id="planClose" title="Fechar (Esc)">\u2715</button>
      </div>
      <div class="plan-body" id="planBody"></div>
      <div class="plan-footer">
        <textarea id="planFeedback" rows="3" placeholder="Para pedir um ajuste, descreva o que deve mudar no plano..."></textarea>
        <div class="plan-buttons">
          <button class="action-btn secondary" id="planReject">Pedir ajuste</button>
          <button class="action-btn primary" id="planApprove">Aprovar plano</button>
        </div>
      </div>
    </div>`;
  document.body.appendChild(_overlay);

  _overlay.addEventListener('click', (e) => { if (e.target === _overlay) closePlanModal(); });
  _overlay.querySelector('#planClose').addEventListener('click', closePlanModal);
  _overlay.querySelector('#planApprove').addEventListener('click', () => {
    closePlanModal();
    onDecision('approve', '');
  });
  _overlay.querySelector('#planReject').addEventListener('click', () => {
    const field = _overlay.querySelector('#planFeedback');
    const feedback = field.value.trim();
    field.classList.toggle('invalid', !feedback);
    if (!feedback) {
      field.focus();
      return;
    }
    closePlanModal();
    onDecision('reject', feedback);
  });
}

export function openPlanModal({ steps = [], branch_name: branch = '' }) {
  _overlay.querySelector('#planBranch').textContent = branch ? `Branch: ${branch}` : '';
  _overlay.querySelector('#planBody').innerHTML = steps.map(s => `
    <div class="plan-step">
      <span class="plan-num">${escapeHtml(String(s.order))}</span>
      <div>
        <div>${escapeHtml(s.action)}</div>
        ${s.file ? `<code>${escapeHtml(s.file)}</code>` : ''}
        ${s.why ? `<div class="plan-why">${escapeHtml(s.why)}</div>` : ''}
      </div>
    </div>`).join('') || '<div class="pane-empty">O Planner não detalhou passos.</div>';
  const field = _overlay.querySelector('#planFeedback');
  field.value = '';
  field.classList.remove('invalid');
  _overlay.classList.add('open');
  overlayOpened(hidePlanModal);
}

export function closePlanModal() {
  dismissOverlay(hidePlanModal);
}

function hidePlanModal() {
  _overlay.classList.remove('open');
}

export function isPlanModalOpen() {
  return _overlay.classList.contains('open');
}
