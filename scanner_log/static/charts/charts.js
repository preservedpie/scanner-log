// Tiny dependency-free SVG charts for the Trends page: stacked columns, a line, a heatmap.
// Specs (from the dataviz method): columns <= 24px with a 4px rounded top and a 2px surface gap
// between stacked segments; 2px lines with >= 8px end dots in a 2px surface ring; hairline,
// solid, recessive grid; text never in series colours; a legend for >= 2 series; hover tooltips
// on every mark (crosshair for the line); every chart has a table view. All labels are inserted
// with textContent (they come from radio metadata).
(function () {
  const NS = 'http://www.w3.org/2000/svg';
  const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
  const S = (tag, attrs = {}, parent) => {
    const e = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
    if (parent) parent.appendChild(e);
    return e;
  };
  const H = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const fmtN = n => n >= 10000 ? (n / 1000).toFixed(0) + 'K' : n.toLocaleString('en-US');
  function niceMax(v) { if (v <= 0) return 1; const p = 10 ** Math.floor(Math.log10(v)); for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= v) return m * p; return 10 * p; }
  const dayLabel = d => new Date(d + 'T12:00').toLocaleDateString('en-US', {month: 'short', day: 'numeric'});
  const dow = d => new Date(d + 'T12:00').toLocaleDateString('en-US', {weekday: 'short'});

  // one shared tooltip
  const tip = H('div', 'viz-tip'); tip.hidden = true; document.addEventListener('DOMContentLoaded', () => document.body.append(tip));
  function showTip(evt, title, rows) {
    tip.replaceChildren(H('div', 'viz-tip-t', title));
    for (const r of rows) {
      const row = H('div', 'viz-tip-r');
      if (r.color) { const k = H('span', 'viz-key'); k.style.background = r.color; row.append(k); }
      row.append(H('b', null, r.value), H('span', 'viz-tip-n', ' ' + r.name));
      tip.append(row);
    }
    tip.hidden = false;
    const x = (evt.clientX ?? evt.target.getBoundingClientRect().right) + 14, y = (evt.clientY ?? evt.target.getBoundingClientRect().top) + 14;
    const w = tip.offsetWidth, h = tip.offsetHeight;
    tip.style.left = Math.min(x, innerWidth - w - 8) + 'px';
    tip.style.top = Math.min(y, innerHeight - h - 8) + 'px';
  }
  const hideTip = () => { tip.hidden = true; };

  function legend(box, series, shape) {
    const lg = H('div', 'viz-legend');
    for (const s of series) {
      const it = H('span', 'viz-legend-i');
      const k = H('span', shape === 'line' ? 'viz-key line' : 'viz-key'); k.style.background = s.color;
      it.append(k, document.createTextNode(s.name)); lg.append(it);
    }
    box.append(lg);
  }

  function table(box, head, rows) {
    const d = H('details', 'viz-table'); d.append(H('summary', null, 'table'));
    const t = H('table'); const tr = H('tr'); head.forEach(h => tr.append(H('th', null, h))); t.append(tr);
    rows.forEach(r => { const tr = H('tr'); r.forEach((c, i) => tr.append(H('td', i ? 'num' : null, typeof c === 'number' ? c.toLocaleString('en-US') : c))); t.append(tr); });
    d.append(t); box.append(d);
  }

  function frame(box, height) {
    const W = Math.max(320, box.clientWidth), M = {l: 44, r: 12, t: 22, b: 28};
    const svg = S('svg', {width: W, height, viewBox: `0 0 ${W} ${height}`, role: 'img'});
    box.append(svg);
    return {svg, W, M, iw: W - M.l - M.r, ih: height - M.t - M.b};
  }

  function yAxis(svg, M, iw, ih, max, unit = '') {
    for (let i = 0; i <= 4; i++) {
      const v = max * i / 4, y = M.t + ih - ih * i / 4;
      S('line', {x1: M.l, x2: M.l + iw, y1: y, y2: y, stroke: i ? css('--viz-grid') : css('--viz-axis'), 'stroke-width': 1}, svg);
      S('text', {x: M.l - 6, y: y + 4, 'text-anchor': 'end', class: 'viz-tick'}, svg).textContent = fmtN(v) + unit;
    }
  }

  // ------------------------------------------------------------ stacked columns
  // data: {days:[YYYY-MM-DD], series:[{name,color,values[]}], marks:[{day,label}]}
  function stacked(box, data, {height = 260, unit = 'calls'} = {}) {
    box.replaceChildren();
    const {svg, M, iw, ih} = frame(box, height);
    const n = data.days.length, totals = data.days.map((_, i) => data.series.reduce((a, s) => a + s.values[i], 0));
    const max = niceMax(Math.max(...totals, 1));
    yAxis(svg, M, iw, ih, max);
    const band = iw / n, bw = Math.min(24, band * 0.7), x = i => M.l + i * band + (band - bw) / 2;
    const y = v => ih * v / max;
    const every = Math.ceil(n / Math.max(2, Math.floor(iw / 64)));
    data.days.forEach((d, i) => {
      if (i % every === 0 || i === n - 1) S('text', {x: x(i) + bw / 2, y: M.t + ih + 18, 'text-anchor': 'middle', class: 'viz-tick'}, svg).textContent = dayLabel(d);
      let base = M.t + ih;
      const segs = data.series.map(s => ({s, v: s.values[i]})).filter(z => z.v > 0);
      segs.forEach((z, k) => {
        const h = y(z.v), top = k === segs.length - 1;
        const gap = k ? 2 : 0;                      // 2px surface gap between stacked segments
        const hh = Math.max(0, h - gap);
        if (hh <= 0) { base -= h; return; }
        const r = top ? Math.min(4, hh) : 0;
        const x0 = x(i), y0 = base - h, w = bw;
        // rounded top only, square at the baseline
        const p = r ? `M${x0},${y0 + hh}V${y0 + r}Q${x0},${y0} ${x0 + r},${y0}H${x0 + w - r}Q${x0 + w},${y0} ${x0 + w},${y0 + r}V${y0 + hh}Z`
                    : `M${x0},${y0}H${x0 + w}V${y0 + hh}H${x0}Z`;
        S('path', {d: p, fill: z.s.color, class: 'viz-mark'}, svg);
        base -= h;
      });
      // hit target: the whole band column (bigger than the marks)
      const hit = S('rect', {x: M.l + i * band, y: M.t, width: band, height: ih, fill: 'transparent', tabindex: 0, class: 'viz-hit'}, svg);
      const rows = data.series.map(s => ({color: s.color, value: s.values[i].toLocaleString('en-US'), name: s.name})).filter((r, k) => data.series[k].values[i] > 0).reverse();
      const t = `${dow(d)} ${dayLabel(d)} · ${totals[i].toLocaleString('en-US')} ${unit}`;
      const on = e => showTip(e, t, rows);
      hit.addEventListener('pointermove', on); hit.addEventListener('focus', on);
      hit.addEventListener('pointerleave', hideTip); hit.addEventListener('blur', hideTip);
    });
    // reference marks (e.g. "State Patrol avoided"): hairline + label
    (data.marks || []).forEach((m, k) => {
      const i = data.days.indexOf(m.day); if (i < 0) return;
      const xx = M.l + i * band;
      S('line', {x1: xx, x2: xx, y1: M.t - 6, y2: M.t + ih, stroke: css('--viz-ref'), 'stroke-width': 1}, svg);
      S('text', {x: xx + 4, y: M.t - 8 + (k % 2) * 0, class: 'viz-ref'}, svg).textContent = m.label;
    });
    legend(box, [...data.series].reverse(), 'rect');
    table(box, ['day', ...data.series.map(s => s.name), 'total'],
          data.days.map((d, i) => [`${dow(d)} ${d}`, ...data.series.map(s => s.values[i]), totals[i]]));
  }

  // ------------------------------------------------------------ single line (a share, 0..100%)
  function line(box, data, {height = 200, name = '', color} = {}) {
    box.replaceChildren();
    const {svg, M, iw, ih} = frame(box, height);
    const vals = data.values, n = vals.length;
    const max = niceMax(Math.max(...vals.filter(v => v != null), 1));
    yAxis(svg, M, iw, ih, max, '%');
    const x = i => M.l + (n === 1 ? iw / 2 : iw * i / (n - 1)), y = v => M.t + ih - ih * v / max;
    const every = Math.ceil(n / Math.max(2, Math.floor(iw / 64)));
    data.days.forEach((d, i) => { if (i % every === 0 || i === n - 1) S('text', {x: x(i), y: M.t + ih + 18, 'text-anchor': 'middle', class: 'viz-tick'}, svg).textContent = dayLabel(d); });
    let dpath = '', pen = false;
    vals.forEach((v, i) => { if (v == null) { pen = false; return; } dpath += (pen ? 'L' : 'M') + x(i) + ',' + y(v); pen = true; });
    S('path', {d: dpath, fill: 'none', stroke: color, 'stroke-width': 2, 'stroke-linejoin': 'round', 'stroke-linecap': 'round'}, svg);
    const last = vals.map((v, i) => [v, i]).filter(z => z[0] != null).pop();
    if (last) {
      S('circle', {cx: x(last[1]), cy: y(last[0]), r: 4, fill: color, stroke: css('--viz-surface'), 'stroke-width': 2}, svg);
      S('text', {x: x(last[1]) - 6, y: y(last[0]) - 9, 'text-anchor': 'end', class: 'viz-label'}, svg).textContent = last[0].toFixed(0) + '%';
    }
    // crosshair snaps to the nearest day
    const cross = S('line', {y1: M.t, y2: M.t + ih, stroke: css('--viz-axis'), 'stroke-width': 1, visibility: 'hidden'}, svg);
    const dot = S('circle', {r: 4, fill: color, stroke: css('--viz-surface'), 'stroke-width': 2, visibility: 'hidden'}, svg);
    const hit = S('rect', {x: M.l, y: M.t, width: iw, height: ih, fill: 'transparent', tabindex: 0}, svg);
    let focusI = n - 1;
    const at = (i, e) => {
      i = Math.max(0, Math.min(n - 1, i)); focusI = i;
      cross.setAttribute('x1', x(i)); cross.setAttribute('x2', x(i)); cross.setAttribute('visibility', 'visible');
      if (vals[i] != null) { dot.setAttribute('cx', x(i)); dot.setAttribute('cy', y(vals[i])); dot.setAttribute('visibility', 'visible'); } else dot.setAttribute('visibility', 'hidden');
      showTip(e, `${dow(data.days[i])} ${dayLabel(data.days[i])}`, [{color, value: vals[i] == null ? '–' : vals[i].toFixed(1) + '%', name}]);
    };
    hit.addEventListener('pointermove', e => { const r = svg.getBoundingClientRect(); at(Math.round((e.clientX - r.left - M.l) / (iw / Math.max(1, n - 1))), e); });
    hit.addEventListener('keydown', e => { if (e.key === 'ArrowLeft') at(focusI - 1, {target: hit}); if (e.key === 'ArrowRight') at(focusI + 1, {target: hit}); });
    hit.addEventListener('focus', () => at(focusI, {target: hit}));
    const off = () => { hideTip(); cross.setAttribute('visibility', 'hidden'); dot.setAttribute('visibility', 'hidden'); };
    hit.addEventListener('pointerleave', off); hit.addEventListener('blur', off);
    table(box, ['day', name], data.days.map((d, i) => [`${dow(d)} ${d}`, vals[i] == null ? '–' : vals[i].toFixed(1) + '%']));
  }

  // ------------------------------------------------------------ heatmap (weekday x hour, sequential one hue)
  function heatmap(box, data, {ramp}) {
    box.replaceChildren();
    const rows = data.rows, cols = 24, cw = Math.max(12, Math.min(30, (box.clientWidth - 50) / cols)), ch = 22;
    const W = 44 + cols * cw + 4, Hh = 20 + rows.length * ch + 4;
    const svg = S('svg', {width: W, height: Hh, viewBox: `0 0 ${W} ${Hh}`, role: 'img'}); box.append(svg);
    const max = Math.max(...data.values.flat(), 0.001);
    const color = v => ramp[Math.min(ramp.length - 1, Math.floor((v / max) * (ramp.length - 1) + 0.0001))];
    for (let h = 0; h < cols; h += 3) S('text', {x: 44 + h * cw + cw / 2, y: 13, 'text-anchor': 'middle', class: 'viz-tick'}, svg).textContent = h === 0 ? '12a' : h < 12 ? h + 'a' : h === 12 ? '12p' : (h - 12) + 'p';
    rows.forEach((r, ri) => {
      S('text', {x: 38, y: 20 + ri * ch + ch / 2 + 4, 'text-anchor': 'end', class: 'viz-tick'}, svg).textContent = r;
      for (let h = 0; h < cols; h++) {
        const v = data.values[ri][h];
        const c = S('rect', {x: 44 + h * cw + 1, y: 20 + ri * ch + 1, width: cw - 2, height: ch - 2, rx: 2, fill: color(v), tabindex: 0, class: 'viz-cell'}, svg);
        const hr = h === 0 ? '12 AM' : h < 12 ? h + ' AM' : h === 12 ? '12 PM' : (h - 12) + ' PM';
        const on = e => showTip(e, `${r} ${hr}`, [{value: v.toFixed(1), name: 'calls per hour on average'}]);
        c.addEventListener('pointermove', on); c.addEventListener('focus', on);
        c.addEventListener('pointerleave', hideTip); c.addEventListener('blur', hideTip);
      }
    });
    // ramp key
    const key = H('div', 'viz-legend'); key.append(H('span', 'dim', 'fewer '));
    ramp.forEach(c => { const k = H('span', 'viz-key'); k.style.background = c; k.style.marginRight = '1px'; key.append(k); });
    key.append(H('span', 'dim', ` more (max ${max.toFixed(1)} calls/h)`)); box.append(key);
    table(box, ['', ...Array.from({length: 24}, (_, h) => String(h))], rows.map((r, ri) => [r, ...data.values[ri].map(v => +v.toFixed(1))]));
  }

  window.Viz = {stacked, line, heatmap};
})();
