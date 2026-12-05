const byId = id => document.getElementById(id);
const colors = {confirmed: "#64dbb1", unconfirmed: "#ffc16b", context: "#88c7fc", rejected: "#ee8f9a", grouped: "#b8a5f6"};
const typeNames = {
  raised_area: "Raised area", utility_fixture: "Utility fixture", vertical_step: "Vertical step",
  steep_slope: "Steep surface", grade_break: "Grade break", designed_joint: "Designed joint",
  crack_network: "Crack network", curb_or_edge: "Curb or edge",
};
const reasonNames = {
  BELOW_FLOOR: "Below reporting floor",
  EXPLAINED_BY_PLANE: "Intact plane explains the returns",
  EXPLAINED_BY_PLANE_OR_HINGE: "Continuous surface explains the returns",
  FOREGROUND: "Transient foreground object",
  POSSIBLE_FOREGROUND: "Possible foreground object",
  CONTEXT_FIXTURE: "Follows a utility fixture",
  PAINT_EDGE: "Follows a painted marking",
  DEBRIS: "Follows debris or a leaf",
  MOSAIC_SEAM: "Follows a mosaic seam",
  MULTIVIEW_PERSISTENT: "Seen in two or more raw frames",
  NOT_MULTIVIEW_CONSISTENT: "Not repeated in the raw frames",
  MULTIVIEW_UNAVAILABLE: "Too few verified raw frames",
  CRACK_WIDTH_UNCALIBRATED: "Width not yet calibrated",
  OUTSIDE_SURVEY_AREA: "Outside the imaged survey area",
  NON_PLANAR_SIDE: "Step side is not a planar surface",
  POSE_LOW_CONFIDENCE: "Low pose confidence",
  GEOMETRY_VERIFIED: "Geometry verified",
  LOW_SUPPORT: "Limited LiDAR support",
  NO_IMAGE_COVERAGE: "No image coverage",
  NO_LIDAR_COVERAGE: "No LiDAR coverage",
  POSE_AMBIGUOUS_STEP: "Step may be a pose change",
  POTHOLE_LIDAR_COVERAGE_LIMITED: "Held-out LiDAR reproduced the dip with limited footprint coverage",
  POTHOLE_TYPE_UNVERIFIED: "LiDAR depression needs review as a possible pothole",
  REFLECTANCE_BOUNDARY: "Matches a painted reflectance boundary",
  REGISTRATION_UNVERIFIED: "Registration unverified",
  UTILITY_FIXTURE: "Repeated slot pattern",
};
const fieldNames = {
  depth_p95_mm: "Depth, 95th percentile",
  height_p95_mm: "Height, 95th percentile",
  depth_plateau_mm: "Plateau depth",
  height_plateau_mm: "Plateau height",
  equivalent_diameter_m: "Equivalent diameter",
  max_step_height_mm: "Maximum step height",
  step_height_mm: "Median step height",
};
const title = key => key.replaceAll("_", " ").toLowerCase().replace(/^./, value => value.toUpperCase());
const kindName = key => typeNames[key] || title(key);
const reasonName = key => reasonNames[key] || title(key);
const contextTypes = ["utility_fixture", "joint", "curb_or_edge", "designed_joint", "curb", "pavement_edge"];
const reviewTypes = ["depression", "raised_area", "vertical_step", "steep_slope", "crack", "pothole", ...contextTypes];
const countFormat = new Intl.NumberFormat();
const show = new Set(["confirmed", "unconfirmed", "context"]);
const canvas = byId("map");
const map = canvas.getContext("2d");
const planImage = new Image();
const nativeTiles = new Map();
let coverageImage, snrImage, snrVisible = false;
let data, selected, visible = [], listLimit = 120;
let width = 0, height = 0, scale = 1, offsetX = 0, offsetY = 0;
let drag;
let labeling = false, labelPoints = [];

function node(tag, text, cls) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (cls) element.className = cls;
  return element;
}

function statusColor(element, status) {
  element.style.setProperty("--status", colors[status]);
  return element;
}

async function json(url, options) {
  const response = await fetch(url, options);
  if (!response.ok) throw new Error(`Request failed (${response.status})`);
  return response.json();
}

