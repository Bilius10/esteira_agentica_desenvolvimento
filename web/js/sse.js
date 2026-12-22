let _boardES = null;
let _runES = null;
let _reconnectTimer = null;

export function connectBoardSSE(handlers) {
  _connectBoard(handlers, 0, 0);
}

function _connectBoard(handlers, lastId, attempt) {
  if (_boardES) { _boardES.close(); _boardES = null; }
  clearTimeout(_reconnectTimer);

  const url = `/api/board/events?last_id=${lastId}`;
  const es = new EventSource(url);
  _boardES = es;

  es.onmessage = (e) => {
    attempt = 0;
    let data;
    try { data = JSON.parse(e.data); } catch { return; }
    const eid = parseInt(e.lastEventId || '0', 10);
    if (eid > lastId) lastId = eid;

    if (data.type === 'run_created' && handlers.onRunCreated) handlers.onRunCreated(data.run);
    if (data.type === 'run_phase_changed' && handlers.onPhaseChanged) handlers.onPhaseChanged(data);
    if (data.type === 'run_completed' && handlers.onRunCompleted) handlers.onRunCompleted(data);
  };

  es.onerror = () => {
    es.close();
    _boardES = null;
    const delay = Math.min(1000 * Math.pow(2, attempt), 30000);
    _reconnectTimer = setTimeout(() => _connectBoard(handlers, lastId, attempt + 1), delay);
  };
}

export function connectRunSSE(taskId, handlers) {
  disconnectRunSSE();
  const url = `/api/runs/${taskId}/events`;
  const es = new EventSource(url);
  _runES = es;

  es.onmessage = (e) => {
    let data;
    try { data = JSON.parse(e.data); } catch { return; }
    const type = data.type;
    if (type === 'step' && handlers.onStep) handlers.onStep(data.step);
    if (type === 'log' && handlers.onLog) handlers.onLog(data);
    if (type === 'run' && handlers.onRun) handlers.onRun(data.run);
    if (type === 'checkpoint' && handlers.onCheckpoint) handlers.onCheckpoint(data);
    if (type === 'diff' && handlers.onDiff) handlers.onDiff(data.diff);
    if (type === 'ci' && handlers.onCi) handlers.onCi(data.ci);
    if (type === 'context' && handlers.onContext) handlers.onContext(data);
    if (type === 'end') {
      if (handlers.onEnd) handlers.onEnd();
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
