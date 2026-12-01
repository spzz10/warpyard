/* Warpyard metrics charts — dependency-free SVG time series for the server page (Metrics and
   Monitoring tabs) and the admin Host page. Area charts from a metrics.json endpoint with a
   crosshair tooltip, timeframe presets and a 30 s auto-refresh while the tab is visible.

   Contract (design/audit/A8-js-selectors.md A8.5): wyMetrics(root), wyHost(root), wyMonitor(root);
   root[data-url] is the endpoint; children [data-chart="<key>"] become the chart cards;
   [data-tf] buttons pick the range and the library toggles their aria-pressed; the monitor root
   also holds [data-stat="uptime"] and [data-stat="avg"].

   Every colour is a design token (app/static/css/tokens.css): the series use --wy-chart-1 and
   --wy-chart-2 (never more than two series in one chart), the grid --wy-chart-grid, the
   baseline and crosshair --wy-border-strong, the hover ring --wy-surface. They are written as
   var() references straight into the SVG attributes, so a theme switch recolours a rendered chart
   without a re-render. Each chart node becomes .wy-card.wy-chart (header: title and current
   value; body: plot, legend, tooltip); it carries .is-loading and aria-busy while a fetch is in
   flight. Chrome CSS: app/static/css/pages/server.css (.wy-chart*). */
