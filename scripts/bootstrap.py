"""Bootstrap Ollama models and Open WebUI user / API key / Knowledge Base."""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path

import httpx

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [bootstrap] %(message)s",
)
log = logging.getLogger("bootstrap")


def wait_for_http(client: httpx.Client, url: str, name: str, retries: int = 90) -> None:
    for attempt in range(1, retries + 1):
        try:
            resp = client.get(url)
            if resp.status_code < 500:
                log.info("%s is ready (%s -> %s)", name, url, resp.status_code)
                return
        except Exception as exc:
            if attempt % 10 == 0 or attempt == 1:
                log.info("Waiting for %s (%d/%d): %s", name, attempt, retries, exc)
        time.sleep(2)
    raise RuntimeError(f"Timed out waiting for {name} at {url}")


def ensure_ollama_model(ollama_url: str, model: str) -> None:
    with httpx.Client(base_url=ollama_url, timeout=60.0) as client:
        tags_resp = client.get("/api/tags")
        tags_resp.raise_for_status()
        existing = {m.get("name", "") for m in tags_resp.json().get("models", [])}
        # Ollama stores tags like "nomic-embed-text:latest" when pulled without ":tag"
        candidates = {model, f"{model}:latest"} if ":" not in model else {model}
        if existing & candidates:
            log.info("Ollama model already present: %s", model)
            return

    log.info("Pulling Ollama model '%s' (this may take a minute on first boot)...", model)
    with httpx.Client(base_url=ollama_url, timeout=httpx.Timeout(600.0, connect=30.0)) as client:
        with client.stream("POST", "/api/pull", json={"name": model, "stream": True}) as resp:
            resp.raise_for_status()
            last_status = ""
            for line in resp.iter_lines():
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                status = data.get("status", "")
                if status and status != last_status:
                    log.info("  [%s] %s", model, status)
                    last_status = status
    log.info("Ollama model '%s' ready.", model)


def ensure_open_webui_credentials(
    webui_url: str,
    admin_name: str,
    admin_email: str,
    admin_password: str,
    kb_name: str,
    kb_description: str,
    preset_api_key: str,
    preset_kb_id: str,
) -> tuple[str, str]:
    with httpx.Client(base_url=webui_url, timeout=30.0) as client:
        if preset_api_key and preset_kb_id:
            resp = client.get(
                f"/api/v1/knowledge/{preset_kb_id}",
                headers={"Authorization": f"Bearer {preset_api_key}"},
            )
            resp.raise_for_status()
            log.info("Verified preconfigured Open WebUI API key and KB %s", preset_kb_id)
            return preset_api_key, preset_kb_id

        # 1. Sign in or sign up local admin user
        token: str | None = None
        signin_resp = client.post(
            "/api/v1/auths/signin",
            json={"email": admin_email, "password": admin_password},
        )
        if signin_resp.status_code == 200:
            token = signin_resp.json()["token"]
            log.info("Signed in to Open WebUI as %s", admin_email)
        else:
            log.info("Creating initial Open WebUI admin user (%s)...", admin_email)
            signup_resp = client.post(
                "/api/v1/auths/signup",
                json={
                    "name": admin_name,
                    "email": admin_email,
                    "password": admin_password,
                },
            )
            signup_resp.raise_for_status()
            token = signup_resp.json()["token"]
            log.info("Created Open WebUI admin user %s", admin_email)

        headers = {"Authorization": f"Bearer {token}"}

        # 2. Obtain or generate API key
        api_key = preset_api_key
        if not api_key:
            key_resp = client.get("/api/v1/auths/api_key", headers=headers)
            if key_resp.status_code == 200 and key_resp.json().get("api_key"):
                api_key = key_resp.json()["api_key"]
                log.info("Retrieved existing Open WebUI API key.")
            else:
                create_key_resp = client.post("/api/v1/auths/api_key", headers=headers)
                create_key_resp.raise_for_status()
                api_key = create_key_resp.json()["api_key"]
                log.info("Generated new Open WebUI API key.")

        # 3. Find or create Knowledge Base
        kb_id = preset_kb_id
        if not kb_id:
            kb_list_resp = client.get("/api/v1/knowledge/", headers=headers)
            kb_list_resp.raise_for_status()
            payload = kb_list_resp.json()
            items = payload.get("items", payload) if isinstance(payload, dict) else payload
            for item in items:
                if item.get("name") == kb_name:
                    kb_id = item["id"]
                    log.info("Found existing Knowledge Base '%s' (id=%s)", kb_name, kb_id)
                    break

        if not kb_id:
            create_kb_resp = client.post(
                "/api/v1/knowledge/create",
                headers=headers,
                json={"name": kb_name, "description": kb_description},
            )
            create_kb_resp.raise_for_status()
            kb_id = create_kb_resp.json()["id"]
            log.info("Created Knowledge Base '%s' (id=%s)", kb_name, kb_id)

        return api_key, kb_id


def main() -> int:
    ollama_url = os.getenv("OLLAMA_URL", "http://ollama:11434").rstrip("/")
    webui_url = os.getenv("OPEN_WEBUI_URL", "http://open-webui:8080").rstrip("/")
    embed_model = os.getenv("OLLAMA_EMBED_MODEL", "nomic-embed-text")
    chat_model = os.getenv("OLLAMA_CHAT_MODEL", "qwen2.5:3b")

    admin_name = os.getenv("ADMIN_NAME", "Admin")
    admin_email = os.getenv("ADMIN_EMAIL", "").strip()
    admin_password = os.getenv("ADMIN_PASSWORD", "").strip()
    kb_name = os.getenv("KB_NAME", "Tech Articles")
    kb_description = os.getenv(
        "KB_DESCRIPTION",
        "Automatically ingested software engineering & AI articles from RSS feeds.",
    )
    preset_api_key = os.getenv("OPEN_WEBUI_API_KEY", "").strip()
    preset_kb_id = os.getenv("KB_ID", "").strip()

    if not (preset_api_key and preset_kb_id) and not (admin_email and admin_password):
        raise RuntimeError(
            "ADMIN_EMAIL and ADMIN_PASSWORD must be set when OPEN_WEBUI_API_KEY/KB_ID are not provided."
        )
    output_env_path = Path(os.getenv("SHARED_ENV_PATH", "/shared/oikb.env"))

    for d in (Path("/data/articles"), Path("/data/state"), Path("/oikb_state")):
        d.mkdir(parents=True, exist_ok=True)
        os.chown(d, 1000, 1000)

    with httpx.Client(timeout=10.0) as client:
        wait_for_http(client, f"{ollama_url}/api/tags", "Ollama")
        wait_for_http(client, f"{webui_url}/health", "Open WebUI")

    ensure_ollama_model(ollama_url, embed_model)
    if chat_model:
        ensure_ollama_model(ollama_url, chat_model)

    api_key, kb_id = ensure_open_webui_credentials(
        webui_url=webui_url,
        admin_name=admin_name,
        admin_email=admin_email,
        admin_password=admin_password,
        kb_name=kb_name,
        kb_description=kb_description,
        preset_api_key=preset_api_key,
        preset_kb_id=preset_kb_id,
    )

    output_env_path.parent.mkdir(parents=True, exist_ok=True)
    output_env_path.write_text(
        f"OPEN_WEBUI_API_KEY={api_key}\nKB_ID={kb_id}\n",
        encoding="utf-8",
    )
    os.chmod(output_env_path, 0o644)
    log.info("Wrote %s (KB_ID=%s)", output_env_path, kb_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
