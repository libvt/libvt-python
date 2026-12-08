/**
 * Interactive searchable libvt examples player.
 * Progressive enhancement with async split-JSON loading, variant switching,
 * polymorphic views (terminal/diff/bytes/events), and gp-sphinx SPA navigation.
 */
(function () {
  "use strict";

  if (typeof window.__vtInitPlayers === "function") {
    window.__vtInitPlayers();
    return;
  }

  var PREVIEW_KEY = "libvt-docs.player-preview-hidden";
  var STEP_INTERVAL_MS = 1850;
  var controllers = new WeakMap();
  var activePlayers = new Set();
  var payloadCache = new Map();
  var inflightFetches = new Map();

  function prefersReducedMotion() {
    return (
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches
    );
  }

  function supportsHover() {
    return (
      typeof window.matchMedia === "function" &&
      window.matchMedia("(hover: hover)").matches
    );
  }

  function clearPendingExample() {
    document.documentElement.removeAttribute("data-vt-example-pending");
    if (window.__vtPendingTimer) {
      clearTimeout(window.__vtPendingTimer);
      window.__vtPendingTimer = null;
    }
  }

  function isCoarsePointer() {
    return (
      typeof window.matchMedia === "function" &&
      window.matchMedia("(pointer: coarse)").matches
    );
  }

  function isSheetMode() {
    return (
      typeof window.matchMedia === "function" &&
      window.matchMedia(
        "(max-width: 34rem), (max-height: 32rem) and (orientation: landscape)",
      ).matches
    );
  }

  function resolveItemUrl(storeBase, relUrl) {
    var base = String(storeBase || "_vt_examples").replace(/\/+$/, "");
    var rel = String(relUrl || "").replace(/^\/+/, "");
    return new URL(base + "/" + rel, window.location.href).href;
  }

  function prefetchUrl(absUrl) {
    if (!absUrl || payloadCache.has(absUrl) || inflightFetches.has(absUrl)) {
      return;
    }
    var req = window
      .fetch(absUrl, { credentials: "same-origin" })
      .then(function (resp) {
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        return resp.json();
      })
      .then(function (data) {
        payloadCache.set(absUrl, data);
        return data;
      })
      .catch(function () {
        return null;
      })
      .finally(function () {
        inflightFetches.delete(absUrl);
      });
    inflightFetches.set(absUrl, req);
  }

  function fetchPayload(absUrl, abortSignal) {
    if (payloadCache.has(absUrl)) {
      return Promise.resolve(payloadCache.get(absUrl));
    }
    if (inflightFetches.has(absUrl)) {
      return inflightFetches.get(absUrl);
    }
    var req = window
      .fetch(absUrl, { credentials: "same-origin", signal: abortSignal })
      .then(function (resp) {
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        return resp.json();
      })
      .then(function (data) {
        payloadCache.set(absUrl, data);
        return data;
      })
      .finally(function () {
        inflightFetches.delete(absUrl);
      });
    inflightFetches.set(absUrl, req);
    return req;
  }

  function spanInspectSet(inspectSpans) {
    var map = new Map();
    if (!Array.isArray(inspectSpans)) return map;
    inspectSpans.forEach(function (span) {
      if (!Array.isArray(span) || span.length !== 3) return;
      var r = span[0];
      var s = span[1];
      var e = span[2];
      var cols = map.get(r);
      if (!cols) {
        cols = new Set();
        map.set(r, cols);
      }
      for (var c = s; c < e; c += 1) {
        cols.add(c);
      }
    });
    return map;
  }

  function createCellNode(text, css, clsList, href) {
    var el = document.createElement(href ? "a" : "span");
    el.className = clsList.length ? "vt-cell " + clsList.join(" ") : "vt-cell";
    if (css) {
      el.setAttribute("style", css);
      if (css.indexOf("--vt-ul-color") === -1 && el.style.textDecorationColor) {
        el.style.setProperty("--vt-ul-color", el.style.textDecorationColor);
      }
    }
    el.textContent = text;
    if (href) {
      el.setAttribute("href", href);
      el.setAttribute("target", "_blank");
      el.setAttribute("rel", "noopener noreferrer");
      el.setAttribute("title", href);
    }
    return el;
  }

  function buildTerminalGridDom(view, styles, links, gfxMode) {
    var activeMode = gfxMode || "both";
    var gridEl = document.createElement("div");
    gridEl.className = "vt-term__grid";
    gridEl.style.setProperty("--vt-cols", String(view.cols));
    gridEl.style.setProperty("--vt-rows", String(view.rows));

    var cellsEl = document.createElement("div");
    cellsEl.className = "vt-term__cells";

    var inspectMap = spanInspectSet(view.inspect);
    var curRow =
      view.cursorVisible && Array.isArray(view.cursor) ? view.cursor[0] : -1;
    var curCol =
      view.cursorVisible && Array.isArray(view.cursor) ? view.cursor[1] : -1;

    var rowsFrag = document.createDocumentFragment();
    var gridRows = Array.isArray(view.grid) ? view.grid : [];
    for (var r = 0; r < view.rows; r += 1) {
      var rowEl = document.createElement("div");
      rowEl.className = "vt-term__row";
      var rowSpec = Array.isArray(gridRows[r]) ? gridRows[r] : [];
      var rowInspect = inspectMap.get(r) || null;
      var col = 0;

      rowSpec.forEach(function (run) {
        if (typeof run === "string") {
          Array.from(run).forEach(function (ch) {
            if (col >= view.cols) return;
            var cls0 = [];
            if (r === curRow && col === curCol) cls0.push("is-cursor");
            if (rowInspect && rowInspect.has(col)) cls0.push("is-inspected");
            rowEl.appendChild(createCellNode(ch, "", cls0, null));
            col += 1;
          });
          return;
        }
        if (!Array.isArray(run) || run.length < 2) return;
        var text = String(run[0] || "");
        var sid = Number(run[1] || 0);
        var styleDef = (styles && styles[sid]) || { css: "", cls: "" };
        var lid = run.length >= 3 ? Number(run[2]) : -1;
        var span = run.length >= 4 ? Number(run[3]) : 1;
        var href = lid >= 0 && links && links[lid] ? links[lid] : null;
        var baseCls = styleDef.cls ? styleDef.cls.split(/\s+/).filter(Boolean) : [];
        if (href && baseCls.indexOf("is-link") === -1) baseCls.push("is-link");

        if (run.length === 2 || run.length === 3) {
          Array.from(text).forEach(function (ch) {
            if (col >= view.cols) return;
            var cls = baseCls.slice();
            if (r === curRow && col === curCol) cls.push("is-cursor");
            if (rowInspect && rowInspect.has(col)) cls.push("is-inspected");
            rowEl.appendChild(createCellNode(ch, styleDef.css, cls, href));
            col += 1;
          });
        } else {
          if (col < view.cols) {
            var gCls = baseCls.slice();
            if (r === curRow && col === curCol) gCls.push("is-cursor");
            if (rowInspect && rowInspect.has(col)) gCls.push("is-inspected");
            rowEl.appendChild(createCellNode(text, styleDef.css, gCls, href));
            col += span;
          }
        }
      });

      while (col < view.cols) {
        var padCls = [];
        if (r === curRow && col === curCol) padCls.push("is-cursor");
        if (rowInspect && rowInspect.has(col)) padCls.push("is-inspected");
        rowEl.appendChild(createCellNode(" ", "", padCls, null));
        col += 1;
      }
      rowsFrag.appendChild(rowEl);
    }

    var legendEl = null;
    var underLayer = null;
    var overLayer = null;
    if (Array.isArray(view.graphics) && view.graphics.length > 0) {
      var underEntries = [];
      var overEntries = [];
      legendEl = document.createElement("div");
      legendEl.className = "vt-gfx-legend";
      var legendItemsWrap = document.createElement("div");
      legendItemsWrap.className = "vt-gfx-legend__items";
      var totalR = Math.max(1, view.rows);
      var totalC = Math.max(1, view.cols);
      view.graphics.forEach(function (gfx, idx) {
        var proto = String(gfx.protocol || "kitty");
        var protoUpper = proto.toUpperCase();
        var gid = gfx.id !== undefined ? gfx.id : gfx.placement_id || 0;
        var labelText = gfx.label || "#" + gid + " " + protoUpper;
        var summary =
          labelText +
          " \u00b7 " +
          gfx.rows +
          "\u00d7" +
          gfx.cols +
          " @(" +
          gfx.row +
          "," +
          gfx.col +
          ")";
        var zIdx = Number(gfx.zIndex || 0);
        var box = document.createElement("div");
        box.className = "vt-gfx-box vt-gfx-box--" + proto;
        box.dataset.gfxIdx = String(idx);
        box.dataset.gfxProtocol = proto;
        box.dataset.gfxZIndex = String(zIdx);
        box.dataset.gfxRow = String(gfx.row || 0);
        box.dataset.gfxCol = String(gfx.col || 0);
        box.dataset.gfxRows = String(gfx.rows || 1);
        box.dataset.gfxCols = String(gfx.cols || 1);
        if (gfx.widthPx) box.dataset.gfxWidthPx = String(gfx.widthPx);
        if (gfx.heightPx) box.dataset.gfxHeightPx = String(gfx.heightPx);
        box.setAttribute("title", summary);
        box.style.left = ((gfx.col / totalC) * 100).toFixed(4) + "%";
        box.style.top = ((gfx.row / totalR) * 100).toFixed(4) + "%";
        box.style.width = ((gfx.cols / totalC) * 100).toFixed(4) + "%";
        box.style.height = ((gfx.rows / totalR) * 100).toFixed(4) + "%";
        if (zIdx) box.style.zIndex = String(zIdx);
        if (gfx.imageDataUri) {
          var img = document.createElement("img");
          img.className = "vt-gfx-img";
          img.src = String(gfx.imageDataUri);
          img.alt = "";
          img.decoding = "async";
          var offX = Number(gfx.offsetXPct || 0);
          var offY = Number(gfx.offsetYPct || 0);
          if (offX || offY) {
            img.style.transform =
              "translate(" + offX.toFixed(4) + "%," + offY.toFixed(4) + "%)";
          }
          box.appendChild(img);
        }
        var gCols = Number(gfx.cols || 0);
        var idMatch = /^(#\d+)\b/.exec(String(labelText).trim());
        var boxTagText =
          gCols >= 6 ? labelText : gCols >= 3 ? (idMatch ? idMatch[1] : "#" + gid) : "";
        if (boxTagText) {
          var tag = document.createElement("span");
          tag.className = "vt-gfx-box__tag";
          tag.textContent = boxTagText;
          box.appendChild(tag);
        }
        var entry = { z: zIdx, idx: idx, node: box };
        if (zIdx < 0) underEntries.push(entry);
        else overEntries.push(entry);

        var item = document.createElement("span");
        item.className = "vt-gfx-legend__item vt-gfx-legend__item--" + proto;
        item.dataset.gfxIdx = String(idx);
        item.tabIndex = 0;
        var swatch = document.createElement("span");
        swatch.className = "vt-gfx-legend__swatch";
        swatch.setAttribute("aria-hidden", "true");
        var txt = document.createElement("span");
        txt.className = "vt-gfx-legend__text";
        txt.textContent = summary;
        item.appendChild(swatch);
        item.appendChild(txt);
        legendItemsWrap.appendChild(item);
      });
      var byZ = function (a, b) {
        return a.z - b.z || a.idx - b.idx;
      };
      if (underEntries.length > 0) {
        underEntries.sort(byZ);
        underLayer = document.createElement("div");
        underLayer.className = "vt-gfx-layer vt-gfx-layer--under";
        underLayer.setAttribute("aria-hidden", "true");
        underEntries.forEach(function (e) {
          underLayer.appendChild(e.node);
        });
      }
      if (overEntries.length > 0) {
        overEntries.sort(byZ);
        overLayer = document.createElement("div");
        overLayer.className = "vt-gfx-layer";
        overLayer.setAttribute("aria-hidden", "true");
        overEntries.forEach(function (e) {
          overLayer.appendChild(e.node);
        });
      }
      legendEl.appendChild(legendItemsWrap);
      var modesEl = document.createElement("div");
      modesEl.className = "vt-gfx-modes";
      modesEl.setAttribute("role", "group");
      modesEl.setAttribute("aria-label", "Graphics overlay mode");
      [
        ["pixels", "Pixels"],
        ["both", "Both"],
        ["bounds", "Bounds"],
      ].forEach(function (pair) {
        var mBtn = document.createElement("button");
        mBtn.type = "button";
        mBtn.className = "vt-gfx-modes__btn";
        mBtn.dataset.gfxModeBtn = pair[0];
        mBtn.setAttribute("aria-pressed", pair[0] === activeMode ? "true" : "false");
        mBtn.textContent = pair[1];
        modesEl.appendChild(mBtn);
      });
      legendEl.appendChild(modesEl);
      var probeEl = document.createElement("div");
      probeEl.className = "vt-gfx-probe";
      probeEl.dataset.gfxProbe = "";
      probeEl.hidden = true;
      var probeSwatch = document.createElement("span");
      probeSwatch.className = "vt-gfx-probe__swatch";
      probeSwatch.dataset.gfxProbeSwatch = "";
      probeSwatch.setAttribute("aria-hidden", "true");
      var probeText = document.createElement("span");
      probeText.className = "vt-gfx-probe__text";
      probeText.dataset.gfxProbeText = "";
      probeEl.appendChild(probeSwatch);
      probeEl.appendChild(probeText);
      legendEl.appendChild(probeEl);
    }

    if (underLayer) cellsEl.appendChild(underLayer);
    cellsEl.appendChild(rowsFrag);
    if (overLayer) cellsEl.appendChild(overLayer);

    gridEl.appendChild(cellsEl);
    var frag = document.createDocumentFragment();
    frag.appendChild(gridEl);
    if (legendEl) frag.appendChild(legendEl);
    return frag;
  }

  function buildStepFrameDom(st, total, example, gfxMode) {
    var view = st.view || {};
    var kind = String(view.kind || "terminal");
    var frameEl = document.createElement("div");
    frameEl.className = "vt-term__frame";
    frameEl.dataset.vtFrame = String(st.index);
    frameEl.dataset.viewKind = kind;

    var rows = Number(view.rows || example.rows || 4);
    var cols = Number(view.cols || example.cols || 28);
    var cursor = Array.isArray(view.cursor) ? view.cursor : [0, 0];
    frameEl.dataset.size = rows + "x" + cols;
    frameEl.dataset.cursor = "(" + cursor[0] + ", " + cursor[1] + ")";
    frameEl.dataset.sync = view.sync ? "true" : "false";
    frameEl.style.setProperty("--vt-cols", String(cols));
    frameEl.style.setProperty("--vt-rows", String(rows));
    frameEl.setAttribute("role", "region");
    if (kind === "terminal") {
      frameEl.setAttribute("aria-roledescription", "terminal output");
    }
    if (st.index !== total) frameEl.setAttribute("data-off", "");

    if (kind === "diff") {
      var bLab = String(view.beforeLabel || "Before");
      var aLab = String(view.afterLabel || "After");
      frameEl.dataset.viewLabel = "Diff view";
      frameEl.setAttribute("aria-label", "Diff " + bLab + " to " + aLab);

      var diffEl = document.createElement("div");
      diffEl.className = "vt-diff";
      diffEl.setAttribute("role", "region");
      diffEl.setAttribute("aria-label", "Visual terminal diff");

      var metaEl = document.createElement("div");
      metaEl.className = "vt-diff__meta";
      var bTag = document.createElement("span");
      bTag.className = "vt-diff__tag is-before";
      bTag.textContent = bLab;
      var arrowEl = document.createElement("span");
      arrowEl.className = "vt-diff__arrow";
      arrowEl.setAttribute("aria-hidden", "true");
      arrowEl.textContent = "\u2192";
      var aTag = document.createElement("span");
      aTag.className = "vt-diff__tag is-after";
      aTag.textContent = aLab;
      metaEl.appendChild(bTag);
      metaEl.appendChild(arrowEl);
      metaEl.appendChild(aTag);
      diffEl.appendChild(metaEl);

      var preEl = document.createElement("pre");
      preEl.className = "vt-diff__lines";
      (view.lines || []).forEach(function (ln) {
        var sp = document.createElement("span");
        sp.className = "vt-diff__line is-" + String(ln.kind || "ctx");
        sp.textContent = String(ln.text || "");
        preEl.appendChild(sp);
      });
      diffEl.appendChild(preEl);
      frameEl.appendChild(diffEl);
    } else if (kind === "bytes") {
      var bTitle = String(view.title || "Byte stream");
      frameEl.dataset.viewLabel = "Bytes view";
      frameEl.setAttribute("aria-label", bTitle);

      var bytesEl = document.createElement("div");
      bytesEl.className = "vt-bytes";
      bytesEl.setAttribute("role", "region");
      bytesEl.setAttribute("aria-label", bTitle);

      var headB = document.createElement("div");
      headB.className = "vt-bytes__head";
      headB.textContent = bTitle;
      bytesEl.appendChild(headB);

      var chunksEl = document.createElement("div");
      chunksEl.className = "vt-bytes__chunks";
      (view.chunks || []).forEach(function (ch) {
        var rowC = document.createElement("div");
        rowC.className = "vt-bytes__chunk";
        var lab = document.createElement("span");
        lab.className = "vt-bytes__label";
        lab.textContent = String(ch.label || "");
        var hex = document.createElement("code");
        hex.className = "vt-bytes__hex";
        hex.textContent = String(ch.hex || "");
        var sz = document.createElement("span");
        sz.className = "vt-bytes__len";
        sz.textContent = String(ch.size || 0) + "B";
        rowC.appendChild(lab);
        rowC.appendChild(hex);
        rowC.appendChild(sz);
        chunksEl.appendChild(rowC);
      });
      bytesEl.appendChild(chunksEl);

      if (Array.isArray(view.tokens) && view.tokens.length > 0) {
        var tokUl = document.createElement("ul");
        tokUl.className = "vt-bytes__tokens";
        view.tokens.slice(0, 12).forEach(function (tok) {
          var liT = document.createElement("li");
          liT.className = "vt-bytes__tok";
          var kSpan = document.createElement("span");
          kSpan.className = "vt-trace__kind";
          kSpan.textContent = String(tok[0] || "");
          var mCode = document.createElement("code");
          mCode.className = "vt-trace__mnem";
          mCode.textContent = String(tok[1] || "");
          liT.appendChild(kSpan);
          liT.appendChild(mCode);
          tokUl.appendChild(liT);
        });
        bytesEl.appendChild(tokUl);
      }
      frameEl.appendChild(bytesEl);
    } else if (kind === "events") {
      var eTitle = String(view.title || "Events");
      frameEl.dataset.viewLabel = "Events view";
      frameEl.setAttribute("aria-label", eTitle);

      var evEl = document.createElement("div");
      evEl.className = "vt-events";
      evEl.setAttribute("role", "region");
      evEl.setAttribute("aria-label", eTitle);

      var headE = document.createElement("div");
      headE.className = "vt-events__head";
      headE.textContent = eTitle;
      evEl.appendChild(headE);

      var listE = document.createElement("ul");
      listE.className = "vt-events__list";
      (view.items || []).forEach(function (it) {
        var liE = document.createElement("li");
        liE.className = "vt-events__item";
        var topE = document.createElement("div");
        topE.className = "vt-events__top";
        var kE = document.createElement("span");
        kE.className = "vt-events__kind";
        kE.textContent = String(it.kind || "");
        var bE = document.createElement("span");
        bE.className = "vt-events__badge";
        bE.textContent = String(it.badge || "");
        topE.appendChild(kE);
        topE.appendChild(bE);
        var detE = document.createElement("div");
        detE.className = "vt-events__detail";
        detE.textContent = String(it.detail || "");
        liE.appendChild(topE);
        liE.appendChild(detE);
        listE.appendChild(liE);
      });
      evEl.appendChild(listE);
      frameEl.appendChild(evEl);
    } else {
      frameEl.dataset.viewLabel = "Terminal " + rows + "\u00d7" + cols;
      frameEl.setAttribute("aria-label", view.aria || "Terminal");
      if (Array.isArray(view.graphics) && view.graphics.length > 0) {
        frameEl.setAttribute("data-gfx-mode", gfxMode || "both");
      }
      frameEl.appendChild(
        buildTerminalGridDom(
          view,
          example.styles || [],
          example.links || [],
          gfxMode,
        ),
      );
    }
    return frameEl;
  }

  function bindPlayer(root) {
    if (root.hasAttribute("data-vt-live") && controllers.has(root)) return;

    var prev = controllers.get(root);
    if (prev) prev.abort();

    var bootstrapEl = root.querySelector("[data-vt-bootstrap]");
    if (!bootstrapEl) return;

    var bootstrap;
    try {
      bootstrap = JSON.parse(bootstrapEl.textContent || "{}");
    } catch (_err) {
      return;
    }

    var manifest = bootstrap.manifest;
    if (!manifest) return;
    var entries = Array.isArray(manifest.examples) ? manifest.examples : [];
    if (!entries.length) return;

    var storeBase =
      root.dataset.vtStoreBase || bootstrap.storeBase || "_vt_examples";
    var docBase = String(storeBase || "_vt_examples").replace(
      /(?:^|\/)_vt_examples\/?$/,
      "",
    );
    if (docBase && !docBase.endsWith("/")) docBase += "/";
    var iconsMap = manifest.icons || {};
    var byId = new Map();
    entries.forEach(function (entry) {
      byId.set(entry.id, entry);
    });

    var defaultId = root.dataset.vtDefaultId || manifest.defaultId || entries[0].id;
    var defaultVariant =
      root.dataset.vtDefaultVariant ||
      (byId.get(defaultId) && byId.get(defaultId).defaultVariant) ||
      "default";

    var currentExample = bootstrap.initial;
    if (!currentExample) return;

    // Seed shared cache with SSR initial example
    var initialEntry = byId.get(currentExample.id);
    if (initialEntry && Array.isArray(initialEntry.variants)) {
      var initVar = initialEntry.variants.find(function (v) {
        return v.id === currentExample.variant;
      });
      if (initVar && initVar.url) {
        payloadCache.set(resolveItemUrl(storeBase, initVar.url), currentExample);
      }
    }

    var ac = new AbortController();
    var signal = ac.signal;
    controllers.set(root, ac);
    var trackedEntry = { root: root, ac: ac };
    activePlayers.add(trackedEntry);
    signal.addEventListener(
      "abort",
      function () {
        activePlayers.delete(trackedEntry);
      },
      { once: true },
    );

    var stage = root.querySelector("[data-vt-stage]");
    var codeWrap = root.querySelector(".vt-code");
    var codeScroll = root.querySelector("[data-vt-code-scroll]");
    var codeBody = root.querySelector("[data-vt-code-body]");
    var variantsBar = root.querySelector("[data-vt-variants]");
    var framesWrap = root.querySelector("[data-vt-frames]");
    var captionsWrap = root.querySelector("[data-vt-captions]");
    var resultsWrap = root.querySelector("[data-vt-results]");
    var scrubberEl = root.querySelector("[data-vt-scrubber]");
    var singleToggle = root.querySelector("[data-vt-single-toggle]");
    var countEl = root.querySelector("[data-vt-count]");
    var tipEl = root.querySelector("[data-vt-tip]");
    var termLabel = root.querySelector("[data-vt-term-label]");
    var cursorPill = root.querySelector("[data-vt-cursor-pill]");
    var syncPill = root.querySelector("[data-vt-sync-pill]");
    var playBtn = root.querySelector('[data-vt-action="play"]');
    var playLabel = root.querySelector("[data-vt-play-label]");
    var backBtn = root.querySelector('[data-vt-action="back"]');
    var forwardBtn = root.querySelector('[data-vt-action="forward"]');
    var fsBtn = root.querySelector('[data-vt-action="fullscreen"]');
    var copyBtn = root.querySelector("[data-vt-copy]");
    var copyLabel = root.querySelector("[data-vt-copy-label]");
    var recipeLink = root.querySelector("[data-vt-recipe-link]");
    var togglePreviewBtn = root.querySelector("[data-vt-toggle-preview]");
    var previewLabel = root.querySelector("[data-vt-preview-label]");
    var asideFrame = null;
    var asideStep = null;
    var asideSize = null;
    var asideCursor = null;
    var asideSync = null;
    var asidePrev = null;
    var asideNext = null;
    var asideTip = null;
    var asideStepIdx = currentExample.steps
      ? Math.max(0, currentExample.steps.length - 1)
      : 0;
    var asideManualOverride = false;
    var lastTocStep = null;
    var asideCtrl = null;

    var picker = root.querySelector("[data-vt-picker]");
    var pickerTrigger = root.querySelector(".vt-picker__trigger");
    var pickerIcon = root.querySelector("[data-vt-picker-icon]");
    var pickerTitle = root.querySelector("[data-vt-picker-title]");
    var pickerMod = root.querySelector("[data-vt-picker-mod]");
    var pickerInput = root.querySelector("[data-vt-picker-input]");
    var pickerCount = root.querySelector("[data-vt-picker-count]");
    var pickerEmpty = root.querySelector("[data-vt-picker-empty]");
    var pickerClose = root.querySelector("[data-vt-picker-close]");
    var pickerScrim = root.querySelector("[data-vt-picker-scrim]");
    var pickerGroups = Array.from(
      root.querySelectorAll("[data-vt-picker-group]"),
    );
    var pickerOptions = Array.from(
      root.querySelectorAll("[data-vt-example-opt]"),
    );
    var diceBtn = root.querySelector("[data-vt-random]");

    var steps = currentExample.steps || [];
    var total = Math.max(0, steps.length - 1);

    var lines = Array.from(root.querySelectorAll(".vt-code__line[data-vt-line]"));
    var stepBtns = Array.from(root.querySelectorAll("[data-vt-step-btn]"));
    var variantBtns = Array.from(root.querySelectorAll("[data-vt-variant-btn]"));
    var frames = Array.from(root.querySelectorAll("[data-vt-frame]"));
    var captions = Array.from(root.querySelectorAll("[data-vt-caption]"));
    var results = Array.from(root.querySelectorAll("[data-vt-result]"));
    var segs = Array.from(root.querySelectorAll("[data-vt-mark]"));
    var singleBtns = Array.from(root.querySelectorAll("[data-vt-single-btn]"));

    var stepCtrl = null;
    var loadCtrl = null;
    var loadSeq = 0;
    var timer = null;
    var copyTimer = null;
    var flashTimer = null;
    var lastRenderedKey = null;
    var lastRenderedStep = null;
    var lastRenderedOverview = true;
    var canHover = supportsHover();
    var sheetBodyLocked = false;
    var expandedBodyLocked = false;

    var state = {
      step: total,
      overview: total >= 2,
      playing: false,
      gfxMode: "both",
    };

    function applyGfxModeToFrame(frameEl, mode) {
      if (!frameEl) return;
      if (frameEl.hasAttribute("data-gfx-mode") || frameEl.querySelector(".vt-gfx-legend")) {
        frameEl.setAttribute("data-gfx-mode", mode);
      }
      frameEl.querySelectorAll("[data-gfx-mode-btn]").forEach(function (btn) {
        btn.setAttribute(
          "aria-pressed",
          btn.dataset.gfxModeBtn === mode ? "true" : "false",
        );
      });
    }

    function setGfxMode(mode) {
      if (mode !== "pixels" && mode !== "both" && mode !== "bounds") return;
      state.gfxMode = mode;
      frames.forEach(function (frameEl) {
        applyGfxModeToFrame(frameEl, mode);
      });
      if (asideFrame) {
        applyGfxModeToFrame(asideFrame.querySelector(".vt-term__frame"), mode);
      }
    }

    var gfxPixelCache = new WeakMap();

    function hex2(n) {
      return n.toString(16).padStart(2, "0");
    }

    function updateGfxProbe(frameEl, info) {
      if (!frameEl) return;
      var probeEl = frameEl.querySelector("[data-gfx-probe]");
      if (!probeEl) return;
      if (!info) {
        probeEl.hidden = true;
        return;
      }
      var swatch = probeEl.querySelector("[data-gfx-probe-swatch]");
      var textEl = probeEl.querySelector("[data-gfx-probe-text]");
      if (swatch) {
        if (info.swatchCss) {
          swatch.style.backgroundColor = info.swatchCss;
          swatch.hidden = false;
        } else {
          swatch.style.backgroundColor = "";
          swatch.hidden = true;
        }
      }
      if (textEl) textEl.textContent = info.text;
      probeEl.hidden = false;
    }

    function readBoxPixelCache(img, box) {
      var natW = img.naturalWidth || Number(box.dataset.gfxWidthPx || 0);
      var natH = img.naturalHeight || Number(box.dataset.gfxHeightPx || 0);
      if (natW <= 0 || natH <= 0) return null;
      var cached = gfxPixelCache.get(img);
      if (cached) return cached;
      try {
        var canvas = document.createElement("canvas");
        canvas.width = natW;
        canvas.height = natH;
        var ctx = canvas.getContext("2d", { willReadFrequently: true });
        if (!ctx) return null;
        ctx.drawImage(img, 0, 0, natW, natH);
        var imgData = ctx.getImageData(0, 0, natW, natH);
        cached = { w: natW, h: natH, data: imgData.data };
        gfxPixelCache.set(img, cached);
        return cached;
      } catch (_err) {
        return null;
      }
    }

    function sampleGfxBox(box, clientX, clientY) {
      var img = box.querySelector(".vt-gfx-img");
      var zIdx = Number(box.dataset.gfxZIndex || 0);
      var bRow = Number(box.dataset.gfxRow || 0);
      var bCol = Number(box.dataset.gfxCol || 0);
      var bRows = Math.max(1, Number(box.dataset.gfxRows || 1));
      var bCols = Math.max(1, Number(box.dataset.gfxCols || 1));
      var boxRect = box.getBoundingClientRect();
      var relY = boxRect.height > 0 ? (clientY - boxRect.top) / boxRect.height : 0;
      var relX = boxRect.width > 0 ? (clientX - boxRect.left) / boxRect.width : 0;
      var cellR = bRow + Math.max(0, Math.min(bRows - 1, Math.floor(relY * bRows)));
      var cellC = bCol + Math.max(0, Math.min(bCols - 1, Math.floor(relX * bCols)));
      if (!img || !img.complete) {
        return {
          swatchCss: "",
          text: "cell (" + cellR + "," + cellC + ") · z=" + zIdx,
        };
      }
      var rect = img.getBoundingClientRect();
      var cached = readBoxPixelCache(img, box);
      if (!cached || rect.width <= 0 || rect.height <= 0) {
        return {
          swatchCss: "",
          text:
            (box.dataset.gfxWidthPx || "?") +
            "×" +
            (box.dataset.gfxHeightPx || "?") +
            "px · cell (" +
            cellR +
            "," +
            cellC +
            ") · z=" +
            zIdx,
        };
      }
      var nx = (clientX - rect.left) / rect.width;
      var ny = (clientY - rect.top) / rect.height;
      var px = Math.max(0, Math.min(cached.w - 1, Math.floor(nx * cached.w)));
      var py = Math.max(0, Math.min(cached.h - 1, Math.floor(ny * cached.h)));
      var off = (py * cached.w + px) * 4;
      var r = cached.data[off];
      var g = cached.data[off + 1];
      var b = cached.data[off + 2];
      var a = cached.data[off + 3];
      var hex = "#" + hex2(r) + hex2(g) + hex2(b);
      var alphaTxt = a < 255 ? " a=" + Math.round((a / 255) * 100) + "%" : "";
      var swatchCss =
        a > 0 ? "rgba(" + r + "," + g + "," + b + "," + (a / 255).toFixed(2) + ")" : "";
      return {
        swatchCss: swatchCss,
        text:
          "px (" +
          px +
          "," +
          py +
          ")/" +
          cached.w +
          "×" +
          cached.h +
          " · cell (" +
          cellR +
          "," +
          cellC +
          ") · " +
          hex +
          alphaTxt +
          " · z=" +
          zIdx,
      };
    }

    function setGfxHighlight(frameEl, activeIdx) {
      if (!frameEl) return;
      var hasActive =
        activeIdx !== null && activeIdx !== undefined && activeIdx !== "";
      frameEl.toggleAttribute("data-gfx-has-active", hasActive);
      frameEl.querySelectorAll("[data-gfx-idx]").forEach(function (el) {
        var match = hasActive && el.dataset.gfxIdx === String(activeIdx);
        el.toggleAttribute("data-gfx-active", match);
        el.classList.toggle("is-gfx-hovered", match);
      });
      if (!hasActive) updateGfxProbe(frameEl, null);
    }

    function bindGfxContainer(containerEl, containerSig) {
      if (!containerEl) return;
      containerEl.addEventListener(
        "click",
        function (event) {
          var modeBtn = event.target.closest("[data-gfx-mode-btn]");
          if (modeBtn) {
            setGfxMode(modeBtn.dataset.gfxModeBtn);
            return;
          }
          var item = event.target.closest(".vt-gfx-legend__item[data-gfx-idx]");
          if (item && !canHover) {
            var frameEl = item.closest(".vt-term__frame");
            var already = item.hasAttribute("data-gfx-active");
            setGfxHighlight(frameEl, already ? null : item.dataset.gfxIdx);
            return;
          }
          var box = event.target.closest(".vt-gfx-box[data-gfx-idx]");
          if (box && !canHover) {
            var bFrame = box.closest(".vt-term__frame");
            var boxAlready = box.hasAttribute("data-gfx-active");
            if (boxAlready) {
              setGfxHighlight(bFrame, null);
              return;
            }
            setGfxHighlight(bFrame, box.dataset.gfxIdx);
            updateGfxProbe(bFrame, sampleGfxBox(box, event.clientX, event.clientY));
          }
        },
        { signal: containerSig },
      );
      containerEl.addEventListener(
        "pointermove",
        function (event) {
          var box = event.target.closest(".vt-gfx-box[data-gfx-idx]");
          if (!box) return;
          var frameEl = box.closest(".vt-term__frame");
          setGfxHighlight(frameEl, box.dataset.gfxIdx);
          updateGfxProbe(frameEl, sampleGfxBox(box, event.clientX, event.clientY));
        },
        { signal: containerSig },
      );
      containerEl.addEventListener(
        "pointerleave",
        function (event) {
          var box = event.target.closest(".vt-gfx-box[data-gfx-idx]");
          if (!box) return;
          if (event.relatedTarget && box.contains(event.relatedTarget)) return;
          setGfxHighlight(box.closest(".vt-term__frame"), null);
        },
        { signal: containerSig, capture: true },
      );
      containerEl.addEventListener(
        "mouseover",
        function (event) {
          var item = event.target.closest(".vt-gfx-legend__item[data-gfx-idx]");
          if (item) {
            setGfxHighlight(item.closest(".vt-term__frame"), item.dataset.gfxIdx);
            return;
          }
          var box = event.target.closest(".vt-gfx-box[data-gfx-idx]");
          if (box) {
            var frameEl = box.closest(".vt-term__frame");
            setGfxHighlight(frameEl, box.dataset.gfxIdx);
            updateGfxProbe(frameEl, sampleGfxBox(box, event.clientX, event.clientY));
          }
        },
        { signal: containerSig },
      );
      containerEl.addEventListener(
        "mouseout",
        function (event) {
          var item = event.target.closest(".vt-gfx-legend__item[data-gfx-idx]");
          if (item) {
            if (event.relatedTarget && item.contains(event.relatedTarget)) return;
            setGfxHighlight(item.closest(".vt-term__frame"), null);
            return;
          }
          var box = event.target.closest(".vt-gfx-box[data-gfx-idx]");
          if (box) {
            if (event.relatedTarget && box.contains(event.relatedTarget)) return;
            setGfxHighlight(box.closest(".vt-term__frame"), null);
          }
        },
        { signal: containerSig },
      );
      containerEl.addEventListener(
        "focusin",
        function (event) {
          var item = event.target.closest(".vt-gfx-legend__item[data-gfx-idx]");
          if (!item) return;
          setGfxHighlight(item.closest(".vt-term__frame"), item.dataset.gfxIdx);
        },
        { signal: containerSig },
      );
      containerEl.addEventListener(
        "focusout",
        function (event) {
          var item = event.target.closest(".vt-gfx-legend__item[data-gfx-idx]");
          if (!item) return;
          if (event.relatedTarget && item.contains(event.relatedTarget)) return;
          setGfxHighlight(item.closest(".vt-term__frame"), null);
        },
        { signal: containerSig },
      );
    }

    function syncRecipeAside(stepIdx) {
      if (!asideFrame) return;
      var clamped = Math.max(0, Math.min(total, stepIdx));
      var targetEl = frames.find(function (el) {
        return Number(el.dataset.vtFrame) === clamped;
      });
      if (!targetEl) return;
      asideStepIdx = clamped;
      var kind = targetEl.dataset.viewKind || "terminal";
      var clone = targetEl.cloneNode(true);
      clone.removeAttribute("data-off");
      applyGfxModeToFrame(clone, state.gfxMode);
      asideFrame.replaceChildren(clone);
      if (asideStep) {
        asideStep.textContent = "Step " + clamped + "/" + total;
      }
      if (asideSize) {
        asideSize.textContent =
          kind === "terminal"
            ? targetEl.dataset.size || "Terminal"
            : kind.toUpperCase();
      }
      if (asideCursor) {
        if (kind === "terminal" && targetEl.dataset.cursor) {
          asideCursor.hidden = false;
          asideCursor.textContent = "cur " + targetEl.dataset.cursor;
        } else {
          asideCursor.hidden = true;
        }
      }
      if (asideSync) {
        asideSync.hidden = targetEl.dataset.sync !== "true";
      }
      if (asideTip) {
        var stepMeta = steps[clamped];
        asideTip.textContent =
          clamped === 0
            ? (stepMeta && stepMeta.tip) || "Before first call"
            : (stepMeta && stepMeta.tip) || "";
      }
      if (asidePrev) {
        asidePrev.disabled = clamped <= 0;
      }
      if (asideNext) {
        asideNext.disabled = clamped >= total;
      }
    }

    var sectionToStep = new Map();

    function stepForHeadingTarget(targetId, linkText) {
      if (!targetId) return null;
      if (sectionToStep.has(targetId)) {
        return sectionToStep.get(targetId);
      }
      if (
        targetId === "api-reference" ||
        targetId === "related-recipes"
      ) {
        return total;
      }
      if (linkText) {
        var match = /^\s*(\d+)\.\s/.exec(linkText);
        if (match) {
          var parsed = Number(match[1]);
          if (parsed >= 1 && parsed <= total) return parsed;
        }
      }
      return null;
    }

    function readActiveTocStep() {
      var activeItems = Array.from(
        document.querySelectorAll(".toc-tree li.scroll-current"),
      );
      var deepest = activeItems.length
        ? activeItems[activeItems.length - 1]
        : null;
      var activeLink = deepest ? deepest.querySelector("a[href]") : null;
      if (!activeLink) return null;
      var rawHref = activeLink.getAttribute("href") || "";
      var targetId = rawHref.indexOf("#") !== -1 ? rawHref.split("#")[1] : "";
      return stepForHeadingTarget(
        decodeURIComponent(targetId || ""),
        activeLink.textContent || "",
      );
    }

    function syncAsideFromToc(force) {
      if (!asideFrame) return;
      var tocStep = readActiveTocStep();
      if (asideManualOverride && !force && tocStep === lastTocStep) {
        return;
      }
      asideManualOverride = false;
      lastTocStep = tocStep;
      syncRecipeAside(tocStep !== null ? tocStep : shownStep());
    }

    function bindAsideElements() {
      if (!root.hasAttribute("data-vt-recipe")) return;
      var nextFrame = document.querySelector("[data-vt-recipe-aside-frame]");
      if (!nextFrame) return;
      if (nextFrame === asideFrame && asideCtrl) {
        syncAsideFromToc(false);
        return;
      }

      if (asideCtrl) asideCtrl.abort();
      asideCtrl = new AbortController();
      var asideSig = asideCtrl.signal;
      signal.addEventListener(
        "abort",
        function () {
          if (asideCtrl) asideCtrl.abort();
        },
        { once: true },
      );

      asideFrame = nextFrame;
      asideStep = document.querySelector("[data-vt-recipe-aside-step]");
      asideSize = document.querySelector("[data-vt-recipe-aside-size]");
      asideCursor = document.querySelector("[data-vt-recipe-aside-cursor]");
      asideSync = document.querySelector("[data-vt-recipe-aside-sync]");
      asidePrev = document.querySelector("[data-vt-recipe-aside-prev]");
      asideNext = document.querySelector("[data-vt-recipe-aside-next]");
      asideTip = document.querySelector("[data-vt-recipe-aside-tip]");
      bindGfxContainer(asideFrame, asideSig);

      if (asidePrev) {
        asidePrev.addEventListener(
          "click",
          function () {
            go(asideStepIdx - 1, false);
          },
          { signal: asideSig },
        );
      }
      if (asideNext) {
        asideNext.addEventListener(
          "click",
          function () {
            go(asideStepIdx + 1, false);
          },
          { signal: asideSig },
        );
      }

      sectionToStep.clear();
      document
        .querySelectorAll("#furo-main-content [data-vt-walkthrough-step]")
        .forEach(function (marker) {
          var stepNum = Number(marker.dataset.vtWalkthroughStep);
          var sec = marker.closest("section[id]");
          if (sec && sec.id && Number.isFinite(stepNum)) {
            sectionToStep.set(sec.id, stepNum);
          }
        });

      var tocTree = document.querySelector(".toc-tree");
      if (tocTree) {
        if (typeof MutationObserver === "function") {
          var tocObserver = new MutationObserver(function () {
            syncAsideFromToc(false);
          });
          tocObserver.observe(tocTree, {
            attributes: true,
            attributeFilter: ["class"],
            subtree: true,
          });
          asideSig.addEventListener(
            "abort",
            function () {
              tocObserver.disconnect();
            },
            { once: true },
          );
        }
        tocTree.addEventListener(
          "click",
          function (event) {
            var link = event.target.closest("a[href]");
            if (!link) return;
            var href = link.getAttribute("href") || "";
            if (href.indexOf("#") === -1) return;
            var tid = decodeURIComponent(href.split("#")[1] || "");
            var mapped = stepForHeadingTarget(tid, link.textContent || "");
            if (mapped !== null) {
              asideManualOverride = false;
              lastTocStep = mapped;
              syncRecipeAside(mapped);
              var tocToggle = document.getElementById("__toc");
              if (tocToggle && tocToggle.checked) tocToggle.checked = false;
            }
          },
          { passive: true, signal: asideSig },
        );
      }

      var scrollRaf = null;
      window.addEventListener(
        "scroll",
        function () {
          if (scrollRaf !== null) return;
          scrollRaf = requestAnimationFrame(function () {
            scrollRaf = null;
            syncAsideFromToc(false);
          });
        },
        { passive: true, signal: asideSig },
      );

      syncAsideFromToc(true);
    }

    root.__vtBindAside = bindAsideElements;

    function clearChangedCells() {
      if (flashTimer !== null) {
        clearTimeout(flashTimer);
        flashTimer = null;
      }
      if (!framesWrap) return;
      framesWrap
        .querySelectorAll(".vt-cell.is-changed")
        .forEach(function (cell) {
          cell.classList.remove("is-changed");
        });
    }

    function cellSignature(cell) {
      var cls = cell.className
        .replace(/\bis-(?:cursor|changed)\b/g, "")
        .replace(/\s+/g, " ")
        .trim();
      return (
        (cell.textContent || "") +
        "|" +
        (cell.getAttribute("style") || "") +
        "|" +
        cls +
        "|" +
        (cell.getAttribute("href") || "")
      );
    }

    function flashChangedCells(prevIdx, nextIdx) {
      clearChangedCells();
      if (!framesWrap) return;
      var prevFrame = frames.find(function (el) {
        return Number(el.dataset.vtFrame) === prevIdx;
      });
      var nextFrame = frames.find(function (el) {
        return Number(el.dataset.vtFrame) === nextIdx;
      });
      if (
        !prevFrame ||
        !nextFrame ||
        prevFrame.dataset.viewKind !== "terminal" ||
        nextFrame.dataset.viewKind !== "terminal"
      ) {
        return;
      }

      var prevRows = prevFrame.querySelectorAll(".vt-term__row");
      var nextRows = nextFrame.querySelectorAll(".vt-term__row");
      var anyChanged = false;
      for (var r = 0; r < nextRows.length; r += 1) {
        var prevCells = prevRows[r]
          ? prevRows[r].querySelectorAll(".vt-cell")
          : null;
        var nextCells = nextRows[r].querySelectorAll(".vt-cell");
        for (var c = 0; c < nextCells.length; c += 1) {
          var pCell = prevCells ? prevCells[c] : null;
          if (!pCell || cellSignature(pCell) !== cellSignature(nextCells[c])) {
            nextCells[c].classList.add("is-changed");
            anyChanged = true;
          }
        }
      }
      if (anyChanged) {
        flashTimer = setTimeout(clearChangedCells, 240);
      }
    }

    function stop() {
      state.playing = false;
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
    }

    function setBodyScrollLock(flagName, lock) {
      if (flagName === "sheet") {
        if (sheetBodyLocked === lock) return;
        sheetBodyLocked = lock;
      } else {
        if (expandedBodyLocked === lock) return;
        expandedBodyLocked = lock;
      }
      if (sheetBodyLocked || expandedBodyLocked) {
        document.documentElement.setAttribute("data-vt-scroll-lock", "");
      } else {
        document.documentElement.removeAttribute("data-vt-scroll-lock");
      }
    }

    signal.addEventListener("abort", function () {
      stop();
      setBodyScrollLock("sheet", false);
      setBodyScrollLock("expanded", false);
      if (stepCtrl) stepCtrl.abort();
      if (loadCtrl) loadCtrl.abort();
      if (copyTimer !== null) clearTimeout(copyTimer);
      if (flashTimer !== null) clearTimeout(flashTimer);
    });

    function isOverview() {
      return state.overview && total >= 2;
    }

    function shownStep() {
      return isOverview() ? total : state.step;
    }

    function scrollLinesIntoView(stepInfo) {
      if (!codeScroll || !stepInfo || !stepInfo.lines) return;
      var start = stepInfo.lines[0];
      var end = stepInfo.lines[1];
      if (!start || start < 1) return;
      var first = lines[start - 1];
      var last = lines[(end || start) - 1] || first;
      if (!first || !last) return;

      var scrollerRect = codeScroll.getBoundingClientRect();
      var firstRect = first.getBoundingClientRect();
      var lastRect = last.getBoundingClientRect();
      var top = firstRect.top - scrollerRect.top + codeScroll.scrollTop;
      var bottom = lastRect.bottom - scrollerRect.top + codeScroll.scrollTop;

      if (
        top >= codeScroll.scrollTop + 4 &&
        bottom <= codeScroll.scrollTop + codeScroll.clientHeight - 4
      ) {
        return;
      }
      var target = top - (codeScroll.clientHeight - (bottom - top)) / 2;
      codeScroll.scrollTo({
        top: Math.max(0, target),
        behavior: prefersReducedMotion() ? "auto" : "smooth",
      });
    }

    function showTip(index) {
      if (!tipEl || !steps[index]) return;
      tipEl.textContent =
        index === 0
          ? "0: Before first call"
          : index + ": " + steps[index].tip;
      if (total > 0 && index >= 1) {
        var pct = Math.max(0, Math.min(100, ((index - 0.5) / total) * 100));
        tipEl.style.setProperty("--vt-tip-x", pct.toFixed(2) + "%");
      } else {
        tipEl.style.setProperty("--vt-tip-x", "0%");
      }
      tipEl.hidden = false;
    }

    function hideTip() {
      if (tipEl) tipEl.hidden = true;
    }

    function render(shouldScroll) {
      var overview = isOverview();
      var single = total <= 1;
      var shown = shownStep();
      var stepInfo = steps[shown];
      var range = !overview && !single && stepInfo ? stepInfo.lines : [0, 0];

      root.toggleAttribute("data-vt-overview", overview);
      root.toggleAttribute("data-vt-single-step", single);

      var curKey = currentExample.id + ":" + (currentExample.variant || "default");
      var prevKey = lastRenderedKey;
      var prevStep = lastRenderedStep;
      var prevOverview = lastRenderedOverview;

      if (codeWrap) {
        codeWrap.classList.toggle("is-stepping", !overview && !single);
      }

      frames.forEach(function (el) {
        var isCurrent = Number(el.dataset.vtFrame) === shown;
        el.toggleAttribute("data-off", !isCurrent);
        if (isCurrent) {
          var kind = el.dataset.viewKind || "terminal";
          if (termLabel) {
            termLabel.textContent =
              el.dataset.viewLabel ||
              (el.dataset.size ? "Terminal " + el.dataset.size : "Preview");
          }
          if (cursorPill) {
            cursorPill.hidden = kind !== "terminal";
            if (kind === "terminal" && el.dataset.cursor) {
              cursorPill.textContent = "cur " + el.dataset.cursor;
            }
          }
          if (syncPill) {
            syncPill.hidden = el.dataset.sync !== "true";
          }
        }
      });
      if (asideFrame) {
        if (!overview) {
          asideManualOverride = true;
          lastTocStep = readActiveTocStep();
          syncRecipeAside(shown);
        } else {
          syncAsideFromToc(true);
        }
      }

      if (
        prevKey === curKey &&
        !prevOverview &&
        !overview &&
        prevStep !== null &&
        prevStep !== shown
      ) {
        flashChangedCells(prevStep, shown);
      } else {
        clearChangedCells();
      }
      lastRenderedKey = curKey;
      lastRenderedStep = shown;
      lastRenderedOverview = overview;

      captions.forEach(function (el) {
        el.toggleAttribute("data-off", Number(el.dataset.vtCaption) !== shown);
      });

      results.forEach(function (el) {
        var isCurrent = Number(el.dataset.vtResult) === shown;
        el.toggleAttribute("data-off", !isCurrent);
        if (isCurrent) el.setAttribute("aria-current", "step");
        else el.removeAttribute("aria-current");
      });

      lines.forEach(function (lineEl) {
        var lineNo = Number(lineEl.dataset.vtLine);
        var inRange =
          !overview &&
          !single &&
          range[0] > 0 &&
          lineNo >= range[0] &&
          lineNo <= range[1];
        lineEl.classList.toggle("is-current", inRange);
      });

      stepBtns.forEach(function (btn) {
        var idx = Number(btn.dataset.vtStepBtn);
        var active = !overview && !single && idx === shown;
        btn.classList.toggle("is-current", active);
        if (active) btn.setAttribute("aria-current", "step");
        else btn.removeAttribute("aria-current");
      });

      segs.forEach(function (seg) {
        var idx = Number(seg.dataset.vtMark);
        var done = !overview && idx < shown;
        var current = !overview && idx === shown;
        seg.classList.toggle("is-done", done);
        seg.classList.toggle("is-current", current);
        if (current) seg.setAttribute("aria-current", "step");
        else seg.removeAttribute("aria-current");
      });

      if (scrubberEl) {
        scrubberEl.setAttribute("aria-valuemax", String(total));
        scrubberEl.setAttribute("aria-valuenow", String(shown));
        scrubberEl.setAttribute(
          "aria-valuetext",
          overview
            ? "Overview, final result of " + total + " steps"
            : "Step " +
                shown +
                " of " +
                total +
                (stepInfo ? ": " + stepInfo.tip : ""),
        );
      }

      if (singleToggle) {
        singleToggle.hidden = total !== 1;
      }
      singleBtns.forEach(function (btn) {
        var idx = Number(btn.dataset.vtSingleBtn);
        btn.setAttribute("aria-pressed", idx === shown ? "true" : "false");
      });

      if (countEl) {
        if (overview) {
          countEl.textContent = "Final \u00b7 " + total + " steps";
        } else if (total === 1) {
          countEl.textContent = shown === 0 ? "Initial" : "Result";
        } else if (total === 0) {
          countEl.textContent = "";
        } else {
          countEl.textContent = shown + "/" + total;
        }
      }

      if (playBtn) {
        var playState = state.playing
          ? "pause"
          : !overview && state.step >= total
            ? "replay"
            : "play";
        playBtn.dataset.state = playState;
        if (playLabel) {
          playLabel.textContent =
            playState === "pause"
              ? "Pause"
              : playState === "replay"
                ? "Replay"
                : "Play";
        }
        playBtn.setAttribute(
          "aria-label",
          playState === "pause"
            ? "Pause walkthrough"
            : playState === "replay"
              ? "Replay walkthrough"
              : "Play walkthrough",
        );
      }

      if (backBtn) {
        backBtn.disabled = overview || state.step <= 0;
      }
      if (forwardBtn) {
        forwardBtn.disabled = !overview && state.step >= total;
      }

      if (shouldScroll && !overview) {
        scrollLinesIntoView(stepInfo);
      }
    }

    function go(nextStep, shouldScroll) {
      stop();
      state.overview = false;
      state.step = Math.max(0, Math.min(total, nextStep));
      render(shouldScroll !== false);
    }

    function tick() {
      if (!state.playing) return;
      if (state.step >= total) {
        stop();
        render(false);
        return;
      }
      timer = setTimeout(function () {
        if (!state.playing) return;
        state.step += 1;
        state.overview = false;
        render(true);
        if (state.step >= total) {
          stop();
          render(false);
        } else {
          tick();
        }
      }, STEP_INTERVAL_MS);
    }

    function togglePlay() {
      if (total <= 1) return;
      if (state.playing) {
        stop();
        render(false);
        return;
      }
      if (isOverview() || state.step >= total) {
        state.step = Math.min(1, total);
      }
      state.overview = false;
      state.playing = true;
      render(true);
      tick();
    }

    function bindStepControls() {
      if (stepCtrl) stepCtrl.abort();
      stepCtrl = new AbortController();
      var exSignal = stepCtrl.signal;

      variantBtns.forEach(function (btn) {
        btn.addEventListener(
          "click",
          function () {
            var targetVar = btn.dataset.vtVariantBtn;
            if (!targetVar || targetVar === currentExample.variant) return;
            selectExample(currentExample.id, targetVar, true);
          },
          { signal: exSignal },
        );
      });

      function setLineGroupHover(stepIds, hovered) {
        var idSet = new Set(stepIds);
        lines.forEach(function (lineEl) {
          var raw = lineEl.dataset.vtLineStep;
          if (!raw) return;
          var hits = raw.split(",").some(function (tok) {
            return idSet.has(Number(tok));
          });
          if (hits) {
            lineEl.classList.toggle("is-line-hover", hovered);
          }
        });
        stepBtns.forEach(function (btn) {
          if (idSet.has(Number(btn.dataset.vtStepBtn))) {
            btn.classList.toggle("is-line-hover", hovered);
          }
        });
      }

      lines.forEach(function (lineEl) {
        var rawStep = lineEl.dataset.vtLineStep;
        if (!rawStep) return;
        var stepIds = rawStep
          .split(",")
          .map(Number)
          .filter(function (n) {
            return n > 0;
          });
        if (!stepIds.length) return;
        lineEl.addEventListener(
          "click",
          function (event) {
            if (event.detail !== 1) return;
            if (event.target.closest(".vt-code__step, .vt-code__step-group")) {
              return;
            }
            var sel = window.getSelection ? window.getSelection() : null;
            if (sel && !sel.isCollapsed) return;
            go(stepIds[0], false);
          },
          { signal: exSignal },
        );
        if (canHover) {
          lineEl.addEventListener(
            "mouseenter",
            function () {
              setLineGroupHover(stepIds, true);
            },
            { signal: exSignal },
          );
          lineEl.addEventListener(
            "mouseleave",
            function () {
              setLineGroupHover(stepIds, false);
            },
            { signal: exSignal },
          );
        }
      });

      stepBtns.forEach(function (btn) {
        var idx = Number(btn.dataset.vtStepBtn);
        btn.addEventListener(
          "click",
          function () {
            go(idx, true);
          },
          { signal: exSignal },
        );
      });

      if (scrubberEl && total >= 1) {
        var stepFromClientX = function (clientX) {
          var rect = scrubberEl.getBoundingClientRect();
          if (rect.width <= 0) return state.step;
          var rel = Math.max(0, Math.min(rect.width - 0.001, clientX - rect.left));
          return Math.min(total, Math.max(1, Math.floor((rel / rect.width) * total) + 1));
        };
        var dragging = false;
        scrubberEl.addEventListener(
          "pointerdown",
          function (event) {
            if (event.button !== 0 && event.pointerType === "mouse") return;
            dragging = true;
            if (scrubberEl.setPointerCapture) {
              try {
                scrubberEl.setPointerCapture(event.pointerId);
              } catch (_err) {
                /* ignore capture errors */
              }
            }
            go(stepFromClientX(event.clientX), true);
          },
          { signal: exSignal },
        );
        scrubberEl.addEventListener(
          "pointermove",
          function (event) {
            if (!dragging) return;
            var targetIdx = stepFromClientX(event.clientX);
            if (isOverview() || state.step !== targetIdx) {
              go(targetIdx, true);
            }
            showTip(targetIdx);
          },
          { signal: exSignal },
        );
        var stopDrag = function (event) {
          dragging = false;
          if (event && event.pointerType !== "mouse") hideTip();
        };
        scrubberEl.addEventListener("pointerup", stopDrag, { signal: exSignal });
        scrubberEl.addEventListener("pointercancel", stopDrag, {
          signal: exSignal,
        });
        if (canHover) {
          scrubberEl.addEventListener("mouseleave", hideTip, {
            signal: exSignal,
          });
        }
      }

      segs.forEach(function (seg) {
        var idx = Number(seg.dataset.vtMark);
        if (canHover) {
          seg.addEventListener(
            "mouseenter",
            function () {
              showTip(idx);
            },
            { signal: exSignal },
          );
        }
      });

      singleBtns.forEach(function (btn) {
        var idx = Number(btn.dataset.vtSingleBtn);
        btn.addEventListener(
          "click",
          function () {
            go(idx, false);
          },
          { signal: exSignal },
        );
      });
      bindGfxContainer(framesWrap, exSignal);
    }

    function appendSigRuns(parentEl, runs, fallbackText) {
      if (!Array.isArray(runs) || !runs.length) {
        parentEl.textContent = fallbackText || "";
        return;
      }
      runs.forEach(function (item) {
        if (typeof item === "string") {
          parentEl.appendChild(document.createTextNode(item));
          return;
        }
        if (Array.isArray(item) && item.length >= 2) {
          var text = String(item[0] || "");
          var href = String(item[1] || "");
          var title = item.length >= 3 ? String(item[2] || "") : "";
          var isExt = /^https?:\/\//i.test(href);
          var link = document.createElement("a");
          link.className = isExt ? "vt-sig-link is-external" : "vt-sig-link";
          link.setAttribute("href", isExt ? href : docBase + href);
          if (title) link.setAttribute("title", title);
          if (isExt) {
            link.setAttribute("target", "_blank");
            link.setAttribute("rel", "noopener noreferrer");
          }
          link.textContent = text;
          parentEl.appendChild(link);
        }
      });
    }

    function createGutterStepButton(step, lineNo, shared) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "vt-code__step";
      btn.dataset.vtStepBtn = String(step.index);
      btn.dataset.vtN = String(step.index);
      btn.dataset.vtLine = String(lineNo);
      if (shared) btn.setAttribute("data-shared", "");
      btn.setAttribute("aria-label", "Step " + step.index + ": " + step.tip);
      btn.textContent = String(step.index);
      return btn;
    }

    function renderExampleDom(example) {
      var exSteps = example.steps || [];
      var exTotal = Math.max(0, exSteps.length - 1);
      var exDenom = Math.max(1, exTotal);
      var stepsByStart = new Map();
      var stepsByLine = new Map();
      exSteps.forEach(function (st) {
        if (st.index > 0 && st.lines && st.lines[0] > 0) {
          var startLine = st.lines[0];
          var group = stepsByStart.get(startLine);
          if (!group) {
            group = [];
            stepsByStart.set(startLine, group);
          }
          group.push(st);
          var endLine = st.lines[1] || startLine;
          for (var ln = startLine; ln <= endLine; ln += 1) {
            var lineList = stepsByLine.get(ln);
            if (!lineList) {
              lineList = [];
              stepsByLine.set(ln, lineList);
            }
            lineList.push(st.index);
          }
        }
      });

      if (variantsBar) {
        variantsBar.innerHTML = "";
        var mEntry = byId.get(example.id);
        var vars = mEntry && Array.isArray(mEntry.variants) ? mEntry.variants : [];
        if (vars.length > 1) {
          variantsBar.hidden = false;
          variantsBar.setAttribute("role", "group");
          variantsBar.setAttribute("aria-label", "Example variants");
          vars.forEach(function (vr) {
            var vBtn = document.createElement("button");
            vBtn.type = "button";
            vBtn.className = "vt-variants__btn";
            vBtn.dataset.vtVariantBtn = String(vr.id);
            vBtn.setAttribute(
              "aria-pressed",
              vr.id === example.variant ? "true" : "false",
            );
            vBtn.textContent = String(vr.label || vr.id);
            variantsBar.appendChild(vBtn);
          });
        } else {
          variantsBar.hidden = true;
        }
      }

      if (codeWrap) {
        var hasShared = false;
        stepsByStart.forEach(function (group) {
          if (group.length > 1) hasShared = true;
        });
        codeWrap.toggleAttribute("data-has-shared", hasShared);
      }

      if (codeBody) {
        codeBody.innerHTML = "";
        (example.codeLines || []).forEach(function (lineHtml, idx) {
          var lineNo = idx + 1;
          var lineEl = document.createElement("div");
          lineEl.className = "vt-code__line";
          lineEl.dataset.vtLine = String(lineNo);
          var lineSteps = stepsByLine.get(lineNo);
          if (lineSteps && lineSteps.length) {
            lineEl.dataset.vtLineStep = lineSteps.join(",");
          }

          var gutter = document.createElement("span");
          gutter.className = "vt-code__gutter";
          var startGroup = stepsByStart.get(lineNo);
          if (startGroup && startGroup.length === 1) {
            gutter.appendChild(createGutterStepButton(startGroup[0], lineNo, false));
          } else if (startGroup && startGroup.length > 1) {
            var groupEl = document.createElement("span");
            groupEl.className = "vt-code__step-group";
            groupEl.dataset.vtLine = String(lineNo);
            groupEl.dataset.sharedCount = String(startGroup.length);
            startGroup.forEach(function (st) {
              groupEl.appendChild(createGutterStepButton(st, lineNo, true));
            });
            gutter.appendChild(groupEl);
          } else {
            var ln = document.createElement("span");
            ln.className = "vt-code__ln";
            ln.setAttribute("aria-hidden", "true");
            ln.textContent = String(lineNo);
            gutter.appendChild(ln);
          }

          var src = document.createElement("span");
          src.className = "vt-code__src";
          src.innerHTML = lineHtml || "&nbsp;";

          lineEl.appendChild(gutter);
          lineEl.appendChild(src);
          codeBody.appendChild(lineEl);
        });
      }

      if (framesWrap) {
        framesWrap.innerHTML = "";
        exSteps.forEach(function (st) {
          framesWrap.appendChild(
            buildStepFrameDom(st, exTotal, example, state.gfxMode),
          );
        });
      }

      if (captionsWrap) {
        captionsWrap.innerHTML = "";
        exSteps.forEach(function (st) {
          var p = document.createElement("p");
          p.className = "vt-player__caption";
          p.dataset.vtCaption = String(st.index);
          p.textContent = st.caption;
          if (st.index !== exTotal) p.setAttribute("data-off", "");
          captionsWrap.appendChild(p);
        });
      }

      if (resultsWrap) {
        resultsWrap.innerHTML = "";
        exSteps.forEach(function (st) {
          var li = document.createElement("li");
          li.className = "vt-inspector__item";
          li.dataset.vtResult = String(st.index);
          if (st.index === exTotal) li.setAttribute("aria-current", "step");
          else li.setAttribute("data-off", "");

          var head = document.createElement("div");
          head.className = "vt-inspector__head";
          var sig = document.createElement("div");
          sig.className = "vt-inspector__sig";

          var callCode = document.createElement("code");
          appendSigRuns(callCode, st.callRefs, st.call);
          var arrow = document.createElement("span");
          arrow.className = "vt-inspector__arrow";
          arrow.setAttribute("aria-hidden", "true");
          arrow.textContent = "\u2192";
          var typeCode = document.createElement("code");
          typeCode.className = "vt-inspector__type";
          appendSigRuns(typeCode, st.returnTypeRefs, st.returnType);

          sig.appendChild(callCode);
          sig.appendChild(arrow);
          sig.appendChild(typeCode);
          head.appendChild(sig);
          li.appendChild(head);

          var isEmptyInit =
            st.index === 0 &&
            st.result &&
            typeof st.result === "object" &&
            !Array.isArray(st.result) &&
            (Object.keys(st.result).length === 0 ||
              (Object.keys(st.result).length === 1 &&
                st.result.ready === false));
          if (isEmptyInit) {
            var emptyNote = document.createElement("p");
            emptyNote.className = "vt-inspector__empty";
            emptyNote.textContent =
              exTotal === 1
                ? "Initial state \u2014 toggle Result to inspect output."
                : "Initial state \u2014 press Play or select a step.";
            li.appendChild(emptyNote);
          } else {
            var jsonBox = document.createElement("div");
            jsonBox.className = "vt-inspector__json highlight";
            var jsonCode = document.createElement("code");
            jsonCode.innerHTML = st.resultHtml || "";
            jsonBox.appendChild(jsonCode);
            li.appendChild(jsonBox);
          }

          if (Array.isArray(st.trace) && st.trace.length > 0) {
            var details = document.createElement("details");
            details.className = "vt-trace";
            var summary = document.createElement("summary");
            var exCode = document.createElement("code");
            exCode.textContent = "explain()";
            summary.appendChild(exCode);
            summary.appendChild(
              document.createTextNode(" \u00b7 " + st.trace.length + " tokens"),
            );
            details.appendChild(summary);

            var ol = document.createElement("ol");
            ol.className = "vt-trace__list";
            st.trace.forEach(function (tok) {
              var item = document.createElement("li");
              var kind = document.createElement("span");
              kind.className = "vt-trace__kind";
              kind.textContent = tok[0];
              var mnem = document.createElement("code");
              mnem.className = "vt-trace__mnem";
              mnem.textContent = tok[1];
              var desc = document.createElement("span");
              desc.className = "vt-trace__sum";
              desc.textContent = tok[2];
              item.appendChild(kind);
              item.appendChild(mnem);
              item.appendChild(desc);
              ol.appendChild(item);
            });
            details.appendChild(ol);
            li.appendChild(details);
          }

          resultsWrap.appendChild(li);
        });
      }

      if (scrubberEl) {
        scrubberEl.innerHTML = "";
        exSteps.forEach(function (st) {
          if (st.index < 1) return;
          var seg = document.createElement("button");
          seg.type = "button";
          seg.className = "vt-scrubber__seg";
          seg.dataset.vtMark = String(st.index);
          seg.tabIndex = -1;
          var segLabel = "Step " + st.index + ": " + st.tip;
          seg.setAttribute("aria-label", segLabel);
          seg.setAttribute("title", segLabel);
          scrubberEl.appendChild(seg);
        });
      }

      lines = Array.from(root.querySelectorAll(".vt-code__line[data-vt-line]"));
      stepBtns = Array.from(root.querySelectorAll("[data-vt-step-btn]"));
      variantBtns = Array.from(root.querySelectorAll("[data-vt-variant-btn]"));
      frames = Array.from(root.querySelectorAll("[data-vt-frame]"));
      captions = Array.from(root.querySelectorAll("[data-vt-caption]"));
      results = Array.from(root.querySelectorAll("[data-vt-result]"));
      segs = Array.from(root.querySelectorAll("[data-vt-mark]"));
      singleBtns = Array.from(root.querySelectorAll("[data-vt-single-btn]"));

      if (codeScroll) codeScroll.scrollTop = 0;
      if (resultsWrap) resultsWrap.scrollTop = 0;
      bindStepControls();
      if (asideFrame) syncAsideFromToc(true);
    }

    function updatePickerSelection(entry, example) {
      var iconKey = (entry && entry.icon) || example.icon || "terminal";
      if (pickerIcon) {
        pickerIcon.innerHTML = iconsMap[iconKey] || iconKey || "";
      }
      if (pickerTitle) pickerTitle.textContent = example.title;
      if (pickerMod) {
        pickerMod.textContent =
          (entry && entry.primaryModule) || example.primaryModule || "";
      }
      if (pickerTrigger) {
        pickerTrigger.setAttribute("aria-label", "Example: " + example.title);
      }
      pickerOptions.forEach(function (opt) {
        var selected = opt.dataset.vtExampleOpt === example.id;
        opt.setAttribute("aria-selected", selected ? "true" : "false");
        var check = opt.querySelector(".vt-picker__check");
        if (check) check.hidden = !selected;
      });
      if (recipeLink) {
        var pageUrl =
          (entry && entry.pageUrl) || example.pageUrl || "";
        if (pageUrl) {
          recipeLink.setAttribute("href", docBase + pageUrl);
          recipeLink.hidden = false;
        } else {
          recipeLink.hidden = true;
        }
      }
    }

    function applyLoadedExample(entry, nextPayload, updateUrl) {
      var curVar = currentExample.variant || "default";
      var nextVar = nextPayload.variant || "default";
      if (
        nextPayload.id !== currentExample.id ||
        nextVar !== curVar
      ) {
        currentExample = nextPayload;
        steps = currentExample.steps || [];
        total = Math.max(0, steps.length - 1);
        renderExampleDom(currentExample);
      }
      updatePickerSelection(entry, currentExample);
      lastRenderedKey = null;
      lastRenderedStep = null;
      lastRenderedOverview = true;
      state.step = total;
      state.overview = total >= 2;
      hideTip();
      render(false);

      if (updateUrl) {
        try {
          var url = new URL(window.location.href);
          var defVar =
            (entry && entry.defaultVariant) || defaultVariant || "default";
          if (currentExample.id === defaultId) {
            url.searchParams.delete("example");
            if (nextVar === defVar) url.searchParams.delete("variant");
            else url.searchParams.set("variant", nextVar);
          } else {
            url.searchParams.set("example", currentExample.id);
            if (nextVar === defVar) url.searchParams.delete("variant");
            else url.searchParams.set("variant", nextVar);
          }
          window.history.replaceState(window.history.state, "", url.toString());
        } catch (_err) {
          /* ignore history errors */
        }
      }
    }

    function selectExample(id, variantId, updateUrl) {
      var entry = byId.get(id);
      if (!entry) {
        clearPendingExample();
        return;
      }
      var variants = Array.isArray(entry.variants) ? entry.variants : [];
      var targetVar =
        variants.find(function (v) {
          return v.id === variantId;
        }) ||
        variants.find(function (v) {
          return v.id === entry.defaultVariant;
        }) ||
        variants[0];

      stop();
      loadSeq += 1;
      var mySeq = loadSeq;
      if (loadCtrl) loadCtrl.abort();
      loadCtrl = new AbortController();

      if (
        id === currentExample.id &&
        targetVar &&
        targetVar.id === (currentExample.variant || "default")
      ) {
        applyLoadedExample(entry, currentExample, updateUrl);
        clearPendingExample();
        return;
      }

      if (!targetVar || !targetVar.url) {
        clearPendingExample();
        return;
      }

      var absUrl = resolveItemUrl(storeBase, targetVar.url);
      if (payloadCache.has(absUrl)) {
        applyLoadedExample(entry, payloadCache.get(absUrl), updateUrl);
        clearPendingExample();
        return;
      }

      root.setAttribute("data-vt-loading", "");
      fetchPayload(absUrl, loadCtrl.signal)
        .then(function (data) {
          if (mySeq !== loadSeq || signal.aborted) return;
          root.removeAttribute("data-vt-loading");
          applyLoadedExample(entry, data, updateUrl);
          clearPendingExample();
        })
        .catch(function (err) {
          if (err && err.name === "AbortError") return;
          root.removeAttribute("data-vt-loading");
          clearPendingExample();
        });
    }

    /* ── Searchable dropdown picker ─────────────────────────────────────── */
    function visibleOptions() {
      return pickerOptions.filter(function (opt) {
        return !opt.hidden;
      });
    }

    function setActiveOption(targetOpt) {
      pickerOptions.forEach(function (opt) {
        opt.classList.toggle("is-active", opt === targetOpt);
      });
      if (pickerInput) {
        if (targetOpt && targetOpt.id) {
          pickerInput.setAttribute("aria-activedescendant", targetOpt.id);
        } else {
          pickerInput.removeAttribute("aria-activedescendant");
        }
      }
      if (targetOpt) {
        targetOpt.scrollIntoView({ block: "nearest" });
      }
    }

    function filterOptions(query) {
      var terms = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
      var shownCount = 0;
      pickerOptions.forEach(function (opt) {
        var hay = opt.dataset.search || "";
        var matches = terms.every(function (term) {
          return hay.indexOf(term) !== -1;
        });
        opt.hidden = !matches;
        if (matches) shownCount += 1;
      });
      pickerGroups.forEach(function (group) {
        var anyVisible = Boolean(
          group.querySelector("[data-vt-example-opt]:not([hidden])"),
        );
        group.hidden = !anyVisible;
      });
      if (pickerCount) {
        pickerCount.textContent = terms.length
          ? shownCount + "/" + pickerOptions.length
          : String(pickerOptions.length);
      }
      if (pickerEmpty) {
        pickerEmpty.hidden = shownCount > 0;
      }
      var visible = visibleOptions();
      var currentVis = visible.find(function (opt) {
        return opt.getAttribute("aria-selected") === "true";
      });
      setActiveOption(currentVis || visible[0] || null);
    }

    function closePicker(focusTrigger) {
      if (picker && picker.open) {
        picker.open = false;
      }
      if (pickerScrim) pickerScrim.hidden = true;
      setBodyScrollLock("sheet", false);
      if (focusTrigger && pickerTrigger) pickerTrigger.focus();
    }

    if (picker) {
      picker.addEventListener(
        "toggle",
        function () {
          if (picker.open) {
            var sheet = isSheetMode();
            if (pickerScrim) pickerScrim.hidden = !sheet;
            setBodyScrollLock("sheet", sheet);
            if (pickerInput) {
              pickerInput.setAttribute("aria-expanded", "true");
              pickerInput.value = "";
              filterOptions("");
              if (canHover && !isCoarsePointer()) {
                requestAnimationFrame(function () {
                  pickerInput.focus();
                });
              }
            }
          } else {
            if (pickerScrim) pickerScrim.hidden = true;
            setBodyScrollLock("sheet", false);
            if (pickerInput) {
              pickerInput.setAttribute("aria-expanded", "false");
              pickerInput.removeAttribute("aria-activedescendant");
            }
          }
        },
        { signal: signal },
      );

      document.addEventListener(
        "click",
        function (event) {
          if (!picker.open) return;
          if (!picker.contains(event.target)) {
            closePicker(false);
          }
        },
        { signal: signal },
      );

      picker.addEventListener(
        "keydown",
        function (event) {
          if (!picker.open) return;
          var visible = visibleOptions();
          if (event.key === "Escape") {
            event.preventDefault();
            closePicker(true);
          } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            if (!visible.length) return;
            var curIdx = visible.findIndex(function (opt) {
              return opt.classList.contains("is-active");
            });
            var delta = event.key === "ArrowDown" ? 1 : -1;
            var nextIdx =
              curIdx < 0
                ? 0
                : (curIdx + delta + visible.length) % visible.length;
            setActiveOption(visible[nextIdx]);
          } else if (
            event.key === "Enter" &&
            document.activeElement === pickerInput
          ) {
            var activeOpt = visible.find(function (opt) {
              return opt.classList.contains("is-active");
            });
            if (activeOpt) {
              event.preventDefault();
              selectExample(activeOpt.dataset.vtExampleOpt, null, true);
              closePicker(true);
            }
          }
        },
        { signal: signal },
      );
    }

    if (pickerInput) {
      pickerInput.addEventListener(
        "input",
        function () {
          filterOptions(pickerInput.value);
        },
        { signal: signal },
      );
    }

    if (pickerClose) {
      pickerClose.addEventListener(
        "click",
        function () {
          closePicker(true);
        },
        { signal: signal },
      );
    }

    if (pickerScrim) {
      pickerScrim.addEventListener(
        "click",
        function () {
          closePicker(false);
        },
        { signal: signal },
      );
    }

    pickerOptions.forEach(function (opt) {
      var prefetchThis = function () {
        var entry = byId.get(opt.dataset.vtExampleOpt);
        if (!entry || !Array.isArray(entry.variants) || !entry.variants[0]) return;
        if (entry.variants[0].url) {
          prefetchUrl(resolveItemUrl(storeBase, entry.variants[0].url));
        }
      };
      opt.addEventListener(
        "click",
        function () {
          selectExample(opt.dataset.vtExampleOpt, null, true);
          closePicker(true);
        },
        { signal: signal },
      );
      if (canHover) {
        opt.addEventListener("pointerenter", prefetchThis, { signal: signal });
      }
      opt.addEventListener("focus", prefetchThis, { signal: signal });
    });

    if (diceBtn) {
      diceBtn.addEventListener(
        "click",
        function () {
          if (entries.length < 2) return;
          var pool = entries.filter(function (ex) {
            return ex.id !== currentExample.id;
          });
          var picked = pool[Math.floor(Math.random() * pool.length)];
          if (picked) {
            closePicker(false);
            selectExample(picked.id, null, true);
          }
        },
        { signal: signal },
      );
    }

    /* ── Preview toggle, copy, transport & keyboard ─────────────────────── */
    function applyPreviewVisibility(hidden) {
      var label = hidden ? "Show preview" : "Hide preview";
      root.toggleAttribute("data-preview-hidden", hidden);
      document.documentElement.toggleAttribute(
        "data-vt-preview-hidden",
        hidden,
      );
      if (togglePreviewBtn) {
        togglePreviewBtn.setAttribute("aria-pressed", String(hidden));
        togglePreviewBtn.setAttribute("aria-label", label);
        togglePreviewBtn.setAttribute("title", label);
      }
      if (previewLabel) {
        previewLabel.textContent = label;
      }
    }

    try {
      applyPreviewVisibility(localStorage.getItem(PREVIEW_KEY) === "1");
    } catch (_err) {
      applyPreviewVisibility(false);
    }

    if (playBtn) {
      playBtn.addEventListener("click", togglePlay, { signal: signal });
    }
    if (backBtn) {
      backBtn.addEventListener(
        "click",
        function () {
          if (isOverview()) return;
          go(state.step - 1, true);
        },
        { signal: signal },
      );
    }
    if (forwardBtn) {
      forwardBtn.addEventListener(
        "click",
        function () {
          go(isOverview() ? Math.min(1, total) : state.step + 1, true);
        },
        { signal: signal },
      );
    }
    if (codeBody) {
      codeBody.addEventListener(
        "mouseup",
        function () {
          if (!state.playing) return;
          var sel = window.getSelection ? window.getSelection() : null;
          if (sel && !sel.isCollapsed) {
            stop();
            render(false);
          }
        },
        { signal: signal },
      );
    }

    if (togglePreviewBtn) {
      togglePreviewBtn.addEventListener(
        "click",
        function () {
          var nextHidden = !root.hasAttribute("data-preview-hidden");
          applyPreviewVisibility(nextHidden);
          try {
            localStorage.setItem(PREVIEW_KEY, nextHidden ? "1" : "0");
          } catch (_err) {
            /* ignore storage errors */
          }
        },
        { signal: signal },
      );
    }

    function flashCopyStatus(label) {
      if (copyBtn) {
        copyBtn.setAttribute(
          "data-vt-copied",
          label === "Copied" ? "true" : "false",
        );
        copyBtn.setAttribute(
          "title",
          label === "Copied"
            ? "Copied"
            : label === "Failed"
              ? "Copy failed"
              : "Copy example code",
        );
      }
      if (!copyLabel) return;
      copyLabel.textContent = label;
      if (copyTimer !== null) clearTimeout(copyTimer);
      copyTimer = setTimeout(function () {
        copyLabel.textContent = "Copy";
        if (copyBtn) {
          copyBtn.removeAttribute("data-vt-copied");
          copyBtn.setAttribute("title", "Copy example code");
        }
      }, 1500);
    }

    function fallbackCopyText(text) {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      var ok = false;
      try {
        ok = document.execCommand("copy");
      } catch (_err) {
        ok = false;
      }
      document.body.removeChild(ta);
      return ok;
    }

    if (copyBtn && copyLabel) {
      copyBtn.addEventListener(
        "click",
        function () {
          var sourceText = currentExample.source || "";
          if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(sourceText).then(
              function () {
                flashCopyStatus("Copied");
              },
              function () {
                flashCopyStatus(fallbackCopyText(sourceText) ? "Copied" : "Failed");
              },
            );
          } else {
            flashCopyStatus(fallbackCopyText(sourceText) ? "Copied" : "Failed");
          }
        },
        { signal: signal },
      );
    }

    function syncExpandedUi() {
      var active =
        document.fullscreenElement === root ||
        root.hasAttribute("data-vt-expanded");
      setBodyScrollLock("expanded", root.hasAttribute("data-vt-expanded"));
      if (fsBtn) {
        fsBtn.setAttribute("aria-pressed", active ? "true" : "false");
        fsBtn.setAttribute(
          "aria-label",
          active ? "Exit full screen" : "Enter full screen",
        );
      }
    }

    function toggleFullscreen() {
      if (document.fullscreenElement === root) {
        if (document.exitFullscreen) {
          document.exitFullscreen().catch(function () {
            root.removeAttribute("data-vt-expanded");
            syncExpandedUi();
          });
        }
        return;
      }
      if (root.hasAttribute("data-vt-expanded")) {
        root.removeAttribute("data-vt-expanded");
        syncExpandedUi();
        return;
      }
      var activateFallback = function () {
        if (
          document.fullscreenElement !== root &&
          !root.hasAttribute("data-vt-expanded")
        ) {
          root.setAttribute("data-vt-expanded", "");
          syncExpandedUi();
        }
      };
      if (document.fullscreenEnabled && root.requestFullscreen) {
        var req = root.requestFullscreen();
        var fallbackTimer = setTimeout(activateFallback, 120);
        if (req && typeof req.then === "function") {
          req.then(
            function () {
              clearTimeout(fallbackTimer);
              if (document.fullscreenElement !== root) activateFallback();
            },
            function () {
              clearTimeout(fallbackTimer);
              activateFallback();
            },
          );
        }
      } else {
        activateFallback();
      }
    }

    if (fsBtn) {
      fsBtn.addEventListener("click", toggleFullscreen, { signal: signal });
      document.addEventListener("fullscreenchange", syncExpandedUi, {
        signal: signal,
      });
    }

    root.addEventListener(
      "keydown",
      function (event) {
        var target = event.target;
        if (picker && picker.contains(target)) return;
        if (
          event.key === "Escape" &&
          root.hasAttribute("data-vt-expanded")
        ) {
          event.preventDefault();
          root.removeAttribute("data-vt-expanded");
          syncExpandedUi();
          return;
        }
        var isSteppingTarget =
          target === stage ||
          target === scrubberEl ||
          (target && target.classList && target.classList.contains("vt-code__step"));
        if (!isSteppingTarget) return;

        if (event.key === "ArrowLeft") {
          event.preventDefault();
          if (!isOverview()) go(state.step - 1, true);
        } else if (event.key === "ArrowRight") {
          event.preventDefault();
          go(isOverview() ? Math.min(1, total) : state.step + 1, true);
        } else if (event.key === "Home") {
          event.preventDefault();
          go(0, true);
        } else if (event.key === "End") {
          event.preventDefault();
          go(total, true);
        } else if (event.key === " " && target === stage) {
          event.preventDefault();
          togglePlay();
        } else if (
          (event.key === "f" || event.key === "F") &&
          !event.ctrlKey &&
          !event.metaKey &&
          !event.altKey
        ) {
          event.preventDefault();
          toggleFullscreen();
        }
      },
      { signal: signal },
    );

    bindStepControls();

    var initialTriggered = false;
    try {
      var params = new URLSearchParams(window.location.search);
      var qEx = params.get("example");
      var qVar = params.get("variant");
      var wantEx = qEx && byId.has(qEx) ? qEx : currentExample.id;
      var wantEntry = byId.get(wantEx);
      var wantVar =
        qVar &&
        wantEntry &&
        (wantEntry.variants || []).some(function (v) {
          return v.id === qVar;
        })
          ? qVar
          : currentExample.variant;
      if (
        wantEx !== currentExample.id ||
        (wantVar && wantVar !== currentExample.variant)
      ) {
        document.documentElement.setAttribute("data-vt-example-pending", "");
        selectExample(wantEx, wantVar, false);
        initialTriggered = true;
      }
    } catch (_err) {
      /* ignore URL parse errors */
    }

    if (!initialTriggered) {
      render(false);
      clearPendingExample();
    }
    bindAsideElements();
    root.setAttribute("data-vt-live", "");
  }

  var filterCtrl = null;

  function initRecipeFilter() {
    if (filterCtrl) filterCtrl.abort();
    var input = document.querySelector("[data-vt-recipe-filter]");
    if (!input) return;
    filterCtrl = new AbortController();
    var countEl = document.querySelector("[data-vt-recipe-filter-count]");
    var emptyEl = document.querySelector("[data-vt-recipe-filter-empty]");
    var cards = Array.from(document.querySelectorAll(".vt-dir-card")).map(
      function (card) {
        var searchNode = card.querySelector("[data-vt-recipe-search]");
        var gridCol = card.closest(".sd-col") || card;
        return {
          col: gridCol,
          text: searchNode
            ? (searchNode.dataset.vtRecipeSearch || "").toLowerCase()
            : (card.textContent || "").toLowerCase(),
        };
      },
    );
    var grids = Array.from(document.querySelectorAll(".sd-container-fluid"));

    function applyFilter() {
      var terms = (input.value || "")
        .toLowerCase()
        .trim()
        .split(/\s+/)
        .filter(Boolean);
      var shown = 0;
      cards.forEach(function (item) {
        var match =
          !terms.length ||
          terms.every(function (term) {
            return item.text.indexOf(term) !== -1;
          });
        item.col.hidden = !match;
        if (match) shown += 1;
      });
      grids.forEach(function (grid) {
        var cols = Array.from(grid.querySelectorAll(".sd-col"));
        var anyVisible = cols.some(function (col) {
          return !col.hidden;
        });
        grid.hidden = !anyVisible;
        var section = grid.closest("section");
        if (section && section.tagName === "SECTION") {
          var hasHeading = section.querySelector("h2");
          if (hasHeading) section.hidden = !anyVisible;
        }
      });
      if (countEl) {
        countEl.textContent = terms.length
          ? shown + "/" + cards.length + " recipes"
          : cards.length + " recipes";
      }
      if (emptyEl) {
        emptyEl.hidden = shown > 0;
      }
    }

    input.addEventListener("input", applyFilter, {
      signal: filterCtrl.signal,
    });
  }

  function closeMobileDrawers() {
    ["__navigation", "__toc"].forEach(function (id) {
      var toggle = document.getElementById(id);
      if (toggle && toggle.checked) toggle.checked = false;
    });
  }

  function syncMobileTocToggle() {
    var drawer = document.querySelector(".toc-drawer");
    var hasToc = Boolean(drawer && !drawer.classList.contains("no-toc"));
    document
      .querySelectorAll(".mobile-header .toc-header-icon")
      .forEach(function (el) {
        el.classList.toggle("no-toc", !hasToc);
      });
  }

  function initPlayers() {
    Array.from(activePlayers).forEach(function (entry) {
      if (!entry.root.isConnected) {
        entry.ac.abort();
      }
    });
    syncMobileTocToggle();
    var players = Array.from(document.querySelectorAll("[data-vt-player]"));
    var hasWide = players.some(function (p) {
      return !p.hasAttribute("data-vt-compact");
    });
    document.documentElement.toggleAttribute(
      "data-vt-player-page",
      players.length > 0,
    );
    document.documentElement.toggleAttribute("data-vt-player-wide", hasWide);
    if (!players.length) {
      clearPendingExample();
    }
    players.forEach(function (p) {
      bindPlayer(p);
      if (typeof p.__vtBindAside === "function") {
        p.__vtBindAside();
      }
    });
    initRecipeFilter();
  }

  window.__vtInitPlayers = initPlayers;
  initPlayers();
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initPlayers, { once: true });
  }
  document.addEventListener("gp-sphinx:navigated", function () {
    closeMobileDrawers();
    initPlayers();
  });
})();
