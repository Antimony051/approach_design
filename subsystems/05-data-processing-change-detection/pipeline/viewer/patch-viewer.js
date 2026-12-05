"use strict";

const element = id => document.getElementById(id);
const capture = element("capture");
const filter = element("filter");
const gallery = element("tiles");
const rgb = element("rgb");
const layer = element("layer");
const overlay = element("overlay");
const opacity = element("opacity");
const context = overlay.getContext("2d");
const legend = element("legend");
const sweepReview = new SweepReview(overlay, legend);
const evidenceReview = new EvidenceReview(overlay, legend, updateLayer);
const marker = element("marker");
const status = element("status");
const pointStatus = element("point-status");
const featureMode = element("feature-mode");
const featureWidth = element("feature-width");
const intensityThreshold = element("feature-intensity");
const heightThreshold = element("feature-height");
const prev = element("prev");
const next = element("next");
const url = new URL(location.href);
const number = new Intl.NumberFormat();
const palette = [[70, 84, 206], [43, 168, 212], [86, 212, 165], [244, 220, 99], [240, 138, 80]];
const supportColors = [[0, 0, 0, 0], [243, 182, 81, 195], [62, 221, 180, 158]];
const featureColors = {blue: [86, 201, 251], amber: [255, 189, 101], pink: [242, 151, 219]};
const recordWords = 7;

let catalog = [];
let visible = [];
let selected = -1;
let request;
let data;
let featureLoad;
let photoPixels;
let featurePixel = -1;

function apiPath(product, tile) {
  return `/patch/${encodeURIComponent(product.key)}/${encodeURIComponent(tile.id)}/`;
}

async function get(path, signal) {
  const response = await fetch(path, {signal});
  if (!response.ok) throw Error(`${response.status} ${response.statusText}`);
  return response;
}

function captureLabel(run) {
  const stamp = /^(\d{4})(\d\d)(\d\d)T(\d\d)(\d\d)(\d\d)/.exec(run);
  if (!stamp) return run;
  const [, year, month, day, hour, minute, second] = stamp;
  return `${year}-${month}-${day} ${hour}:${minute}:${second} UTC`;
}

function rows(target, values) {
  target.replaceChildren();
  for (const [label, value] of values) {
    const term = document.createElement("dt");
    const detail = document.createElement("dd");
    term.textContent = label;
    detail.textContent = value;
    target.append(term, detail);
  }
}

function percentage(value) {
  return `${(100 * value).toFixed(1)}%`;
}

function buildGallery(preferredId) {
  const product = catalog[capture.selectedIndex];
  visible = product.tiles.filter(tile => filter.value === "all" ||
    (filter.value === "with" ? tile.first_returns > 0 : tile.first_returns === 0));
  gallery.replaceChildren();
  gallery.scrollTop = 0;
  for (const [index, tile] of visible.entries()) {
    const button = document.createElement("button");
    button.className = "tile";
    button.type = "button";
    button.title = `${tile.id} · ${number.format(tile.first_returns)} returns`;
    const thumb = document.createElement("img");
    thumb.className = "checker";
    thumb.alt = "";
    thumb.loading = "lazy";
    thumb.decoding = "async";
    thumb.src = apiPath(product, tile) + "rgb.png";
    const label = document.createElement("span");
    label.textContent = tile.id;
    button.append(thumb, label);
    button.addEventListener("click", () => selectPatch(index));
    gallery.append(button);
  }
  element("count").textContent = `${visible.length} of ${product.tiles.length}`;
  const preferred = visible.findIndex(tile => tile.id === preferredId);
  const example = visible.findIndex(tile => tile.measured_surface_fraction_of_rgb >= .55 &&
    tile.visible_rgb_fraction >= .55 && tile.first_returns > 0);
  const hasReturns = visible.findIndex(tile => tile.first_returns > 0);
  selected = -1;
  selectPatch(visible.length ? [preferred, example, hasReturns, 0].find(index => index >= 0) : -1);
}

