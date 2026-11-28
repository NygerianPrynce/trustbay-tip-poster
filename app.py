"""Tiny web app: upload a clip, press one button, it gets edited and posted."""
from __future__ import annotations

import json
import threading
import time
import traceback
import uuid
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, abort, jsonify, render_template, request, send_from_directory

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")

import pipeline  # noqa: E402
import publish  # noqa: E402

OUT = ROOT / "output"
UPLOADS = ROOT / "uploads"
STATE = ROOT / "state.json"
OUT.mkdir(exist_ok=True)
UPLOADS.mkdir(exist_ok=True)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024 * 1024  # 4 GB
jobs: dict[str, dict] = {}
lock = threading.Lock()


def read_state() -> dict:
    if STATE.exists():
        return json.loads(STATE.read_text())
    return {"next_tip": 1}


def write_state(s: dict):
    STATE.write_text(json.dumps(s, indent=2))


def run_job(job_id: str, src: Path, tip_no: int, hint: str | None, do_post: bool):
    job = jobs[job_id]

    def step(msg):
        job["step"] = msg

    try:
        meta = pipeline.process(src, OUT / job_id, tip_no, hint, progress=step)
        job["meta"] = {k: meta[k] for k in ("tip_no", "title", "caption", "duration")}
        job["video_url"] = f"/files/{job_id}/final.mp4"
        job["cover_url"] = f"/files/{job_id}/cover.jpg"

        with lock:
            s = read_state()
            s["next_tip"] = max(s.get("next_tip", 1), tip_no + 1)
            write_state(s)

        if do_post:
            if not (publish.buffer_configured() and publish.storage_configured()):
                job["posts"] = []
                job["warning"] = ("Video is ready, but posting isn't set up yet "
                                  "(Buffer key / video hosting missing). Download it below.")
            else:
                step("Uploading the video…")
                url = publish.upload_public(OUT / job_id / "final.mp4", "video/mp4")
                step("Sending to Buffer…")
                yt_title = f"{meta['title']} | Home Buyer Tip #{tip_no}"
                job["posts"] = publish.post_video(url, meta["caption"], yt_title, pipeline.load_config())
        job["status"] = "done"
        job["step"] = "All done!"
    except Exception as e:
        traceback.print_exc()
        job["status"] = "error"
        job["error"] = str(e)
    finally:
        (OUT / job_id).mkdir(parents=True, exist_ok=True)
        (OUT / job_id / "job.json").write_text(json.dumps(job, indent=2))


@app.get("/")
def index():
    return render_template(
        "index.html",
        next_tip=read_state().get("next_tip", 1),
        ready=publish.buffer_configured() and publish.storage_configured(),
    )


@app.post("/upload")
def upload():
    f = request.files.get("video")
    if not f or not f.filename:
        return jsonify(error="Please choose a video first."), 400
    job_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    ext = Path(f.filename).suffix.lower() or ".mov"
    src = UPLOADS / f"{job_id}{ext}"
    f.save(src)
    try:
        tip_no = int(request.form.get("tip") or read_state().get("next_tip", 1))
    except ValueError:
        tip_no = read_state().get("next_tip", 1)
    hint = (request.form.get("title") or "").strip() or None
    do_post = request.form.get("post", "1") == "1"
    jobs[job_id] = {"id": job_id, "status": "working", "step": "Starting…", "tip_no": tip_no}
    threading.Thread(target=run_job, args=(job_id, src, tip_no, hint, do_post), daemon=True).start()
    return jsonify(job=job_id)


@app.get("/status/<job_id>")
def status(job_id):
    job = jobs.get(job_id)
    if not job:
        p = OUT / job_id / "job.json"
        if not p.exists():
            abort(404)
        job = json.loads(p.read_text())
    return jsonify(job)


@app.get("/files/<job_id>/<name>")
def files(job_id, name):
    if name not in ("final.mp4", "cover.jpg"):
        abort(404)
    return send_from_directory(OUT / job_id, name, as_attachment=request.args.get("dl") == "1",
                               download_name=f"tip-{job_id}-{name}")


@app.get("/recent")
def recent():
    items = []
    for p in sorted(OUT.glob("*/job.json"), reverse=True)[:10]:
        j = json.loads(p.read_text())
        if j.get("status") == "done":
            items.append({"id": j["id"], "tip_no": j.get("tip_no"), "title": j.get("meta", {}).get("title"),
                          "video_url": j.get("video_url")})
    return jsonify(items)


if __name__ == "__main__":
    import os
    import socket

    port = int(os.environ.get("PORT", 5055))
    host_name = socket.gethostname()
    print(f"\n  Open on this computer:   http://localhost:{port}")
    print(f"  Open on a phone (same Wi-Fi): http://{host_name if host_name.endswith('.local') else host_name + '.local'}:{port}\n")
    app.run(host="0.0.0.0", port=port, threaded=True)
