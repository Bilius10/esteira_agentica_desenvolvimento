import { initBoard, renderBoard, moveCard, updateCard, updateNotifBadge, highlightCard, updateColumnCounts } from './board.js';
import { initDrawer, openDrawer, closeDrawer } from './drawer.js';
import { initForm, openForm, closeForm } from './form.js';
import { connectBoardSSE } from './sse.js';
import { fetchRuns, fetchRunDetail, fetchSummary, startRun, stopRun, resolveCheckpoint, retryStep } from './api.js';
import { formatElapsed } from './utils.js';

function init() {
  const boardEl = document.getElementById('board');
  const drawerContainer = document.getElementById('drawerContainer');
  const formContainer = document.getElementById('formContainer');

  initBoard(boardEl, (taskId) => {
    highlightCard(taskId);
    openDrawer(taskId);
  });

  initDrawer(drawerContainer, {
    onClose: (taskId) => highlightCard(null),
    onStart: async (taskId) => {
      await startRun(taskId);
    },
    onStop: async (taskId) => {
      await stopRun(taskId);
    },
    onRetry: async (taskId) => {
      const run = await fetchRunDetail(taskId);
      const steps = run.steps || [];
      const target = steps.find(s => s.status === 'error')
        || steps.find(s => s.status === 'running')
        || steps.filter(s => s.status !== 'done' && s.status !== 'skipped').pop();
      if (!target) return;
      const stepId = target.id || target.step_id;
      if (!stepId) return;
      await retryStep(taskId, stepId);
    },
    onCheckpoint: async (taskId, decision, feedback) => {
      await resolveCheckpoint(taskId, decision, feedback);
    },
  });

  initForm(formContainer, {
    onSubmit: (result) => {
      // Card will appear via SSE run_created
    },
  });

  // Load initial data
  loadBoard();

  // Global SSE
  connectBoardSSE({
    onRunCreated: (run) => {
      const container = document.querySelector(`#col-${run.phase || 'backlog'} .col-body`);
      if (container) {
        const { renderCard } = boardModule();
        // Simpler: just reload the board
        loadBoard();
      } else {
        loadBoard();
      }
    },
    onPhaseChanged: ({ task_id, phase, prev_phase }) => {
      moveCard(task_id, prev_phase, phase);
      updateSummary();
    },
    onRunCompleted: ({ task_id, status }) => {
      updateCard(task_id, { status });
      updateSummary();
    },
  });

  // Timer for elapsed time
  setInterval(() => {
    document.querySelectorAll('.card.running .card-time, .card.waiting .card-time').forEach(el => {
      const started = parseFloat(el.dataset.started);
      if (started) el.textContent = formatElapsed(started);
    });
  }, 1000);

  // Global events
  document.getElementById('btnNewTask').addEventListener('click', () => openForm());
  document.getElementById('notifBadge')?.addEventListener('click', () => {
    const col = document.getElementById('col-aprovacao');
    if (col) col.scrollIntoView({ behavior: 'smooth', inline: 'start' });
  });
}

async function loadBoard() {
  try {
    const { runs } = await fetchRuns({ limit: 200 });
    renderBoard(runs);
    updateSummary();
  } catch (e) {
    console.error('Failed to load board:', e);
  }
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

function boardModule() {
  // Dynamic import reference for renderCard
  return { renderCard: null };
}

document.addEventListener('DOMContentLoaded', init);
