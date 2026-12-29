# DeepVerify

[![CI](https://github.com/roshan-pandit1/DeepVerify/actions/workflows/ci.yml/badge.svg)](https://github.com/roshan-pandit1/DeepVerify/actions/workflows/ci.yml)

A local-first, keyless, CPU-only multimodal claim investigation and media forensics platform:
**claim / article / video / image → editable assertions & local forensics → durable keyless retrieval worker → relevance-gated ONNX NLI triage → human-reviewed feedback & exportable reports**.

DeepVerify breaks complex claims, public news articles, spoken video/audio clips, and standalone images into auditable assertions and forensic indicators—running **100% locally on CPU** with **zero paid API keys required** and strictly free of heavyweight training runtimes (`torch`, `transformers`, `sentence-transformers`, `datasets`, `optimum`, and `opencv-python`).

---

## Core Capabilities

### 1. Four Input Modalities
- **Claim / Text:** Paste a factual claim, quote, or paragraph (5–12,000 characters) to extract up to 20 editable assertions (5–1,500 characters each) with stopword-cleaned entity, date, and location metadata.
- **Public Article URL:** DNS-pinned HTTP/HTTPS article ingestion (`article-dom-v1`) blocking private, loopback, link-local, multicast, and metadata IP ranges, revalidating redirects (up to 4 hops), and stripping scripts/navigation before assertion extraction.
- **Local Video & Audio File (`.mp4`, `.mov`, `.webm`, `.mkv`, `.mp3`, `.wav`, `.m4a`):**
  - Streaming 64 KiB upload chunks capped at `50 MiB` (`INVESTIGATION_MAX_VIDEO_MB`) with guaranteed temporary-directory cleanup.
  - Local `ffmpeg` 16 kHz mono WAV extraction + `faster-whisper` (`int8` CPU) multilingual transcription (`WHISPER_MODEL=small` recommended; `base` default) with optional **`task="translate"`** (Translate non-English speech to English), tuned VAD (`min_silence_duration_ms=500`), repetition suppression (`condition_on_previous_text=False`), and Devanagari/multilingual sentence & segment splitting.
  - Deterministic transcript-quality heuristics flagging low acoustic confidence, corrupted Unicode/Devanagari combining marks, mid-clip script switching, and early speech dropouts.
  - **7-Signal Video/Audio Media Forensics:** Container & encoder provenance (`ffprobe`), frame-rate/VFR consistency, audio-visual duration drift (with social/messaging-app transcoding context), digital zero-floor audio splice continuity, JPEG Q90 Error Level Analysis (ELA), 2D Laplacian frame sharpness consistency, and high-frequency noise-floor dispersion (gracefully adapting for audio-only uploads).
- **Standalone Image File (`.jpg`, `.jpeg`, `.png`, `.webp`, `.bmp`, `.tiff`):**
  - Streaming `20 MiB` upload cap (`INVESTIGATION_MAX_IMAGE_MB`) and `50 MP` (`MAX_IMAGE_PIXELS`) decompression-bomb protection using pure `Pillow` + `numpy`.
  - EXIF, PNG text-chunk (`parameters`, `prompt`, `workflow`), XMP, and C2PA/IPTC inspection detecting explicit AI synthesis signatures (Stable Diffusion, ComfyUI, Midjourney, DALL-E, Adobe Firefly, Flux, Google Imagen, C2PA `trainedAlgorithmicMedia`), editing tools (Photoshop, Lightroom, GIMP, Affinity Photo), and stripped EXIF metadata.
  - Pure-Pillow JPEG DCT luminance quantization inspection, 12×12 JPEG Q90 ELA, 8×8 spatial 2D Laplacian focus consistency, high-frequency noise-floor dispersion, and optional accompanying caption/claim fact-checking.

### 2. Keyless `$0.00` Live Web Retrieval
- **DuckDuckGo Primary Search (`ddgs`):** Works out of the box at `$0.00` unit cost without API keys, filtering casual gaming/app-storefront portals and ranking substantive reference/news articles ahead of generic section landing hubs.
- **Automatic Wikipedia & Keyword Failover:** Automatically falls back to the public Wikipedia MediaWiki Search API (full sentence, then deterministic stopword-stripped keyword query) on rate-limits, HTTP 202 challenges, or zero-match conversational queries.
- **Optional SerpAPI Integration:** Supported behind explicit `SERPAPI_API_KEY` and `INVESTIGATION_SEARCH_UNIT_COST_USD > 0` budget ledger controls, with one-click `/run` provider override to migrate legacy `serpapi` drafts to `duckduckgo`.

### 3. Local CPU-Only ONNX AI & Epistemic Safety
- **Semantic Embeddings (`local-onnx-v1`):** INT8-quantized `BAAI/bge-small-en-v1.5` running on `onnxruntime` (`CPUExecutionProvider`) + `tokenizers`, powering SQLite `BLOB` retrieval memory (Migration 6) and `lexical-entities-temporal-semantic-v2` reranker features (alongside deterministic `lexical-jaccard-v1` fallback).
- **Relevance-Gated NLI Stance Triage (`local-nli-v1`):** INT8-quantized `cross-encoder/nli-deberta-v3-small` 3-class sequence classifier (`supporting`, `contradicting`, `unrelated`) with configurable abstention threshold (`STANCE_NLI_CONFIDENCE_THRESHOLD=0.65` → `needing review`) and topical relevance gating that clamps off-topic sources to `unrelated` to prevent false contradictions (alongside `guarded-rules` default fallback).
- **Human-in-the-Loop Sufficiency:** Automated classifier predictions are triage indicators only and **never auto-approve assertion sufficiency**. Supported or contradicted assertion assessments require administrator-approved human stance review in `/review`.

### 4. Exportable Reports & Evaluation Desk
- **One-Click Exports (`GET /api/investigations/{claim_id}/export`):** Download complete investigation reports—including claim metadata, active models, Media Forensics signals, timestamped transcripts, assertion stance breakdowns, and traceable evidence passages—as **Markdown (`.md`)**, **JSON (`deepverify-report-v1`)**, or **PDF (`fpdf2`)**.
- **Workspace Views:** `/history` (prior investigations), `/review` (administrator feedback approval desk), and `/evaluation` (frozen 60/20/20 grouped benchmark evaluation, paired component-bootstrap promotion gates, and holdout audit locks).

---

## Quick Start

### Prerequisites
- **Python:** `3.11` recommended (compatible with `3.9+`)
- **Node.js:** `22.22.2+` (Node 22 LTS; see [`frontend/package.json`](frontend/package.json))
- **System Media Tools:** `ffmpeg` and `ffprobe` on `PATH`
  - macOS: `brew install ffmpeg`
  - Ubuntu / Debian: `sudo apt-get update && sudo apt-get install -y ffmpeg`

### 1. Install Dependencies & Configure Environment
From the repository root:

```sh
python3 -m venv .venv
.venv/bin/pip install -r backend/requirements-investigation.txt

cd frontend
npm ci
cp -n .env.example .env.local
cd ..

cp -n backend/.env.investigation.example backend/.env
```

 Ensure `frontend/.env.local` points to the local API:
```ini
NEXT_PUBLIC_API_BASE_URL=http://127.0.0.1:8000
```

Generate a local administrator token (24+ characters) for `/review` and `/evaluation` and set `INVESTIGATION_ADMIN_TOKEN` in `backend/.env` (never in `frontend/.env.local`):
```sh
.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))'
```

### 2. Launch with One Command (Recommended)
Start the FastAPI Investigation API (`127.0.0.1:8000`), background retrieval worker, and Next.js frontend (`localhost:3000`) together with coordinated `Ctrl+C` shutdown:

```sh
./scripts/start-local.sh           # Production mode (auto-builds frontend if needed)
./scripts/start-local.sh --build   # Force a fresh Next.js build before starting
./scripts/start-local.sh --dev     # Run Next.js in hot-reload development mode
./scripts/start-local.sh --help    # View launcher options
```

Open **`http://localhost:3000`** (`API docs`: `http://127.0.0.1:8000/docs`).

### 3. Manual 3-Terminal Startup (Alternative)
Apply idempotent SQLite migrations (Migrations 1–7) and run each process separately:

```sh
# Terminal 1 — Investigation API (entry point is investigation.api:app, never legacy main:app)
cd backend
../.venv/bin/python -m investigation.store
../.venv/bin/python -m uvicorn investigation.api:app --host 127.0.0.1 --port 8000 --no-access-log --no-proxy-headers

# Terminal 2 — Durable Leased Retrieval Worker
cd backend
../.venv/bin/python -m investigation.worker

# Terminal 3 — Next.js Frontend
cd frontend
npm run build && npm run start   # or: npm run dev
```

---

## Optional: Train & Quantize Local INT8 ONNX Models

The production `.venv` stays lean (`onnxruntime`, `tokenizers`, `numpy` only). Offline fine-tuning and INT8 quantization run in a separate gitignored `.venv-train` environment:

```sh
python3 -m venv .venv-train
.venv-train/bin/pip install -r scripts/requirements-embedder-train.txt

# 1. Fine-tune & export BGE semantic embedder (local-onnx-v1)
.venv-train/bin/python scripts/prepare_scifact_pairs.py
.venv-train/bin/python scripts/train_embedder.py

# 2. Fine-tune & export DeBERTa-v3 NLI stance classifier (local-nli-v1)
.venv-train/bin/python scripts/prepare_scifact_stance.py
.venv-train/bin/python scripts/train_stance.py

# 3. Dynamically quantize both ONNX models to INT8
.venv-train/bin/python scripts/quantize_onnx_models.py
```

Then enable the INT8 models in `backend/.env`:
```ini
EMBEDDING_PROVIDER=local-onnx-v1
EMBEDDING_MODEL_DIR=investigation-data/models/embedder-v1/onnx-int8
STANCE_CLASSIFIER=local-nli-v1
STANCE_MODEL_DIR=investigation-data/models/stance-nli-v1/onnx-int8
```

---

## Continuous Integration & Verification

Every push and pull request runs [`.github/workflows/ci.yml`](.github/workflows/ci.yml) across three keyless `$0.00` jobs:
1. **`backend`:** Installs `ffmpeg`, sets up Python 3.11, enforces the CPU-only dependency guardrail (asserting `torch`, `transformers`, `sentence_transformers`, `datasets`, `optimum`, and `cv2` are absent), and runs `pytest`.
2. **`frontend`:** Sets up Node 22 LTS and runs Vitest, `tsc --noEmit`, ESLint, and `next build`.
3. **`smoke`:** Builds the production Next.js app and executes `python -m investigation.smoke --with-frontend` against an isolated temporary SQLite database, verifying multi-process API restart recovery, worker execution, source traceability, authorization boundaries, and secret-free logs.

Run the full CI verification suite locally:

```sh
# Backend tests & dependency guardrail
.venv/bin/python -c "import importlib.util; forbidden = ['torch', 'transformers', 'sentence_transformers', 'datasets', 'optimum', 'cv2']; assert not [m for m in forbidden if importlib.util.find_spec(m)]"
cd backend
../.venv/bin/python -m pytest investigation_tests -q

# Frontend tests, typecheck, lint & production build
cd ../frontend
npm test
npx tsc --noEmit
npx eslint src/components/InvestigationWorkspace.tsx src/app/review/page.tsx src/app/evaluation/page.tsx src/lib/investigation-api.ts src/app/page.tsx src/app/history/page.tsx tests vitest.config.mts next.config.ts
npm run build

# Full-stack multi-process production smoke check
cd ../backend
../.venv/bin/python -m investigation.smoke --with-frontend
```

---

## API Overview

| Method & Path | Purpose |
| --- | --- |
| `POST /api/investigations` | Create an investigation from `text` or public article `url` |
| `POST /api/investigations/video` | Upload local video/audio (`<= 50 MiB`) for `faster-whisper` transcription + Media Forensics |
| `POST /api/investigations/image` | Upload local image (`<= 20 MiB`) for EXIF/AI-provenance + ELA/sharpness/noise forensics (with optional `claim_text`) |
| `PUT /api/investigations/{claim_id}/assertions` | Edit, split, or attach assertions prior to retrieval |
| `POST /api/investigations/{claim_id}/run` | Queue background retrieval (supports optional `{"provider": "duckduckgo" \| "serpapi"}` override) |
| `GET /api/investigations/{claim_id}` | Hydrated investigation report, evidence passages, transcript metadata, and forensics |
| `GET /api/investigations/{claim_id}/export` | Download report in `format=markdown`, `json`, or `pdf` |
| `GET /api/investigations` | Recent investigation history |
| `GET /api/learning` | Active ranker, embedding/stance model versions, and default search provider |
| `GET /api/sources/{source_id}` | Stored extracted article text, SHA-256 hashes, and passage offsets |
| `POST /api/evidence/{evidence_id}/feedback` | Submit human `relevance` or `stance` feedback |
| `GET /api/admin/feedback` | List pending feedback and review history (Bearer `INVESTIGATION_ADMIN_TOKEN`) |
| `POST /api/admin/feedback/{id}/review` | Approve or reject feedback with audit reason |
| `GET /api/admin/evaluations` | List frozen evaluation datasets, validation/holdout reports, and model decisions |

---

## Workspace Controls, Security Boundaries & Governance

- **Loopback & Private Gateway Boundary (`WorkspaceBoundary`):** In default `INVESTIGATION_DEPLOYMENT=local` mode, all routes (including reads and `/docs`) enforce loopback client addresses, exact `INVESTIGATION_ALLOWED_HOSTS`, single-origin CORS (`FRONTEND_URL`), and streaming body caps (`65,536` bytes for JSON routes; `50 MiB` for `/api/investigations/video`; `20 MiB` for `/api/investigations/image`). Remote private hosting (`INVESTIGATION_DEPLOYMENT=private`) requires an external authenticated proxy, explicit private `INVESTIGATION_TRUSTED_PROXY_CIDRS`, a separate 32+ char `INVESTIGATION_WORKSPACE_TOKEN`, and a distinct 24+ char `INVESTIGATION_ADMIN_TOKEN`.
- **Shared SQLite Policy & Rate Limits:** Durable `BEGIN IMMEDIATE` SQLite leases enforce request rate (`300/min`), concurrent requests (`8`), hourly submissions (`60/hr`), job queue depth (`100`), worker concurrency (`2`), daily searches (`100/day`), and daily source fetches (`1,000/day`). Update stored limits without resetting usage counters via `python -m investigation.controls configure`.
- **Reviewed Ranking & Frozen Evaluation Datasets:** Only administrator-approved **live relevance** labels enter training exports; synthetic `offline` fixtures and unapproved predictions are strictly excluded. Promotion requires validation `NDCG@5` gain `>= 0.01`, no `Precision@5` regression, and paired component-bootstrap 95% lower bounds (`> 0` for `NDCG@5`, `>= 0` for `Precision@5`), with atomic single-use holdout locks.
- **Additional Documentation:**
  - [Current verification status & limitations](docs/rebuild-status.md)
  - [Evaluation dataset format & review protocol](docs/evaluation-dataset.md)
  - [Pilot collection & blind review guide](docs/pilot-review-guide.md)
  - [Benchmark specification template](docs/pilot-benchmark-spec.json)
  - [Single-host Docker Compose deployment](compose.yaml) (`docker compose up -d --build api worker`)
