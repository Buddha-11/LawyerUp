import copy
import io
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from werkzeug.datastructures import FileStorage
from services import upload_jobs, google_service


class Snapshot:
    def __init__(self, value):
        self.value = copy.deepcopy(value)
        self.exists = value is not None

    def to_dict(self):
        return copy.deepcopy(self.value)


class Ref:
    def __init__(self, db, key):
        self.db, self.key = db, key

    def get(self, **kwargs):
        return Snapshot(self.db.data.get(self.key))


class Database:
    def __init__(self):
        self.data = {}
        self.updates = []

    def collection(self, name):
        return SimpleNamespace(document=lambda key: Ref(self, (name, key)))

    def transaction(self):
        return self

    def set(self, ref, values, merge=False):
        result = self.data.get(ref.key, {}).copy() if merge else {}
        for key, value in values.items():
            if value is upload_jobs.firestore.DELETE_FIELD:
                result.pop(key, None)
            elif isinstance(value, upload_jobs.firestore.Increment):
                result[key] = result.get(key, 0) + value.value
            else:
                result[key] = value
        self.data[ref.key] = result
        self.updates.append(result.copy())

    def update(self, ref, values):
        self.set(ref, values, merge=True)


class Blob:
    def __init__(self, files, name):
        self.files, self.name = files, name

    def upload_from_string(self, value, **kwargs):
        self.files[self.name] = value.encode() if isinstance(value, str) else value

    def download_as_bytes(self, **kwargs):
        return self.files[self.name]

    def delete(self, **kwargs):
        self.files.pop(self.name, None)


