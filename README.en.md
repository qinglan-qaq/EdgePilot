<div align="center">

# EdgePilot

**AI Agent orchestration and observability for industrial vision and edge computing**

[中文](./README.md) · [English](./README.en.md) · [GitHub About copy](.github/ABOUT.md)

</div>

---

## About

EdgePilot is an offline-deployable operations platform that turns the whole chain — edge device onboarding → vision inference → event generation → multi-agent triage → human approval → report delivery — into a loop you can actually run and audit end to end.

It is not another agent demo. The inference is **real**: upload a video and YOLO11n detects objects; bounding boxes and confidences come from the model. Every step emits a Trace/Span you can expand in the UI to inspect latency, tokens, tool calls and retrieval records. When the inference service is unreachable the API fails loudly — it **never falls back to mocked detections**.

In practice it answers three questions for an operations team from one console: are the devices still online, is this alert actually real, and did the agent do what we expected.

**Who it is for**: teams putting AI into industrial sites who need data to stay inside the network and every step to be auditable.

> Keywords: edge computing · industrial vision · AI agent orchestration · multi-agent · observability · trace and span · LLMOps · YOLO11n · offline deployment

## Highlights

- **Real vision inference** — pretrained YOLO11n, task progress, bounding boxes over the player, events generated automatically
- **Six agent roles** — supervisor, device, vision, diagnosis, operations, report; versioned and independently published
- **Workflow orchestration** — DSL validation, draft and immutable published versions, condition/approval/end nodes, approval resume
- **Full-chain observability** — trace/span trees, 10 inspector tabs, tokens, latency and cost for LLM, tools and RAG
- **Edge integration** — node heartbeat and offline scanning, MQTT downlink commands, SQLite outbox replay after network loss
- **Knowledge retrieval** — chunked document ingestion, hybrid lexical and vector retrieval (vector leg opt-in)
- **Multi-tenancy and audit** — admin/operator/viewer roles, JWT refresh, cross-tenant isolation, audit log
- **Offline first** — images, offline bundles and retention policies included; no external network required

## Screenshots

Captured from the local demo environment (demo data plus real inference) at 1440×900.

| Overview | Runs |
| :---: | :---: |
| ![Overview](docs/images/overview.png) | ![Runs](docs/images/runs.png) |
| Live totals for agents, workflows, runs, events, nodes and devices | Seven-node chain: vision → condition → approval → report, including the skipped branch |

| Trace detail | Vision |
| :---: | :---: |
| ![Trace detail](docs/images/trace.png) | ![Vision](docs/images/vision.png) |
| Span tree and timeline; the approval node holds 99% of the chain | Frames, target counts and confidences aggregated from backend artifacts |

| Events | Knowledge base |
| :---: | :---: |
| ![Events](docs/images/events.png) | ![Knowledge base](docs/images/knowledge.png) |
| Server-side filtering by severity, type and status, with dedup key and payload | Chunk-level retrieval; lexical only, and the UI says the vector leg is off |

## Quick start (5 minutes)

Prerequisites: Docker Desktop (Linux containers), Python 3.11, Node.js 22 + npm.

```bash
# 1) Start the base services and migrate
cp -n docker/compose/.env.example docker/compose/.env
docker compose -f docker/compose/docker-compose.yml --profile app up -d \
  postgres redis rabbitmq mosquitto
docker compose -f docker/compose/docker-compose.yml --profile app run --rm api \
  alembic upgrade head
docker compose -f docker/compose/docker-compose.yml --profile app up -d --build

# 2) Seed demo accounts and data (idempotent)
export SEED_PASSWORD='edgepilot-demo'
python backend/scripts/seed_users.py
python backend/scripts/seed_demo.py
python backend/scripts/seed_workflow_demo.py --run

# 3) Start the frontend
cd web && npm ci && npm run dev
```

Open <http://127.0.0.1:5173> and sign in with `admin@edgepilot.local` / `edgepilot-demo`.
API docs live at <http://127.0.0.1:8000/docs>.

The first `npm ci` and image build take longer than five minutes; with warm caches the steps above complete as written. On Windows Git Bash, if `make` is unavailable, use the compose commands above.

### Where to look first

| What you want to see | Where |
|---|---|
| Platform totals | **Overview** — live counts for agents, workflows, runs, events, nodes, devices |
| Agent collaboration | **Runs** — node timeline, approvals, report output |
| Single execution detail | **AI Observability → Trace query** — span tree and 10 inspector tabs |
| Real vision inference | **Vision** — upload a video and watch boxes and events appear |
| Events and retrieval | **Events** / **Knowledge base** — filtering and chunk-level search |

## Scope

