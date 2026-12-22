import { initBoard, renderBoard, upsertCard, updateNotifBadge } from './board.js';
import { initDrawer, openDrawer, refreshDrawer } from './drawer.js';
import { initForm, openForm } from './form.js';
import { connectBoardSSE } from './sse.js';
import { fetchRuns, fetchSummary } from './api.js';
import { formatElapsed } from './utils.js';

const RECONNECT_MS = 3000;
let _summaryTimer = null;

function init() {
  initBoard(document.getElementById('board'), openDrawer);
  initDrawer(document.getElementById('drawerContainer'));
  initForm(document.getElementById('formContainer'), {});
  syncBoard();

  setInterval(() => {
    document.querySelectorAll('.card.running .card-time, .card.waiting .card-time').forEach(el => {
      const started = parseFloat(el.dataset.started);
      if (started) el.textContent = formatElapsed(started);
    });
  }, 1000);

  document.getElementById('btnNewTask').addEventListener('click', () => openForm());
  document.getElementById('notifBadge')?.addEventListener('click', () => {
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
      onRunUpdated: (run) => {
        upsertCard(run);
        clearTimeout(_summaryTimer);
        _summaryTimer = setTimeout(updateSummary, 300);
      },
      onLost: () => setTimeout(resync, RECONNECT_MS),
    });
  } catch (e) {
    console.error('Failed to load board:', e);
    setTimeout(resync, RECONNECT_MS);
  }
}

function resync() {
  syncBoard();
  refreshDrawer();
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
