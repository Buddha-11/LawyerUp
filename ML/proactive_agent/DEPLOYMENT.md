Case Monitor runs as Cloud Run service `proactive-agent`, project `tutorial-5151c`,
region `asia-south1`. Firebase Hosting deploys its React frontend separately.

The service requires `GEMINI_API_KEY` and `PINECONE_API_KEY`. Optional runtime
settings are `GEMINI_MODEL` (default `gemini-3.5-flash-lite`), `PINECONE_INDEX_NAME`,
and `FIREBASE_CREDENTIALS_PATH`. Firebase uses a mounted credential file when one
exists, otherwise the Cloud Run service identity through Application Default Credentials.
Never upload `.env` or service-account JSON files as build source.

The Dockerfile copies only E5 model weights from the previous production image,
pinned by digest, preserving the 1024-dimensional embedding model used by existing
vectors. The build service account must retain read access to that Artifact Registry
repository. Application code and credentials are not inherited from that image.
InLegalBERT was a pretraining checkpoint with an untrained NER head in this app;
concept extraction now uses Gemini, supplemented by explicit Act/section references.

Build and deploy a candidate without moving production traffic:

```text
gcloud run deploy proactive-agent --source ML/proactive_agent --project tutorial-5151c --region asia-south1 --update-env-vars GEMINI_MODEL=gemini-3.5-flash-lite --startup-probe httpGet.path=/health,httpGet.port=8080,timeoutSeconds=5,periodSeconds=10,failureThreshold=24 --no-traffic --tag agent-fix
```

Retain the existing CPU, memory, secrets and maximum-instance settings. The HTTP
startup probe waits for model initialization instead of accepting a bound socket as
proof the application is ready. Gunicorn's timeout is 300 seconds. No minimum
instance count is required.

Test the tagged URL with a disposable Firebase guest account and a synthetic PDF:

1. `/health` returns the candidate revision.
2. Each API endpoint rejects missing or invalid bearer tokens with HTTP 401.
3. Authenticated PDF upload returns the guest UID, at least three search concepts,
   and a positive indexed-chunk count.
4. Article search returns results or a clear no-results message.
5. Analysis returns summaries and relevant alerts, or an explicit provider error.
6. A different account cannot search the first account's case.
7. Remove only the disposable account's profile, vectors, alerts and auth account.

Promote the tested revision with `gcloud run services update-traffic`, then remove
the candidate tag. The previous revision remains available for rollback.

Run regression tests with Flask, Flask-Cors, python-dotenv, requests, PyPDF2 and
firebase-admin installed (ML/vector operations are mocked):

```text
python -m unittest discover -s ML/proactive_agent/tests -v
```

Every API request now verifies its Firebase ID token. Previous uploads stored under
the shared `test_user_local` identity cannot safely be assigned to individual users.
They are left untouched; users should upload their case again while signed in.

This feature runs Upload → Search → Analyze when the user requests each step.
It does not currently include a scheduled background monitoring job.
