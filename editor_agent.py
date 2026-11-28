"""AI video editor: Claude edits each tip like a human editor would.

Claude gets the word-timed transcript and stills from the clip, can look at any moment
more closely, then submits an edit (what to keep, punch-ins, rotation, light, caption
fixes, title and post text). Every submission is rendered for real and Claude reviews
stills of the finished video before approving or re-editing.
"""
from __future__ import annotations

import base64
import json

import anthropic

import pipeline as p

MODEL = "claude-opus-5-5"
MAX_RENDERS = 3
MAX_TURNS = 14

SYSTEM = """You are the video editor for TRUSTBAY Home Inspections' "Home Buyer Tip" series.
The owner, a home inspector, records short tips on his phone for people buying a home and
uploads the raw clip. Your job is to edit it the way a good human social-media editor would,
so it plays clean, tight and natural, then hand it back ready to post.

The branded template (top bar with logo, website, tip number and title; word-by-word captions;
a "TIP #N" stamp over the first seconds; a booking end card after he stops talking) is added
automatically around whatever you keep. You decide the edit inside it.

How to edit:
- Keep his story in the order he said it. Never rearrange sections or change his meaning.
- Cut what a viewer would not miss: um/uh, false starts, a sentence he restarts or repeats
  (keep the better or later take), long pauses (leave a natural ~0.15-0.3 s breath),
  dead air at the start and end, and fumbling with the phone.
- Keep silent moments when he is showing something on camera that matters to the tip
  (e.g. pointing the camera at a crack or demonstrating a door stop). Use the stills to judge.
- Cut boundaries must fall in gaps between words, never through a word. Use the word timings.
- Punch-ins: on some jump cuts, give the next kept segment a subtle zoom (about 1.08-1.2) so the
  cut feels intentional, like a human editor would. Do not zoom every segment. Pick focus_x /
  focus_y so the thing he is talking about stays fully in frame. Never crop out what he is
  showing; when in doubt, don't zoom.
- Check orientation: if the footage is sideways or upside down, set rotate (degrees clockwise)
  so the scene is upright. Otherwise 0.
- Light: if the clip is noticeably dark, washed out or dull, adjust brightness (-0.2..0.2, 0 =
  unchanged), contrast (0.7..1.4, 1 = unchanged) and saturation (0.6..1.5, 1 = unchanged) a
  little. Leave them at neutral values if it already looks fine.
- Captions: fix words the speech-to-text got wrong (home-inspection terms, names, numbers),
  using the word index. hide_words removes a word from the on-screen captions only (for a filler
  you could not cut out). Keep fixes to real mistakes.
- Title: 2-5 punchy words in Title Case for the top bar, no tip number, no emoji
  (e.g. "Test Your Door Stops"). If he typed a topic, use it as the guide.
- post_text: 2-4 short sentences in a friendly expert voice summarising the tip and why it
  matters to a home buyer. Only say what he actually said. At most one emoji. No hashtags.
  (The tip number, a booking line with the website and the standard hashtags are added for you.)
- extra_hashtags: 0-3 hashtags specific to this tip's topic, without the # sign.

Clips vary: vertical or landscape, one take or several, a lot of talking or mostly showing,
quiet or noisy. Adapt the edit to what you actually see and read; don't assume a fixed format.

Workflow: look at any moments you need with look_at_clip, then call submit_edit. You will get
stills of the rendered result. If something looks wrong (a punch-in crops the subject, bad
rotation, odd colour, wrong caption), call submit_edit again with the fix. When it looks
right, call approve. You have at most %d renders.""" % MAX_RENDERS

SEGMENT = {
    "type": "object",
    "properties": {
        "start": {"type": "number", "description": "Start, seconds in the original clip"},
        "end": {"type": "number", "description": "End, seconds in the original clip"},
        "zoom": {"type": "number", "description": "1 = no punch-in, up to 1.35"},
        "focus_x": {"type": "number", "description": "Zoom centre across, 0 = left, 0.5 = middle, 1 = right"},
        "focus_y": {"type": "number", "description": "Zoom centre down, 0 = top, 0.5 = middle, 1 = bottom"},
    },
    "required": ["start", "end", "zoom", "focus_x", "focus_y"],
    "additionalProperties": False,
}

