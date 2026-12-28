import os
import json
import yaml
import sqlite3
import threading
import requests
from pathlib import Path
from fastapi import FastAPI, BackgroundTasks
from pydantic import BaseModel
from dotenv import load_dotenv
from tenacity import retry, stop_after_attempt, wait_exponential

load_dotenv()

app = FastAPI(title="HCLTech AI CI/CD Quality Gate Accelerator", version="2.0.0")

# ==============================================================================
# 1. Load Product Config & Concurrency Controls
# ==============================================================================
CONFIG_PATH = Path("product_config.yaml")
DB_PATH = Path("data/accelerator_state.db")
AI_ENABLED = True

def load_product_config() -> dict:
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return {}

PRODUCT_CFG = load_product_config()
MAX_LLM_CALLS = PRODUCT_CFG.get("concurrency", {}).get("max_parallel_llm_calls", 10)
RETENTION_DAYS = PRODUCT_CFG.get("concurrency", {}).get("checkpoint_retention_days", 30)
LLM_SEMAPHORE = threading.Semaphore(MAX_LLM_CALLS)

DOMAIN_PROMPTS = {
    "sap-commerce": (
        "Check SAP Commerce (Hybris) rules: missing <deployment> table in *-items.xml, "
        "FlexibleSearch queries inside Java loops (N+1), unsafe ImpEx headers, and Angular/Jasmine rules "
        "(e.g., toHaveSize vs .length.toBe, unsubscribed observables, missing 80% coverage edge cases)."
    ),
    "generic-enterprise": (
        "Check clean architecture, SQL N+1 queries, unhandled exceptions, security leaks, "
        "and missing unit test edge cases."
    ),
}

