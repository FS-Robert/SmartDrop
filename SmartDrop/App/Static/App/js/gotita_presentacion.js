/* Presentación de Gotita: para que el usuario note que la gota de la esquina es una asistente y no un logo.
   - Muestra un letrero "Pregúntale a Gotita" junto a la gota.
   - Las primeras veces sale una tarjeta que dice quién es y qué se le puede preguntar.
   - Cuando el usuario la abre o toca "Ahora no", se recuerda y ya no insiste.
   No cambia cómo funciona Gotita: solo toca el botón de la gota para abrirla. */
(function () {
  const raiz = document.getElementById('gotita');
  const boton = document.getElementById('gotita-boton');
  const tarjeta = document.getElementById('gotita-presentacion');
  const etiqueta = document.getElementById('gotita-etiqueta');
  const burbuja = document.getElementById('gotita-burbuja');
  if (!raiz || !boton || !tarjeta) return;

  const usuario = document.currentScript && document.currentScript.dataset.usuario;
  const CLAVE = `smartdrop:gotitaConocida:${usuario || 'anonimo'}`;
  const CLAVE_VISTAS = `smartdrop:gotitaPresentada:${usuario || 'anonimo'}`;
  const MAX_VISTAS = 3;  // Si la ignora, la tarjeta sale hasta 3 veces (una por visita) y luego solo queda el letrero.

  function leer(clave) { try { return localStorage.getItem(clave); } catch (e) { return null; } }
  function guardar(clave, valor) { try { localStorage.setItem(clave, valor); } catch (e) { /* modo privado */ } }

  function yaLaConoce() {
    guardar(CLAVE, '1');
    raiz.classList.remove('por-conocer');
    tarjeta.hidden = true;
  }

  // El letrero abre a Gotita igual que la gota.
  if (etiqueta) etiqueta.addEventListener('click', () => boton.click());
  // Abrir a Gotita por cualquier camino cuenta como "ya la conoce".
  boton.addEventListener('click', yaLaConoce);

  document.getElementById('gotita-presentacion-si').addEventListener('click', () => {
    yaLaConoce();
    boton.click();
  });
  document.getElementById('gotita-presentacion-no').addEventListener('click', () => {
    yaLaConoce();
    boton.focus();
  });

  // Si Gotita muestra su propia burbuja (un aviso), la tarjeta y el letrero se hacen a un lado.
  if (burbuja) {
    new MutationObserver(() => {
      raiz.classList.toggle('con-burbuja', !burbuja.hidden);
      if (!burbuja.hidden) tarjeta.hidden = true;
      // Si el aviso es serio, Gotita pone cara de preocupada mientras se ve.
      if (!burbuja.hidden && burbuja.dataset.tipo === 'aviso') ponerAnimo('preocupada', 20000);
    }).observe(burbuja, { attributes: true, attributeFilter: ['hidden', 'data-tipo'] });
  }

  // ── Caritas de Gotita según el momento ──
  // feliz (la de siempre), preocupada (fuga, tanque bajo o aviso) y celebrando (el usuario ahorró agua).
  // Una página puede pedir una cara poniendo data-gotita-animo="preocupada" o "celebrando" en algún elemento.
  let animoFijo = '';
  let temporizadorAnimo = null;
  function ponerAnimo(animo, duracion) {
    window.clearTimeout(temporizadorAnimo);
    raiz.dataset.animo = animo;
    if (duracion) temporizadorAnimo = window.setTimeout(() => { raiz.dataset.animo = animoFijo || 'feliz'; }, duracion);
  }
  window.SmartDropGotitaAnimo = ponerAnimo;
  window.addEventListener('smartdrop:leak-alert', () => ponerAnimo('preocupada', 60000));
  const pedido = document.querySelector('[data-gotita-animo]');
  if (pedido) {
    const animo = pedido.dataset.gotitaAnimo;
    if (animo === 'preocupada') { animoFijo = 'preocupada'; ponerAnimo('preocupada'); }
    else if (animo === 'celebrando') window.setTimeout(() => ponerAnimo('celebrando', 6000), 900);
  } else {
    raiz.dataset.animo = 'feliz';
  }

  if (leer(CLAVE) === '1') return;
  raiz.classList.add('por-conocer');
  const vistas = Number(leer(CLAVE_VISTAS) || 0);
  if (vistas >= MAX_VISTAS) return;
  window.setTimeout(() => {
    if (raiz.classList.contains('is-abierta') || (burbuja && !burbuja.hidden)) return;
    guardar(CLAVE_VISTAS, String(vistas + 1));
    tarjeta.hidden = false;
  }, 1500);
}());