TOOLS = [
    {
        "name": "look_at_clip",
        "description": "See stills from the ORIGINAL clip at the given times (seconds). Up to 8 times per call.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {"times": {"type": "array", "items": {"type": "number"}}},
            "required": ["times"],
            "additionalProperties": False,
        },
    },
    {
        "name": "submit_edit",
        "description": ("Render the edit. Segments are the parts of the original clip to keep, in "
                        "order. Returns stills from the finished video for review."),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "segments": {"type": "array", "items": SEGMENT},
                "rotate": {"type": "integer", "enum": [0, 90, 180, 270]},
                "brightness": {"type": "number"},
                "contrast": {"type": "number"},
                "saturation": {"type": "number"},
                "word_fixes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"index": {"type": "integer"}, "text": {"type": "string"}},
                        "required": ["index", "text"],
                        "additionalProperties": False,
                    },
                },
                "hide_words": {"type": "array", "items": {"type": "integer"}},
                "title": {"type": "string"},
                "post_text": {"type": "string"},
                "extra_hashtags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["segments", "rotate", "brightness", "contrast", "saturation", "word_fixes",
                         "hide_words", "title", "post_text", "extra_hashtags"],
            "additionalProperties": False,
        },
    },
    {
        "name": "approve",
        "description": "The last rendered edit is good. Finish and post it.",
        "strict": True,
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    },
]


def _images(stills: list[bytes], labels: list[str]) -> list[dict]:
    blocks = []
    for img, label in zip(stills, labels):
        if not img:
            continue
        blocks.append({"type": "text", "text": label})
        blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                   "data": base64.standard_b64encode(img).decode()}})
    return blocks


def _word_list(words: list[p.Word]) -> str:
    if not words:
        return "(no speech detected)"
    return "\n".join(f"[{i}] {w.start:.2f}-{w.end:.2f} {w.text}" for i, w in enumerate(words))


def _snap_to_gaps(t: float, words: list[p.Word]) -> float:
    """Move a cut point that lands inside a word to the nearest edge of that word."""
    for w in words:
        if w.start < t < w.end:
            return w.start if t - w.start < w.end - t else w.end
    return t


def _plan(inp: dict, job: p.Job) -> p.Plan:
    words, dur = job.words, job.info["duration"]
    segs = []
    for s in inp["segments"]:
        a = _snap_to_gaps(float(s["start"]), words)
        b = _snap_to_gaps(float(s["end"]), words)
        if b <= a:
            raise ValueError(f"Segment {s['start']}-{s['end']} ends before it starts.")
        if a >= dur:
            raise ValueError(f"Segment starts at {a:.2f}s but the clip is only {dur:.2f}s long.")
        segs.append(p.Segment(a, b, float(s["zoom"]), float(s["focus_x"]), float(s["focus_y"])))
    segs = p.clean_segments(segs, dur)
    kept = sum(s.end - s.start for s in segs)
    if kept < min(3.0, dur * 0.5):
        raise ValueError(f"The edit only keeps {kept:.1f}s, which is far too little. Keep his whole tip.")
    title = " ".join(inp["title"].split())[:48]
    if not title:
        raise ValueError("Title is empty.")
    fixes = {}
    for f in inp["word_fixes"]:
        if not 0 <= f["index"] < len(words):
            raise ValueError(f"word_fixes index {f['index']} does not exist.")
        if f["text"].strip():
            fixes[f["index"]] = f["text"].strip()
    caption = p.build_caption(job.cfg, job.tip_no, title, inp["post_text"], inp["extra_hashtags"][:3])
    return p.Plan(segs, title, caption, int(inp["rotate"]), float(inp["brightness"]),
                  float(inp["contrast"]), float(inp["saturation"]), fixes,
                  {i for i in inp["hide_words"] if 0 <= i < len(words)})