function recordKey(row) {
  return row.finding_id || row.hypothesis_id;
}

function reviewed(row) {
  const decision = data.review[recordKey(row)];
  if (!decision) return row;
  const type = decision.type || row.type;
  let status = row.status;
  if (decision.action === "confirm") status = "confirmed";
  if (decision.action === "reject") status = "rejected";
  if (decision.action === "retype") status = contextTypes.includes(type) ? "context" : "unconfirmed";
  return {...row, type, status, decision};
}

function filterStatus(row) {
  return row.member_of && !row.decision && row.status !== "rejected" ? "grouped" : row.status;
}

function worldToPlan([x, y]) {
  const plan = data.site_plan;
  const [left, top] = plan.local_upper_left_corner_xy_m;
  return [(x - left) / plan.pixel_size_m, (top - y) / plan.pixel_size_m];
}

function planToWorld(x, y) {
  const plan = data.site_plan;
  const [left, top] = plan.local_upper_left_corner_xy_m;
  return [left + (x - offsetX) * plan.pixel_size_m / scale,
    top - (y - offsetY) * plan.pixel_size_m / scale];
}

function drawNativeTiles() {
  if (scale < 1.1) return;
  for (const tile of data.native_tiles || []) {
    const [x0, y0, x1, y1] = tile.bounds_local_m;
    const [left, top] = worldToPlan([x0, y1]), [right, bottom] = worldToPlan([x1, y0]);
    if (offsetX + left * scale > width || offsetX + right * scale < 0
        || offsetY + top * scale > height || offsetY + bottom * scale < 0) continue;
    let image = nativeTiles.get(tile.file);
    if (!image) {
      image = new Image();
      image.onload = draw;
      image.src = "/mosaic/" + encodeURIComponent(tile.file);
      nativeTiles.set(tile.file, image);
      if (nativeTiles.size > 28) nativeTiles.delete(nativeTiles.keys().next().value);
    }
    if (image.naturalWidth) map.drawImage(image, left, top, right - left, bottom - top);
  }
}

function windowCorners(points) {
  const [[a, b], [x, y]] = points;
  return [[a, b], [x, b], [x, y], [a, y]];
}

function drawLabels() {
  for (const item of data.labels || []) {
    const shape = item.geometry_local_m;
    const closed = shape.type === "Polygon";
    const points = (closed ? shape.coordinates[0] : shape.coordinates).map(worldToPlan);
    const color = item.kind === "window" ? item.split === "held_out" ? "#ba9dff" : "#8adad2" : "#f5ead6";
    drawPath(points, closed, color, true, item.kind === "window");
  }
  if (!labelPoints.length) return;
  const kind = byId("label-kind").value;
  const corners = kind === "window" && labelPoints.length === 2 ? windowCorners(labelPoints) : labelPoints;
  const path = corners.map(worldToPlan);
  drawPath(path, kind !== "crack" && path.length >= 3, "#ffe796", true);
  map.fillStyle = "#ffe796";
  for (const [x, y] of path) {
    map.beginPath();
    map.arc(x, y, 2.75 / scale, 0, Math.PI * 2);
    map.fill();
  }
}

