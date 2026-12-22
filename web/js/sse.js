let _boardES = null;
let _runES = null;

/** Eventos do quadro a partir de ``lastId``. ``onLost`` avisa que é preciso ressincronizar. */
export function connectBoardSSE(lastId, { onRunUpdated, onLost }) {
  if (_boardES) _boardES.close();
  const es = new EventSource(`/api/board/events?last_id=${lastId}`);
  _boardES = es;

  es.onmessage = (e) => {
    const data = JSON.parse(e.data);
    if (data.type === 'run_created' || data.type === 'run_updated') onRunUpdated(data.run);
  };
  es.onerror = () => {
    es.close();
    onLost();
  };
}

export function connectRunSSE(taskId, lastId, handlers) {
  disconnectRunSSE();
  const url = `/api/runs/${taskId}/events?last_id=${lastId}`;
  const es = new EventSource(url);
  _runES = es;

  es.onmessage = (e) => {
    let data;
    try { data = JSON.parse(e.data); } catch { return; }
    const type = data.type;
    if (type === 'step' && handlers.onStep) handlers.onStep(data.step);
    if (type === 'log' && handlers.onLog) handlers.onLog(data);
    if (type === 'run' && handlers.onRun) handlers.onRun(data.run);
    if (type === 'diff' && handlers.onDiff) handlers.onDiff(data.diff);
    if (type === 'context' && handlers.onContext) handlers.onContext(data);
    if (type === 'end') {
      es.close();
      _runES = null;
    }
  };

  es.onerror = () => {
    es.close();
    _runES = null;
  };
}

export function disconnectRunSSE() {
  if (_runES) { _runES.close(); _runES = null; }
}