| Area | Delivered |
|---|---|
| Platform core | FastAPI modular monolith, Celery worker/beat, Postgres+pgvector, Redis, RabbitMQ, Mosquitto |
| Tenancy and auth | admin/operator/viewer, JWT + refresh, tenant isolation (cross-tenant 404), audit log |
| Edge integration | node registration, 5s heartbeat, offline scan, devices, events, MQTT downlink, SQLite outbox replay |
| Agents | supervisor plus device/vision/diagnosis/operations/report, versioned publishing, dry runs |
| Workflows | DSL validation, draft vs immutable published versions, condition/approval/end nodes, Celery execution |
| Knowledge base | parsing and chunking, pgvector plus full-text and trigram hybrid retrieval, reranking |
| Observability | trace/span/event, SSE, 10 inspector tabs, 8 analytics pages, SQL aggregation |
| Vision | real pretrained YOLO11n inference, task progress, signed video playback with boxes, event emission, workflow/agent triage linkage, model licence registry |
| LLM / tool / RAG observability | tokens, latency, cost (unavailable when not reported), tool permissions, retries, errors, retrieval records, LangGraph callbacks |
| Prompts | templates, immutable versions, publish/rollback, playground, version diff, run history |
| Operations | Prometheus `/metrics`, Grafana dashboards (observability profile), retention cleanup, offline bundles |
| Security | Fernet-encrypted secrets, log redaction, capture modes OFF/METADATA/REDACTED/FULL, observability failure isolation |

## Vision Center

**What it is**: an end-to-end loop — upload a video, run real YOLO11n inference, overlay boxes in the player, query tasks and events, then hand off to a workflow or an agent for triage — runnable locally or on a single offline machine. The backend stores only task summaries, result pointers and events; per-frame results live in artifact JSON and videos in a shared volume, neither in the database. Frames that hit a person are also written as `evidence/frame-XXXXXXXX.jpg` for event snapshots (at most 200 per task); event rows store only the relative path.

**Inference boundaries**:

- Only Ultralytics pretrained `yolo11n` weights are used for detection; there is **no training, fine-tuning, optimisation or export**. CPU inference is the default; a GPU is not required.
- Boxes and confidences come from real inference. If the service is unreachable, weights are missing or artifacts are corrupted, requests fail explicitly (`vision_service_unavailable`, `artifact_corrupted`) or the model reports `degraded`/`model_unavailable`. **No mocked detections are used as a fallback.**
- Mock outputs (for example mock LLM triage text) do not count towards vision acceptance. Vision acceptance is based on real detections from real video.

**Local run (two processes)**:

```bash
# 1) Weights (first run only; not committed) and the demo video
cd vision-service && python scripts/fetch_model.py && cd ..
python backend/scripts/fetch_vision_sample.py

# 2) Inference service
cd vision-service
python -m uvicorn app.main:app --host 127.0.0.1 --port 8001   # /health should return ok
# In another shell, start backend with VISION_SERVICE_URL=http://127.0.0.1:8001

# 3) Register model metadata (idempotent)
cd backend && python scripts/seed_vision_demo.py
```

**Docker (`--profile vision`)**:

```bash
docker compose -f docker/compose/docker-compose.yml \
  --profile app --profile vision up -d --build

# Weights are not baked into the image: copy them in and reload, or /health stays degraded
docker compose -f docker/compose/docker-compose.yml cp \
  vision-service/weights/yolo11n.pt vision:/app/weights/yolo11n.pt
curl -X POST -H "X-Vision-Token: $VISION_SERVICE_TOKEN" \
  http://127.0.0.1:8001/v1/models/reload
```

The inference service listens on `127.0.0.1:8001` only. `api` does not depend on `vision`; when it is down, `/vision/*` returns explicit unavailable or degraded results and every other module keeps working.

**Licence**: the model is **AGPL-3.0**. Two compliant paths: (1) honour the AGPL-3.0 obligations, or (2) purchase an Ultralytics Enterprise License. **Commercial use is not granted by default** — evaluate and obtain a licence before closed-source commercial use, hosted services or redistribution. The model page `/vision/models` and the `vision_models.commercial_use_notice` field always show the same notice.

Spec and acceptance details: [Vision spec](./docs/specs/2026-11-26-edgepilot-vision-spec.md); delivery notes: [Vision delivery](./docs/specs/2026-11-26-edgepilot-vision-delivery.md).

## Architecture

```mermaid
flowchart LR
    Edge[edge-agent] --> MQTT[(Mosquitto)]
    MQTT --> API[FastAPI :8000]
    API --> PG[(Postgres :5433)]
    API --> Redis[(Redis)]
    API --> MQ[(RabbitMQ)]
    MQ --> Worker[Celery worker]
    Web[Vue 3] --> API
    Prom[Prometheus] --> API
    Grafana --> Prom
```

- Layers: `api → services → repositories → models`; routes never issue SQL directly.
- Observability path: `Tracer.emit → redaction → EventCollector batching → BatchWriter`. Write failures only raise alerts; business responses are unaffected.
- `trace_id` is a W3C 32-hex string, `span_id` is 16 hex. IDs are for correlation only — the UI shows real execution time and content.

See [architecture](./docs/architecture.md) and [data model](./docs/er.md).

## Tests

```bash
cd backend && REDIS_URL=redis://localhost:6379/0 python -m pytest -q   # 882 passed, 1 skipped
cd edge-agent && python -m pytest -q       # 8 passed
cd web && npm test                          # 200 passed (24 files)
cd web && npm run build                    # type check + build
```

