/**
 * Interactive searchable libvt front-page examples player.
 * Progressive enhancement with gp-sphinx SPA navigation support.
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

  function isSheetMode() {
    return (
      typeof window.matchMedia === "function" &&
      window.matchMedia(
        "(max-width: 34rem), (max-height: 32rem) and (orientation: landscape)",
      ).matches
    );
  }

  function bindPlayer(root) {
    if (root.hasAttribute("data-vt-live") && controllers.has(root)) return;

    var prev = controllers.get(root);
    if (prev) prev.abort();

    var catalogEl = root.querySelector("[data-vt-catalog]");
    if (!catalogEl) return;

    var catalog;
    try {
      catalog = JSON.parse(catalogEl.textContent || "{}");
    } catch (_err) {
      return;
    }

    var examples = Array.isArray(catalog.examples) ? catalog.examples : [];
    if (!examples.length) return;

    var byId = new Map();
    examples.forEach(function (ex) {
      byId.set(ex.id, ex);
    });
    var defaultId = catalog.defaultId || examples[0].id;

    var ac = new AbortController();
    var signal = ac.signal;
    controllers.set(root, ac);

    var stage = root.querySelector("[data-vt-stage]");
    var codeWrap = root.querySelector(".vt-code");
    var codeRail = root.querySelector("[data-vt-code-rail]");
    var codeRailIn = root.querySelector("[data-vt-code-rail-in]");
    var codeScroll = root.querySelector("[data-vt-code-scroll]");
    var codeBody = root.querySelector("[data-vt-code-body]");
    var framesWrap = root.querySelector("[data-vt-frames]");
    var captionsWrap = root.querySelector("[data-vt-captions]");
    var resultsWrap = root.querySelector("[data-vt-results]");
    var dotsWrap = root.querySelector("[data-vt-dots]");
    var fill = root.querySelector("[data-vt-fill]");
    var countEl = root.querySelector("[data-vt-count]");
    var tipEl = root.querySelector("[data-vt-tip]");
    var railEl = root.querySelector("[data-vt-rail]");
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
    var togglePreviewBtn = root.querySelector("[data-vt-toggle-preview]");
    var previewLabel = root.querySelector("[data-vt-preview-label]");

    var picker = root.querySelector("[data-vt-picker]");
    var pickerTrigger = root.querySelector(".vt-picker__trigger");
    var pickerIcon = root.querySelector("[data-vt-picker-icon]");
    var pickerTitle = root.querySelector("[data-vt-picker-title]");
    var pickerInput = root.querySelector("[data-vt-picker-input]");
    var pickerCount = root.querySelector("[data-vt-picker-count]");
    var pickerEmpty = root.querySelector("[data-vt-picker-empty]");
    var pickerClose = root.querySelector("[data-vt-picker-close]");
    var pickerScrim = root.querySelector("[data-vt-picker-scrim]");
    var pickerOptions = Array.from(
      root.querySelectorAll("[data-vt-example-opt]"),
    );
    var diceBtn = root.querySelector("[data-vt-random]");

    var currentExample = byId.get(defaultId) || examples[0];
    var steps = currentExample.steps || [];
    var total = Math.max(0, steps.length - 1);

    var lines = Array.from(root.querySelectorAll(".vt-code__line[data-vt-line]"));
    var stepBtns = Array.from(root.querySelectorAll("[data-vt-step-btn]"));
    var frames = Array.from(root.querySelectorAll("[data-vt-frame]"));
    var captions = Array.from(root.querySelectorAll("[data-vt-caption]"));
    var results = Array.from(root.querySelectorAll("[data-vt-result]"));
    var dots = Array.from(root.querySelectorAll("[data-vt-mark]"));

    var stepCtrl = null;
    var timer = null;
    var copyTimer = null;
    var rollTimer = null;
    var flashTimer = null;
    var lastRenderedExampleId = null;
    var lastRenderedStep = null;
    var lastRenderedRest = true;
    var railObserver = null;
    var canHover = supportsHover();

    var state = {
      step: total,
      hover: null,
      playing: false,
      rest: true,
    };

    function followRail() {
      if (!codeRail || !codeRailIn || !codeScroll) return;
      var scrollbarH = Math.max(
        0,
        codeScroll.offsetHeight - codeScroll.clientHeight,
      );
      codeRail.style.bottom = scrollbarH + "px";
      codeRailIn.style.transform = "translateY(" + -codeScroll.scrollTop + "px)";
    }

    function placeRail() {
      if (!codeRail || !codeRailIn || !codeScroll) return;
      if (codeScroll.clientHeight === 0) return;
      var origin = codeScroll.getBoundingClientRect().top - codeScroll.scrollTop;
      Array.from(codeRailIn.children).forEach(function (item) {
        var lineNo = Number(item.dataset.vtLine);
        var lineEl = lineNo > 0 ? lines[lineNo - 1] : null;
        if (!lineEl) return;
        var box = lineEl.getBoundingClientRect();
        if (box.height === 0) return;
        var y = box.top - origin + (box.height - item.offsetHeight) / 2;
        item.style.setProperty("--vt-y", y + "px");
      });
      followRail();
      codeRail.setAttribute("data-vt-placed", "");
    }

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
      if (!prevFrame || !nextFrame) return;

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
        flashTimer = setTimeout(clearChangedCells, 480);
      }
    }

    function stop() {
      state.playing = false;
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
    }

    signal.addEventListener("abort", function () {
      stop();
      if (stepCtrl) stepCtrl.abort();
      if (railObserver) railObserver.disconnect();
      if (copyTimer !== null) clearTimeout(copyTimer);
      if (rollTimer !== null) clearTimeout(rollTimer);
      if (flashTimer !== null) clearTimeout(flashTimer);
    });

    function shownStep() {
      if (state.hover !== null) return state.hover;
      return state.step;
    }

    function isAtRest() {
      return state.rest && state.hover === null;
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

    function showTip(dot, index) {
      if (!tipEl || !railEl || !steps[index]) return;
      tipEl.textContent =
        index === 0
          ? "0: Before first call"
          : index + ": " + steps[index].tip;
      tipEl.hidden = false;
      var railRect = railEl.getBoundingClientRect();
      var dotRect = dot.getBoundingClientRect();
      var tipWidth = tipEl.getBoundingClientRect().width;
      var half = tipWidth / 2;
      var minX = Math.min(half, railRect.width / 2);
      var maxX = Math.max(minX, railRect.width - half);
      var center = dotRect.left + dotRect.width / 2 - railRect.left;
      var clamped = Math.max(minX, Math.min(maxX, center));
      tipEl.style.setProperty("--vt-tip-x", clamped + "px");
    }

    function hideTip() {
      if (tipEl) tipEl.hidden = true;
    }

    function render(shouldScroll) {
      var shown = shownStep();
      var rest = isAtRest();
      var stepInfo = steps[shown];
      var range = !rest && stepInfo ? stepInfo.lines : [0, 0];

      var prevExampleId = lastRenderedExampleId;
      var prevStep = lastRenderedStep;
      var prevRest = lastRenderedRest;

      if (codeWrap) {
        codeWrap.classList.toggle("is-stepping", !rest);
      }

      frames.forEach(function (el) {
        var isCurrent = Number(el.dataset.vtFrame) === shown;
        el.toggleAttribute("data-off", !isCurrent);
        if (isCurrent) {
          if (termLabel && el.dataset.size) {
            termLabel.textContent = "Terminal " + el.dataset.size;
          }
          if (cursorPill && el.dataset.cursor) {
            cursorPill.textContent = "cur " + el.dataset.cursor;
          }
          if (syncPill) {
            syncPill.hidden = el.dataset.sync !== "true";
          }
        }
      });

      if (
        prevExampleId === currentExample.id &&
        !prevRest &&
        prevStep !== null &&
        prevStep !== shown
      ) {
        flashChangedCells(prevStep, shown);
      } else {
        clearChangedCells();
      }
      lastRenderedExampleId = currentExample.id;
      lastRenderedStep = shown;
      lastRenderedRest = rest;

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
          !rest && range[0] > 0 && lineNo >= range[0] && lineNo <= range[1];
        var isHover = inRange && state.hover !== null;
        lineEl.classList.toggle("is-current", inRange && !isHover);
        lineEl.classList.toggle("is-hover", isHover);
      });

      stepBtns.forEach(function (btn) {
        var idx = Number(btn.dataset.vtStepBtn);
        var active = !rest && idx === shown;
        var hovered = !rest && state.hover === idx;
        btn.classList.toggle("is-current", active);
        btn.classList.toggle("is-hover", hovered);
        if (active) btn.setAttribute("aria-current", "step");
        else btn.removeAttribute("aria-current");
      });

      dots.forEach(function (dot) {
        var idx = Number(dot.dataset.vtMark);
        var done = rest ? idx < shown : idx <= shown;
        var current = !rest && idx === shown;
        dot.classList.toggle("is-done", done);
        dot.classList.toggle("is-rest", rest && idx === shown);
        dot.classList.toggle("is-current", current);
        if (idx === shown) dot.setAttribute("aria-current", "step");
        else dot.removeAttribute("aria-current");
      });

      if (fill) {
        var pct = total === 0 ? 0 : rest ? 100 : (shown / total) * 100;
        fill.style.width = pct.toFixed(4) + "%";
      }

      if (countEl) {
        countEl.textContent = shown + "/" + total;
      }

      if (playBtn) {
        var playState = state.playing
          ? "pause"
          : !rest && state.step >= total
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
        backBtn.disabled = !rest && state.step <= 0;
      }
      if (forwardBtn) {
        forwardBtn.disabled = !rest && state.step >= total;
      }

      if (shouldScroll && !rest && state.hover === null) {
        scrollLinesIntoView(stepInfo);
      }
    }

    function go(nextStep, shouldScroll) {
      stop();
      state.rest = false;
      state.hover = null;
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
        state.rest = false;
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
      if (state.playing) {
        stop();
        render(false);
        return;
      }
      state.hover = null;
      if (state.rest || state.step >= total) {
        state.step = Math.min(1, total);
      }
      state.rest = false;
      state.playing = true;
      render(true);
      tick();
    }

    function bindStepControls() {
      if (stepCtrl) stepCtrl.abort();
      stepCtrl = new AbortController();
      var exSignal = stepCtrl.signal;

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
            if (event.target.closest(".vt-code__step, .vt-code__step-group")) {
              return;
            }
            var sel = window.getSelection ? window.getSelection() : null;
            if (sel && !sel.isCollapsed) return;
            var activeIdx = state.rest ? -1 : stepIds.indexOf(state.step);
            var targetStep =
              activeIdx >= 0
                ? stepIds[(activeIdx + 1) % stepIds.length]
                : stepIds[0];
            go(targetStep, false);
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
        if (canHover) {
          btn.addEventListener(
            "mouseenter",
            function () {
              state.hover = idx;
              render(false);
            },
            { signal: exSignal },
          );
          btn.addEventListener(
            "mouseleave",
            function () {
              if (state.hover === idx) {
                state.hover = null;
                render(false);
              }
            },
            { signal: exSignal },
          );
        }
      });

      dots.forEach(function (dot) {
        var idx = Number(dot.dataset.vtMark);
        dot.addEventListener(
          "click",
          function () {
            go(idx, true);
          },
          { signal: exSignal },
        );
        if (canHover) {
          dot.addEventListener(
            "mouseenter",
            function () {
              state.hover = idx;
              showTip(dot, idx);
              render(false);
            },
            { signal: exSignal },
          );
          dot.addEventListener(
            "mouseleave",
            function () {
              if (state.hover === idx) state.hover = null;
              hideTip();
              render(false);
            },
            { signal: exSignal },
          );
        }
        dot.addEventListener(
          "focus",
          function () {
            showTip(dot, idx);
          },
          { signal: exSignal },
        );
        dot.addEventListener("blur", hideTip, { signal: exSignal });
      });
    }

    function createBeadButton(step, lineNo, shared) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "vt-code__step";
      btn.dataset.vtStepBtn = String(step.index);
      btn.dataset.vtN = String(step.index);
      btn.dataset.vtLine = String(lineNo);
      if (shared) btn.setAttribute("data-shared", "");
      btn.setAttribute("aria-label", "Step " + step.index + ": " + step.tip);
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

          var src = document.createElement("span");
          src.className = "vt-code__src";
          src.innerHTML = lineHtml || "&nbsp;";

          lineEl.appendChild(src);
          codeBody.appendChild(lineEl);
        });
      }

      if (codeRail && codeRailIn) {
        codeRail.removeAttribute("data-vt-placed");
        codeRailIn.innerHTML = "";
        stepsByStart.forEach(function (group, lineNo) {
          if (group.length === 1) {
            codeRailIn.appendChild(createBeadButton(group[0], lineNo, false));
          } else {
            var groupEl = document.createElement("div");
            groupEl.className = "vt-code__step-group";
            groupEl.dataset.vtLine = String(lineNo);
            groupEl.dataset.sharedCount = String(group.length);
            group.forEach(function (st) {
              groupEl.appendChild(createBeadButton(st, lineNo, true));
            });
            codeRailIn.appendChild(groupEl);
          }
        });
      }

      if (framesWrap) {
        framesWrap.innerHTML = "";
        example.steps.forEach(function (st) {
          var fr = st.frame;
          var frameEl = document.createElement("div");
          frameEl.className = "vt-term__frame";
          frameEl.dataset.vtFrame = String(fr.step);
          frameEl.dataset.size = fr.rows + "x" + fr.cols;
          frameEl.dataset.cursor = "(" + fr.cursor[0] + ", " + fr.cursor[1] + ")";
          frameEl.dataset.sync = fr.sync ? "true" : "false";
          frameEl.style.setProperty("--vt-cols", String(fr.cols));
          frameEl.setAttribute("role", "img");
          frameEl.setAttribute("aria-label", fr.aria || "Terminal");
          if (fr.step !== exTotal) frameEl.setAttribute("data-off", "");

          var gridEl = document.createElement("div");
          gridEl.className = "vt-term__grid";
          (fr.grid || []).forEach(function (row) {
            var rowEl = document.createElement("div");
            rowEl.className = "vt-term__row";
            row.forEach(function (cell) {
              var hasLink = typeof cell !== "string" && Boolean(cell[4]);
              var cellEl = document.createElement(hasLink ? "a" : "span");
              if (typeof cell === "string") {
                cellEl.className = "vt-cell";
                cellEl.textContent = cell;
              } else {
                cellEl.textContent = cell[0];
                if (cell[1]) cellEl.setAttribute("style", cell[1]);
                cellEl.className = cell[2] ? "vt-cell " + cell[2] : "vt-cell";
                if (hasLink) {
                  cellEl.setAttribute("href", cell[4]);
                  cellEl.setAttribute("target", "_blank");
                  cellEl.setAttribute("rel", "noopener noreferrer");
                  cellEl.setAttribute("title", cell[4]);
                }
              }
              rowEl.appendChild(cellEl);
            });
            gridEl.appendChild(rowEl);
          });
          frameEl.appendChild(gridEl);
          framesWrap.appendChild(frameEl);
        });
      }

      if (captionsWrap) {
        captionsWrap.innerHTML = "";
        example.steps.forEach(function (st) {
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
        example.steps.forEach(function (st) {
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
          callCode.textContent = st.call;
          var arrow = document.createElement("span");
          arrow.className = "vt-inspector__arrow";
          arrow.setAttribute("aria-hidden", "true");
          arrow.textContent = "->";
          var typeCode = document.createElement("code");
          typeCode.className = "vt-inspector__type";
          typeCode.textContent = st.returnType;

          sig.appendChild(callCode);
          sig.appendChild(arrow);
          sig.appendChild(typeCode);
          head.appendChild(sig);
          li.appendChild(head);

          var jsonBox = document.createElement("div");
          jsonBox.className = "vt-inspector__json highlight";
          var jsonCode = document.createElement("code");
          jsonCode.innerHTML = st.resultHtml || "";
          jsonBox.appendChild(jsonCode);
          li.appendChild(jsonBox);

          if (Array.isArray(st.trace) && st.trace.length > 0) {
            var details = document.createElement("details");
            details.className = "vt-trace";
            var summary = document.createElement("summary");
            summary.appendChild(
              document.createTextNode(st.trace.length + " decoded VT tokens ("),
            );
            var exCode = document.createElement("code");
            exCode.textContent = "explain()";
            summary.appendChild(exCode);
            summary.appendChild(document.createTextNode(")"));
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

      if (dotsWrap) {
        dotsWrap.innerHTML = "";
        example.steps.forEach(function (st) {
          var dot = document.createElement("button");
          dot.type = "button";
          dot.className = "vt-controls__dot";
          if (st.index < exTotal) dot.classList.add("is-done");
          else if (st.index === exTotal) dot.classList.add("is-rest");
          dot.dataset.vtMark = String(st.index);
          dot.setAttribute("aria-label", "Step " + st.index + ": " + st.tip);
          if (st.index === exTotal) dot.setAttribute("aria-current", "step");
          dot.style.left = ((st.index / exDenom) * 100).toFixed(4) + "%";
          dotsWrap.appendChild(dot);
        });
      }

      lines = Array.from(root.querySelectorAll(".vt-code__line[data-vt-line]"));
      stepBtns = Array.from(root.querySelectorAll("[data-vt-step-btn]"));
      frames = Array.from(root.querySelectorAll("[data-vt-frame]"));
      captions = Array.from(root.querySelectorAll("[data-vt-caption]"));
      results = Array.from(root.querySelectorAll("[data-vt-result]"));
      dots = Array.from(root.querySelectorAll("[data-vt-mark]"));

      if (codeScroll) codeScroll.scrollTop = 0;
      if (resultsWrap) resultsWrap.scrollTop = 0;
      bindStepControls();
      placeRail();
    }

    function updatePickerSelection(example) {
      if (pickerIcon) pickerIcon.innerHTML = example.icon || "";
      if (pickerTitle) pickerTitle.textContent = example.title;
      if (pickerTrigger) {
        pickerTrigger.setAttribute("aria-label", "Example: " + example.title);
      }
      if (termLabel) {
        var openFr =
          example.steps && example.steps.length
            ? example.steps[example.steps.length - 1].frame
            : null;
        termLabel.textContent = openFr
          ? "Terminal " + openFr.rows + "x" + openFr.cols
          : "Terminal " + example.rows + "x" + example.cols;
      }
      pickerOptions.forEach(function (opt) {
        var selected = opt.dataset.vtExampleOpt === example.id;
        opt.setAttribute("aria-selected", selected ? "true" : "false");
        var check = opt.querySelector(".vt-picker__check");
        if (check) check.hidden = !selected;
      });
    }

    function selectExample(id, updateUrl) {
      var next = byId.get(id);
      if (!next) return;
      stop();
      if (next.id !== currentExample.id) {
        currentExample = next;
        steps = currentExample.steps || [];
        total = Math.max(0, steps.length - 1);
        renderExampleDom(currentExample);
      }
      updatePickerSelection(currentExample);
      lastRenderedExampleId = null;
      lastRenderedStep = null;
      lastRenderedRest = true;
      state.step = total;
      state.hover = null;
      state.rest = true;
      hideTip();
      render(false);

      if (updateUrl) {
        try {
          var url = new URL(window.location.href);
          if (currentExample.id === defaultId) {
            url.searchParams.delete("example");
          } else {
            url.searchParams.set("example", currentExample.id);
          }
          window.history.replaceState(window.history.state, "", url.toString());
        } catch (_err) {
          /* ignore history errors */
        }
      }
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
      if (focusTrigger && pickerTrigger) pickerTrigger.focus();
    }

    if (picker) {
      picker.addEventListener(
        "toggle",
        function () {
          if (picker.open) {
            if (pickerScrim) pickerScrim.hidden = !isSheetMode();
            if (pickerInput) {
              pickerInput.value = "";
              filterOptions("");
              if (canHover) {
                requestAnimationFrame(function () {
                  pickerInput.focus();
                });
              }
            }
          } else if (pickerScrim) {
            pickerScrim.hidden = true;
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
              selectExample(activeOpt.dataset.vtExampleOpt, true);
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
      opt.addEventListener(
        "click",
        function () {
          selectExample(opt.dataset.vtExampleOpt, true);
          closePicker(true);
        },
        { signal: signal },
      );
    });

    if (diceBtn) {
      var clearRolling = function () {
        if (rollTimer !== null) {
          clearTimeout(rollTimer);
          rollTimer = null;
        }
        diceBtn.classList.remove("vt-reroll--rolling");
      };
      diceBtn.addEventListener(
        "click",
        function () {
          clearRolling();
          void diceBtn.offsetWidth;
          diceBtn.classList.add("vt-reroll--rolling");
          rollTimer = setTimeout(clearRolling, 340);
          if (examples.length < 2) return;
          var pool = examples.filter(function (ex) {
            return ex.id !== currentExample.id;
          });
          var picked = pool[Math.floor(Math.random() * pool.length)];
          if (picked) {
            closePicker(false);
            selectExample(picked.id, true);
          }
        },
        { signal: signal },
      );
      diceBtn.addEventListener(
        "animationend",
        function (event) {
          if (event.target === diceBtn) {
            clearRolling();
          }
        },
        { signal: signal },
      );
    }

    /* ── Preview toggle, copy, transport & keyboard ─────────────────────── */
    function applyPreviewVisibility(hidden) {
      root.toggleAttribute("data-preview-hidden", hidden);
      document.documentElement.toggleAttribute(
        "data-vt-preview-hidden",
        hidden,
      );
      if (togglePreviewBtn) {
        togglePreviewBtn.setAttribute("aria-pressed", String(hidden));
      }
      if (previewLabel) {
        previewLabel.textContent = hidden ? "Show preview" : "Hide preview";
      }
      placeRail();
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
          go(state.rest ? Math.max(0, total - 1) : state.step - 1, true);
        },
        { signal: signal },
      );
    }
    if (forwardBtn) {
      forwardBtn.addEventListener(
        "click",
        function () {
          go(state.rest ? Math.min(1, total) : state.step + 1, true);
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

    if (copyBtn && copyLabel) {
      copyBtn.addEventListener(
        "click",
        function () {
          if (!navigator.clipboard || !navigator.clipboard.writeText) return;
          navigator.clipboard.writeText(currentExample.source || "").then(
            function () {
              copyLabel.textContent = "Copied";
              if (copyTimer !== null) clearTimeout(copyTimer);
              copyTimer = setTimeout(function () {
                copyLabel.textContent = "Copy";
              }, 1500);
            },
            function () {},
          );
        },
        { signal: signal },
      );
    }

    if (fsBtn) {
      if (!document.fullscreenEnabled || !root.requestFullscreen) {
        fsBtn.hidden = true;
      } else {
        fsBtn.addEventListener(
          "click",
          function () {
            if (document.fullscreenElement === root) {
              document.exitFullscreen().catch(function () {});
            } else {
              root.requestFullscreen().catch(function () {});
            }
          },
          { signal: signal },
        );
      }
    }

    root.addEventListener(
      "keydown",
      function (event) {
        var target = event.target;
        if (picker && picker.contains(target)) return;
        var inStage = target === stage || root.contains(target);
        if (!inStage) return;

        if (event.key === "ArrowLeft") {
          event.preventDefault();
          go(state.rest ? Math.max(0, total - 1) : state.step - 1, true);
        } else if (event.key === "ArrowRight") {
          event.preventDefault();
          go(state.rest ? Math.min(1, total) : state.step + 1, true);
        } else if (event.key === "Home") {
          event.preventDefault();
          go(0, true);
        } else if (event.key === "End") {
          event.preventDefault();
          go(total, true);
        } else if (event.key === " " && target === stage) {
          event.preventDefault();
          togglePlay();
        }
      },
      { signal: signal },
    );

    if (codeScroll) {
      codeScroll.addEventListener("scroll", followRail, {
        passive: true,
        signal: signal,
      });
      if (typeof ResizeObserver === "function") {
        railObserver = new ResizeObserver(placeRail);
        railObserver.observe(codeScroll);
      }
    }

    bindStepControls();

    var initialRendered = false;
    try {
      var initialId = new URLSearchParams(window.location.search).get(
        "example",
      );
      if (initialId && byId.has(initialId) && initialId !== currentExample.id) {
        selectExample(initialId, false);
        initialRendered = true;
      }
    } catch (_err) {
      /* ignore URL parse errors */
    }

    if (!initialRendered) {
      render(false);
    }
    placeRail();
    root.setAttribute("data-vt-live", "");
    document.documentElement.removeAttribute("data-vt-example-pending");
  }

  function initPlayers() {
    var players = document.querySelectorAll("[data-vt-player]");
    document.documentElement.toggleAttribute(
      "data-vt-player-page",
      players.length > 0,
    );
    if (!players.length) {
      document.documentElement.removeAttribute("data-vt-example-pending");
    }
    players.forEach(bindPlayer);
  }

  window.__vtInitPlayers = initPlayers;
  initPlayers();
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initPlayers, { once: true });
  }
  document.addEventListener("gp-sphinx:navigated", initPlayers);
})();