function draw() {
  if (!data || !width || !height) return;
  const dpr = window.devicePixelRatio || 1;
  map.setTransform(dpr, 0, 0, dpr, 0, 0);
  map.clearRect(0, 0, width, height);
  map.save();
  map.translate(offsetX, offsetY);
  map.scale(scale, scale);
  const plan = data.site_plan;
  if (planImage.naturalWidth) map.drawImage(planImage, 0, 0, plan.width_px, plan.height_px);
  drawNativeTiles();
  if (snrVisible && snrImage?.naturalWidth && data.crack_snr) {
    map.imageSmoothingEnabled = false;
    map.drawImage(snrImage, 0, 0, data.crack_snr.width_px, data.crack_snr.height_px);
    map.imageSmoothingEnabled = true;
  }
  if (coverageImage?.naturalWidth) {
    const coverage = data.coverage.types[byId("coverage").value]?.grid || data.coverage.grid;
    const [left, top] = plan.local_upper_left_corner_xy_m;
    const [x, y] = coverage.local_upper_left_corner_xy_m;
    const ratio = coverage.pixel_size_m / plan.pixel_size_m;
    map.imageSmoothingEnabled = false;
    map.drawImage(coverageImage, (x - left) / plan.pixel_size_m, (top - y) / plan.pixel_size_m,
                  coverage.width_px * ratio, coverage.height_px * ratio);
    map.imageSmoothingEnabled = true;
  }
  if (data.path_site_plan_px.length > 1) {
    drawPath(data.path_site_plan_px, false, "#c1d6d999", false, true);
  }
  if (labeling) {
    drawLabels();
  } else {
    for (const row of visible) {
      if (recordKey(row) !== selected) drawFinding(row, false);
    }
    const active = visible.find(row => recordKey(row) === selected);
    if (active) drawFinding(active, true);
  }
  map.restore();

  const metresPerPixel = plan.pixel_size_m / scale;
  const distance = 100 * metresPerPixel;
  const power = 10 ** Math.floor(Math.log10(distance));
  const length = (distance >= 5 * power ? 5 : distance >= 2 * power ? 2 : 1) * power;
  byId("scale-bar").style.width = `${length / metresPerPixel}px`;
  byId("scale-label").textContent = length < 1 ? `${Math.round(length * 100)} cm` : `${length} m`;
}

function drawPath(points, closed, color, active, dotted = false) {
  map.beginPath();
  for (const [index, [x, y]] of points.entries()) {
    if (index === 0) map.moveTo(x, y);
    else map.lineTo(x, y);
  }
  if (closed) map.closePath();
  map.lineJoin = "round";
  map.lineCap = "round";
  if (closed) {
    map.fillStyle = color + (active ? "45" : "25");
    map.fill();
  }
  map.setLineDash(dotted ? [5 / scale, 6 / scale] : []);
  map.strokeStyle = color;
  map.lineWidth = (active ? 2.6 : 1.25) / scale;
  map.stroke();
  map.setLineDash([]);
}

function drawFinding(row, active) {
  const [x, y] = row.centroid_site_plan_px;
  const px = offsetX + x * scale;
  const py = offsetY + y * scale;
  if (!active && (px < -70 || py < -70 || px > width + 70 || py > height + 70)) return;
  const geometry = row.geometry_site_plan_px;
  const closed = geometry.type === "Polygon";
  const color = colors[row.status];
  if (geometry.type === "MultiPolygon") {
    for (const rings of geometry.coordinates) drawPath(rings[0], true, color, active);
  } else {
    drawPath(closed ? geometry.coordinates[0] : geometry.coordinates, closed, color, active);
  }
  map.beginPath();
  map.arc(x, y, (active ? 5.5 : row.status === "rejected" ? 2 : 3) / scale, 0, Math.PI * 2);
  map.fillStyle = color;
  map.fill();
  map.strokeStyle = "#101719";
  map.lineWidth = 1.4 / scale;
  map.stroke();
  if (active) {
    map.font = `${12 / scale}px sans-serif`;
    map.textBaseline = "middle";
    map.lineWidth = 4 / scale;
    map.strokeText(recordKey(row), x + 10 / scale, y);
    map.fillText(recordKey(row), x + 10 / scale, y);
  }
}

function fitMap() {
  const plan = data.site_plan;
  scale = Math.min((width - 32) / plan.width_px, (height - 32) / plan.height_px);
  if (scale <= 0) scale = .1;
  offsetX = (width - plan.width_px * scale) / 2;
  offsetY = (height - plan.height_px * scale) / 2;
  draw();
}

function resize() {
  const {width: nextWidth, height: nextHeight} = canvas.getBoundingClientRect();
  if (!nextWidth || !nextHeight) return;
  const first = !width || !height;
  offsetX += (nextWidth - width) / 2;
  offsetY += (nextHeight - height) / 2;
  width = nextWidth;
  height = nextHeight;
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * dpr);
  canvas.height = Math.round(height * dpr);
  if (first) fitMap();
  else draw();
}

function zoom(factor, x = width / 2, y = height / 2) {
  const next = Math.max(.04, Math.min(35, scale * factor));
  offsetX = x - (x - offsetX) * next / scale;
  offsetY = y - (y - offsetY) * next / scale;
  scale = next;
  draw();
}

