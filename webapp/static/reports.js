// 报告库筛选：类型 chips + 关键词搜索（无依赖，直接操作 DOM）
(function () {
  var chips = document.querySelectorAll("#type-chips .chip");
  var search = document.getElementById("search");
  var rows = Array.prototype.slice.call(
    document.querySelectorAll("#report-table tbody tr[data-type]")
  );
  if (!rows.length) return;

  var activeType = "";
  function apply() {
    var q = (search.value || "").trim().toLowerCase();
    rows.forEach(function (tr) {
      var okType = !activeType || tr.dataset.type === activeType;
      var okText = !q || tr.dataset.search.toLowerCase().indexOf(q) !== -1;
      tr.style.display = okType && okText ? "" : "none";
    });
  }

  chips.forEach(function (chip) {
    chip.addEventListener("click", function () {
      chips.forEach(function (c) { c.classList.remove("active"); });
      chip.classList.add("active");
      activeType = chip.dataset.type;
      apply();
    });
  });
  search.addEventListener("input", apply);
})();
