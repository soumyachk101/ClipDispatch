import http.client
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

from app import Problem, Store, Studio, channels, inspect_mp4, run_one
from storage import signed_url, stage_mp4


class TestStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.store = Store(self.path/"state")
        f = self.path/"sample"
        f.write_bytes(b"fixture")
        self.clip = self.store.save_clip(f, "test.mp4", "a"*64, (4.5,540,960,True))
        self.body = dict(clip_id=self.clip["id"], title="Fresh clip", caption="One caption",
                         platforms=["youtube","instagram","facebook"], audience="public",
                         scheduled_at=None, confirm=True)

    def test_one_upload_and_three_jobs_without_duplicates(self):
        first=self.store.enqueue(self.body,channels(True,{}))["jobs"]
        again=self.store.enqueue(self.body,channels(True,{}))["jobs"]
        self.assertEqual(first,again)
        self.assertEqual(len(first),3)
        self.assertEqual(len({job["id"] for job in first}),3)
        for _ in range(3):
            self.assertTrue(run_one(self.store,{}))
        self.assertFalse(run_one(self.store,{}))
        self.assertEqual({j["status"] for j in self.store.state([])["jobs"]},{"simulated"})
        self.assertTrue(all(j["url"] is None for j in self.store.state([])["jobs"]))

    def test_repeat_with_different_title_is_not_a_silent_edit(self):
        self.store.enqueue(self.body,[])
        with self.assertRaises(Problem) as ctx:
            self.store.enqueue(self.body|{"title":"Changed"},[])
        self.assertEqual(ctx.exception.status,409)

    def test_caption_override_applies_only_to_its_destination(self):
        r=self.store.enqueue(self.body|{"captions":{"instagram":"IG only"}},[])["jobs"]
        self.assertEqual({j["platform"]:j["caption"] for j in r},
                         {"youtube":"One caption","instagram":"IG only","facebook":"One caption"})

    def test_live_review_validates_target_snapshot(self):
        live=Store(self.store.root,demo=False)
        env={"YOUTUBE_ACCESS_TOKEN":"test-only","YOUTUBE_CHANNEL_ID":"expected"}
        with self.assertRaises(Problem) as ctx:
            live.enqueue(self.body|{"platforms":["youtube"],"audience":"private",
                                   "targets":{"youtube":"old"}},channels(False,env))
        self.assertEqual(ctx.exception.status,409)

    def test_reject_unconfirmed_or_private_meta(self):
        for body in (self.body|{"confirm":False}, self.body|{"audience":"private"}):
            with self.assertRaises(Problem): self.store.enqueue(body,[])

    def test_scheduled_job_not_dispatched_early(self):
        future=(datetime.now(timezone.utc)+timedelta(hours=3)).isoformat()
        self.store.enqueue(self.body|{"scheduled_at":future},[])
        self.assertFalse(run_one(self.store,{}))
        for j in self.store.state([])["jobs"]: self.assertEqual(j["status"],"queued")

    def test_restart_keeps_queue_and_separates_demo_from_live(self):
        self.store.enqueue(self.body,[])
        recovered=Store(self.store.root)
        self.assertEqual(len(recovered.state([])["jobs"]),3)
        live=Store(self.store.root,demo=False)
        self.assertEqual(live.state([])["jobs"],[])
        self.assertFalse(run_one(live,{}))

    def test_publisher_uncertainty_never_retries(self):
        live=Store(self.store.root,demo=False)
        self.body.update(platforms=["youtube"],audience="private")
        env={"YOUTUBE_ACCESS_TOKEN":"test-not-real","YOUTUBE_CHANNEL_ID":"fixture"}
        job=live.enqueue(self.body|{"targets":{"youtube":"fixture"}},channels(False,env))["jobs"][0]
        def uncertain(*args):
            args[6]({"session":"sensitive test checkpoint"})
            raise OSError("do not expose this")
        self.assertTrue(run_one(live,env,uncertain))
        state=live.state(channels(False,env))
        row=state["jobs"][0]
        self.assertEqual(row["status"],"needs_review")
        self.assertNotIn("sensitive",json.dumps(state))
        self.assertNotIn("test-not-real",json.dumps(state))
        with self.assertRaises(Problem): live.retry(job["id"])

    def test_live_pending_poll_preserves_scheduled_at_and_private_status(self):
        live=Store(self.store.root,demo=False)
        y={"YOUTUBE_ACCESS_TOKEN":"test-only","YOUTUBE_CHANNEL_ID":"fixture"}
        jobs=live.enqueue(self.body|{"platforms":["youtube"],"audience":"private","targets":{"youtube":"fixture"}},channels(False,y))
        job=jobs["jobs"][0]
        def first(*args):
            args[6]({"id":"testing"})
            return {"status":"processing"}
        self.assertTrue(run_one(live,y,first))
        waiting=live.state([])["jobs"][0]
        self.assertEqual((waiting["status"],waiting["scheduled_at"]),("waiting",job["scheduled_at"]))
        with live.tx() as con:
            con.execute("UPDATE jobs SET next_attempt_at='2000-01-01T00:00:00+00:00' WHERE id=?",(job["id"],))
        def final(*args):
            self.assertEqual(args[7],{"id":"testing"})
            return {"status":"published","audience":"private","url":"https://www.youtube.com/watch?v=fixture"}
        self.assertTrue(run_one(live,y,final))
        self.assertEqual(live.state([])["jobs"][0]["status"],"private")

    def test_reconfigured_account_cannot_receive_older_job(self):
        live=Store(self.store.root,demo=False)
        old={"YOUTUBE_ACCESS_TOKEN":"test-only","YOUTUBE_CHANNEL_ID":"old"}
        live.enqueue(self.body|{"platforms":["youtube"],"audience":"private","targets":{"youtube":"old"}},channels(False,old))
        current=old|{"YOUTUBE_CHANNEL_ID":"different"}
        def never(*args):
            self.fail("Publisher contacted a different account")
        self.assertTrue(run_one(live,current,never))
        self.assertEqual(live.state([])["jobs"][0]["status"],"needs_review")

    def test_confirmed_failure_retry_does_not_move_other_jobs(self):
        job=self.store.enqueue(self.body,[])["jobs"][0]
        self.store.finish(job["id"],"failed",error="confirmed failure")
        r=self.store.retry(job["id"])["jobs"][0]
        self.assertEqual((r["id"],r["status"],r["scheduled_at"]), (job["id"],"queued",job["scheduled_at"]))
        self.assertEqual(len(self.store.state([])["jobs"]),3)