function selectPatch(index) {
  request?.abort();
  request = new AbortController();
  featureLoad?.controller.abort();
  featureLoad = null;
  photoPixels = null;
  featurePixel = -1;
  gallery.children[selected]?.removeAttribute("aria-current");
  selected = index;
  const product = catalog[capture.selectedIndex];
  const tile = visible[index];
  element("inspection").hidden = !tile;
  element("details").hidden = !tile;
  element("title").textContent = tile?.id ?? "No matching patches";
  element("position").textContent = tile ? `${index + 1} / ${visible.length}` : "";
  prev.disabled = index <= 0;
  next.disabled = index < 0 || index >= visible.length - 1;
  status.textContent = tile ? "Loading LiDAR…" : "Choose a different return filter to see more patches.";
  pointStatus.textContent = "";
  rows(element("point"), []);
  marker.hidden = true;
  data = null;
  url.searchParams.set("run", product.run);
  if (tile) url.searchParams.set("patch", tile.id);
  else url.searchParams.delete("patch");
  if (!tile) {
    evidenceReview.show(false);
    saveSelection();
    return;
  }

  const button = gallery.children[index];
  button.setAttribute("aria-current", "true");
  const list = gallery.getBoundingClientRect();
  const item = button.getBoundingClientRect();
  if (item.top < list.top) gallery.scrollTop += item.top - list.top - 4;
  if (item.bottom > list.bottom) gallery.scrollTop += item.bottom - list.bottom + 4;

  const base = apiPath(product, tile);
  const signal = request.signal;
  rgb.hidden = true;
  rgb.alt = `Pavement patch ${tile.id}`;
  rgb.src = base + "rgb.png";
  // Reveal only the current image after the browser replaces the previous one.
  const revealImage = () => {
    if (signal.aborted) return;
    rgb.hidden = false;
    if (layer.value === "features") renderOverlay();
  };
  rgb.decode().then(revealImage, revealImage);
  overlay.width = overlay.height = tile.size_px;
  updateLayer();
  const [col, row] = tile.origin_col_row;
  rows(element("stats"), [
    ["Patch size", `${tile.size_px} × ${tile.size_px} px`],
    ["Ground width", `${(tile.size_px * tile.pixel_size_m).toFixed(2)} m`],
    ["Pixel spacing", `${(tile.pixel_size_m * 1000).toFixed(1)} mm`],
    ["Mosaic origin (col, row)", `${col}, ${row}`],
    ["Visible RGB", percentage(tile.visible_rgb_fraction)],
    ["RGB with measured support", percentage(tile.measured_surface_fraction_of_rgb)],
    ["LiDAR first returns", number.format(tile.first_returns)],
  ]);
  element("rgb-link").href = rgb.src;
  const npz = element("npz-link");
  npz.href = base + "lidar.npz";
  npz.download = `${tile.id}.npz`;
  loadLidar(base + "overlay", tile, signal);
}

function indexPoints(points, size) {
  const cells = new Int32Array(size * size).fill(-1);
  for (let i = 0; i < points.length; i += recordWords) {
    const u = points[i];
    const v = points[i + 1];
    if (!Number.isFinite(u) || !Number.isFinite(v)) continue;
    const x = Math.max(0, Math.min(size - 1, Math.floor(u + .5)));
    const y = Math.max(0, Math.min(size - 1, Math.floor(v + .5)));
    const cell = y * size + x;
    const previous = cells[cell];
    if (previous < 0 || (u - x) ** 2 + (v - y) ** 2 <
      (points[previous] - x) ** 2 + (points[previous + 1] - y) ** 2) cells[cell] = i;
  }
  return cells;
}

async function loadLidar(path, tile, signal) {
  try {
    const response = await get(path, signal);
    const buffer = await response.arrayBuffer();
    if (signal.aborted) return;
    const words = tile.first_returns * recordWords;
    const supportOffset = 16 + words * 4;
    if (buffer.byteLength !== supportOffset + tile.size_px ** 2) throw Error("Unexpected LiDAR file size");
    const points = new Float32Array(buffer, 16, words);
    data = {
      limits: new Float32Array(buffer, 0, 4), points,
      integers: new Uint32Array(buffer, 16, words),
      support: new Uint8Array(buffer, supportOffset),
      cells: indexPoints(points, tile.size_px),
    };
    status.textContent = "";
    pointStatus.textContent = tile.first_returns ? "Click near a return on the patch to inspect it." :
      "No first returns were recorded in this patch.";
    renderOverlay();
  } catch (error) {
    if (signal.aborted) return;
    status.textContent = `Could not load LiDAR for this patch (${error.message}).`;
  }
}

