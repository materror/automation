from __future__ import annotations

import hashlib
import json
import os
import re
import smtplib
import time
import random
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Iterable
from urllib.parse import quote_plus

import requests
from bs4 import BeautifulSoup

STATE_FILE = Path(os.getenv("STATE_FILE", "seen_jobs.json"))

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,lv;q=0.8",
}

POSITIVE_KEYWORDS = [
    r"\bai\b",
    r"\bagentic\b",
    r"\bagents?\b",
    r"\bllm(s)?\b",
    r"\brag\b",
    r"\bmcp\b",
    r"\bmodel context protocol\b",
    r"\bgenerative ai\b",
    r"\bgenai\b",
    r"\bprompt\b",
    r"\bembeddings?\b",
    r"\bvector\b",
    r"\bwhisper\b",
    r"\bnlp\b",
    r"\bmachine learning\b",
    r"\bml\b",
    r"\bdata scien\w*\b",
    r"\bdatu zin\w*\b",
    r"\bdata engineer\w*\b",
    r"\bmlops\b",
    r"\bai platform\b",
    r"\bplatform engineer\w*\b",
    r"\bdevops\b",
    r"\bautomation\b",
    r"\bautomatiz\w*\b",
    r"\bsoftware engineer\w*\b",
    r"\bsoftware developer\w*\b",
    r"\bbackend\b",
    r"\bfull.?stack\b",
    r"\bpython\b",
    r"\bgolang\b",
    r"\b\bgo\b\b",
    r"\bfastapi\b",
    r"\bprogramm\w*\b",
    r"\bizstrādāt\w*\b",
    r"\bdeveloper\b",
    r"\bresearch engineer\b",
]

NEGATIVE_KEYWORDS = [
    r"\baccountant\b",
    r"\bgrāmatved\w*\b",
    r"\bpayroll\b",
    r"\btelemarketing\b",
    r"\bcall center\b",
    r"\bcashier\b",
    r"\bkasier\w*\b",
    r"\bwarehouse\b",
    r"\bnoliktav\w*\b",
    r"\bdriver\b",
    r"\bšofer\w*\b",
    r"\bcook\b",
    r"\bpavār\w*\b",
    r"\bcleaner\b",
    r"\bapkop\w*\b",
    r"\bnurse\b",
    r"\bmās\w*\b",
]

LOCATION_ALLOW_PATTERNS = [
    r"\brīga\b",
    r"\briga\b",
    r"\battālināt\w*\b",
    r"\bremote\b",
    r"\bhibrīd\w*\b",
    r"\bhybrid\b",
    r"\blatvij\w*\b",
]

SEARCH_QUERIES = [
    "AI engineer",
    "agentic AI",
    "LLM engineer",
    "machine learning",
    "data scientist",
    "Python developer",
    "Go developer",
    "software engineer",
    "AI platform",
]


@dataclass
class JobListing:
    source: str
    title: str
    company: str
    location: str
    url: str
    salary: str = ""

    @property
    def uid(self) -> str:
        raw = f"{self.source}|{self.url.strip()}|{self.title.strip().lower()}|{self.company.strip().lower()}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def matches_keywords(text: str) -> bool:
    low = text.lower()
    if any(re.search(pat, low) for pat in NEGATIVE_KEYWORDS):
        return False
    return any(re.search(pat, low) for pat in POSITIVE_KEYWORDS)


def matches_location(location: str, full_text: str) -> bool:
    combined = f"{location} {full_text}".lower()
    return any(re.search(pat, combined) for pat in LOCATION_ALLOW_PATTERNS)


def parse_retry_after(header_value: str) -> float | None:
    """Parses Retry-After header value which can be seconds (e.g. '30') or an HTTP-date."""
    if not header_value:
        return None
    header_value = header_value.strip()
    if header_value.isdigit():
        return float(header_value)
    try:
        target_dt = parsedate_to_datetime(header_value)
        now = datetime.now(timezone.utc)
        delta = (target_dt - now).total_seconds()
        return max(0.0, delta)
    except Exception:
        return None


