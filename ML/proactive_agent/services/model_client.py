"""Small Gemini REST client using the supported generateContent endpoint."""

from types import SimpleNamespace
import time
import requests


class GeminiModel:
    def __init__(self, api_key, model):
        self.api_key = api_key
        self.model = model

    def generate_content(self, prompt):
        try:
            for attempt in range(3):
                response = requests.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent",
                    headers={"x-goog-api-key": self.api_key},
                    json={"contents": [{"parts": [{"text": prompt}]}],
                          "generationConfig": {"temperature": 0.2, "maxOutputTokens": 2048}},
                    timeout=(10, 45),
                )
                if response.status_code not in (429, 500, 502, 503, 504) or attempt == 2:
                    break
                time.sleep(2 ** attempt)
            if not response.ok:
                # Never include request headers or provider payloads in client errors.
                raise RuntimeError(f"Model provider returned HTTP {response.status_code}.")
            candidates = response.json().get("candidates", [])
            parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
            text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
            if not text.strip():
                raise RuntimeError("Model provider returned no usable text.")
            return SimpleNamespace(text=text.strip())
        except requests.RequestException as error:
            raise RuntimeError("Model provider could not be reached. Please retry.") from error