function color(value, low, high) {
  const t = high > low ? Math.min(1, Math.max(0, (value - low) / (high - low))) : .5;
  const p = t * (palette.length - 1);
  const i = Math.min(palette.length - 2, Math.floor(p));
  const start = palette[i];
  const end = palette[i + 1];
  return [start[0] + (end[0] - start[0]) * (p - i), start[1] + (end[1] - start[1]) * (p - i),
    start[2] + (end[2] - start[2]) * (p - i), 255];
}

function showLegend(low, high) {
  if (layer.value === "support") {
    // Static labels and colors for the three values in the exported support mask.
    legend.innerHTML = `<div class="swatches">
      <span style="--swatch:#3eddb4">Measured</span>
      <span style="--swatch:#f3b651">Interpolated</span>
      <span style="--swatch:#4b5559">Unsupported (clear)</span>
    </div>`;
    return;
  }
  const elevation = layer.value === "elevation";
  const label = elevation ? "Local Z (m)" : "Scanner intensity";
  const digits = elevation ? 3 : 1;
  legend.innerHTML = `<div class="scale"><div class="gradient"></div><div class="ticks"></div></div>
    <p>${label} · tile scale clipped at the 2nd and 98th percentiles</p>`;
  for (const value of [low, high]) {
    const tick = document.createElement("span");
    tick.textContent = value.toFixed(digits);
    legend.querySelector(".ticks").append(tick);
  }
}

function saveSelection() {
  url.searchParams.delete("cue");
  url.searchParams.delete("evidence_view");
  if (layer.value === "features") {
    url.searchParams.set("layer", "features");
    url.searchParams.set("feature", featureMode.value);
  } else {
    url.searchParams.delete("feature");
    if (layer.value === "evidence") {
      url.searchParams.set("layer", "evidence");
      url.searchParams.set("cue", evidenceReview.method);
      url.searchParams.set("evidence_view", evidenceReview.view.value);
    } else url.searchParams.delete("layer");
  }
  evidenceReview.saveThresholds(url.searchParams);
  history.replaceState(null, "", url);
}

function updateLayer() {
  const showing = layer.value === "features";
  const mode = featureMode.value;
  const sweeps = mode === "sweeps";
  const tile = visible[selected];
  const product = catalog[capture.selectedIndex];
  evidenceReview.show(layer.value === "evidence", tile ? apiPath(product, tile) : null, tile);
  if (layer.value === "evidence") marker.hidden = true;
  element("feature-controls").hidden = !showing;
  element("feature-details").hidden = !showing || sweeps;
  sweepReview.show(showing && sweeps);
  element("feature-intensity-control").hidden = mode !== "combined" && mode !== "intensity";
  element("feature-height-control").hidden = sweeps || mode === "intensity";
  element("feature-width-control").hidden = mode !== "relief";
  if (showing) {
    const relief = mode === "relief";
    const available = tile?.first_returns && (!relief || product.has_terrain);
    const query = relief ? `?width_cm=${featureWidth.value}` : "";
    const asset = sweeps ? "sweep-shapes" : "features" + query;
    loadFeatures(available ? apiPath(product, tile) + asset : null, tile?.size_px, mode);
  }
  saveSelection();
  renderOverlay();
}

