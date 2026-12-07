/* SwapManager UI logic */
(function () {
  "use strict";

  // Unified gateway serves the app at /app/SwapManager; API routes share that
  // prefix. Resolve it from <base href> so it is independent of whether the
  // iframe URL ends with a slash. BASE keeps a trailing slash so that
  // "api/status" appends correctly.
  var BASE = (function () {
    var base = document.querySelector("base");
    var href = base && base.getAttribute("href") ? base.getAttribute("href") : "/app/SwapManager/";
    try { href = new URL(href, window.location.href).pathname; } catch (e) {}
    if (!/\/$/.test(href)) href += "/";
    return href;
  })();

  function $(id) { return document.getElementById(id); }

  var el = {
    statePill: $("statePill"), memBar: $("memBar"), memUsed: $("memUsed"), memTotal: $("memTotal"),
    swapBar: $("swapBar"), swapUsed: $("swapUsed"), swapTotal: $("swapTotal"),
    swappiness: $("swappiness"), privState: $("privState"), diskAvail: $("diskAvail"),
    swapList: $("swapList"), sizeInput: $("sizeInput"), sizeHint: $("sizeHint"),
    autoBox: $("autoBox"), btnEnable: $("btnEnable"), btnDisable: $("btnDisable"),
    btnRefresh: $("btnRefresh"), log: $("log"), actionHint: $("actionHint")
  };

  var busy = false;
  var maxSizeMb = 0;

  // Operation log is persisted so it survives page reload / reopening the app.
  var LOG_KEY = "swapmanager.operationLog";
  var LOG_MAX = 200;

  function loadLog() {
    try {
      var saved = window.localStorage.getItem(LOG_KEY);
      if (saved) el.log.textContent = saved;
    } catch (e) { /* storage may be unavailable in private mode */ }
  }

  function saveLog() {
    try {
      var text = el.log.textContent || "";
      if (text.length > LOG_MAX * 120) {
        var lines = text.split("\n").slice(0, LOG_MAX);
        text = lines.join("\n");
        el.log.textContent = text;
      }
      window.localStorage.setItem(LOG_KEY, text);
    } catch (e) { /* ignore quota / disabled storage */ }
  }

  function fmtKB(v) {
    v = Number(v) || 0;
    if (v >= 1048576) return (v / 1048576).toFixed(2) + " GB";
    if (v >= 1024) return (v / 1024).toFixed(0) + " MB";
    return v + " KB";
  }

  function log(msg, isError) {
    var d = new Date();
    var stamp = d.getFullYear() + "-" + ("0" + (d.getMonth() + 1)).slice(-2) +
      "-" + ("0" + d.getDate()).slice(-2) + " " + d.toLocaleTimeString();
    var line = "[" + stamp + "] " + msg;
    el.log.textContent = line + "\n" + el.log.textContent;
    if (isError) el.log.classList.add("error"); else el.log.classList.remove("error");
    saveLog();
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
    el.privState.textContent = "package 用户（助手代理）";
    el.diskAvail.textContent = fmtKB(s.disk_avail_kb);

    if (!busy) {
      el.sizeInput.value = s.config.size_mb;
      el.autoBox.checked = !!s.config.auto_enable;
    }

    // Never offer a size the filesystem cannot hold (the server and the root
    // helper enforce the same limit; this is just the visible feedback).
    maxSizeMb = Math.max(0, Number(s.config.max_size_mb) || 0);
    el.sizeInput.max = String(Math.max(64, Math.min(524288, maxSizeMb || 524288)));
    if (maxSizeMb >= 64) {
      el.sizeHint.textContent = "当前最多可设置 " + maxSizeMb + " MB（会为系统保留 " +
        s.config.reserve_mb + " MB 可用空间）";
    } else {
      el.sizeHint.textContent = "磁盘剩余空间不足：至少需要 64 MB，并且要为系统保留 " +
        s.config.reserve_mb + " MB，请先清理空间。";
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
    if (maxSizeMb > 0 && size > maxSizeMb) {
      log("✗ 空间不足：本机当前最多可设置 " + maxSizeMb + " MB，请调小后再试", true);
      return;
    }
    // Only size and the auto-enable flag are sent. The swap file location is a
    // fixed constant on the server side and is not part of the API at all.
    postAction("api/enable", { size_mb: size, auto_enable: !!el.autoBox.checked }, "开启 / 更新 Swap");
  });

  el.btnDisable.addEventListener("click", function () {
    if (!window.confirm("确认关闭并删除 Swap？\n\n将执行：\n1. 停用 /swapfile（如正在使用）\n2. 删除 /swapfile 文件\n3. 移除开机自启配置\n\n如果存储空间不足的话，可以更新前关闭，更新后打开，这个不是必须的。")) return;
    postAction("api/disable", {}, "关闭并删除 Swap");
  });

  el.btnRefresh.addEventListener("click", function () { refresh(); });

  loadLog();
  setInterval(function () { if (!busy) refresh(); }, 5000);
  refresh();
})();