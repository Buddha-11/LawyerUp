"""Regressions for authentication, provider failures and per-user case analysis."""

import importlib.util
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# These tests mock vector/ML operations; no model downloads or live data are needed.
for name in ("sentence_transformers", "duckduckgo_search", "pinecone", "langchain_text_splitters"):
    sys.modules[name] = Mock()
from services import firebase_service, google_service, extraction_service
from services import pinecone_service, pipeline, gemini_service
from services.model_client import GeminiModel


class AuthenticationTests(unittest.TestCase):
    def test_missing_or_malformed_token_is_rejected(self):
        for header in ("", "Basic token", "Bearer "):
            with self.subTest(header=header), patch.object(firebase_service.auth, "verify_id_token") as verify:
                with self.assertRaises(ValueError):
                    firebase_service.verify_token(SimpleNamespace(headers={"Authorization": header}))
                verify.assert_not_called()

    def test_identity_comes_from_verified_token(self):
        with patch.object(firebase_service.auth, "verify_id_token", return_value={"uid": "alice"}) as verify:
            self.assertEqual(firebase_service.verify_token(
                SimpleNamespace(headers={"Authorization": "Bearer valid-token"})), "alice")
            verify.assert_called_once_with("valid-token")

    def test_provider_details_not_disclosed_on_bad_token(self):
        with patch.object(firebase_service.auth, "verify_id_token", side_effect=Exception("private")):
            with self.assertRaisesRegex(ValueError, "session has expired") as error:
                firebase_service.verify_token(SimpleNamespace(headers={"Authorization": "Bearer bad"}))
            self.assertNotIn("private", str(error.exception))


