/**
 * Interactive libvt front-page walkthrough player.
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

  function bindPlayer(root) {
    var prev = controllers.get(root);
    if (prev) prev.abort();

    var planEl = root.querySelector("[data-vt-plan]");
    if (!planEl) return;

    var plan;
    try {
      plan = JSON.parse(planEl.textContent || "{}");
    } catch (_err) {
      return;
    }

    var steps = Array.isArray(plan.steps) ? plan.steps : [];
    var total = Math.max(0, steps.length - 1);
    if (total < 1) return;

    var ac = new AbortController();
    var signal = ac.signal;
    controllers.set(root, ac);

    var stage = root.querySelector("[data-vt-stage]");
    var codeScroll = root.querySelector("[data-vt-code-scroll]");
    var lines = Array.from(root.querySelectorAll("[data-vt-line]"));
    var stepBtns = Array.from(root.querySelectorAll("[data-vt-step-btn]"));
    var frames = Array.from(root.querySelectorAll("[data-vt-frame]"));
    var captions = Array.from(root.querySelectorAll("[data-vt-caption]"));
    var results = Array.from(root.querySelectorAll("[data-vt-result]"));
    var pins = Array.from(root.querySelectorAll("[data-vt-pin]"));
    var dots = Array.from(root.querySelectorAll("[data-vt-mark]"));
    var fill = root.querySelector("[data-vt-fill]");
    var countEl = root.querySelector("[data-vt-count]");
    var tipEl = root.querySelector("[data-vt-tip]");
    var railEl = root.querySelector("[data-vt-rail]");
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

    var state = {
      step: 1,
      pinned: null,
      hover: null,
      playing: false,
      rest: true,
    };
    var timer = null;
    var copyTimer = null;
    var canHover = supportsHover();

    function stop() {
      state.playing = false;
      if (timer !== null) {
        clearTimeout(timer);
        timer = null;
      }
    }

    signal.addEventListener("abort", function () {
      stop();
      if (copyTimer !== null) clearTimeout(copyTimer);
    });

    function shownStep() {
      if (state.hover !== null) return state.hover;
      if (state.pinned !== null) return state.pinned;
      return state.step;
    }

    function isAtRest() {
      return state.rest && state.pinned === null && state.hover === null;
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

      pins.forEach(function (btn) {
        var active = state.pinned !== null && shown === state.pinned;
        btn.setAttribute("aria-pressed", String(active));
      });

      lines.forEach(function (lineEl) {
        var lineNo = Number(lineEl.dataset.vtLine);
        var inRange =
          !rest && range[0] > 0 && lineNo >= range[0] && lineNo <= range[1];
        var isHover = inRange && state.hover !== null;
        var isPinned = inRange && state.pinned !== null && state.hover === null;
        lineEl.classList.toggle("is-current", inRange && !isHover);
        lineEl.classList.toggle("is-hover", isHover);
        lineEl.classList.toggle("is-pinned", isPinned);
      });

      stepBtns.forEach(function (btn) {
        var idx = Number(btn.dataset.vtStepBtn);
        var active = !rest && idx === shown;
        btn.classList.toggle("is-current", active);
        btn.classList.toggle("is-pinned", active && state.pinned === idx);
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
        var pct = rest ? 0 : (shown / total) * 100;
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

    function applyPreviewVisibility(hidden) {
      root.toggleAttribute("data-preview-hidden", hidden);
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

    stepBtns.forEach(function (btn) {
      var idx = Number(btn.dataset.vtStepBtn);
      btn.addEventListener(
        "click",
        function () {
          go(idx, true);
        },
        { signal: signal },
      );
      if (canHover) {
        btn.addEventListener(
          "mouseenter",
          function () {
            state.hover = idx;
            render(false);
          },
          { signal: signal },
        );
        btn.addEventListener(
          "mouseleave",
          function () {
            if (state.hover === idx) {
              state.hover = null;
              render(false);
            }
          },
          { signal: signal },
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
        { signal: signal },
      );
      if (canHover) {
        dot.addEventListener(
          "mouseenter",
          function () {
            state.hover = idx;
            showTip(dot, idx);
            render(false);
          },
          { signal: signal },
        );
        dot.addEventListener(
          "mouseleave",
          function () {
            if (state.hover === idx) state.hover = null;
            hideTip();
            render(false);
          },
          { signal: signal },
        );
      }
      dot.addEventListener(
        "focus",
        function () {
          showTip(dot, idx);
        },
        { signal: signal },
      );
      dot.addEventListener("blur", hideTip, { signal: signal });
    });

    pins.forEach(function (pin) {
      pin.addEventListener(
        "click",
        function () {
          var shown = shownStep();
          state.rest = false;
          state.pinned = state.pinned === shown ? null : shown;
          render(false);
        },
        { signal: signal },
      );
    });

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

    if (copyBtn && copyLabel && typeof plan.source === "string") {
      copyBtn.addEventListener(
        "click",
        function () {
          if (!navigator.clipboard || !navigator.clipboard.writeText) return;
          navigator.clipboard.writeText(plan.source).then(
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
        } else if (event.key === "Escape" && state.pinned !== null) {
          event.preventDefault();
          state.pinned = null;
          render(false);
        } else if (
          event.key === " " &&
          target === stage
        ) {
          event.preventDefault();
          togglePlay();
        }
      },
      { signal: signal },
    );

    render(false);
  }

  function initPlayers() {
    document.querySelectorAll("[data-vt-player]").forEach(bindPlayer);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initPlayers);
  } else {
    initPlayers();
  }
  document.addEventListener("gp-sphinx:navigated", initPlayers);
})();
