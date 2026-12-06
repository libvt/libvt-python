/**
 * Interactive searchable libvt front-page examples player.
 * Progressive enhancement with gp-sphinx SPA navigation support.
 */
(function () {
  "use strict";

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

    var lines = Array.from(root.querySelectorAll("[data-vt-line]"));
    var stepBtns = Array.from(root.querySelectorAll("[data-vt-step-btn]"));
    var frames = Array.from(root.querySelectorAll("[data-vt-frame]"));
    var captions = Array.from(root.querySelectorAll("[data-vt-caption]"));
    var results = Array.from(root.querySelectorAll("[data-vt-result]"));
    var dots = Array.from(root.querySelectorAll("[data-vt-mark]"));

    var stepCtrl = null;
    var timer = null;
    var copyTimer = null;
    var rollTimer = null;
    var canHover = supportsHover();

    var state = {
      step: 1,
      hover: null,
      playing: false,
      rest: true,
    };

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
      if (copyTimer !== null) clearTimeout(copyTimer);
      if (rollTimer !== null) clearTimeout(rollTimer);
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
      var center = dotRect.left + dotRect.width / 2 - railRect.left;
      var clamped = Math.max(48, Math.min(railRect.width - 48, center));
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
        btn.classList.toggle("is-current", active);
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
        var pct = rest || total === 0 ? 0 : (shown / total) * 100;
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
      if (state.rest) {
        state.rest = false;
      } else if (state.step >= total) {
        state.step = 1;
      }
      state.playing = true;
      render(true);
      tick();
    }

    function bindStepControls() {
      if (stepCtrl) stepCtrl.abort();
      stepCtrl = new AbortController();
      var exSignal = stepCtrl.signal;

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

    function renderExampleDom(example) {
      var stepByStart = new Map();
      example.steps.forEach(function (st) {
        if (st.index > 0 && st.lines && st.lines[0] > 0) {
          stepByStart.set(st.lines[0], st);
        }
      });

      if (codeBody) {
        codeBody.innerHTML = "";
        (example.codeLines || []).forEach(function (lineHtml, idx) {
          var lineNo = idx + 1;
          var lineEl = document.createElement("div");
          lineEl.className = "vt-code__line";
          lineEl.dataset.vtLine = String(lineNo);

          var gutter = document.createElement("span");
          gutter.className = "vt-code__gutter";
          var st = stepByStart.get(lineNo);
          if (st) {
            var btn = document.createElement("button");
            btn.type = "button";
            btn.className = "vt-code__step";
            btn.dataset.vtStepBtn = String(st.index);
            btn.setAttribute("aria-label", "Step " + st.index + ": " + st.tip);
            btn.textContent = String(st.index);
            gutter.appendChild(btn);
          } else {
            var blank = document.createElement("span");
            blank.className = "vt-code__blank";
            blank.setAttribute("aria-hidden", "true");
            gutter.appendChild(blank);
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
          if (fr.step !== 1) frameEl.setAttribute("data-off", "");

          var gridEl = document.createElement("div");
          gridEl.className = "vt-term__grid";
          (fr.grid || []).forEach(function (row) {
            var rowEl = document.createElement("div");
            rowEl.className = "vt-term__row";
            row.forEach(function (cell) {
              var spanEl = document.createElement("span");
              if (typeof cell === "string") {
                spanEl.className = "vt-cell";
                spanEl.textContent = cell;
              } else {
                spanEl.textContent = cell[0];
                if (cell[1]) spanEl.setAttribute("style", cell[1]);
                spanEl.className = cell[2] ? "vt-cell " + cell[2] : "vt-cell";
              }
              rowEl.appendChild(spanEl);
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
          if (st.index !== 1) p.setAttribute("data-off", "");
          captionsWrap.appendChild(p);
        });
      }

      if (resultsWrap) {
        resultsWrap.innerHTML = "";
        example.steps.forEach(function (st) {
          var li = document.createElement("li");
          li.className = "vt-inspector__item";
          li.dataset.vtResult = String(st.index);
          if (st.index === 1) li.setAttribute("aria-current", "step");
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
        var exTotal = Math.max(1, example.steps.length - 1);
        example.steps.forEach(function (st) {
          var dot = document.createElement("button");
          dot.type = "button";
          dot.className = "vt-controls__dot";
          if (st.index === 0) dot.classList.add("is-done");
          else if (st.index === 1) dot.classList.add("is-rest");
          dot.dataset.vtMark = String(st.index);
          dot.setAttribute("aria-label", "Step " + st.index + ": " + st.tip);
          if (st.index === 1) dot.setAttribute("aria-current", "step");
          dot.style.left = ((st.index / exTotal) * 100).toFixed(4) + "%";
          dotsWrap.appendChild(dot);
        });
      }

      lines = Array.from(root.querySelectorAll("[data-vt-line]"));
      stepBtns = Array.from(root.querySelectorAll("[data-vt-step-btn]"));
      frames = Array.from(root.querySelectorAll("[data-vt-frame]"));
      captions = Array.from(root.querySelectorAll("[data-vt-caption]"));
      results = Array.from(root.querySelectorAll("[data-vt-result]"));
      dots = Array.from(root.querySelectorAll("[data-vt-mark]"));

      if (codeScroll) codeScroll.scrollTop = 0;
      if (resultsWrap) resultsWrap.scrollTop = 0;
      bindStepControls();
    }

    function updatePickerSelection(example) {
      if (pickerIcon) pickerIcon.innerHTML = example.icon || "";
      if (pickerTitle) pickerTitle.textContent = example.title;
      if (pickerTrigger) {
        pickerTrigger.setAttribute("aria-label", "Example: " + example.title);
      }
      if (termLabel) {
        termLabel.textContent = "Terminal " + example.rows + "x" + example.cols;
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
      state.step = Math.min(1, total);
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
          if (!prefersReducedMotion()) {
            void diceBtn.offsetWidth;
            diceBtn.classList.add("vt-reroll--rolling");
            rollTimer = setTimeout(clearRolling, 420);
          }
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
          go(state.rest ? 0 : state.step - 1, true);
        },
        { signal: signal },
      );
    }
    if (forwardBtn) {
      forwardBtn.addEventListener(
        "click",
        function () {
          go(state.rest ? 2 : state.step + 1, true);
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
          go(state.rest ? 0 : state.step - 1, true);
        } else if (event.key === "ArrowRight") {
          event.preventDefault();
          go(state.rest ? 2 : state.step + 1, true);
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

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initPlayers);
  } else {
    initPlayers();
  }
  document.addEventListener("gp-sphinx:navigated", initPlayers);
})();
