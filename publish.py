"""Host the finished video publicly and post it to every Buffer channel."""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import requests

BUFFER_API = "https://api.buffer.com"


# --------------------------------------------------------------------------- hosting
# Free option: a public GitHub repo served by GitHub Pages (GITHUB_REPO=owner/name).
# Paid/alt option: any S3-compatible bucket (S3_* settings).

import shutil
import subprocess
import time

ROOT = Path(__file__).resolve().parent
HOST_DIR = ROOT / ".video-host"
KEEP_VIDEOS = 12  # older videos are dropped from the site (Buffer has fetched them by then)


def _s3_configured() -> bool:
    return all(os.environ.get(k) for k in
               ("S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY", "S3_PUBLIC_BASE_URL"))


def storage_configured() -> bool:
    return bool(os.environ.get("GITHUB_REPO")) or _s3_configured()


def _git(*args, cwd=HOST_DIR):
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {p.stderr.strip()[-800:]}")
    return p.stdout


def _wait_public(url: str, timeout: int = 600):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = requests.head(url, timeout=20, allow_redirects=False)
            if r.status_code == 200:
                return
        except requests.RequestException:
            pass
        time.sleep(10)
    raise RuntimeError(f"Video never became public at {url}")


def upload_github(path: Path) -> str:
    repo = os.environ["GITHUB_REPO"].strip()
    owner, name = repo.split("/", 1)
    if not (HOST_DIR / ".git").exists():
        HOST_DIR.mkdir(exist_ok=True)
        _git("clone", f"https://github.com/{repo}.git", str(HOST_DIR), cwd=ROOT)
    _git("fetch", "-q", "origin")
    _git("reset", "-q", "--hard", "origin/main")
    vids = HOST_DIR / "videos"
    vids.mkdir(exist_ok=True)
    fname = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6] + path.suffix
    shutil.copy(path, vids / fname)
    for old in sorted(vids.glob("*.mp4"))[:-KEEP_VIDEOS]:
        old.unlink()
    (HOST_DIR / ".nojekyll").touch()
    # One commit only, force-pushed, so the repo never grows with old videos.
    _git("checkout", "-q", "--orphan", "publish-tmp")
    _git("add", "-A")
    _git("-c", "user.name=Tip Poster", "-c", "user.email=tip-poster@users.noreply.github.com",
         "commit", "-qm", f"Add {fname}")
    _git("branch", "-M", "main")
    _git("push", "-q", "-f", "origin", "main")
    url = f"https://{owner.lower()}.github.io/{name}/videos/{fname}"
    _wait_public(url)
    return url


def upload_s3(path: Path, content_type: str) -> str:
    import boto3

    s3 = boto3.client(
        "s3",
        endpoint_url=os.environ["S3_ENDPOINT"],
        aws_access_key_id=os.environ["S3_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["S3_SECRET_ACCESS_KEY"],
        region_name=os.environ.get("S3_REGION", "auto"),
    )
    key = f"videos/{uuid.uuid4().hex}{path.suffix}"
    s3.upload_file(str(path), os.environ["S3_BUCKET"], key, ExtraArgs={"ContentType": content_type})
    url = os.environ["S3_PUBLIC_BASE_URL"].rstrip("/") + "/" + key
    _wait_public(url, 60)
    return url


def upload_public(path: Path, content_type: str = "video/mp4") -> str:
    if os.environ.get("GITHUB_REPO"):
        return upload_github(path)
    return upload_s3(path, content_type)


# --------------------------------------------------------------------------- buffer

def buffer_configured() -> bool:
    return bool(os.environ.get("BUFFER_API_KEY"))


def _gql(query: str, variables: dict | None = None) -> dict:
    r = requests.post(
        BUFFER_API,
        json={"query": query, "variables": variables or {}},
        headers={"Authorization": f"Bearer {os.environ['BUFFER_API_KEY']}"},
        timeout=60,
    )
    if r.status_code == 401:
        raise RuntimeError("Buffer rejected the API key (401). Check BUFFER_API_KEY.")
    r.raise_for_status()
    body = r.json()
    if body.get("errors"):
        raise RuntimeError("Buffer error: " + "; ".join(e.get("message", "?") for e in body["errors"]))
    return body["data"]


def list_channels() -> list[dict]:
    orgs = _gql("query { account { organizations { id name } } }")["account"]["organizations"]
    chans = []
    for org in orgs:
        data = _gql(
            "query($input: ChannelsInput!) { channels(input: $input) "
            "{ id name displayName service isDisconnected isLocked } }",
            {"input": {"organizationId": org["id"]}},
        )
        for c in data["channels"]:
            c["organization"] = org["name"]
            chans.append(c)
    return chans


def _metadata(service: str, title: str, cfg: dict) -> dict | None:
    if service == "instagram":
        return {"instagram": {"type": "reel", "shouldShareToFeed": True}}
    if service == "facebook":
        return {"facebook": {"type": "reel"}}
    if service == "youtube":
        return {"youtube": {"type": "short", "title": title[:100],
                            "categoryId": str(cfg.get("youtube_category_id", "26")),
                            "privacy": "public", "madeForKids": False}}
    if service == "tiktok":
        return {"tiktok": {"isAiGenerated": False}}
    return None


CREATE_POST = """
mutation CreatePost($input: CreatePostInput!) {
  createPost(input: $input) {
    __typename
    ... on PostActionSuccess { post { id } }
    ... on MutationError { message }
  }
}
"""


def post_video(video_url: str, caption: str, yt_title: str, cfg: dict) -> list[dict]:
    wanted = set(cfg.get("channel_ids") or [])
    results = []
    for ch in list_channels():
        if wanted and ch["id"] not in wanted:
            continue
        label = f"{ch['service'].title()} ({ch.get('displayName') or ch['name']})"
        if ch.get("isDisconnected") or ch.get("isLocked"):
            results.append({"channel": label, "ok": False, "message": "Channel is disconnected in Buffer"})
            continue
        inp = {
            "channelId": ch["id"],
            "text": caption,
            "schedulingType": "automatic",
            "mode": cfg.get("post_mode", "shareNow"),
            "needsApproval": False,
            "assets": [{"video": {"url": video_url, "metadata": {"thumbnailOffset": 0}}}],
        }
        meta = _metadata(ch["service"], yt_title, cfg)
        if meta:
            inp["metadata"] = meta
        try:
            res = _gql(CREATE_POST, {"input": inp})["createPost"]
            ok = res["__typename"] == "PostActionSuccess"
            results.append({"channel": label, "ok": ok,
                            "message": "Sent to Buffer" if ok else res.get("message", res["__typename"])})
        except Exception as e:
            results.append({"channel": label, "ok": False, "message": str(e)})
    if not results:
        raise RuntimeError("Video is made and uploaded, but no social accounts are connected in Buffer yet. Connect them at publish.buffer.com, then try again.")
    return results