async function loadFeatures(path, size, mode) {
  if (path && featureLoad?.path === path && !featureLoad.error) return;
  featureLoad?.controller.abort();
  featureLoad = null;
  if (!path) return;

  const controller = new AbortController();
  const load = {path, controller};
  featureLoad = load;
  try {
    if (mode === "sweeps") {
      // Let quickly skipped tiles settle before starting a model search.
      await new Promise(resolve => setTimeout(resolve, 140));
      if (controller.signal.aborted) return;
    }
    const response = await get(path, controller.signal);
    if (mode === "sweeps") {
      load.review = await response.json();
    } else {
      const relief = mode === "relief";
      const buffer = await response.arrayBuffer();
      const count = size ** 2;
      if (buffer.byteLength !== count * (relief ? 4 : 8)) throw Error("Unexpected response raster size");
      if (!relief) load.intensity = new Float32Array(buffer, 0, count);
      load.height = new Float32Array(buffer, relief ? 0 : count * 4, count);
    }
  } catch (error) {
    if (controller.signal.aborted) return;
    load.error = error.message;
  }
  if (featureLoad === load && layer.value === "features") renderOverlay();
}

function imagePixels() {
  if (!photoPixels) {
    const canvas = document.createElement("canvas");
    canvas.width = overlay.width;
    canvas.height = overlay.height;
    const ctx = canvas.getContext("2d");
    ctx.drawImage(rgb, 0, 0);
    photoPixels = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
  }
  return photoPixels;
}

function minimumResponse(input) {
  const value = input.valueAsNumber;
  return Number.isFinite(value) ? Math.max(Number(input.min), Math.min(Number(input.max), value)) :
    Number(input.defaultValue);
}

function renderFeatures() {
  const mode = featureMode.value;
  const {blue, amber, pink} = featureColors;
  const swatches = mode === "combined" ? [[amber, "Intensity line"], [blue, "Time-of-flight line"], [pink, "Both cues"]] :
    mode === "intensity" ? [[blue, "Darker line"], [amber, "Brighter line"]] : [[blue, "Dip"], [amber, "Rise"]];
  const key = document.createElement("div");
  key.className = "swatches";
  for (const [color, name] of swatches) {
    const item = document.createElement("span");
    item.style.setProperty("--swatch", `rgb(${color.join(",")})`);
    item.textContent = name;
    key.append(item);
  }
  const summary = document.createElement("p");
  summary.setAttribute("role", "status");
  legend.append(key, summary);
  const tile = visible[selected];
  if (!tile) return;
  if (!tile.first_returns) {
    summary.textContent = "No LiDAR returns in this patch.";
    return;
  }
  if (mode === "relief" && !catalog[capture.selectedIndex].has_terrain) {
    summary.textContent = "This capture has no replay elevation grid. Choose a line filter to use the patch returns.";
    return;
  }
  if (featureLoad?.error) {
    summary.textContent = `Could not calculate features (${featureLoad.error}).`;
    return;
  }
  if (!featureLoad?.height || rgb.hidden) {
    summary.textContent = "Calculating LiDAR features…";
    return;
  }
  if (!rgb.naturalWidth) {
    summary.textContent = "The RGB patch is unavailable.";
    return;
  }

  const pixels = imagePixels();
  const image = context.createImageData(overlay.width, overlay.height);
  const minIntensity = minimumResponse(intensityThreshold);
  const minHeight = minimumResponse(heightThreshold);
  const intensity = mode === "combined" || mode === "intensity" ? featureLoad.intensity : null;
  const height = mode === "intensity" ? null : featureLoad.height;
  let visibleCount = 0;
  let evaluated = 0;
  let highlighted = 0;
  for (let i = 0; i < featureLoad.height.length; i++) {
    const pixel = i * 4;
    if (!pixels[pixel + 3]) continue;
    visibleCount++;
    const signal = intensity?.[i];
    const z = height?.[i];
    if (!Number.isFinite(signal) && !Number.isFinite(z)) continue;
    evaluated++;
    const intensityHit = Math.abs(signal) >= minIntensity;
    const heightHit = Math.abs(z) >= minHeight;
    if (!intensityHit && !heightHit) continue;
    highlighted++;

    let tint;
    if (mode === "combined") tint = intensityHit && heightHit ? pink : intensityHit ? amber : blue;
    else tint = (mode === "intensity" ? signal : z) < 0 ? blue : amber;
    const strength = Math.max(intensityHit ? Math.abs(signal) / minIntensity : 0,
      heightHit ? Math.abs(z) / minHeight : 0);
    image.data.set(tint, pixel);
    image.data[pixel + 3] = 166 + 89 * Math.min(1, (strength - 1) / 2);
  }
  context.putImageData(image, 0, 0);
  summary.textContent = evaluated ?
    `${percentage(highlighted / visibleCount)} highlighted · ${percentage(evaluated / visibleCount)} of visible RGB evaluated` :
    "Insufficient measured LiDAR coverage over the visible image.";
}

