/* PB029: aviso emergente "Reporte de Usuario" para administradores cuando un usuario manda un reporte nuevo.
   Usa las mismas tarjetas que los avisos de fuga (admin_leak_alerts.js). */
(function () {
  const script = document.currentScript;
  const url = script.dataset.url;
  const STORAGE_KEY = 'smartdrop:lastReportAlertId';
  const POLL_MS = 20000;
  const MAX_TOASTS = 3;
  let lastShownId = Number(localStorage.getItem(STORAGE_KEY) || 0);

  function container() {
    let box = document.getElementById('leak-toasts');
    if (!box) {
      box = document.createElement('div');
      box.id = 'leak-toasts';
      box.className = 'leak-toasts';
      box.setAttribute('role', 'region');
      box.setAttribute('aria-label', 'Avisos');
      document.body.appendChild(box);
    }
    return box;
  }

  function showToast(aviso) {
    const box = container();
    while (box.children.length >= MAX_TOASTS) box.removeChild(box.firstChild);
    const toast = document.createElement('div');
    toast.className = 'leak-toast prioridad-media';
    toast.setAttribute('role', 'status');
    toast.innerHTML = `
      <i class="ti ti-messages leak-toast-icon" aria-hidden="true"></i>
      <div class="leak-toast-body">
        <strong></strong>
        <span class="aviso-resumen"></span>
        <span class="aviso-detalle"></span>
        <a>Ver reporte</a>
      </div>
      <button type="button" class="leak-toast-close" aria-label="Cerrar">&times;</button>`;
    // Texto con textContent: lo que escribió el usuario nunca se interpreta como HTML.
    toast.querySelector('strong').textContent = aviso.titulo || 'Reporte de Usuario';
    toast.querySelector('.aviso-resumen').textContent = aviso.resumen || '';
    toast.querySelector('.aviso-detalle').textContent = aviso.detalle || '';
    toast.querySelector('a').href = aviso.url;
    toast.querySelector('.leak-toast-close').addEventListener('click', () => toast.remove());
    box.appendChild(toast);
  }

  async function poll() {
    try {
      const response = await fetch(url, { credentials: 'same-origin', headers: { Accept: 'application/json' } });
      if (!response.ok) return;
      const data = await response.json();
      const fresh = (data.reportes || []).filter((a) => a.id_alerta > lastShownId).sort((a, b) => a.id_alerta - b.id_alerta);
      if (fresh.length) {
        fresh.slice(-MAX_TOASTS).forEach(showToast);
        lastShownId = fresh[fresh.length - 1].id_alerta;
        localStorage.setItem(STORAGE_KEY, String(lastShownId));
      }
    } catch (error) {
      // Sin conexión momentánea: se reintenta en el siguiente ciclo.
    }
  }

  poll();
  window.setInterval(poll, POLL_MS);
}());
