"use strict";
// Shared numeric chart for analysis and uploaded collection records.
(() => {
const CANVAS_POINT_THRESHOLD = 800;
let selectedReel = null;
const canvasPainters = new Set();
const reelKey = row => row.reel_id || /\/reels?\/([A-Za-z0-9_-]+)/.exec(row.url || "")?.[1] || "";

function syncSelection() {
  if (typeof document.querySelectorAll === "function") {
    for (const dot of document.querySelectorAll(".visual-dot[data-reel-id]")) {
      const selected = dot.getAttribute("data-reel-id") === selectedReel;
      dot.classList.toggle("is-selected", selected);
      dot.setAttribute("aria-pressed", String(selected));
      dot.setAttribute("r", selected ? 6 : dot.classList.contains("is-user") ? 5 : 3.5);
      if (selected && dot.parentNode) dot.parentNode.appendChild(dot);
    }
  }
  for (const paint of canvasPainters) paint();
}

function selectReel(key) {
  selectedReel = selectedReel === key ? null : key;
  syncSelection();
}

function themeColors() {
  const style = typeof getComputedStyle === "function" && document.documentElement ? getComputedStyle(document.documentElement) : null;
  const read = (name, fallback) => style?.getPropertyValue(name)?.trim() || fallback;
  return {
    normal: read("--android", "#526fbd"),
    korean: read("--primary", "#117d88"),
    user: read("--danger", "#ad3e45"),
    selected: read("--warning", "#8c5a13"),
    ink: read("--ink", "#173047"),
    surface: read("--surface", "#ffffff"),
  };
}

window.CollectorScatter = (host, rows, xKey, yKey, xLabel, yLabel, identity, highlightKorean = false, userQuery = "", chartHeight = null) => {
  if (typeof host._scatterCleanup === "function") {
    host._scatterCleanup();
    host._scatterCleanup = null;
  }
  const query = userQuery.trim().replace(/^@/, "").toLowerCase();
  const ns = "http://www.w3.org/2000/svg";
  const number = new Intl.NumberFormat("ko-KR", {maximumFractionDigits: 1});
  const compact = new Intl.NumberFormat("ko-KR", {notation: "compact", maximumFractionDigits: 1});
  const make = (tag, attrs = {}, text) => {
    const element = document.createElementNS(ns, tag);
    for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, value);
    if (text !== undefined) element.textContent = text;
    return element;
  };
  const minX = xKey === "view_count" ? 10 : 0, minY = yKey === "view_count" ? 10 : 0;
  const points = rows.filter(row => Number.isFinite(row[xKey]) && row[xKey] >= minX && Number.isFinite(row[yKey]) && row[yKey] >= minY);
  host.replaceChildren();
  const note = document.createElement("p");
  note.className = "scatter-count";
  note.textContent = `${number.format(points.length)}개 점`;
  host.append(note);
  if (!points.length) return;
  const width = Math.max(chartHeight === null ? 320 : 220, host.clientWidth || 680), left = 75, top = 30;
  const plotWidth = width - left - 35;
  const height = chartHeight === null ? top + plotWidth * .7 + 65 : Math.max(180, chartHeight - 26);
  const plotHeight = height - top - 65;
  let maxX = Math.max(1, minX), maxY = Math.max(1, minY);
  for (const row of points) { maxX = Math.max(maxX, row[xKey]); maxY = Math.max(maxY, row[yKey]); }
  const timeAxes = ["duration", "video_duration_seconds", "first_product_exposure_seconds", "first_appeal_seconds"];
  const linearX = timeAxes.includes(xKey);
  const linearY = timeAxes.includes(yKey);
  const transformX = value => linearX ? value : Math.log10(1 + value);
  const transformY = value => linearY ? value : Math.log10(1 + value);
  maxX = transformX(maxX) * 1.05; maxY = transformY(maxY) * 1.05;
  const startX = transformX(minX), startY = transformY(minY);
  const xTicks = [];
  if (linearX) {
    const rawStep = maxX / Math.max(2, Math.min(5, Math.floor(plotWidth / 58)));
    const unit = 10 ** Math.floor(Math.log10(rawStep));
    const step = [1,2,5,10].find(value => value * unit >= rawStep) * unit;
    maxX = Math.ceil(maxX / step) * step;
    for (let value = 0; value <= maxX + step / 100; value += step)
      xTicks.push({value, position:value / maxX * plotWidth, major:true, label:true});
  }
  const yTicks = [];
  if (linearY) {
    const rawStep = maxY / Math.max(2, Math.min(5, Math.floor(plotHeight / 27)));
    const unit = 10 ** Math.floor(Math.log10(rawStep));
    const step = [1,2,5,10].find(value => value * unit >= rawStep) * unit;
    maxY = Math.ceil(maxY / step) * step;
    for (let value = 0; value <= maxY + step / 100; value += step)
      yTicks.push({value, position:value / maxY * plotHeight, major:true, label:true});
  }
  const scaleLabel = linearX || linearY ? `X축 ${linearX ? "선형" : "로그"} · Y축 ${linearY ? "선형" : "로그"}` : "양축 로그";
  const svg = make("svg", {viewBox: `0 0 ${width} ${height}`, role: "group", "aria-label": `X축 ${xLabel}, Y축 ${yLabel}, ${points.length}개 기록, ${scaleLabel} 산점도`});
  svg.append(make("title", {}, `${xLabel}와 ${yLabel} · 전체 기록`));
  // Natural log ticks, with intermediate labels only where they fit.
  function ticks(minimum, maximum, pixels, spacing) {
    const start = Math.log10(1 + minimum);
    const values = minimum === 0 ? [{value: 0, position: 0, major: true}] : [];
    for (let power = 0; power <= Math.ceil(maximum); power++) {
      for (let multiple = 1; multiple <= 9; multiple++) {
        const value = multiple * 10 ** power, position = (Math.log10(1 + value) - start) / (maximum - start) * pixels;
        if (value >= minimum && position <= pixels) values.push({value, position, major: multiple === 1});
      }
    }
    const labels = [];
    for (const tick of [...values.filter(tick => tick.major), ...values.filter(tick => !tick.major)]) {
      tick.label = labels.every(position => Math.abs(position - tick.position) >= spacing);
      if (tick.label) labels.push(tick.position);
    }
    return values;
  }
  for (const tick of (linearX ? xTicks : ticks(minX, maxX, plotWidth, 58))) {
    const x = left + tick.position;
    if (tick.major) svg.append(make("line", {x1:x, y1:top, x2:x, y2:top + plotHeight, class:"visual-gridline"}));
    svg.append(make("line", {x1:x, y1:top + plotHeight, x2:x, y2:top + plotHeight + (tick.major ? 7 : 4), class:"visual-axis-tick"}));
    if (tick.label) svg.append(make("text", {x, y:top + plotHeight + 24, "text-anchor":"middle", class:"visual-axis"}, linearX ? number.format(tick.value) : compact.format(tick.value)));
  }
  for (const tick of (linearY ? yTicks : ticks(minY, maxY, plotHeight, 27))) {
    const y = top + plotHeight - tick.position;
    if (tick.major) svg.append(make("line", {x1:left, y1:y, x2:left + plotWidth, y2:y, class:"visual-gridline"}));
    svg.append(make("line", {x1:left - (tick.major ? 7 : 4), y1:y, x2:left, y2:y, class:"visual-axis-tick"}));
    if (tick.label) svg.append(make("text", {x:left - 12, y:y + 4, "text-anchor":"end", class:"visual-axis"}, linearY ? number.format(tick.value) : compact.format(tick.value)));
  }
  svg.append(make("text", {x: left, y: 16, class: "visual-axis"}, yLabel));
  svg.append(make("text", {x: left + plotWidth / 2, y: height - 12, "text-anchor": "middle", class: "visual-axis"}, xLabel));

  let canvas = null;
  let ctx = null;
  if (points.length >= CANVAS_POINT_THRESHOLD) {
    const candidate = document.createElement("canvas");
    if (typeof candidate.getContext === "function") {
      ctx = candidate.getContext("2d");
      if (ctx) canvas = candidate;
    }
  }

  if (canvas && ctx) {
    const dpr = Math.max(1, Number(window.devicePixelRatio) || 1);
    canvas.className = "visual-scatter-canvas";
    canvas.width = Math.round(width * dpr);
    canvas.height = Math.round(height * dpr);
    canvas.setAttribute("role", "img");
    canvas.setAttribute("tabindex", "0");
    canvas.setAttribute("aria-label", `${xLabel}와 ${yLabel} 산점도 점 레이어 (${points.length}개 점)`);
    const cellSize = 16;
    const spatial = new Map();
    const normalPts = [], koreanPts = [], userPts = [], allPts = [];
    for (const row of points) {
      const korean = Boolean(highlightKorean && window.CollectorKorean?.value(row) === true);
      const user = Boolean(query && (row.username || "").trim().replace(/^@/, "").toLowerCase().includes(query));
      const cx = left + (transformX(row[xKey]) - startX) / (maxX - startX) * plotWidth;
      const cy = top + plotHeight * (1 - (transformY(row[yKey]) - startY) / (maxY - startY));
      const key = reelKey(row);
      const item = {cx, cy, row, key, korean, user};
      allPts.push(item);
      if (user) userPts.push(item);
      else if (korean) koreanPts.push(item);
      else normalPts.push(item);
      const cellKey = `${Math.floor(cx / cellSize)},${Math.floor(cy / cellSize)}`;
      let bucket = spatial.get(cellKey);
      if (!bucket) { bucket = []; spatial.set(cellKey, bucket); }
      bucket.push(item);
    }

    const paint = () => {
      const colors = themeColors();
      ctx.save();
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.scale(dpr, dpr);
      const drawGroup = (items, fill, alpha, radius, stroke, lineWidth) => {
        if (!items.length) return;
        ctx.globalAlpha = alpha;
        ctx.fillStyle = fill;
        ctx.beginPath();
        for (const pt of items) {
          if (pt.key && pt.key === selectedReel) continue;
          ctx.moveTo(pt.cx + radius, pt.cy);
          ctx.arc(pt.cx, pt.cy, radius, 0, Math.PI * 2);
        }
        ctx.fill();
        if (stroke) {
          ctx.strokeStyle = stroke;
          ctx.lineWidth = lineWidth;
          ctx.stroke();
        }
      };
      drawGroup(normalPts, colors.normal, 0.65, 3.5, null, 0);
      drawGroup(koreanPts, colors.korean, 1, 3.5, null, 0);
      drawGroup(userPts, colors.user, 1, 5, colors.surface, 1);
      if (selectedReel) {
        const selectedItems = allPts.filter(pt => pt.key === selectedReel);
        if (selectedItems.length) {
          ctx.globalAlpha = 1;
          ctx.fillStyle = colors.selected;
          ctx.strokeStyle = colors.ink;
          ctx.lineWidth = 2;
          for (const pt of selectedItems) {
            ctx.beginPath();
            ctx.arc(pt.cx, pt.cy, 6, 0, Math.PI * 2);
            ctx.fill();
            ctx.stroke();
          }
        }
      }
      ctx.restore();
    };

    const hitTest = event => {
      const rect = canvas.getBoundingClientRect();
      if (!rect.width || !rect.height) return null;
      const x = (event.clientX - rect.left) * (width / rect.width);
      const y = (event.clientY - rect.top) * (height / rect.height);
      const gx = Math.floor(x / cellSize), gy = Math.floor(y / cellSize);
      let best = null, bestDistSq = 81;
      for (let dx = -1; dx <= 1; dx++) {
        for (let dy = -1; dy <= 1; dy++) {
          const bucket = spatial.get(`${gx + dx},${gy + dy}`);
          if (!bucket) continue;
          for (let i = bucket.length - 1; i >= 0; i--) {
            const pt = bucket[i];
            const distSq = (pt.cx - x) ** 2 + (pt.cy - y) ** 2;
            if (distSq <= bestDistSq) { best = pt; bestDistSq = distSq; }
          }
        }
      }
      return best;
    };

    if (typeof canvas.addEventListener === "function") {
      canvas.addEventListener("pointermove", event => {
        const hit = hitTest(event);
        if (hit) {
          hit.text ||= `${identity(hit.row)}${hit.korean ? " · 한국" : ""} · ${xLabel}: ${number.format(hit.row[xKey])} · ${yLabel}: ${number.format(hit.row[yKey])}`;
          canvas.title = hit.text;
          canvas.style.cursor = hit.key ? "pointer" : "default";
        } else {
          canvas.title = "";
          canvas.style.cursor = "default";
        }
      });
      canvas.addEventListener("click", event => {
        const hit = hitTest(event);
        if (hit?.key) selectReel(hit.key);
      });
      canvas.addEventListener("keydown", event => {
        if (event.key === "Escape" && selectedReel) {
          event.preventDefault();
          selectReel(selectedReel);
        }
      });
    }

    canvasPainters.add(paint);
    host._scatterCleanup = () => canvasPainters.delete(paint);
    paint();
    host.append(svg, canvas);
    return;
  }

  const highlighted = [], koreanPoints = [], userPoints = [];
  for (const row of points) {
    const korean = highlightKorean && window.CollectorKorean.value(row) === true;
    const user = Boolean(query && (row.username || "").trim().replace(/^@/, "").toLowerCase().includes(query));
    const dotClass = "visual-dot" + (korean ? " is-korean" : "") + (user ? " is-user" : "");
    const text = `${identity(row)}${korean ? " · 한국" : ""} · ${xLabel}: ${number.format(row[xKey])} · ${yLabel}: ${number.format(row[yKey])}`;
    const dot = make("circle", {cx: left + (transformX(row[xKey]) - startX) / (maxX - startX) * plotWidth, cy: top + plotHeight * (1 - (transformY(row[yKey]) - startY) / (maxY - startY)), r: user ? 5 : 3.5, class: dotClass});
    dot.append(make("title", {}, text));
    const key = reelKey(row), selected = Boolean(key && key === selectedReel);
    if (key) {
      dot.setAttribute("data-reel-id", key);
      dot.setAttribute("role", "button");
      dot.setAttribute("tabindex", "0");
      dot.setAttribute("aria-label", text);
      dot.setAttribute("aria-pressed", String(selected));
      dot.addEventListener("click", () => selectReel(key));
      dot.addEventListener("keydown", event => {
        if (event.key === "Enter" || event.key === " ") { event.preventDefault(); selectReel(key); }
        if (event.key === "Escape" && selectedReel) { event.preventDefault(); selectReel(selectedReel); }
      });
    }
    if (selected) {
      dot.setAttribute("class", dotClass + " is-selected");
      dot.setAttribute("r", "6");
      highlighted.push(dot);
    } else if (user) userPoints.push(dot);
    else if (korean) koreanPoints.push(dot);
    else svg.append(dot);
  }
  svg.append(...koreanPoints, ...userPoints, ...highlighted);
  host.append(svg);
};

window.CollectorScatter.clearSelection = () => {
  if (selectedReel !== null) {
    selectedReel = null;
    syncSelection();
  }
};

})();
