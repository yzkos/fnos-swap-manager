/* SwapManager UI logic */
(function () {
  "use strict";

  var BASE = window.location.pathname.replace(/index\.cgi.*$/, "index.cgi/");

  function $(id) { return document.getElementById(id); }

  var el = {
    statePill: $("statePill"), memBar: $("memBar"), memUsed: $("memUsed"), memTotal: $("memTotal"),
    swapBar: $("swapBar"), swapUsed: $("swapUsed"), swapTotal: $("swapTotal"),
    swappiness: $("swappiness"), privState: $("privState"), diskAvail: $("diskAvail"),
    swapList: $("swapList"), sizeInput: $("sizeInput"), pathInput: $("pathInput"),
    autoBox: $("autoBox"), btnEnable: $("btnEnable"), btnDisable: $("btnDisable"),
    btnRefresh: $("btnRefresh"), log: $("log"), actionHint: $("actionHint")
  };

  var busy = false;

  function fmtKB(v) {
    v = Number(v) || 0;
    if (v >= 1048576) return (v / 1048576).toFixed(2) + " GB";
    if (v >= 1024) return (v / 1024).toFixed(0) + " MB";
    return v + " KB";
  }

  function log(msg, isError) {
    var line = "[" + new Date().toLocaleTimeString() + "] " + msg;
    el.log.textContent = line + "\n" + el.log.textContent;
    if (isError) el.log.classList.add("error"); else el.log.classList.remove("error");
  }

  function setState(state, text) {
    el.statePill.className = "state-pill " + state;
    el.statePill.textContent = text;
  }

  function setBusy(on) {
    busy = on;
    el.btnEnable.disabled = on;
    el.btnDisable.disabled = on;
  }

  function fetchJSON(name) {
    return fetch(BASE + name, { headers: { "Accept": "application/json" } })
      .then(function (r) { return r.json(); });
  }

  function postJSON(name, payload) {
    return fetch(BASE + name, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    }).then(function (r) { return r.json(); });
  }

  function render(s) {
    if (!s || !s.ok) {
      setState("err", "无法连接");
      if (s && s.error) log("错误: " + s.error, true);
      return;
    }

    setState(s.our_active ? "on" : "off", s.our_active ? "Swap 运行中" : "Swap 未启用");

    var memUsedKB = Math.max(0, s.total_mem_kb - s.avail_mem_kb);
    var memPct = s.total_mem_kb ? Math.min(100, (memUsedKB / s.total_mem_kb) * 100) : 0;
    el.memBar.style.width = memPct + "%";
    el.memUsed.textContent = "已用 " + fmtKB(memUsedKB);
    el.memTotal.textContent = "共 " + fmtKB(s.total_mem_kb);

    var swapPct = s.total_swap_kb ? Math.min(100, (s.used_swap_kb / s.total_swap_kb) * 100) : 0;
    el.swapBar.style.width = swapPct + "%";
    el.swapUsed.textContent = "已用 " + fmtKB(s.used_swap_kb);
    el.swapTotal.textContent = "共 " + fmtKB(s.total_swap_kb);

    el.swappiness.textContent = s.swappiness;
    el.privState.textContent = s.root ? "root（可操作）" : "无 root 权限（操作将失败）";
    el.diskAvail.textContent = fmtKB(s.disk_avail_kb);

    if (!busy) {
      el.sizeInput.value = s.config.size_mb;
      el.pathInput.value = s.config.path;
      el.autoBox.checked = !!s.config.auto_enable;
    }

    var list = s.swaps || [];
    el.swapList.innerHTML = "";
    if (!list.length) {
      var empty = document.createElement("div");
      empty.className = "swap-item";
      empty.textContent = "当前没有启用的 swap";
      empty.style.background = "#f3f4f6";
      empty.style.color = "var(--muted)";
      el.swapList.appendChild(empty);
    }
    list.forEach(function (it) {
      var item = document.createElement("div");
      item.className = "swap-item";
      var name = document.createElement("div");
      name.className = "code";
      name.textContent = it.name + " [" + it.type + "]";
      var right = document.createElement("div");
      right.className = "ok";
      right.textContent = fmtKB(it.size_kb) + " · 已用 " + fmtKB(it.used_kb);
      item.appendChild(name);
      item.appendChild(right);
      el.swapList.appendChild(item);
    });
  }

  function refresh() {
    return fetchJSON("api/status").then(render).catch(function (e) {
      setState("err", "加载失败");
      log("状态获取失败: " + e.message, true);
    });
  }

  function postAction(name, payload, verb) {
    setBusy(true);
    log("→ " + verb);
    return postJSON(name, payload)
      .then(function (r) {
        if (r.ok) {
          log("✓ " + (r.message || "成功"));
          if (name.indexOf("enable") >= 0) {
            el.actionHint.textContent = "已创建并启用。如果存储空间不足的话，可以更新前关闭，更新后打开，这个不是必须的。";
          } else {
            el.actionHint.textContent = "已关闭并释放空间。更新完成后回到这里点击「开启 / 更新 Swap」即可恢复（非必须，空间不足时才需要）。";
          }
        } else {
          log("✗ " + (r.error || "操作失败"), true);
        }
        setBusy(false);
        return refresh();
      })
      .catch(function (e) {
        log("✗ 请求失败: " + e.message, true);
        setBusy(false);
      });
  }

  document.querySelectorAll(".presets .btn").forEach(function (b) {
    b.addEventListener("click", function () { el.sizeInput.value = b.dataset.size; });
  });

  el.btnEnable.addEventListener("click", function () {
    var size = parseInt(el.sizeInput.value, 10);
    if (!(size >= 64 && size <= 524288)) {
      log("✗ 大小必须在 64 ~ 524288 MB 之间", true);
      return;
    }
    var path = el.pathInput.value.trim();
    if (!/^\/[A-Za-z0-9_.\-/]+$/.test(path) || path.indexOf("..") >= 0) {
      log("✗ 路径不合法：需以 / 开头，仅允许字母、数字、_ . - /", true);
      return;
    }
    postAction("api/enable", { size_mb: size, path: path, auto_enable: !!el.autoBox.checked }, "开启 / 更新 Swap");
  });

el.btnDisable.addEventListener("click", function () {
    var path = el.pathInput.value.trim() || "/swapfile";
    if (!window.confirm("确认关闭并删除 Swap？\n\n将执行：\n1. 停用 " + path + "（如正在使用）\n2. 删除该 swap 文件\n3. 移除开机自启配置\n\n如果存储空间不足的话，可以更新前关闭，更新后打开，这个不是必须的。")) return;
    postAction("api/disable", { path: path }, "关闭并删除 Swap");
  });

  el.btnRefresh.addEventListener("click", function () { refresh(); });

  setInterval(function () { if (!busy) refresh(); }, 5000);
  refresh();
})();