// 选股看板表格组件：取 /api 数据，渲染可排序 / 可筛选 / 可开关列的表格 + 分布图。
// 数据形状见 scripts/webapp_modules/screeners.py —— 每个单元格 {v: 数值|None, s: 显示串}。

function renderBarCharts(mountId, charts) {
  var mount = document.getElementById(mountId);
  mount.innerHTML = "";
  charts.forEach(function (chart) {
    var box = document.createElement("div");
    box.className = "chart";
    var max = Math.max.apply(null, chart.buckets.map(function (b) { return b.count; })) || 1;
    var html = '<div class="chart-title">' + chart.title + '</div>';
    chart.buckets.forEach(function (b) {
      var pct = Math.round((b.count / max) * 100);
      html += '<div class="bar-row">' +
        '<div class="bar-label" title="' + b.label + '">' + b.label + '</div>' +
        '<div class="bar-track"><div class="bar-fill" style="width:' + pct + '%"></div></div>' +
        '<div class="bar-count">' + b.count + '</div></div>';
    });
    box.innerHTML = html;
    mount.appendChild(box);
  });
}

function loadScreener(cfg) {
  var mount = document.getElementById(cfg.mount);
  fetch(cfg.api).then(function (resp) {
    if (!resp.ok) throw new Error(resp.status);
    return resp.json();
  }).then(function (data) {
    var fresh = document.getElementById(cfg.freshness);
    fresh.textContent = "数据更新于 " + data.mtime +
      (data.asof ? " · 快照日期 " + data.asof : "") +
      (data.stage1_count != null ? " · Stage 1（PB ≤ " + data.stage1_pb + "）入围 " + data.stage1_count + " 只" : "") +
      " · 共 " + data.rows.length + " 行";

    renderBarCharts(cfg.charts, data.charts);
    buildTable(mount, data, cfg);
  }).catch(function () {
    mount.innerHTML = '<div class="empty-note">' + cfg.missing + '</div>';
    document.getElementById(cfg.charts).innerHTML = "";
    document.getElementById(cfg.freshness).textContent = "";
  });
}

