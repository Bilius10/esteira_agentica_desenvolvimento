let _boardES = null;
let _runES = null;

/** Abre um fluxo de eventos. ``onLost`` avisa que a conexão caiu e é preciso ressincronizar. */
function connect(url, handlers, onLost) {
  const es = new EventSource(url);
  es.onmessage = (e) => {
    const event = JSON.parse(e.data);
    if (handlers[event.type]) handlers[event.type](event);
  };
  es.onerror = () => {
    es.close();
    onLost();
  };
  return es;
}

/** ``handlers`` tem uma função por tipo de evento. */
export function connectBoardSSE(lastId, handlers, onLost) {
  if (_boardES) _boardES.close();
  _boardES = connect(`/api/board/events?last_id=${lastId}`, handlers, onLost);
}

export function connectRunSSE(taskId, lastId, handlers, onLost) {
  disconnectRunSSE();
  _runES = connect(`/api/runs/${taskId}/events?last_id=${lastId}`, handlers, onLost);
}

export function disconnectRunSSE() {
  if (_runES) _runES.close();
  _runES = null;
}
