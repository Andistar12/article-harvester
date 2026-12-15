# Article Harvester

A Docker Compose + Python system that continuously ingests software engineering & AI articles from RSS feeds, extracts clean Markdown with metadata, syncs them into an **Open WebUI Knowledge Base** via **`oikb`**, and indexes them in **pgvector** using **`llama.cpp`** embeddings for semantic search and RAG querying.

## Architecture

```
RSS Feeds (feeds.yaml)
   │
   ▼  (poll + trafilatura HTML→Markdown + SQLite dedup)
article-harvester  ──writes──▶  ./data/articles/<feed>/*.md
   │                                 │
   │ POST /sync/articles             │ read-only mount
   ▼                                 ▼
oikb daemon  ────syncs────▶  Open WebUI  ◀──vectors──▶  pgvector (Postgres)
                                 │
                                 ├──▶ llama.cpp embeddings (nomic-embed-text-v1.5)
                                 └──▶ llama.cpp chat (Qwen2.5-3B-Instruct)
```

### Services (`compose.yaml`)
- **`pgvector`** (`pgvector/pgvector:pg16`, container `article-harvester-pgvector`): Vector storage for Open WebUI's chunked embeddings.
- **`llamacpp-embed`** (`ghcr.io/ggml-org/llama.cpp:server`, container `article-harvester-llamacpp-embed`): OpenAI-compatible embedding server (`nomic-ai/nomic-embed-text-v1.5-GGUF:Q8_0`, aliased as `nomic-embed-text`).
- **`llamacpp-chat`** (`ghcr.io/ggml-org/llama.cpp:server`, container `article-harvester-llamacpp-chat`): OpenAI-compatible chat server (`Qwen/Qwen2.5-3B-Instruct-GGUF:Q4_K_M`, aliased as `qwen2.5-3b`).
- **`open-webui`** (`ghcr.io/open-webui/open-webui:main-slim`, container `article-harvester-open-webui`): Knowledge Base + RAG chat UI on `http://localhost:3000`.
- **`bootstrap`** (`ghcr.io/andistar12/article-harvester:latest`, container `article-harvester-bootstrap`): One-shot init container that waits for `llamacpp-embed`, `llamacpp-chat`, and Open WebUI, verifies loaded models, creates/verifies the Open WebUI admin user + API key + Knowledge Base (`Tech Articles`) + a chat folder with that KB pre-attached, and writes `oikb` credentials/config into the shared volume.
- **`oikb`** (`ghcr.io/open-webui/oikb:latest`, container `article-harvester-oikb`): Runs `oikb daemon` on `http://localhost:8080`, syncing `./data/articles` into the Open WebUI Knowledge Base on schedule and on webhook trigger from `article-harvester`.
- **`article-harvester`** (`ghcr.io/andistar12/article-harvester:latest`, container `article-harvester`): Configurable Python RSS poller (`feedparser` + `httpx` + `trafilatura`) with URL canonicalization, per-feed keyword filtering, RSS-summary fallback for paywalled/JS-only pages, publication-date retention pruning, and SQLite deduplication (`./data/state/ingestor.db`).

## Quick Start (No Repo Clone Required)

You only need **Docker** and **Docker Compose v2**—everything runs from prebuilt container images.

1. **Create a workspace directory and download the 3 runtime config files**:

   ```bash
   mkdir article-harvester && cd article-harvester
   curl -fsSLO https://raw.githubusercontent.com/Andistar12/article-harvester/main/compose.yaml
   curl -fsSL https://raw.githubusercontent.com/Andistar12/article-harvester/main/.env.example -o .env
   curl -fsSL https://raw.githubusercontent.com/Andistar12/article-harvester/main/feeds.example.yaml -o feeds.yaml
   ```

2. **Edit `.env`** and replace all `change-me-*` placeholders:
   - `PGVECTOR_PASSWORD`: Postgres password for `pgvector`
   - `WEBUI_SECRET_KEY`: Random secret string for Open WebUI sessions
   - `ADMIN_EMAIL` and `ADMIN_PASSWORD`: Initial Open WebUI admin credentials (created automatically on first boot)

   Optional settings in `.env` include `LLAMACPP_EMBED_MODEL`, `LLAMACPP_CHAT_MODEL`, `LLAMACPP_EMBED_HF_REPO`, `LLAMACPP_CHAT_HF_REPO`, `LLAMACPP_EMBED_CTX`, `LLAMACPP_CHAT_CTX`, `LLAMACPP_EMBED_PORT`, `LLAMACPP_CHAT_PORT`, `KB_NAME`, `FOLDER_NAME`, `OPEN_WEBUI_PORT`, `OIKB_PORT`, `OIKB_SYNC_INTERVAL`, and `ERROR_WEBHOOK_URL`.

