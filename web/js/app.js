import { initBoard, renderBoard, upsertCard, removeCard, updateNotifBadge } from './board.js';
import { initDrawer, openDrawer, runDeleted } from './drawer.js';
import { initForm, openForm, reloadRepos } from './form.js';
import { initConfirmModal } from './confirm-modal.js';
import { initRepoForm, openRepoCreate, openRepoList } from './repo-form.js';
import { connectBoardSSE } from './sse.js';
import { fetchRuns, fetchSummary } from './api.js';
import { formatElapsed } from './utils.js';

const RECONNECT_MS = 3000;
let _summaryTimer = null;

function init() {
  initBoard(document.getElementById('board'), openDrawer);
  initDrawer(document.getElementById('drawerContainer'));
  initForm(document.getElementById('formContainer'));
  initConfirmModal();
  initRepoForm(document.getElementById('repoContainer'), {
    // Recarrega o select do formulário; quem acabou de cadastrar já volta com o repo escolhido.
    onChanged: (repo, action) => reloadRepos(action === 'created' ? repo.id : null),
  });
  syncBoard();

  setInterval(() => {
    document.querySelectorAll('.card.running .card-time, .card.waiting .card-time').forEach(el => {
      const started = parseFloat(el.dataset.started);
      if (started) el.textContent = formatElapsed(started);
    });
  }, 1000);

  document.getElementById('btnNewTask').addEventListener('click', () => openForm());
  document.getElementById('btnNewRepo').addEventListener('click', () => openRepoCreate());
  document.getElementById('btnRepoList').addEventListener('click', () => openRepoList());
  document.getElementById('notifBadge').addEventListener('click', () => {
    document.getElementById('col-aprovacao')?.scrollIntoView({ behavior: 'smooth', inline: 'start' });
  });
}

/** Carrega o quadro e segue os eventos a partir dali; refaz tudo se a conexão cair. */
async function syncBoard() {
  try {
    const { runs, last_event_id: lastId } = await fetchRuns({ limit: 200 });
    renderBoard(runs);
    updateSummary();
    connectBoardSSE(lastId, {
      run_updated: ({ run }) => {
        upsertCard(run);
        scheduleSummary();
      },
      run_deleted: ({ task_id: taskId }) => {
        removeCard(taskId);
        runDeleted(taskId);
        scheduleSummary();
      },
    }, () => setTimeout(syncBoard, RECONNECT_MS));
  } catch (e) {
    console.error('Failed to load board:', e);
    setTimeout(syncBoard, RECONNECT_MS);
  }
}

function scheduleSummary() {
  clearTimeout(_summaryTimer);
  _summaryTimer = setTimeout(updateSummary, 300);
}

async function updateSummary() {
  try {
    const summary = await fetchSummary();
    document.getElementById('activeCount').textContent = String(summary.active || 0);
    document.getElementById('totalCount').textContent = String(summary.total || 0);
    updateNotifBadge(summary.awaiting || 0);
  } catch (e) {
    console.error('Failed to load summary:', e);
  }
}

document.addEventListener('DOMContentLoaded', init);