function focus(row) {
  const [x, y] = row.centroid_site_plan_px;
  const geom = row.geometry_site_plan_px;
  const points = geom.type === "Polygon" ? geom.coordinates[0] : geom.coordinates;
  const extent = Math.max(1.7 / data.site_plan.pixel_size_m, ...points.map(p => 2.7 * Math.hypot(p[0] - x, p[1] - y)));
  scale = Math.min(18, .78 * Math.min(width, height) / extent);
  offsetX = width / 2 - x * scale;
  offsetY = height / 2 - y * scale;
  draw();
}

function filter() {
  const type = byId("type").value;
  const term = byId("search").value.trim().toLowerCase();
  visible = data.findings.map(reviewed).filter(row => {
    if (!show.has(filterStatus(row)) || (type && row.type !== type)) return false;
    return !term || [recordKey(row), row.member_of || "", kindName(row.type), ...row.reasons, ...row.reasons.map(reasonName)]
      .some(value => value.toLowerCase().includes(term));
  });
  renderList();
  draw();
}

function renderStatusFilters() {
  const counts = Object.fromEntries(Object.keys(colors).map(status => [status, 0]));
  data.findings.forEach(row => counts[filterStatus(reviewed(row))]++);
  const buttons = Object.entries(counts).filter(([status, count]) => status !== "grouped" || count > 0).map(([status, count]) => {
    const button = statusColor(node("button", undefined, "status-filter"), status);
    button.type = "button";
    button.setAttribute("aria-pressed", show.has(status));
    button.append(node("span", undefined, "dot"), node("span", title(status)), node("strong", countFormat.format(count)));
    button.addEventListener("click", () => {
      if (show.has(status)) show.delete(status);
      else show.add(status);
      button.setAttribute("aria-pressed", show.has(status));
      listLimit = 120;
      filter();
    });
    return button;
  });
  byId("status-filters").replaceChildren(...buttons);
}

function renderList() {
  byId("matches").textContent = `${countFormat.format(visible.length)} shown`;
  const rows = visible.slice(0, listLimit).map(row => {
    const button = statusColor(node("button", undefined, "row"), row.status);
    button.type = "button";
    button.setAttribute("aria-pressed", recordKey(row) === selected);
    button.setAttribute("aria-label", `${recordKey(row)} ${kindName(row.type)}, ${row.status}`);
    button.append(node("span", undefined, "dot"), node("span", kindName(row.type)), node("small", recordKey(row)));
    button.addEventListener("click", () => select(recordKey(row)));
    return button;
  });
  if (!rows.length) {
    rows.push(node("p", "No findings match these filters.", "empty muted"));
  }
  byId("list").replaceChildren(...rows);
  byId("more").hidden = visible.length <= listLimit;
}

const format = value => new Intl.NumberFormat(undefined, {maximumFractionDigits: 3}).format(value);

function fieldLabel(key) {
  return fieldNames[key] || title(key.replace(/_(mm|m2|m|l|deg|percent)$/, ""));
}

function metricList(record) {
  const entries = Object.entries(record.measurements);
  if (!entries.length) return null;
  const table = node("dl", undefined, "metrics");
  for (const [key, measurement] of entries) {
    const item = node("div");
    const detail = node("dd", measurement.value === null ? "Unknown" : `${format(measurement.value)} ${measurement.unit}`);
    if (measurement.uncertainty != null) detail.append(node("small", ` ±${format(measurement.uncertainty)}`));
    if (measurement.approximate) detail.append(node("small", " approx."));
    detail.title = measurement.method || measurement.reason || "";
    item.append(node("dt", fieldLabel(key)), detail);
    table.append(item);
  }
  return table;
}

function evidenceCard(record) {
  const images = node("div", undefined, "evidence");
  const titles = {closeup: "Orthomosaic close-up", views: "Raw-frame multi-view check",
                  section: "LiDAR cross-section", raw: "Source camera frame crop"};
  for (const [key, label] of Object.entries(titles)) {
    if (!record.files[key]) continue;
    const figure = node("figure");
    const photo = node("img");
    photo.alt = label;
    photo.loading = "lazy";
    photo.src = "/results/" + record.files[key];
    figure.append(node("figcaption", label), photo);
    images.append(figure);
  }
  return images.childElementCount ? images : null;
}

