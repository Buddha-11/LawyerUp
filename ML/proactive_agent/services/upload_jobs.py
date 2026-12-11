"""Durable PDF uploads, processed in small Cloud Tasks batches on Cloud Run."""

import base64
import hashlib
import io
import json
import os
import time
import uuid

import google.auth
from google.auth.transport.requests import AuthorizedSession, Request
from google.cloud import storage
from google.oauth2 import id_token
from firebase_admin import firestore
from werkzeug.datastructures import FileStorage

TERMINAL = {"completed", "failed", "cancelled"}
BATCH_SIZE = 8


class UploadBusy(Exception):
    def __init__(self, job):
        self.job = job


def settings():
    return {
        "bucket": os.environ["UPLOAD_BUCKET"],
        "queue": os.environ["UPLOAD_QUEUE"],
        "worker": os.environ["UPLOAD_WORKER_URL"].rstrip("/"),
        "audience": os.environ["UPLOAD_TASK_AUDIENCE"],
        "account": os.environ["UPLOAD_TASK_SERVICE_ACCOUNT"],
    }


def public_job(job):
    fields = ("job_id", "status", "stage", "progress", "doc_name", "completed_chunks",
              "total_chunks", "error", "result")
    return {"success": job["status"] not in ("failed", "cancelled"),
            **{key: job[key] for key in fields if key in job}}


def job_ref(db, job_id):
    if not isinstance(job_id, str) or len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
        raise ValueError("Invalid upload job.")
    return db.collection("case_upload_jobs").document(job_id)


def get_job(db, user_id, job_id):
    snapshot = job_ref(db, job_id).get()
    job = snapshot.to_dict() if snapshot.exists else None
    if not job or job.get("user_id") != user_id:
        return None
    return job


def active_job(db, user_id):
    profile = db.collection("profiles").document(user_id).get().to_dict() or {}
    key = profile.get("active_upload_job") or profile.get("last_upload_job")
    return get_job(db, user_id, key) if key else None


def enqueue(job_id, stage):
    config = settings()
    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    response = AuthorizedSession(credentials).post(
        f"https://cloudtasks.googleapis.com/v2/{config['queue']}/tasks",
        json={"task": {
            "name": f"{config['queue']}/tasks/{job_id}-{stage}",
            "dispatchDeadline": "600s",
            "httpRequest": {
                "httpMethod": "POST",
                "url": f"{config['worker']}/internal/upload-tasks/{job_id}/{stage}",
                "headers": {"Content-Type": "application/json"},
                "body": base64.b64encode(b"{}").decode(),
                "oidcToken": {"serviceAccountEmail": config["account"],
                              "audience": config["audience"]},
            },
        }}, timeout=30,
    )
    if response.status_code != 409:  # Deterministic task names make retries safe.
        response.raise_for_status()


def verify_worker(request):
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return False
    try:
        config = settings()
        token = id_token.verify_oauth2_token(header[7:], Request(), audience=config["audience"])
        return token.get("email") == config["account"] and token.get("email_verified") is True
    except Exception:
        return False


def submit(db, user_id, file):
    contents = file.read()
    file.seek(0)
    digest = hashlib.sha256(contents).hexdigest()
    key = uuid.uuid4().hex
    ref = job_ref(db, key)
    profile_ref = db.collection("profiles").document(user_id)
    job = {"job_id": key, "user_id": user_id, "file_hash": digest,
           "doc_name": os.path.basename(file.filename), "status": "uploading",
           "stage": "Saving PDF", "progress": 0, "created_at": time.time(),
           "updated_at": time.time(), "completed_chunks": 0, "total_chunks": 0}

    @firestore.transactional
    def reserve(transaction):
        profile = profile_ref.get(transaction=transaction).to_dict() or {}
        active = profile.get("active_upload_job")
        if active:
            previous = job_ref(db, active).get(transaction=transaction).to_dict()
            if previous and previous["status"] not in TERMINAL:
                if previous.get("file_hash") == digest:
                    return previous
                raise UploadBusy(previous)
        transaction.set(ref, job)
        transaction.set(profile_ref, {"active_upload_job": key}, merge=True)
        return job

    reserved = reserve(db.transaction())
    if reserved["job_id"] != key:
        return public_job(reserved)
    try:
        storage.Client().bucket(settings()["bucket"]).blob(f"{user_id}/{key}/source.pdf").upload_from_string(
            contents, content_type="application/pdf", timeout=60)
        update(db, key, status="queued", stage="Queued for processing", progress=2)
        enqueue(key, "prepare")
    except Exception:
        fail(db, key, "Could not queue the document. Please try again.")
        raise
    return public_job(ref.get().to_dict())


def update(db, key, **fields):
    ref = job_ref(db, key)

    @firestore.transactional
    def guarded(transaction):
        job = ref.get(transaction=transaction).to_dict()
        if not job or job["status"] in TERMINAL:
            return False
        if "completed_chunks" in fields and job.get("completed_chunks", 0) >= fields["completed_chunks"]:
            return True
        transaction.update(ref, {**fields, "updated_at": time.time()})
        return True
    return guarded(db.transaction())


