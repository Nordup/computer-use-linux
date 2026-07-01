# Fork notes — GNOME/Wayland accessibility-tree fixes + agent tree-first setup

This is a fork of [`agent-sh/computer-use-linux`](https://github.com/agent-sh/computer-use-linux) **v0.2.9** with fixes that make the AT-SPI accessibility tree actually usable for agent-driven desktop control on **GNOME Wayland**, plus the agent-side setup that gets a coding agent (Claude Code) to drive by the tree instead of screenshots + pixel coordinates.

The tool's whole design premise is *"semantic selectors, not pixel coordinates"* (see its README / SKILL.md). On GNOME Wayland that premise was broken end-to-end: `get_app_state` returned an unusable tree, and even where it worked, semantic clicks landed in the wrong place. Agents therefore fell back to screenshots + pixel clicks and **missed**. This fork closes that gap.

## What changed

All changes are in `src/server.rs`, `src/atspi_tree.rs`, `src/main.rs`. Each is additive and falls back to the original behavior when its precondition isn't met.

1. **App scoping** — `get_app_state` used to dump the **entire desktop** AT-SPI root (every running app, 100 KB+), so the target app's controls were buried and the node budget was wasted. On Wayland the compositor reports a GTK app's `wm_class` as its app-id form (e.g. `org.gnome.Calculator`), so the window backend couldn't resolve it and the selector was dropped. Fix: `resolve_accessibility_app_filter` now falls back to the request's `wm_class`/`app_id`/`title` (and `pid`) as an AT-SPI needle, so the snapshot scopes to the target app.

2. **Depth + node budget** — interactive controls nest deep (gnome-calculator's keypad buttons are at AT-SPI **depth 16**); the old `max_depth` cap of 12 surfaced only shallow chrome. Raised `max_depth` default 12→20 (cap 30) and `max_nodes` default 120→300.

3. **Window scoping** — a multi-window app (e.g. two Firefox windows) exposes **one `frame` child per window** under a single application root. App-scoping merged them all and the node budget starved the *target* window's controls (a Wikipedia search box never appeared in the tree). Fix: `snapshot_tree` now takes the resolved window title and `select_window_frame` narrows the roots to the single matching top-level frame (fallbacks: the `active` frame, then app-scoped roots — never regresses the single-window / no-target cases).

4. **Bounds → true screen coordinates** — AT-SPI extents are requested as `CoordType::Screen`, but on Wayland toolkits that can't learn their global position (Firefox, GTK web content) report them **window-relative** (the frame node sits at `0,0` even for a window at screen `1920,32`). Semantic `element_index` clicks fed those bounds to the absolute pointer and landed on the wrong monitor / 32px too high. Fix: `translate_bounds_to_screen` shifts every node's bounds by `(compositor_origin − frame_origin)` before caching, so semantic clicks hit the real pixel. No-op for apps already reporting true screen coords (X11).

5. **`get_app_state` returns no screenshot by default** — `get_app_state` is the mandated first call every turn; returning a screenshot *for free* keeps agents in the look-and-pixel-click habit and pulls them off the tree. Now it returns just the (scoped, screen-coordinate) tree; screenshots are opt-in via `include_screenshot: true` or the `screenshot` tool. This is **non-restrictive** — it never refuses a call, it just changes a default.

**Hardening (post-review):** the bounds translation (4) only fires when `snapshot_tree` actually narrowed to a single window frame (`window_scoped`) — in the app-scoped fallback the shallowest-bounds node could be a different frame, so translating there would move clicks to the wrong place. And `select_window_frame` (3) collects *all* title matches and disambiguates by the active frame, so a title that is a substring of another window's ("Doc" vs "Doc — copy") can't silently pick the wrong window. Verified live: semantic clicks land on a **right-monitor** window (`dx=1920` offset) and on a GTK app that reports true screen coords (`window_scoped=false`, no translation needed).

## Tests

Both are self-contained Python integration tests that drive the MCP server over stdio (`initialize` → `notifications/initialized` → `tools/call`). Red against the stock binary, green with the fixes.

- `tests/test_get_app_state_scoping.py` — app-scoping + semantic reachability (uses gnome-calculator).
- `tests/test_get_app_state_window_scoping.py` — window-scoping (two `gedit --new-window` windows = one app root, two frames = the Firefox two-window shape).

```bash
cargo build --release
python3 tests/test_get_app_state_scoping.py <path-to-binary>
python3 tests/test_get_app_state_window_scoping.py <path-to-binary>
```
Requires GNOME accessibility enabled (`computer-use-linux setup`), the GNOME window backend active, gnome-calculator + gedit installed.

## Using with a coding agent (Claude Code) — Linux setup

Making the tree *usable* (fixes 1–4) is necessary but not sufficient: a fresh agent still defaults to screenshot + pixel out of habit, and misses. Two things, together, flip a bare fresh session to reliable **tree-first** driving:

1. **This fork's `get_app_state` screenshot-off default** (fix 5) — removes the free picture that keeps pulling it to pixels.
2. **A firm, reason-backed rule in your agent's system prompt** (`~/.claude/CLAUDE.md` for Claude Code). A soft "prefer the tree" line loses to habit; the version below works because it teaches *why* the pixel habit is broken here and gives the reliable alternative. Copy it verbatim:

> **Drive by the accessibility tree, NOT pixels — and it's not optional; here's why.** To click, type into, or act on anything: **(1)** call `get_app_state` (target the window by `window_id`/`title`) — it returns that window's scoped tree in screen coordinates, and **no screenshot unless you ask** (screenshots are opt-in, for verifying only), **(2)** find your element in the returned tree — each carries an `element_index`, `role`, and `name`, **(3)** act on it by `element_index` (best) or `role`/`name`, via `click` / `perform_action` / `set_value`. **Never take a screenshot, read a pixel off it, and `click` x/y.** The mechanism it fails on: a window-cropped screenshot's pixels are **window-relative**, but `click` x/y expects **screen** coordinates — so for any window not pinned to the screen's top-left corner (anything with a title bar, or on a second monitor — i.e. almost always) the click lands in the wrong place and **silently misses**. This isn't a style preference; pixel-from-screenshot is simply broken for locating clicks. The bounds in `get_app_state` are **already screen coordinates**, so `element_index`/`role`/`name` targeting always lands. Screenshots are for *verifying* a result after you act — never for deciding where to click. Do NOT pixel-click unless the tree genuinely doesn't work for the target — a surface with no tree at all (canvas, games, video, raw X11/ATK-less clients), or a semantic click you already tried that verifiably failed. Even then, pass `relative:true` with a window target so the tool converts to screen coords and the click LANDS instead of missing.

### Measured result

Same task ("search Wikipedia for Charles Babbage, open his article, report his birth year"), same multi-window desktop, a bare headless `claude -p` session with **no method hints — only `CLAUDE.md`**:

| | firm rule only | + reason-backed wording | + this fork's screenshot-off default |
|---|---|---|---|
| total tool calls | ~19 | 10 | **7** |
| misses on the search bar | several | 0 | **0** |
| `screenshot` | 5 | 3 | **2** (verify only) |
| semantic clicks | ~0 | 0 | **1** |
| pixel clicks | several (missed) | 2 (relative) | **0** |

The final run: `list_windows → get_app_state → click (semantic) → type → screenshot (verify) → Enter → screenshot (verify)`. Tree-first, zero pixel clicks, zero misses.

## Note on approach

A hard gate that *refuses* pixel clicks when a tree exists was considered and rejected — a tool that refuses valid calls is brittle and punishes genuine no-tree surfaces (canvas, games). The screenshot-off default is the non-restrictive equivalent: it changes the path of least resistance without ever removing capability.