# ==============================================================================
# 2. Thread-Safe SQLite WAL State & ROI Telemetry Store
# ==============================================================================
def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH, timeout=30.0) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pr_track_checkpoints (
                repo_key TEXT NOT NULL,
                pr_id TEXT NOT NULL,
                track_name TEXT NOT NULL,
                last_green_commit TEXT NOT NULL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (repo_key, pr_id, track_name)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS roi_telemetry (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                repo_key TEXT NOT NULL,
                pr_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                tracks_skipped INTEGER DEFAULT 0,
                estimated_mins_saved REAL DEFAULT 0.0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

def get_checkpoints(repo_key: str, pr_id: str) -> dict:
    init_db()
    with sqlite3.connect(DB_PATH, timeout=30.0) as conn:
        rows = conn.execute(
            "SELECT track_name, last_green_commit FROM pr_track_checkpoints WHERE repo_key = ? AND pr_id = ?",
            (repo_key, pr_id),
        ).fetchall()
        return {row[0]: row[1] for row in rows}

def save_checkpoints(repo_key: str, pr_id: str, commit_sha: str, tracks: list[str]):
    init_db()
    with sqlite3.connect(DB_PATH, timeout=30.0) as conn:
        for track in tracks:
            conn.execute("""
                INSERT INTO pr_track_checkpoints (repo_key, pr_id, track_name, last_green_commit, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(repo_key, pr_id, track_name) DO UPDATE SET
                    last_green_commit = excluded.last_green_commit,
                    updated_at = CURRENT_TIMESTAMP
            """, (repo_key, pr_id, track, commit_sha))
        conn.execute(
            f"DELETE FROM pr_track_checkpoints WHERE updated_at < datetime('now', '-{int(RETENTION_DAYS)} days')"
        )

def record_roi(repo_key: str, pr_id: str, mode: str, tracks_skipped: int, mins_saved: float):
    init_db()
    with sqlite3.connect(DB_PATH, timeout=30.0) as conn:
        conn.execute(
            "INSERT INTO roi_telemetry (repo_key, pr_id, mode, tracks_skipped, estimated_mins_saved) VALUES (?, ?, ?, ?, ?)",
            (repo_key, pr_id, mode, tracks_skipped, mins_saved),
        )
# ==============================================================================
# 3. Request Models
# ==============================================================================
# Inside ImpactRequest:
class ImpactRequest(BaseModel):
    pr_id: str
    project_key: str = ""
    repo_slug: str = ""
    base: str = "develop"
    commit_sha: str = ""
    initial_tests: str = ""
    has_hybris: bool = True
    has_angular: bool = True
    has_sonar: bool = True
    local_diff: str = ""
    changed_files: list[str] = []

class BuildStatusRequest(BaseModel):
    pr_id: str
    project_key: str = ""
    repo_slug: str = ""
    commit_sha: str
    status: str
    passed_tracks: list[str] = ["hybris", "angular", "sonar"]

class FailureRequest(BaseModel):
    pr_id: str
    project_key: str = ""
    repo_slug: str = ""
    build_url: str
    status: str = "FAILURE"

# ==============================================================================
# 4. Multi-Tenant Bitbucket & Jenkins Adapters
# ==============================================================================
def resolve_repo(project_key: str, repo_slug: str) -> tuple[str, str, dict]:
    proj = project_key or os.getenv("BITBUCKET_PROJECT", "WAD")
    repo = repo_slug or os.getenv("BITBUCKET_REPO", "trinity-cloud")
    repo_key = f"{proj}/{repo}"
    projects_map = PRODUCT_CFG.get("projects", {})
    repo_cfg = projects_map.get(repo_key, projects_map.get("DEFAULT", {}))
    return proj, repo, repo_cfg

def get_bitbucket_diff(proj: str, repo: str, pr_id: str, since_commit: str = "", until_commit: str = "") -> str:
    base_url = os.getenv("BITBUCKET_BASE_URL", "").rstrip("/")
    token = os.getenv("BITBUCKET_TOKEN")
    headers = {"Authorization": f"Bearer {token}", "Accept": "text/plain"}

    if since_commit and until_commit and since_commit != until_commit:
        url = f"{base_url}/rest/api/1.0/projects/{proj}/repos/{repo}/compare/diff"
        resp = requests.get(url, headers=headers, params={"from": since_commit, "to": until_commit}, timeout=15)
        if resp.status_code == 200:
            return resp.text[:15000]

    url = f"{base_url}/rest/api/1.0/projects/{proj}/repos/{repo}/pull-requests/{pr_id}/diff"
    resp = requests.get(url, headers=headers, timeout=15)
    resp.raise_for_status()
    return resp.text[:15000]

def post_bitbucket_comment(proj: str, repo: str, pr_id: str, comment_text: str):
    if os.getenv("POST_COMMENTS", "false").lower() != "true":
        print(f"\n[DRY-RUN] [{proj}/{repo} PR #{pr_id}]:\n{comment_text}\n")
        return

    base_url = os.getenv("BITBUCKET_BASE_URL", "").rstrip("/")
    token = os.getenv("BITBUCKET_TOKEN")
    url = f"{base_url}/rest/api/1.0/projects/{proj}/repos/{repo}/pull-requests/{pr_id}/comments"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    requests.post(url, headers=headers, json={"text": comment_text}, timeout=10)

def get_jenkins_console_tail(build_url: str) -> str:
    user = os.getenv("JENKINS_USER")
    token = os.getenv("JENKINS_TOKEN")
    resp = requests.get(f"{build_url.rstrip('/')}/consoleText", auth=(user, token), timeout=15)
    resp.raise_for_status()
    return resp.text[-8000:]

# ==============================================================================
# 5. Rate-Limited LLM Caller (Semaphore + Tenacity Retry)
# ==============================================================================
@retry(stop=stop_after_attempt(2), wait=wait_exponential(multiplier=1, min=1, max=3), reraise=True)
def _call_llm_provider(system_prompt: str, user_prompt: str, json_mode: bool) -> str:
    provider = os.getenv("LLM_PROVIDER", "gemini").lower()
    api_key = os.getenv("LLM_API_KEY")

    if provider == "gemini":
        from google import genai
        from google.genai import types
        # Add vertexai=True when using AQ.* keys from Google AI Studio / Vertex Express
        use_vertex = api_key.startswith("AQ.")
        #client = genai.Client(api_key=api_key, vertexai=use_vertex)
        client = genai.Client(api_key=api_key, vertexai=False)
        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            response_mime_type="application/json" if json_mode else "text/plain",
            temperature=0.2,
        )
        response = client.models.generate_content(
            model=os.getenv("LLM_MODEL", "gemini-3.5-flash-lite"),
            contents=user_prompt,
            config=config,
        )
        return response.text


    elif provider in ("azure", "openai"):
        from openai import AzureOpenAI, OpenAI
        if provider == "azure":
            client = AzureOpenAI(
                api_key=api_key,
                api_version="2024-10-21",
                azure_endpoint=os.getenv("AZURE_OPENAI_ENDPOINT"),
            )
            model = os.getenv("AZURE_DEPLOYMENT_NAME", "gpt-4o")
        else:
            client = OpenAI(api_key=api_key)
            model = os.getenv("LLM_MODEL", "gpt-4o")

        kwargs = {"response_format": {"type": "json_object"}} if json_mode else {}
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.2,
            **kwargs,
        )
        return resp.choices[0].message.content

    raise ValueError(f"Unsupported LLM_PROVIDER: {provider}")

