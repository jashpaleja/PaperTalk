import argparse
import asyncio
import datetime
import os
import sys
import time

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

import arxiv
import cloudscraper
import requests
import telebot
from notebooklm import NotebookLMClient

from db_utils import (
    load_db,
    load_local_secrets,
    reconstruct_openalex_abstract,
    save_db,
    upsert_paper,
    utc_now_iso,
)

load_local_secrets()

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

bot = telebot.TeleBot(BOT_TOKEN) if BOT_TOKEN else None


def notify(message):
    """Send a Telegram notification if configured, and always log locally."""
    print(message)
    if bot and CHAT_ID:
        try:
            bot.send_message(CHAT_ID, message)
        except Exception as e:
            print(f"Telegram notify failed: {e}")


class Paper:
    def __init__(self, title, pdf_url=None, source=None, local_file=None):
        self.title = title
        self.pdf_url = pdf_url
        self.source = source
        self.local_file = local_file


async def build_podcast(paper):
    notify(f"⏳ Uploading '{paper.title}' to NotebookLM...")
    try:
        async with await NotebookLMClient.from_storage() as client:
            print(f"Creating Notebook: {paper.title}")
            nb = await client.notebooks.create(paper.title)

            if paper.local_file:
                await client.sources.add_file(nb.id, paper.local_file, wait=True)
            elif paper.source == "arxiv" or (paper.pdf_url and "arxiv.org" in paper.pdf_url):
                final_url = paper.pdf_url if paper.pdf_url.endswith(".pdf") else f"{paper.pdf_url}.pdf"
                await client.sources.add_url(nb.id, final_url, wait=True)
            else:
                scraper = cloudscraper.create_scraper(
                    browser={
                        "browser": "chrome",
                        "platform": "windows",
                        "desktop": True,
                    }
                )
                pdf_response = scraper.get(paper.pdf_url, stream=True, timeout=60)
                pdf_response.raise_for_status()

                local_filename = f"temp_{int(time.time())}.pdf"
                with open(local_filename, "wb") as f:
                    for chunk in pdf_response.iter_content(chunk_size=8192):
                        f.write(chunk)

                try:
                    with open(local_filename, "rb") as f:
                        header = f.read(5)
                    if header == b"%PDF-":
                        await client.sources.add_file(nb.id, local_filename, wait=True)
                    else:
                        print(f"Downloaded content is not a PDF (header={header!r}); trying add_url fallback...")
                        await client.sources.add_url(nb.id, paper.pdf_url, wait=True)
                finally:
                    if os.path.exists(local_filename):
                        os.remove(local_filename)

            print("Triggering Podcast Generation...")
            max_retries = 3
            for attempt in range(max_retries):
                try:
                    await client.artifacts.generate_audio(nb.id)
                    break
                except Exception as e:
                    error_str = str(e).lower()
                    if "rate limit" in error_str or "resource exhausted" in error_str or "429" in error_str:
                        if attempt < max_retries - 1:
                            wait_time = 60 * (attempt + 1)
                            notify(f"⚠️ Google requested a cooldown. Waiting {wait_time}s...")
                            await asyncio.sleep(wait_time)
                        else:
                            return "rate_limit", None, str(e)
                    else:
                        raise

            notebook_url = f"https://notebooklm.google.com/notebook/{nb.id}"
            message = (
                f"✅ Podcast Generation Started!\n\n"
                f"Title: {paper.title}\n\n"
                f"Google is building the audio in the background.\n\n"
                f"Link: {notebook_url}"
            )
            notify(message)
            return "success", notebook_url, ""

    except Exception as e:
        error_str = str(e)
        if "403" in error_str:
            notify(
                f"🚫 The publisher's firewall permanently blocked the automated download for '{paper.title}'.\n\n"
                "Please download the PDF manually and send it directly to this chat!"
            )
        else:
            notify(f"❌ NotebookLM Error: {error_str}")
        return "error", None, error_str


