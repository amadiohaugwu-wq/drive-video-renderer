# Render videos from Google Drive with GitHub Actions

The AI fixes the HTML and puts it in the video's own Drive folder. This repo renders it (H.265, sound effects built in Python, audio levelled, checked) and saves `<folder name>.mp4` back into the same folder.

## One-time setup (about 5 minutes)

1. Create a new **private** GitHub repo and upload everything in this folder (keep `.github` and `tools` as they are).
2. Repo -> Settings -> Secrets and variables -> Actions:
   - **Secret** `GDRIVE_CREDENTIALS`: the full contents of `config/gdrive_credentials.json` from your GLM handoff ZIP.
   - **Variable** `DRIVE_ROOT_FOLDER_ID` (optional): the ID of `Kaggle Batch Uploads`. If you leave it out, the ID of your own folder that is written into the workflow file is used.
3. Repo -> Actions -> "Render videos from Google Drive" -> Run workflow.

## The folder contract

```
Kaggle Batch Uploads / <Channel> / <Video title> /
    audio.mp3, <title>.srt          already there
    animation.html                  the fixed page (must have window.__seekTo(t); draws into #stage or a canvas)
    sfx.json                        [{"t": 12.4, "dur": 0.6, "prompt": "soft whoosh"}, ...]
    render.json                     settings; uploaded LAST, it means "ready"
```

- The MP4 is named after the folder and saved in the same folder. `Production_Output` is never touched.
- Sound effects are built in Python from `sfx.json` (thud, impact, whoosh, click, rustle/page turn, chime, hum/swell, heartbeat, footsteps, rain, wind, buzz) and mixed under the untouched narration. Nothing is played in a browser.
- The page's `#playBtn`, `#dbg`, buttons and sliders are hidden in the capture.

## What happens on each run

1. Finds video folders that have `render.json` and no `render_status.json`.
2. **Preflight** (fails in seconds with a plain message): the `__seekTo` hook exists, frames are not blank and really change, the same time gives the same picture, no JavaScript errors, `sfx.json` is valid.
3. Renders, mixes, levels the audio, then runs the quality checks (codec, size, audio clicks/clipping/dropouts, picture flicker/stutter, captions).
4. Checks pass -> `<title>.mp4`. Checks fail -> `<title>.REJECTED.mp4` (unless the job says `gate: allow`). Always `<title>.qa.json` and `render_status.json` (state, size, QA results, run link). The folder also gets the property `render_state`.
5. To render again: delete `render_status.json` (the AI does this when it re-queues).

## Good to know

- Public repos get 4 CPU cores and free minutes; private repos get 2 cores and 2000 free minutes a month.
- GitHub pauses scheduled workflows after 60 days without repo activity. Run workflow always works.
- Never commit the credentials file. Only the secret holds it.
