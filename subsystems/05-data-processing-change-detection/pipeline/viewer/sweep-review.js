"use strict";

class SweepReview {
  constructor(overlay, legend) {
    this.overlay = overlay;
    this.context = overlay.getContext("2d");
    this.legend = legend;
    this.choice = document.getElementById("sweep-choice");
    this.unresolved = document.getElementById("sweep-unresolved");
    this.chart = document.getElementById("profile-chart");
    this.probe = document.getElementById("profile-probe");
    this.colors = {Dip: "#56c9fb", Rise: "#ffbd65", Step: "#f297db", Ramp: "#81e7cf"};
    this.choice.addEventListener("change", () => {
      this.selected = Number(this.choice.value);
      this.draw();
      this.choice.focus();
    });
    this.unresolved.addEventListener("change", () => this.draw());
    this.chart.addEventListener("pointermove", event => this.inspectProfile(event));
    this.chart.addEventListener("pointerleave", () => { this.probe.textContent = ""; });
  }

  show(active) {
    document.getElementById("sweep-details").hidden = !active;
    document.getElementById("sweep-review-control").hidden = !active;
    if (!active) document.getElementById("sweep-profile").hidden = true;
  }

  render(review, tile, error) {
    if (review !== this.review || tile !== this.tile) this.selected = -1;
    this.review = review;
    this.tile = tile;
    this.failure = error;
    this.draw();
  }

  visible() {
    return (this.review?.candidates ?? []).map((shape, id) => ({shape, id})).filter(
      item => item.shape.state === "held-out" || this.unresolved.checked);
  }

  geometry(shape) {
    const [left, top] = this.tile.local_upper_left_corner_xy_m;
    const scale = this.tile.pixel_size_m;
    const [x, y] = shape.xy_m;
    const tangent = shape.axis ? [-shape.axis[1], -shape.axis[0]] : null;
    return {x: (x - left) / scale, y: (top - y) / scale, radius: shape.width_m / (2 * scale), tangent};
  }

  draw() {
    const c = this.context;
    c.clearRect(0, 0, this.overlay.width, this.overlay.height);
    this.legend.replaceChildren();
    const key = document.createElement("div");
    key.className = "swatches";
    for (const [label, color] of Object.entries(this.colors)) {
      const item = document.createElement("span");
      item.textContent = label;
      item.style.setProperty("--swatch", color);
      key.append(item);
    }
    const summary = document.createElement("p");
    summary.setAttribute("role", "status");
    this.legend.append(key, summary);
    const candidates = this.visible();
    if (!candidates.some(item => item.id === this.selected)) this.selected = candidates[0]?.id ?? -1;
    this.choice.replaceChildren(...candidates.map(({shape, id}) => {
      const amount = shape.height_mm === null ? "" : " " + this.signed(shape.height_mm, " mm");
      const state = shape.state === "held-out" ? "" : " · " + this.stateName(shape.state);
      return new Option(shape.kind + amount + state, id);
    }));
    this.choice.hidden = candidates.length === 0;
    this.choice.value = String(this.selected);
    if (!this.tile?.first_returns) summary.textContent = "No LiDAR returns in this patch.";
    else if (this.failure) summary.textContent = "Sweep geometry unavailable (" + this.failure + ").";
    else if (!this.review) summary.textContent = "Checking held-out sweeps…";
    else if (this.review.note) summary.textContent = this.review.note;
    else {
      const held = this.review.candidates.filter(shape => shape.state === "held-out").length;
      const ambiguous = this.review.candidates.filter(shape => shape.state === "pose-ambiguous").length;
      const unresolved = this.review.candidates.length - held - ambiguous;
      summary.textContent = held + " held-out fits · " + ambiguous + " pose-ambiguous · " + unresolved +
        " unresolved · " + this.review.tested + " of " + this.review.proposals + " proposals fitted";
    }
    for (const {shape, id} of candidates) {
      const g = this.geometry(shape);
      c.strokeStyle = this.colors[shape.kind];
      c.lineWidth = id === this.selected ? 3 : 1.6;
      c.setLineDash(shape.state === "held-out" ? [] : [3, 3]);
      c.beginPath();
      const radius = Math.max(3, g.radius);
      if (g.tangent) {
        const [dx, dy] = g.tangent.map(v => v * radius);
        c.moveTo(g.x - dx, g.y - dy);
        c.lineTo(g.x + dx, g.y + dy);
      } else {
        c.arc(g.x, g.y, radius, 0, 2 * Math.PI);
      }
      c.stroke();
    }
    c.setLineDash([]);
    this.showFinding(this.review?.candidates[this.selected]);
  }

  selectAt(x, y) {
    let best = Infinity;
    let hit;
    for (const {shape, id} of this.visible()) {
      const g = this.geometry(shape);
      const dx = x - g.x;
      const dy = y - g.y;
      let distance = Math.max(0, Math.hypot(dx, dy) - g.radius);
      if (g.tangent) {
        const len = Math.max(-g.radius, Math.min(g.radius, dx * g.tangent[0] + dy * g.tangent[1]));
        distance = Math.hypot(dx - len * g.tangent[0], dy - len * g.tangent[1]);
      }
      const rank = distance + .05 * Math.hypot(dx, dy);
      if (distance <= 5 && rank < best) {
        best = rank;
        hit = id;
      }
    }
    if (hit !== undefined) {
      this.selected = hit;
      this.draw();
    }
  }