def ask_llm(system_prompt: str, user_prompt: str, json_mode: bool = False) -> str:
    with LLM_SEMAPHORE:
        return _call_llm_provider(system_prompt, user_prompt, json_mode)
# ==============================================================================
# 6. Product API Endpoints
# ==============================================================================
@app.get("/toggle")
def toggle_ai(enabled: bool):
    global AI_ENABLED
    AI_ENABLED = enabled
    return {"ai_agent_enabled": AI_ENABLED}

@app.get("/api/v1/metrics")
def get_roi_metrics():
    init_db()
    with sqlite3.connect(DB_PATH, timeout=30.0) as conn:
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(tracks_skipped), 0), COALESCE(SUM(estimated_mins_saved), 0) FROM roi_telemetry"
        ).fetchone()
    return {
        "total_prs_optimized": row[0],
        "total_heavy_tracks_skipped": row[1],
        "total_estimated_minutes_saved": round(row[2], 1),
        "total_estimated_hours_saved": round(row[2] / 60.0, 2),
    }

@app.get("/api/v1/checkpoint/{project_key}/{repo_slug}/{pr_id}")
def fetch_checkpoint(project_key: str, repo_slug: str, pr_id: str):
    proj, repo, _ = resolve_repo(project_key, repo_slug)
    checkpoints = get_checkpoints(f"{proj}/{repo}", pr_id)
    last_green = min(checkpoints.values()) if checkpoints else ""
    return {"pr_id": pr_id, "last_green_commit": last_green, "checkpoints": checkpoints}

@app.post("/api/v1/impact-analysis")
def impact_analysis(req: ImpactRequest, background_tasks: BackgroundTasks):
    proj, repo, repo_cfg = resolve_repo(req.project_key, req.repo_slug)
    repo_key = f"{proj}/{repo}"

    if not AI_ENABLED:
        return {
            "run_hybris": req.has_hybris,
            "run_angular": req.has_angular,
            "run_sonar": req.has_sonar,
            "expanded_tests": req.initial_tests,
            "status": "paused_by_toggle",
        }

    checkpoints = get_checkpoints(repo_key, req.pr_id)
    last_green_sha = min(checkpoints.values()) if checkpoints else ""
    is_incremental = bool(last_green_sha and req.commit_sha and last_green_sha != req.commit_sha)

    try:
        diff_text = req.local_diff.strip() if req.local_diff.strip() else get_bitbucket_diff(proj, repo, req.pr_id)
        domain_name = repo_cfg.get("domain", "generic-enterprise")
        domain_rules = DOMAIN_PROMPTS.get(domain_name, DOMAIN_PROMPTS["generic-enterprise"])
        pkg_prefix = repo_cfg.get("package_prefix", "")

        if req.changed_files:
            run_hybris = any(
                f.startswith("core-customize/") and f.endswith((".java", ".xml", ".impex", ".gradle"))
                for f in req.changed_files
            )
            run_angular = any(f.startswith("js-storefront/") for f in req.changed_files)
            run_sonar = any(
                f.startswith("core-customize/") and f.endswith((".java", ".xml")) and "hybrisgen" not in f
                for f in req.changed_files
            )
        else:
            run_hybris = req.has_hybris and req.has_sonar
            run_angular = req.has_angular
            run_sonar = req.has_sonar

        if not run_hybris and not run_angular and not run_sonar:
            mode_label = f"Incremental Delta since GREEN commit ({last_green_sha[:7]})" if is_incremental else "Full PR Diff"
            record_roi(repo_key, req.pr_id, mode_label, 3, 22.5)
            comment = (
                f"### 🤖 HCLTech AI Quality Gate ({mode_label})\n\n"
                f"- **Execution Plan:** Backend=`False` | Frontend=`False` | Sonar=`False`\n"
                f"- **Targeted Test Scope:** `None (Config-only / Already validated)`\n\n"
                f"Skipped all heavy build & test tracks (no Java/Angular code changes in delta)."
            )
            background_tasks.add_task(post_bitbucket_comment, proj, repo, req.pr_id, comment)
            return {
                "run_hybris": False,
                "run_angular": False,
                "run_sonar": False,
                "expanded_tests": "",
                "mode": mode_label,
                "estimated_mins_saved": 22.5,
            }

        system_prompt = f"""
        You are the HCLTech AI CI/CD Quality Gate Architect (Domain: {domain_name}).
        Analyze the provided git diff and return valid JSON with two keys:
        1. "expanded_tests": Comma-separated wildcard patterns for backend unit tests impacted by this diff (prefix: "{pkg_prefix}", empty string "" if no Java files changed). Start with initial_tests and add any indirectly impacted Facade/Controller tests.
        2. "review_markdown": Concise markdown review applying these rules: {domain_rules}. If clean, write "No critical issues detected in this delta."
        """

        mode_label = f"Incremental Delta since GREEN commit ({last_green_sha[:7]})" if is_incremental else "Full PR Diff"
        user_prompt = f"""
        Repository: {repo_key} | PR #{req.pr_id}
        Mode: {mode_label}
        Changed Files in Delta: {json.dumps(req.changed_files)}
        Initial Tests: {req.initial_tests}

        Git Diff:
        {diff_text}
        """

        raw_response = ask_llm(system_prompt, user_prompt, json_mode=True)
        result = json.loads(raw_response)

        expanded_tests = result.get("expanded_tests", req.initial_tests) if run_hybris else ""
        review_md = result.get("review_markdown", "")

        skipped_count = int(not run_hybris) + int(not run_angular) + int(not run_sonar)
        mins_saved = (15.0 if not run_hybris else 0.0) + (5.5 if not run_angular else 0.0) + (2.0 if not run_sonar else 0.0)
        record_roi(repo_key, req.pr_id, mode_label, skipped_count, mins_saved)

        if review_md:
            comment = (
                f"### 🤖 HCLTech AI Quality Gate ({mode_label})\n\n"
                f"- **Execution Plan:** Backend=`{run_hybris}` | Frontend=`{run_angular}` | Sonar=`{run_sonar}`\n"
                f"- **Targeted Test Scope:** `{expanded_tests or 'None (Already validated / No backend code changes)'}`\n\n"
                f"{review_md}"
            )
            background_tasks.add_task(post_bitbucket_comment, proj, repo, req.pr_id, comment)

        return {
            "run_hybris": run_hybris,
            "run_angular": run_angular,
            "run_sonar": run_sonar,
            "expanded_tests": expanded_tests,
            "mode": mode_label,
            "estimated_mins_saved": mins_saved,
        }

    except Exception as e:
        print(f"WARN: Fallback triggered for {repo_key} PR #{req.pr_id}: {e}")
        return {
            "run_hybris": req.has_hybris,
            "run_angular": req.has_angular,
            "run_sonar": req.has_sonar,
            "expanded_tests": req.initial_tests,
            "status": "fallback",
        }

