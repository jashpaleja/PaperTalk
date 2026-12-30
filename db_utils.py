import datetime
import json
import os
import re
import shutil
from pathlib import Path

DB_FILE = "paper_database.json"
SCHEMA_VERSION = 3


def load_local_secrets(repo_root=None):
    """Load local secrets from per-secret files or .env inside secrets/."""
    root = Path(repo_root) if repo_root else Path(__file__).resolve().parent
    secrets_dir = root / "secrets"
    if not secrets_dir.exists():
        return

    # 1. Per-secret text files (TELEGRAM_BOT_TOKEN.txt, TELEGRAM_CHAT_ID.txt)
    for env_key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        secret_file = secrets_dir / f"{env_key}.txt"
        if secret_file.exists() and env_key not in os.environ:
            val = secret_file.read_text(encoding="utf-8").strip()
            if val:
                os.environ[env_key] = val

    # 2. Optional secrets/.env fallback
    env_file = secrets_dir / ".env"
    if env_file.exists():
        for raw_line in env_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and val and key not in os.environ:
                os.environ[key] = val

    # 3. NotebookLM master token (NOTEBOOKLM_SESSION.json or master_token.json)
    for candidate_name in ("NOTEBOOKLM_SESSION.json", "master_token.json"):
        local_master = secrets_dir / candidate_name
        if local_master.exists() and local_master.read_text(encoding="utf-8").strip():
            profile_dir = Path.home() / ".notebooklm" / "profiles" / "default"
            profile_dir.mkdir(parents=True, exist_ok=True)
            target_master = profile_dir / "master_token.json"
            if not target_master.exists() or local_master.read_bytes() != target_master.read_bytes():
                shutil.copy2(local_master, target_master)
                try:
                    os.chmod(target_master, 0o600)
                except OSError:
                    pass
            break


def utc_now_iso():
    """Return the current UTC timestamp in ISO-8601 format."""
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def is_english_text(title, abstract=""):
    """Return True when title and abstract appear to be English (Latin script)."""
    combined = f"{title or ''} {abstract or ''}".strip()
    if not combined:
        return False

    # Reject text containing non-Latin scripts (CJK, Cyrillic, Arabic, Hangul, etc.)
    non_latin_pattern = re.compile(
        r"[\u0400-\u04FF\u0590-\u05FF\u0600-\u06FF\u0900-\u097F\u3040-\u30FF\u4E00-\u9FFF\uAC00-\uD7AF]"
    )
    if non_latin_pattern.search(combined):
        return False

    # Ensure the majority of alphabetic characters are basic ASCII letters
    letters = [ch for ch in combined if ch.isalpha()]
    if not letters:
        return False
    ascii_letters = sum(1 for ch in letters if "a" <= ch.lower() <= "z")
    return (ascii_letters / len(letters)) >= 0.85


def reconstruct_openalex_abstract(inverted_index):
    """Reconstruct a plain-text abstract from OpenAlex's abstract_inverted_index."""
    if not isinstance(inverted_index, dict) or not inverted_index:
        return ""
    positions = {}
    for word, indices in inverted_index.items():
        if not isinstance(indices, list):
            continue
        for idx in indices:
            positions[idx] = word
    if not positions:
        return ""
    return " ".join(positions[i] for i in sorted(positions.keys()))


def load_db():
    """Load and migrate paper_database.json to the unified schema (v3)."""
    if not os.path.exists(DB_FILE):
        return {
            "schema_version": SCHEMA_VERSION,
            "date": str(datetime.date.today()),
            "daily_count": 0,
            "pending_queue": {},
            "papers": {},
        }

    with open(DB_FILE, "r", encoding="utf-8") as f:
        db = json.load(f)

    # Auto-migrate old approved_papers list format
    if "approved_papers" in db:
        pending = db.get("pending_queue", {})
        for item in db["approved_papers"]:
            if item not in pending:
                pending[item] = {"type": "api", "attempts": 0, "last_attempt_date": ""}
        db["pending_queue"] = pending
        del db["approved_papers"]

    papers = db.setdefault("papers", {})

    # Migrate legacy sent_papers array into db["papers"] with status="sent"
    if "sent_papers" in db:
        for raw_id in db["sent_papers"]:
            if not raw_id:
                continue
            is_openalex = raw_id.startswith("W")
            source = "openalex" if is_openalex else "arxiv"
            job_id = f"{source}_{raw_id}"
            existing = papers.get(job_id)
            if not existing:
                entry = {
                    "job_id": job_id,
                    "id": raw_id,
                    "source": source,
                    "status": "sent",
                    "url": f"https://openalex.org/{raw_id}" if is_openalex else f"https://arxiv.org/abs/{raw_id}",
                }
                if not is_openalex:
                    entry["pdf_url"] = f"https://arxiv.org/pdf/{raw_id}.pdf"
                papers[job_id] = entry
            else:
                existing.setdefault("id", raw_id)
                existing.setdefault("source", source)
                if existing.get("status") in (None, "", "pulled"):
                    existing["status"] = "sent"
        del db["sent_papers"]

    # Normalize any remaining "pulled" statuses to "sent"
    for entry in papers.values():
        if entry.get("status") == "pulled":
            entry["status"] = "sent"

    db["schema_version"] = SCHEMA_VERSION
    db.setdefault("date", str(datetime.date.today()))
    db.setdefault("daily_count", 0)
    db.setdefault("pending_queue", {})
    return db


def get_sent_ids(db):
    """Return a set of all known paper IDs and job_ids from db['papers']."""
    ids = set()
    for job_id, entry in db.get("papers", {}).items():
        ids.add(job_id)
        if entry.get("id"):
            ids.add(entry["id"])
    return ids


def save_db(db):
    """Persist paper_database.json with consistent formatting."""
    db["schema_version"] = SCHEMA_VERSION
    db.pop("sent_papers", None)
    with open(DB_FILE, "w", encoding="utf-8") as f:
        json.dump(db, f, indent=4, ensure_ascii=False)


def upsert_paper(db, job_id, **fields):
    """Create or update a paper entry in db['papers'], storing only populated fields."""
    papers = db.setdefault("papers", {})
    existing = papers.get(job_id, {"job_id": job_id})
    prev_status = existing.get("status")
    for key, value in fields.items():
        if value is not None and value != "":
            existing[key] = value
    if "status" in fields and fields["status"] and fields["status"] != prev_status:
        existing["updated_at"] = utc_now_iso()
    elif "updated_at" not in existing and (
        existing.get("completed_at")
        or existing.get("rejected_at")
        or existing.get("approved_at")
        or existing.get("pulled_at")
    ):
        existing["updated_at"] = (
            existing.get("completed_at")
            or existing.get("rejected_at")
            or existing.get("approved_at")
            or existing.get("pulled_at")
        )
    papers[job_id] = existing
    return existing