def fetch_html(url: str, timeout: int = 20, max_retries: int = 3) -> str | None:
    for attempt in range(max_retries + 1):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=timeout)
            
            if resp.status_code == 429:
                if attempt < max_retries:
                    retry_after = (
                        resp.headers.get("Retry-After")
                        or resp.headers.get("retry-after")
                        or resp.headers.get("X-RateLimit-Reset")
                    )
                    parsed_wait = parse_retry_after(retry_after) if retry_after else None
                    
                    if parsed_wait is not None:
                        sleep_time = parsed_wait + random.uniform(0.5, 2.5)
                        print(f"[INFO] 429 Rate limited on {url}. Server requested Retry-After: {retry_after}. Sleeping {sleep_time:.2f}s (Attempt {attempt + 1}/{max_retries})")
                    else:
                        sleep_time = (15 * (2**attempt)) + random.uniform(1.0, 4.0)
                        print(f"[WARN] 429 Rate limited on {url} (no Retry-After header). Backing off for {sleep_time:.2f}s (Attempt {attempt + 1}/{max_retries})")
                    
                    time.sleep(sleep_time)
                    continue

            resp.raise_for_status()
            return resp.text

        except requests.RequestException as exc:
            if attempt < max_retries and getattr(exc.response, "status_code", None) == 429:
                continue
            print(f"[WARN] Failed fetching {url}: {exc}")
            return None

    return None


def scrape_cv_lv() -> list[JobListing]:
    """Scrapes recent/Riga/remote listings from CV.lv."""
    urls = [
        "https://www.cv.lv/lv/search-landing/newest-jobs",
        "https://www.cv.lv/lv/search-landing/darbs-riga",
        "https://www.cv.lv/lv/search-landing/darbs-attalinati",
    ]
    jobs: list[JobListing] = []
    seen_hrefs: set[str] = set()

    for page_url in urls:
        html = fetch_html(page_url)
        if not html:
            continue
        soup = BeautifulSoup(html, "html.parser")

        for link in soup.select("a[href*='/lv/vacancy/'], a[href*='/en/vacancy/'], a[href*='/vacancy/']"):
            href = link.get("href", "").strip()
            if not href:
                continue
            full_url = href if href.startswith("http") else f"https://www.cv.lv{href}"
            if full_url in seen_hrefs:
                continue
            seen_hrefs.add(full_url)

            card = link.find_parent(["article", "li", "div"])
            card_text = card.get_text(" ", strip=True) if card else link.get_text(" ", strip=True)
            title = link.get_text(" ", strip=True)
            if len(title) < 3:
                continue

            jobs.append(
                JobListing(
                    source="CV.lv",
                    title=title,
                    company="",
                    location="Rīga / Remote / Hybrid",
                    url=full_url,
                    salary="",
                )
            )
            if not matches_keywords(f"{title} {card_text}") or not matches_location("Rīga", f"{title} {card_text}"):
                jobs.pop()
        time.sleep(1.0)

    return jobs


def scrape_cvmarket_lv() -> list[JobListing]:
    """Scrapes Riga job listings from CVMarket.lv."""
    urls = [
        "https://www.cvmarket.lv/darbs-riga",
        "https://www.cvmarket.lv/darba-piedavajumi",
    ]
    jobs: list[JobListing] = []
    seen_hrefs: set[str] = set()

    for page_url in urls:
        html = fetch_html(page_url)
        if not html:
            continue
        soup = BeautifulSoup(html, "html.parser")

        for link in soup.select("a[href*='/job-offer/'], a[href*='/darba-piedavajums/'], a[href*='cvmarket.lv']"):
            href = link.get("href", "").strip()
            title = link.get_text(" ", strip=True)
            if not href or len(title) < 4:
                continue
            if any(skip in href.lower() for skip in ["/par-cv-market", "/darba-devējiem", "/kontakti", "facebook", "linkedin"]):
                continue

            full_url = href if href.startswith("http") else f"https://www.cvmarket.lv{href}"
            if full_url in seen_hrefs:
                continue
            seen_hrefs.add(full_url)

            card = link.find_parent(["article", "li", "tr", "div"])
            card_text = card.get_text(" ", strip=True) if card else title

            if matches_keywords(f"{title} {card_text}") and matches_location("Rīga", f"{title} {card_text}"):
                jobs.append(
                    JobListing(
                        source="CVMarket.lv",
                        title=title,
                        company="",
                        location="Rīga / Remote / Hybrid",
                        url=full_url,
                    )
                )
        time.sleep(1.0)

    return jobs


