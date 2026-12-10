"""One-owner, server-side delivery adapters. No action occurs at import time.

Each call advances ONE destination of a previously approved, immutable job. The
caller must hold an exclusive job lease. save(checkpoint) must commit atomically
before returning, and checkpoint/session URLs must never be exposed to clients.
Non-idempotent writes have durable intent markers. An ambiguous write is not
retried automatically. A processing result means poll this same checkpoint.
"""
from __future__ import annotations

from dataclasses import dataclass
import http.client
import ipaddress
import json
import mimetypes
from pathlib import Path
import re
import ssl
from urllib.parse import urlencode, urlsplit


META_VERSION = "v27.0"
GOOGLE = "https://www.googleapis.com"
YOUTUBE_UPLOAD = f"{GOOGLE}/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"
CHUNK = 8 * 1024 * 1024  # multiple of Google's required 256 KiB
MAX_RESPONSE = 1024 * 1024
META_HOSTS = {"graph.facebook.com", "graph.instagram.com"}
API_HOSTS = META_HOSTS | {"rupload.facebook.com", "www.googleapis.com", "youtube.googleapis.com", "oauth2.googleapis.com"}


def _result(status, message, url=None, **extra):
    return {"status": status, "message": message, "url": url, **extra}


def _setting(env, name):
    value = env.get(name, "")
    return value.strip() if isinstance(value, str) and not re.search(r"[\x00-\x1f\x7f]", value) else ""


