"use strict";

const evidenceStyles = {
  lines: {positive: ["Dark line", [255, 200, 100]], name: "Two-flank contrast", unit: "gray", limit: 5},
  mser: {positive: ["Bright region", [255, 178, 105]], negative: ["Dark region", [161, 159, 255]],
    name: "Stable-region contrast", unit: "gray", limit: 22},
  texture: {positive: ["Rougher", [251, 167, 102]], negative: ["Smoother", [111, 219, 191]],
    name: "Disk minus ring texture", unit: "gray", limit: 10},
  relief: {positive: ["Rise", [255, 173, 94]], negative: ["Dip", [91, 199, 255]],
    name: "Signed height contrast", unit: "mm", limit: 15},
  steps: {positive: ["Jump", [243, 157, 222]], name: "One-sided jump", unit: "mm", limit: 15},
};
const evidenceCoverage = [
  ["No samples (clear)", [63, 77, 82]],
  ["Limited support", [239, 179, 93]],
  ["Supported comparison", [99, 219, 187]],
];

function decodeEvidence(buffer, size) {
  const headerSize = new DataView(buffer).getUint32(0, true);
  if (headerSize % 4 || headerSize + 4 > buffer.byteLength) throw Error("Invalid evidence header");
  const header = JSON.parse(new TextDecoder().decode(new Uint8Array(buffer, 4, headerSize)));
  const count = size * size;
  let offset = 4 + headerSize;
  for (const map of Object.values(header.maps)) {
    map.values = {};
    for (const name of map.bands) {
      map.values[name] = new Float32Array(buffer, offset, count);
      offset += count * 4;
    }
  }
  if (offset !== buffer.byteLength) throw Error("Unexpected evidence map size");
  return header;
}

class EvidenceReview {
  constructor(overlay, legend, onChange) {
    this.overlay = overlay;
    this.context = overlay.getContext("2d");
    this.legend = legend;
    this.cue = document.getElementById("evidence-cue");
    this.patch = document.getElementById("evidence-patch");
    this.lidar = document.getElementById("evidence-lidar");
    this.view = document.getElementById("evidence-view");
    this.choice = document.getElementById("evidence-choice");
    this.marker = document.getElementById("evidence-marker");
    this.thresholdPanel = document.getElementById("proposal-thresholds");
    this.thresholdFields = document.getElementById("threshold-fields");
    this.reset = document.getElementById("threshold-reset");
    this.onChange = onChange;
    this.definitions = {};
    this.settings = {};
    this.results = new Map();
    this.pixel = -1;
    for (const control of [this.cue, this.patch, this.lidar, this.view]) {
      control.addEventListener("change", onChange);
    }
    this.reset.addEventListener("click", () => {
      delete this.settings[this.method];
      this.buildThresholdControls();
      onChange();
    });
    this.choice.addEventListener("change", () => {
      const id = Number(this.choice.value);
      const values = this.choiceMap?.values;
      if (!values || !id) {
        this.pixel = -1;
      } else {
        const {labels, coverage, response} = values;
        const supported = [];
        const limited = [];
        for (let i = 0; i < labels.length; i++) {
          if (labels[i] === id) (coverage[i] === 2 ? supported : limited).push(i);
        }
        const pixels = supported.length ? supported : limited;
        pixels.sort((a, b) => Math.abs(response[a]) - Math.abs(response[b]));
        this.pixel = pixels[Math.floor(pixels.length / 2)] ?? -1;
      }
      this.render();
    });
  }

  get method() {
    return this.cue.value === "patches" ? this.patch.value : this.cue.value === "lidar" ? this.lidar.value : "lines";
  }

  query(method = this.method) {
    return new URLSearchParams({cue: method, ...this.settings[method]}).toString();
  }

  restore(params) {
    const method = params.get("cue");
    if (method === "mser" || method === "texture") {
      this.cue.value = "patches";
      this.patch.value = method;
    } else if (method === "relief" || method === "steps") {
      this.cue.value = "lidar";
      this.lidar.value = method;
    }
    const view = params.get("evidence_view");
    if (view === "responses" || view === "coverage") this.view.value = view;
    let saved;
    try {
      saved = JSON.parse(params.get("evidence_thresholds"));
    } catch {
      return;
    }
    for (const [cue, specs] of Object.entries(this.definitions)) {
      const fields = {};
      for (const spec of specs) {
        const value = saved?.[cue]?.[spec.key];
        if (!Number.isFinite(value) || value === spec.default || value < spec.min || value > spec.max) continue;
        const steps = (value - spec.min) / spec.step;
        if (Math.abs(steps - Math.round(steps)) < 1e-6) fields[spec.key] = value;
      }
      if (Object.keys(fields).length) this.settings[cue] = fields;
    }
  }

  saveThresholds(params) {
    if (Object.keys(this.settings).length) params.set("evidence_thresholds", JSON.stringify(this.settings));
    else params.delete("evidence_thresholds");
  }