def ingest_telegram_updates(db):
    """Pull pending Telegram approvals, rejections, PDFs, and links into db."""
    if not bot:
        return
    updates = bot.get_updates()
    if not updates:
        return

    last_update_id = 0
    now_iso = utc_now_iso()

    for update in updates:
        last_update_id = update.update_id

        if update.callback_query:
            data = update.callback_query.data or ""
            if data.startswith("approve_"):
                job_id = data.replace("approve_", "", 1)
                if job_id not in db["pending_queue"]:
                    db["pending_queue"][job_id] = {"type": "api", "attempts": 0, "last_attempt_date": ""}
                upsert_paper(db, job_id, status="approved", approved_at=now_iso, last_error="")
            elif data.startswith("reject_") and data != "reject_ignore":
                job_id = data.replace("reject_", "", 1)
                upsert_paper(db, job_id, status="rejected", rejected_at=now_iso)

        elif update.message:
            if update.message.document and update.message.document.mime_type == "application/pdf":
                file_id = update.message.document.file_id
                job_id = f"pdf_{file_id}"
                title = update.message.document.file_name or "Uploaded_Document.pdf"
                if job_id not in db["pending_queue"]:
                    db["pending_queue"][job_id] = {
                        "type": "pdf",
                        "file_id": file_id,
                        "title": title,
                        "attempts": 0,
                        "last_attempt_date": "",
                    }
                upsert_paper(
                    db,
                    job_id,
                    id=file_id,
                    source="pdf",
                    title=title,
                    authors="Uploaded via Telegram",
                    venue="Direct PDF Upload",
                    abstract="PDF uploaded directly via Telegram bot.",
                    status="approved",
                    approved_at=now_iso,
                    pulled_at=now_iso,
                    attempts=0,
                    last_error="",
                )
            elif update.message.text and update.message.text.strip().startswith("http"):
                url = update.message.text.strip()
                raw_name = url.split("/")[-1].split("?")[0]
                title = f"Shared Link: {raw_name}" if len(raw_name) > 3 else "Shared Web Link"
                job_id = f"link_{update.update_id}_{int(time.time())}"
                db["pending_queue"][job_id] = {
                    "type": "link",
                    "url": url,
                    "title": title,
                    "attempts": 0,
                    "last_attempt_date": "",
                }
                upsert_paper(
                    db,
                    job_id,
                    id=job_id,
                    source="link",
                    title=title,
                    authors="Shared via Telegram",
                    venue="Shared Web Link",
                    abstract=f"Link shared via Telegram: {url}",
                    url=url,
                    pdf_url=url,
                    status="approved",
                    approved_at=now_iso,
                    pulled_at=now_iso,
                    attempts=0,
                    last_error="",
                )

    bot.get_updates(offset=last_update_id + 1)
    save_db(db)


def build_paper_from_job(db, job_id, job_data):
    """Reconstruct a Paper object and enrich db['papers'] metadata if needed."""
    job_type = job_data.get("type")

    if job_type == "api":
        source, paper_id = job_id.split("_", 1)
        if source == "openalex":
            response = requests.get(f"https://api.openalex.org/works/{paper_id}", timeout=30)
            response.raise_for_status()
            data = response.json()
            title = data.get("title") or paper_id
            authors = ", ".join(
                a["author"]["display_name"] for a in data.get("authorships", [])[:5] if a.get("author")
            )
            venue = "Peer-Reviewed Journal"
            if data.get("primary_location") and data["primary_location"].get("source"):
                venue = data["primary_location"]["source"].get("display_name", venue)
            abstract = reconstruct_openalex_abstract(data.get("abstract_inverted_index"))
            best_oa = data.get("best_oa_location") or {}
            pdf_url = best_oa.get("pdf_url") or data.get("open_access", {}).get("oa_url")
            upsert_paper(
                db,
                job_id,
                id=paper_id,
                source="openalex",
                title=title,
                authors=authors,
                venue=venue,
                abstract=abstract,
                url=data.get("id"),
                pdf_url=pdf_url,
            )
            return Paper(title=f"AI Paper: {title}", pdf_url=pdf_url, source=source)

        if source == "arxiv":
            search = arxiv.Search(id_list=[paper_id])
            paper_data = next(arxiv.Client().results(search))
            abstract = " ".join((paper_data.summary or "").split())
            upsert_paper(
                db,
                job_id,
                id=paper_id,
                source="arxiv",
                title=paper_data.title,
                authors=", ".join(a.name for a in paper_data.authors[:5]),
                venue="ArXiv Preprint",
                abstract=abstract,
                url=paper_data.entry_id,
                pdf_url=paper_data.pdf_url,
            )
            return Paper(title=f"AI Paper: {paper_data.title}", pdf_url=paper_data.pdf_url, source=source)

    elif job_type == "pdf":
        file_info = bot.get_file(job_data["file_id"])
        downloaded_file = bot.download_file(file_info.file_path)
        local_path = f"telegram_{job_data['file_id']}.pdf"
        with open(local_path, "wb") as new_file:
            new_file.write(downloaded_file)
        return Paper(title=job_data["title"], local_file=local_path)

    elif job_type == "link":
        return Paper(title=job_data["title"], pdf_url=job_data["url"], source="telegram_link")

    return None