> Backend tests need a reachable Redis and connect to 6379 by default when `REDIS_URL` is unset;
> if Redis is published on a different local port (for example after a port conflict), set
> `REDIS_URL` to the actual mapping.
> The frontend `npm test` run occasionally flakes on timer-dependent cases when files run in parallel; it passes reliably with `--no-file-parallelism`.

Measured delivery numbers (mocks and real LLM reported separately):

| Metric | Measured | Target |
|---|---|---|
| Event end-to-end p95 | 6.11ms | < 1.5s |
| Six-agent collaboration p95 (mock) | 154.43ms | < 3s |
| Six-agent collaboration p95 (real LLM) | not measured (no key) | < 25s |
| Event completeness after 5 min offline | 100%, zero duplicates | 100%, zero duplicates |

Reproduction commands and limits: [evaluation report](./docs/eval.md).

## Documentation

| Document | Contents |
|---|---|
| [architecture.md](./docs/architecture.md) | components, layering, data flow, cross-process tracing, deployment shapes |
| [er.md](./docs/er.md) | tables, constraints and indexes, migration chain, retention |
| [api.md](./docs/api.md) | all `/api/v1` routes, permissions, envelope, error codes |
| [runbook.md](./docs/runbook.md) | start/stop, migrations, seeding, logs, backup, troubleshooting |
| [demo-script.md](./docs/demo-script.md) | 10–15 minute demo walkthrough and talking points |
| [offline-install.md](./docs/offline-install.md) | offline bundle creation, verification, import, upgrade/rollback |
| [eval.md](./docs/eval.md) | measured metrics, quality gates, untested boundaries |
| [docs/plans](./docs/plans) / [docs/specs](./docs/specs) | requirements, designs and implementation plans |

## Configuration and security

- Production must override `JWT_SECRET`, `POSTGRES_PASSWORD`, `SECRET_ENCRYPTION_KEY` and `GRAFANA_ADMIN_PASSWORD`; the sample values are local-only.
- Model keys are stored only as `api_key_enc` (Fernet); API responses and logs never echo plaintext.
- Production defaults to `OBS_CAPTURE_MODE=REDACTED`; viewing full prompts or tool arguments requires an admin role and writes an audit entry.
- When a provider omits tokens or cost, the value is reported as unavailable — never estimated.
- Clients never connect to the database directly; all access goes through `/api/v1`.
- Anonymous MQTT is local-only; production requires authentication and TLS.

## Known boundaries

- No replay or evaluation loop (experiment management, LLM judge, labelling).
- Vision is pretrained YOLO11n inference only: no training, fine-tuning, optimisation or export, no GPU torch, no multi-node Kubernetes scheduling.
- Vision event snapshots come from vision-service evidence JPEGs (person ≥ 0.6, at most 200 per task); `GET /events/{id}/snapshot` resolves video-upload events against `VISION_STORAGE_DIR` and returns 404 after the job directory is purged — no placeholder image is fabricated.
- Ingest records one `source=vision_task` trace per task (upload/inference/events/trigger spans) and stores `vision_tasks.trace_id`; workflow and agent runs keep their own traces and are linked, not merged into one tree.
- `DELETE /vision/tasks/{uid}` (admin) deletes the video, artifact and snapshots but keeps the task summary and writes a `vision.cleanup` audit entry; running tasks must be cancelled first, and bulk cleanup stays in `scripts/vision_cleanup.py`.
- The API status value `running` is equivalent to `processing` in the requirements (database values are unchanged); the backend, vision-service and upload page all default to confidence 0.6 (slider range 0.05–0.95), and lower values can be requested to inspect low-score boxes.
- The frontend now covers vision snapshots, the vision trace, frame JSON and task deletion: the events drawer and the task-detail event list show snapshot images with explicit no-snapshot, purged and forbidden messages, while the events list column only shows yes/no; task detail links to the vision trace, opens the current frame's JSON and positions deep links via `?frame=&t=`; the delete button on records and task detail is rendered only for admins and calls `DELETE /vision/tasks/{uid}`; records show the failure reason and processing time. Inline thumbnails in the events list, target-level cropping and downloads are not implemented.
- In the frontend only **Settings** is still a placeholder; overview, agents, nodes, devices, events and knowledge base are wired to real APIs.
- The knowledge base has no embedding provider configured, so the vector leg is excluded from fusion; Chinese full-text search does not match under the `simple` configuration, and hits come from trigram similarity.
- Trace first-paint and export optimisation at scale, run-level realtime events and automatic evidence anchoring remain future work.
- The platform-side adapter layer requires the platform to reach the device network directly (RTSP for video; HTTP/Modbus are planned for PR3); when it cannot, the adapter layer must move to the edge (out of scope for this PR).
- Probing and frame capture depend on ffmpeg/ffprobe in the runtime environment: when missing, `POST /devices/{id}/probe` returns `data.error_code = codec_unsupported` and `POST /devices/{id}/capture` returns `capture_failed`.
- PR1 has no connection configuration UI; connections are configured via `PUT /devices/{id}/connections/{protocol}`.