function updateFeatureReadout() {
  const readout = element("feature-readout");
  const details = element("feature-values");
  rows(details, []);
  readout.textContent = "";
  if (!photoPixels || !featureLoad?.height) return;
  if (featurePixel < 0) {
    readout.textContent = "Click the patch to read the feature response at a pixel.";
    return;
  }
  if (!photoPixels[featurePixel * 4 + 3]) {
    readout.textContent = "No visible RGB at this pixel.";
    return;
  }
  const signed = (value, unit) => Number.isFinite(value) ?
    `${value < 0 ? "−" : value > 0 ? "+" : ""}${Math.abs(value).toFixed(1)}${unit}` : "Unknown";
  const mode = featureMode.value;
  const values = [];
  if (mode === "combined" || mode === "intensity") {
    values.push(["Intensity contrast", signed(featureLoad.intensity[featurePixel], "%")]);
  }
  if (mode !== "intensity") {
    values.push(["Height response", signed(featureLoad.height[featurePixel], " mm")]);
  }
  rows(details, values);
}

function renderOverlay() {
  context.clearRect(0, 0, overlay.width, overlay.height);
  legend.replaceChildren();
  opacity.disabled = layer.value === "rgb";
  if (layer.value === "evidence") {
    evidenceReview.render();
    return;
  }
  if (layer.value === "features") {
    if (featureMode.value === "sweeps") {
      sweepReview.render(featureLoad?.review, visible[selected], featureLoad?.error);
    } else {
      renderFeatures();
      updateFeatureReadout();
    }
    return;
  }
  if (!data || layer.value === "rgb") return;
  const supportLayer = layer.value === "support";
  if (!supportLayer && !data.points.length) return;
  const z = layer.value === "elevation";
  const [low, high] = data.limits.subarray(z ? 0 : 2, z ? 2 : 4);
  const colors = Array.from({length: 256}, (_, i) => color(i, 0, 255));
  const image = context.createImageData(overlay.width, overlay.height);
  for (let i = 0; i < data.cells.length; i++) {
    if (supportLayer) {
      image.data.set(supportColors[data.support[i]] ?? supportColors[0], i * 4);
    } else if (data.cells[i] >= 0) {
      const value = data.points[data.cells[i] + (z ? 4 : 5)];
      if (!Number.isFinite(value)) continue;
      const shade = high > low ? Math.round(255 * Math.min(1, Math.max(0, (value - low) / (high - low)))) : 128;
      image.data.set(colors[shade], i * 4);
    }
  }
  context.putImageData(image, 0, 0);
  showLegend(low, high);
}

