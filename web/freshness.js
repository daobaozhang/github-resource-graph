/*!
 * 数据收录时间线组件（两个平台共用，各调各的接口）
 *
 * 形态：一个紧凑的内联胶囊，插入到页面顶栏「搜索框左侧」，
 *       不单独占一行，不打断顶栏布局。
 *
 * 用途：一眼看出「采集到底有没有在跑」。
 * 背景：容器 healthy、接口 200、日志无错，都不能证明采集正常；
 *       唯有「最近入库时间」能。GitHub 曾静默停采 2 天而无任何提示。
 *
 * 用法：<script src="/freshness.js" data-platform="github"></script>
 *       data-platform = "github" | "hot"
 */
(function () {
  "use strict";

  var script = document.currentScript;
  var platform = (script && script.getAttribute("data-platform")) || "hot";
  var apiPath = platform === "github" ? "/api/freshness/github" : "/api/freshness/hot";
  var title = platform === "github" ? "GitHub" : "热点";

  // 阈值（分钟）：判定数据是否还在更新
  var OK_MIN = 30;
  var WARN_MIN = 360;

  var COLORS = { ok: "#22c55e", warn: "#f59e0b", bad: "#ef4444", dead: "#6b7280" };
  var LABELS = { ok: "正常", warn: "迟缓", bad: "断更", dead: "无数据" };

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c];
    });
  }

  function minutesAgo(iso) {
    if (!iso) return null;
    var t = new Date(iso);
    if (isNaN(t.getTime())) return null;
    return (Date.now() - t.getTime()) / 60000;
  }

  function humanAgo(min) {
    if (min == null) return "无数据";
    if (min < 1) return "刚刚";
    if (min < 60) return Math.floor(min) + "分钟前";
    var h = min / 60;
    if (h < 24) return (h < 10 ? h.toFixed(1) : Math.round(h)) + "小时前";
    var d = h / 24;
    return (d < 10 ? d.toFixed(1) : Math.round(d)) + "天前";
  }

  function level(min) {
    if (min == null) return "dead";
    if (min <= OK_MIN) return "ok";
    if (min <= WARN_MIN) return "warn";
    return "bad";
  }

  // 迷你时间线：把近 window 小时压成 12 根细柱（每根 = window/12 小时）
  function miniBars(d, color) {
    var hourly = d.hourly || [];
    var win = d.window_hours || 24;
    var byHour = {};
    hourly.forEach(function (h) { byHour[h.hour] = h.items; });

    var now = new Date();
    now.setMinutes(0, 0, 0);
    var seq = [];
    for (var k = win - 1; k >= 0; k--) {
      var t = new Date(now.getTime() - k * 3600000);
      var mm = String(t.getMonth() + 1).padStart(2, "0");
      var dd = String(t.getDate()).padStart(2, "0");
      var hh = String(t.getHours()).padStart(2, "0");
      seq.push(byHour[mm + "-" + dd + " " + hh + ":00"] || 0);
    }

    // 压成等宽分组
    var groups = 12;
    var per = Math.max(1, Math.ceil(seq.length / groups));
    var buckets = [];
    for (var i = 0; i < seq.length; i += per) {
      var sum = 0;
      for (var j = i; j < Math.min(i + per, seq.length); j++) sum += seq[j];
      buckets.push(sum);
    }
    var max = Math.max.apply(null, buckets.concat([1]));

    return '<span class="fr-spark">' + buckets.map(function (v) {
      var h = v === 0 ? 3 : Math.max(5, Math.round((v / max) * 100));
      var c = v === 0 ? "#39424f" : color;
      return '<i style="height:' + h + '%;background:' + c + '"></i>';
    }).join("") + "</span>";
  }

  function buildHTML(d) {
    var min = minutesAgo(d.last_item_at);
    var lv = level(min);
    var color = COLORS[lv];

    var tip = title + "收录 · " + LABELS[lv] + " · " + humanAgo(min) +
      " · 今日 +" + (d.today_items || 0) + " 条";

    return '<span class="fr-dot" style="background:' + color + '"></span>' +
      '<span class="fr-name">' + esc(title) + "</span>" +
      '<span class="fr-ago" style="color:' + color + '">' + esc(humanAgo(min)) + "</span>" +
      miniBars(d, color) +
      '<span class="fr-today">+' + (d.today_items || 0) + "</span>" +
      '<em class="fr-tip">' + esc(tip) + "</em>";
  }

  function refresh(el) {
    fetch(apiPath, { cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : Promise.reject(r.status); })
      .then(function (d) {
        el.innerHTML = buildHTML(d);
        el.setAttribute("data-ready", "1");
      })
      .catch(function () {
        el.innerHTML = '<span class="fr-dot" style="background:#6b7280"></span>' +
          '<span class="fr-name">' + esc(title) + "</span>" +
          '<span class="fr-ago" style="color:#6b7280">—</span>';
      });
  }

  function mount() {
    var el = document.createElement("div");
    el.id = "freshness-" + platform;
    el.className = "fr-pill";
    el.setAttribute("role", "status");

    // 挂载优先级：
    // 1) GitHub 顶栏有搜索框 → 插到搜索框左侧
    // 2) 热点页 #hdrRight（AEGIS-COMMAND 头右侧按钮组）→ 追加到最右
    // 3) 兜底：主导航 / topbar / header 末尾
    var placed = false;
    var q = document.querySelector(".topbar .qwrap") ||
            document.querySelector(".topbar input#q");
    if (q && q.parentNode) {
      q.parentNode.insertBefore(el, q);
      placed = true;
    }
    if (!placed) {
      var right = document.getElementById("hdrRight");
      if (right) {
        right.appendChild(el);
        placed = true;
      }
    }
    if (!placed) {
      var nav = document.querySelector('nav[aria-label="主导航"]') ||
                document.querySelector(".topbar") ||
                document.querySelector("header");
      if (nav) {
        el.style.marginLeft = "auto";
        nav.appendChild(el);
      } else {
        document.body.insertBefore(el, document.body.firstChild);
      }
    }

    refresh(el);
    setInterval(function () { refresh(el); }, 60000);
  }

  // ---- 样式：紧凑胶囊，贴合顶栏，不单独占一行 ----
  var css = ''
    + '.fr-pill{display:inline-flex;align-items:center;gap:6px;padding:4px 9px;'
    + 'border:1px solid #263048;border-radius:999px;background:#111a28;'
    + "font:11px/1 'Segoe UI',system-ui,-apple-system,sans-serif;color:#93a0b8;"
    + 'white-space:nowrap;flex:none;position:relative;height:26px}'
    + '.fr-pill .fr-dot{width:7px;height:7px;border-radius:50%;flex:none;'
    + 'box-shadow:0 0 0 3px rgba(255,255,255,.05)}'
    + '.fr-pill .fr-name{color:#c7d2e2;font-weight:600}'
    + '.fr-pill .fr-ago{font-weight:600}'
    + '.fr-pill .fr-today{color:#7b8798;font-variant-numeric:tabular-nums}'
    + '.fr-pill .fr-spark{display:inline-flex;align-items:flex-end;gap:1px;'
    + 'height:14px;width:44px;flex:none}'
    + '.fr-pill .fr-spark i{flex:1;min-width:1px;border-radius:1px 1px 0 0;opacity:.9}'
    + '.fr-pill .fr-tip{position:absolute;left:0;top:calc(100% + 6px);display:none;'
    + 'font-style:normal;background:#182234;border:1px solid #2d3a52;border-radius:6px;'
    + 'padding:5px 9px;color:#c7d2e2;font-size:11px;z-index:9999;white-space:nowrap;'
    + 'box-shadow:0 4px 14px rgba(0,0,0,.45)}'
    + '.fr-pill:hover .fr-tip{display:block}';

  var style = document.createElement("style");
  style.textContent = css;
  document.head.appendChild(style);

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mount);
  } else {
    mount();
  }
})();
