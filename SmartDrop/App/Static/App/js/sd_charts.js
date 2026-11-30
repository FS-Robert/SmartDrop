/* Tema de Chart.js con los tokens de smartdrop.css ("Agua de la zona").
 *
 * Cargar después de chart.umd.min.js. Ajusta Chart.defaults (tipografía, cuadrícula, ejes, tooltip,
 * leyenda) y expone window.SDCharts con:
 *   SDCharts.color('agua')          -> valor del token --c-agua (sirve en modo claro y oscuro)
 *   SDCharts.alpha('agua', 0.15)    -> el mismo color con transparencia
 *   SDCharts.series(i)              -> color de la serie i (agua, añil, ok, sol)
 *   SDCharts.degradado('agua')      -> relleno que se desvanece hacia abajo (para áreas de líneas)
 * Si el tema cambia (data-theme / clase dark-mode), las gráficas existentes se repintan.
 */
(function () {
  'use strict';
  if (!window.Chart) return;

  const root = document.documentElement;
  const SERIES = ['agua', 'anil', 'ok-dot', 'warn-dot'];

  function color(name) {
    const target = document.body || root;
    const value = getComputedStyle(target).getPropertyValue(`--c-${name}`).trim();
    return value || '#1D8FB8';
  }

  function alpha(name, amount) {
    const value = color(name);
    const hex = value.replace('#', '');
    if (/^[0-9a-f]{6}$/i.test(hex)) {
      const n = parseInt(hex, 16);
      return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${amount})`;
    }
    return value;
  }

  function font(name) {
    const value = getComputedStyle(root).getPropertyValue(name).trim();
    return value || 'system-ui, sans-serif';
  }

  function applyDefaults() {
    const d = window.Chart.defaults;
    d.font.family = font('--font-text');
    d.font.size = 13;
    d.color = color('ink-3');
    d.borderColor = color('line');
    d.maintainAspectRatio = false;
    // Las gráficas se dibujan con calma al aparecer (nada de movimiento si el usuario lo pidió).
    const calm = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    // Se cambian solo la duración y la curva: reemplazar todo el objeto rompía la gráfica al cambiar
    // de Día/Semana/Mes con el mouse encima ("this._fn is not a function").
    if (calm) {
      d.animation = false;
    } else {
      d.animation.duration = 900;
      d.animation.easing = 'easeOutQuart';
    }
    d.elements.line.borderWidth = 2.5;
    d.elements.line.tension = 0.35;
    d.elements.point.radius = 0;
    d.elements.point.hoverRadius = 5;
    d.elements.bar.borderRadius = 6;
    d.elements.bar.borderSkipped = false;
    d.plugins.legend.labels.usePointStyle = true;
    d.plugins.legend.labels.pointStyle = 'rectRounded';
    d.plugins.legend.labels.boxWidth = 10;
    d.plugins.legend.labels.boxHeight = 10;
    d.plugins.legend.labels.color = color('ink-2');
    d.plugins.tooltip.backgroundColor = color('ink');
    d.plugins.tooltip.titleColor = color('surface');
    d.plugins.tooltip.bodyColor = color('surface');
    d.plugins.tooltip.padding = 10;
    d.plugins.tooltip.cornerRadius = 10;
    d.plugins.tooltip.displayColors = true;
    d.plugins.tooltip.boxPadding = 4;
    d.scale.grid.color = color('line');
    d.scale.border.display = false;
    d.scale.ticks.color = color('ink-3');
    // Al pasar el dedo o el mouse se ve el dato más cercano, sin tener que atinarle al punto.
    d.interaction = { mode: 'index', intersect: false };
    d.elements.point.hoverBorderWidth = 3;
    d.elements.point.hoverBorderColor = color('surface');
  }

  // Relleno del área: color fuerte arriba que se va desvaneciendo hacia abajo (igual que en la app).
  function degradado(name, fuerza) {
    const arriba = typeof fuerza === 'number' ? fuerza : 0.3;
    return (context) => {
      const chart = context.chart;
      const area = chart.chartArea;
      if (!area) return alpha(name, arriba / 2);
      const relleno = chart.ctx.createLinearGradient(0, area.top, 0, area.bottom);
      relleno.addColorStop(0, alpha(name, arriba));
      relleno.addColorStop(1, alpha(name, 0));
      return relleno;
    };
  }

  applyDefaults();

  window.SDCharts = {
    color,
    alpha,
    degradado,
    series(i) { return color(SERIES[i % SERIES.length]); },
    refresh() {
      applyDefaults();
      Object.values(window.Chart.instances || {}).forEach((chart) => {
        if (typeof chart.$sdRecolor === 'function') chart.$sdRecolor();
        chart.update('none');
      });
    },
  };

  // Repintar si el usuario cambia entre modo claro y oscuro con la página abierta.
  const observer = new MutationObserver(() => window.SDCharts.refresh());
  const watch = { attributes: true, attributeFilter: ['data-theme', 'class'] };
  observer.observe(root, watch);
  if (document.body) observer.observe(document.body, watch);
}());
