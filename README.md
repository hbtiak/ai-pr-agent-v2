Neuro — AI CI/CD Quality Gate

Neuro is a decoupled, multi-tenant Neuro-Symbolic AI CI/CD Quality Gate microservice (Python / FastAPI) engineered to accelerate Pull Request (PR) validation for enterprise web platforms (SAP Commerce / Hybris + Angular / Spartacus).
By combining deterministic Git commit-delta checkpointing with pre-trained Transformer LLM code analysis, Neuro reduces PR build durations by 65–75% (from 25–30 minutes down to 3.5–12 minutes) while delivering automated domain code reviews and failure root-cause triage directly inside Pull Requests.

Key Capabilities

• Smart Track Skipping & Targeted Execution: Dynamically skips untouched backend (hybris), frontend (angular), and static analysis (sonar) tracks, executing only impacted JUnits (-Dtestclasses.packages), Karma specs (--include), and PR-scoped SonarQube scans (sonar.inclusions).
• Incremental Commit-Delta Validation: Persists per-track green commit checkpoints in an embedded SQLite WAL database (data/accelerator_state.db) with automatic 30-day TTL cleanup. Subsequent config/doc commits skip already-validated tracks, while failed builds preserve the prior checkpoint for automatic re-validation.
• Fast-Path Zero-Token Bypass: Config-only commits (.properties, Jenkinsfile, docs) bypass LLM calls completely (< 50 ms response, zero token cost).
• Domain-Aware AI Code Review: Detects SAP Commerce and Angular pitfalls missed by generic linters—such as missing <deployment> tables in *-items.xml, N+1 FlexibleSearch queries, synchronous Thread.sleep thread-starvation risks, and Jasmine/SonarQube rule violations.
• Automated Build Failure Triage: Asynchronously correlates trailing Jenkins console logs (/consoleText) with PR diffs upon build failure and posts root-cause diagnostics with ready-to-paste unit test fixes.
• Enterprise Concurrency & Governance: Built for 50+ parallel PR builds using 4 Uvicorn workers, threading.Semaphore(10) rate-limit queuing, tenacity exponential backoff, runtime /toggle kill-switch, and live /api/v1/metrics ROI telemetry.

System Architecture

Show Code
Download diagram SVG

Repository Structure

text
neuro/
├── main.py                # FastAPI endpoints, SQLite WAL state store, concurrency & LLM client
├── product_config.yaml    # Multi-tenant repository rules, domain packs & concurrency settings
├── requirements.txt       # Python dependencies
├── Dockerfile             # Production container image (Python 3.12-slim + 4 Uvicorn workers)
├── docker-compose.yml     # Container orchestration with persistent ./data volume & 1G RAM cap
├── .env.example           # Environment variable template (never commit real .env secrets)
└── .gitignore             # Excludes .env, venv/, data/, and __pycache__/
Use code with caution.

Quick Start (Local Development)


1. Clone & Set Up Virtual Environment

bash
git clone <your-repo-url>
cd neuro
python -m venv venv

# Windows
venv\Scripts\activate

# Linux / macOS
source venv/bin/activate

pip install -r requirements.txt
Use code with caution.

2. Configure Environment Variables

Copy .env.example to .env and populate your credentials:
bash
cp .env.example .env
Use code with caution.
env
LLM_PROVIDER=gemini
LLM_API_KEY=your-llm-api-key
LLM_MODEL=gemini-3.5-flash-lite

BITBUCKET_BASE_URL=https://bitbucket.dormakaba.net
BITBUCKET_PROJECT=WAD
BITBUCKET_REPO=trinity-cloud
BITBUCKET_TOKEN=your-bitbucket-token

JENKINS_USER=your-jenkins-user
JENKINS_TOKEN=your-jenkins-api-token

POST_COMMENTS=false
Use code with caution.

3. Start Neuro

bash
uvicorn main:app --reload --port 8000
Use code with caution.
Interactive Swagger API documentation is available at: http://localhost:8000/docs

Production Deployment (Docker)

Deploy on any always-on internal Linux VM or container host inside your corporate VPC:
bash
docker compose up -d --build
docker compose logs -f
Use code with caution.
Then configure AI_PR_AGENT_URL = http://<internal-vm-ip>:8000 in Jenkins -> Manage Jenkins -> System -> Global Properties.

API Reference


Method	Endpoint	Description
GET
	/api/v1/checkpoint/{project_key}/{repo_slug}/{pr_id}	Retrieves the last_green_commit SHA per track for incremental diffing.
POST
	/api/v1/impact-analysis	Evaluates changed files & diff; returns track flags (run_hybris, run_angular, run_sonar), expanded JUnit wildcards, and posts domain code review.
POST
	/api/v1/build-status	Records a SUCCESS commit checkpoint in SQLite and purges records older than 30 days.
POST
	/api/v1/triage-failure	Asynchronously fetches Jenkins /consoleText logs + PR diff and posts root-cause diagnostics and test fixes.
GET
	/api/v1/metrics	Returns cumulative ROI telemetry (total_prs_optimized, total_heavy_tracks_skipped, total_estimated_hours_saved).
GET
	/toggle?enabled=true|false	Runtime kill-switch to enable or pause AI processing globally without CI changes.


Benchmark Impact (Before vs. After)


PR Change Scenario	Baseline Duration	With Neuro	Time Saved
Angular / UI-Only PR
	25–30 mins	4–7 mins	~75% Faster
Java / Hybris-Only PR
	25–30 mins	8–12 mins	~60% Faster
Config / ImpEx-Only PR
	25–30 mins	3.5–6 mins	~78% Faster
Full-Stack PR
	25–30 mins	12–16 mins	~48% Faster