function widthChart(profile) {
  const resolved = profile.filter(entry => entry.width_mm != null);
  if (!resolved.length) return null;
  const length = Math.max(...profile.map(entry => entry.station_m), .01);
  const top = Math.max(...resolved.map(entry => entry.width_mm)) * 1.15;
  const svgNs = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(svgNs, "svg");
  svg.setAttribute("viewBox", "0 0 320 92");
  svg.setAttribute("class", "width-chart");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", "Fitted crack width along the trace");
  const x = station => 30 + 282 * station / length;
  const y = width => 80 - 68 * width / top;
  const axis = document.createElementNS(svgNs, "path");
  axis.setAttribute("d", "M30 12V80H312");
  axis.setAttribute("class", "axis");
  svg.append(axis);
  let path = "";
  let previous = null;
  for (const entry of profile) {
    if (entry.width_mm == null) { previous = null; continue; }
    path += `${previous === null ? "M" : "L"}${x(entry.station_m).toFixed(1)} ${y(entry.width_mm).toFixed(1)}`;
    previous = entry;
  }
  const line = document.createElementNS(svgNs, "path");
  line.setAttribute("d", path);
  line.setAttribute("class", "trace");
  svg.append(line);
  for (const [value, label] of [[top / 1.15, `${format(top / 1.15)} mm`], [0, "0"]]) {
    const text = document.createElementNS(svgNs, "text");
    text.setAttribute("x", 26);
    text.setAttribute("y", y(value) + 4);
    text.setAttribute("text-anchor", "end");
    text.textContent = label;
    svg.append(text);
  }
  const end = document.createElementNS(svgNs, "text");
  end.setAttribute("x", 312);
  end.setAttribute("y", 91);
  end.setAttribute("text-anchor", "end");
  end.textContent = `${format(length)} m`;
  svg.append(end);
  return svg;
}

function crackDetails(record) {
  if (!["crack", "crack_network"].includes(record.type)) return null;
  const section = node("section", undefined, "crack-details");
  section.append(node("h3", record.type === "crack" ? "Crack evidence" : "Network evidence"));
  const facts = node("dl", undefined, "metrics");
  const add = (label, value) => {
    if (value === undefined || value === null || value === "") return;
    const item = node("div");
    item.append(node("dt", label), node("dd", value));
    facts.append(item);
  };
  const support = record.support || {};
  if (support.persistence != null) add("Persistence", `${format(100 * support.persistence)}% of stations in ≥ 2 frames`);
  if (support.member_cracks != null) add("Member cracks", format(support.member_cracks));
  const camera = (record.observation_details || []).find(item => item.source === "camera_line");
  const detail = camera?.details || {};
  if (detail.median_snr != null) add("Median ridge SNR", format(detail.median_snr));
  if (detail.channel) add("Channel", `${title(detail.channel)} · ${detail.polarity}`);
  if (detail.angle_to_travel_deg != null) add("Angle to travel", `${format(detail.angle_to_travel_deg)}°`);
  if (detail.tortuosity != null) add("Tortuosity", format(detail.tortuosity));
  const masks = Object.entries(detail.context_fractions || {}).filter(([, value]) => value);
  if (masks.length) add("Context overlap", masks.map(([code, value]) => `${reasonName(code)} ${format(100 * value)}%`).join(" · "));
  if (support.network_review_priority != null) {
    add("Network box", `score ${format(support.network_review_priority)} · ${format(100 * (support.network_overlap_fraction || 0))}% inside`);
  }
  if (support.faulting_station_fraction != null) add("Planar faulting stations", `${format(100 * support.faulting_station_fraction)}%`);
  section.append(facts);
  const views = support.views || [];
  if (views.length) {
    const list = node("ul", undefined, "view-list");
    for (const view of views) {
      list.append(node("li", `Frame ${view.frame_index} · shift ${format(view.shift_mm)} mm · ${view.matched}/${view.samples} stations`));
    }
    section.append(list);
  }
  const chart = widthChart(support.width_profile || []);
  if (chart) {
    section.append(node("p", "Fitted width along the trace (approximate until calibrated)", "muted"), chart);
  } else if (record.type === "crack") {
    section.append(node("p", "No station had a width of at least two pixels in a verified raw frame.", "muted"));
  }
  return section;
}

