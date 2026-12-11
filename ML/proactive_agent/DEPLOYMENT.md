Case Monitor runs on Cloud Run service `proactive-agent`, project `tutorial-5151c`,
region `asia-south1`. Firebase Hosting deploys the React frontend separately.

PDF uploads return HTTP 202 with a durable job ID. Original PDFs and extracted
chunks are staged in the private bucket `tutorial-5151c-case-uploads`. Firestore
`case_upload_jobs` records hold processing status and checkpoints. Cloud Tasks
queue `case-upload-processing` delivers one eight-chunk batch at a time to Cloud
Run. This avoids the browser/request timeout even for large documents.

API routes, all protected by verified Firebase ID tokens:

- `POST /api/v1/upload-case-file`: queue a PDF; identical active submissions reuse
  the job, while a different concurrent PDF is rejected with the current job ID.
- `GET /api/v1/upload-jobs/active`: recover the current user's active job or last
  completed upload on refresh.
- `GET /api/v1/upload-jobs/{job_id}`: retrieve only the authenticated user's status.
- `POST /api/v1/upload-jobs/{job_id}/cancel`: cancel processing and clean staging
  data and that incomplete upload's vectors, preserving completed cases.

The internal `POST /internal/upload-tasks/{job_id}/{stage}` route accepts only a
Google-signed OIDC token for the configured worker identity and audience. Firebase
user tokens cannot invoke it. The queue runs one task at once, retries failures
up to five attempts, and uses deterministic task names and vector IDs. Each batch
checkpoints before scheduling the next; retries do not duplicate vector writes.
Completed case metadata is committed only after all chunks have been indexed.
Retrieval filters by the committed upload ID, excluding cancelled/partial uploads.

Runtime credentials: `GEMINI_API_KEY`, `PINECONE_API_KEY`, plus the existing
mounted Firebase credential or Application Default Credentials. Optional model
configuration: `GEMINI_MODEL=gemini-3.5-flash-lite`, `PINECONE_INDEX_NAME`.

Background processing configuration:

```text
UPLOAD_BUCKET=tutorial-5151c-case-uploads
UPLOAD_QUEUE=projects/tutorial-5151c/locations/asia-south1/queues/case-upload-processing
UPLOAD_WORKER_URL=https://upload-worker---proactive-agent-gxbuun7fqa-el.a.run.app
UPLOAD_TASK_AUDIENCE=https://proactive-agent-1030063559705.asia-south1.run.app
UPLOAD_TASK_SERVICE_ACCOUNT=1030063559705-compute@developer.gserviceaccount.com
```

Keep the `upload-worker` revision tag available: queued task URLs use it. Update
the tag to each tested release before promoting that release to production.
The Cloud Run identity has queue-scoped Cloud Tasks Enqueuer, bucket-scoped
Storage Object User, and permission to act as itself for task OIDC tokens. The
Cloud Tasks service agent uses its standard service-agent role.

The staging bucket enforces public-access prevention and uniform bucket access.
Staging files are deleted on completion/cancellation/failure. Its two-day lifecycle
policy removes abandoned objects. No PDF contents or credentials are put into
task payloads or frontend bundles.

`firestore.rules` denies all browser-client access to `case_upload_jobs`; only the
Admin SDK in the authenticated backend serves these records. Other collections
retain their pre-existing access rules. Deploy this rules restriction before
enabling queued uploads in production.

Deploy using Cloud Build and Artifact Registry, retaining the existing runtime
configuration, CPU/memory and instance limits:

```text
gcloud run deploy proactive-agent --source ML/proactive_agent --project tutorial-5151c --region asia-south1 --no-traffic --tag upload-worker
```

Test the tagged URL before `gcloud run services update-traffic` promotes its revision.
The Dockerfile preserves existing 1024-dimensional E5 weights by copying only
model files from the pinned prior image. ML loading is lazy; status/upload
requests do not initialize the embedding model. The HTTP `/health` startup probe
checks application readiness. No minimum instance count is needed.

Tests require Flask, Flask-Cors, python-dotenv, requests, PyPDF2, firebase-admin,
and its Google Cloud Storage dependency; ML/vector operations are mocked:

```text
python -m unittest discover -s ML/proactive_agent/tests -v
```

Before production promotion, verify: upload returns a job ID promptly; duplicate
submissions reuse it; refresh recovers status; a multi-batch PDF reaches 100%;
a different user cannot access it; cancellation prevents case metadata commitment;
temporary test documents, profiles, jobs and vectors are removed.

The old shared `test_user_local` records remain untouched and cannot safely be
assigned to individual users. Users should upload their case while signed in.
This feature's Search and Analyze steps are interactive, not scheduled monitoring.
