import argparse
import json
import random
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterable, Optional

SEVEN_DAYS = 7 * 24 * 60 * 60
CHECK_COMMIT_INTERVAL = 10 * 60  # push check-state at most every 10 min (plus on exit)
MIN_DISCOVERED_PROVIDERS = 50    # fewer than this from /exams/ means the page didn't load properly


def _file_age_seconds(path: Path) -> float:
    result = subprocess.run(
        ["git", "log", "-1", "--format=%ct", "--", str(path)],
        capture_output=True, text=True,
    )
    commit_ts = result.stdout.strip()
    if commit_ts:
        return time.time() - int(commit_ts)
    return time.time() - path.stat().st_mtime


def _git_commit_paths(paths: Iterable[Path], message: str) -> bool:
    """Stage `paths`, commit, rebase onto origin/main and push. Returns True if a commit was pushed."""
    try:
        subprocess.run(["git", "add", "--", *map(str, paths)], check=True)
        if subprocess.run(["git", "diff", "--staged", "--quiet"]).returncode == 0:
            return False
        subprocess.run(["git", "commit", "-q", "-m", message], check=True)
        subprocess.run(["git", "pull", "-q", "--rebase", "--autostash", "origin", "main"], check=True)
        subprocess.run(["git", "push", "-q"], check=True)
        return True
    except Exception as e:
        print(f"  [WARN] Git commit failed ({message}): {e}")
        return False


class CheckLog:
    """
    Records when each exam was last checked, in data/<provider>/.checked.json.

    Freshness used to come only from the last commit touching the exam's JSON,
    so a re-scrape that found nothing new left the exam looking stale and it
    was re-fetched on every run. Recording the check fixes that.
    """

    def __init__(self, output_dir: Path, provider: str, commit: bool):
        self.dir = output_dir
        self.path = output_dir / ".checked.json"
        self.provider = provider
        self.commit_enabled = commit
        self.dirty = False
        self.last_commit = time.time()
        self.data = {}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text())
            except (ValueError, OSError):
                self.data = {}

    def age(self, exam: str) -> Optional[float]:
        ts = self.data.get(exam)
        return time.time() - ts if ts else None

    def mark(self, exam: str) -> None:
        self.data[exam] = int(time.time())
        self.path.write_text(json.dumps(self.data, indent=2, sort_keys=True) + "\n")
        self.dirty = True

    def committed(self) -> None:
        """Call after a commit that staged this provider's folder (so it included this file)."""
        self.dirty = False
        self.last_commit = time.time()

    def maybe_flush(self) -> None:
        if time.time() - self.last_commit >= CHECK_COMMIT_INTERVAL:
            self.flush()

    def flush(self) -> None:
        if not (self.commit_enabled and self.dirty):
            return
        _git_commit_paths([self.dir], f"chore: {self.provider} check state")
        self.committed()


def _exam_age(out_file: Path, checklog: CheckLog, exam: str) -> float:
    """Seconds since this exam's data was last written or last checked, whichever is newer."""
    ages = [_file_age_seconds(out_file)]
    checked = checklog.age(exam)
    if checked is not None:
        ages.append(checked)
    return min(ages)


def _on_sigterm(signum, frame):
    # `timeout` sends SIGTERM; turn it into SystemExit so `finally` blocks can
    # push the check state before the process dies.
    print("\n  [WARN] Received SIGTERM — saving progress and exiting")
    raise SystemExit(124)

from examtopics.browser_scraper import CamoufoxScraper
from examtopics.cache import HtmlCache
from examtopics.fast_scanner import FastDiscussionScanner
from examtopics.http_client import HttpFetcher
from examtopics.matching import build_page_numbers, extract_topic_question, normalize_provider
from examtopics.output import write_questions_to_json
from examtopics.question_parser import parse_question_page
from examtopics.settings import (
    DEFAULT_CACHE_DIR,
    DEFAULT_CACHE_TTL_SECONDS,
    DEFAULT_DELAY_RANGE,
    DEFAULT_RETRIES,
    DEFAULT_TIMEOUT_MS,
)

BASE_URL = "https://www.examtopics.com"


def discover_providers(fetcher: HttpFetcher) -> list:
    """Every provider slug listed on examtopics.com/exams/, sorted."""
    html = fetcher.fetch_html(f"{BASE_URL}/exams/")
    # Provider links look like .../exams/<provider>/" ; exam links have a second path segment.
    slugs = re.findall(r'/exams/([a-z0-9][a-z0-9-]*)/["\']', html, re.I)
    return sorted({s.lower() for s in slugs})


