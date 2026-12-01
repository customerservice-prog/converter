import asyncio
import io
import shutil
import time
import unittest
import uuid
import zipfile

from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

import app as module


client=TestClient(module.app)


class StandaloneDownloadRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.jid=uuid.uuid4().hex
        self.bid=uuid.uuid4().hex
        self.extra_job_ids=[]
        self.folder=module.MEDIA/self.jid
        self.folder.mkdir(parents=True)
        self.media=self.folder/"test.mp4"
        self.media.write_bytes(b"test-media-payload"*131072)
        self.job={"id":self.jid,"state":"ready","progress":100,"format":"mp4",
                  "quality":0,"file":str(self.media),"title":"Test download",
                  "created":time.time(),"ended":time.time()}
        module.jobs[self.jid]=self.job

    def tearDown(self):
        ids=[self.jid,*self.extra_job_ids]
        for jid in ids:
            module.jobs.pop(jid,None)
            module.STORE.drop("job",jid)
            module._last_saved.pop(jid,None)
            module.transfer_refs.pop(jid,None)
            module.completed_transfers.discard(jid)
            shutil.rmtree(module.MEDIA/jid,ignore_errors=True)
        for key,record in list(module.download_receipts.items()):
            if any(jid in record.get("jobs",{}) for jid in ids):
                module.download_receipts.pop(key,None)
                module.STORE.drop("download_receipt",key)
        module.batches.pop(self.bid,None)
        module.STORE.drop("batch",self.bid)
        module.active_batch_transfers.pop(self.bid,None)
        shutil.rmtree(self.folder,ignore_errors=True)

    def test_file_download_reports_exact_size_and_can_be_retried(self):
        expected=self.media.read_bytes()
        for _ in range(2):
            response=client.get("/api/download/"+self.jid)
            self.assertEqual(response.status_code,200,response.text[:100])
            self.assertEqual(response.headers["content-type"],"video/mp4")
            self.assertEqual(int(response.headers["content-length"]),len(expected))
            self.assertIn('attachment; filename="Test download.mp4"',response.headers["content-disposition"])
            self.assertEqual(response.content,expected)
            self.assertEqual(self.job["state"],"ready")
            self.assertTrue(self.media.exists())
            self.assertNotIn(self.jid,module.transfer_refs)
        status=client.get("/api/jobs/"+self.jid).json()
        self.assertIn("download_url",status)
        self.assertIn("folder_url",status)

    def test_interrupted_stream_keeps_original_and_releases_reservation(self):
        response=module.stream_file_after_download(self.media,"test.mp4","video/mp4",self.jid)
        self.assertEqual(module.transfer_refs[self.jid],1)
        seen=self.disconnect(response,before_first_byte=False)
        self.assertTrue(seen)
        self.assertTrue(self.media.exists())
        self.assertEqual(self.job["state"],"ready")
        self.assertNotIn(self.jid,module.transfer_refs)
        self.assertEqual(client.get("/api/download/"+self.jid).status_code,200)

    def disconnect(self,response,before_first_byte):
        seen=[]
        async def send(message):
            if message["type"]=="http.response.body":
                seen.append(message.get("body",b""))
            if before_first_byte or message["type"]=="http.response.body":
                raise OSError("Browser disconnected")
        async def receive():
            return {"type":"http.disconnect"}
        with self.assertRaises(ClientDisconnect):
            asyncio.run(response({"type":"http","asgi":{"spec_version":"2.4"}},receive,send))
        return seen

    def test_disconnect_before_first_byte_releases_file_and_zip_reservations(self):
        for kind in ("file","zip"):
            with self.subTest(kind=kind):
                if kind=="file":
                    response=module.stream_file_after_download(
                        self.media,"test.mp4","video/mp4",self.jid,batch_id=self.bid)
                else:
                    response=module.stream_zip([("test/test.mp4",self.media)],
                        "test.zip",[self.jid],batch_id=self.bid)
                self.assertEqual(module.transfer_refs[self.jid],1)
                self.assertIn(self.bid,module.active_batch_transfers)
                self.assertFalse(self.disconnect(response,before_first_byte=True))
                self.assertNotIn(self.jid,module.transfer_refs)
                self.assertNotIn(self.bid,module.active_batch_transfers)
                self.assertEqual(self.job["state"],"ready")
                self.assertTrue(self.media.exists())
                token=response.headers["x-clipconvert-receipt"]
                self.assertEqual(client.post("/api/downloads/confirm",json={"token":token,"bytes":1}).status_code,409)
        self.job["ended"]=time.time()-module.TTL-10
        module.cleanup()
        self.assertNotIn(self.jid,module.jobs)
        self.assertFalse(self.media.exists())

    def test_confirmed_save_deletes_file_immediately_and_is_idempotent(self):
        response=client.get("/api/download/"+self.jid)
        token=response.headers["x-clipconvert-receipt"]
        size=len(response.content)
        self.assertTrue(self.media.exists())
        self.assertEqual(self.job["state"],"ready")
        self.assertEqual(client.post("/api/downloads/confirm",json={"token":"x"*43,"bytes":size}).status_code,409)
        self.assertEqual(client.post("/api/downloads/confirm",json={"token":token,"bytes":size-1}).status_code,409)
        self.assertTrue(self.media.exists())
        for _ in range(2):
            confirmed=client.post("/api/downloads/confirm",json={"token":token,"bytes":size})
            self.assertEqual(confirmed.status_code,200,confirmed.text)
            self.assertEqual(confirmed.json(),{"status":"downloaded","deleted":True,"job_ids":[self.jid]})
        self.assertFalse(self.media.exists())
        self.assertEqual(self.job["state"],"downloaded")
        self.assertEqual(client.get("/api/download/"+self.jid).status_code,404)

    def test_single_zip_waits_for_save_confirmation_before_cleanup(self):
        response=client.get("/api/download/"+self.jid+"/folder")
        self.assertEqual(response.status_code,200)
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            self.assertIsNone(archive.testzip())
        self.assertTrue(self.media.exists())
        confirmed=client.post("/api/downloads/confirm",json={
            "token":response.headers["x-clipconvert-receipt"],"bytes":len(response.content)})
        self.assertEqual(confirmed.status_code,200,confirmed.text)
        self.assertFalse(self.media.exists())

    def test_native_receipt_binds_route_and_requires_completed_stream(self):
        prepared=client.post("/api/downloads/prepare",json={"url":"/api/download/"+self.jid})
        self.assertEqual(prepared.status_code,200,prepared.text)
        data=prepared.json()
        self.assertEqual(data["filename"],"Test download.mp4")
        self.assertEqual(client.post(data["confirm_url"],json={"token":data["token"]}).status_code,409)
        wrong=client.get("/api/download/"+self.jid+"/folder?receipt="+data["token"])
        self.assertEqual(wrong.status_code,409)
        response=client.get(data["download_url"])
        self.assertEqual(response.status_code,200,response.text[:100])
        self.assertEqual(response.headers["x-clipconvert-receipt"],data["token"])
        self.assertTrue(self.media.exists())
        confirmed=client.post(data["confirm_url"],json={"token":data["token"]})
        self.assertEqual(confirmed.status_code,200,confirmed.text)
        self.assertFalse(self.media.exists())

    def test_receipt_cannot_delete_a_regenerated_file_with_same_job_id(self):
        response=client.get("/api/download/"+self.jid)
        old_generation=self.job["media_generation"]
        module.change(self.jid,state="working")
        self.media.write_bytes(b"newly converted media")
        module.change(self.jid,state="ready",file=str(self.media))
        self.assertNotEqual(self.job["media_generation"],old_generation)
        confirmed=client.post("/api/downloads/confirm",json={
            "token":response.headers["x-clipconvert-receipt"],"bytes":len(response.content)})
        self.assertEqual(confirmed.status_code,409,confirmed.text)
        self.assertEqual(self.media.read_bytes(),b"newly converted media")
        self.assertEqual(self.job["state"],"ready")

    def test_prepared_batch_receipt_covers_only_selected_video_generations(self):
        self.job["batch_id"]=self.bid
        second=uuid.uuid4().hex
        self.extra_job_ids.append(second)
        second_dir=module.MEDIA/second
        second_dir.mkdir()
        second_media=second_dir/"second.mp4"
        second_media.write_bytes(b"another completed video")
        module.jobs[second]={"id":second,"state":"working","format":"mp4","quality":0,
                            "file":str(second_media),"title":"Second video","batch_id":self.bid,
                            "created":time.time()}
        module.batches[self.bid]={"id":self.bid,"state":"working","format":"mp4","quality":0,
                                  "job_ids":[self.jid,second],"created":time.time()}
        prepared=client.post("/api/downloads/prepare",json={"url":"/api/batches/"+self.bid+"/download"})
        self.assertEqual(prepared.status_code,200,prepared.text)
        self.assertEqual(prepared.json()["job_ids"],[self.jid])
        module.change(second,state="ready")
        response=client.get(prepared.json()["download_url"])
        self.assertEqual(response.status_code,200)
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            self.assertEqual(len([name for name in archive.namelist() if name.endswith(".mp4")]),1)
        confirmed=client.post("/api/downloads/confirm",json={
            "token":prepared.json()["token"],"bytes":len(response.content),"job_ids":[second]})
        self.assertEqual(confirmed.status_code,200,confirmed.text)
        self.assertEqual(confirmed.json()["job_ids"],[self.jid])
        self.assertFalse(self.media.exists())
        self.assertTrue(second_media.exists())
        self.assertEqual(module.jobs[second]["state"],"ready")

    def test_confirmation_waits_until_overlapping_transfer_finishes(self):
        response=client.get("/api/download/"+self.jid)
        payload={"token":response.headers["x-clipconvert-receipt"],"bytes":len(response.content)}
        module.reserve_downloads([self.jid])
        self.assertEqual(client.post("/api/downloads/confirm",json=payload).status_code,409)
        self.assertTrue(self.media.exists())
        module.finish_downloads([self.jid],False)
        self.assertEqual(client.post("/api/downloads/confirm",json=payload).status_code,200)
        self.assertFalse(self.media.exists())

    def test_expiry_keeps_active_stream_then_removes_retained_file(self):
        self.job["ended"]=time.time()-module.TTL-10
        module.reserve_downloads([self.jid])
        module.cleanup()
        self.assertIn(self.jid,module.jobs)
        self.assertTrue(self.media.exists())
        module.finish_downloads([self.jid],False)
        module.cleanup()
        self.assertNotIn(self.jid,module.jobs)
        self.assertFalse(self.media.exists())


if __name__=="__main__":
    unittest.main()