  buildThresholdControls() {
    const method = this.method;
    const specs = this.definitions[method] ?? [];
    this.thresholdMethod = method;
    this.thresholdFields.replaceChildren();
    this.reset.disabled = !this.settings[method];
    for (const spec of specs) {
      const label = document.createElement("label");
      label.textContent = spec.label;
      label.title = spec.help;
      const input = document.createElement("input");
      input.type = "number";
      input.id = "threshold-" + spec.key;
      input.min = spec.min;
      input.max = spec.max;
      input.step = spec.step;
      const current = () => this.settings[method]?.[spec.key] ?? spec.default;
      input.value = current();
      input.addEventListener("input", () => {
        const value = input.valueAsNumber;
        if (!input.validity.valid || !Number.isFinite(value) || value === current()) return;
        const settings = {...this.settings[method]};
        if (value === spec.default) delete settings[spec.key];
        else settings[spec.key] = value;
        if (Object.keys(settings).length) this.settings[method] = settings;
        else delete this.settings[method];
        this.reset.disabled = !this.settings[method];
        this.onChange();
      });
      input.addEventListener("blur", () => { input.value = current(); });
      label.append(input);
      this.thresholdFields.append(label);
    }
  }

  show(active, base, tile) {
    this.active = active;
    document.getElementById("evidence-controls").hidden = !active;
    document.getElementById("evidence-details").hidden = !active;
    document.getElementById("evidence-patch-control").hidden = this.cue.value !== "patches";
    document.getElementById("evidence-lidar-control").hidden = this.cue.value !== "lidar";
    const cue = this.method;
    this.thresholdPanel.hidden = !active || this.view.value !== "proposals" || !this.definitions[cue];
    if (!this.thresholdPanel.hidden && this.thresholdMethod !== cue) this.buildThresholdControls();
    if (base !== this.base) {
      this.base = base;
      this.results.clear();
      this.pixel = -1;
    }
    this.size = tile?.size_px;
    if (this.pending && (!active || this.pending.base !== base || this.pending.cue !== cue)) {
      this.pending.controller.abort();
      this.pending = null;
    }
    if (!active) this.marker.hidden = true;
    else this.ensureMap();
  }

  ensureMap() {
    const cue = this.method;
    if (this.active && this.base && !this.pending && this.results.get(cue)?.query !== this.query(cue)) {
      this.load(this.base, this.size, cue);
    }
  }

  async load(base, size, cue) {
    const controller = new AbortController();
    this.pending = {cue, base, controller};
    await new Promise(resolve => setTimeout(resolve, 180));
    if (controller.signal.aborted) return;
    const query = this.query(cue);
    if (this.results.get(cue)?.query !== query) {
      let result;
      try {
        const response = await get(base + "evidence?" + query, controller.signal);
        result = decodeEvidence(await response.arrayBuffer(), size);
      } catch (error) {
        result = {error: error.message};
      }
      if (controller.signal.aborted) return;
      this.results.set(cue, {...result, query});
    }
    this.pending = null;
    this.ensureMap();
    this.render();
  }

  render() {
    if (!this.active) return;
    this.context.clearRect(0, 0, this.overlay.width, this.overlay.height);
    this.legend.replaceChildren();
    const result = this.results.get(this.method);
    const map = result?.maps?.[this.method];
    const style = evidenceStyles[this.method];
    const view = this.view.value;
    const key = document.createElement("div");
    key.className = "swatches";
    const swatches = view === "coverage" ? evidenceCoverage : [style.positive, style.negative].filter(Boolean);
    for (const [label, color] of swatches) {
      const item = document.createElement("span");
      item.style.setProperty("--swatch", `rgb(${color.join(",")})`);
      item.textContent = label;
      key.append(item);
    }
    const summary = document.createElement("p");
    summary.setAttribute("role", "status");
    this.legend.append(key, summary);
    if (!result) summary.textContent = "Calculating evidence…";
    else if (result.error) summary.textContent = `Evidence unavailable (${result.error}).`;
    else if (map) {
      const {evaluated, full, limited, highlighted} = this.paint(map, style, view);
      const count = map.proposals.length;
      const area = view === "proposals" ? ` · ${percentage(highlighted)} highlighted` : "";
      summary.textContent = result.query !== this.query() ? "Updating proposals…" :
        `${count} ${count === 1 ? "proposal" : "proposals"}${area} · ${percentage(evaluated)} of patch evaluated`;
      if (view === "coverage") summary.textContent += ` · ${percentage(full)} supported · ${percentage(limited)} limited`;
      if (view === "responses") summary.textContent += ` · color saturates at ${style.limit} ${this.method === "lines" ? "× local noise" : style.unit}`;
      for (const note of result.notes) {
        const line = document.createElement("p");
        line.textContent = note;
        this.legend.append(line);
      }
    }
    this.readPixel(map, style);
  }