def get_exam_slugs(provider: str, fetcher: HttpFetcher) -> list:
    url = f"{BASE_URL}/exams/{provider}/"
    try:
        html = fetcher.fetch_html(url)
        slugs = re.findall(rf'/exams/{re.escape(provider)}/([^/"]+)/', html)
        return list(dict.fromkeys(slugs))
    except Exception as e:
        print(f"[WARN] Could not auto-discover exams for {provider}: {e}")
        return []


def _sample_exam_codes(provider: str, fetcher: HttpFetcher, pages: int = 3) -> set:
    """
    Return exam codes seen across the first `pages` of the discussions listing.
    Extracts just the exam slug from hrefs like:
      /discussions/redhat/view/12345-exam-ex200-topic-1-question-1-discussion/
    """
    from examtopics.matching import provider_discussion_url
    from examtopics.parsers import extract_discussion_entries
    codes = set()
    for page in range(1, pages + 1):
        try:
            html = fetcher.fetch_html(provider_discussion_url(provider, page))
            for _, href in extract_discussion_entries(html):
                # extract the exam code between "exam-" and "-topic"
                m = re.search(r"-exam-([^/]+?)-topic-", href, re.I)
                if m:
                    codes.add(m.group(1).lower())
        except Exception:
            break
    return codes


