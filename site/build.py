#!/usr/bin/env python3
"""Build the website's demo: run Git Gardener on a demo repository and record what it answers.

    python3 site/build.py

Writes garden.html (the real dashboard) and recording.js (the answers). demo.js replays them.
Every branch is recorded in two situations: untouched, and with only its local copy deleted.
From these, demo.js can put together the result of any choice a visitor makes.
"""

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SITE = Path(__file__).resolve().parent
sys.path.insert(0, str(SITE.parent))
import gitgardener as gg  # noqa: E402

KINDS = ("rebase", "merge", "forward", "sync", "keep", "unkeep", "worktrees")


def wait(dashboard: gg.Dashboard) -> dict:
    while (state := dashboard.state())["phase"] == "scanning":
        time.sleep(0.05)
    if state["phase"] == "error":
        raise SystemExit(f"The scan failed: {state['error']}")
    return state


def open_demo(folder: Path) -> gg.Dashboard:
    subprocess.run(["bash", str(SITE / "demo-repo.sh"), str(folder)], check=True, stdout=subprocess.DEVNULL)
    dashboard = gg.Dashboard(gg.Git(str(folder / "shop")), {"use_prs": False})
    dashboard.start_scan()
    wait(dashboard)
    dashboard.set_mode({"mode": "manual"})
    wait(dashboard)
    return dashboard


def answer(ask, request: dict) -> dict:
    try:
        return ask(request)
    except gg.GardenerError as error:
        return {"error": str(error)}


def record(folder: Path) -> dict:
    dashboard = open_demo(folder)
    git, untouched = dashboard.git, dashboard.state()
    del untouched["path"], untouched["opened"]            # the website cannot change to another repository
    found = {"untouched": untouched, "restore": {}, "only_here": {}, "compare": {}, "plan": {}, "conflicts": {}}
    for b in dashboard.garden.branches:
        request = {"ref": b.ref, "sha": b.sha}
        found["restore"][b.ref] = gg.restore_command(b)
        found["compare"][b.ref] = answer(dashboard.compare, request)
        found["conflicts"][b.ref] = answer(dashboard.conflicts, request)
        for kind in KINDS[:-1]:
            found["plan"][f"{kind} {b.ref}"] = answer(dashboard.plan, {"kind": kind, **request})
        if not b.remote:
            found["only_here"][b.ref] = int(git.out("rev-list", "--count", b.sha, "--not", "--remotes"))
    found["plan"]["worktrees"] = answer(dashboard.plan, {"kind": "worktrees"})
    local = [b for b in dashboard.garden.branches if not b.protected and (not b.remote or b.gone)]
    dashboard.clean({"items": [{"ref": b.ref, "sha": b.sha} for b in local], "approved": [b.ref for b in local]})
    found["remote_left"] = {key: value for key, value in wait(dashboard).items() if key not in ("path", "opened")}
    return found


def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        found = record(Path(folder) / "demo")
    text = json.dumps(found, separators=(",", ":"), ensure_ascii=False).replace("<", "\\u003c")
    if folder in text:
        raise SystemExit("The recording contains a path of this computer.")
    (SITE / "recording.js").write_text(f"const RECORDING = {text};\n", encoding="utf-8")
    page = gg.dashboard_page({"token": "demo"}).replace(' nonce=""', "")
    scripts = '<script src="recording.js"></script>\n<script src="demo.js"></script>\n<script>'
    head, tail = page.split("<script>", 1)
    note = "<!-- Made by site/build.py from dashboard.html. Do not edit it here. -->\n"
    (SITE / "garden.html").write_text(head.replace("<html", note + "<html", 1) + scripts + tail, encoding="utf-8")
    print("Wrote site/garden.html and site/recording.js")


if __name__ == "__main__":
    main()