  paint(map, style, view) {
    const {labels, coverage, response, score} = map.values;
    const selected = labels[this.pixel] || 0;
    const size = this.overlay.width;
    const image = this.context.createImageData(size, size);
    let evaluated = 0;
    let full = 0;
    let limited = 0;
    let highlighted = 0;
    for (let i = 0; i < labels.length; i++) {
      const value = response[i];
      const support = coverage[i];
      if (labels[i]) highlighted++;
      if (Number.isFinite(value)) evaluated++;
      if (support === 2) full++;
      if (support === 1) limited++;
      if (view === "coverage") {
        if (support) {
          image.data.set(evidenceCoverage[support][1], i * 4);
          image.data[i * 4 + 3] = support === 2 ? 150 : 180;
        }
        continue;
      }
      if (!Number.isFinite(value) || (view === "proposals" && !labels[i])) continue;
      const amount = view === "proposals" ? map.proposals[labels[i] - 1].amount ?? value : value;
      const tint = amount < 0 && style.negative ? style.negative : style.positive;
      image.data.set(tint[1], i * 4);
      const boundary = labels[i] && (
        labels[i - size] !== labels[i] || labels[i + size] !== labels[i] ||
        i % size === 0 || i % size === size - 1 ||
        labels[i - 1] !== labels[i] || labels[i + 1] !== labels[i]);
      const chosen = labels[i] && labels[i] === selected;
      let alpha = 238 * Math.min(1, Math.abs(score?.[i] ?? value) / style.limit);
      if (view === "proposals") alpha = boundary ? 235 : chosen ? 158 : 102;
      if (boundary && chosen) {
        image.data.set([249, 250, 245], i * 4);
        alpha = 255;
      }
      image.data[i * 4 + 3] = alpha;
    }
    this.context.putImageData(image, 0, 0);
    return {evaluated: evaluated / labels.length, full: full / labels.length, limited: limited / labels.length,
      highlighted: highlighted / labels.length};
  }

  selectAt(x, y) {
    const size = this.overlay.width;
    const col = Math.max(0, Math.min(size - 1, Math.round(x)));
    const row = Math.max(0, Math.min(size - 1, Math.round(y)));
    this.pixel = row * size + col;
    this.render();
  }

  readPixel(map, style) {
    const note = document.getElementById("evidence-note");
    const pixel = document.getElementById("evidence-pixel");
    const stats = document.getElementById("evidence-stats");
    const proposal = document.getElementById("evidence-proposal");
    const size = this.overlay.width;
    const i = this.pixel;
    this.marker.hidden = i < 0 || !map;
    if (map && i >= 0) {
      this.marker.style.left = `${(i % size + .5) / size * 100}%`;
      this.marker.style.top = `${(Math.floor(i / size) + .5) / size * 100}%`;
    }
    const values = map?.values;
    const id = values?.labels[i] || 0;
    if (map !== this.choiceMap) {
      this.choiceMap = map;
      this.choice.replaceChildren(new Option("Select a proposal", 0), ...(map?.proposals ?? []).map(
        (record, j) => new Option(`${j + 1}. ${record.name}`, j + 1)));
    }
    proposal.hidden = !map?.proposals.length;
    this.choice.value = String(id);
    rows(stats, map?.proposals[id - 1]?.details ?? []);
    let readout = [];
    if (!map) note.textContent = "";
    else if (i < 0) note.textContent = "Click the patch or choose a proposal.";
    else {
      const response = values.response[i];
      const support = values.coverage[i];
      note.textContent = support === 2 ? "Supported comparison" : support === 1 ? "Limited support" : "No samples";
      const add = (name, value, unit = "", digits = 1, signed = false) => {
        if (Number.isFinite(value)) readout.push([name, `${value > 0 && signed ? "+" : ""}${value.toFixed(digits)}${unit}`]);
      };
      readout = [["Pixel (col, row)", `${i % size}, ${Math.floor(i / size)}`]];
      add(style.name, response, " " + style.unit, 1, this.method !== "lines");
      add("Contrast / local noise", values.score?.[i], "×", 2);
      add("Height / local scatter", values.ratio?.[i], "×", 2);
      add(this.method === "texture" ? "Disk diameter" : "Search width", values.width?.[i], " mm", 0);
      add(this.method === "steps" ? "Jump direction (local XY)" : "Image tangent (clockwise)", values.angle?.[i], "°");
      add("Scharr boundary strength", values.gradient?.[i], " gray/px");
      add("Within sweeps", values.along?.[i], " mm", 1, true);
      add("Across sweeps", values.across?.[i], " mm", 1, true);
      add("RSSI line contrast", values.intensity?.[i], "%", 1, true);
      if (support && !Number.isFinite(response)) note.textContent = "Samples present. Comparison unresolved here.";
    }
    rows(pixel, readout);
  }
}
