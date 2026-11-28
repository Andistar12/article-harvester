# Article Harvester

A Docker Compose + Python system that continuously ingests software engineering & AI articles from RSS feeds, extracts clean Markdown with metadata, syncs them into an **Open WebUI Knowledge Base** via **`oikb`**, and indexes them in **pgvector** using **Ollama** embeddings for semantic search and RAG querying.

## Architecture

```
RSS Feeds (feeds.yaml)
   │
   ▼  (poll + trafilatura HTML→Markdown + SQLite dedup)
ingestor  ──writes──▶  ./data/articles/<feed>/*.md
   │                        │
   │ POST /sync/articles    │ read-only mount
   ▼                        ▼
oikb daemon  ──syncs──▶  Open WebUI  ◀──vectors──▶  pgvector (Postgres)
                             │
                             ▼ (embeddings + RAG chat)
                           Ollama (nomic-embed-text + qwen2.5:3b)
```

### Services (`compose.yaml`)
- **`pgvector`** (`pgvector/pgvector:pg16`): Vector storage for Open WebUI's chunked embeddings.
- **`ollama`** (`ollama/ollama:latest`): Local embedding (`nomic-embed-text`) and chat (`qwen2.5:3b`) models.
- **`open-webui`** (`ghcr.io/open-webui/open-webui:main-slim`): Knowledge Base + RAG chat UI on `http://localhost:3000`.
- **`bootstrap`** (one-shot init): Waits for Ollama & Open WebUI, pulls models, creates/verifies the local admin user + API key + Knowledge Base (`Tech Articles`), and writes `/shared/oikb.env`.
- **`oikb`** (`ghcr.io/open-webui/oikb:latest`): Runs `oikb daemon` on `http://localhost:8080`, syncing `./data/articles` into the Open WebUI Knowledge Base on schedule and on webhook trigger from `ingestor`.
- **`ingestor`** (`ghcr.io/andistar12/article-harvester:latest`, built from `./ingestor`): Configurable Python RSS poller (`feedparser` + `httpx` + `trafilatura`) with URL canonicalization, sponsor filtering, RSS-summary fallback for paywalled/JS-only pages, and SQLite deduplication (`./data/state/ingestor.db`).

## Quick Start

1. **Create your local config files** (both `.env` and `feeds.yaml` are gitignored):

   ```bash
   cp .env.example .env
   cp feeds.example.yaml feeds.yaml
   ```

2. **Edit `.env`** and set non-placeholder values for:
   - `PGVECTOR_PASSWORD`
   - `WEBUI_SECRET_KEY`
   - `ADMIN_EMAIL` and `ADMIN_PASSWORD`

3. **Start the stack** (builds `./ingestor` locally or pulls `ghcr.io/andistar12/article-harvester` if available):

   ```bash
   docker compose up -d --build
   ```

   On first boot, `bootstrap` pulls the Ollama models, creates your Open WebUI user + Knowledge Base, `ingestor` fetches articles from `feeds.yaml` into `./data/articles/`, and `oikb` syncs them into Open WebUI + `pgvector`.

4. **Query your Knowledge Base**:
   - Open **http://localhost:3000** and sign in with `ADMIN_EMAIL` / `ADMIN_PASSWORD` from `.env`.
   - Select `qwen2.5:3b`, type `#` in the chat input to attach **`Tech Articles`**, and ask research questions (e.g., *"What do the ingested articles say about multiagent coding?"*).
   - Check `oikb` sync history at **http://localhost:8080/history** or inspect extracted Markdown files under `./data/articles/`.

## Configuration

### RSS Feeds (`feeds.yaml`)

Start from `feeds.example.yaml`:

```yaml
settings:
  poll_interval_seconds: 900
  max_items_per_feed_per_run: 15
  skip_sponsors: true
  retention_days: 180

feeds:
  - name: tldr-newsletter
    url: https://bullrich.dev/tldr-rss/feed.rss
    category: tech-digest
    enabled: true
```

Articles whose publication date is older than `retention_days` (default `180`, set `0` to disable) are skipped during polling and removed from `./data/articles/` so `oikb` prunes them from Open WebUI and `pgvector`.

Add more entries under `feeds:` and restart `ingestor`:

```bash
docker compose restart ingestor
```

## Local Development

### Run Unit Tests

Using Python 3.12 locally (with a virtualenv):

```bash
cd ingestor
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -v
```

Or inside Docker with zero host Python dependencies:

```bash
docker run --rm -v "$PWD/ingestor":/app -w /app python:3.12-slim sh -c "pip install -q .[dev] && pytest -v"
```

### Run One-Off Ingestor Poll / Manual Sync

```bash
# Run a single poll pass and exit
docker compose run --rm ingestor --config /app/feeds.yaml --once

# Rebuild after editing ingestor/src/*
docker compose up -d --build ingestor

# Trigger oikb sync manually
curl -X POST http://localhost:8080/sync/articles
```

### Container Image Publishing (GitHub Actions / GHCR)

`.github/workflows/docker-publish.yml` runs `pytest` and publishes multi-arch images (`linux/amd64`, `linux/arm64`) to **`ghcr.io/andistar12/article-harvester`** on pushes to `main` and `v*` tags using `GITHUB_TOKEN`.

> **Note:** On the first push, verify package visibility under GitHub → **Packages** → `article-harvester` → **Package settings** if you want `docker pull ghcr.io/andistar12/article-harvester:latest` to work unauthenticated.
