"""Contract tests using scripted provider replies; no sockets, accounts or tokens."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import parse_qs

import publishers as p


YOUTUBE_SESSION = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=fixture"
FACEBOOK_UPLOAD = "https://rupload.facebook.com/video-upload/v27.0/101"
SETTINGS = {
    "YOUTUBE_ACCESS_TOKEN": "fixture-y",
    "INSTAGRAM_ACCESS_TOKEN": "fixture-i",
    "INSTAGRAM_USER_ID": "123",
    "FACEBOOK_PAGE_ACCESS_TOKEN": "fixture-f",
    "FACEBOOK_PAGE_ID": "456",
    "CLIPDISPATCH_MEDIA_URL": "https://storage.example/video.mp4?signature=fixture",
}


def r(code=200, data=None, **headers):
    return p.Reply(code, headers, data or {})


class Script:
    def __init__(self, planned=()):
        self.steps = list(planned)
        self.calls = []

    def __call__(self, method, url, headers, body):
        if hasattr(body, "read"):
            body = body.read()
        self.calls.append((method, url, headers, body))
        if not self.steps:
            raise AssertionError("unexpected HTTP request: " + method)
        result = self.steps.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.file = Path(self.tmp.name) / "fixture.mp4"
        self.file.write_bytes(b"0123456789")
        self.state = {}
        self.events = []

    def save(self, cp):
        self.state = cp
        self.events.append(cp.copy())

    def run_job(self, platform, *responses, audience="public", env=None):
        self.http = Script(responses)
        result = p.execute(platform, self.file, "An example", "caption", audience,
                           SETTINGS if env is None else env, self.save, self.state, transport=self.http)
        self.assertFalse(self.http.steps, "mock had unused responses")
        self.assertNotIn("fixture-", repr(result))
        return result

    def test_no_credentials_or_implicit_publication(self):
        for platform in ("youtube", "facebook", "instagram"):
            self.assertEqual(self.run_job(platform, env={})["status"], "blocked")
        for platform in ("facebook", "instagram"):
            for audience in ("private", "unlisted", None):
                with self.subTest(platform=platform, audience=audience):
                    self.assertEqual(self.run_job(platform, audience=audience)["status"], "blocked")

    def test_callback_failure_blocks_all_remote_requests(self):
        def reject(_):
            raise RuntimeError("storage full")
        http = Script()
        for platform in ("youtube", "facebook", "instagram"):
            with self.assertRaises(RuntimeError):
                p.execute(platform, self.file, "title", "caption", "public", SETTINGS, reject, {}, transport=http)
        self.assertFalse(http.calls)

    def test_youtube_private_by_default_and_poll_not_upload_receipt(self):
        accepted = self.run_job("youtube", r(Location=YOUTUBE_SESSION), r(201, {"id": "vidFixture"}), audience=None)
        self.assertEqual(accepted["status"], "processing")
        self.assertEqual([c["step"] for c in self.events], ["starting", "session", "remote"])
        self.assertEqual(json.loads(self.http.calls[0][3])["status"], {"privacyStatus": "private"})
        self.assertEqual(self.http.calls[1][2]["Content-Range"], "bytes 0-9/10")
        self.assertEqual(self.http.calls[1][3], b"0123456789")
        pending = self.run_job("youtube", r(data={"items": [{"id": "vidFixture", "status": {"uploadStatus": "uploaded"}}]}))
        self.assertEqual(pending["status"], "processing")
        result = self.run_job("youtube", r(data={"items": [{"id": "vidFixture", "status": {"uploadStatus": "processed",
                                                              "privacyStatus": "private"}}]}))
        self.assertEqual((result["status"], result["audience"]), ("published", "private"))
        self.assertEqual(result["url"], "https://www.youtube.com/watch?v=vidFixture")

    def test_youtube_resume_uses_confirmed_offset_without_recreating(self):
        self.assertEqual(self.run_job("youtube", r(Location=YOUTUBE_SESSION), TimeoutError())["status"], "processing")
        self.assertEqual(self.state["step"], "session")
        result = self.run_job("youtube", r(308, Range="bytes=0-3"), r(201, {"id": "fixtureVideo"}))
        self.assertEqual(result["status"], "processing")
        self.assertEqual([c[0] for c in self.http.calls], ["PUT", "PUT"])
        self.assertEqual(self.http.calls[0][2]["Content-Range"], "bytes */10")
        self.assertEqual(self.http.calls[1][2]["Content-Range"], "bytes 4-9/10")
        self.assertEqual(self.http.calls[1][3], b"456789")

    def test_youtube_changed_remote_or_invalid_range_requires_review(self):
        self.state = {"platform": "youtube", "step": "session", "session": YOUTUBE_SESSION, "size": 10}
        self.assertEqual(self.run_job("youtube", r(404))["status"], "needs_review")
        self.assertEqual(self.run_job("youtube", r(308, Range="bytes=20-75"))["status"], "needs_review")
        self.state["size"] = 90
        self.assertEqual(self.run_job("youtube")["status"], "needs_review")

    def test_youtube_completed_but_ack_lost_is_recovered_read_only(self):
        self.state = {"platform": "youtube", "step": "session", "session": YOUTUBE_SESSION, "size": 10}
        self.assertEqual(self.run_job("youtube", r(201, {"id": "vid"}))["status"], "processing")
        self.assertEqual(self.state["step"], "remote")
        self.assertEqual(self.http.calls[0][3], b"")

    def test_youtube_rejected_after_transfer_not_published(self):
        self.state = {"platform": "youtube", "step": "remote", "id": "vid"}
        row = {"id": "vid", "status": {"uploadStatus": "rejected", "privacyStatus": "public"}}
        self.assertEqual(self.run_job("youtube", r(data={"items": [row]}))["status"], "failed")

    def test_youtube_refresh_and_channel_pin(self):
        env = {"YOUTUBE_CLIENT_ID": "abc", "YOUTUBE_CLIENT_SECRET": "xyz", "YOUTUBE_REFRESH_TOKEN": "refresh",
               "YOUTUBE_CHANNEL_ID": "UC" + "a" * 22}
        self.assertTrue(p.configured("youtube", env))
        result = self.run_job("youtube", r(data={"access_token": "fresh-token"}),
                              r(data={"items": [{"id": "UC" + "b" * 22}]}), env=env)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(len(self.events), 0)
        self.assertEqual(self.http.calls[0][1], "https://oauth2.googleapis.com/token")
        self.assertEqual(self.http.calls[1][2]["Authorization"], "Bearer fresh-token")

    def test_unsafe_upload_target_does_not_receive_credentials(self):
        for location in ("https://evil.example/upload/x", "https://www.googleapis.com@evil.example/upload/x",
                         "http://www.googleapis.com/upload/x", "https://www.googleapis.com:8443/upload/x"):
            self.state.clear()
            self.assertEqual(self.run_job("youtube", r(Location=location))["status"], "needs_review")
            self.assertEqual(len(self.http.calls), 1)
        self.state.clear()
        self.assertEqual(self.run_job("facebook", r(data={"video_id": "101",
                                              "upload_url": "https://graph.example/video-upload/101"}))["status"], "needs_review")
        self.assertEqual(len(self.http.calls), 1)

    def test_instagram_three_phase_workflow_and_url(self):
        self.assertEqual(self.run_job("instagram", r(data={"id": "700"}))["status"], "processing")
        fields = parse_qs(self.http.calls[0][3].decode())
        self.assertEqual(fields["media_type"], ["REELS"])
        self.assertEqual(fields["video_url"], [SETTINGS["CLIPDISPATCH_MEDIA_URL"]])
        without_link = {k: v for k, v in SETTINGS.items() if k != "CLIPDISPATCH_MEDIA_URL"}
        self.assertEqual(self.run_job("instagram", r(data={"status_code": "IN_PROGRESS"}), env=without_link)["status"], "processing")
        self.assertEqual(self.run_job("instagram", r(data={"status_code": "FINISHED"}), r(data={"id": "800"}))["status"], "processing")
        self.assertEqual(self.http.calls[1][0], "POST")
        self.assertEqual(parse_qs(self.http.calls[1][3].decode()), {"creation_id": ["700"]})
        link = "https://www.instagram.com/reel/valid/"
        result = self.run_job("instagram", r(data={"permalink": link}))
        self.assertEqual((result["status"], result["url"]), ("published", link))

    def test_instagram_lost_publish_response_does_not_repost(self):
        self.run_job("instagram", r(data={"id": "700"}))
        self.assertEqual(self.run_job("instagram", r(data={"status_code": "FINISHED"}), TimeoutError())["status"], "needs_review")
        self.assertEqual(self.state["step"], "publishing")
        self.assertEqual(self.run_job("instagram", r(data={"status_code": "FINISHED"}))["status"], "needs_review")
        result = self.run_job("instagram", r(data={"status_code": "PUBLISHED"}))
        self.assertEqual(result["status"], "published")
        self.assertIsNone(result["url"])

    def test_instagram_ack_is_not_retracted_when_optional_permalink_unavailable(self):
        self.state = {"platform": "instagram", "owner": "123", "step": "remote", "id": "123456"}
        result = self.run_job("instagram", r(403))
        self.assertEqual((result["status"], result["url"]), ("published", None))

    def test_instagram_requires_server_staged_https_url(self):
        for url in ("", "http://test.example/reel", "https://127.0.0.1/object", "https://localhost/video"):
            self.assertEqual(self.run_job("instagram", env={**SETTINGS, "CLIPDISPATCH_MEDIA_URL": url})["status"], "blocked")

    def test_facebook_multi_phase_and_actual_status(self):
        self.assertEqual(self.run_job("facebook", r(data={"video_id": "101", "upload_url": FACEBOOK_UPLOAD}),
                                     r(data={"success": True}), r(data={"success": True}))["status"], "processing")
        self.assertEqual(self.state["step"], "submitted")
        self.assertEqual(self.http.calls[1][2]["file_size"], "10")
        self.assertEqual(self.http.calls[1][2]["Authorization"], "OAuth fixture-f")
        self.assertEqual(self.http.calls[1][3], self.file.read_bytes())
        self.assertEqual(parse_qs(self.http.calls[2][3].decode())["video_state"], ["PUBLISHED"])
        # "ready" means ready for publishing, not live.
        result = self.run_job("facebook", r(data={"status": {"video_status": "ready",
                                                 "publishing_phase": {"status": "not_started"}}}))
        self.assertEqual(result["status"], "processing")
        result = self.run_job("facebook", r(data={"status": {"publishing_phase": {"publish_status": "published"}}}))
        self.assertEqual((result["status"], result["url"]), ("published", "https://www.facebook.com/reel/101"))

    def test_facebook_ambiguous_finish_is_not_replayed(self):
        self.assertEqual(self.run_job("facebook", r(data={"video_id": "101", "upload_url": FACEBOOK_UPLOAD}),
                                     r(data={"success": True}), r(503))["status"], "needs_review")
        self.assertEqual(self.state["step"], "publishing")
        result = self.run_job("facebook", r(data={"status": {"publishing_phase": {"status": "not_started"}}}))
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual([c[0] for c in self.http.calls], ["GET"])

    def test_facebook_partial_upload_cannot_be_duplicated(self):
        self.state = {"platform": "facebook", "owner": "456", "step": "transferring", "id": "101",
                      "endpoint": FACEBOOK_UPLOAD}
        result = self.run_job("facebook", r(data={"status": {"uploading_phase": {"status": "in_progress", "bytes_transfered": 3}}}))
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(len(self.http.calls), 1)

    def test_facebook_publication_phase_error_is_terminal(self):
        self.state = {"platform": "facebook", "owner": "456", "step": "submitted", "id": "101"}
        result = self.run_job("facebook", r(data={"status": {"video_status": "processing",
                               "processing_phase": {"error": {"message": "vendor data not for display"}}}}))
        self.assertEqual(result["status"], "failed")
        self.assertNotIn("vendor data", repr(result))

    def test_unknown_creation_outcome_is_never_retried(self):
        for platform in ("youtube", "instagram", "facebook"):
            self.state = {}
            self.assertEqual(self.run_job(platform, r(500))["status"], "needs_review")
            self.assertEqual(self.run_job(platform)["status"], "needs_review")
            self.assertFalse(self.http.calls)

    def test_old_account_mismatch_stops_before_any_request(self):
        for platform in ("facebook", "instagram"):
            self.state = {"platform": platform, "owner": "999", "step": "publishing"}
            self.assertEqual(self.run_job(platform)["status"], "needs_review")
        self.state = {"platform": "facebook", "step": "submitted"}
        self.assertEqual(self.run_job("youtube")["status"], "needs_review")