@app.post("/api/v1/build-status")
def record_build_status(req: BuildStatusRequest):
    proj, repo, _ = resolve_repo(req.project_key, req.repo_slug)
    repo_key = f"{proj}/{repo}"
    if req.status.upper() == "SUCCESS" and req.commit_sha:
        save_checkpoints(repo_key, req.pr_id, req.commit_sha, req.passed_tracks)
    return {"repo": repo_key, "pr_id": req.pr_id, "checkpoints": get_checkpoints(repo_key, req.pr_id)}

def process_failure_triage(req: FailureRequest):
    proj, repo, _ = resolve_repo(req.project_key, req.repo_slug)
    try:
        logs = get_jenkins_console_tail(req.build_url)
        diff_text = get_bitbucket_diff(proj, repo, req.pr_id)
        system_prompt = """
        You are a Senior DevOps & Enterprise Debugging Assistant.
        Correlate the Jenkins failure log with the PR git diff and output:
        1. **Root Cause:** Exact file, line, or test that failed.
        2. **Suggested Fix / Missing Test:** Ready-to-paste unit test or code fix.
        """
        user_prompt = f"Status: {req.status}\nPR Diff:\n{diff_text[:6000]}\n\nJenkins Log:\n{logs}"
        analysis = ask_llm(system_prompt, user_prompt, json_mode=False)
        comment = f"### 🚨 AI Build Failure Triage ([Build Log]({req.build_url}))\n\n{analysis}"
        post_bitbucket_comment(proj, repo, req.pr_id, comment)
    except Exception as e:
        print(f"ERROR during failure triage for {proj}/{repo} PR #{req.pr_id}: {e}")

@app.post("/api/v1/triage-failure")
def triage_failure(req: FailureRequest, background_tasks: BackgroundTasks):
    if not AI_ENABLED:
        return {"status": "paused_by_toggle"}
    background_tasks.add_task(process_failure_triage, req)
    return {"status": "accepted", "pr_id": req.pr_id}
