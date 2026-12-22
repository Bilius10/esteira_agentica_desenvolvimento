/**
 * Telas sobrepostas (detalhe, formulário, popups) no histórico do navegador:
 * o botão Voltar do celular fecha a tela aberta em vez de sair da esteira.
 */
const _open = [];

// Ao recarregar a página nenhuma tela está aberta: descarta o registro anterior.
history.replaceState(null, '');

/** Registra uma tela recém-aberta. ``hide`` só esconde a tela. */
export function overlayOpened(hide) {
  _open.push(hide);
  history.pushState({ overlays: _open.length }, '');
}

/** Fecha a tela e as que estiverem por cima dela; sem efeito se já estiver fechada. */
export function dismissOverlay(hide) {
  const index = _open.indexOf(hide);
  if (index < 0) return;
  const closing = _open.splice(index);
  closing.reverse().forEach(fn => fn());
  history.go(-closing.length);
}

window.addEventListener('popstate', (e) => {
  const keep = (e.state && e.state.overlays) || 0;
  _open.splice(keep).reverse().forEach(fn => fn());
});

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && _open.length) dismissOverlay(_open[_open.length - 1]);
});
