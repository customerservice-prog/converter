import shutil
import time
import unittest
import uuid
from unittest.mock import patch

import yt_dlp
from fastapi.testclient import TestClient

import app as module


FACEBOOK_URL="https://www.facebook.com/watch/?v=1821997995693666"
client=TestClient(module.app)


class FacebookFailureTests(unittest.TestCase):
    def setUp(self):
        self.job_ids=[]
        self.batch_ids=[]

    def tearDown(self):
        for jid in self.job_ids:
            module.jobs.pop(jid,None)
            module.STORE.drop("job",jid)
            module._last_saved.pop(jid,None)
            shutil.rmtree(module.MEDIA/jid,ignore_errors=True)
        for bid in self.batch_ids:
            module.batches.pop(bid,None)
            module.STORE.drop("batch",bid)

    def make_job(self,**kwargs):
        jid=uuid.uuid4().hex
        self.job_ids.append(jid)
        job={"id":jid,"state":"queued","video_id":FACEBOOK_URL,
             "source_url":FACEBOOK_URL,"format":"mp4","quality":0,
             "created":time.time(),"retry_count":0,"error":None,**kwargs}
        module.jobs[jid]=job
        return job

    def test_missing_public_media_is_not_misreported_as_login_or_private(self):
        exc=yt_dlp.utils.DownloadError(
            "ERROR: [facebook] 1821997995693666: No video found. Check if this post "
            "is accessible in your browser without being logged-in. If it is not, "
            "then use --cookies for authentication.")
        result=module.conversion_error(FACEBOOK_URL,exc)
        self.assertEqual(result["error_code"],"facebook_video_unavailable")
        self.assertFalse(result["retryable"])
        self.assertIn("available to the converter",result["error"])
        self.assertIn("may still play",result["error"])
        for term in ("private","deleted","--cookies","yt-dlp"):
            self.assertNotIn(term,result["error"])

    def test_explicit_auth_and_age_failures_are_not_retryable(self):
        for error,code in (
            ("This video is age-restricted and requires authentication",
             "facebook_age_restricted"),
            ("You must log in to continue", "facebook_login_required"),
            ("This video is only available for registered users", "facebook_login_required"),
            ("This video is private", "facebook_login_required"),
        ):
            with self.subTest(error=error):
                result=module.conversion_error(FACEBOOK_URL,yt_dlp.utils.DownloadError(error))
                self.assertEqual(result["error_code"],code)
                self.assertFalse(result["retryable"])

    def test_temporary_provider_errors_remain_retryable(self):
        for error in ("HTTP Error 429: Too Many Requests", "The read operation timed out",
                      "HTTP Error 503: Service Unavailable"):
            with self.subTest(error=error):
                result=module.conversion_error(FACEBOOK_URL,yt_dlp.utils.DownloadError(error))
                self.assertEqual(result["error_code"],"facebook_temporary_error")
                self.assertTrue(result["retryable"])

    def test_unclassified_parser_error_does_not_claim_login_is_required(self):
        result=module.conversion_error(FACEBOOK_URL,
            yt_dlp.utils.DownloadError("Cannot parse data; please report this issue"))
        self.assertEqual(result["error_code"],"facebook_metadata_unavailable")
        self.assertTrue(result["retryable"])
        self.assertNotIn("requires sign-in",result["error"])

    def test_conversion_persists_actionable_error_and_removes_partial_media(self):
        job=self.make_job()
        folder=module.MEDIA/job["id"]
        folder.mkdir(parents=True)
        (folder/"unfinished.part").write_bytes(b"partial download")
        with patch.object(module,"ensure_disk_space"), \
             patch.object(module,"pause_if_low_capacity"), \
             patch.object(module,"fetch_source_info",side_effect=yt_dlp.utils.DownloadError("No video found")):
            module.convert(job["id"],FACEBOOK_URL,"mp4",0)
        response=client.get("/api/jobs/"+job["id"])
        self.assertEqual(response.status_code,200,response.text)
        result=response.json()
        self.assertEqual(result["state"],"error")
        self.assertEqual(result["error_code"],"facebook_video_unavailable")
        self.assertFalse(result["retryable"])
        self.assertNotIn("retry_url",result)
        self.assertNotIn("download_url",result)
        self.assertFalse(folder.exists())
        persisted=module.STORE.load("job")[job["id"]]
        self.assertEqual(persisted["error_code"],result["error_code"])

    def test_retry_endpoint_rejects_known_source_failure_without_launching_worker(self):
        job=self.make_job(state="error",retryable=False,
                          error_code="facebook_video_unavailable",error="Facebook did not provide media.")
        # Replace the app's module binding, not threading.Thread globally:
        # TestClient/AnyIO need the real constructor for their portal threads.
        with patch.object(module,"threading") as worker_threading:
            response=client.post("/api/jobs/"+job["id"]+"/retry")
            worker_threading.Thread.assert_not_called()
        self.assertEqual(response.status_code,409,response.text)
        self.assertEqual(job["retry_count"],0)

    def test_transient_retry_clears_error_and_uses_existing_retry_limit(self):
        job=self.make_job(state="error",retryable=True,
                          error_code="facebook_temporary_error",error="Temporary provider failure")
        with patch.object(module,"threading") as worker_threading:
            response=client.post("/api/jobs/"+job["id"]+"/retry")
            worker_threading.Thread.return_value.start.assert_called_once()
        self.assertEqual(response.status_code,202,response.text)
        self.assertEqual(job["state"],"queued")
        self.assertIsNone(job["error_code"])
        self.assertEqual(job["retry_count"],1)
        job.update(state="error",retry_count=2)
        with patch.object(module,"threading") as worker_threading:
            response=client.post("/api/jobs/"+job["id"]+"/retry")
            worker_threading.Thread.assert_not_called()
        self.assertEqual(response.status_code,429,response.text)

    def test_batch_retry_leaves_unavailable_sources_alone(self):
        bid=uuid.uuid4().hex
        self.batch_ids.append(bid)
        unavailable=self.make_job(state="error",batch_id=bid,retryable=False)
        transient=self.make_job(state="error",batch_id=bid,retryable=True)
        batch={"id":bid,"state":"failed","format":"mp4","quality":0,
               "job_ids":[unavailable["id"],transient["id"]]}
        module.batches[bid]=batch
        result=module.public_batch(batch)
        self.assertEqual(result["failed"],2)
        self.assertEqual(result["retryable_failed"],1)
        with patch.object(module,"threading") as worker_threading:
            response=client.post("/api/batches/"+bid+"/retry")
            worker_threading.Thread.return_value.start.assert_called_once()
        self.assertEqual(response.status_code,202,response.text)
        self.assertEqual(unavailable["state"],"error")
        self.assertEqual(transient["state"],"queued")

    def test_deleted_standalone_download_regenerates_original_source_and_format(self):
        job=self.make_job(state="downloaded",format="mp3",quality=192,
                          file=None,retry_count=2,retryable=False,actual_quality="192 kbps")
        retry_url=module.public(job).get("retry_url")
        self.assertEqual(retry_url,"/api/jobs/"+job["id"]+"/retry")
        with patch.object(module,"threading") as worker_threading:
            response=client.post(retry_url)
            worker_threading.Thread.assert_called_once_with(
                target=module.run_queued_conversion,
                args=(job["id"],FACEBOOK_URL,"mp3",192),daemon=True)
            worker_threading.Thread.return_value.start.assert_called_once()
        self.assertEqual(response.status_code,202,response.text)
        self.assertEqual(response.json()["id"],job["id"])
        self.assertEqual(job["state"],"queued")
        self.assertEqual(job["retry_count"],0)
        self.assertIsNone(job["actual_quality"])
        self.assertEqual(job["source_url"],FACEBOOK_URL)
        self.assertEqual(module.STORE.load("job")[job["id"]]["format"],"mp3")


if __name__=="__main__":
    unittest.main()