function selectReturn(event) {
  const frame = rgb.getBoundingClientRect();
  const size = overlay.width;
  const x = (event.clientX - frame.left) * size / frame.width - .5;
  const y = (event.clientY - frame.top) * size / frame.height - .5;
  if (layer.value === "evidence") evidenceReview.selectAt(x, y);
  if (layer.value === "features") {
    if (featureMode.value === "sweeps") {
      sweepReview.selectAt(x + .5, y + .5);
    } else {
      const col = Math.max(0, Math.min(size - 1, Math.round(x)));
      const row = Math.max(0, Math.min(size - 1, Math.round(y)));
      featurePixel = row * size + col;
      updateFeatureReadout();
    }
  }
  if (!data?.points.length) return;
  const radius = Math.max(3, 8 * size / frame.width);
  let best = -1;
  let distance = radius ** 2;
  for (let row = Math.max(0, Math.floor(y - radius)); row < Math.min(size, Math.ceil(y + radius + 1)); row++) {
    for (let col = Math.max(0, Math.floor(x - radius)); col < Math.min(size, Math.ceil(x + radius + 1)); col++) {
      const i = data.cells[row * size + col];
      if (i < 0) continue;
      const squared = (data.points[i] - x) ** 2 + (data.points[i + 1] - y) ** 2;
      if (squared < distance) {
        best = i;
        distance = squared;
      }
    }
  }
  marker.hidden = best < 0 || layer.value === "evidence";
  if (best < 0) {
    pointStatus.textContent = "No return near that pixel.";
    rows(element("point"), []);
    return;
  }
  const [u, v, px, py, pz, intensity] = data.points.subarray(best, best + 6);
  marker.style.left = `${(u + .5) * 100 / size}%`;
  marker.style.top = `${(v + .5) * 100 / size}%`;
  pointStatus.textContent = "";
  rows(element("point"), [
    ["Patch pixel (col, row)", `${u.toFixed(1)}, ${v.toFixed(1)}`],
    ["Local X", `${px.toFixed(3)} m`], ["Local Y", `${py.toFixed(3)} m`],
    ["Local Z", `${pz.toFixed(3)} m`], ["Intensity", Number.isFinite(intensity) ? intensity.toFixed(1) : "—"],
    ["Sweep index", String(data.integers[best + 6])],
  ]);
}

async function start() {
  const initial = element("initial");
  if (location.protocol === "file:") {
    initial.textContent = "Start the local patch viewer and open the local address printed in the terminal.";
    return;
  }
  try {
    const [patches, definitions] = await Promise.all([
      get("/api/patches").then(response => response.json()),
      get("/api/evidence-thresholds").then(response => response.json()).catch(() => ({})),
    ]);
    catalog = patches;
    document.getElementById("findings-link").hidden = !catalog.some(product => product.has_findings);
    evidenceReview.definitions = definitions;
    evidenceReview.restore(url.searchParams);
    for (const product of catalog) {
      const label = `${captureLabel(product.run)} · ${product.tiles.length} patches`;
      capture.add(new Option(label, product.run));
    }
    const requested = catalog.findIndex(product => product.run === url.searchParams.get("run"));
    const fine = catalog.findIndex(product => product.tiles[0]?.pixel_size_m <= .003);
    capture.selectedIndex = [requested, fine, 0].find(index => index >= 0);
    if (url.searchParams.get("layer") === "features") layer.value = "features";
    if (url.searchParams.get("layer") === "evidence") {
      layer.value = "evidence";
    }
    const requestedMode = url.searchParams.get("feature");
    if (Array.from(featureMode.options).some(option => option.value === requestedMode)) {
      featureMode.value = requestedMode;
    }
    document.querySelector("main").hidden = false;
    initial.hidden = true;
    buildGallery(url.searchParams.get("patch"));
  } catch (error) {
    initial.hidden = false;
    initial.textContent = `Could not load replay patches (${error.message}).`;
  }
}

capture.addEventListener("change", () => buildGallery());
filter.addEventListener("change", () => buildGallery(visible[selected]?.id));
prev.addEventListener("click", () => selectPatch(selected - 1));
next.addEventListener("click", () => selectPatch(selected + 1));
document.addEventListener("keydown", event => {
  if (event.altKey || event.ctrlKey || event.metaKey || event.target.closest("input, select")) return;
  if (event.key === "ArrowLeft" && !prev.disabled) prev.click();
  if (event.key === "ArrowRight" && !next.disabled) next.click();
});
layer.addEventListener("change", updateLayer);
featureMode.addEventListener("change", updateLayer);
featureWidth.addEventListener("change", updateLayer);
for (const threshold of [intensityThreshold, heightThreshold]) {
  threshold.addEventListener("input", renderOverlay);
}
opacity.addEventListener("input", () => { overlay.style.opacity = opacity.value / 100; });
overlay.style.opacity = opacity.value / 100;
rgb.addEventListener("click", selectReturn);
start();