> **Upgrading from an Ollama deploy?** See [MIGRATION.md](MIGRATION.md) for the step-by-step migration and rollback guide.

3. **Review `feeds.yaml`** and add or customize the RSS feeds you want to harvest (see [Configuration](#configuration) below).

4. **Start the stack**:

   ```bash
   docker compose up -d
   ```

   Watch first-boot initialization (downloading GGUF models in `llamacpp-embed` / `llamacpp-chat` and provisioning Open WebUI):

   ```bash
   docker compose logs -f llamacpp-embed llamacpp-chat bootstrap
   ```

   Once `bootstrap` exits with status `0`, `oikb` and `article-harvester` start automatically.

5. **Query your Knowledge Base**:
   - Open **http://localhost:3000** and sign in with `ADMIN_EMAIL` / `ADMIN_PASSWORD` from `.env`.
   - Start a chat inside the **`Tech Articles`** folder in the sidebar (pre-configured with the Knowledge Base attached), or select a model and type `#` to attach **`Tech Articles`** in any chat (e.g., *"What do the articles say about multiagent coding?"*).
   - Check `oikb` sync history at **http://localhost:8080/history** or inspect extracted Markdown files under `./data/articles/`.

## Configuration

### RSS Feeds (`feeds.yaml`)

```yaml
settings:
  poll_interval_seconds: 900       # Poll feeds every 15 minutes
  request_timeout_seconds: 20      # HTTP timeout for feeds and article HTML
  concurrency: 4                   # Concurrent article downloads
  max_items_per_feed_per_run: 15   # Cap per poll (0 = unlimited)
  fetch_full_html: true            # Fetch article URL and extract Markdown via trafilatura
  fallback_to_rss_summary: true    # Keep RSS summary if target HTML blocks scraping/paywalls
  output_dir: /data/articles
  state_db: /data/state/ingestor.db
  retention_days: 180              # Expire articles older than N days by publication date (0 = keep forever)

feeds:
  - name: tldr-newsletter
    url: https://bullrich.dev/tldr-rss/feed.rss
    category: tech-digest
    enabled: true
    # Case-insensitive substrings matched against entry title and URL
    exclude_keywords:
      - "(sponsor)"
      - "[sponsor]"
      - "utm_medium=paid-newsletter"
    # Optional per-feed overrides:
    # max_items_per_run: 15
```

- **Per-feed keyword filtering (`exclude_keywords`)**: Each feed can define a list of keywords. Any RSS item whose **title** or **URL** contains one of those substrings (case-insensitive) is skipped before downloading or saving.
- **Retention (`retention_days`)**: Articles whose publication date is older than `retention_days` (default `180`, set `0` to disable) are skipped during polling and removed from `./data/articles/` so `oikb` prunes them from Open WebUI and `pgvector`.
- **Error Alerting (`ERROR_WEBHOOK_URL`)**: Set `ERROR_WEBHOOK_URL` in `.env` (or `settings.error_webhook_url` in `feeds.yaml`) to a Slack-compatible incoming webhook URL to receive a summary alert whenever an ingest job run encounters errors (feed polling failures, `oikb` sync trigger failures, configuration errors, or fatal run errors).

### Common Operations

```bash
# Reload feeds.yaml after adding/editing feeds
docker compose restart article-harvester

# Run a single poll pass and exit
docker compose run --rm article-harvester --config /app/feeds.yaml --once

# Trigger an immediate oikb sync
curl -X POST http://localhost:8080/sync/articles

# Update container images
docker compose pull && docker compose up -d
```

## Local Development (From Source)

If you cloned the repository to modify `article-harvester`:

### Run Unit Tests

Using [uv](https://docs.astral.sh/uv/) (automatically provisions Python 3.12 and `.venv` with no Docker container required):

```bash
cd ingestor
uv run pytest -v
```

Or from the repository root:

```bash
uv run --directory ingestor pytest -v
```

Or inside Docker with zero host Python dependencies:

```bash
docker run --rm -v "$PWD/ingestor":/app -w /app python:3.12-slim sh -c "pip install -q .[dev] && pytest -v"
```

### Build and Run Local Changes

Use `compose.build.yaml` alongside `compose.yaml` to build `bootstrap` and `article-harvester` from `./ingestor`:

```bash
docker compose -f compose.yaml -f compose.build.yaml up -d --build
```

### Container Image Publishing (GitHub Actions / GHCR)

`.github/workflows/docker-publish.yml` runs `pytest` and publishes multi-arch images (`linux/amd64`, `linux/arm64`) to **`ghcr.io/andistar12/article-harvester`** on pushes to `main` and `v*` tags using `GITHUB_TOKEN`.

> **Note:** On the first push, verify package visibility under GitHub → **Packages** → `article-harvester` → **Package settings** if you want `docker pull ghcr.io/andistar12/article-harvester:latest` to work unauthenticated.