def record_failure(db, job_id, job_data, title, error_msg, today_str):
    """Increment retry counters and immediately mark the paper as failed."""
    job_data["attempts"] = job_data.get("attempts", 0) + 1
    job_data["last_attempt_date"] = today_str

    if job_data["attempts"] >= 5:
        notify(f"❌ Gave up on '{title}' after 5 days of errors. Removing from queue.")
        del db["pending_queue"][job_id]

    upsert_paper(db, job_id, status="failed", attempts=job_data["attempts"], last_error=error_msg)
    save_db(db)


def process_queue(target_job_id=None, skip_telegram=False):
    db = load_db()
    today_str = str(datetime.date.today())

    if db.get("date") != today_str:
        db["date"] = today_str
        db["daily_count"] = 0
        save_db(db)

    if not skip_telegram:
        ingest_telegram_updates(db)

    job_ids = [target_job_id] if target_job_id and target_job_id in db["pending_queue"] else list(db["pending_queue"].keys())
    for job_id in job_ids:
        job_data = db["pending_queue"][job_id]

        if db["daily_count"] >= 3:
            print("⚠️ Daily limit (3) reached. Halting pipeline for today.")
            break

        if job_data.get("last_attempt_date") == today_str:
            print(f"Skipping {job_id} - already attempted today.")
            continue

        print(f"\nProcessing from Queue -> {job_id}")
        paper_obj = None

        try:
            paper_obj = build_paper_from_job(db, job_id, job_data)
            if not paper_obj:
                continue

            status, notebook_url, error_msg = asyncio.run(build_podcast(paper_obj))

            if paper_obj.local_file and os.path.exists(paper_obj.local_file):
                os.remove(paper_obj.local_file)

            if status == "success":
                del db["pending_queue"][job_id]
                db["daily_count"] += 1
                upsert_paper(
                    db,
                    job_id,
                    status="podcast_ready",
                    notebook_url=notebook_url,
                    completed_at=utc_now_iso(),
                    last_error="",
                )
                save_db(db)
                print("Cooling down for 60 seconds...")
                time.sleep(60)

            elif status == "rate_limit":
                print("Global rate limit hit. Halting pipeline.")
                notify("⚠️ Google NotebookLM rate limit reached. Pausing all processing until tomorrow.")
                job_data["last_attempt_date"] = today_str
                upsert_paper(db, job_id, status="failed", last_error=error_msg or "Rate limit reached")
                save_db(db)
                break

            elif status == "error":
                record_failure(db, job_id, job_data, paper_obj.title, error_msg, today_str)

        except Exception as e:
            if paper_obj and paper_obj.local_file and os.path.exists(paper_obj.local_file):
                os.remove(paper_obj.local_file)
            err_text = str(e)
            notify(f"❌ Pipeline Data Error for {job_id}: {err_text}")
            title = paper_obj.title if paper_obj else job_data.get("title", job_id)
            record_failure(db, job_id, job_data, title, err_text, today_str)

    print("\nProcessing complete. Shutting down!")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Process NotebookLM podcast queue.")
    parser.add_argument("--job", dest="job_id", default=None, help="Process only a specific job_id")
    parser.add_argument("--skip-telegram", action="store_true", help="Skip polling Telegram updates")
    args = parser.parse_args()
    process_queue(target_job_id=args.job_id, skip_telegram=args.skip_telegram)