class ModelTests(unittest.TestCase):
    def test_current_model_uses_header_auth_and_ignores_thoughts(self):
        response = Mock(ok=True, status_code=200)
        response.json.return_value = {"candidates": [{"content": {"parts": [
            {"text": "private reasoning", "thought": True}, {"text": "public answer"}]}}]}
        with patch("services.model_client.requests.post", return_value=response) as post:
            answer = GeminiModel("test-key", "gemini-3.5-flash-lite").generate_content("test prompt")
            self.assertEqual(answer.text, "public answer")
            self.assertNotIn("test-key", post.call_args.args[0])
            self.assertEqual(post.call_args.kwargs["headers"]["x-goog-api-key"], "test-key")

    def test_retired_model_returns_failure_without_provider_payload(self):
        response = Mock(ok=False, status_code=404, text="private provider details")
        with patch("services.model_client.requests.post", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "HTTP 404") as error:
                GeminiModel("test-key", "retired-model").generate_content("test")
            self.assertNotIn("private", str(error.exception))

    def test_temporary_provider_failure_is_retried(self):
        busy = Mock(ok=False, status_code=503)
        good = Mock(ok=True, status_code=200)
        good.json.return_value = {"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}
        with patch("services.model_client.requests.post", side_effect=[busy, good]) as post, \
             patch("services.model_client.time.sleep"):
            self.assertEqual(GeminiModel("key", "model").generate_content("test").text, "OK")
            self.assertEqual(post.call_count, 2)

    def test_retries_are_bounded(self):
        with patch("services.model_client.requests.post", return_value=Mock(ok=False, status_code=503)) as post, \
             patch("services.model_client.time.sleep"):
            with self.assertRaises(RuntimeError):
                GeminiModel("key", "model").generate_content("test")
            self.assertEqual(post.call_count, 3)

    def test_empty_exact_search_broadens_with_same_date_filter(self):
        search = Mock()
        search.text.side_effect = [[], [{"title": "Update", "href": "https://example.com", "body": "News"}]]
        with patch.object(google_service, "DDGS", return_value=search):
            articles = google_service.scan_public_sources(["minimum wage compliance"], days_back=7, max_results=1)
        self.assertEqual(len(articles), 1)
        self.assertEqual(search.text.call_args.kwargs["timelimit"], "w")
        self.assertNotIn('"', search.text.call_args.args[0])

    def test_extraction_and_summarization_do_not_hide_model_failures(self):
        model = Mock()
        model.generate_content.side_effect = RuntimeError("provider failed")
        with self.assertRaises(RuntimeError):
            gemini_service.get_legal_concepts(model, "synthetic contract")
        with self.assertRaises(RuntimeError):
            gemini_service.summarize_articles(model, [{"title": "Synthetic article"}])

    def test_explicit_legal_references_do_not_include_party_names(self):
        references = extraction_service.initialize_legal_ner_model()
        entities = extraction_service.extract_legal_entities(
            "Alice and Bob signed under the Indian Contract Act, 1872. Section 73 applies.", references)
        self.assertTrue(any("Contract Act" in item for item in entities))
        self.assertFalse(any("Alice" in item or "Bob" in item for item in entities))


class PipelineTests(unittest.TestCase):
    def test_failed_indexing_does_not_replace_existing_case_metadata(self):
        pdf = Mock(filename="synthetic.pdf")
        extraction = {"full_text": "synthetic case", "extracted_search_terms": ["a", "b", "c"]}
        with patch.object(pipeline, "get_profile_from_firestore", return_value={"doc_upload_count": 1}), \
             patch.object(pipeline, "run_extraction_pipeline", return_value=extraction), \
             patch.object(pipeline, "validate_extraction_results", return_value=(True, None)), \
             patch.object(pipeline, "chunk_document", return_value=["chunk"]), \
             patch.object(pipeline, "batch_get_embeddings", return_value=[[0.1]]), \
             patch.object(pipeline, "upsert_document_chunks", side_effect=RuntimeError("offline")), \
             patch.object(pipeline, "update_profile_metadata") as update:
            result = pipeline.process_case_file_upload(Mock(), Mock(), Mock(), "e5", Mock(), "alice", pdf)
        self.assertFalse(result["success"])
        update.assert_not_called()

    def run_analysis(self):
        with patch.object(pipeline, "get_profile_from_firestore", return_value={"monitored_doc_name": "synthetic.pdf"}):
            return pipeline.run_article_analysis_pipeline(Mock(), Mock(), "e5", Mock(), "alice",
                                                         [{"title": "Test", "link": "https://example.com"}])

    def test_no_summaries_is_failure(self):
        with patch.object(pipeline, "summarize_articles", return_value=[]):
            result = self.run_analysis()
        self.assertFalse(result["success"])

    def test_retrieval_failure_is_not_no_impact(self):
        index = Mock()
        index.query.side_effect = RuntimeError("offline")
        with self.assertRaises(RuntimeError):
            pinecone_service.query_pinecone(index, "alice", [0.1])

    def test_failed_analysis_is_not_successful_zero_alerts(self):
        with patch.object(pipeline, "summarize_articles", return_value=[{"title": "Test", "summary": "summary"}]), \
             patch.object(pipeline, "get_embedding", side_effect=RuntimeError("offline")):
            result = self.run_analysis()
        self.assertFalse(result["success"])
        self.assertEqual(result["failed_articles"], 1)

    def test_alert_includes_analysis_and_user_filter(self):
        briefing = {"title": "Test", "summary": "Summary", "link": "https://example.com"}
        matches = [{"document_id": "doc", "score": 0.9, "source": "synthetic.pdf"}]
        with patch.object(pipeline, "summarize_articles", return_value=[briefing]), \
             patch.object(pipeline, "get_embedding", return_value=[0.1]), \
             patch.object(pipeline, "query_pinecone", return_value=matches) as query, \
             patch.object(pipeline, "generate_actionable_alert", return_value="Review this clause."), \
             patch.object(pipeline, "save_alert_to_firestore", return_value="alert") as save:
            result = self.run_analysis()
        self.assertTrue(result["success"])
        self.assertEqual(query.call_args.kwargs["user_id"], "alice")
        self.assertEqual(save.call_args.args[1], "alice")
        self.assertEqual(result["alerts"][0]["impact_analysis"], "Review this clause.")


class APITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.object(firebase_service, "initialize_firebase", return_value=Mock()), \
             patch.object(google_service, "initialize_llama_embeddings", return_value="e5"), \
             patch.object(gemini_service, "initialize_gemini_generative_model", return_value=Mock()), \
             patch.object(pinecone_service, "initialize_pinecone", return_value=Mock()), \
             patch.object(extraction_service, "initialize_legal_ner_model", return_value=Mock()):
            spec = importlib.util.spec_from_file_location("agent_test_app", ROOT / "app.py")
            cls.module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.module)
        cls.client = cls.module.app.test_client()

    def test_endpoints_require_authentication_and_include_cors(self):
        for route in ("upload-case-file", "search-articles", "analyze-articles"):
            with self.subTest(route=route):
                response = self.client.post("/api/v1/" + route, json={},
                    headers={"Origin": "https://lawyerup-frontend.web.app"})
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.headers["Access-Control-Allow-Origin"],
                                 "https://lawyerup-frontend.web.app")

    def test_job_routes_require_authentication(self):
        key = "a" * 32
        self.assertEqual(self.client.get("/api/v1/upload-jobs/active").status_code, 401)
        self.assertEqual(self.client.get("/api/v1/upload-jobs/" + key).status_code, 401)
        self.assertEqual(self.client.post("/api/v1/upload-jobs/" + key + "/cancel").status_code, 401)
        self.assertEqual(self.client.post("/internal/upload-tasks/" + key + "/0").status_code, 401)

    def test_upload_returns_job_immediately(self):
        import io
        queued = {"success": True, "job_id": "a" * 32, "status": "queued", "progress": 2}
        with patch.object(self.module, "verify_token", return_value="alice"), \
             patch.object(self.module.upload_jobs, "submit", return_value=queued), \
             patch.object(self.module, "process_case_file_upload") as synchronous_pipeline:
            response = self.client.post("/api/v1/upload-case-file",
                data={"file": (io.BytesIO(b"synthetic PDF fixture"), "test.pdf")})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json["job_id"], queued["job_id"])
        synchronous_pipeline.assert_not_called()

    def test_search_passes_verified_identity_and_validates_date_range(self):
        with patch.object(self.module, "verify_token", return_value="alice"), \
             patch.object(self.module, "run_article_search_pipeline", return_value={
                 "success": True, "articles_found": 0, "articles": [], "search_query": "test"}) as search:
            self.assertEqual(self.client.post("/api/v1/search-articles", json={"days_back": 31}).status_code, 400)
            response = self.client.post("/api/v1/search-articles", json={"days_back": 7})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(search.call_args.kwargs["user_id"], "alice")


if __name__ == "__main__":
    unittest.main()
