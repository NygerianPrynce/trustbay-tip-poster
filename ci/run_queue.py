#!/usr/bin/env python3
"""GitHub Actions job: turn every video waiting on the `inbox` branch into a finished tip.

Branches:
  main      code (this file, pipeline.py, the upload page in site/)
  inbox     queue. The upload page adds inbox/<id>.<ext> + inbox/<id>.json in one commit.
  gh-pages  the public site: upload page, videos/, results/<id>.json, state.json (tip counter).
            Always a single force-pushed commit so old videos don't pile up.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pipeline  # noqa: E402
import publish  # noqa: E402

REPO = os.environ["GITHUB_REPOSITORY"]
OWNER, NAME = REPO.split("/")
PAGES = f"https://{OWNER.lower()}.github.io/{NAME}"
WORK = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "tipq"
SITE = WORK / "site"
KEEP_VIDEOS = 12
KEEP_RESULTS = 40

os.environ.update(GIT_AUTHOR_NAME="Tip Poster", GIT_AUTHOR_EMAIL="tip-poster@users.noreply.github.com",
                  GIT_COMMITTER_NAME="Tip Poster", GIT_COMMITTER_EMAIL="tip-poster@users.noreply.github.com")


def git(*args, env=None, cwd=ROOT, binary=False):
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, env={**os.environ, **(env or {})})
    if p.returncode:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {p.stderr.decode(errors='replace')[-800:]}")
    return p.stdout if binary else p.stdout.decode().strip()


def fetch():
    git("fetch", "-q", "--depth=1", "origin",
        "+refs/heads/inbox:refs/remotes/origin/inbox",
        "+refs/heads/gh-pages:refs/remotes/origin/gh-pages")


# --------------------------------------------------------------------------- site (gh-pages)

def load_site():
    if SITE.exists():
        shutil.rmtree(SITE)
    SITE.mkdir(parents=True)
    data = git("archive", "origin/gh-pages", binary=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(SITE, filter="data")


def push_site(msg: str):
    # The upload page always comes from main, so page fixes go live with the next video.
    shutil.copytree(ROOT / "site", SITE, dirs_exist_ok=True)
    (SITE / ".nojekyll").touch()
    idx = WORK / "site.idx"
    idx.unlink(missing_ok=True)
    env = {"GIT_DIR": str(ROOT / ".git"), "GIT_WORK_TREE": str(SITE), "GIT_INDEX_FILE": str(idx)}
    git("add", "-A", ".", env=env, cwd=SITE)
    tree = git("write-tree", env=env, cwd=SITE)
    commit = git("commit-tree", tree, "-m", msg)
    git("push", "-q", "-f", "origin", f"{commit}:refs/heads/gh-pages")


def read_state() -> dict:
    p = SITE / "state.json"
    return json.loads(p.read_text()) if p.exists() else {"next_tip": 1}


def write_result(jid: str, res: dict):
    d = SITE / "results"
    d.mkdir(exist_ok=True)
    res = {**res, "id": jid, "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    (d / f"{jid}.json").write_text(json.dumps(res, indent=2))
    for old in sorted(d.glob("*.json"))[:-KEEP_RESULTS]:
        old.unlink()


# --------------------------------------------------------------------------- queue (inbox)

def queue() -> tuple[list[str], list[str]]:
    names = git("ls-tree", "-r", "--name-only", "origin/inbox", "--", "inbox/").splitlines()
    return sorted(n for n in names if n.endswith(".json")), names


def remove_from_inbox(paths: list[str]):
    """Drop finished files. When the queue is empty, squash the branch so videos leave history."""
    idx = WORK / "inbox.idx"
    env = {"GIT_INDEX_FILE": str(idx)}
    for _ in range(6):
        fetch()
        base = git("rev-parse", "origin/inbox")
        idx.unlink(missing_ok=True)
        git("read-tree", "origin/inbox", env=env)
        git("rm", "--cached", "-q", "--ignore-unmatch", "--", *paths, env=env)
        tree = git("write-tree", env=env)
        left = [n for n in git("ls-tree", "-r", "--name-only", tree).splitlines() if n.startswith("inbox/")]
        parent = ["-p", base] if left else []
        commit = git("commit-tree", tree, *parent, "-m", "Queue updated" if left else "Queue empty")
        try:
            git("push", "-q", f"--force-with-lease=refs/heads/inbox:{base}", "origin", f"{commit}:refs/heads/inbox")
            return
        except RuntimeError as e:  # a new upload landed at the same moment; try again
            print(e)
            time.sleep(3)
    raise RuntimeError("Could not update the queue")


# --------------------------------------------------------------------------- one video

def handle(jid: str, opts: dict, vids: list[str], cfg: dict):
    if not vids:
        raise RuntimeError("The video file didn't arrive. Please upload it again.")
    ext = opts.get("ext") or ".mov"
    if not ext.startswith(".") or len(ext) > 6:
        ext = ".mov"
    src = WORK / f"{jid}{ext}"
    with src.open("wb") as fh:  # the phone uploads in 20 MB parts
        for part in sorted(vids):
            fh.write(git("show", f"origin/inbox:{part}", binary=True))

    state = read_state()
    tip = int(opts.get("tip") or state.get("next_tip", 1))
    out = WORK / "out" / jid
    meta = pipeline.process(src, out, tip, (opts.get("title") or "").strip() or None)
    src.unlink(missing_ok=True)

    vids_dir = SITE / "videos"
    vids_dir.mkdir(exist_ok=True)
    shutil.copy(out / "final.mp4", vids_dir / f"{jid}.mp4")
    shutil.copy(out / "cover.jpg", vids_dir / f"{jid}.jpg")
    for old in sorted(vids_dir.glob("*.mp4"))[:-KEEP_VIDEOS]:
        old.unlink()
        old.with_suffix(".jpg").unlink(missing_ok=True)

    state["next_tip"] = max(int(state.get("next_tip", 1)), tip + 1)
    (SITE / "state.json").write_text(json.dumps(state))

    video_url = f"{PAGES}/videos/{jid}.mp4"
    res = {"status": "working", "step": "Posting to your accounts…", "tip_no": tip,
           "title": meta["title"], "caption": meta["caption"],
           "video_url": video_url, "cover_url": f"{PAGES}/videos/{jid}.jpg", "posts": []}

    want_post = bool(opts.get("post", True))
    if want_post and not publish.buffer_configured():
        want_post = False
        res["warning"] = "Posting isn't set up yet (no Buffer key), so the video was made but not posted."
    elif not want_post:
        res["warning"] = "You chose not to post this one. Download it below if you want it."

    if not want_post:
        res.update(status="done", step="Done")
        write_result(jid, res)
        push_site(f"Tip #{tip}: {meta['title']}")
        return

    write_result(jid, res)
    push_site(f"Tip #{tip}: {meta['title']}")
    try:
        publish._wait_public(video_url)
        res["posts"] = publish.post_video(video_url, meta["caption"],
                                          f"{meta['title']} | Home Buyer Tip #{tip}", cfg)
    except Exception as e:  # video is made; posting failed
        traceback.print_exc()
        res["warning"] = str(e)[:400]
    res.update(status="done", step="Done")
    write_result(jid, res)
    push_site(f"Tip #{tip} posted")


def main():
    WORK.mkdir(parents=True, exist_ok=True)
    cfg = pipeline.load_config()
    fetch()
    load_site()
    tried: set[str] = set()
    while True:
        jobs, names = queue()
        jobs = [j for j in jobs if j not in tried]
        if not jobs:
            break
        job = jobs[0]
        tried.add(job)
        jid = Path(job).stem
        vids = [n for n in names if n.startswith(f"inbox/{jid}/")]
        print(f"=== {jid} ({vids})", flush=True)
        try:
            opts = json.loads(git("show", f"origin/inbox:{job}"))
        except Exception:
            opts = {}
        try:
            handle(jid, opts, vids, cfg)
        except Exception as e:
            traceback.print_exc()
            write_result(jid, {"status": "error", "error": f"Something went wrong making the video: {str(e)[:300]}"})
            push_site(f"Error on {jid}")
        remove_from_inbox([job, *vids])
        fetch()
    if not tried:  # nothing to edit: just publish the latest upload page
        push_site("Update upload page")
    print("Queue empty.")


if __name__ == "__main__":
    main()