def finish(db, key, result=None, error=None, cancelled=False):
    ref = job_ref(db, key)

    @firestore.transactional
    def commit(transaction):
        job = ref.get(transaction=transaction).to_dict()
        if not job or job["status"] in TERMINAL:
            return
        profile_ref = db.collection("profiles").document(job["user_id"])
        profile = profile_ref.get(transaction=transaction).to_dict() or {}
        status = "cancelled" if cancelled else "failed" if error else "completed"
        fields = {"status": status, "updated_at": time.time(), "stage": status.capitalize()}
        if result:
            fields.update(result=result, progress=100)
        if error:
            fields["error"] = error
        transaction.update(ref, fields)
        if profile.get("active_upload_job") == key:
            changes = {"active_upload_job": firestore.DELETE_FIELD}
            if result:
                changes.update(monitored_doc_name=result["doc_name"],
                               extracted_search_terms=result["extracted_terms"],
                               monitored_upload_id=key,
                               last_upload_job=key,
                               doc_upload_count=firestore.Increment(1),
                               last_updated=firestore.SERVER_TIMESTAMP)
            transaction.set(profile_ref, changes, merge=True)
    commit(db.transaction())


def cleanup(job):
    bucket = storage.Client().bucket(settings()["bucket"])
    for name in ("source.pdf", "chunks.json"):
        blob = bucket.blob(f"{job['user_id']}/{job['job_id']}/{name}")
        try:
            blob.delete(timeout=30)
        except Exception as error:
            if getattr(error, "code", None) != 404:
                raise


def discard_vectors(index, key):
    # Only this unfinished upload's vectors; completed cases remain untouched.
    index.delete(filter={"upload_id": key})


def discard_incomplete(db, index, key):
    job = job_ref(db, key).get().to_dict()
    if job and job["status"] in ("failed", "cancelled"):
        discard_vectors(index, key)


def fail(db, key, message):
    finish(db, key, error=message)
    snapshot = job_ref(db, key).get()
    if snapshot.exists:
        cleanup(snapshot.to_dict())


def process(db, key, stage, model, ner, index, ensure_embeddings):
    """One bounded batch; checkpoint and enqueue the next instead of keeping HTTP open."""
    from .extraction_service import run_extraction_pipeline, validate_extraction_results
    from .pinecone_service import chunk_document
    from .google_service import batch_get_embeddings

    ref = job_ref(db, key)
    job = ref.get().to_dict()
    if not job:
        return
    if job["status"] in TERMINAL:
        discard_incomplete(db, index, key)
        cleanup(job)
        return
    bucket = storage.Client().bucket(settings()["bucket"])
    prefix = f"{job['user_id']}/{key}/"
    if stage == "prepare":
        if job.get("total_chunks"):
            enqueue(key, str(job["completed_chunks"]))
            return
        if not update(db, key, status="processing", stage="Reading PDF and extracting concepts", progress=5):
            return
        contents = bucket.blob(prefix + "source.pdf").download_as_bytes(timeout=60)
        file = FileStorage(stream=io.BytesIO(contents), filename=job["doc_name"])
        from PyPDF2.errors import PdfReadError
        try:
            extracted = run_extraction_pipeline(file, model, ner)
        except (ValueError, PdfReadError):
            fail(db, key, "The PDF could not be read. Use a PDF with selectable text and no password protection.")
            return
        valid, error = validate_extraction_results(extracted)
        if not valid:
            fail(db, key, error)
            return
        chunks = chunk_document(extracted["full_text"], chunk_size=1000, chunk_overlap=200)
        payload = {"chunks": chunks, "terms": extracted["extracted_search_terms"]}
        bucket.blob(prefix + "chunks.json").upload_from_string(json.dumps(payload), content_type="application/json")
        if not update(db, key, total_chunks=len(chunks), stage="Indexing document", progress=10):
            cleanup(job)
            return
        enqueue(key, "0")
        return

    start = int(stage)
    payload = json.loads(bucket.blob(prefix + "chunks.json").download_as_bytes(timeout=60))
    chunks = payload["chunks"]
    end = min(start + BATCH_SIZE, len(chunks))
    if start >= len(chunks):
        return
    if job["completed_chunks"] < end:
        if start != job["completed_chunks"]:
            return
        embeddings = batch_get_embeddings(chunks[start:end], ensure_embeddings())
        if len(embeddings) != end - start or any(vector is None for vector in embeddings):
            raise RuntimeError("Embedding batch failed.")
        # Respect cancellation before writing vectors or committing metadata.
        if ref.get().to_dict()["status"] in TERMINAL:
            discard_incomplete(db, index, key)
            cleanup(job)
            return
        vectors = [{"id": f"{key}_{start + i}", "values": vector,
                    "metadata": {"user_id": job["user_id"], "upload_id": key,
                                 "source": job["doc_name"], "text": chunks[start + i],
                                 "chunk_index": start + i}}
                   for i, vector in enumerate(embeddings)]
        index.upsert(vectors=vectors)
        if not update(db, key, completed_chunks=end,
                      progress=10 + int(85 * end / len(chunks)),
                      stage=f"Indexing {end} of {len(chunks)} chunks"):
            discard_incomplete(db, index, key)
            cleanup(job)
            return
    end = max(end, ref.get().to_dict().get("completed_chunks", 0))
    if end < len(chunks):
        enqueue(key, str(end))
    else:
        result = {"success": True, "user_id": job["user_id"], "doc_name": job["doc_name"],
                  "chunks_indexed": len(chunks), "extracted_terms": payload["terms"],
                  "extracted_terms_count": len(payload["terms"])}
        finish(db, key, result=result)
        if ref.get().to_dict()["status"] != "completed":
            discard_incomplete(db, index, key)
        cleanup(job)
