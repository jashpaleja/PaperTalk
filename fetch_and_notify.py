import os
import sys
import arxiv

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")
import requests
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

from db_utils import (
    get_sent_ids,
    is_english_text,
    load_db,
    reconstruct_openalex_abstract,
    save_db,
    upsert_paper,
    utc_now_iso,
)

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

bot = telebot.TeleBot(BOT_TOKEN)


def fetch_openalex(sent_papers):
    print("1. Checking OpenAlex for peer-reviewed English papers...")
    api_url = "https://api.openalex.org/works"
    params = {
        "search": "artificial intelligence OR machine learning",
        "filter": "has_fulltext:true,is_oa:true,type:article,publication_year:2026,language:en",
        "per-page": "25",
    }

    try:
        response = requests.get(api_url, params=params, timeout=30)
        response.raise_for_status()
        papers = response.json().get("results", [])

        for p in papers:
            paper_id = p["id"].split("/")[-1]
            best_oa = p.get("best_oa_location") or {}
            oa_url = best_oa.get("pdf_url") or p.get("open_access", {}).get("oa_url")
            if paper_id in sent_papers or not oa_url:
                continue

            lang = (p.get("language") or "").lower()
            if lang and lang != "en":
                print(f"Skipping non-English OpenAlex paper ({lang}): {paper_id}")
                continue

            title = p.get("title") or "Untitled Paper"
            abstract = reconstruct_openalex_abstract(p.get("abstract_inverted_index"))
            if not is_english_text(title, abstract):
                print(f"Skipping non-English OpenAlex paper (script check): {title[:60]}")
                continue

            authors = [a["author"]["display_name"] for a in p.get("authorships", [])[:5] if a.get("author")]
            venue = "Peer-Reviewed Journal"
            if p.get("primary_location") and p["primary_location"].get("source"):
                venue = p["primary_location"]["source"].get("display_name", venue)

            return {
                "source": "openalex",
                "id": paper_id,
                "title": title,
                "authors": ", ".join(authors),
                "venue": venue,
                "abstract": abstract,
                "url": p.get("id"),
                "pdf_url": oa_url,
            }
    except Exception as e:
        print(f"OpenAlex API failed: {e}")
    return None


def fetch_arxiv(sent_papers):
    print("2. Falling back to ArXiv for English papers...")
    try:
        client = arxiv.Client()
        search = arxiv.Search(
            query="cat:cs.AI",
            max_results=25,
            sort_by=arxiv.SortCriterion.SubmittedDate,
        )
        for p in client.results(search):
            arxiv_id = p.get_short_id()
            if arxiv_id in sent_papers:
                continue

            abstract = " ".join((p.summary or "").split())
            if not is_english_text(p.title, abstract):
                print(f"Skipping non-English ArXiv paper: {p.title[:60]}")
                continue

            return {
                "source": "arxiv",
                "id": arxiv_id,
                "title": p.title,
                "authors": ", ".join([a.name for a in p.authors[:5]]),
                "venue": "ArXiv Preprint",
                "abstract": abstract,
                "url": p.entry_id,
                "pdf_url": p.pdf_url,
            }
    except Exception as e:
        print(f"ArXiv API failed: {e}")
    return None


def backfill_missing_metadata(db):
    """Populate title/authors/venue/abstract/pdf_url for any papers missing metadata."""
    papers = db.get("papers", {})
    missing_oa = [e for e in papers.values() if not e.get("title") and e.get("source") == "openalex" and e.get("id")]
    missing_ax = [e for e in papers.values() if not e.get("title") and e.get("source") == "arxiv" and e.get("id")]
    changed = False

    if missing_oa:
        try:
            ids = "|".join(e["id"] for e in missing_oa[:50])
            res = requests.get(f"https://api.openalex.org/works?filter=ids.openalex:{ids}&per-page=50", timeout=30)
            res.raise_for_status()
            by_id = {w["id"].split("/")[-1]: w for w in res.json().get("results", [])}
            for entry in missing_oa[:50]:
                w = by_id.get(entry["id"])
                if not w:
                    continue
                best_oa = w.get("best_oa_location") or {}
                authors = [a["author"]["display_name"] for a in w.get("authorships", [])[:5] if a.get("author")]
                venue = "Peer-Reviewed Journal"
                if w.get("primary_location") and w["primary_location"].get("source"):
                    venue = w["primary_location"]["source"].get("display_name", venue)
                upsert_paper(
                    db,
                    entry["job_id"],
                    title=w.get("title"),
                    authors=", ".join(authors),
                    venue=venue,
                    abstract=reconstruct_openalex_abstract(w.get("abstract_inverted_index")),
                    url=w.get("id"),
                    pdf_url=best_oa.get("pdf_url") or w.get("open_access", {}).get("oa_url"),
                    pulled_at=entry.get("pulled_at") or w.get("publication_date"),
                )
                changed = True
        except Exception as e:
            print(f"OpenAlex backfill skipped: {e}")

    if missing_ax:
        try:
            client = arxiv.Client()
            search = arxiv.Search(id_list=[e["id"] for e in missing_ax[:50]])
            by_id = {p.get_short_id(): p for p in client.results(search)}
            for entry in missing_ax[:50]:
                p = by_id.get(entry["id"])
                if not p:
                    continue
                upsert_paper(
                    db,
                    entry["job_id"],
                    title=p.title,
                    authors=", ".join(a.name for a in p.authors[:5]),
                    venue="ArXiv Preprint",
                    abstract=" ".join((p.summary or "").split()),
                    url=p.entry_id,
                    pdf_url=p.pdf_url,
                    pulled_at=entry.get("pulled_at") or (p.published.strftime("%Y-%m-%d") if p.published else None),
                )
                changed = True
        except Exception as e:
            print(f"ArXiv backfill skipped: {e}")

    return changed


def fetch_and_send():
    db = load_db()
    backfilled = backfill_missing_metadata(db)
    sent_papers = get_sent_ids(db)

    paper_info = fetch_openalex(sent_papers)
    if not paper_info:
        paper_info = fetch_arxiv(sent_papers)

    if not paper_info:
        if backfilled:
            save_db(db)
        print("No English papers found from any source today. Shutting down!")
        return

    prefix = paper_info["source"]
    paper_id = paper_info["id"]
    job_id = f"{prefix}_{paper_id}"

    markup = InlineKeyboardMarkup()
    markup.add(
        InlineKeyboardButton("✅ Approve", callback_data=f"approve_{job_id}"),
        InlineKeyboardButton("❌ Reject", callback_data=f"reject_{job_id}"),
    )

    message_text = (
        f"**Title:** {paper_info['title']}\n"
        f"**Source:** {prefix.upper()}\n"
        f"**Authors:** {paper_info['authors']}\n"
        f"**Published In:** {paper_info['venue']}\n"
        f"**Link:** {paper_info['url']}\n"
        f"**PDF:** {paper_info['pdf_url']}"
    )

    bot.send_message(CHAT_ID, message_text, reply_markup=markup)
    print(f"Sent {prefix} paper to Telegram.")

    upsert_paper(
        db,
        job_id,
        id=paper_id,
        source=prefix,
        title=paper_info["title"],
        authors=paper_info["authors"],
        venue=paper_info["venue"],
        abstract=paper_info.get("abstract", ""),
        url=paper_info["url"],
        pdf_url=paper_info["pdf_url"],
        status="sent",
        pulled_at=utc_now_iso(),
    )
    save_db(db)


if __name__ == "__main__":
    fetch_and_send()