function checkDetails(record) {
  const entries = Object.entries(record.checks);
  if (!entries.length && !record.observations.length) return null;
  const details = node("details");
  details.append(node("summary", "Checks and provenance"));
  const list = node("ul");
  for (const [key, check] of entries) {
    const entry = node("li", `${title(key)} · ${check.state} · ${reasonName(check.code)}`);
    entry.title = check.code;
    list.append(entry);
  }
  list.append(node("li", `${record.observations.length} source observations`));
  if (record.provenance.tiles.length) {
    const entry = node("li");
    if (data.has_patches) {
      const tile = record.provenance.tiles[0];
      const link = node("a", `Inspect patch ${tile}`);
      link.href = "/?" + new URLSearchParams({run: record.run, patch: tile});
      entry.append(link);
    } else {
      entry.textContent = record.provenance.tiles.join(", ");
    }
    list.append(entry);
  }
  if (record.provenance.detected_at) list.append(node("li", record.provenance.detected_at));
  details.append(list);
  return details;
}

function reviewControls(record, previous) {
  const controls = node("div", undefined, "review-controls");
  controls.append(node("h3", "Reviewer decision"));
  const note = node("textarea", previous?.note || "");
  note.placeholder = "Review note (optional)";
  note.maxLength = 1000;
  note.setAttribute("aria-label", "Review note");
  const options = node("select");
  options.setAttribute("aria-label", "New finding type");
  for (const type of reviewTypes) options.add(new Option(kindName(type), type));
  options.value = previous?.type || (reviewTypes.includes(record.type) ? record.type : reviewTypes[0]);
  const message = node("p", previous ? `Saved · ${title(previous.action)}` : undefined, "feedback");
  message.setAttribute("aria-live", "polite");
  const row = node("div", undefined, "button-row");
  const save = async action => {
    Array.from(row.querySelectorAll("button")).forEach(button => { button.disabled = true; });
    try {
      const result = await json("/api/findings/review", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({finding_id: recordKey(record), action, note: note.value, type: options.value}),
      });
      if (result.decision) data.review[recordKey(record)] = result.decision;
      else delete data.review[recordKey(record)];
      renderStatusFilters();
      filter();
      if (selected === recordKey(record)) renderDetail(record);
    } catch (error) {
      message.textContent = `Could not save review. ${error.message}.`;
    } finally {
      Array.from(row.querySelectorAll("button")).forEach(button => { button.disabled = false; });
    }
  };
  for (const [action, label] of [["confirm", "Confirm"], ["reject", "Reject"], ["reset", "Reset"]]) {
    if (action === "reset" && !previous) continue;
    const button = node("button", label);
    button.addEventListener("click", () => save(action));
    row.append(button);
  }
  const retype = node("button", "Retype");
  retype.addEventListener("click", () => save("retype"));
  row.append(options, retype);
  controls.append(note, row, message);
  return controls;
}

function renderDetail(record) {
  const row = reviewed(record);
  const detail = byId("detail");
  const header = node("div", undefined, "detail-header");
  const heading = node("div");
  heading.append(node("h2", kindName(row.type)), node("p", `${recordKey(record)} · X ${format(record.centroid_local_m[0])} m · Y ${format(record.centroid_local_m[1])} m`));
  header.append(heading, statusColor(node("span", title(row.status), "chip"), row.status));
  const reasons = node("div", undefined, "reasons");
  for (const code of record.reasons) {
    const reason = node("span", reasonName(code));
    reason.title = code;
    reasons.append(reason);
  }
  if (row.decision) reasons.prepend(node("span", `Automatic · ${title(record.status)}`));
  if (record.member_of) reasons.append(node("span", `Member of ${record.member_of}`));
  const zoomButton = node("button", "Focus on map");
  const position = {...data.findings.find(item => recordKey(item) === recordKey(record)), status: row.status};
  zoomButton.addEventListener("click", () => focus(position));
  const rating = record.rating.severity || record.rating.rules.length ?
    node("p", [record.rating.severity, ...record.rating.rules.map(entry => title(entry.rule))]
      .filter(Boolean).join(" · "), "muted") : null;
  detail.replaceChildren(...[header, reasons, zoomButton, metricList(record), rating, crackDetails(record),
                             evidenceCard(record), checkDetails(record), reviewControls(record, row.decision)].filter(Boolean));
}