def scrape_linkedin_public() -> list[JobListing]:
    """
    Queries LinkedIn's public guest jobs search endpoint for Riga, Latvia.
    Note: LinkedIn may throttle or return empty results from cloud/CI IPs.
    """
    jobs: list[JobListing] = []
    seen_urls: set[str] = set()

    for query in SEARCH_QUERIES:
        url = (
            "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
            f"?keywords={quote_plus(query)}&location={quote_plus('Riga, Latvia')}&start=0"
        )
        html = fetch_html(url)
        if not html:
            continue

        soup = BeautifulSoup(html, "html.parser")
        for card in soup.select("li"):
            title_el = card.select_one("h3.base-search-card__title")
            company_el = card.select_one("h4.base-search-card__subtitle")
            loc_el = card.select_one("span.job-search-card__location")
            link_el = card.select_one("a.base-card__full-link")

            if not title_el or not link_el:
                continue

            title = title_el.get_text(" ", strip=True)
            company = company_el.get_text(" ", strip=True) if company_el else "Unknown"
            location = loc_el.get_text(" ", strip=True) if loc_el else "Riga, Latvia"
            job_url = link_el.get("href", "").split("?")[0].strip()

            if not job_url or job_url in seen_urls:
                continue
            seen_urls.add(job_url)

            if matches_keywords(f"{title} {company}") and matches_location(location, title):
                jobs.append(
                    JobListing(
                        source="LinkedIn",
                        title=title,
                        company=company,
                        location=location,
                        url=job_url,
                    )
                )
        time.sleep(random.uniform(4.0, 7.0))

    return jobs


def load_seen_jobs() -> dict[str, dict]:
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def save_seen_jobs(seen: dict[str, dict]) -> None:
    STATE_FILE.write_text(
        json.dumps(seen, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def send_email_digest(new_jobs: list[JobListing]) -> None:
    smtp_host = os.environ["SMTP_HOST"]
    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    smtp_user = os.environ["SMTP_USER"]
    smtp_pass = os.environ["SMTP_PASS"]
    email_to = os.environ["EMAIL_TO"]

    subject = f"Riga AI / Tech / Data Job Alert: {len(new_jobs)} new match(es)"

    text_lines = [f"Found {len(new_jobs)} new matching job(s):\n"]
    html_items = []

    for job in new_jobs:
        company_part = f" — {job.company}" if job.company else ""
        text_lines.append(f"[{job.source}] {job.title}{company_part} ({job.location})\n{job.url}\n")
        html_items.append(
            f"<li><strong>[{job.source}]</strong> "
            f"<a href='{job.url}'>{job.title}</a>"
            f"{f' — <em>{job.company}</em>' if job.company else ''} "
            f"<span>({job.location})</span></li>"
        )

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = smtp_user
    msg["To"] = email_to

    msg.attach(MIMEText("\n".join(text_lines), "plain", "utf-8"))
    msg.attach(
        MIMEText(
            f"<h3>New Riga AI / Tech / Data Jobs ({len(new_jobs)})</h3><ul>{''.join(html_items)}</ul>",
            "html",
            "utf-8",
        )
    )

    with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
        server.starttls()
        server.login(smtp_user, smtp_pass)
        server.sendmail(smtp_user, [email_to], msg.as_string())


def main() -> None:
    seen = load_seen_jobs()
    all_candidates: list[JobListing] = []
    all_candidates.extend(scrape_cv_lv())
    all_candidates.extend(scrape_cvmarket_lv())
    all_candidates.extend(scrape_linkedin_public())

    unique_by_uid: dict[str, JobListing] = {}
    for job in all_candidates:
        unique_by_uid[job.uid] = job

    new_jobs = [job for uid, job in unique_by_uid.items() if uid not in seen]

    print(f"Total matching candidates this run: {len(unique_by_uid)} | New: {len(new_jobs)}")

    if new_jobs:
        send_email_digest(new_jobs)
        for job in new_jobs:
            seen[job.uid] = asdict(job)
        save_seen_jobs(seen)
        print(f"Sent email with {len(new_jobs)} new jobs and updated {STATE_FILE}.")
    else:
        print("No new matching jobs found.")


if __name__ == "__main__":
    main()