def configured(platform, env):
    """Only checks local settings, not token freshness, scopes or connectivity."""
    if platform == "youtube":
        return bool(_setting(env, "YOUTUBE_ACCESS_TOKEN") or all(_setting(env, name) for name in
                    ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN")))
    token, node = {"instagram": ("INSTAGRAM_ACCESS_TOKEN", "INSTAGRAM_USER_ID"),
                   "facebook": ("FACEBOOK_PAGE_ACCESS_TOKEN", "FACEBOOK_PAGE_ID")}.get(platform, ("", ""))
    return bool(token and _setting(env, token) and re.fullmatch(r"[0-9]{1,40}", _setting(env, node))
                and re.fullmatch(r"v[0-9]{1,3}\.\d{1,2}", env.get("META_GRAPH_VERSION") or META_VERSION))


def _secure_url(url, hosts=None, path_prefix="/"):
    if not isinstance(url, str) or len(url) > 12288 or re.search(r"[\s\\\x00-\x1f\x7f]", url):
        return False
    try:
        p = urlsplit(url)
        return bool(p.scheme == "https" and p.hostname and p.username is None and p.password is None
                    and p.port in (None, 443) and not p.fragment and p.path.startswith(path_prefix)
                    and (not hosts or p.hostname in hosts))
    except ValueError:
        return False


def _media_url(url):
    if not _secure_url(url):
        return False
    host = urlsplit(url).hostname
    if host == "localhost" or "." not in host or host.endswith((".localhost", ".local", ".internal")):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return True  # signed storage URL constructed by the server; not fetched by this process


@dataclass
class Reply:
    code: int
    headers: dict
    data: dict

    def header(self, key):
        return next((v for k, v in self.headers.items() if k.lower() == key.lower()), "")


def _http(method, url, headers, body=None):
    """TLS only; never follows redirects or logs signed URLs, tokens or bodies."""
    if not _secure_url(url, API_HOSTS):
        raise ValueError("Invalid service URL")
    p = urlsplit(url)
    conn = http.client.HTTPSConnection(p.hostname, timeout=60, context=ssl.create_default_context())
    try:
        conn.request(method, p.path + ("?" + p.query if p.query else ""), body=body, headers=headers)
        response = conn.getresponse()
        raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise OSError("Invalid response size")
        try:
            data = json.loads(raw) if raw else {}
        except (ValueError, UnicodeError):
            data = {}
        return Reply(response.status, dict(response.getheaders()), data if isinstance(data, dict) else {})
    finally:
        conn.close()


class Halt(Exception):
    def __init__(self, status, message):
        self.result = _result(status, message)


def _id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value)


class Delivery:
    def __init__(self, platform, state, save, request):
        self.platform = platform
        self.state = dict(state or {})
        if self.state and self.state.get("platform") != platform:
            raise Halt("needs_review", "Checkpoint does not match this destination.")
        self.save = save
        self.request = request

    @property
    def step(self):
        return self.state.get("step", "")

    def mark(self, step, **fields):
        updated = {**self.state, **fields, "platform": self.platform, "step": step}
        # Deliberately do NOT catch persistence errors or proceed with side effects.
        self.save(dict(updated))
        self.state = updated

    def call(self, method, url, headers, body=None, *, mode="read", accepted=None):
        try:
            r = self.request(method, url, headers, body)
        except (OSError, http.client.HTTPException, ValueError):
            if mode == "write":
                raise Halt("needs_review", "Provider did not confirm the request. Check the account before retrying.")
            raise Halt("processing", "Could not reach the provider. Will check the same delivery again.")
        if (accepted and r.code in accepted) or 200 <= r.code < 300:
            return r
        if mode == "write" and (r.code >= 500 or r.code in (408, 409, 429) or 300 <= r.code < 400):
            raise Halt("needs_review", "Provider did not confirm the request. Check the account before retrying.")
        if mode != "write" and (r.code >= 500 or r.code in (408, 429)):
            raise Halt("processing", "Provider is temporarily unavailable. Will check again.")
        provider_error = r.data.get("error")
        if r.code in (401, 403) or (isinstance(provider_error, dict) and provider_error.get("code") == 190):
            raise Halt("blocked", "Provider denied access. Check the configured token, permissions and account.")
        if mode in ("session", "poll") and r.code in (404, 410):
            raise Halt("needs_review", "Provider no longer recognizes this upload. Check the destination before retrying.")
        raise Halt("failed", f"Provider rejected this request (HTTP {r.code}). Check the file and account settings.")

    def form(self, url, auth, fields, mode="write"):
        return self.call("POST", url, {**auth, "Content-Type": "application/x-www-form-urlencoded"},
                         urlencode(fields).encode(), mode=mode).data

    def known(self, allowed):
        if self.step not in allowed:
            raise Halt("needs_review", "Unconfirmed or unknown delivery checkpoint. No request was repeated.")


def _pending(message):
    return _result("processing", message)


def _youtube(d, path, title, caption, audience, env):
    privacy = audience or "private"
    if privacy not in ("private", "public", "unlisted"):
        raise Halt("blocked", "Choose a valid YouTube visibility.")
    if not title or len(title) > 100 or len(caption.encode()) > 5000 or any(c in title + caption for c in "<>"):
        raise Halt("blocked", "YouTube requires a title of up to 100 characters and a description of up to 5000 bytes without angle brackets.")
    d.known(("", "session", "remote"))
    token = _setting(env, "YOUTUBE_ACCESS_TOKEN")
    if not token:
        auth_reply = d.form("https://oauth2.googleapis.com/token", {},
                            {"grant_type": "refresh_token", "client_id": _setting(env, "YOUTUBE_CLIENT_ID"),
                             "client_secret": _setting(env, "YOUTUBE_CLIENT_SECRET"),
                             "refresh_token": _setting(env, "YOUTUBE_REFRESH_TOKEN")}, mode="read")
        token = _setting(auth_reply, "access_token")
        if not token:
            raise Halt("blocked", "Google did not issue an access token. Check OAuth settings.")
    auth = {"Authorization": "Bearer " + token}
    if d.step == "remote":
        vid = d.state.get("id")
        if not _id(vid):
            raise Halt("needs_review", "Invalid saved YouTube video ID.")
        response = d.call("GET", GOOGLE + "/youtube/v3/videos?" + urlencode(
            {"id": vid, "part": "status,processingDetails"}), auth, mode="poll").data
        items = response.get("items") or []
        if not items:
            raise Halt("needs_review", "YouTube no longer lists this video for the configured account.")
        item = items[0]
        if item.get("id") != vid:
            raise Halt("needs_review", "YouTube returned a different video.")
        stat = item.get("status") or {}
        proc = (item.get("processingDetails") or {}).get("processingStatus")
        if proc in ("failed", "terminated") or stat.get("uploadStatus") in ("deleted", "failed", "rejected"):
            raise Halt("failed", "YouTube did not process the video successfully.")
        if proc == "succeeded" or stat.get("uploadStatus") == "processed":
            actual = stat.get("privacyStatus")
            if actual not in ("private", "public", "unlisted"):
                raise Halt("needs_review", "YouTube processed the video but its visibility could not be verified.")
            return _result("published", f"YouTube finished processing. Visibility: {actual}.",
                           "https://www.youtube.com/watch?v=" + vid, audience=actual)
        return _pending("YouTube is processing the uploaded video.")
    total = path.stat().st_size
    if total <= 0:
        raise Halt("failed", "The video file is empty.")
    session_hosts = {"www.googleapis.com", "youtube.googleapis.com"}
    mime = mimetypes.guess_type(str(path))[0] or "video/mp4"
    if not d.step:
        expected_channel = _setting(env, "YOUTUBE_CHANNEL_ID")
        if expected_channel:
            if not re.fullmatch(r"UC[A-Za-z0-9_-]{22}", expected_channel):
                raise Halt("blocked", "Configure a valid YouTube channel ID.")
            owned = d.call("GET", GOOGLE + "/youtube/v3/channels?part=id&mine=true", auth).data
            if not any(isinstance(item, dict) and item.get("id") == expected_channel
                       for item in owned.get("items", [])):
                raise Halt("blocked", "The YouTube token does not match the configured channel. Nothing was uploaded.")
        d.mark("starting")
        res = d.call("POST", YOUTUBE_UPLOAD, {**auth, "Content-Type": "application/json",
                     "X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(total)},
                     json.dumps({"snippet": {"title": title, "description": caption, "categoryId": "22"},
                                 "status": {"privacyStatus": privacy}}).encode(), mode="write")
        session = res.header("Location")
        if not _secure_url(session, session_hosts, "/upload/"):
            raise Halt("needs_review", "Google did not return a trusted resumable session.")
        d.mark("session", session=session, size=total)
        offset = 0
    else:
        session = d.state.get("session")
        if not _secure_url(session, session_hosts, "/upload/") or total != d.state.get("size"):
            raise Halt("needs_review", "Upload session or local file changed.")
        res = d.call("PUT", session, {**auth, "Content-Length": "0", "Content-Range": f"bytes */{total}"},
                     b"", mode="session", accepted={308})
        if res.code != 308:
            return _youtube_submitted(d, res)
        offset = _next_byte(res, total)
    with path.open("rb") as source:
        source.seek(offset)
        # Finite unit of worker work; resume from Google's confirmed offset on the next tick.
        for _ in range(8):
            chunk = source.read(min(CHUNK, total - offset))
            if not chunk:
                return _pending("Checking the final YouTube upload acknowledgement.")
            end = offset + len(chunk) - 1
            res = d.call("PUT", session, {**auth, "Content-Type": mime, "Content-Length": str(len(chunk)),
                         "Content-Range": f"bytes {offset}-{end}/{total}"}, chunk, mode="session", accepted={308})
            if res.code != 308:
                return _youtube_submitted(d, res)
            new = _next_byte(res, total)
            if new != end + 1:
                return _pending("YouTube acknowledged a partial chunk. Will resume from its confirmed offset.")
            offset = new
    return _pending("Uploading to the existing YouTube session.")


def _next_byte(response, total):
    value = response.header("Range")
    if not value:
        return 0
    match = re.fullmatch(r"bytes=0-(\d+)", value)
    if not match or int(match.group(1)) >= total:
        raise Halt("needs_review", "Google returned an unexpected upload range.")
    return int(match.group(1)) + 1


def _youtube_submitted(d, reply):
    vid = reply.data.get("id")
    if not _id(vid):
        raise Halt("needs_review", "Google acknowledged the upload without a usable video ID.")
    d.mark("remote", id=vid, session=None)
    return _pending("YouTube accepted the upload. Waiting for processing.")


def _instagram(d, caption, env):
    if len(caption) > 2200:
        raise Halt("blocked", "Instagram captions must be at most 2200 characters.")
    d.known(("", "container", "publishing", "remote"))
    base = f"https://graph.instagram.com/{env.get('META_GRAPH_VERSION') or META_VERSION}"
    who = _setting(env, "INSTAGRAM_USER_ID")
    auth = {"Authorization": "Bearer " + _setting(env, "INSTAGRAM_ACCESS_TOKEN")}
    if d.step and d.state.get("owner") != who:
        raise Halt("needs_review", "The configured Instagram account has changed since this delivery started.")
    if d.step == "remote":
        vid = d.state.get("id")
        if not _id(vid):
            raise Halt("needs_review", "Invalid saved Instagram media ID.")
        # media_publish returning a media id is itself the publication acknowledgement.
        try:
            res = d.call("GET", f"{base}/{vid}?fields=permalink", auth, mode="poll")
            link = res.data.get("permalink")
        except Halt:
            # A failed optional link lookup must not negate the already-confirmed publish.
            link = None
        return _result("published", "Instagram confirmed publication.",
                       link if _secure_url(link, {"instagram.com", "www.instagram.com"}) else None, audience="public")
    if not d.step:
        url = _setting(env, "CLIPDISPATCH_MEDIA_URL")
        if not _media_url(url):
            raise Halt("blocked", "Instagram needs a reachable HTTPS video URL for this upload.")
        d.mark("starting", owner=who)
        result = d.form(f"{base}/{who}/media", auth, {"media_type": "REELS", "video_url": url, "caption": caption})
        cid = result.get("id")
        if not _id(cid):
            raise Halt("needs_review", "Instagram did not return a usable container ID.")
        d.mark("container", container=cid)
        return _pending("Instagram is preparing the reel.")
    cid = d.state.get("container")
    if not _id(cid):
        raise Halt("needs_review", "Invalid saved Instagram container.")
    info = d.call("GET", f"{base}/{cid}?fields=status_code", auth, mode="poll").data
    phase = info.get("status_code")
    if phase == "PUBLISHED":
        return _result("published", "Instagram confirmed publication.", audience="public")
    if phase in ("EXPIRED", "ERROR"):
        raise Halt("failed", "Instagram rejected or expired the media container.")
    if d.step == "publishing":
        raise Halt("needs_review", "Instagram has not confirmed the previous publish request. Do not repost.")
    if phase in ("IN_PROGRESS",):
        return _pending("Instagram is preparing the reel.")
    if phase != "FINISHED":
        raise Halt("needs_review", "Instagram returned an unrecognized container state.")
    d.mark("publishing")
    data = d.form(f"{base}/{who}/media_publish", auth, {"creation_id": cid})
    vid = data.get("id")
    if not _id(vid):
        raise Halt("needs_review", "Instagram received the request without confirming a media ID.")
    d.mark("remote", id=vid)
    return _pending("Instagram published the reel. Looking up its permalink.")


def _facebook(d, path, title, caption, env):
    d.known(("", "upload", "transferring", "ready", "publishing", "submitted"))
    base = f"https://graph.facebook.com/{env.get('META_GRAPH_VERSION') or META_VERSION}"
    reels = f"{base}/{_setting(env, 'FACEBOOK_PAGE_ID')}/video_reels"
    token = _setting(env, "FACEBOOK_PAGE_ACCESS_TOKEN")
    auth = {"Authorization": "Bearer " + token}
    owner = _setting(env, "FACEBOOK_PAGE_ID")
    if d.step and d.state.get("owner") != owner:
        raise Halt("needs_review", "The configured Facebook Page has changed since this delivery started.")
    if not d.step:
        d.mark("starting", owner=owner)
        result = d.form(reels, auth, {"upload_phase": "start"})
        vid, endpoint = result.get("video_id"), result.get("upload_url")
        if not _id(vid) or not _secure_url(endpoint, {"rupload.facebook.com"}, "/video-upload/"):
            raise Halt("needs_review", "Facebook did not return a trusted video upload session.")
        d.mark("upload", id=vid, endpoint=endpoint)
    vid = d.state.get("id")
    if not _id(vid):
        raise Halt("needs_review", "Invalid saved Facebook video ID.")
    if d.step in ("transferring", "publishing", "submitted"):
        res = d.call("GET", f"{base}/{vid}?fields=status", auth, mode="poll").data
        stat = res.get("status") or {}
        up = stat.get("uploading_phase") or {}
        pub = stat.get("publishing_phase") or {}
        proc = stat.get("processing_phase") or {}
        if (stat.get("video_status") in ("error", "expired", "upload_failed")
                or any(part.get("status") == "error" or part.get("error") or part.get("errors") for part in (up, proc, pub))
                or pub.get("publish_status") == "error"):
            raise Halt("failed", "Facebook reported a video delivery error.")
        if pub.get("publish_status") == "published" or (
                not pub.get("publish_status") and pub.get("status") in ("complete", "completed")
                and d.step in ("publishing", "submitted")):
            return _result("published", "Facebook confirmed the Page reel is published.",
                           f"https://www.facebook.com/reel/{vid}", audience="public")
        if d.step == "publishing":
            if pub.get("status") == "in_progress":
                return _pending("Facebook is completing the previous publish request.")
            raise Halt("needs_review", "Facebook has not confirmed the previous publish request. Do not repost.")
        if d.step == "submitted":
            return _pending("Facebook is processing the submitted reel.")
        if up.get("status") not in ("complete", "completed"):
            raise Halt("needs_review", "Facebook has not confirmed the interrupted transfer. Check the existing video.")
        d.mark("ready")
    if d.step == "upload":
        endpoint = d.state.get("endpoint")
        if not _secure_url(endpoint, {"rupload.facebook.com"}, "/video-upload/"):
            raise Halt("needs_review", "Invalid saved Facebook upload endpoint.")
        total = path.stat().st_size
        if total <= 0:
            raise Halt("failed", "The video file is empty.")
        with path.open("rb") as source:
            d.mark("transferring")
            res = d.call("POST", endpoint, {"Authorization": "OAuth " + token, "Content-Type": "application/octet-stream",
                         "offset": "0", "file_size": str(total), "Content-Length": str(total)}, source, mode="write")
        if res.data.get("success") is not True:
            raise Halt("needs_review", "Facebook did not confirm the file transfer.")
        d.mark("ready")
    d.mark("publishing")
    result = d.form(reels, auth, {"video_id": vid, "upload_phase": "finish", "video_state": "PUBLISHED",
                                   "title": title, "description": caption})
    if result.get("success") is not True:
        raise Halt("needs_review", "Facebook did not confirm the publish request.")
    d.mark("submitted")
    return _pending("Facebook accepted the reel. Waiting for publication.")


def execute(platform, clip_path, title, caption, audience, env, checkpoint_callback, existing_checkpoint,
            *, transport=None):
    """Advance a previously authorized dispatch; no tests should use the default transport.

    Return statuses: processing, published, failed, blocked, needs_review. Checkpoint
    callbacks are synchronous and exceptions propagate: uncommitted intent MUST stop the job.
    Provider credentials and signed session URLs are never returned in the result.
    """
    if platform not in ("youtube", "instagram", "facebook"):
        return _result("blocked", "Unsupported destination.")
    if not configured(platform, env):
        return _result("blocked", "Configure credentials and the destination account first.")
    if platform != "youtube" and audience != "public":
        return _result("blocked", "Meta Reels publish publicly. Select public visibility for this destination.")
    try:
        d = Delivery(platform, existing_checkpoint, checkpoint_callback, transport or _http)
        if platform == "youtube":
            return _youtube(d, Path(clip_path), title, caption, audience, env)
        if platform == "instagram":
            return _instagram(d, caption, env)
        return _facebook(d, Path(clip_path), title, caption, env)
    except Halt as exc:
        return exc.result
