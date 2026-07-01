#!/usr/bin/env python3
"""
Integration test for the get_app_state WINDOW-scoping fix in computer-use-linux.

Bug: when an app has multiple windows, get_app_state scopes the AT-SPI snapshot
to the whole APPLICATION (its root object_ref) instead of the single targeted
WINDOW. With two windows open, the returned tree contains BOTH windows' frame
subtrees, the node budget is split across them, and the target window's own
controls may never surface. This test proves the tree is scoped to exactly the
targeted window's frame subtree.

Setup: open TWO windows of ONE app (gedit) with DISTINCT content, using
`gedit --new-window <file>`. Both windows live in a single gedit process, so
they share one AT-SPI "application" root with two "frame" children -- exactly
the Firefox two-window shape from the bug report. Each window's distinctive
marker (a unique filename) appears in that window's frame title / a11y name and
in its document text, so it is trivially checkable and cannot cross-contaminate.

We target the ALPHA window (by window_id + title) and assert:
  (a) the ALPHA window's marker IS present  (target content surfaced), and
  (b) the BETA  window's marker is ABSENT   (other window excluded).

Assertion (b) is the red/green flip:
  - buggy (app-scoped) binary  -> both frames in the tree -> BETA present -> FAIL
  - fixed (window-scoped) binary -> only ALPHA's frame     -> BETA absent  -> PASS

RED  (current installed binary):
    python3 tests/test_get_app_state_window_scoping.py ~/.local/bin/computer-use-linux
GREEN (rebuilt after the fix):
    python3 tests/test_get_app_state_window_scoping.py ~/projects/cul-src/target/release/computer-use-linux

Env knobs:
  CUL_BIN            path to the binary (overridden by argv[1])
  CUL_TEST_TIMEOUT   per-request read timeout seconds (default 60)

Requires: gedit installed, GNOME accessibility enabled, and the GNOME window
backend active (can_list_windows). Exit 0 = PASS, 1 = FAIL. Prints PASS/FAIL.
"""
import json, os, subprocess, sys, tempfile, time

BIN = (sys.argv[1] if len(sys.argv) > 1 else
       os.environ.get("CUL_BIN", os.path.expanduser("~/.local/bin/computer-use-linux")))
TIMEOUT = float(os.environ.get("CUL_TEST_TIMEOUT", "60"))

# Distinctive per-window markers. Neither token is a substring of the other.
ALPHA_TOKEN = "cul_alpha_zqx7"
BETA_TOKEN = "cul_beta_zqx7"
ALPHA_NAME = ALPHA_TOKEN + ".txt"
BETA_NAME = BETA_TOKEN + ".txt"
# Body-content markers, deliberately NOT the filenames: a filename leaks into
# gedit's "Recent Files" menu (present in EVERY window), so it can't discriminate
# between windows. Document body text only appears in that window's own text view,
# so it is the correct cross-window discriminator.
ALPHA_BODY = "zzalphabodymarkerzz"
BETA_BODY = "zzbetabodymarkerzz"

failures = []
warnings = []


def fail(msg):
    failures.append(msg)
    print("  [FAIL] " + msg)


def ok(msg):
    print("  [ ok ] " + msg)


def warn(msg):
    warnings.append(msg)
    print("  [warn] " + msg)