class TestStaging(unittest.TestCase):
    env={"CLIPDISPATCH_S3_ENDPOINT":"https://objects.example.test","CLIPDISPATCH_S3_BUCKET":"clips-private",
         "CLIPDISPATCH_S3_REGION":"auto","CLIPDISPATCH_S3_ACCESS_KEY":"EXAMPLE","CLIPDISPATCH_S3_SECRET_KEY":"fake-secret"}

    def test_presigned_put_and_get_are_distinct_and_do_not_contain_secret(self):
        t=datetime(2026,12,10,tzinfo=timezone.utc)
        key="stage/"+"a"*32+".mp4"
        put=signed_url(self.env,key,"PUT",t)
        get=signed_url(self.env,key,"GET",t)
        self.assertEqual(urlsplit(get).path,"/clips-private/"+key)
        self.assertNotEqual(put,get)
        self.assertEqual(parse_qs(urlsplit(get).query)["X-Amz-Expires"],["3600"])
        self.assertNotIn("fake-secret",get)
        with self.assertRaises(ValueError): signed_url(self.env,"other","GET",t)

    def test_stage_upload_sends_bytes_and_returns_temporary_url(self):
        actions=[]
        class FakeConnection:
            def __init__(self, host, **k): actions.append(host)
            def request(self, method, target, body, headers):
                actions.extend([method,body.read(),headers["Content-Type"]])
            def getresponse(self):
                return type("Response",(),{"status":200,"read":lambda *_: b""})()
            def close(self): pass
        with tempfile.TemporaryDirectory() as d:
            file=Path(d)/"f.mp4";file.write_bytes(b"test file")
            url=stage_mp4(self.env,"a"*32,file,FakeConnection)
        self.assertEqual(actions,["objects.example.test","PUT",b"test file","video/mp4"])
        self.assertIn("X-Amz-Expires=21600",url)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"FFmpeg unavailable")
class TestHTTP(unittest.TestCase):
    def test_real_mp4_upload_range_schedule_and_security(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"fixture.mp4"
            subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","color=0x486063:s=540x960:r=24",
                            "-t","3.5","-c:v","libx264","-preset","ultrafast","-pix_fmt","yuv420p",str(path)],check=True)
            self.assertEqual(inspect_mp4(path)[1:3],(540,960))
            try:
                svr=Studio(("127.0.0.1",0),Store(Path(d)/"state"),{})
            except OSError as exc:
                self.skipTest(f"Loopback listener unavailable: {exc}")
            thread=threading.Thread(target=svr.serve_forever,daemon=True);thread.start()
            conn=http.client.HTTPConnection("127.0.0.1",svr.port,timeout=4)
            try:
                for asset,marker in (("/",b"ClipDispatch"),("/styles.css",b".shell"),("/app.js",b"/api/upload"),("/assets/relay.svg",b"<svg")):
                    conn.request("GET",asset)
                    reply=conn.getresponse()
                    self.assertEqual(reply.status,200,asset)
                    self.assertIn(marker,reply.read())
                    self.assertIn("frame-ancestors 'none'",reply.getheader("Content-Security-Policy"))
                conn.request("POST","/api/upload",path.read_bytes(),{"Content-Type":"video/mp4","X-Filename":"weekend.mp4"})
                r=conn.getresponse(); data=json.load(r);self.assertEqual(r.status,201,data)
                clip=data["clip"]
                conn.request("GET",clip["url"],headers={"Range":"bytes=0-23"})
                r=conn.getresponse();self.assertEqual(r.status,206);self.assertEqual(len(r.read()),24)
                body={"clip_id":clip["id"],"title":"demo","caption":"demo","confirm":True,"platforms":["youtube","instagram","facebook"],"audience":"public"}
                conn.request("POST","/api/jobs",json.dumps(body),{"Content-Type":"application/json","Origin":f"http://localhost:{svr.port}"})
                r=conn.getresponse();self.assertEqual(r.status,201);self.assertEqual(len(json.load(r)["jobs"]),3)
                conn.request("POST","/api/jobs",json.dumps(body),{"Content-Type":"application/json","Origin":"https://outside.example"})
                r=conn.getresponse();self.assertEqual(r.status,403);r.read()
            finally:
                conn.close();svr.shutdown();svr.server_close();thread.join()