def _review(meta: dict, job: p.Job, renders_left: int) -> list[dict]:
    final = p.Path(meta["video"])
    speech = meta["speech_seconds"]
    times, labels, t = [0.4], ["Start (TIP stamp, this frame is the thumbnail)"], 0.0
    for i, sg in enumerate(meta["segments"]):
        ln = sg["end"] - sg["start"]
        if i and (sg["zoom"] > 1 or len(meta["segments"]) <= 6):
            times.append(t + min(0.5, ln / 2))
            labels.append(f"Just after cut {i} (segment {i + 1}, zoom {sg['zoom']:.2f})")
        t += ln
    times = times[:9]
    labels = labels[:9]
    times += [speech * 0.5, speech + 1.5]
    labels += ["Middle", "End card"]
    out = [{"type": "text", "text": (
        f"Rendered. Finished length {meta['duration']:.1f}s ({speech:.1f}s of him + end card), "
        f"cut from {job.info['duration']:.1f}s. Captions now read:\n{meta['transcript']}\n\n"
        f"Post text:\n{meta['caption']}\n\nStills from the finished video:")}]
    out += _images(p.frames_at(final, times, 360), [f"{lab} @ {tm:.1f}s" for lab, tm in zip(labels, times)])
    out.append({"type": "text", "text": (
        f"If it looks right, call approve. Otherwise submit_edit again ({renders_left} renders left).")})
    return out


def edit(job: p.Job) -> dict:
    p.log("The editor is watching your clip…", job.progress)
    client = anthropic.Anthropic()
    dur = job.info["duration"]
    n = 8
    times = [dur * (k + 0.5) / n for k in range(n)]
    intro = [{"type": "text", "text": (
        f"New clip for tip #{job.tip_no}. Original length {dur:.2f}s, "
        f"{job.info['width']}x{job.info['height']} as recorded.\n"
        + (f"He typed this topic for the tip: {job.title_hint}\n" if job.title_hint else "")
        + f"\nWord timings (index, start-end seconds, word):\n{_word_list(job.words)}\n\n"
        "Stills across the clip:")}]
    intro += _images(p.frames_at(job.video, times), [f"@ {t:.1f}s" for t in times])
    messages = [{"role": "user", "content": intro}]

    last_meta = None
    renders = 0
    for _ in range(MAX_TURNS):
        resp = client.messages.create(model=MODEL, max_tokens=16000, system=SYSTEM, tools=TOOLS,
                                      output_config={"effort": "high"}, messages=messages)
        if resp.stop_reason == "refusal":
            break
        messages.append({"role": "assistant", "content": resp.content})
        calls = [b for b in resp.content if b.type == "tool_use"]
        if not calls:
            if last_meta:
                break
            messages.append({"role": "user", "content": "Please make the edit with submit_edit."})
            continue

        results, approved = [], False
        for call in calls:
            try:
                if call.name == "look_at_clip":
                    ts = [min(max(0.0, float(t)), dur - 0.05) for t in call.input["times"][:8]]
                    content = _images(p.frames_at(job.video, ts), [f"@ {t:.2f}s" for t in ts]) or "No frames."
                elif call.name == "submit_edit":
                    if renders >= MAX_RENDERS:
                        raise ValueError("No renders left. Call approve to use the last render.")
                    plan = _plan(call.input, job)
                    renders += 1
                    p.log(f"Rendering edit {renders}…", job.progress)
                    last_meta = p.render(plan, job)
                    content = _review(last_meta, job, MAX_RENDERS - renders)
                elif call.name == "approve":
                    if not last_meta:
                        raise ValueError("Nothing rendered yet. Call submit_edit first.")
                    approved, content = True, "Approved."
                else:
                    raise ValueError(f"Unknown tool {call.name}")
                results.append({"type": "tool_result", "tool_use_id": call.id, "content": content})
            except Exception as e:
                results.append({"type": "tool_result", "tool_use_id": call.id,
                                "content": f"Error: {e}", "is_error": True})
        if approved:
            break
        messages.append({"role": "user", "content": results})

    if not last_meta:
        raise RuntimeError("The AI editor did not produce an edit.")
    last_meta["edited_by"] = f"ai ({renders} render{'s' if renders != 1 else ''})"
    return last_meta
