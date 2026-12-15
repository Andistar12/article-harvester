"""Bootstrap llama.cpp readiness, Open WebUI user / API key / Knowledge Base, and oikb config."""

from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path

import httpx
import yaml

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


def verify_llamacpp_model(
    base_url: str,
    service_name: str,
    expected_model: str | None = None,
) -> list[str]:
    with httpx.Client(base_url=base_url, timeout=30.0) as client:
        resp = client.get("/v1/models")
        resp.raise_for_status()
        payload = resp.json()

    model_ids = [
        item.get("id", "")
        for item in payload.get("data", [])
        if isinstance(item, dict) and item.get("id")
    ]
    if not model_ids:
        raise RuntimeError(f"{service_name} at {base_url} reported no loaded models on /v1/models")

    log.info("%s ready (models: %s)", service_name, ", ".join(model_ids))
    if expected_model and expected_model not in model_ids:
        log.warning(
            "%s expected model '%s' not found in /v1/models (%s); continuing anyway.",
            service_name,
            expected_model,
            ", ".join(model_ids),
        )
    return model_ids


def ensure_open_webui_folder(
    client: httpx.Client,
    headers: dict[str, str],
    folder_name: str,
    kb_id: str,
    kb_name: str,
) -> str:
    """Ensure a top-level Open WebUI folder exists with the Knowledge Base attached."""
    kb_entry = {"type": "collection", "id": kb_id, "name": kb_name}

    list_resp = client.get("/api/v1/folders/", headers=headers)
    list_resp.raise_for_status()
    existing_folder = next(
        (
            item
            for item in list_resp.json()
            if item.get("name") == folder_name and not item.get("parent_id")
        ),
        None,
    )

    if not existing_folder:
        create_resp = client.post(
            "/api/v1/folders/",
            headers=headers,
            json={"name": folder_name, "data": {"files": [kb_entry]}},
        )
        create_resp.raise_for_status()
        folder_id = create_resp.json()["id"]
        log.info("Created Open WebUI folder '%s' (id=%s) with KB '%s'", folder_name, folder_id, kb_name)
        return folder_id

    folder_id = existing_folder["id"]
    detail_resp = client.get(f"/api/v1/folders/{folder_id}", headers=headers)
    detail_resp.raise_for_status()
    existing_files = list(((detail_resp.json().get("data") or {}).get("files")) or [])

    if any(
        isinstance(entry, dict) and entry.get("type") == "collection" and entry.get("id") == kb_id
        for entry in existing_files
    ):
        log.info("Open WebUI folder '%s' (id=%s) already has KB %s attached.", folder_name, folder_id, kb_id)
        return folder_id

    update_resp = client.post(
        f"/api/v1/folders/{folder_id}/update",
        headers=headers,
        json={"data": {"files": [*existing_files, kb_entry]}},
    )
    update_resp.raise_for_status()
    log.info("Attached KB '%s' (id=%s) to existing Open WebUI folder '%s' (id=%s)", kb_name, kb_id, folder_name, folder_id)
    return folder_id


def ensure_open_webui_credentials(
    webui_url: str,
    admin_name: str,
    admin_email: str,
    admin_password: str,
    kb_name: str,
    kb_description: str,
    preset_api_key: str,
    preset_kb_id: str,
    folder_name: str | None = None,
) -> tuple[str, str]:
    with httpx.Client(base_url=webui_url, timeout=30.0) as client:
        if preset_api_key and preset_kb_id:
            headers = {"Authorization": f"Bearer {preset_api_key}"}
            resp = client.get(f"/api/v1/knowledge/{preset_kb_id}", headers=headers)
            resp.raise_for_status()
            resolved_kb_name = resp.json().get("name") or kb_name
            log.info("Verified preconfigured Open WebUI API key and KB %s", preset_kb_id)
            if folder_name:
                ensure_open_webui_folder(client, headers, folder_name, preset_kb_id, resolved_kb_name)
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
        resolved_kb_name = kb_name
        if not kb_id:
            kb_list_resp = client.get("/api/v1/knowledge/", headers=headers)
            kb_list_resp.raise_for_status()
            payload = kb_list_resp.json()
            items = payload.get("items", payload) if isinstance(payload, dict) else payload
            for item in items:
                if item.get("name") == kb_name:
                    kb_id = item["id"]
                    resolved_kb_name = item.get("name") or kb_name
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
        elif preset_kb_id:
            kb_resp = client.get(f"/api/v1/knowledge/{kb_id}", headers=headers)
            if kb_resp.status_code == 200:
                resolved_kb_name = kb_resp.json().get("name") or kb_name

        if folder_name:
            ensure_open_webui_folder(client, headers, folder_name, kb_id, resolved_kb_name)

        return api_key, kb_id


