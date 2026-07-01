#!/usr/bin/env python3
"""
Integration test for the get_app_state / semantic-click scoping fix in
computer-use-linux (issue: get_app_state returns the whole AT-SPI desktop
instead of the targeted app; semantic click by role+name can't find the
target's controls).

RED  (buggy binary):  python3 test_get_app_state_scoping.py ~/.local/bin/computer-use-linux
GREEN (rebuilt):      python3 test_get_app_state_scoping.py ~/projects/cul-src/target/release/computer-use-linux

Env knobs:
  CUL_BIN            path to the binary (overridden by argv[1])
  CUL_TEST_TIMEOUT   per-request read timeout seconds (default 60)

Exit code 0 = PASS, 1 = FAIL. Prints a clear PASS/FAIL summary.
"""
import json, os, subprocess, sys, time

BIN = (sys.argv[1] if len(sys.argv) > 1 else
       os.environ.get("CUL_BIN", os.path.expanduser("~/.local/bin/computer-use-linux")))
TIMEOUT = float(os.environ.get("CUL_TEST_TIMEOUT", "60"))

WM_CLASS = "gnome-calculator"
# Apps that must NOT appear as sibling application nodes once scoping works.
FORBIDDEN_APP_SUBSTR = ["gnome-shell", "evolution", "firefox", "telegram",
                        "terminal", "ibus", "portal", "nautilus"]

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


def launch_calculator():
    # Reuse an already-open calculator if present. Spawning duplicates creates extra
    # AT-SPI application roots that dilute the node budget across many trees (and can
    # land on the wrong monitor). Only launch if none is running.
    r = subprocess.run(["pgrep", "-f", "gnome-calculator"], capture_output=True, text=True)
    if not r.stdout.strip():
        subprocess.Popen(["gnome-calculator"], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        time.sleep(3.0)  # let the window map and register on the AT-SPI bus
    else:
        time.sleep(0.5)


def application_nodes(tree):
    return [n for n in tree if (n.get("role") or "").lower() == "application"]


def digit_buttons(tree):
    out = []
    for n in tree:
        name = (n.get("name") or "").strip()
        role = (n.get("role") or "").lower()
        if name in list("0123456789") and "button" in role:
            out.append(name)
    return out


def main():
    print(f"BINARY: {BIN}")
    if not os.path.exists(BIN):
        print(f"FAIL: binary not found: {BIN}")
        return 1

    launch_calculator()
    mcp = Mcp(BIN)
    try:
        mcp.send({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                  "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                             "clientInfo": {"name": "scoping-test", "version": "0"}}})
        if mcp.read_id(0) is None:
            print("FAIL: no initialize response")
            return 1
        mcp.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        # ---- get_app_state targeting the calculator -----------------------
        print("\n[1] get_app_state(wm_class=gnome-calculator, max_nodes=300)")
        state = mcp.call(2, "get_app_state", {
            "wm_class": WM_CLASS, "max_nodes": 300, "max_depth": 20,
            "include_screenshot": False})
        tree = state.get("accessibility_tree", [])
        if state.get("accessibility_error"):
            fail(f"accessibility_error present: {state['accessibility_error']}")
        print(f"  tree nodes: {len(tree)} (raw {state.get('accessibility_tree_raw_count')})")

        apps = application_nodes(tree)
        app_names = sorted({(a.get('name') or '').strip() for a in apps})
        print(f"  application nodes: {len(apps)} -> {app_names}")

        # Assertion (b): scoping OUT — no unrelated top-level apps.
        bad = [a.get("name") for a in apps
               if any(s in (a.get("name") or "").lower() for s in FORBIDDEN_APP_SUBSTR)]
        if bad:
            fail(f"tree contains unrelated application nodes: {bad}")
        else:
            ok("no unrelated (gnome-shell/evolution/firefox/...) application nodes")

        # Every application node must be the calculator (scoped to one app).
        non_calc = [a.get("name") for a in apps
                    if "calc" not in (a.get("name") or "").lower()]
        if non_calc:
            fail(f"tree has non-calculator application nodes: {non_calc}")
        else:
            ok("all application nodes belong to the calculator")

        distinct_calc = {n for n in app_names if "calc" in n.lower()}
        if len(distinct_calc) > 1:
            warn(f"multiple distinct calculator app names: {distinct_calc}")

        # Assertion (a): scoping IN — the calculator's digit buttons are present.
        digits = sorted(set(digit_buttons(tree)))
        print(f"  digit push-buttons found: {digits}")
        if len(digits) >= 3 and any(d in digits for d in ("7", "8", "9")):
            ok(f"calculator digit buttons surfaced ({digits})")
        else:
            fail(f"calculator digit buttons NOT surfaced (found {digits}; "
                 f"expected >=3 incl. one of 7/8/9)")

        # ---- semantic click by role+name (fix-agnostic: no window target) --
        print("\n[2] click(role='button', name='7')  [uses cached scoped nodes]")
        click = mcp.call(3, "click", {"role": "button", "name": "7"})
        if click.get("ok") is True:
            ok("semantic click returned ok=true")
        else:
            fail(f"semantic click ok={click.get('ok')} msg={click.get('message')!r}")

        # ---- best-effort ground-truth: display shows 7 ---------------------
        print("\n[3] ground-truth: re-read state, look for '7' in display")
        try:
            state2 = mcp.call(4, "get_app_state", {
                "wm_class": WM_CLASS, "max_nodes": 300, "max_depth": 20,
                "include_screenshot": False})
            tree2 = state2.get("accessibility_tree", [])
            shows7 = False
            for n in tree2:
                role = (n.get("role") or "").lower()
                if "button" in role:
                    continue  # ignore the '7' button itself
                blobs = []
                v = n.get("value") or {}
                if isinstance(v, dict) and v.get("text"):
                    blobs.append(str(v["text"]))
                t = n.get("text") or {}
                if isinstance(t, dict) and t.get("content"):
                    blobs.append(str(t["content"]))
                if n.get("name"):
                    blobs.append(str(n["name"]))
                if any("7" in b for b in blobs):
                    shows7 = True
                    break
            if shows7:
                ok("calculator display reflects the '7' input (ground truth)")
            else:
                warn("could not confirm '7' in the display via AT-SPI readback "
                     "(soft check; click ok=true already asserted)")
        except Exception as e:
            warn(f"display readback skipped: {e}")

    except Exception as e:
        fail(f"exception during test: {e}")
    finally:
        mcp.close()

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
