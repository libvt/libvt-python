# libvt constitution

## The Itch We Are Scratching

Terminal software lives in an uncomfortable split. On one side sit decades-old VT engines fused to X11 widgets, copyleft licenses, or legacy coordinate models that choke on modern protocols and break across operating systems. On the other sit high-craft native emulators whose internals are locked behind C ABI ceremony, single-app assumptions, or one language's runtime.

Meanwhile, a whole new generation of software needs to **understand, drive, test, render, and host terminals**—from 3-line `pytest` and `syrupy` assertions to interactive TUI harnesses, multiplexers, and AI-agent orchestrators. Nobody has built a permissive, cleanly layered virtual terminal library that feels **as small and obvious as `tmux`'s object model on day one**, yet survives contact with real operating systems, nested multiplexers, and future scale without collapsing into leaky hacks.

That is the itch.

## Who, What, Where, When, Why

- **Subject**: A clean-slate, permissively licensed virtual terminal engine and ecosystem (`libvt`) centered on a tiny, intuitive containment hierarchy (`Session → Terminal → Frame → Row → Cell`).
- **Who**:
  - **First**: Developers writing tests, CLI/TUI tools, `pytest`/`syrupy` suites, and `libtmux` integrations who want terminal automation to feel as crisp as modern browser testing.
  - **Second**: Toolmakers building multiplexers, remote terminal relays, AI-agent hosts, and custom renderers who need a clean, embeddable VT engine rather than screen-scraping hacks.
  - **Eventually**: Authors across multiple programming languages (Python, Go, Rust, TypeScript, Ruby, Elixir, Lua, PHP) who want one shared terminal vocabulary and conformance standard.
- **What**: A pure, sans-I/O terminal core paired with unified sync/async process drivers, first-class visual testing and snapshot ergonomics, and clean extension seams for renderers, compositors, and native acceleration.
- **Where**: Anywhere terminals live—headless CI runners, local Linux/macOS/BSD/Windows ConPTY machines, SSH/container hops, inside multiplexers (`tmux`, `zellij`, `herdr`), and **hosting** those multiplexers as guests.
- **When**: Built for **2026 developer expectations**—modern typing, free-threaded runtimes, synchronized frames, Unicode grapheme reality, security-by-default host boundaries, and AI-agent-friendly structured terminal signals.
- **Why**: Because terminal tooling should not force a choice between *"easy to use in a test"* and *"architected well enough to power a real terminal, multiplexer, or cross-language library."*

## Core Objectives (What Must Be True Now)

1. **Two-minute mental model**: A newcomer grasps the whole library from a sticky note—five clear nouns in a strict parent→child hierarchy, zero jargon collisions, and progressive disclosure where advanced capabilities appear only when you ask for them.
2. **Joyful testing & automation**: Driving an interactive TUI, asserting wide-character layouts, scrubbing cross-OS paths, diffing transitions, and capturing replayable failures should require almost no boilerplate in `pytest` and `syrupy`.
3. **Real OS honesty without core rot**: Linux, macOS/XNU, BSD, Windows ConPTY, and SSH/multiplexer edge cases are faced squarely at the edges—never swept under the rug, and never allowed to leak platform conditionals into the VT core.
4. **Safe to host untrusted & nested software**: Host-side gates default-deny privileged requests (clipboard access, title reports, passthrough) with bounded memory and reply queues, while an interactive `Policy` answers emulated state and configured theme queries by default and `emit_replies=False` silences all replies for passive readers.
5. **Clean-room permissive provenance**: Zero copyleft obligations, zero runtime dependencies in the base package, and every design decision backed by public standards and permissively licensed real-world evidence.

## Side Missions & Long-Horizon Aspirations

Build small today, **preclude nothing tomorrow**:

- **Host multiplexers cleanly**: Run `tmux`, `zellij`, and `herdr` *inside* `libvt` without handshake stalls, torn frames, border-stripping bugs, or passthrough leaks.
- **Spin off into a native GUI terminal**: Keep renderer-grade primitives (`RenderState`, row identity, column damage, overscan, selection, search, themes, host query consent) cleanly separated so a GPU/vsync frontend can bolt straight on.
- **Spin off into a multiplexer or agent host**: Keep the leaf `Terminal` lightweight, clockless, compositable (`Surface` + minimal VT diffs), interceptable, and checkpointable so a `tmux`/`zellij`/`herdr`-class daemon can grow directly on top.
- **Drop in Rust / C / C++ hot paths**: Keep bulk, data-oriented internal boundaries so native acceleration slots underneath the exact same API without breaking pure-language portability.
- **Grow into a multi-language family (the `libtmux` pattern)**: Separate the conceptual model, capability registry, wire schemas, and golden conformance corpus from Python-specific sugar so idiomatic ports across Go, Rust, TypeScript, Ruby, Elixir, Lua, and PHP can all share one truth.

## The Aesthetics We Hold Sacred

- **Naming is architecture**: Words carry weight. One concept gets one inevitable name; never overload `Window`, `Screen`, `Line`, or `Snapshot` in ways that make the reader stop and guess.
- **Progressive disclosure over flat sprawl**: Simple things stay one line; hard things stay possible through the same objects, discovered via methods rather than a 40-class upfront tax.
- **Strict separation of concerns**: Parsing, emulation, rendering, input encoding, OS transport, and testing each own their lane. Quirks live at the layer that owns the behavior—never smeared across layers.
- **One source of truth per state**: No "working vs. committed" traps, no duplicated config trees, no two timeout hierarchies on the same handle.
- **Determinism & testability everywhere**: Clockless core, immutable frames, replayable failure artifacts, and the ability to test Windows ConPTY or macOS streams on a Linux laptop.
- **Evidence over dogma**: Study the best production engines (`tmux`, `zellij`, `ghostty`, `alacritty`, `wezterm`, `herdr`, `xterm`), borrow the patterns that survived real users, cut the ceremony that didn't, and leave zero architectural debt behind.