async function select(fid) {
  selected = fid;
  byId("map-selection").textContent = fid;
  renderList();
  draw();
  byId("detail").replaceChildren(node("p", "Loading finding…", "muted"));
  try {
    const record = await json("/api/findings/" + encodeURIComponent(fid));
    if (selected === fid) renderDetail(record);
  } catch (error) {
    if (selected === fid) byId("detail").replaceChildren(node("p", error.message));
  }
}

function setCoverage() {
  const panel = byId("coverage-summary");
  const kind = byId("coverage").value;
  coverageImage = undefined;
  panel.hidden = !kind;
  if (kind) {
    const layer = data.coverage.types[kind];
    const image = new Image();
    coverageImage = image;
    image.onload = draw;
    image.src = "/results/" + layer.file;
    const key = node("div", undefined, "coverage-legend");
    if (kind === "steep_slope") {
      key.classList.add("slope-legend");
      key.append(node("span", "0%"), node("span", "15% slope"));
    } else {
      key.append(node("span", "Passes sampling screen"), node("span", "Limited sampling"));
    }
    panel.replaceChildren(node("p", `${format(layer.sampling_screen_area_m2)} of ${format(data.coverage.surveyed_area_m2)} m² pass the provisional screen.`),
                          node("p", layer.reporting_floor + ". Detectability has yet to be measured on controls."), key);
  }
  draw();
}

canvas.addEventListener("wheel", event => {
  event.preventDefault();
  zoom(Math.exp(-event.deltaY * .002), event.offsetX, event.offsetY);
}, {passive: false});
canvas.addEventListener("pointerdown", event => {
  if (event.button !== 0) return;
  canvas.setPointerCapture(event.pointerId);
  drag = {id: event.pointerId, x: event.clientX, y: event.clientY, originX: offsetX, originY: offsetY};
});
canvas.addEventListener("pointermove", event => {
  if (!data) return;
  if (drag?.id === event.pointerId) {
    offsetX = drag.originX + event.clientX - drag.x;
    offsetY = drag.originY + event.clientY - drag.y;
    canvas.classList.add("dragging");
    draw();
  }
  const plan = data.site_plan;
  const [left, top] = plan.local_upper_left_corner_xy_m;
  const x = left + (event.offsetX - offsetX) * plan.pixel_size_m / scale;
  const y = top - (event.offsetY - offsetY) * plan.pixel_size_m / scale;
  byId("coords").textContent = `X ${x.toFixed(2)} m · Y ${y.toFixed(2)} m`;
});
canvas.addEventListener("pointerup", event => {
  if (drag?.id !== event.pointerId) return;
  if (Math.hypot(event.clientX - drag.x, event.clientY - drag.y) < 4) {
    if (labeling) {
      if (byId("label-kind").value === "window" && labelPoints.length === 2) labelPoints = [];
      labelPoints.push(planToWorld(event.offsetX, event.offsetY));
      drag = undefined;
      canvas.classList.remove("dragging");
      updateLabelControls();
      return;
    }
    let closest, best = 18;
    for (const row of visible) {
      const [x, y] = row.centroid_site_plan_px;
      const distance = Math.hypot(event.offsetX - offsetX - x * scale, event.offsetY - offsetY - y * scale);
      if (distance < best) [closest, best] = [row, distance];
    }
    if (closest) select(recordKey(closest));
  }
  drag = undefined;
  canvas.classList.remove("dragging");
});
canvas.addEventListener("pointercancel", () => {
  drag = undefined;
  canvas.classList.remove("dragging");
});

