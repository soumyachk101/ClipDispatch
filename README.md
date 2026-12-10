<p align="center">
  <img src="static/assets/relay.svg" width="320" alt="Three vertical frames moving through ClipDispatch">
</p>

<h1 align="center">ClipDispatch</h1>
<p align="center"><strong>One upload. Three destinations.</strong></p>
<p align="center">
  <a href="#run-locally">Run it locally</a> ·
  <a href="#the-workflow">The workflow</a> ·
  <a href="#live-account-setup">Connect your accounts</a>
</p>

A publishing studio for vertical videos **you make yourself**. Drop a finished clip, set the captions and audience, then dispatch to YouTube Shorts, Instagram Reels, and Facebook Reels from one place.

![ClipDispatch Studio in demo mode, with a video source on the left and three publishing destinations on the right](docs/studio.jpg)

## The workflow

| 01 · Upload | 02 · Review | 03 · Dispatch |
| --- | --- | --- |
| Drop a vertical MP4. Preview it in the studio and keep it in your local clip library. | Pick destinations, set a shared caption or per-channel overrides, then confirm accounts and visibility. | Post now or schedule in IST. Follow each delivery separately and open its post once confirmed. |

## Run locally

Install Python 3.11+ and [FFmpeg](https://ffmpeg.org/download.html), with `ffprobe` on your PATH. No Python package installation is required.

```sh
python3 app.py
# Open http://127.0.0.1:7373
python3 -m unittest discover -s tests -v
```

The server binds to loopback. **Demo mode is the default.** Upload, preview, validation, duplicate prevention, scheduling, and durable history are real local features; the three publishing destinations are simulated. Demo jobs cannot become live jobs by restarting the app. Store your original clips separately; local uploads and SQLite are kept under `.clipdispatch/`. Use `--data /path/to/private-storage` or `--port 7374` to change those settings.

### Export a compatible clip

- Vertical **9:16**, preferably **1080 × 1920**; 3–90 seconds.
- H.264, 4:2:0, progressive, 24–60 fps, no rotation tag; file size up to 260 MiB.
- For Facebook, export AAC stereo at 48 kHz and 128 kbps or above. Use a closed GOP between 2 and 5 seconds. The studio inspects common stream parameters; the platform is the final judge of acceptance.
- Use audio you have permission to publish on all selected platforms.

## Live account setup

Live posting is opt-in: configure real credentials using environment variables outside the repository, then start with `CLIPDISPATCH_ENABLE_LIVE=yes python3 app.py --live`. To populate them, use your own approved Google or Meta developer app and its official authorization flow. Browser OAuth onboarding is not part of this build; **configured does not mean verified**. Keep credentials, database files, and staged videos out of Git and backups accessible to others.

| Platform | Requirements | Verification |
| --- | --- | --- |
| YouTube | Authorize the intended channel. Provide a short-lived access token or the app's OAuth client ID, client secret and a refresh token. Set the channel ID. Give the token both upload and owner-readable scopes (for example, youtube.upload and youtube.readonly). | Use **Private** first. Confirm the correct channel and visibility in Studio before enabling public jobs. |
| Instagram | Creator/Business account. Instagram Login token and account ID with instagram_business_basic and instagram_business_content_publish. Configure a private S3-compatible staging bucket. | The worker stages the file once, waits for Meta's container, and submits only after processing. The fetch URL expires; configure a short bucket lifecycle for the `stage/` prefix. |
| Facebook | A Page, not a personal profile. Page access token and Page ID with the permissions required for Page Reels. | Use a test Page before publishing on your main Page. |

See [YouTube Data API](https://developers.google.com/youtube/data/guides/uploading_a_video), [Instagram Content Publishing](https://developers.facebook.com/documentation/instagram-platform/content-publishing) and [Facebook Page Reels](https://developers.facebook.com/documentation/video-api/guides/reels-publishing). Meta reels are public in this app; a private request with Meta destinations is rejected, not silently converted. Review the intended accounts and audience before confirming.

### Unattended scheduling

Keep the worker running on a machine with persistent local storage. For remote use, put the loopback service behind an owner-controlled private tunnel or run it on your own machine. **Do not expose the port publicly or deploy it as a multi-tenant service:** this version intentionally has no web users or routes for sign-in.

- A single worker claims due jobs in SQLite. The UI submits timezone-aware timestamps and shows them in IST.
- Each clip, destination and mode has one job; repeated clicks can't create a second job. Processing checks keep the original schedule in history.
- A confirmed safe failure can be retried. An uncertain publish or interrupted live worker goes to **Needs review**, not auto-replay; check the destination before taking further action.
- Staging and publisher protocols have offline contract tests. Live Meta approval, OAuth setup and real uploads need a test with your accounts; no real accounts were connected during development.

## File map

- `static/`: responsive Studio, Library, Activity and Connections.
- `app.py`: local HTTP API, upload validation, SQLite store and job worker.
- `publishers.py`: official publishing protocol adapters.
- `storage.py`: temporary signed HTTPS media for Instagram ingestion.
- `tests/`: local request/queue checks and mocked provider contracts.