(function () {
  "use strict";

  var SERIES = { one: "var(--wy-chart-1)", two: "var(--wy-chart-2)" }; // at most two series per chart
  var GRID = "var(--wy-chart-grid)", AXIS = "var(--wy-border-strong)", RING = "var(--wy-surface)";
  var H = 150; // plot height (px); width is responsive
  var EMPTY = "No data yet.";
  var UNAVAILABLE = "Metrics are unavailable right now. They refresh every 30 seconds.";
  var NO_CHECKS = "No checks yet. The first results arrive within a few minutes.";

  function fmtBytes(v, perSec) {
    if (v == null || isNaN(v)) return "—";
    var u = ["B", "KB", "MB", "GB", "TB"], i = 0;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return (v >= 10 || v === 0 ? Math.round(v) : v.toFixed(1)) + " " + u[i] + (perSec ? "/s" : "");
  }
  function fmtPct(v) { return v == null || isNaN(v) ? "—" : (v >= 10 ? Math.round(v) : v.toFixed(1)) + "%"; }

  // clean axis ceiling: 1/2/5 × 10^n above max
  function niceCeil(v) {
    if (!(v > 0)) return 1;
    var p = Math.pow(10, Math.floor(Math.log10(v)));
    for (var i = 0; i < 4; i++) { var c = [1, 2, 5, 10][i] * p; if (c >= v) return c; }
    return 10 * p;
  }

  // clean ceiling in the unit the axis will display (1024-based), so byte ticks read 33/67/100 KB not 98
  function niceCeilBytes(v) {
    if (!(v > 0)) return 1024;
    var u = 1;
    while (v / u >= 1024) u *= 1024;
    return niceCeil(v / u) * u;
  }

  function timeLabel(t, tf) {
    var d = new Date(t * 1000);
    var hm = String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
    if (tf === "hour" || tf === "day") return hm;
    return ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"][d.getDay()] + " " + hm;
  }

  function el(tag, attrs, parent) {
    var n = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (var k in attrs) n.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(n);
    return n;
  }
  function html(tag, cls, parent, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    if (parent) parent.appendChild(n);
    return n;
  }

  /* One chart card: opts = {node, title, series:[{key,label,color}], fmt, fixedMax, bytes} */
  function Chart(opts) {
    this.o = opts;
    this.node = opts.node;
    this.node.classList.add("wy-card", "wy-chart");
    this.node.textContent = "";
    var head = html("div", "wy-card__header", this.node);
    html("h2", "wy-card__title wy-chart__title", head, opts.title);
    this.now = html("span", "wy-chart__now", head, "—");
    var body = html("div", "wy-card__body", this.node);
    this.plot = html("div", "wy-chart__plot", body);
    var lg = html("div", "wy-chart__legend", body);
    this.tip = html("div", "wy-chart__tip", body);
    this.tip.hidden = true;
    if (opts.series.length > 1) {
      opts.series.forEach(function (s) {
        var it = html("span", "wy-chart__key", lg);
        html("i", null, it).style.background = s.color;
        it.appendChild(document.createTextNode(s.label));
      });
    }
    this.points = [];
  }

  Chart.prototype.setNow = function (text) { this.now.textContent = text; };

  Chart.prototype.busy = function (on) { // previous render held at reduced opacity while a fetch runs
    this.node.classList.toggle("is-loading", !!on);
    if (on) this.node.setAttribute("aria-busy", "true"); else this.node.removeAttribute("aria-busy");
  };

  Chart.prototype.empty = function (text) {
    this.plot.textContent = "";
    html("div", "wy-chart__empty", this.plot, text);
  };

  Chart.prototype.render = function (points, tf) {
    this.points = points; this.tf = tf;
    var o = this.o, plot = this.plot;
    plot.textContent = "";
    var W = Math.max(plot.clientWidth, 240);
    var padL = 62, padR = 10, padT = 8, padB = 20;
    var iw = W - padL - padR, ih = H - padT - padB;

    var xs = points.map(function (p) { return p.t; });
    var x0 = Math.min.apply(null, xs), x1 = Math.max.apply(null, xs);
    if (!(x1 > x0)) { this.empty(EMPTY); return; }

    var maxV = 0;
    points.forEach(function (p) {
      o.series.forEach(function (s) { var v = p[s.key]; if (v != null && v > maxV) maxV = v; });
    });
    var yMax = o.fixedMax || (o.bytes ? niceCeilBytes(maxV * 1.08) : niceCeil(maxV * 1.08));

    var svg = el("svg", { viewBox: "0 0 " + W + " " + H, width: W, height: H, role: "img", "aria-label": o.title + " over the selected range" }, plot);
    var X = function (t) { return padL + ((t - x0) / (x1 - x0)) * iw; };
    var Y = function (v) { return padT + ih - (Math.min(v, yMax) / yMax) * ih; };

    // hairline grid + y ticks (3 lines: 0 is the baseline)
    for (var g = 1; g <= 3; g++) {
      var vy = Y(yMax * g / 3);
      el("line", { x1: padL, x2: W - padR, y1: vy, y2: vy, stroke: GRID, "stroke-width": 1 }, svg);
      var ty = el("text", { x: padL - 8, y: vy + 3.5, "text-anchor": "end", class: "wy-chart__tick" }, svg);
      ty.textContent = o.fmt(yMax * g / 3);
    }
    el("line", { x1: padL, x2: W - padR, y1: Y(0), y2: Y(0), stroke: AXIS, "stroke-width": 1 }, svg);

    // x time labels (4)
    for (var q = 0; q <= 3; q++) {
      var tt = x0 + (x1 - x0) * q / 3;
      var tx = el("text", {
        x: Math.min(Math.max(X(tt), padL + 12), W - padR - 12), y: H - 5,
        "text-anchor": q === 0 ? "start" : q === 3 ? "end" : "middle", class: "wy-chart__tick"
      }, svg);
      tx.textContent = timeLabel(tt, tf);
    }

    // series: flat area wash (10%) + 2px line; null values break the path (no interpolation)
    o.series.forEach(function (s) {
      var line = "", area = "", open = false, lastX = null;
      points.forEach(function (p) {
        var v = p[s.key];
        if (v == null || isNaN(v)) {
          if (open && area) area += "L" + lastX + " " + Y(0) + "Z";
          open = false; return;
        }
        var px = X(p.t).toFixed(1), py = Y(v).toFixed(1);
        if (!open) { line += "M" + px + " " + py; area += "M" + px + " " + Y(0) + "L" + px + " " + py; open = true; }
        else { line += "L" + px + " " + py; area += "L" + px + " " + py; }
        lastX = px;
      });
      if (open && area) area += "L" + lastX + " " + Y(0) + "Z";
      el("path", { d: area, fill: s.color, "fill-opacity": 0.1 }, svg);
      el("path", { d: line, fill: "none", stroke: s.color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round" }, svg);
    });

    // crosshair + hover dots (2px surface ring)
    var cross = el("line", { y1: padT, y2: padT + ih, stroke: AXIS, "stroke-width": 1, visibility: "hidden" }, svg);
    var dots = o.series.map(function (s) {
      return el("circle", { r: 4, fill: s.color, stroke: RING, "stroke-width": 2, visibility: "hidden" }, svg);
    });

    var self = this;
    function nearest(clientX) {
      var r = svg.getBoundingClientRect();
      var t = x0 + ((clientX - r.left) / r.width * W - padL) / iw * (x1 - x0);
      var best = null, bd = Infinity;
      points.forEach(function (p) { var d = Math.abs(p.t - t); if (d < bd) { bd = d; best = p; } });
      return best;
    }
    function show(ev) {
      var p = nearest(ev.clientX);
      if (!p) return;
      var cx = X(p.t);
      cross.setAttribute("x1", cx); cross.setAttribute("x2", cx);
      cross.setAttribute("visibility", "visible");
      var rows = [];
      o.series.forEach(function (s, i) {
        var v = p[s.key];
        if (v == null || isNaN(v)) { dots[i].setAttribute("visibility", "hidden"); return; }
        dots[i].setAttribute("cx", cx); dots[i].setAttribute("cy", Y(v));
        dots[i].setAttribute("visibility", "visible");
        rows.push({ label: s.label, color: s.color, val: o.fmt(v) });
      });
      self.tip.textContent = "";
      html("div", "wy-chart__tip-time", self.tip, timeLabel(p.t, tf));
      rows.forEach(function (row) {
        var d = html("div", "wy-chart__tip-row", self.tip);
        html("i", null, d).style.background = row.color;
        html("b", null, d, row.val);
        if (o.series.length > 1) d.appendChild(document.createTextNode(" " + row.label));
      });
      self.tip.hidden = false;
      // anchor relative to the card (the tip's offset parent), flipping side near the right edge
      var cr = self.node.getBoundingClientRect(), pr = svg.getBoundingClientRect();
      var tw = self.tip.offsetWidth;
      var lx = pr.left - cr.left + (cx / W) * pr.width;
      var left = lx + 12 + tw > cr.width - 8 ? lx - tw - 12 : lx + 12;
      self.tip.style.left = Math.max(left, 4) + "px";
      self.tip.style.top = pr.top - cr.top + 6 + "px";
    }
    function hide() {
      cross.setAttribute("visibility", "hidden");
      dots.forEach(function (d) { d.setAttribute("visibility", "hidden"); });
      self.tip.hidden = true;
    }
    svg.addEventListener("pointermove", show);
    svg.addEventListener("pointerleave", hide);
  };

  /* Shared plumbing: the [data-tf] presets, the resize re-render and the visible-tab refresh. */
  function presets(root, onPick) {
    root.querySelectorAll("[data-tf]").forEach(function (b) {
      b.addEventListener("click", function () {
        root.querySelectorAll("[data-tf]").forEach(function (x) {
          x.setAttribute("aria-pressed", x === b ? "true" : "false");
        });
        onPick(b.dataset.tf);
      });
    });
  }
  function rerenderOnResize(root, charts, tfOf) {
    new ResizeObserver(function () {
      Object.keys(charts).forEach(function (k) {
        if (charts[k].points.length) charts[k].render(charts[k].points, tfOf());
      });
    }).observe(root);
  }
  function eachChart(charts, fn) { Object.keys(charts).forEach(function (k) { fn(charts[k]); }); }
  function netNow(now) {
    return (now.netin != null ? "in " + fmtBytes(now.netin, true) : "—") +
      (now.netout != null ? " · out " + fmtBytes(now.netout, true) : "");
  }

  /* Bootstrapping: wyMetrics(rootEl) — rootEl carries data-url; children carry data-chart. */
  window.wyMetrics = function (root) {
    var url = root.dataset.url;
    var charts = {
      cpu: new Chart({
        node: root.querySelector('[data-chart="cpu"]'), title: "CPU",
        series: [{ key: "cpu", label: "CPU", color: SERIES.one }], fmt: fmtPct, fixedMax: 100
      }),
      mem: new Chart({
        node: root.querySelector('[data-chart="mem"]'), title: "Memory",
        series: [{ key: "mem", label: "Used", color: SERIES.one }], fmt: fmtBytes, bytes: true
      }),
      net: new Chart({
        node: root.querySelector('[data-chart="net"]'), title: "Network",
        series: [
          { key: "netin", label: "In", color: SERIES.one },
          { key: "netout", label: "Out", color: SERIES.two }
        ],
        fmt: function (v) { return fmtBytes(v, true); }, bytes: true
      })
    };
    var tf = "hour", timer = null, inflight = false;

    // the server's own report (stats add-on): present only once it has reported
    var gurl = root.dataset.guestUrl, gcharts = null, ginflight = false;
    if (gurl && root.querySelector('[data-chart="gmem"]')) {
      gcharts = {
        gmem: new Chart({
          node: root.querySelector('[data-chart="gmem"]'), title: "Memory in use",
          series: [{ key: "mem", label: "In use", color: SERIES.one }], fmt: fmtBytes, bytes: true
        }),
        gdisk: new Chart({
          node: root.querySelector('[data-chart="gdisk"]'), title: "Disk",
          series: [{ key: "disk", label: "Used", color: SERIES.two }], fmt: fmtBytes, bytes: true
        })
      };
    }
    function loadGuest() {
      if (!gcharts || ginflight) return;
      ginflight = true;
      eachChart(gcharts, function (c) { c.busy(true); });
      fetch(gurl + "?timeframe=" + tf, { headers: { Accept: "application/json" } })
        .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
        .then(function (data) {
          var pts = data.points || [];
          var now = data.now || {};
          if (now.maxmem) gcharts.gmem.o.fixedMax = now.maxmem;
          if (now.maxdisk) gcharts.gdisk.o.fixedMax = now.maxdisk;
          eachChart(gcharts, function (c) { c.render(pts, tf); });
          gcharts.gmem.setNow(now.mem != null && now.maxmem ? fmtBytes(now.mem) + " of " + fmtBytes(now.maxmem) : "—");
          gcharts.gdisk.setNow(now.disk != null && now.maxdisk ? fmtBytes(now.disk) + " of " + fmtBytes(now.maxdisk) : "—");
        })
        .catch(function () { eachChart(gcharts, function (c) { c.empty(UNAVAILABLE); }); })
        .then(function () { eachChart(gcharts, function (c) { c.busy(false); }); ginflight = false; });
    }

    function load() {
      loadGuest();
      if (inflight) return;
      inflight = true;
      eachChart(charts, function (c) { c.busy(true); });
      fetch(url + "?timeframe=" + tf, { headers: { Accept: "application/json" } })
        .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
        .then(function (data) {
          var pts = data.points || [];
          var now = data.now || {};
          // memory reads best against the server's total RAM, not an auto ceiling
          if (now.maxmem) charts.mem.o.fixedMax = now.maxmem;
          eachChart(charts, function (c) { c.render(pts, tf); });
          charts.cpu.setNow(fmtPct(now.cpu));
          charts.mem.setNow(now.mem != null && now.maxmem ? fmtBytes(now.mem) + " of " + fmtBytes(now.maxmem) : "—");
          charts.net.setNow(netNow(now));
        })
        .catch(function () { eachChart(charts, function (c) { c.empty(UNAVAILABLE); }); })
        .then(function () { eachChart(charts, function (c) { c.busy(false); }); inflight = false; });
    }

    presets(root, function (picked) { tf = picked; load(); });
    rerenderOnResize(root, charts, function () { return tf; });
    if (gcharts) rerenderOnResize(root, gcharts, function () { return tf; });
    function tick() { if (document.visibilityState === "visible") load(); }
    timer = setInterval(tick, 30000);
    document.addEventListener("visibilitychange", tick);
    load();
    return { stop: function () { clearInterval(timer); } };
  };

  /* Admin Host page: node-wide charts from /host/metrics.json — same contract as
     wyMetrics (rootEl carries data-url; children carry data-chart; [data-tf] presets). */
  window.wyHost = function (root) {
    var url = root.dataset.url;
    function fmtLoad(v) { return v == null || isNaN(v) ? "—" : (v >= 10 ? v.toFixed(1) : v.toFixed(2)); }
    var charts = {
      cpu: new Chart({
        node: root.querySelector('[data-chart="cpu"]'), title: "CPU",
        series: [
          { key: "cpu", label: "CPU", color: SERIES.one },
          { key: "iowait", label: "IO wait", color: SERIES.two }
        ],
        fmt: fmtPct, fixedMax: 100
      }),
      load: new Chart({
        node: root.querySelector('[data-chart="load"]'), title: "Load average",
        series: [{ key: "load", label: "1 min load", color: SERIES.one }], fmt: fmtLoad
      }),
      mem: new Chart({
        node: root.querySelector('[data-chart="mem"]'), title: "Memory",
        series: [
          { key: "mem", label: "Used", color: SERIES.one },
          { key: "arc", label: "ZFS ARC", color: SERIES.two }
        ],
        fmt: fmtBytes, bytes: true
      }),
      pressure: new Chart({
        node: root.querySelector('[data-chart="pressure"]'), title: "CPU and memory pressure (PSI, some)",
        series: [
          { key: "cpupsi", label: "CPU", color: SERIES.one },
          { key: "mempsi", label: "Memory", color: SERIES.two }
        ],
        fmt: fmtPct
      }),
      iopressure: new Chart({
        node: root.querySelector('[data-chart="iopressure"]'), title: "IO pressure (PSI, some)",
        series: [{ key: "iopsi", label: "IO", color: SERIES.one }],
        fmt: fmtPct
      }),
      net: new Chart({
        node: root.querySelector('[data-chart="net"]'), title: "Network",
        series: [
          { key: "netin", label: "In", color: SERIES.one },
          { key: "netout", label: "Out", color: SERIES.two }
        ],
        fmt: function (v) { return fmtBytes(v, true); }, bytes: true
      })
    };
    var tf = "hour", timer = null, inflight = false;

    function load() {
      if (inflight) return;
      inflight = true;
      eachChart(charts, function (c) { c.busy(true); });
      fetch(url + "?timeframe=" + tf, { headers: { Accept: "application/json" } })
        .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
        .then(function (data) {
          var pts = data.points || [];
          var now = data.now || {};
          if (now.memtotal) charts.mem.o.fixedMax = now.memtotal; // read against the host's real RAM
          eachChart(charts, function (c) { c.render(pts, tf); });
          charts.cpu.setNow(fmtPct(now.cpu) + (now.iowait != null ? " · IO wait " + fmtPct(now.iowait) : ""));
          charts.load.setNow(fmtLoad(now.load));
          charts.mem.setNow(now.mem != null && now.memtotal
            ? fmtBytes(now.mem) + " of " + fmtBytes(now.memtotal) + (now.arc != null ? " · ARC " + fmtBytes(now.arc) : "")
            : "—");
          charts.pressure.setNow("CPU " + fmtPct(now.cpupsi) + " · memory " + fmtPct(now.mempsi));
          charts.iopressure.setNow(fmtPct(now.iopsi));
          charts.net.setNow(netNow(now));
        })
        .catch(function () { eachChart(charts, function (c) { c.empty(UNAVAILABLE); }); })
        .then(function () { eachChart(charts, function (c) { c.busy(false); }); inflight = false; });
    }

    presets(root, function (picked) { tf = picked; load(); });
    rerenderOnResize(root, charts, function () { return tf; });
    function tick() { if (document.visibilityState === "visible") load(); }
    timer = setInterval(tick, 30000);
    document.addEventListener("visibilitychange", tick);
    load();
    return { stop: function () { clearInterval(timer); } };
  };

  /* Uptime + response time from PoppaPing — rootEl carries data-url, holds
     [data-stat="uptime"], [data-stat="avg"], [data-chart="rt"], [data-tf] period buttons.
     The uptime figure gets data-tone (success from 99 percent, warning from 95, else danger). */
  window.wyMonitor = function (root) {
    var url = root.dataset.url;
    var TF_LABEL = { "24h": "hour", "7d": "day", "30d": "week" };  // reuse the time-axis labelers
    var rt = new Chart({
      node: root.querySelector('[data-chart="rt"]'), title: "Response time",
      series: [{ key: "ms", label: "ms", color: SERIES.one }],
      fmt: function (v) { return v == null ? "—" : Math.round(v) + " ms"; }
    });
    var upEl = root.querySelector('[data-stat="uptime"]');
    var avgEl = root.querySelector('[data-stat="avg"]');
    var period = "24h", inflight = false;

    function load() {
      if (inflight) return;
      inflight = true;
      rt.busy(true);
      fetch(url + "?period=" + period, { headers: { Accept: "application/json" } })
        .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
        .then(function (d) {
          rt.render(d.points || [], TF_LABEL[period] || "day");
          rt.setNow(d.avg_ms != null ? Math.round(d.avg_ms) + " ms average" : "—");
          if (upEl) {
            var pct = d.uptime_pct;
            upEl.textContent = pct == null ? "—" : (pct >= 99.95 ? "100" : pct.toFixed(2)) + "%";
            if (pct == null) upEl.removeAttribute("data-tone");
            else upEl.setAttribute("data-tone", pct >= 99 ? "success" : pct >= 95 ? "warning" : "danger");
          }
          if (avgEl) avgEl.textContent = (d.up || 0) + " up · " + (d.down || 0) + " down (" + (d.total || 0) + " checks)";
        })
        .catch(function () {
          rt.empty(NO_CHECKS);
          if (upEl) { upEl.textContent = "—"; upEl.removeAttribute("data-tone"); }
        })
        .then(function () { rt.busy(false); inflight = false; });
    }

    presets(root, function (picked) { period = picked; load(); });
    rerenderOnResize(root, { rt: rt }, function () { return TF_LABEL[period] || "day"; });
    load();
    return { reload: load };
  };
})();