function buildTable(mount, data, cfg) {
  var state = { search: "", filters: {}, sortKey: null, sortAsc: false, visible: data.default_columns.slice() };
  var labelOf = {};
  data.columns.forEach(function (c) { labelOf[c.key] = c.label; });
  var isNumeric = {};
  data.rows.forEach(function (row) {
    Object.keys(row.cells).forEach(function (k) {
      if (isNumeric[k] === undefined) isNumeric[k] = false;
      if (row.cells[k].v !== null && row.cells[k].v !== undefined) isNumeric[k] = true;
    });
  });

  function cls(names) { return names ? ' class="' + names + '"' : ""; }

  // —— 控件行 ——
  var controls = document.createElement("div");
  controls.className = "controls";
  controls.innerHTML =
    '<input type="search" placeholder="搜索代码 / 名称 / 行业…" autocomplete="off">' +
    (data.filters || []).map(function (key) {
      var values = {};
      data.rows.forEach(function (r) {
        var s = r.cells[key] ? r.cells[key].s : "—";
        if (s && s !== "—") values[s] = (values[s] || 0) + 1;
      });
      var opts = Object.keys(values).sort(function (a, b) { return values[b] - values[a]; })
        .map(function (v) {
          var label = (cfg.labelMap && cfg.labelMap[v]) || v;
          return '<option value="' + v + '">' + label + " (" + values[v] + ")</option>";
        })
        .join("");
      return '<select data-filter="' + key + '"><option value="">全部' + labelOf[key] + "</option>" + opts + "</select>";
    }).join("") +
    '<span class="colmenu"><button class="chip" type="button">列 ▾</button>' +
    '<div class="colmenu-panel">' + data.columns.map(function (c) {
      var checked = state.visible.indexOf(c.key) !== -1 ? " checked" : "";
      return '<label><input type="checkbox" data-col="' + c.key + '"' + checked + "> " + c.label + "</label>";
    }).join("") + "</div></span>" +
    '<span class="freshness" id="' + cfg.mount + '-count"></span>';
  mount.appendChild(controls);

  var tableWrap = document.createElement("div");
  tableWrap.className = "table-wrap";
  mount.appendChild(tableWrap);

  function visibleRows() {
    var rows = data.rows.slice();
    var q = state.search.toLowerCase();
    if (q) {
      rows = rows.filter(function (r) {
        var keys = ["ts_code", "name", "industry", "code"];
        return keys.some(function (k) {
          return r.cells[k] && r.cells[k].s.toLowerCase().indexOf(q) !== -1;
        });
      });
    }
    Object.keys(state.filters).forEach(function (key) {
      var want = state.filters[key];
      if (want) rows = rows.filter(function (r) { return r.cells[key] && r.cells[key].s === want; });
    });
    if (state.sortKey) {
      var key = state.sortKey;
      rows.sort(function (a, b) {
        var va = a.cells[key] ? a.cells[key].v : null;
        var vb = b.cells[key] ? b.cells[key].v : null;
        var sa = a.cells[key] ? a.cells[key].s : "";
        var sb = b.cells[key] ? b.cells[key].s : "";
        var cmp;
        if (isNumeric[key]) cmp = (va === null ? -1 : va) - (vb === null ? -1 : vb);
        else cmp = sa < sb ? -1 : sa > sb ? 1 : 0;
        return state.sortAsc ? cmp : -cmp;
      });
    }
    return rows;
  }

  function render() {
    var cols = data.columns.filter(function (c) { return state.visible.indexOf(c.key) !== -1; });
    var rows = visibleRows();

    var html = "<table><thead><tr>" + cols.map(function (c) {
      var arrow = state.sortKey === c.key ? '<span class="arrow">' + (state.sortAsc ? "▲" : "▼") + "</span>" : "";
      var names = (isNumeric[c.key] ? "num " : "") + "sortable";
      return "<th" + cls(names) + ' data-key="' + c.key + '">' + c.label + arrow + "</th>";
    }).join("") + "</tr></thead><tbody>";

    rows.forEach(function (row) {
      html += "<tr>" + cols.map(function (c) {
        var cell = row.cells[c.key] || { s: "—" };
        return "<td" + cls(isNumeric[c.key] ? "num" : "") + ">" + cell.s + "</td>";
      }).join("") + "</tr>";
    });
    html += "</tbody></table>";
    tableWrap.innerHTML = html;

    document.getElementById(cfg.mount + "-count").textContent = rows.length + " 行";

    tableWrap.querySelectorAll("th").forEach(function (th) {
      th.addEventListener("click", function () {
        var key = th.dataset.key;
        if (state.sortKey === key) { state.sortAsc = !state.sortAsc; }
        else { state.sortKey = key; state.sortAsc = false; }
        render();
      });
    });
  }

  // —— 事件 ——
  controls.querySelector("input[type=search]").addEventListener("input", function (e) {
    state.search = e.target.value; render();
  });
  controls.querySelectorAll("select[data-filter]").forEach(function (sel) {
    sel.addEventListener("change", function () {
      state.filters[sel.dataset.filter] = sel.value; render();
    });
  });
  var colmenu = controls.querySelector(".colmenu");
  colmenu.querySelector("button").addEventListener("click", function () {
    colmenu.classList.toggle("open");
  });
  colmenu.querySelectorAll("input[data-col]").forEach(function (cb) {
    cb.addEventListener("change", function () {
      var key = cb.dataset.col;
      if (cb.checked) { state.visible.push(key); }
      else { state.visible = state.visible.filter(function (k) { return k !== key; }); }
      render();
    });
  });
  document.addEventListener("click", function (e) {
    if (!colmenu.contains(e.target)) colmenu.classList.remove("open");
  });

  render();
}
