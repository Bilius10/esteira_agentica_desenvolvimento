import {
  initBoard, renderBoard, upsertCard, removeCard, updateNotifBadge,
  setBoardFilter, mergeRuns, findRun, isCardVisible,
} from './board.js';
import { initDrawer, openDrawer, runDeleted } from './drawer.js';
import { initForm, openForm, reloadRepos } from './form.js';
import { initConfirmModal } from './confirm-modal.js';
import { initRepoForm, openRepoCreate, openRepoEdit, openRepoList } from './repo-form.js';
import {
  initRepoTabs, setRepos, selectRepoTab, getSelectedRepoId, hasRepo, setRepoSyncing,
} from './repo-tabs.js';
import { connectBoardSSE } from './sse.js';
import { fetchRepos, fetchRuns, fetchSummary, syncRepo } from './api.js';
import { formatElapsed, showToast } from './utils.js';

const RECONNECT_MS = 3000;
let _summaryTimer = null;

function init() {
  initBoard(document.getElementById('board'), openDrawer);
  initDrawer(document.getElementById('drawerContainer'));
  initForm(document.getElementById('formContainer'));
  initConfirmModal();
  initRepoForm(document.getElementById('repoContainer'), {
    // Recarrega o select do formulário; quem acabou de cadastrar já volta com o repo escolhido.
    // As abas são recarregadas na hora: um repo removido que estava na aba volta para "Todos".
    onChanged: (repo, action) => {
      reloadRepos(action === 'created' ? repo.id : null);
      updateSummary();
    },
  });
  initRepoTabs(document.getElementById('repoTabs'), document.getElementById('repoContext'), {
    onSelect: onTabSelected,
    onEditRepo: (repo) => openRepoEdit(repo),
    onSyncRepo: syncRepoNow,
  });
  syncBoard();

  setInterval(() => {
    document.querySelectorAll('.card.running .card-time, .card.waiting .card-time').forEach(el => {
      const started = parseFloat(el.dataset.started);
      if (started) el.textContent = formatElapsed(started);
    });
  }, 1000);

  document.getElementById('btnNewTask').addEventListener('click', () => openForm(getSelectedRepoId()));
  document.getElementById('btnNewRepo').addEventListener('click', () => openRepoCreate());
  document.getElementById('btnRepoList').addEventListener('click', () => openRepoList());
  document.getElementById('notifBadge').addEventListener('click', () => focusAwaiting());
}

/** Troca de aba: filtra o quadro na hora e completa com as runs do repo vindas do servidor. */
function onTabSelected(repoId) {
  setBoardFilter(repoId);
  if (repoId !== null) loadRepoRuns(repoId);
}

/** Busca as runs do repositório (sem depender do limit global do quadro) e junta ao quadro. */
async function loadRepoRuns(repoId) {
  try {
    const { runs } = await fetchRuns({ repoId, limit: 200 });
    if (getSelectedRepoId() === repoId) mergeRuns(runs || []);
  } catch (e) {
    console.error('Failed to load repo runs:', e);
  }
}

/** "Buscar issues agora": traz as issues novas do repositório e avisa quantas entraram. */
async function syncRepoNow(repo) {
  setRepoSyncing(repo.id, true);
  try {
    const { imported } = await syncRepo(repo.id);
    showToast(imported > 0
      ? `${imported} issue(s) nova(s) trazida(s) para o backlog`
      : 'Nenhuma issue nova no GitHub');
  } catch (e) {
    showToast(e.message);
  } finally {
    setRepoSyncing(repo.id, false);
    updateSummary();   // atualiza a hora e o erro da última busca na aba
    if (getSelectedRepoId() === repo.id) loadRepoRuns(repo.id);
  }
}

/** Carrega o quadro e segue os eventos a partir dali; refaz tudo se a conexão cair. */
async function syncBoard() {
  try {
    const [{ runs, last_event_id: lastId }, { repos }, summary] = await Promise.all([
      fetchRuns({ limit: 200 }),
      fetchRepos(),
      fetchSummary(),
    ]);
    setRepos(repos || [], summary.total || 0);   // valida a aba salva no localStorage
    setBoardFilter(getSelectedRepoId());
    renderBoard(runs);
    applySummary(summary);
    const selected = getSelectedRepoId();
    if (selected !== null) loadRepoRuns(selected);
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
      // Depois de uma busca de issues (inclusive a automática): hora e erro da última busca.
      // Os cards novos já chegam por run_updated.
      repo_synced: () => scheduleSummary(),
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

function applySummary(summary) {
  document.getElementById('activeCount').textContent = String(summary.active || 0);
  document.getElementById('totalCount').textContent = String(summary.total || 0);
  updateNotifBadge(summary.awaiting || 0);
}

/** Contadores do topo, aviso "Aguardando" (global) e contagens das abas. */
async function updateSummary() {
  try {
    const [summary, { repos }] = await Promise.all([fetchSummary(), fetchRepos()]);
    applySummary(summary);
    setRepos(repos || [], summary.total || 0);
  } catch (e) {
    console.error('Failed to load summary:', e);
  }
}

/** Leva até a tarefa em espera; troca de aba quando ela não está no quadro visível. */
async function focusAwaiting() {
  if (!document.querySelector('.card.waiting')) {
    let run = findRun(r => r.status === 'waiting');
    if (!run) {
      try {
        const { runs } = await fetchRuns({ status: 'waiting', limit: 1 });
        if (runs && runs.length) {
          mergeRuns(runs);
          run = runs[0];
        }
      } catch (e) {
        console.error('Failed to load awaiting run:', e);
      }
    }
    if (run) {
      const taskId = run.task_id || run.id;
      if (!isCardVisible(taskId)) {
        selectRepoTab(run.repo_id != null && hasRepo(run.repo_id) ? run.repo_id : null);
      }
    }
  }
  requestAnimationFrame(() => {
    document.getElementById('col-aprovacao')?.scrollIntoView({ behavior: 'smooth', inline: 'start' });
  });
}

document.addEventListener('DOMContentLoaded', init);
