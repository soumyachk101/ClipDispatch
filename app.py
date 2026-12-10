"""ClipDispatch: single-owner, loopback-only publishing studio."""
from __future__ import annotations

import argparse
import contextlib
from datetime import datetime, timezone, timedelta
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from urllib.parse import unquote, urlsplit
import uuid

ROOT = Path(__file__).resolve().parent
PLATFORMS = {"youtube": "YouTube Shorts", "instagram": "Instagram Reels", "facebook": "Facebook Reels"}
MAX_MEDIA = 260 * 1024 * 1024
MAX_JSON = 32 * 1024
LOG = logging.getLogger("clipdispatch")
UUID = r"[a-f0-9]{32}"


class Problem(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message
        super().__init__(message)


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def utc_time(value):
    if value is None:
        return now_iso()
    if not isinstance(value, str) or len(value) > 45:
        raise Problem(400, "Choose a valid publish time.")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.utcoffset() is None:
            raise ValueError
        dt = dt.astimezone(timezone.utc)
        now = datetime.now(timezone.utc)
        if not now + timedelta(seconds=5) < dt <= now + timedelta(days=180):
            raise ValueError
        return dt.isoformat(timespec="milliseconds")
    except (ValueError, OverflowError):
        raise Problem(400, "Choose a future time in the next 180 days.")


def inspect_mp4(path):
    if not shutil.which("ffprobe"):
        raise Problem(503, "Install FFmpeg with ffprobe, then retry.")
    try:
        with open(path, "rb") as f:
            if f.read(8)[4:] != b"ftyp":
                raise Problem(422, "Choose an MP4 video.")
        check = subprocess.run(
            [
                "ffprobe", "-v", "error", "-protocol_whitelist", "file",
                "-format_whitelist", "mov,mp4,m4a,3gp,3g2,mj2",
                "-analyzeduration", "3000000", "-probesize", "4000000",
                "-show_entries",
                "format=duration:stream=codec_name,codec_type,width,height,avg_frame_rate,"
                "pix_fmt,field_order,sample_rate,channels:stream_side_data=rotation",
                "-of", "json", str(path),
            ],
            capture_output=True, check=True, timeout=18,
        )
        meta = json.loads(check.stdout)
        v = [s for s in meta["streams"] if s["codec_type"] == "video"]
        audio = [s for s in meta["streams"] if s["codec_type"] == "audio"]
        if len(v) != 1 or len(audio) > 1:
            raise Problem(422, "Export one video track and at most one audio track.")
        stream = v[0]
        if any(abs(int(x.get("rotation", 0))) % 360 for x in stream.get("side_data_list", [])):
            raise Problem(422, "Export the file upright without a rotation tag.")
        w, h = int(stream["width"]), int(stream["height"])
        seconds = float(meta["format"]["duration"])
        num, den = map(int, stream["avg_frame_rate"].split("/"))
        fps = num / den
        if w % 2 or h % 2 or w * 16 != h * 9 or not 540 <= w <= 2160:
            raise Problem(422, "Export a 9:16 video, preferably 1080 × 1920.")
        if not math.isfinite(seconds) or not 3 <= seconds <= 90:
            raise Problem(422, "Keep your video between 3 and 90 seconds.")
        if stream.get("codec_name") != "h264" or stream.get("pix_fmt") != "yuv420p":
            raise Problem(422, "Export as H.264 MP4 with 4:2:0 color.")
        if not 24 <= fps <= 60 or stream.get("field_order") not in (None, "unknown", "progressive"):
            raise Problem(422, "Export a progressive video at 24–60 fps.")
        if audio and audio[0].get("codec_name") != "aac":
            raise Problem(422, "Export the audio as AAC.")
        fb_audio = bool(audio and audio[0].get("channels") == 2 and audio[0].get("sample_rate") == "48000")
        return seconds, w, h, fb_audio
    except (ValueError, KeyError, ZeroDivisionError, subprocess.SubprocessError, OSError):
        raise Problem(422, "Couldn't inspect this video. Try a fresh H.264 MP4 export.")


class Store:
    def __init__(self, root: Path, demo=True):
        self.root = root.resolve()
        self.root.mkdir(mode=0o700, exist_ok=True, parents=True)
        self.media = self.root / "media"
        self.media.mkdir(mode=0o700, exist_ok=True)
        self.db = self.root / "studio.sqlite3"
        self.demo = demo
        with self.tx() as con:
            con.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS clips (
                    id TEXT PRIMARY KEY, sha TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL, duration REAL NOT NULL, width INT NOT NULL,
                    height INT NOT NULL, fb_audio INT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, clip_id TEXT NOT NULL REFERENCES clips(id),
                    title TEXT NOT NULL, caption TEXT NOT NULL, platform TEXT NOT NULL,
                    audience TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL, target TEXT,
                    scheduled_at TEXT NOT NULL, created_at TEXT NOT NULL, next_attempt_at TEXT NOT NULL,
                    url TEXT, error TEXT, checkpoint TEXT NOT NULL DEFAULT '{}',
                    UNIQUE (clip_id, platform, mode)
                );
                CREATE INDEX IF NOT EXISTS job_run ON jobs(mode,status,next_attempt_at);
            """)

    @contextlib.contextmanager
    def tx(self):
        con = sqlite3.connect(self.db, timeout=12)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA foreign_keys=ON")
            with con:
                yield con
        finally:
            con.close()

    @property
    def mode(self):
        return "demo" if self.demo else "live"

    @staticmethod
    def clip_json(row):
        return {k: row[k] for k in ("id","name","duration","width","height")} | {"url": "/media/" + row["id"]}

    @staticmethod
    def job_json(row):
        return {k: row[k] for k in ("id","clip_id","title","caption","platform","status","scheduled_at","url","error")}

    def save_clip(self, temporary, name, digest, attributes):
        with self.tx() as con:
            con.execute("BEGIN IMMEDIATE")
            prior = con.execute("SELECT * FROM clips WHERE sha=?", (digest,)).fetchone()
            if prior:
                return self.clip_json(prior)
            ident = uuid.uuid4().hex
            path = self.media / f"{ident}.mp4"
            try:
                os.replace(temporary, path)
                con.execute("INSERT INTO clips VALUES (?,?,?,?,?,?,?,?)", (ident,digest,name,*attributes,now_iso()))
                row = con.execute("SELECT * FROM clips WHERE id=?", (ident,)).fetchone()
                con.commit()
                return self.clip_json(row)
            except BaseException:
                path.unlink(missing_ok=True)
                raise

    def state(self, channels):
        with self.tx() as con:
            clips = [self.clip_json(r) for r in con.execute("SELECT * FROM clips ORDER BY created_at DESC LIMIT 100")]
            jobs = [self.job_json(r) for r in con.execute("SELECT * FROM jobs WHERE mode=? ORDER BY created_at DESC LIMIT 300", (self.mode,))]
        return {"mode":self.mode,"channels":channels,"clips":clips,"jobs":jobs}

    def enqueue(self, body, channels):
        if body.get("confirm") is not True:
            raise Problem(400, "Confirm the destinations before adding jobs.")
        clip = body.get("clip_id")
        title = body.get("title")
        caption = body.get("caption", "")
        platforms = body.get("platforms")
        audience = body.get("audience")
        if not isinstance(clip,str) or not re.fullmatch(UUID, clip):
            raise Problem(400, "Upload a video first.")
        if not isinstance(title,str) or not 1 <= len(title.strip()) <= 100:
            raise Problem(400, "Enter a title of 1–100 characters.")
        if not isinstance(caption,str) or len(caption)>2200:
            raise Problem(400, "Keep the caption under 2,200 characters.")
        if not isinstance(platforms,list) or not 1 <= len(platforms) <= 3 or any(not isinstance(p,str) or p not in PLATFORMS for p in platforms) or len(set(platforms)) != len(platforms):
            raise Problem(400, "Choose at least one supported destination.")
        overrides=body.get("captions",{})
        if not isinstance(overrides,dict) or any(p not in platforms or not isinstance(v,str) or len(v)>2200
                                                for p,v in overrides.items()):
            raise Problem(400, "Override captions must belong to selected destinations and fit within 2,200 characters.")
        written={p:overrides.get(p,caption).strip() for p in platforms}
        try:
            title.encode("utf-8")
            sizes={p:len(c.encode("utf-8")) for p,c in written.items()}
        except UnicodeEncodeError:
            raise Problem(400, "Title and captions must be valid text.")
        if "youtube" in platforms and (sizes["youtube"] > 5000 or any(c in title+written["youtube"] for c in "<>")):
            raise Problem(400, "YouTube requires a description up to 5,000 UTF-8 bytes and no angle brackets in the title or description.")
        if audience not in ("private","public"):
            raise Problem(400, "Choose the post visibility.")
        if audience=="private" and any(p!="youtube" for p in platforms):
            raise Problem(400, "Private uploads are only available for YouTube.")
        targets = {x["id"]:x.get("target") for x in channels if x["connected"]}
        if not self.demo:
            active = set(targets)
            if not set(platforms) <= active:
                raise Problem(409, "Configure every selected account first.")
            snapshot=body.get("targets")
            if not isinstance(snapshot,dict) or any(snapshot.get(p)!=targets[p] for p in platforms):
                raise Problem(409, "Destination settings changed. Review the accounts before confirming again.")
        scheduled = utc_time(body.get("scheduled_at"))
        stamp = now_iso()
        result=[]
        with self.tx() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM clips WHERE id=?", (clip,)).fetchone()
            if not row:
                raise Problem(404, "This video is no longer available.")
            if not self.demo and "facebook" in platforms and not row["fb_audio"]:
                raise Problem(422, "Facebook needs AAC stereo audio at 48 kHz.")
            for platform in platforms:
                prev=con.execute("SELECT * FROM jobs WHERE clip_id=? AND platform=? AND mode=?", (clip,platform,self.mode)).fetchone()
                if prev:
                    if (prev["title"],prev["caption"],prev["audience"]) != (title.strip(),written[platform],audience):
                        raise Problem(409, f"This clip already has a {PLATFORMS[platform]} job. Check Activity.")
                    result.append(self.job_json(prev))
                    continue
                ident=uuid.uuid4().hex
                con.execute(
                    "INSERT INTO jobs (id,clip_id,title,caption,platform,audience,mode,status,target,scheduled_at,created_at,next_attempt_at) VALUES (?,?,?,?,?,?,?,'queued',?,?,?,?)",
                    (ident,clip,title.strip(),written[platform],platform,audience,self.mode,targets.get(platform),scheduled,stamp,scheduled),
                )
                result.append(self.job_json(con.execute("SELECT * FROM jobs WHERE id=?", (ident,)).fetchone()))
        return {"jobs":result}

    def retry(self, ident):
        with self.tx() as con:
            con.execute("BEGIN IMMEDIATE")
            row=con.execute("SELECT * FROM jobs WHERE id=? AND mode=?", (ident,self.mode)).fetchone()
            if not row:
                raise Problem(404, "This job wasn't found.")
            if row["status"]!="failed":
                raise Problem(409, "Only a confirmed failed job can be retried.")
            con.execute("UPDATE jobs SET status='queued', error=NULL, next_attempt_at=? WHERE id=?", (now_iso(),ident))
            return {"jobs":[self.job_json(con.execute("SELECT * FROM jobs WHERE id=?", (ident,)).fetchone())]}

    def claim(self):
        with self.tx() as con:
            con.execute("BEGIN IMMEDIATE")
            r=con.execute("SELECT * FROM jobs WHERE mode=? AND status IN ('queued','waiting') AND next_attempt_at<=? ORDER BY next_attempt_at,created_at LIMIT 1",(self.mode,now_iso())).fetchone()
            if not r:
                return None
            con.execute("UPDATE jobs SET status='processing' WHERE id=?",(r["id"],))
            return dict(r)

    def finish(self, ident, status, url=None, error=None):
        with self.tx() as con:
            if status == "waiting":
                con.execute("UPDATE jobs SET status=?,error=?,next_attempt_at=? WHERE id=?",
                            (status,error,(datetime.now(timezone.utc)+timedelta(seconds=25)).isoformat(timespec="milliseconds"),ident))
            else:
                con.execute("UPDATE jobs SET status=?,url=?,error=? WHERE id=?", (status,url,error,ident))

    def checkpoint(self, ident, value):
        payload=json.dumps(value)
        if len(payload)>32*1024: raise RuntimeError("Invalid provider checkpoint")
        with self.tx() as con:
            con.execute("UPDATE jobs SET checkpoint=? WHERE id=?", (payload,ident))

    def recover(self):
        # No automatic repost from an interrupted unknown network mutation.
        with self.tx() as con:
            con.execute("UPDATE jobs SET status=?,error=? WHERE status='processing' AND mode=?",
                        ("queued" if self.demo else "needs_review", None if self.demo else "Interrupted during an upload. Check the platform before resending.",self.mode))


def channels(demo, env):
    from storage import staging_configured
    targets = {
        "youtube":env.get("YOUTUBE_CHANNEL_ID"), "instagram":env.get("INSTAGRAM_USER_ID"),
        "facebook":env.get("FACEBOOK_PAGE_ID"),
    }
    configured = {
        "youtube": bool(env.get("YOUTUBE_CHANNEL_ID") and (env.get("YOUTUBE_ACCESS_TOKEN") or all(env.get(k) for k in
                        ("YOUTUBE_CLIENT_ID","YOUTUBE_CLIENT_SECRET","YOUTUBE_REFRESH_TOKEN")))),
        "instagram": bool(env.get("INSTAGRAM_ACCESS_TOKEN") and env.get("INSTAGRAM_USER_ID") and staging_configured(env)),
        "facebook": bool(env.get("FACEBOOK_PAGE_ACCESS_TOKEN") and env.get("FACEBOOK_PAGE_ID")),
    }
    return [
        {"id":p,"name":name,"connected":not demo and configured[p],
         "target": None if demo or not configured[p] else targets[p],
         "detail": "Simulation only" if demo else ("Account " + str(targets[p]) if configured[p] else "Setup required")}
        for p,name in PLATFORMS.items()
    ]


def run_one(store, env, execute=None):
    job=store.claim()
    if not job:
        return False
    ident=job["id"]
    if store.demo:
        store.finish(ident,"simulated")
        return True
    try:
        matches = [c for c in channels(False,env) if c["id"]==job["platform"] and c["connected"]]
        if not matches or matches[0]["target"]!=job["target"]:
            store.finish(ident,"needs_review",error="The authorized destination has changed or disconnected. No new upload was attempted.")
            return True
        if execute is None:
            from publishers import execute
        if job["status"] == "waiting" and datetime.now(timezone.utc)-datetime.fromisoformat(job["scheduled_at"])>timedelta(hours=6):
            store.finish(ident,"needs_review",error="The platform is still processing after six hours. Check it before resending.")
            return True
        snap=json.loads(job["checkpoint"])
        selected_env=dict(env)
        clip_path=store.media / (job["clip_id"]+".mp4")
        if job["platform"] == "instagram" and not snap:
            from storage import stage_mp4
            selected_env["CLIPDISPATCH_MEDIA_URL"]=stage_mp4(env,ident,clip_path)
        result=execute(
            job["platform"],clip_path,job["title"],job["caption"],job["audience"],
            selected_env,lambda value: store.checkpoint(ident,value),snap,
        )
        state={"processing":"waiting","blocked":"failed"}.get(result["status"],result["status"])
        if state=="published" and job["platform"]=="youtube":
            actual=result.get("audience")
            if actual!=job["audience"]:
                state="needs_review"
                result["message"]="YouTube reported a different or unverified visibility. Check YouTube Studio."
            elif actual=="private":
                state="private"
        if state=="failed":
            with store.tx() as con:
                checkpoint=json.loads(con.execute("SELECT checkpoint FROM jobs WHERE id=?",(ident,)).fetchone()[0])
            if checkpoint:
                state="needs_review"
        if state not in ("published","private","failed","waiting","needs_review"):
            raise ValueError("Unknown publisher result")
        url=result.get("url")
        parts=urlsplit(url or "")
        if parts.scheme!="https" or parts.hostname not in ("www.youtube.com","youtu.be","www.instagram.com","www.facebook.com","facebook.com","instagram.com","youtube.com"):
            url=None
        store.finish(ident,state,url, result.get("message") if state in ("failed", "needs_review", "waiting") else None)
    except Exception:
        LOG.warning("Publisher returned an uncertain state for job %s.", ident)
        store.finish(ident,"needs_review",error="Couldn't verify the result. Check the platform before resending.")
    return True


class Studio(ThreadingHTTPServer):
    daemon_threads=True

    def __init__(self, location, storage, env):
        super().__init__(location,Handler)
        self.store,self.env=storage,env
        self.port=self.server_address[1]
        self.hosts={f"127.0.0.1:{self.port}",f"localhost:{self.port}"}


class Handler(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(25)

    def log_message(self,*_):
        pass

    def headers_common(self, kind, size):
        self.send_header("Content-Type",kind)
        self.send_header("Content-Length",str(size))
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Frame-Options","DENY")
        self.send_header("Content-Security-Policy","default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")

    def json_out(self, data, code=200):
        raw=json.dumps(data,ensure_ascii=True).encode()
        self.send_response(code)
        self.headers_common("application/json; charset=utf-8", len(raw))
        self.end_headers()
        if self.command!="HEAD":
            self.wfile.write(raw)

    def guard(self, mutate=False):
        host=self.headers.get("Host","").lower()
        if host not in self.server.hosts:
            raise Problem(403,"Open ClipDispatch at its local address.")
        if mutate:
            origin=self.headers.get("Origin")
            if origin is not None and origin not in {"http://"+h for h in self.server.hosts}:
                raise Problem(403,"Requests must originate from ClipDispatch.")
            if self.headers.get("Sec-Fetch-Site") not in (None,"same-origin","none"):
                raise Problem(403,"Requests must originate from ClipDispatch.")
            if self.headers.get("Transfer-Encoding") is not None:
                raise Problem(400,"Send a request with a content length.")

    def length(self, maximum):
        values=self.headers.get_all("Content-Length",[])
        if len(values)!=1 or not re.fullmatch(r"[0-9]{1,12}",values[0]):
            raise Problem(411,"Send a valid content length.")
        n=int(values[0])
        if not 0<n<=maximum:
            raise Problem(413,"This upload is empty or exceeds the size limit.")
        return n

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            self.guard()
            path=urlsplit(self.path).path
            if path=="/api/state":
                return self.json_out(self.server.store.state(channels(self.server.store.demo,self.server.env)))
            if (m:=re.fullmatch(r"/media/("+UUID+r")",path)):
                return self.file(self.server.store.media/(m[1]+".mp4"),"video/mp4", True)
            if path.startswith("/static/"):
                path=path[len("/static"):]
            if path in ("/","/index.html","/app.js","/styles.css"):
                name="index.html" if path=="/" else path[1:]
                content={"index.html":"text/html; charset=utf-8","app.js":"text/javascript; charset=utf-8","styles.css":"text/css; charset=utf-8"}
                return self.file(ROOT/"static"/name,content[name])
            if (m:=re.fullmatch(r"/assets/([a-zA-Z0-9_-]+\.(?:svg|png|webp|woff2|jpg|ico))",path)):
                ext=m[1].rsplit(".",1)[1]
                return self.file(ROOT/"static"/"assets"/m[1],{"svg":"image/svg+xml","png":"image/png","webp":"image/webp","woff2":"font/woff2","jpg":"image/jpeg","ico":"image/x-icon"}[ext])
            raise Problem(404,"Not found.")
        except Problem as exc:
            self.json_out({"error":exc.message},exc.status)
        except (BrokenPipeError,ConnectionResetError,TimeoutError):
            self.close_connection=True

    def file(self, path, kind, ranges=False):
        if not path.is_file():
            raise Problem(404,"Not found.")
        size=path.stat().st_size
        lo,hi=0,size-1
        r=self.headers.get("Range") if ranges else None
        if r:
            m=re.fullmatch(r"bytes=([0-9]{0,12})-([0-9]{0,12})",r)
            if m and (m[1] or m[2]):
                if m[1]:
                    lo=int(m[1]);hi=min(size-1,int(m[2])) if m[2] else hi
                else:
                    lo=max(0,size-int(m[2]))
            if not m or not (m[1] or m[2]) or lo>hi:
                self.send_response(416)
                self.headers_common(kind,0)
                self.send_header("Content-Range",f"bytes */{size}")
                self.end_headers()
                return
        self.send_response(206 if r else 200)
        self.headers_common(kind,hi-lo+1)
        if ranges:
            self.send_header("Accept-Ranges","bytes")
        if r:
            self.send_header("Content-Range",f"bytes {lo}-{hi}/{size}")
        self.end_headers()
        if self.command!="HEAD":
            with open(path,"rb") as f:
                f.seek(lo)
                while lo<=hi:
                    data=f.read(min(512*1024,hi-lo+1))
                    if not data: break
                    self.wfile.write(data)
                    lo+=len(data)

    def do_POST(self):
        try:
            self.guard(True)
            path=urlsplit(self.path).path
            store=self.server.store
            if path=="/api/upload":
                return self.upload()
            if path=="/api/jobs":
                if self.headers.get_content_type()!="application/json":
                    raise Problem(415,"Use JSON for scheduling.")
                size=self.length(MAX_JSON)
                try:
                    body=json.loads(self.rfile.read(size))
                except (ValueError,RecursionError):
                    raise Problem(400,"Invalid JSON.")
                if not isinstance(body,dict):
                    raise Problem(400,"Invalid job.")
                return self.json_out(store.enqueue(body,channels(store.demo,self.server.env)),201)
            if (m:=re.fullmatch(r"/api/jobs/("+UUID+r")/retry",path)):
                # Require a non-form content type to block cross-origin simple requests.
                if self.headers.get_content_type()!="application/json":
                    raise Problem(415,"Use JSON for retries.")
                sizes=self.headers.get_all("Content-Length",[])
                if sizes and sizes!=["0"]:
                    self.rfile.read(self.length(MAX_JSON))
                return self.json_out(store.retry(m[1]))
            raise Problem(404,"Not found.")
        except Problem as exc:
            self.close_connection=True
            self.json_out({"error":exc.message},exc.status)
        except (BrokenPipeError,ConnectionResetError,TimeoutError):
            self.close_connection=True
        except (OSError,sqlite3.Error):
            self.close_connection=True
            LOG.error("Local storage operation failed.")
            self.json_out({"error":"Local storage is unavailable. Try again."},503)

    def upload(self):
        if not self.headers.get("X-Filename") or self.headers.get_content_type() not in ("video/mp4","application/octet-stream"):
            raise Problem(415,"Use an MP4 video.")
        total=self.length(MAX_MEDIA)
        label=unquote(self.headers["X-Filename"]).replace("\\","/").split("/")[-1].strip()
        label="".join(c for c in label if c.isprintable())[:150] or "untitled.mp4"
        h=hashlib.sha256()
        store=self.server.store
        with tempfile.NamedTemporaryFile(dir=store.root,suffix=".mp4",delete=False) as fp:
            temp=Path(fp.name)
            try:
                remaining=total
                while remaining:
                    chunk=self.rfile.read(min(1024*1024,remaining))
                    if not chunk:
                        raise Problem(400,"The upload ended early.")
                    fp.write(chunk)
                    h.update(chunk)
                    remaining-=len(chunk)
                fp.close()
                data=store.save_clip(temp,label,h.hexdigest(),inspect_mp4(temp))
                self.json_out({"clip":data},201)
            finally:
                temp.unlink(missing_ok=True)


def main():
    logging.basicConfig(level=logging.INFO)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port",type=int,default=7373)
    parser.add_argument("--data",type=Path,default=ROOT/".clipdispatch")
    parser.add_argument("--live",action="store_true",help="Use real publishers; requires explicit environment opt-in.")
    args=parser.parse_args()
    if args.live and os.environ.get("CLIPDISPATCH_ENABLE_LIVE")!="yes":
        parser.error("To enable real publishing set CLIPDISPATCH_ENABLE_LIVE=yes.")
    store=Store(args.data,demo=not args.live)
    # Serialize worker startup for this data directory without external services.
    lock=sqlite3.connect(args.data/"instance.sqlite3",timeout=.25)
    lock.execute("BEGIN EXCLUSIVE")
    store.recover()
    stop=threading.Event()
    def worker():
        while not stop.is_set():
            try:
                ran=run_one(store,os.environ)
            except sqlite3.Error:
                LOG.error("Job database unavailable.")
                ran=False
            stop.wait(.15 if ran else 1)
    with Studio(("127.0.0.1",args.port),store,os.environ) as server:
        thread=threading.Thread(target=worker,name="publisher",daemon=True)
        thread.start()
        print(f"ClipDispatch · {store.mode} · http://127.0.0.1:{server.port}",flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            thread.join(timeout=20)
            lock.close()

if __name__=="__main__":
    main()
