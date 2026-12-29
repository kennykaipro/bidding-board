(function () {
  "use strict";
  var DATA = window.__BIDDING_DATA__ || null;
  if (!DATA || !DATA.items) DATA = { items: [] };

  var items = DATA.items || [];
  var provinces = ["广东", "浙江", "江苏", "山东"];
  var STAGE_ORDER = ["规划", "招标", "中标", "更正", "其他"];
  var PAGE_SIZE = 20;
  var KIND_ORDER = ["央企", "国企", "政府", "事业单位", "其他"];

  // 来源映射：key -> {name, kind}
  var srcMap = {};
  (DATA.sources || []).forEach(function (s) { srcMap[s.key] = s; });
  function srcName(key) { return (srcMap[key] && srcMap[key].name) || ""; }
  function srcKind(key) { return (srcMap[key] && srcMap[key].kind) || ""; }
  function kindGroup(k) {
    if (k === "央企") return "央企";
    if (k === "国企") return "国企";
    if (k === "政府" || k === "国家级") return "政府";
    if (k === "事业单位" || k === "教育") return "事业单位";
    return "其他";
  }

  // 关键词大类（与 sources_config.json keywords 一致；联网拉取成功会覆盖）
  var KEYWORD_GROUPS = [
    { group: "信息化类", words: ["信息化建设", "数字化", "数据平台", "智慧城市", "数字政府", "系统集成", "数字化转型", "政务云", "云计算", "大数据", "数据中心", "数据中台", "数据治理", "信创", "国产化替代", "软件平台", "软件开发", "业务系统", "管理系统", "信息化项目", "网络安全", "等保", "机房建设", "物联网", "工业互联网", "数字孪生", "一网统管", "城市大脑", "指挥中心", "调度中心", "综合布线"] },
    { group: "智能化类", words: ["智能化工程", "弱电智能化", "智慧园区", "智慧楼宇", "安防监控", "AI应用", "人工智能", "算力", "token", "智慧校园", "智慧医院", "智慧交通", "智慧文旅", "智慧社区", "智慧场馆", "智能楼宇", "楼宇自控", "视频监控", "门禁", "人脸识别", "智能安防", "大模型", "智能体", "机器学习", "深度学习", "机器人", "数字人", "边缘计算", "AIoT", "智慧停车", "智能照明"] },
    { group: "音视频类", words: ["音视频", "视频会议", "会议室改造", "音响扩声", "多媒体", "音频", "音响", "扩声", "会议", "舞台机械", "灯光", "投影", "视频", "LED", "显示", "声光电", "运维", "维保", "会议系统", "无纸化会议", "同声传译", "舞台灯光", "显示屏", "拼接屏", "小间距", "广播", "公共广播", "信息发布", "排队叫号", "录播", "演播室", "导览", "教学一体机", "智慧黑板", "电子班牌", "触控一体机", "调音台", "功放"] },
    { group: "场景", words: ["寺庙", "道观", "酒店", "科学馆", "科技馆", "博物馆", "美术馆", "三馆", "展厅", "音乐厅", "礼堂", "阶梯教室", "多功能厅", "报告厅", "会议室", "体育馆", "游泳馆", "文化馆", "图书馆", "档案馆", "规划馆", "展览馆", "纪念馆", "剧院", "演艺中心", "文化中心", "游客中心", "景区", "教堂", "清真寺", "政务大厅", "办事大厅", "商业综合体", "写字楼", "机场", "车站", "地铁"] }
  ];
  var CUSTOM_GROUP = { group: "自定义", words: [] };
  function allWords() {
    var out = [];
    KEYWORD_GROUPS.forEach(function (g) { out = out.concat(g.words); });
    out = out.concat(CUSTOM_GROUP.words);
    return out;
  }
  function allWordSet() {
    var s = {};
    allWords().forEach(function (w) { s[w] = 1; });
    return s;
  }

  var state = { prov: "all", stage: "all", src: "all", kind: "all", bid: "all", qual: "all", q: "", kws: [], page: 1 };
  var kwTab = KEYWORD_GROUPS.length ? KEYWORD_GROUPS[0].group : "";

  function stageClass(stage) {
    var map = { "规划": "stage-gh", "招标": "stage-tb", "中标": "stage-zb", "更正": "stage-fix", "其他": "stage-other" };
    return map[stage] || "stage-other";
  }
  function stageGroup(stage) {
    return STAGE_ORDER.indexOf(stage) >= 0 ? stage : "其他";
  }

  function renderStats() {
    document.getElementById("stTotal").textContent = items.length;
    var counts = {};
    provinces.forEach(function (p) { counts[p] = 0; });
    items.forEach(function (it) { if (counts[it.province] !== undefined) counts[it.province]++; });
    provinces.forEach(function (p) {
      var el = document.getElementById("st_" + p);
      if (el) el.textContent = counts[p];
    });
    document.getElementById("updated").textContent = DATA.generated_at || "";
  }

  function loadRegions() {
    var host = location.hostname.indexOf("github.io") >= 0 ? location.origin : "https://kennykaipro.github.io";
    fetch(host + "/bidding-board/sources_config.json").then(function (r) {
      if (!r.ok) throw new Error("bad");
      return r.json();
    }).then(function (cfg) {
      if (cfg && Array.isArray(cfg.regions) && cfg.regions.length) {
        provinces = cfg.regions.map(function (r) { return r.province; });
      }
      if (cfg && Array.isArray(cfg.keywords) && cfg.keywords.length) {
        var has = cfg.keywords.some(function (g) { return g && g.group && Array.isArray(g.words) && g.words.length; });
        if (has) {
          KEYWORD_GROUPS = cfg.keywords.filter(function (g) { return g && g.group && Array.isArray(g.words); });
          if (!KEYWORD_GROUPS.some(function (g) { return g.group === CUSTOM_GROUP.group; })) {
            // 保持自定义类独立
          }
          if (KEYWORD_GROUPS.length && KEYWORD_GROUPS.indexOf({}) < 0) {
            var cur = kwTab;
            var exists = KEYWORD_GROUPS.some(function (g) { return g.group === cur; });
            if (!exists) kwTab = KEYWORD_GROUPS[0].group;
          }
        }
      }
      buildProvinceUI();
      buildKeywordUI();
      renderStats();
      render();
    }).catch(function () {
      buildKeywordUI();
    });
  }

  function buildProvinceUI() {
    var g = document.querySelector('[aria-label="省份筛选"]');
    var oldChips = g.querySelectorAll('[data-prov]:not([data-prov="all"])');
    for (var i = 0; i < oldChips.length; i++) g.removeChild(oldChips[i]);
    provinces.forEach(function (p) {
      var b = document.createElement("button");
      b.className = "chip" + (state.prov === p ? " active" : "");
      b.setAttribute("data-prov", p);
      b.textContent = p;
      g.appendChild(b);
    });
    var stats = document.querySelector(".stats");
    var oldStats = stats.querySelectorAll(".provstat");
    for (var j = 0; j < oldStats.length; j++) stats.removeChild(oldStats[j]);
    provinces.forEach(function (p) {
      var d = document.createElement("div");
      d.className = "stat provstat";
      d.innerHTML = '<b id="st_' + p + '">0</b><span>' + esc(p) + '</span>';
      stats.appendChild(d);
    });
  }

  function renderSources() {
    var box = document.getElementById("srcGroup");
    if (!box) return;
    var oldDyn = box.querySelectorAll(".srcprov");
    for (var k = 0; k < oldDyn.length; k++) box.removeChild(oldDyn[k]);

    // 聚合来源：优先 sources 配置，fallback item 数据
    var seen = {};
    (DATA.sources || []).forEach(function (s) {
      seen[s.key] = { name: s.name, kind: s.kind || "" };
    });
    items.forEach(function (it) {
      if (!it.source || seen[it.source]) return;
      seen[it.source] = { name: it.source_name || it.source, kind: it.source_kind || "" };
    });

    var groups = {};
    Object.keys(seen).forEach(function (key) {
      var g = kindGroup(seen[key].kind);
      if (!groups[g]) groups[g] = [];
      groups[g].push(key);
    });

    var kinds = Object.keys(groups).sort(function (a, b) {
      var ai = KIND_ORDER.indexOf(a), bi = KIND_ORDER.indexOf(b);
      if (ai >= 0 && bi >= 0) return ai - bi;
      if (ai >= 0) return -1;
      if (bi >= 0) return 1;
      return a.localeCompare(b, "zh");
    });

    kinds.forEach(function (g) {
      var wrap = document.createElement("div");
      wrap.className = "srcprov";

      var head = document.createElement("button");
      head.type = "button";
      var defaultOpen = g === "央企" || g === "国企";
      head.className = "srcprov-head" + (defaultOpen ? " open" : "");
      head.innerHTML = esc(g) + ' <span class="num">' + groups[g].length + ' 个</span> <span class="arrow">▶</span>';

      var body = document.createElement("div");
      body.className = "srcprov-body";
      body.hidden = !defaultOpen;

      groups[g].sort(function (a, b) { return seen[a].name.localeCompare(seen[b].name, "zh"); });
      groups[g].forEach(function (key) {
        var b = document.createElement("button");
        b.type = "button";
        b.className = "chip" + (state.src === key ? " active" : "");
        b.setAttribute("data-src", key);
        b.textContent = seen[key].name;
        body.appendChild(b);
      });

      head.addEventListener("click", function () {
        var willOpen = body.hidden;
        body.hidden = !willOpen;
        head.classList.toggle("open", willOpen);
      });

      wrap.appendChild(head);
      wrap.appendChild(body);
      box.appendChild(wrap);
    });
  }

  // ---------- 关键词两级选择器 ----------
  function groupsForTab(tab) {
    var all = KEYWORD_GROUPS.concat([CUSTOM_GROUP]);
    for (var i = 0; i < all.length; i++) if (all[i].group === tab) return all[i];
    return all[0];
  }
  function tabWords(tab) {
    var g = groupsForTab(tab);
    return g ? (g.words || []) : [];
  }
  function setKwTab(tab) {
    kwTab = tab;
    var tabs = document.querySelectorAll(".kw-tab");
    for (var i = 0; i < tabs.length; i++) {
      tabs[i].classList.toggle("active", tabs[i].getAttribute("data-tab") === kwTab);
    }
    document.getElementById("kwBody").hidden = false;
    renderKwWords();
  }
  function buildKeywordUI() {
    // tabs
    var tabsEl = document.getElementById("kwTabs");
    tabsEl.innerHTML = "";
    var list = KEYWORD_GROUPS.concat(CUSTOM_GROUP.words.length ? [CUSTOM_GROUP] : []);
    list.forEach(function (g) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "kw-tab" + (g.group === kwTab ? " active" : "");
      b.setAttribute("data-tab", g.group);
      b.innerHTML = esc(g.group) + ' <span class="cnt">' + (g.words ? g.words.length : 0) + '</span>';
      b.addEventListener("click", function () { setKwTab(g.group); });
      tabsEl.appendChild(b);
    });
    if (!list.some(function (g) { return g.group === kwTab; })) {
      kwTab = list.length ? list[0].group : "";
    }
    renderKwWords();
    renderKwSel();
  }
  function renderKwWords() {
    var box = document.getElementById("kwWords");
    var hint = document.getElementById("kwHint");
    box.innerHTML = "";
    var q = document.getElementById("kwSearch").value.trim().toLowerCase();
    var set = {};
    state.kws.forEach(function (w) { set[w] = 1; });

    var words, sourceNote = false;
    if (q) {
      // 全局搜索候选
      words = [];
      KEYWORD_GROUPS.forEach(function (g) {
        (g.words || []).forEach(function (w) {
          if (w.toLowerCase().indexOf(q) >= 0) words.push(w);
        });
      });
      (CUSTOM_GROUP.words || []).forEach(function (w) {
        if (w.toLowerCase().indexOf(q) >= 0) words.push(w);
      });
      if (!words.length) {
        hint.textContent = "没有匹配的词，按回车把「" + document.getElementById("kwSearch").value.trim() + "」添加为自定义词";
        document.getElementById("kwAll").disabled = true;
        document.getElementById("kwNone").disabled = true;
        return;
      }
      hint.textContent = "匹配 " + words.length + " 个候选词，点击选中；也可按回车添加新词";
    } else {
      words = tabWords(kwTab);
      if (!words.length) {
        hint.textContent = "暂无词，可在上方输入新词后回车添加";
        document.getElementById("kwAll").disabled = true;
        document.getElementById("kwNone").disabled = true;
        return;
      }
      hint.textContent = groupsForTab(kwTab).group === "自定义" ? "自定义词" : "点击选择，可多选";
    }
    document.getElementById("kwAll").disabled = false;
    document.getElementById("kwNone").disabled = false;
    words.forEach(function (w) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "kw-word" + (set[w] ? " on" : "");
      b.textContent = w;
      b.addEventListener("click", function () { toggleKw(w); });
      box.appendChild(b);
    });
  }
  function toggleKw(w) {
    var i = state.kws.indexOf(w);
    if (i >= 0) state.kws.splice(i, 1);
    else state.kws.push(w);
    state.page = 1;
    renderKwWords();
    renderKwSel();
    render();
  }
  function renderKwSel() {
    var box = document.getElementById("kwSel");
    box.innerHTML = "";
    if (!state.kws.length) { box.hidden = true; return; }
    box.hidden = false;
    var label = document.createElement("span");
    label.className = "kw-sel-label";
    label.textContent = "已选 " + state.kws.length + " 个";
    box.appendChild(label);
    state.kws.forEach(function (w) {
      var c = document.createElement("span");
      c.className = "kw-sel-chip";
      c.innerHTML = esc(w) + '<span class="x" title="移除">×</span>';
      c.querySelector(".x").addEventListener("click", function () { toggleKw(w); });
      box.appendChild(c);
    });
  }

  function buildInsight() {
    // 热词
    var kw = {};
    items.forEach(function (it) {
      (it.matched_keywords || []).forEach(function (k) { kw[k] = (kw[k] || 0) + 1; });
    });
    var top = Object.keys(kw).map(function (k) { return { k: k, n: kw[k] }; })
      .sort(function (a, b) { return b.n - a.n; }).slice(0, 14);
    var heat = document.getElementById("heat");
    heat.innerHTML = "";
    if (!top.length) { heat.innerHTML = '<span style="color:var(--ink-2);font-size:12px">暂无关键词命中</span>'; }
    top.forEach(function (t) {
      var s = document.createElement("span");
      s.className = "hword";
      s.textContent = t.k;
      var n = document.createElement("span"); n.className = "n"; n.textContent = t.n;
      s.appendChild(n);
      s.addEventListener("click", function () {
        var wset = allWordSet();
        if (wset[t.k]) toggleKw(t.k);
        else {
          state.q = t.k;
          state.page = 1;
          document.getElementById("q").value = t.k;
          render();
        }
        markHeat();
      });
      heat.appendChild(s);
    });
    // 阶段分布
    var sc = {};
    items.forEach(function (it) { var g = stageGroup(it.stage); sc[g] = (sc[g] || 0) + 1; });
    var max = 1;
    STAGE_ORDER.forEach(function (s) { if ((sc[s] || 0) > max) max = sc[s]; });
    var sbars = document.getElementById("sbars");
    sbars.innerHTML = "";
    STAGE_ORDER.forEach(function (s, i) {
      var v = sc[s] || 0;
      var d = document.createElement("div"); d.className = "sbar";
      d.innerHTML = '<span>' + s + '</span><div class="bar"><span class="fill s' + i + '" style="width:' + Math.round(v / max * 100) + '%"></span></div><span class="n">' + v + '</span>';
      sbars.appendChild(d);
    });
    // 每日趋势
    var dc = {};
    items.forEach(function (it) {
      var dt = (it.date || "").slice(0, 10);
      if (dt) dc[dt] = (dc[dt] || 0) + 1;
    });
    var days = Object.keys(dc).sort();
    var cap = Math.min(days.length, 14);
    days = days.slice(-cap);
    var dmax = 1;
    days.forEach(function (d) { if (dc[d] > dmax) dmax = dc[d]; });
    var tbars = document.getElementById("tbars");
    tbars.innerHTML = "";
    days.forEach(function (d) {
      var v = dc[d];
      var bar = document.createElement("div"); bar.className = "tbar";
      bar.innerHTML = '<span class="cnt">' + v + '</span><span class="col" style="height:' + Math.max(6, Math.round(v / dmax * 100)) + '%"></span><span class="lb">' + d.slice(5) + '</span>';
      tbars.appendChild(bar);
    });
  }
  function markHeat() {
    document.querySelectorAll(".hword").forEach(function (h) {
      var w = h.childNodes[0] ? h.childNodes[0].textContent : "";
      h.classList.toggle("on", state.kws.indexOf(w) >= 0 || state.q === w);
    });
  }

  function esc(s) {
    return String(s == null ? "" : s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function highlight(title, q) {
    var t = esc(title);
    if (!q) return t;
    var safe = q.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    var re = new RegExp("(" + safe + ")", "gi");
    return t.replace(re, "<mark>$1</mark>");
  }

  function kwMatches(it) {
    if (!state.kws.length) return true;
    var mk = it.matched_keywords || [];
    var t = (it.title || "").toLowerCase();
    for (var i = 0; i < state.kws.length; i++) {
      var w = state.kws[i];
      if (mk.indexOf(w) >= 0) return true;
      if (w && t.indexOf(w.toLowerCase()) >= 0) return true;
    }
    return false;
  }

  function filtered() {
    var q = state.q.trim().toLowerCase();
    return items.filter(function (it) {
      if (state.prov !== "all" && it.province !== state.prov) return false;
      if (state.src !== "all" && it.source !== state.src) return false;
      if (state.stage !== "all" && stageGroup(it.stage) !== state.stage) return false;
      if (state.kind !== "all" && kindOf(it) !== state.kind) return false;
      if (state.bid !== "all" && (it.bid_method || "") !== state.bid) return false;
      if (state.qual !== "all" && (it.qual_ok || "") !== state.qual) return false;
      if (!kwMatches(it)) return false;
      if (q && it.title.toLowerCase().indexOf(q) === -1) return false;
      return true;
    });
  }

  function pageNums(cur, total) {
    var nums = [];
    var win = 5;
    var start = Math.max(1, cur - Math.floor(win / 2));
    var end = Math.min(total, cur + Math.floor(win / 2));
    if (start > 1) nums.push(1);
    if (start > 2) nums.push("...");
    for (var i = start; i <= end; i++) nums.push(i);
    if (end < total - 1) nums.push("...");
    if (end < total) nums.push(total);
    return nums;
  }

  function renderPager(total) {
    var box = document.getElementById("pager");
    if (!box) return;
    var totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
    box.innerHTML = "";
    if (totalPages <= 1) return;
    var info = document.createElement("span");
    info.className = "pager-info";
    info.textContent = "第 " + state.page + " / " + totalPages + " 页";
    box.appendChild(info);

    var prev = document.createElement("button");
    prev.type = "button";
    prev.className = "pager-btn";
    prev.textContent = "上一页";
    prev.disabled = state.page <= 1;
    prev.addEventListener("click", function () {
      if (state.page > 1) { state.page--; render(); }
    });
    box.appendChild(prev);

    pageNums(state.page, totalPages).forEach(function (n) {
      if (n === "...") {
        var dot = document.createElement("span");
        dot.className = "pager-dot";
        dot.textContent = "…";
        box.appendChild(dot);
        return;
      }
      var b = document.createElement("button");
      b.type = "button";
      b.className = "pager-btn" + (n === state.page ? " on" : "");
      b.textContent = n;
      if (n === state.page) {
        b.setAttribute("aria-current", "page");
      } else {
        b.addEventListener("click", function () {
          state.page = n;
          render();
        });
      }
      box.appendChild(b);
    });

    var next = document.createElement("button");
    next.type = "button";
    next.className = "pager-btn";
    next.textContent = "下一页";
    next.disabled = state.page >= totalPages;
    next.addEventListener("click", function () {
      if (state.page < totalPages) { state.page++; render(); }
    });
    box.appendChild(next);
  }

  var ZB_METHOD_MAP = {
    "1": "公开招标", "2": "邀请招标", "3": "竞争性磋商", "4": "竞争性谈判",
    "5": "询价", "6": "单一来源", "7": "谈判采购", "8": "询比采购",
    "9": "询价采购", "10": "比选", "11": "竞价", "12": "公开比选",
    "13": "框架协议", "14": "电子竞价", "15": "竞争性磋商采购"
  };
  function methodText(it) {
    var d = it.detail || {};
    if (d.method) return d.method;
    var zm = it.zb_method || it.method || "";
    if (ZB_METHOD_MAP[zm]) return ZB_METHOD_MAP[zm];
    return zm;
  }
  // 详情摘要：把 detail 里的关键字段渲染成可读信息块
  function detailMeta(it) {
    var d = it.detail || {};
    var rows = [];
    function row(label, val) {
      if (val === undefined || val === null || val === "") return;
      rows.push('<div class="drow"><span class="dlab">' + label + '</span><span class="dval">' + esc(val) + '</span></div>');
    }
    row("项目编号", d.project_no || it.project_no);
    var m = methodText(it);
    if (m) row("招标方式", m);
    row("招标人", d.buyer || d.caiGouRen);
    row("成交人", d.winner);
    row("截止时间", d.deadline || it.end_date);
    row("开始时间", d.start_time);
    row("联系人", d.contact || d.linkMan);
    row("电话", d.phone || d.mobile);
    row("终止原因", d.reason);
    return rows.length ? '<div class="dmeta">' + rows.join("") + '</div>' : "";
  }
  // 详情正文区：预览 + 展开完整内容
  function detailBody(it) {
    var d = it.detail || {};
    var content = d.content || "";
    var extra = [];
    if (d.requirement) extra.push('<h4>资格要求</h4><div class="dsec">' + esc(d.requirement) + '</div>');
    if (it.qual_text && !d.requirement) extra.push('<h4>资格要求（正文提取）</h4><div class="dsec">' + esc(it.qual_text) + '</div>');
    if (d.cand_text) extra.push('<h4>候选供应商</h4><div class="dsec">' + esc(d.cand_text) + '</div>');
    var full = '<div class="dfull">' + (content ? '<div class="dsec">' + esc(content) + '</div>' : "") + extra.join("") + '</div>';
    if (!content && !extra.length) return "";
    var preview = content.length > 220 ? content.slice(0, 220) + "…" : content;
    var hasFull = content.length > 220 || extra.length;
    var btnLabel = content.length > 220 ? "展开完整内容" : "查看详情";
    var btn = hasFull
      ? '<button type="button" class="dbtn" data-act="toggle" data-open="' + esc(btnLabel) + '">' + btnLabel + '</button>'
      : "";
    return '<div class="dbody">' +
      '<div class="dpreview">' + esc(preview) + '</div>' +
      (hasFull ? '<div class="dfold" hidden>' + full + '</div>' : "") +
      btn + '</div>';
  }
  function detailHTML(it) {
    if (!it.detail && !it.qual_text) return "";
    var meta = detailMeta(it);
    var body = detailBody(it);
    if (!meta && !body) return "";
    return '<div class="detail">' + meta + body + '</div>';
  }

  function render() {
    var shown = filtered();
    var totalPages = Math.max(1, Math.ceil(shown.length / PAGE_SIZE));
    if (state.page > totalPages) state.page = totalPages;
    if (state.page < 1) state.page = 1;

    document.getElementById("shown").textContent = shown.length;
    document.getElementById("empty").hidden = shown.length !== 0;
    var list = document.getElementById("list");
    list.innerHTML = "";

    var start = (state.page - 1) * PAGE_SIZE;
    var pageItems = shown.slice(start, start + PAGE_SIZE);
    pageItems.forEach(function (it) {
      var el = document.createElement("article");
      el.className = "item";
      var tags = [];
      tags.push('<span class="tag src">' + esc(srcName(it.source) || it.source_name || it.source) + '</span>');
      tags.push('<span class="tag prov">' + esc(it.province || "其他") + '</span>');
      tags.push('<span class="tag ' + stageClass(it.stage) + '">' + esc(stageGroup(it.stage)) + '</span>');
      if (it.is_new) tags.push('<span class="tag new">新</span>');
      if (it.bid_method) tags.push('<span class="tag bid">' + esc(it.bid_method) + '</span>');
      if (it.qual_ok === "ok") tags.push('<span class="tag qok">雅乐可投</span>');
      else if (it.qual_ok === "risk") tags.push('<span class="tag qrisk">资质需核对</span>');
      else if (it.qual_ok === "no") tags.push('<span class="tag qno">门槛不符</span>');
      (it.matched_keywords || []).slice(0, 4).forEach(function (k) {
        tags.push('<span class="tag kw">' + esc(k) + '</span>');
      });
      el.innerHTML =
        '<div class="left"><span class="date">' + esc(it.date) + '</span><span class="tags">' + tags.join("") + '</span></div>' +
        '<div class="main"><h3><a href="' + esc(it.url) + '" target="_blank" rel="noopener noreferrer">' + highlight(it.title, state.q) + '</a></h3>' +
        detailHTML(it) + '</div>';
      var btn = el.querySelector(".dbtn[data-act='toggle']");
      if (btn) {
        btn.addEventListener("click", function () {
          var fold = el.querySelector(".dfold");
          if (!fold) return;
          var hidden = fold.hasAttribute("hidden");
          if (hidden) {
            fold.removeAttribute("hidden");
            btn.textContent = "收起详情";
          } else {
            fold.setAttribute("hidden", "");
            btn.textContent = btn.getAttribute("data-open") || "查看详情";
          }
        });
      }
      list.appendChild(el);
    });

    renderPager(shown.length);
  }

  renderSources();
  document.querySelector(".filters").addEventListener("click", function (ev) {
    var chip = ev.target.closest(".chip");
    if (!chip) return;
    var groupEl = chip.closest(".group");
    var group = groupEl ? groupEl.getAttribute("aria-label") : "";
    var GROUP_KEY = { "省份筛选": "prov", "来源筛选": "src", "单位类型筛选": "kind", "阶段筛选": "stage", "招标要求筛选": "bid", "资质匹配筛选": "qual" };
    var key = GROUP_KEY[group] || "stage";
    document.querySelectorAll(".filters .chip").forEach(function (c) {
      if (c.closest(".group") === groupEl) c.classList.remove("active");
    });
    chip.classList.add("active");
    state[key] = chip.getAttribute("data-" + key);
    state.page = 1;
    render();
  });

  var debounceTimer = null;
  document.getElementById("q").addEventListener("input", function () {
    state.q = this.value;
    markHeat();
    clearTimeout(debounceTimer);
    debounceTimer = setTimeout(function () {
      state.page = 1;
      render();
    }, 300);
  });

  // 关键词选择器事件
  document.getElementById("kwSearch").addEventListener("input", function () {
    document.getElementById("kwBody").hidden = false;
    renderKwWords();
  });
  document.getElementById("kwSearch").addEventListener("keydown", function (ev) {
    if (ev.key !== "Enter") return;
    var v = this.value.trim();
    if (!v) return;
    var set = allWordSet();
    if (!set[v]) {
      CUSTOM_GROUP.words.push(v);
    }
    if (state.kws.indexOf(v) < 0) state.kws.push(v);
    this.value = "";
    state.page = 1;
    buildKeywordUI();
    renderKwSel();
    render();
  });
  document.getElementById("kwAll").addEventListener("click", function () {
    var ws = tabWords(kwTab);
    ws.forEach(function (w) { if (state.kws.indexOf(w) < 0) state.kws.push(w); });
    state.page = 1;
    renderKwWords();
    renderKwSel();
    render();
  });
  document.getElementById("kwNone").addEventListener("click", function () {
    var ws = {};
    tabWords(kwTab).forEach(function (w) { ws[w] = 1; });
    state.kws = state.kws.filter(function (w) { return !ws[w]; });
    state.page = 1;
    renderKwWords();
    renderKwSel();
    render();
  });
  document.getElementById("kwClear").addEventListener("click", function () {
    state.kws = [];
    state.page = 1;
    renderKwWords();
    renderKwSel();
    render();
  });

  renderStats();
  buildInsight();
  buildKeywordUI();
  render();
  loadRegions();
})();