class Mcp:
    def __init__(self, path):
        self.p = subprocess.Popen(
            [path, "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1)

    def send(self, obj):
        self.p.stdin.write(json.dumps(obj) + "\n")
        self.p.stdin.flush()

    def read_id(self, target, timeout=TIMEOUT):
        start = time.time()
        while time.time() - start < timeout:
            line = self.p.stdout.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue  # skip any non-JSON log noise
            if msg.get("id") == target and ("result" in msg or "error" in msg):
                return msg
        return None

    def call(self, ident, name, arguments):
        self.send({"jsonrpc": "2.0", "id": ident, "method": "tools/call",
                   "params": {"name": name, "arguments": arguments}})
        resp = self.read_id(ident)
        if resp is None:
            raise RuntimeError(f"no response to tools/call {name} (id={ident})")
        if "error" in resp:
            raise RuntimeError(f"tools/call {name} error: {resp['error']}")
        return resp["result"].get("structuredContent") or {}

    def close(self):
        try:
            self.p.terminate()
            self.p.wait(timeout=5)
        except Exception:
            self.p.kill()


def write_marker_files(tmpdir):
    alpha = os.path.join(tmpdir, ALPHA_NAME)
    beta = os.path.join(tmpdir, BETA_NAME)
    with open(alpha, "w") as f:
        f.write(f"ALPHA WINDOW BODY {ALPHA_BODY} unique marker line\n")
    with open(beta, "w") as f:
        f.write(f"BETA WINDOW BODY {BETA_BODY} unique marker line\n")
    return alpha, beta


def node_blob(n):
    parts = []
    if n.get("name"):
        parts.append(str(n["name"]))
    if n.get("description"):
        parts.append(str(n["description"]))
    v = n.get("value") or {}
    if isinstance(v, dict) and v.get("text"):
        parts.append(str(v["text"]))
    t = n.get("text") or {}
    if isinstance(t, dict) and t.get("content"):
        parts.append(str(t["content"]))
    return " ".join(parts).lower()


def token_present(tree, token):
    token = token.lower()
    return any(token in node_blob(n) for n in tree)


def gedit_frames(tree):
    out = []
    for n in tree:
        role = (n.get("role") or "").lower()
        name = (n.get("name") or "").strip()
        if role in ("frame", "window", "application dialog") and name:
            out.append(name)
    return out


def main():
    print(f"BINARY: {BIN}")
    if not os.path.exists(BIN):
        print(f"FAIL: binary not found: {BIN}")
        return 1

    tmpdir = tempfile.mkdtemp(prefix="cul_winscope_")
    alpha_path, beta_path = write_marker_files(tmpdir)

    pre_existing = bool(subprocess.run(
        ["pgrep", "-x", "gedit"], capture_output=True, text=True).stdout.strip())

    # Two windows in ONE gedit process. The first --new-window becomes the
    # primary instance (blocks running the GApplication loop) -> Popen it; the
    # second dispatches to that primary over D-Bus and returns -> run it.
    p_alpha = subprocess.Popen(["gedit", "--new-window", alpha_path],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(3.0)
    subprocess.run(["gedit", "--new-window", beta_path],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(3.5)  # let both frames map and register on the AT-SPI bus

    mcp = Mcp(BIN)
    try:
        mcp.send({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                  "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                             "clientInfo": {"name": "winscope-test", "version": "0"}}})
        if mcp.read_id(0) is None:
            print("FAIL: no initialize response")
            return 1
        mcp.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        # ---- locate the two gedit windows via the compositor backend --------
        print("\n[1] list_windows -> find the two gedit windows")
        wins = mcp.call(1, "list_windows", {}).get("windows", [])
        gedit_wins = [w for w in wins
                      if ALPHA_TOKEN in (w.get("title") or "").lower()
                      or BETA_TOKEN in (w.get("title") or "").lower()]
        for w in gedit_wins:
            print(f"    window_id={w.get('window_id')} pid={w.get('pid')} "
                  f"title={w.get('title')!r} bounds={w.get('bounds')}")

        alpha_win = next((w for w in gedit_wins
                          if ALPHA_TOKEN in (w.get("title") or "").lower()), None)
        beta_win = next((w for w in gedit_wins
                         if BETA_TOKEN in (w.get("title") or "").lower()), None)

        if alpha_win is None or beta_win is None:
            # Environment can't support the test (no window backend / no titles).
            fail("could not see BOTH gedit windows via list_windows "
                 "(need the GNOME window backend active and window titles); "
                 f"saw {[w.get('title') for w in gedit_wins]}")
            return 1
        ok("both distinct gedit windows are present with distinctive titles")

        # ---- get_app_state targeting ONLY the ALPHA window ------------------
        print("\n[2] get_app_state(window_id=<alpha>, title=alpha)  max_nodes=500")
        state = mcp.call(2, "get_app_state", {
            "window_id": alpha_win["window_id"],
            "title": ALPHA_TOKEN,
            "max_nodes": 500, "max_depth": 20, "include_screenshot": False})

        diag = state.get("diagnostics") or {}
        readiness = diag.get("readiness") or {}
        if readiness.get("can_build_accessibility_tree") is False:
            fail("GNOME accessibility disabled (can_build_accessibility_tree=false); "
                 "run setup_accessibility and retry")
            return 1

        if state.get("accessibility_error"):
            fail(f"accessibility_error present: {state['accessibility_error']}")

        wc = state.get("window_context")
        if wc and wc.get("window_id") == alpha_win["window_id"]:
            ok(f"window target resolved to the alpha window_id {wc.get('window_id')}")
        else:
            warn(f"window_context did not resolve to alpha "
                 f"(got {wc.get('window_id') if wc else None}; "
                 f"error={state.get('window_error')})")

        tree = state.get("accessibility_tree", [])
        print(f"  tree nodes: {len(tree)} (raw {state.get('accessibility_tree_raw_count')})")
        frames = gedit_frames(tree)
        print(f"  frame/window nodes in tree: {frames}")

        # Discriminate by DOCUMENT BODY text (only present in a window's own text
        # view), not by filename (which leaks into the Recent Files menu of both).
        alpha_present = token_present(tree, ALPHA_BODY)
        beta_present = token_present(tree, BETA_BODY)
        print(f"  alpha body present: {alpha_present}   beta body present: {beta_present}")

        # (a) scoping IN: the targeted window's own content must surface.
        if alpha_present:
            ok("target (alpha) window content is present in the scoped tree")
        else:
            fail("target (alpha) window content is MISSING from the tree "
                 "(over-scoped or budget exhausted before the target)")

        # (b) scoping OUT: the OTHER window must NOT leak in. RED/GREEN flip.
        if beta_present:
            fail("OTHER window (beta) content leaked into the tree -- get_app_state "
                 "is scoped to the whole app, not the targeted window")
        else:
            ok("other (beta) window content is absent -- tree scoped to the target window")

        # Structural corroboration: exactly one gedit frame should remain.
        alpha_frames = [f for f in frames if ALPHA_TOKEN in f.lower()]
        beta_frames = [f for f in frames if BETA_TOKEN in f.lower()]
        if beta_frames:
            warn(f"a beta frame node is present in the tree: {beta_frames}")
        if len(alpha_frames) >= 1 and not beta_frames:
            ok(f"exactly the alpha frame is rooted in the tree ({alpha_frames})")

    except Exception as e:
        fail(f"exception during test: {e}")
    finally:
        mcp.close()
        # Clean up only what we started; never kill a pre-existing user gedit.
        if not pre_existing:
            subprocess.run(["pkill", "-x", "gedit"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            p_alpha.terminate()
        except Exception:
            pass
        for path in (alpha_path, beta_path):
            try:
                os.remove(path)
            except Exception:
                pass
        try:
            os.rmdir(tmpdir)
        except Exception:
            pass

    print("\n" + "=" * 60)
    if failures:
        print(f"RESULT: FAIL ({len(failures)} failure(s), {len(warnings)} warning(s))")
        for f in failures:
            print("  - " + f)
        return 1
    print(f"RESULT: PASS ({len(warnings)} warning(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main())