byId("zoom-in").addEventListener("click", () => zoom(1.45));
byId("zoom-out").addEventListener("click", () => zoom(1 / 1.45));
byId("fit").addEventListener("click", fitMap);
byId("more").addEventListener("click", () => { listLimit += 120; renderList(); });
byId("type").addEventListener("change", () => { listLimit = 120; filter(); });
byId("search").addEventListener("input", () => { listLimit = 120; filter(); });
byId("coverage").addEventListener("change", setCoverage);
byId("crack-snr").addEventListener("click", () => {
  snrVisible = !snrVisible;
  byId("crack-snr").setAttribute("aria-pressed", snrVisible);
  if (snrVisible && !snrImage) {
    snrImage = new Image();
    snrImage.onload = draw;
    snrImage.src = "/results/" + data.crack_snr.file;
  }
  draw();
});
byId("annotate").addEventListener("click", () => {
  labeling = !labeling;
  labelPoints = [];
  byId("annotate").setAttribute("aria-pressed", labeling);
  byId("label-controls").hidden = !labeling;
  canvas.classList.toggle("annotating", labeling);
  updateLabelControls();
});
byId("label-kind").addEventListener("change", () => { labelPoints = []; updateLabelControls(); });
byId("label-window").addEventListener("change", updateLabelControls);
byId("label-undo").addEventListener("click", () => { labelPoints.pop(); updateLabelControls(); });

function updateLabelControls() {
  const kind = byId("label-kind").value;
  byId("label-window").hidden = kind === "window";
  byId("label-split").hidden = kind !== "window";
  byId("label-save").disabled = labelPoints.length < (kind === "crack_network" ? 3 : 2)
    || (kind !== "window" && !byId("label-window").value);
  byId("label-undo").disabled = !labelPoints.length;
  byId("label-status").textContent = kind === "window" ? "Click opposite corners of a window at least 4 × 2.5 m."
    : kind === "crack" ? "Click along the crack inside the selected window."
      : "Click around the network inside the selected window.";
  draw();
}

function refreshWindows() {
  const field = byId("label-window");
  const value = field.value;
  const windows = data.labels.filter(label => label.kind === "window");
  field.replaceChildren(new Option("Choose window", ""), ...windows.map(
    label => new Option(label.id + " · " + title(label.split), label.id)));
  field.value = windows.some(label => label.id === value) ? value : (windows.at(-1)?.id || "");
}

byId("label-save").addEventListener("click", async () => {
  const kind = byId("label-kind").value;
  byId("label-save").disabled = true;
  try {
    const response = await json("/api/findings/labels", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({kind, points: kind === "window" ? windowCorners(labelPoints) : labelPoints,
        split: byId("label-split").value, window_id: byId("label-window").value}),
    });
    data.labels = response.labels;
    const id = data.labels.at(-1).id;
    labelPoints = [];
    refreshWindows();
    updateLabelControls();
    byId("label-status").textContent = "Saved " + id;
  } catch (error) {
    updateLabelControls();
    byId("label-status").textContent = "Could not save. Check the window, split and outline.";
  }
});

async function start() {
  try {
    data = await json("/api/findings");
    data.labels ||= [];
    refreshWindows();
    byId("run").textContent = data.run;
    byId("profile").textContent = data.profile;
    byId("registration").textContent = title(data.registration.status);
    byId("rgb-input").textContent = data.coverage.network_boxes_imported ? "Supplied" : "Not supplied (optional)";
    byId("crack-snr").hidden = !data.crack_snr;
    byId("patch-link").hidden = !data.has_patches;
    byId("patch-link").href = "/?run=" + encodeURIComponent(data.run);
    const types = [...new Set([...data.findings.map(row => row.type), ...reviewTypes])].sort();
    for (const type of types) byId("type").add(new Option(kindName(type), type));
    for (const type of Object.keys(data.coverage.types)) byId("coverage").add(new Option(kindName(type), type));
    byId("review-app").hidden = false;
    planImage.onload = draw;
    planImage.src = "/results/" + data.site_plan.file;
    planImage.onerror = () => {
      byId("error").hidden = false;
      byId("error").textContent = "Could not load the run map.";
    };
    new ResizeObserver(resize).observe(canvas);
    renderStatusFilters();
    filter();
    const initial = visible.find(row => row.status === "context") || visible[0];
    if (initial) select(recordKey(initial));
  } catch (error) {
    byId("run").textContent = "Findings unavailable";
    byId("error").textContent = error.message;
    byId("error").hidden = false;
  }
}

start();