  stateName(state) {
    return {"held-out": "Held-out fit", "unresolved": "Unresolved", "pose-ambiguous": "Pose ambiguous"}[state];
  }

  signed(value, unit) {
    return (value < 0 ? "−" : "+") + Math.abs(value).toFixed(1) + unit;
  }

  showFinding(shape) {
    const details = document.getElementById("sweep-stats");
    const note = document.getElementById("sweep-note");
    document.getElementById("sweep-profile").hidden = !shape;
    if (!shape) {
      note.textContent = this.review?.candidates.length ? "Enable Show unresolved to inspect the other fits." : "";
      rows(details, []);
      return;
    }
    const support = shape.train_sweeps + shape.test_sweeps;
    note.textContent = shape.reason || (support <= 4 ? "Only " + support + " sweep profiles cover this feature." : "");
    const values = [
      ["Evidence", this.stateName(shape.state)],
      ["Local XY (m)", shape.xy_m.map(v => v.toFixed(3)).join(", ")],
      ["Search", shape.sources.join(" + ")],
      ["Discovery / held-out", shape.train_sweeps + " / " + shape.test_sweeps + " sweeps"],
    ];
    if (shape.height_mm !== null) values.push(["Fitted height", this.signed(shape.height_mm, " mm")]);
    if (shape.grade_percent) values.push(["Grade across boundary", shape.grade_percent.join(" / ") + "%"]);
    if (shape.crossings) {
      values.push(["Matching crossings", shape.crossings[1] + " (" + shape.crossings[2] + " held out)"]);
    } else {
      values.push(["Fitted width", Math.round(shape.width_m * 1000) + " mm"]);
      if (shape.profiles) values.push(["Matching profiles", shape.profiles[0] + " (" + shape.profiles[1] + " held out)"]);
    }
    if (shape.shape_error_mm !== null) {
      values.push(["Held-out error", shape.plane_error_mm.toFixed(1) + " → " + shape.shape_error_mm.toFixed(1) + " mm"]);
    }
    if (shape.band_change_mm !== null) values.push(["Reference-band change", shape.band_change_mm.toFixed(1) + " mm"]);
    rows(details, values);
    this.drawProfile(shape.profile);
  }

  drawProfile(profile) {
    const canvas = this.chart;
    const c = canvas.getContext("2d");
    const left = 53, top = 18, right = canvas.width - 17, bottom = canvas.height - 42;
    const all = [...profile.samples, ...profile.fit];
    const maxX = Math.max(1, ...all.map(p => Math.abs(p[0])));
    const minY = Math.min(-1, ...all.map(p => p[1]));
    const maxY = Math.max(1, ...all.map(p => p[1]));
    const xAt = x => left + (x + maxX) * (right - left) / (2 * maxX);
    const yAt = y => bottom - (y - minY) * (bottom - top) / (maxY - minY);
    c.clearRect(0, 0, canvas.width, canvas.height);
    c.font = "12px system-ui";
    c.textAlign = "right";
    c.textBaseline = "middle";
    c.fillStyle = "#aab8bd";
    c.strokeStyle = "#344246";
    c.lineWidth = 1;
    for (const y of [minY, 0, maxY]) {
      c.beginPath();
      c.moveTo(left, yAt(y));
      c.lineTo(right, yAt(y));
      c.stroke();
      c.fillText(y.toFixed(1), left - 6, yAt(y));
    }
    c.textAlign = "center";
    for (const x of [-maxX, 0, maxX]) c.fillText(x.toFixed(0), xAt(x), bottom + 11);
    c.fillText("Distance through section (mm)", (left + right) / 2, bottom + 29);
    c.textAlign = "left";
    c.fillText("Height relative to local plane (mm)", left, 7);

    this.profilePoints = profile.samples.map(([distance, height, sweep, held]) => ({
      x: xAt(distance), y: yAt(height), distance, height, sweep, held,
    }));
    for (const point of this.profilePoints) {
      c.fillStyle = point.held ? "#81e7cf" : "#9baeb4";
      c.beginPath();
      c.arc(point.x, point.y, point.held ? 2.4 : 1.7, 0, 2 * Math.PI);
      c.fill();
    }
    c.strokeStyle = "#ffe0a5";
    c.lineWidth = 1.8;
    c.beginPath();
    for (const [dx, z] of profile.fit) c.lineTo(xAt(dx), yAt(z));
    c.stroke();
    this.probe.textContent = "";
  }

  inspectProfile(event) {
    const rect = this.chart.getBoundingClientRect();
    const x = (event.clientX - rect.left) * this.chart.width / rect.width;
    const y = (event.clientY - rect.top) * this.chart.height / rect.height;
    let best = 12;
    let match;
    for (const point of this.profilePoints ?? []) {
      const d = Math.hypot(point.x - x, point.y - y);
      if (d < best) {
        best = d;
        match = point;
      }
    }
    this.probe.textContent = match ? "Sweep " + match.sweep + " · " + (match.held ? "held out" : "discovery") +
      " · " + this.signed(match.height, " mm") + " at " + this.signed(match.distance, " mm") : "";
  }
}
