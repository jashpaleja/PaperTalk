import functools
import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from db_utils import load_db, load_local_secrets, save_db, upsert_paper, utc_now_iso  # noqa: E402

DB_LOCK = threading.Lock()
JOB_STATE = {
    "running": False,
    "job_id": None,
    "message": "",
    "last_error": "",
}


def run_git(args, timeout=20):
    """Run a git command in REPO_ROOT and return (returncode, stdout, stderr)."""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except Exception as exc:
        return 1, "", str(exc)


def sync_from_github():
    """Pull latest changes from origin/main before serving or updating."""
    code, out, err = run_git(["pull", "--rebase", "--autostash", "origin", "main"], timeout=30)
    if code == 0:
        return True, out or "Synced with origin/main."
    run_git(["rebase", "--abort"])
    return False, err or out or "Could not pull from origin/main."


def push_database_to_github(commit_msg):
    """Commit and push only paper_database.json to origin/main, pulling and retrying if push fails."""
    run_git(["add", "paper_database.json"])
    code, _, _ = run_git(["diff", "--cached", "--quiet", "--", "paper_database.json"])
    if code == 0:
        return True, "No database changes to push."

    c_code, _, c_err = run_git(["commit", "-m", commit_msg, "--", "paper_database.json"])
    if c_code != 0:
        return False, f"Commit failed: {c_err}"

    p_code, _, p_err = run_git(["push", "origin", "main"], timeout=30)
    if p_code != 0:
        pull_code, _, pull_err = run_git(["pull", "--rebase", "--autostash", "origin", "main"], timeout=30)
        if pull_code != 0:
            return False, f"Pull before retry failed: {pull_err}"
        p_code, _, p_err = run_git(["push", "origin", "main"], timeout=30)
        if p_code != 0:
            return False, f"Push failed after pull: {p_err}"

    return True, "Committed and pushed paper_database.json to origin/main."


def find_free_port(preferred=8765):
    """Return preferred port if available, otherwise an OS-assigned free port."""
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
            except OSError:
                continue
    return 0


def mark_job_failed(job_id, error_msg):
    """Ensure a failed local run marks the paper as failed in paper_database.json."""
    with DB_LOCK:
        db = load_db()
        existing = db.get("papers", {}).get(job_id, {})
        if existing.get("status") != "podcast_ready" or not existing.get("notebook_url"):
            upsert_paper(
                db,
                job_id,
                status="failed",
                last_error=error_msg or existing.get("last_error") or "Podcast generation did not complete.",
            )
            save_db(db)


def reconcile_stale_approvals():
    """If no job is running locally, any approved paper without a podcast link is marked failed."""
    if JOB_STATE["running"]:
        return
    with DB_LOCK:
        db = load_db()
        changed = False
        for job_id, paper in db.get("papers", {}).items():
            if paper.get("status") == "approved" and not paper.get("notebook_url"):
                upsert_paper(
                    db,
                    job_id,
                    status="failed",
                    last_error=paper.get("last_error") or "No podcast link was generated (previous run failed or stopped).",
                )
                changed = True
        if changed:
            save_db(db)


def run_approval_worker(job_id):
    """Background worker that refreshes NotebookLM auth, processes the job, and pushes."""
    try:
        JOB_STATE["message"] = f"Refreshing NotebookLM session for {job_id}..."
        sub_env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        master_path = Path.home() / ".notebooklm" / "profiles" / "default" / "master_token.json"
        if master_path.exists():
            auth_proc = subprocess.run(
                ["notebooklm", "auth", "refresh", "--verify"],
                cwd=REPO_ROOT,
                env=sub_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            if auth_proc.returncode != 0:
                err = (auth_proc.stderr or auth_proc.stdout or "NotebookLM auth refresh failed").strip()
                mark_job_failed(job_id, err[-400:])
                JOB_STATE["last_error"] = err[-400:]
                JOB_STATE["message"] = f"Auth refresh failed for {job_id}."
                push_database_to_github(f"Local update: failed auth for {job_id}")
                return

        JOB_STATE["message"] = f"Generating podcast for {job_id}..."
        proc = subprocess.run(
            [sys.executable, "process_approvals.py", "--job", job_id, "--skip-telegram"],
            cwd=REPO_ROOT,
            env=sub_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
        )

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "Unknown error").strip()
            mark_job_failed(job_id, err[-400:])
            JOB_STATE["last_error"] = err[-400:]
            base_msg = f"Failed processing {job_id}."
        else:
            with DB_LOCK:
                db_check = load_db()
                p_check = db_check.get("papers", {}).get(job_id, {})
            if p_check.get("status") != "podcast_ready" or not p_check.get("notebook_url"):
                err = p_check.get("last_error") or "Podcast generation finished without a NotebookLM link."
                mark_job_failed(job_id, err)
                JOB_STATE["last_error"] = err
                base_msg = f"Failed processing {job_id}."
            else:
                JOB_STATE["last_error"] = ""
                base_msg = f"Podcast ready for {job_id}."

        JOB_STATE["message"] = f"{base_msg} Pushing to main..."
        ok, sync_msg = push_database_to_github(f"Local update: processed {job_id}")
        if ok:
            JOB_STATE["message"] = f"{base_msg} {sync_msg}"
        else:
            print(f"[sync warning] {sync_msg}")
            JOB_STATE["message"] = f"{base_msg} (Git sync warning: {sync_msg})"
    except Exception as exc:
        mark_job_failed(job_id, str(exc))
        JOB_STATE["last_error"] = str(exc)
        JOB_STATE["message"] = f"Error: {exc}"
    finally:
        JOB_STATE["running"] = False


class DashboardHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def send_json(self, payload, status=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json_body(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        return json.loads(raw)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/capabilities":
            master_path = Path.home() / ".notebooklm" / "profiles" / "default" / "master_token.json"
            self.send_json(
                {
                    "local": True,
                    "has_master_token": master_path.exists() or (Path(REPO_ROOT) / "secrets" / "master_token.json").exists(),
                    "has_telegram": bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")),
                }
            )
            return

        if path == "/api/job-status":
            self.send_json(JOB_STATE)
            return

        super().do_GET()

    def do_POST(self):
        path = self.path.split("?", 1)[0]

        if path == "/api/sync":
            ok, msg = sync_from_github()
            self.send_json({"ok": ok, "message": msg}, status=200 if ok else 500)
            return

        try:
            body = self.read_json_body()
        except json.JSONDecodeError:
            self.send_json({"ok": False, "error": "Invalid JSON body"}, status=400)
            return

        job_id = (body.get("job_id") or "").strip()
        if not job_id:
            self.send_json({"ok": False, "error": "job_id is required"}, status=400)
            return

        inferred_source, inferred_id = (job_id.split("_", 1) if "_" in job_id else ("", job_id))
        meta = body.get("paper") if isinstance(body.get("paper"), dict) else {}
        paper_source = meta.get("source") or (inferred_source if inferred_source in ("openalex", "arxiv", "pdf", "link") else "openalex")
        paper_id = meta.get("id") or inferred_id
        meta_fields = {
            "id": paper_id,
            "source": paper_source,
            "title": meta.get("title"),
            "authors": meta.get("authors"),
            "venue": meta.get("venue"),
            "abstract": meta.get("abstract"),
            "url": meta.get("url"),
            "pdf_url": meta.get("pdf_url"),
        }

        if path == "/api/reject":
            with DB_LOCK:
                db = load_db()
                db.get("pending_queue", {}).pop(job_id, None)
                upsert_paper(db, job_id, **meta_fields, status="rejected", rejected_at=utc_now_iso(), last_error="")
                save_db(db)
            ok, sync_msg = push_database_to_github(f"Local reject: {job_id}")
            self.send_json({"ok": True, "synced": ok, "sync_message": sync_msg})
            return

        if path == "/api/approve":
            if JOB_STATE["running"]:
                self.send_json(
                    {"ok": False, "error": f"Already processing {JOB_STATE['job_id']}. Please wait."},
                    status=409,
                )
                return

            with DB_LOCK:
                db = load_db()
                paper = db.get("papers", {}).get(job_id, {})
                source = paper.get("source") or paper_source
                if source in ("openalex", "arxiv"):
                    db["pending_queue"][job_id] = {"type": "api", "attempts": 0, "last_attempt_date": ""}
                elif source == "link":
                    db["pending_queue"][job_id] = {
                        "type": "link",
                        "url": paper.get("pdf_url") or meta.get("pdf_url") or paper.get("url") or meta.get("url", ""),
                        "title": paper.get("title") or meta.get("title") or job_id,
                        "attempts": 0,
                        "last_attempt_date": "",
                    }
                elif source == "pdf":
                    db["pending_queue"][job_id] = {
                        "type": "pdf",
                        "file_id": paper.get("id") or paper_id,
                        "title": paper.get("title") or meta.get("title") or job_id,
                        "attempts": 0,
                        "last_attempt_date": "",
                    }
                else:
                    db["pending_queue"][job_id] = {"type": "api", "attempts": 0, "last_attempt_date": ""}

                upsert_paper(db, job_id, **meta_fields, status="approved", approved_at=utc_now_iso(), last_error="")
                save_db(db)

            JOB_STATE["running"] = True
            JOB_STATE["job_id"] = job_id
            JOB_STATE["last_error"] = ""
            JOB_STATE["message"] = f"Queued {job_id}..."
            threading.Thread(target=run_approval_worker, args=(job_id,), daemon=True).start()
            self.send_json({"ok": True, "job_id": job_id})
            return

        self.send_json({"ok": False, "error": "Unknown endpoint"}, status=404)


def main():
    os.chdir(REPO_ROOT)
    load_local_secrets(REPO_ROOT)

    print("Syncing latest papers from GitHub (origin/main)...")
    ok, sync_msg = sync_from_github()
    print(f"Sync: {sync_msg}")
    if not ok:
        JOB_STATE["last_error"] = f"Startup git sync failed: {sync_msg}"
    reconcile_stale_approvals()

    port = find_free_port()
    handler = functools.partial(DashboardHandler, directory=REPO_ROOT)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    url = f"http://127.0.0.1:{port}/"

    print("==========================================")
    print("  Paper Talk Dashboard (Local Mode)")
    print(f"  Running at: {url}")
    print("  Press Ctrl+C or close this window to stop.")
    print("==========================================")

    threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Paper Talk Dashboard...")
        server.shutdown()
        sys.exit(0)


if __name__ == "__main__":
    main()