class UploadJobTests(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        self.files = {}
        self.config = {"bucket": "private-test-bucket", "queue": "projects/test/locations/test/queues/test",
                       "worker": "https://worker.example.com", "audience": "https://app.example.com",
                       "account": "worker@example.com"}
        self.patchers = [
            patch.object(upload_jobs.firestore, "transactional", side_effect=lambda function: function),
            patch.object(upload_jobs, "settings", return_value=self.config),
            patch.object(upload_jobs.storage, "Client", return_value=SimpleNamespace(
                bucket=lambda name: SimpleNamespace(blob=lambda path: Blob(self.files, path)))),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def file(self, contents=b"synthetic pdf"):
        return FileStorage(stream=io.BytesIO(contents), filename="synthetic.pdf")

    def prepared_job(self, chunks=375):
        key = "a" * 32
        self.db.data[("case_upload_jobs", key)] = {
            "job_id": key, "user_id": "alice", "status": "processing", "doc_name": "synthetic.pdf",
            "completed_chunks": 0, "total_chunks": chunks, "progress": 10,
        }
        self.db.data[("profiles", "alice")] = {"active_upload_job": key}
        self.files[f"alice/{key}/chunks.json"] = json.dumps({
            "chunks": [f"unique passage {i}" for i in range(chunks)], "terms": ["a", "b", "c"]}).encode()
        return key

    def test_upload_returns_queued_job_without_running_embeddings(self):
        with patch.object(upload_jobs, "enqueue") as enqueue:
            result = upload_jobs.submit(self.db, "alice", self.file())
        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["progress"], 2)
        self.assertNotIn("file_hash", result)
        enqueue.assert_called_once_with(result["job_id"], "prepare")

    def test_same_file_duplicate_reuses_job_and_different_file_is_rejected(self):
        with patch.object(upload_jobs, "enqueue") as enqueue:
            first = upload_jobs.submit(self.db, "alice", self.file())
            second = upload_jobs.submit(self.db, "alice", self.file())
            self.assertEqual(first["job_id"], second["job_id"])
            enqueue.assert_called_once()
            with self.assertRaises(upload_jobs.UploadBusy):
                upload_jobs.submit(self.db, "alice", self.file(b"different pdf"))

    def test_large_document_is_bounded_checkpointed_and_completed(self):
        key = self.prepared_job(375)
        index = Mock()
        with patch.object(upload_jobs, "enqueue"), patch.object(google_service, "batch_get_embeddings",
                side_effect=lambda chunks, model: [[0.1, 0.2] for _ in chunks]) as embed:
            for offset in range(0, 375, upload_jobs.BATCH_SIZE):
                upload_jobs.process(self.db, key, str(offset), Mock(), Mock(), index, lambda: "e5")
        self.assertEqual(embed.call_count, 47)
        self.assertTrue(all(len(call.args[0]) <= 8 for call in embed.call_args_list))
        job = upload_jobs.get_job(self.db, "alice", key)
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["result"]["chunks_indexed"], 375)
        self.assertEqual(job["progress"], 100)
        self.assertEqual(self.db.data[("profiles", "alice")]["monitored_upload_id"], key)
        self.assertNotIn("active_upload_job", self.db.data[("profiles", "alice")])
        self.assertEqual(upload_jobs.active_job(self.db, "alice")["job_id"], key)
        self.assertFalse(self.files)

    def test_retry_after_checkpoint_does_not_repeat_vector_writes(self):
        key = self.prepared_job(16)
        index = Mock()
        with patch.object(google_service, "batch_get_embeddings", return_value=[[0.1]] * 8), \
             patch.object(upload_jobs, "enqueue", side_effect=[RuntimeError("queue unavailable"), None]):
            with self.assertRaises(RuntimeError):
                upload_jobs.process(self.db, key, "0", Mock(), Mock(), index, lambda: "e5")
            upload_jobs.process(self.db, key, "0", Mock(), Mock(), index, lambda: "e5")
        index.upsert.assert_called_once()
        self.assertEqual(upload_jobs.get_job(self.db, "alice", key)["completed_chunks"], 8)
        self.assertEqual(index.upsert.call_args.kwargs["vectors"][0]["id"], key + "_0")

    def test_cancel_during_embedding_prevents_index_and_profile_commit(self):
        key = self.prepared_job(8)
        index = Mock()
        def cancel(*args):
            upload_jobs.finish(self.db, key, cancelled=True)
            return [[0.1]] * 8
        with patch.object(google_service, "batch_get_embeddings", side_effect=cancel):
            upload_jobs.process(self.db, key, "0", Mock(), Mock(), index, lambda: "e5")
        index.upsert.assert_not_called()
        self.assertEqual(upload_jobs.get_job(self.db, "alice", key)["status"], "cancelled")
        self.assertNotIn("monitored_upload_id", self.db.data[("profiles", "alice")])

    def test_other_account_cannot_read_job(self):
        key = self.prepared_job()
        self.assertIsNone(upload_jobs.get_job(self.db, "bob", key))
        self.assertEqual(upload_jobs.active_job(self.db, "alice")["job_id"], key)

    def test_stale_checkpoint_cannot_regress_progress(self):
        key = self.prepared_job(32)
        upload_jobs.update(self.db, key, completed_chunks=24, progress=70)
        upload_jobs.update(self.db, key, completed_chunks=8, progress=30)
        job = upload_jobs.get_job(self.db, "alice", key)
        self.assertEqual(job["completed_chunks"], 24)
        self.assertEqual(job["progress"], 70)

    def test_late_task_cannot_delete_completed_case_vectors(self):
        key = self.prepared_job(8)
        index = Mock()
        def peer_finishes(*args):
            upload_jobs.finish(self.db, key, result={"doc_name": "synthetic.pdf", "extracted_terms": []})
            return [[0.1]] * 8
        with patch.object(google_service, "batch_get_embeddings", side_effect=peer_finishes):
            upload_jobs.process(self.db, key, "0", Mock(), Mock(), index, lambda: "e5")
        index.delete.assert_not_called()
        index.upsert.assert_not_called()

    def test_existing_task_name_is_an_idempotent_success(self):
        response = Mock(status_code=409)
        with patch.object(upload_jobs.google.auth, "default", return_value=(Mock(), "test")), \
             patch.object(upload_jobs, "AuthorizedSession", return_value=Mock(post=Mock(return_value=response))):
            upload_jobs.enqueue("a" * 32, "8")
        response.raise_for_status.assert_not_called()


if __name__ == "__main__":
    unittest.main()
