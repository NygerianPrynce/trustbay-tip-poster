# Home Buyer Tip Poster

Dad records a tip on his phone, opens one web page, picks the video, and presses **Make it & Post it**.
About a minute later the edited video goes out to every channel connected in Buffer.

## What happens to each video

1. Speech is transcribed on the computer itself (whisper.cpp, free, nothing sent anywhere).
2. Silence at the start and end is trimmed.
3. The video becomes vertical 1080×1920 for Reels, TikTok and Shorts. The whole clip is always shown (never cropped), between a branding bar on top and a booking line at the bottom, over a blurred copy of itself.
4. The video plays from the first frame with a big "TIP #3" stamp for ~2 seconds, so that frame is the thumbnail.
5. Word-by-word captions are added, with the spoken word highlighted.
6. The top bar (logo, website, "HOME BUYER TIP #N", title) stays on screen the whole time. After dad stops talking, a 3.5 s end card says "BOOK YOUR INSPECTION" with the website and "Follow for Tip #N+1".
7. Audio is levelled to social-media loudness.
8. The post text is written, the video is published to GitHub Pages (free), and it's sent to Buffer as an IG Reel, TikTok, YouTube Short and FB Reel.

The look (black bars, green square buttons, magnifying-glass logo, Poppins font) matches trustbayhomeinspection.com.

Tip numbers count up by themselves (`state.json`). Dad can override the number under "Extra options".

## Setup (once)

```bash
./setup.sh
```

Then fill in `.env`:

| Setting | Where to get it |
|---|---|
| `BUFFER_API_KEY` | Log in to **dad's** Buffer, go to https://publish.buffer.com/settings/api and create a key |
| `GITHUB_REPO` | Free video hosting. A public GitHub repo with Pages turned on (`NygerianPrynce/trustbay-tip-videos`). The computer running this must be signed in with `gh auth login`. Only the latest 12 videos are kept there, as a single commit, so the repo never grows |
| `S3_*` | Optional paid alternative to GitHub (e.g. Cloudflare R2) |
| `ANTHROPIC_API_KEY` | Optional. Lets Claude write a punchy title and caption from what dad said. Without it, the title is guessed from the most-mentioned word (or taken from the optional "What is this tip about?" box) |

Branding lives in `config.json`: business name, @handle, colours, hashtags, and `post_mode`
(`shareNow` posts right away, `addToQueue` uses the Buffer posting schedule). To post to only some
channels, list their Buffer channel ids in `channel_ids`.

## Running it

Double-click **Start Tip Poster.command**. The page opens at http://localhost:5055.
From a phone on the same Wi-Fi, use `http://<computer-name>.local:5055`.

To use it away from home, put the Mac on Tailscale (free) or a Cloudflare Tunnel and bookmark that address on dad's phone.

## Test without posting

```bash
.venv/bin/python pipeline.py ~/Downloads/clip.MOV --out output/test --tip 1
```