def render_oikb_config(
    kb_id: str,
    interval: str = "15m",
    concurrency: int = 2,
    max_size: str = "10mb",
) -> str:
    payload = {
        "defaults": {
            "interval": interval,
            "concurrency": concurrency,
            "filter": {
                "include": ["**/*.md", "**/*.txt"],
                "max-size": max_size,
            },
        },
        "sources": [
            {
                "name": "articles",
                "source": "/data/articles",
                "kb-id": kb_id,
            }
        ],
    }
    return yaml.safe_dump(payload, sort_keys=False)


def main() -> int:
    llamacpp_embed_url = os.getenv("LLAMACPP_EMBED_URL", "http://llamacpp-embed:8080").rstrip("/")
    llamacpp_chat_url = os.getenv("LLAMACPP_CHAT_URL", "http://llamacpp-chat:8080").rstrip("/")
    webui_url = os.getenv("OPEN_WEBUI_URL", "http://open-webui:8080").rstrip("/")
    embed_model = os.getenv("LLAMACPP_EMBED_MODEL", "nomic-embed-text")
    chat_model = os.getenv("LLAMACPP_CHAT_MODEL", "qwen2.5-3b")

    admin_name = os.getenv("ADMIN_NAME", "Admin")
    admin_email = os.getenv("ADMIN_EMAIL", "").strip()
    admin_password = os.getenv("ADMIN_PASSWORD", "").strip()
    kb_name = os.getenv("KB_NAME", "Tech Articles")
    kb_description = os.getenv(
        "KB_DESCRIPTION",
        "Automatically harvested software engineering & AI articles from RSS feeds.",
    )
    folder_name = os.getenv("FOLDER_NAME", "").strip() or kb_name
    preset_api_key = os.getenv("OPEN_WEBUI_API_KEY", "").strip()
    preset_kb_id = os.getenv("KB_ID", "").strip()

    if not (preset_api_key and preset_kb_id) and not (admin_email and admin_password):
        raise RuntimeError(
            "ADMIN_EMAIL and ADMIN_PASSWORD must be set when OPEN_WEBUI_API_KEY/KB_ID are not provided."
        )
    output_env_path = Path(os.getenv("SHARED_ENV_PATH", "/shared/oikb.env"))
    output_oikb_path = Path(os.getenv("SHARED_OIKB_CONFIG_PATH", "/shared/oikb.yaml"))
    oikb_interval = os.getenv("OIKB_SYNC_INTERVAL", "15m")
    oikb_concurrency = int(os.getenv("OIKB_CONCURRENCY", "2"))
    oikb_max_size = os.getenv("OIKB_MAX_FILE_SIZE", "10mb")

    for d in (Path("/data/articles"), Path("/data/state"), Path("/oikb_state")):
        d.mkdir(parents=True, exist_ok=True)
        os.chown(d, 1000, 1000)

    with httpx.Client(timeout=10.0) as client:
        wait_for_http(client, f"{llamacpp_embed_url}/health", "llama.cpp (embeddings)")
        if llamacpp_chat_url:
            wait_for_http(client, f"{llamacpp_chat_url}/health", "llama.cpp (chat)")
        wait_for_http(client, f"{webui_url}/health", "Open WebUI")

    verify_llamacpp_model(llamacpp_embed_url, "llama.cpp (embeddings)", embed_model)
    if llamacpp_chat_url:
        verify_llamacpp_model(llamacpp_chat_url, "llama.cpp (chat)", chat_model)

    api_key, kb_id = ensure_open_webui_credentials(
        webui_url=webui_url,
        admin_name=admin_name,
        admin_email=admin_email,
        admin_password=admin_password,
        kb_name=kb_name,
        kb_description=kb_description,
        preset_api_key=preset_api_key,
        preset_kb_id=preset_kb_id,
        folder_name=folder_name,
    )

    output_env_path.parent.mkdir(parents=True, exist_ok=True)
    output_env_path.write_text(
        f"OPEN_WEBUI_API_KEY={api_key}\nKB_ID={kb_id}\n",
        encoding="utf-8",
    )
    os.chmod(output_env_path, 0o644)
    log.info("Wrote %s (KB_ID=%s)", output_env_path, kb_id)

    output_oikb_path.parent.mkdir(parents=True, exist_ok=True)
    output_oikb_path.write_text(
        render_oikb_config(
            kb_id=kb_id,
            interval=oikb_interval,
            concurrency=oikb_concurrency,
            max_size=oikb_max_size,
        ),
        encoding="utf-8",
    )
    os.chmod(output_oikb_path, 0o644)
    log.info("Wrote %s", output_oikb_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