def _sanity_check_slug(provider: str, exam: str, fetcher: HttpFetcher, total_pages: int) -> bool:
    """
    Warn and return False only for large providers (>20 pages) when the exam slug
    isn't found in a proportional sample. Small providers always proceed to full scan.
    """
    if total_pages <= 20:
        return True  # cheap enough to scan fully — skip the check

    from examtopics.matching import normalize_slug
    sample_pages = min(5, total_pages // 10)
    needle = normalize_slug(exam)
    codes = _sample_exam_codes(provider, fetcher, pages=sample_pages)
    if not codes:
        return True  # couldn't sample — let the scan proceed
    if any(needle in normalize_slug(c) for c in codes):
        return True
    print(f"  [WARN] Slug '{exam}' not found in first {sample_pages} of {total_pages} discussion pages.")
    print(f"         Exam codes seen on ExamTopics: {', '.join(sorted(codes))}")
    print(f"         The exam may be named differently — skipping full scan.")
    return False


def _fetch_questions(links: list, fetcher: HttpFetcher, into: list) -> None:
    """Fetch and parse each link, appending to `into` as it goes, so a caller
    interrupted part-way (SIGTERM) still has everything fetched so far."""
    from tqdm import tqdm
    for url in tqdm(links, desc="Fetching Questions", unit="q"):
        try:
            html = fetcher.fetch_html(url)
            into.append(parse_question_page(html, url=url))
        except Exception as e:
            tqdm.write(f"  [WARN] Failed {url}: {e}")
        time.sleep(random.uniform(1.5, 3.0))


def _link_key(url: str) -> str:
    """Stable identity for a discussion link: its numeric id (/view/<id>-...).
    The readable slug after the id is rebuilt from link text and can vary."""
    m = re.search(r"/view/(\d+)", url or "")
    return m.group(1) if m else (url or "").rstrip("/").lower()


def _slim(q: dict) -> dict:
    return {
        "question": q["question"],
        "options": q["options"],
        "most_voted": q.get("most_voted", ""),
        "url": q.get("url", ""),
    }


def _merge(existing: list, fetched: list) -> tuple:
    """Merge fetched questions into `existing` in place, matching on question text.
    New questions are appended; a known question without a url gets the url filled in.
    Returns (added, linked)."""
    by_text = {q.get("question"): q for q in existing}
    added = linked = 0
    for q in fetched:
        s = _slim(q)
        match = by_text.get(s["question"])
        if match is None:
            existing.append(s)
            by_text[s["question"]] = s
            added += 1
        elif not match.get("url") and s["url"]:
            match["url"] = s["url"]
            linked += 1
    return added, linked


def _known_links(out_file: Path) -> set:
    if not out_file.exists():
        return set()
    return {_link_key(q["url"]) for q in json.loads(out_file.read_text()) if q.get("url")}


def _exam_priority(out_file: Path) -> int:
    """Processing order within a provider: new exams, then exams whose links are
    recorded (cheap re-check), then older files that need a one-off full fetch."""
    if not out_file.exists():
        return 0
    return 1 if _known_links(out_file) else 2


def _process_exam(
    provider: str, exam: str, links: list, fetcher: HttpFetcher,
    output_dir: Path, checklog: "CheckLog", commit: bool,
) -> bool:
    """Fetch only question links not already in the exam's JSON and merge them in.
    Returns True if new questions were added."""
    out_file = output_dir / f"{exam}.json"
    existing = json.loads(out_file.read_text()) if out_file.exists() else []
    known = {_link_key(q["url"]) for q in existing if q.get("url")}
    todo = [link for link in links if _link_key(link) not in known]

    if out_file.exists():
        if not todo:
            print(f"  {exam}: no new questions ({len(links)} links, all known)")
            checklog.mark(exam)
            return False
        if not known:
            # Saved before links were recorded, so every link looks new. Fetch them
            # all once to record links — at most once a week per exam.
            age = _exam_age(out_file, checklog, exam)
            if age < SEVEN_DAYS:
                print(f"  Skipping {exam} (needs a full fetch to record links; checked {age / 86400:.0f}d ago)")
                return False
            print(f"\n[{provider}/{exam}] Fetching all {len(todo)} questions once to record their links...")
        else:
            print(f"\n[{provider}/{exam}] {len(todo)} new question link(s) of {len(links)}, fetching...")
    else:
        print(f"\n[{provider}/{exam}] New exam: {len(todo)} questions, fetching...")

    fetched: list = []
    completed = False
    try:
        _fetch_questions(todo, fetcher, into=fetched)
        completed = True
    finally:
        # Also runs on SIGTERM, so a long fetch that gets cut off keeps what it got.
        added, linked = _merge(existing, fetched)
        if completed and fetched:
            # If every fetch failed (e.g. blocked), leave it unchecked so it's retried.
            checklog.mark(exam)
        if added or linked:
            write_questions_to_json(str(out_file), existing)
            print(f"  {exam}: {added} new question(s), {linked} existing question(s) linked")
            if commit:
                msg = f"data: {provider}/{exam}" if added else f"chore: record question links for {provider}/{exam}"
                if not completed:
                    msg += " (partial)"
                if _git_commit_paths([output_dir], msg):
                    print(f"  Committed and pushed {provider}/{exam}")
                checklog.committed()

    if not fetched:
        print(f"  No questions parsed for {exam}; will retry next run")
    return added > 0


def _scrape_provider_single_pass(
    provider: str, fetcher: HttpFetcher, output_dir: Path, commit: bool
) -> bool:
    scanner = FastDiscussionScanner(provider, fetcher, delay_range=DEFAULT_DELAY_RANGE)
    try:
        total_pages = scanner.get_num_pages()
    except Exception as e:
        print(f"  [WARN] Could not get page count: {e}")
        return False

    page_numbers = build_page_numbers(total_pages, 1, None, None)
    print(f"  Single-pass: scanning {len(page_numbers)} discussion pages...")
    exam_links = scanner.scan_all_exams(page_numbers, workers=2)

    if not exam_links:
        print(f"  HTTP scan returned nothing — falling back to Camoufox browser...")
        try:
            with CamoufoxScraper(
                provider,
                headless=True,
                timeout_ms=DEFAULT_TIMEOUT_MS,
                retries=DEFAULT_RETRIES,
                delay_range=DEFAULT_DELAY_RANGE,
            ) as browser:
                exam_links = browser.scan_all_exams(page_numbers)
        except Exception as e:
            print(f"  [WARN] Camoufox fallback failed: {e}")

    if not exam_links:
        print(f"  No exam discussions found for {provider}")
        sentinel = output_dir / ".no-questions"
        sentinel.write_text(str(int(time.time())))
        if commit:
            _git_commit_paths([sentinel], f"skip: {provider} no questions found (7d cooldown)")
        return False

    print(f"  Found {len(exam_links)} exams with discussions")
    did_work = False
    checklog = CheckLog(output_dir, provider, commit)

    ordered = sorted(
        exam_links.items(),
        key=lambda kv: (_exam_priority(output_dir / f"{kv[0]}.json"), kv[0]),
    )
    try:
        for exam, links in ordered:
            if _process_exam(provider, exam, links, fetcher, output_dir, checklog, commit):
                did_work = True
            if commit:
                checklog.maybe_flush()
    finally:
        # Runs on normal completion and on SIGTERM from `timeout`, so a cut-off
        # run still records which exams it already checked.
        checklog.flush()

    # Mark provider as fully processed so the next run skips the discussion scan
    scraped_sentinel = output_dir / ".scraped"
    scraped_sentinel.write_text(str(int(time.time())))
    if commit:
        _git_commit_paths([output_dir], f"chore: mark {provider} scraped")

    return did_work


def find_exam_links(provider: str, exam: str, fetcher: HttpFetcher) -> list:
    """Per-exam discussion scan (legacy / --exam path). Returns sorted question links."""
    scanner = FastDiscussionScanner(provider, fetcher, delay_range=DEFAULT_DELAY_RANGE)
    try:
        total_pages = scanner.get_num_pages()
    except Exception as e:
        print(f"  [WARN] Could not get page count: {e}")
        return []

    if not _sanity_check_slug(provider, exam, fetcher, total_pages):
        return []

    page_numbers = build_page_numbers(total_pages, 1, None, None)
    print(f"  Scanning {len(page_numbers)} pages for '{exam}'...")
    links = scanner.scan(page_numbers, exam, workers=4)

    if not links:
        print(f"  No discussion links found for {exam}")
        return []

    links = sorted(links, key=extract_topic_question)
    print(f"  Found {len(links)} question links")
    return links


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider")
    parser.add_argument("--exam", default=None)
    parser.add_argument("--output", default="data")
    parser.add_argument("--commit", action="store_true", help="Commit and push after each exam")
    parser.add_argument("--legacy", action="store_true", help="Use old per-exam scan (fallback)")
    parser.add_argument("--debug-html", action="store_true", help="Save first discussion page HTML for inspection")
    parser.add_argument(
        "--list-providers", action="store_true",
        help="Print every provider slug listed on examtopics.com/exams/, one per line, and exit",
    )
    args = parser.parse_args()

    cache = HtmlCache(Path(DEFAULT_CACHE_DIR), DEFAULT_CACHE_TTL_SECONDS)
    fetcher = HttpFetcher(
        timeout=DEFAULT_TIMEOUT_MS // 1000,
        retries=DEFAULT_RETRIES,
        cache=cache,
        refresh_cache=False,
    )

    if args.list_providers:
        try:
            providers = discover_providers(fetcher)
        except Exception as e:
            print(f"[ERROR] Provider discovery failed: {e}", file=sys.stderr)
            sys.exit(1)
        if len(providers) < MIN_DISCOVERED_PROVIDERS:
            print(f"[ERROR] Only {len(providers)} providers found on /exams/ — page likely incomplete", file=sys.stderr)
            sys.exit(1)
        print("\n".join(providers))
        return

    if not args.provider:
        parser.error("--provider is required (unless using --list-providers)")

    signal.signal(signal.SIGTERM, _on_sigterm)

    provider = normalize_provider(args.provider)
    output_dir = Path(args.output) / provider
    output_dir.mkdir(parents=True, exist_ok=True)

    did_work = False

    if args.debug_html:
        from examtopics.matching import provider_discussion_url
        html = fetcher.fetch_html(provider_discussion_url(provider))
        debug_file = Path(f"debug_{provider}_page1.html")
        debug_file.write_text(html, encoding="utf-8")
        print(f"Saved first discussion page to {debug_file} ({len(html)} bytes)")
        return

    if not args.exam and not args.legacy:
        # Skip providers that recently returned no questions at all
        no_q_sentinel = output_dir / ".no-questions"
        if no_q_sentinel.exists():
            age = time.time() - float(no_q_sentinel.read_text().strip())
            if age < SEVEN_DAYS:
                remaining = (SEVEN_DAYS - age) / 86400
                print(f"Skipping '{provider}': no questions found {age / 86400:.1f}d ago. Retrying in {remaining:.1f}d.")
                sys.exit(2)
            else:
                no_q_sentinel.unlink()

        # Skip providers fully scraped recently — no HTTP needed
        scraped_sentinel = output_dir / ".scraped"
        if scraped_sentinel.exists():
            age = time.time() - float(scraped_sentinel.read_text().strip())
            if age < SEVEN_DAYS:
                remaining = (SEVEN_DAYS - age) / 86400
                print(f"Skipping '{provider}': fully scraped {age / 86400:.1f}d ago. Rescraping in {remaining:.1f}d.")
                sys.exit(2)

        # New single-pass: scan all discussion pages once, collect by exam slug
        did_work = _scrape_provider_single_pass(provider, fetcher, output_dir, args.commit)
        if not did_work:
            sys.exit(2)
        return

    # Legacy path: per-exam scan (used when --exam or --legacy is passed)
    if args.exam:
        exams = [args.exam]
    else:
        print(f"Auto-discovering exams for '{provider}'...")
        exams = get_exam_slugs(provider, fetcher)
        if not exams:
            print("No exams found. Skipping.")
            sys.exit(2)
        print(f"Found {len(exams)} exams: {exams}\n")

    checklog = CheckLog(output_dir, provider, args.commit)
    # New exams first, then exams with recorded links, then ones needing a full fetch.
    exams = sorted(exams, key=lambda e: (_exam_priority(output_dir / f"{e}.json"), e))
    try:
        for exam in exams:
            print(f"\n[{provider}/{exam}]")
            links = find_exam_links(provider, exam, fetcher)
            if not links:
                continue
            if _process_exam(provider, exam, links, fetcher, output_dir, checklog, args.commit):
                did_work = True
            if args.commit:
                checklog.maybe_flush()
    finally:
        checklog.flush()

    if not did_work:
        sys.exit(2)  # signal to caller: nothing new scraped


if __name__ == "__main__":
    main()
