"""
EIS (Elektronisko iepirkumu sistēma, eis.gov.lv) procurement watcher for an architect.

Each run:
  1. Opens the public e-tenders search page (https://www.eis.gov.lv/EKEIS/Supplier)
     to get a session cookie + anti-CSRF token.
  2. Runs several searches against the same JSON endpoint the web page uses:
       * by CPV codes for architecture / design services (the most precise signal),
       * by keywords ("Projektēšana", "Arhitektūra", ...).
  3. Keeps only procurements that are still open (status "Izsludināts" and the
     submission deadline has not passed), applies exclusion rules, and drops
     anything already stored in seen_procurements.json.
  4. Opens each NEW procurement's page to add details (CPV, place, procedure,
     deadlines), e-mails a digest to ARCHITECT_EMAIL and saves the state file.

Environment variables:
  SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS   same as job_watcher.py
  ARCHITECT_EMAIL                              recipient(s), comma-separated allowed
  EIS_STATE_FILE      (optional) default "seen_procurements.json"
  EIS_LOOKBACK_DAYS   (optional) how far back to search by publication date, default 120
  EIS_DRY_RUN         (optional) "1" = print the digest instead of e-mailing / saving state
"""
from __future__ import annotations

import html
import json
import os
import random
import re
import smtplib
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

# --------------------------------------------------------------------------------------
# Configuration – edit these lists to tune what the architect receives.
# --------------------------------------------------------------------------------------

STATE_FILE = Path(os.getenv("EIS_STATE_FILE", "seen_procurements.json"))
LOOKBACK_DAYS = int(os.getenv("EIS_LOOKBACK_DAYS", "120"))
# Procurements without a submission deadline in the list (mostly "Apspriede" market
# consultations / publications) are only sent if published within this many days.
NO_DEADLINE_MAX_AGE_DAYS = 45
MAX_PAGES_PER_SEARCH = 15  # 20 results per page
DRY_RUN = os.getenv("EIS_DRY_RUN", "") == "1"

RIGA_TZ = ZoneInfo("Europe/Riga")
EIS_BASE = "https://www.eis.gov.lv"
SEARCH_PAGE_URL = f"{EIS_BASE}/EKEIS/Supplier?newLang=LAT"
SEARCH_API_URL = f"{EIS_BASE}/EKEIS/supplier/searchprocurements"
CLASSIFIER_URL = f"{EIS_BASE}/EKEIS/Common/GetClassifierByParent"
VIEW_URL = EIS_BASE + "/EKEIS/Supplier/ViewProcurement/{id}"

STATUS_ANNOUNCED = 2  # "Izsludināts" (other values: 7 opened, 10 contracted, 5 terminated)
CPV_ROOT_71_ID = 21   # EIS internal id of CPV group 71000000-8

# CPV codes for architecture / design work. EIS matches the exact code only (not
# sub-codes), so every relevant code is listed. The internal EIS ids are looked up at
# run time; the numbers here are a fallback (valid as of 2026-12).
ARCHITECT_CPV_CODES: dict[str, int] = {
    "71200000-0": 9121,  # Arhitektūras un saistītie pakalpojumi
    "71210000-3": 9122,  # Konsultatīvie arhitektūras pakalpojumi
    "71220000-6": 9123,  # Arhitektūras projektēšanas pakalpojumi
    "71221000-3": 9124,  # Ēku arhitektūras pakalpojumi
    "71222000-0": 9125,  # Ārpustelpu arhitektūras pakalpojumi
    "71223000-7": 9128,  # Ēku paplašināšanas arhitektūras pakalpojumi
    "71230000-9": 9129,  # Arhitektūras projektu konkursu organizēšana
    "71240000-2": 9130,  # Arhitektūras, inženiertehniskie un plānošanas pakalpojumi
    "71241000-9": 9131,  # Priekšizpēte, konsultāciju dienests, analīze
    "71242000-6": 9132,  # Projekts un projektēšanas sagatavošana, tāmēšana
    "71245000-7": 9135,  # Apstiprināmie plāni, darba rasējumi un specifikācijas
    "71248000-8": 9138,  # Projekta un dokumentācijas uzraudzība (autoruzraudzība)
    "71250000-5": 9139,  # Arhitektūras, inženiertehniskie un mērniecības pakalpojumi
    "71251000-2": 9140,  # Arhitektūras un ēku uzmērīšanas pakalpojumi
    "71400000-2": 9266,  # Pilsētplānošanas un ainavu arhitektūras pakalpojumi
    "71410000-5": 9267,  # Pilsētplānošanas pakalpojumi
    "71420000-8": 9268,  # Ainavu arhitektūras pakalpojumi
    "71421000-5": 9269,  # Dārza ainavu pakalpojumi
}


@dataclass
class SearchSpec:
    name: str                      # shown in the e-mail as "atrasts pēc"
    keywords: str | None = None
    use_architect_cpv: bool = False
    # Regexes (lower-case title) that drop a result found by THIS search only.
    exclude_title: list[str] = field(default_factory=list)


# "būvniecība" in any word form, except "būvniecības ieceres dokumentācija" /
# "būvniecības dokumentācija", which is the legal name of the design documentation
# itself (exactly what an architect produces).
EXCLUDE_BUVNIECIBA = r"\bbūvniecīb\w*\b(?!\s+(?:iecer|dokumentācij))"

SEARCHES: list[SearchSpec] = [
    SearchSpec("CPV: arhitektūras/projektēšanas pakalpojumi", use_architect_cpv=True),
    SearchSpec("Projektēšana", keywords="Projektēšana", exclude_title=[EXCLUDE_BUVNIECIBA]),
    SearchSpec("Arhitektūra", keywords="Arhitektūra"),
    SearchSpec("Arhitekts", keywords="Arhitekts"),
    SearchSpec("Būvniecības ieceres dokumentācija", keywords="Būvniecības ieceres dokumentācija"),
    SearchSpec("Būvprojekta izstrāde", keywords="Būvprojekta izstrāde", exclude_title=[EXCLUDE_BUVNIECIBA]),
    SearchSpec("Metu konkurss", keywords="Metu konkurss"),
    SearchSpec("Ainavu arhitektūra", keywords="Ainavu arhitektūra"),
    SearchSpec("Lokālplānojums", keywords="Lokālplānojums"),
    SearchSpec("Detālplānojums", keywords="Detālplānojums"),
    SearchSpec("Interjera projekts", keywords="Interjera projekts"),
]

# Dropped regardless of which search found them (lower-case title). These are things
# that share the words but are not architectural work: power grid, rail, roads,
# water networks, land surveying, IT "architecture", and the street "Arhitektu iela".
GLOBAL_EXCLUDE_TITLE: list[str] = [
    r"\b\d+\s*kv\b", r"elektropārvad", r"apakšstacij", r"sadales punkt",
    r"meliorācij", r"dzelzceļ", r"rail baltica", r"vilcien", r"tramvaj",
    r"autoceļ", r"tiltu būvprojekt", r"ostas piestātn",
    r"notekūde", r"siltumapgādes tīkl", r"ūdensvad", r"ūdensapgādes tīkl", r"kanalizācijas tīkl",
    r"kanalizācijas kolektor", r"kolektora", r"sūkņu stacij", r"ārējā apgaismojum",
    r"sakaru torņ", r"atkritumu šķirošanas līnij", r"atkritumu šķirošanas tehnoloģ",
    r"^būvuzraudzīb", r"inženiertehniskā uzraudzība",
    r"mērniecīb", r"zemes ierīcīb", r"kadastrāl",
    r"informācijas sistēm", r"programmatūr", r"mākslīg\w* intelekt", r"\bikt\b",
    r"e-kurs", r"datu pārraid", r"mācību vadības",
    r"arhitektu iel",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "lv,en;q=0.8",
}

# --------------------------------------------------------------------------------------


@dataclass
class Procurement:
    id: int
    title: str
    organization: str
    organization_reg_no: str
    identification_number: str
    url: str
    published: str                  # YYYY-MM-DD
    deadline: str = ""              # "YYYY-MM-DD HH:MM" Riga time, may be empty
    is_publication_only: bool = False  # EIS "poster": no e-submission (often market consultation)
    found_by: list[str] = field(default_factory=list)
    # Filled from the procurement page (best effort):
    cpv_main: str = ""
    place: str = ""
    procedure: str = ""
    object_type: str = ""
    contract_duration: str = ""
    meeting_date: str = ""
    iub_link: str = ""


class EisClient:
    def __init__(self) -> None:
        self.s = requests.Session()
        self.s.headers.update(HEADERS)
        self.token: str | None = None
        self.cpv_request_id: str | None = None

    def open(self) -> None:
        resp = self._request("GET", SEARCH_PAGE_URL)
        soup = BeautifulSoup(resp.text, "html.parser")
        token_input = soup.select_one("input[name=__RequestVerificationToken]")
        if not token_input or not token_input.get("value"):
            raise RuntimeError("EIS: anti-CSRF token not found on the search page (site layout changed?)")
        self.token = token_input["value"]
        m = re.search(r"GetClassifierByParent\?classifierType=CCPC&requestId=([0-9a-f]+)", resp.text)
        self.cpv_request_id = m.group(1) if m else None

    def _request(self, method: str, url: str, max_retries: int = 3, **kw) -> requests.Response:
        for attempt in range(max_retries + 1):
            try:
                resp = self.s.request(method, url, timeout=30, **kw)
                if resp.status_code in (429, 502, 503, 504) and attempt < max_retries:
                    wait = 10 * (2 ** attempt) + random.uniform(1, 3)
                    print(f"[EIS] HTTP {resp.status_code} on {url}, retrying in {wait:.0f}s")
                    time.sleep(wait)
                    continue
                resp.raise_for_status()
                return resp
            except requests.RequestException as exc:
                if attempt >= max_retries:
                    raise
                wait = 5 * (2 ** attempt)
                print(f"[EIS] {exc!r} on {url}, retrying in {wait}s")
                time.sleep(wait)
        raise RuntimeError("unreachable")

    def _post_json(self, url: str, payload: dict) -> dict:
        resp = self._request(
            "POST",
            url,
            data=json.dumps(payload),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "X-Requested-With": "XMLHttpRequest",
                "__RequestVerificationToken": self.token or "",
                "Referer": SEARCH_PAGE_URL,
            },
        )
        data = resp.json()
        if not data.get("Success"):
            raise RuntimeError(f"EIS returned an error: {data.get('Message') or data.get('RedirectUrl')}")
        return data

    def resolve_cpv_ids(self) -> list[int]:
        """Maps ARCHITECT_CPV_CODES to EIS internal ids, falling back to the hard-coded ones."""
        fallback = list(ARCHITECT_CPV_CODES.values())
        if not self.cpv_request_id:
            return fallback
        try:
            data = self._post_json(
                f"{CLASSIFIER_URL}?classifierType=CCPC&requestId={self.cpv_request_id}",
                {"parentId": CPV_ROOT_71_ID},
            )
            by_code = {item["code"]: item["id"] for item in data.get("EventData") or []}
            ids = [by_code.get(code, fallback_id) for code, fallback_id in ARCHITECT_CPV_CODES.items()]
            missing = [c for c in ARCHITECT_CPV_CODES if c not in by_code]
            if missing:
                print(f"[EIS] CPV codes not found in classifier, using fallback ids: {missing}")
            return ids
        except Exception as exc:  # noqa: BLE001
            print(f"[EIS] CPV lookup failed ({exc!r}); using fallback ids")
            return fallback

    def search(self, *, keywords: str | None = None, cpv_ids: list[int] | None = None) -> list[dict]:
        date_from = (datetime.now(RIGA_TZ) - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%dT00:00:00")
        items: list[dict] = []
        offset = 0
        for _ in range(MAX_PAGES_PER_SEARCH):
            params = {
                "Mode": 1,
                "SearchEventCode": "SUP.810",
                "AdvancedSearch": False,
                "Keywords": keywords,
                "SearchWithoutGrammaticalCases": False,  # False = also match other word forms
                "SearchExactPhrase": False,
                "PublicationDateFrom": date_from,
                "SearchStatusId": STATUS_ANNOUNCED,
                "CpvTable": [{"Id": i} for i in (cpv_ids or [])],
                "From": offset,
            }
            payload = {
                "ListMode": 1,
                "Paging": True,
                "IsAllPublishedProcurements": False,
                "FormCode": "SUP.S01",
                "SearchParameters": params,
                "From": offset,
            }
            event = self._post_json(SEARCH_API_URL, payload).get("EventData") or {}
            page = event.get("Items") or []
            items.extend(page)
            hits = int(event.get("Hits") or 0)
            offset += 20
            if not page or offset >= hits:
                break
            time.sleep(random.uniform(0.8, 1.6))
        return items

    def enrich(self, proc: Procurement) -> None:
        """Reads extra details from the procurement's public page (best effort)."""
        try:
            resp = self._request("GET", proc.url)
        except Exception as exc:  # noqa: BLE001
            print(f"[EIS] could not open {proc.url}: {exc!r}")
            return
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        text = re.sub(r"[ \t\r]+", " ", soup.get_text("\n"))
        text = re.sub(r"\n\s*\n+", "\n", text)

        def grab(*labels: str, pattern: str | None = None) -> str:
            for label in labels:
                if pattern:
                    m = re.search(re.escape(label) + r"\s*\n?\s*" + pattern, text)
                    if m:
                        return " ".join(g.strip() for g in m.groups() if g).strip()
                    continue
                # Plain field: value on the same line, else on the next line – unless
                # that next line is itself another label (i.e. the field is empty).
                m = re.search(re.escape(label) + r"[ ]*([^\n]*)\n?([^\n]*)", text)
                if m:
                    same, nxt = m.group(1).strip(), m.group(2).strip()
                    value = same or ("" if nxt.endswith(":") else nxt)
                    return "" if value.endswith(":") else value
            return ""

        proc.cpv_main = grab("CPV galvenais kods:", "CPV main code:")
        proc.place = grab("Līguma izpildes vieta:", "Execution place:")
        proc.procedure = grab("Procedūras tips:", "Procedure / procurement:")
        proc.object_type = grab("Pamatveids:", "Object type:")
        proc.contract_duration = grab(
            "Līguma darbības termiņš:", "Performance of the contract:", pattern=r"(\d+)\s*\n?\s*([^\n]+)"
        )
        proc.meeting_date = grab(
            "Ieinteresēto personu sanāksmes datums:", "Date of meeting of interested parties:",
            pattern=r"(\d{2}\.\d{2}\.\d{4}(?: \d{2}:\d{2})?)",
        )
        proc.iub_link = grab("IUB publikācijas hipersaite:", "PMB publication hyperlink:", pattern=r"(https?://\S+)")
        deadline = grab(
            "Pieteikumu/piedāvājumu iesniegšanas termiņš:", "Applications / proposals submission deadline:",
            pattern=r"(\d{2}\.\d{2}\.\d{4} \d{2}:\d{2})",
        )
        if deadline and not proc.deadline:
            proc.deadline = datetime.strptime(deadline, "%d.%m.%Y %H:%M").strftime("%Y-%m-%d %H:%M")
        # Strip a trailing ", reģ. numurs ..." style noise and odd whitespace.
        proc.place = proc.place.replace(" (LATVIJA)", "").strip(" ,")


def to_procurement(item: dict) -> Procurement:
    # "Id" (= ProcurementIdentifier) is the procurement itself and is what the EIS web
    # page links to; "ProcurementId" is the current stage and can change over time.
    pid = int(item.get("Id") or item.get("ProcurementIdentifier") or item["ProcurementId"])
    deadline_raw = item.get("LastStagePlannedProposalSubmissionTime") or ""
    deadline = deadline_raw[:16].replace("T", " ") if deadline_raw else ""
    title = re.sub(r"\s+", " ", item.get("ProcurementTitle") or "").strip()
    return Procurement(
        id=pid,
        title=title,
        organization=(item.get("CustomerTitle") or "").strip(),
        organization_reg_no=(item.get("CustomerRegistrationNumber") or "").strip(),
        identification_number=(item.get("ProcurementIdentificationNumber") or "").strip(),
        url=VIEW_URL.format(id=pid),
        published=(item.get("ProcurementAnnouncementDate") or "")[:10],
        deadline=deadline,
        is_publication_only=bool(item.get("IsPoster")),
    )


def is_still_open(proc: Procurement, now: datetime) -> bool:
    if proc.deadline:
        deadline = datetime.strptime(proc.deadline, "%Y-%m-%d %H:%M").replace(tzinfo=RIGA_TZ)
        return deadline > now
    if proc.published:
        published = datetime.strptime(proc.published, "%Y-%m-%d").replace(tzinfo=RIGA_TZ)
        return now - published <= timedelta(days=NO_DEADLINE_MAX_AGE_DAYS)
    return True


def title_matches_any(title: str, patterns: list[str]) -> bool:
    low = title.lower()
    return any(re.search(p, low) for p in patterns)


def collect(client: EisClient) -> dict[int, Procurement]:
    found: dict[int, Procurement] = {}
    cpv_ids = client.resolve_cpv_ids()
    failures = 0
    for spec in SEARCHES:
        try:
            raw = client.search(keywords=spec.keywords, cpv_ids=cpv_ids if spec.use_architect_cpv else None)
        except Exception as exc:  # noqa: BLE001 – one failing search must not kill the rest
            print(f"[EIS] search '{spec.name}' failed: {exc!r}")
            failures += 1
            continue
        kept = 0
        for item in raw:
            proc = to_procurement(item)
            if title_matches_any(proc.title, GLOBAL_EXCLUDE_TITLE):
                continue
            if title_matches_any(proc.title, spec.exclude_title):
                continue
            existing = found.setdefault(proc.id, proc)
            if spec.name not in existing.found_by:
                existing.found_by.append(spec.name)
            kept += 1
        print(f"[EIS] '{spec.name}': {len(raw)} results, {kept} kept after exclusions")
        time.sleep(random.uniform(1.0, 2.0))
    if failures == len(SEARCHES):
        raise RuntimeError("EIS: every search failed – the site may be down or blocking the runner")
    return found


def load_state() -> dict[str, dict]:
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def save_state(state: dict[str, dict]) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def fmt_date(value: str) -> str:
    """'2027-01-07 10:00' -> '07.01.2027 10:00'; '2026-12-17' -> '17.12.2026'."""
    if not value:
        return ""
    for src, dst in (("%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M"), ("%Y-%m-%d", "%d.%m.%Y")):
        try:
            return datetime.strptime(value, src).strftime(dst)
        except ValueError:
            continue
    return value


def build_email(procs: list[Procurement]) -> tuple[str, str, str]:
    n = len(procs)
    subject = f"EIS iepirkumi arhitektam: {n} jaun{'s' if n == 1 else 'i'}"

    text_lines = [f"Jauni EIS iepirkumi ({n}), sakārtoti pēc iesniegšanas termiņa:\n"]
    rows = []
    for p in procs:
        org = p.organization + (f" (reģ. nr. {p.organization_reg_no})" if p.organization_reg_no else "")
        details = [
            ("Pasūtītājs", org),
            ("Iesniegšanas termiņš", fmt_date(p.deadline) or "nav norādīts"),
            ("Ieinteresēto personu sanāksme", p.meeting_date),
            ("Līguma izpildes vieta", p.place),
            ("CPV", p.cpv_main),
            ("Veids / procedūra", " / ".join(x for x in (p.object_type, p.procedure) if x)),
            ("Līguma termiņš", p.contract_duration),
            ("Publicēts", f"{fmt_date(p.published)} · {p.identification_number}"),
            ("Atrasts pēc", ", ".join(p.found_by)),
        ]
        if p.is_publication_only:
            details.append(("Piezīme", "Publikācija bez e-iesniegšanas EIS (bieži – apspriede ar piegādātājiem)"))

        text_lines.append(p.title)
        text_lines.append(p.url)
        for label, value in details:
            if value:
                text_lines.append(f"  {label}: {value}")
        if p.iub_link:
            text_lines.append(f"  IUB publikācija: {p.iub_link}")
        text_lines.append("")

        detail_html = "".join(
            f"<tr><td style='color:#666;padding:1px 10px 1px 0;white-space:nowrap;vertical-align:top'>"
            f"{html.escape(label)}</td><td style='padding:1px 0'>{html.escape(value)}</td></tr>"
            for label, value in details
            if value
        )
        iub = (
            f" · <a href='{html.escape(p.iub_link)}'>IUB publikācija</a>" if p.iub_link else ""
        )
        rows.append(
            "<div style='margin:0 0 18px 0;padding:10px 12px;border-left:3px solid #2b6cb0;background:#f7f9fc'>"
            f"<div style='font-size:15px;font-weight:bold;margin-bottom:4px'>"
            f"<a href='{html.escape(p.url)}'>{html.escape(p.title)}</a></div>"
            f"<table style='font-size:13px;border-collapse:collapse'>{detail_html}</table>"
            f"<div style='font-size:12px;margin-top:4px'><a href='{html.escape(p.url)}'>Atvērt EIS</a>{iub}</div>"
            "</div>"
        )

    html_body = (
        "<div style='font-family:Arial,Helvetica,sans-serif;max-width:760px'>"
        f"<h3 style='margin:0 0 12px 0'>Jauni EIS iepirkumi ({n})</h3>"
        "<p style='font-size:12px;color:#666;margin:0 0 14px 0'>Sakārtoti pēc iesniegšanas termiņa "
        "(tuvākais vispirms). Dokumenti pieejami EIS iepirkuma lapā.</p>"
        + "".join(rows)
        + "</div>"
    )
    return subject, "\n".join(text_lines), html_body


def send_email(subject: str, text_body: str, html_body: str) -> None:
    smtp_host = os.environ["SMTP_HOST"]
    smtp_port = int(os.getenv("SMTP_PORT") or "587")
    smtp_user = os.environ["SMTP_USER"]
    smtp_pass = os.environ["SMTP_PASS"]
    recipients = [a.strip() for a in os.environ["ARCHITECT_EMAIL"].split(",") if a.strip()]

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = smtp_user
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as server:
        server.starttls()
        server.login(smtp_user, smtp_pass)
        server.sendmail(smtp_user, recipients, msg.as_string())


def main() -> None:
    if not DRY_RUN and not os.getenv("ARCHITECT_EMAIL"):
        print("[EIS] ARCHITECT_EMAIL is not set; skipping EIS procurement watcher.")
        return

    state = load_state()
    client = EisClient()
    client.open()

    now = datetime.now(RIGA_TZ)
    candidates = collect(client)
    open_ones = [p for p in candidates.values() if is_still_open(p, now)]
    new = [p for p in open_ones if str(p.id) not in state]
    print(f"[EIS] candidates: {len(candidates)} | still open: {len(open_ones)} | new: {len(new)}")
    if not new:
        print("[EIS] No new procurements.")
        return

    for p in new:
        client.enrich(p)
        time.sleep(random.uniform(0.8, 1.6))
    # The detail page may have revealed a deadline that has already passed.
    new = [p for p in new if is_still_open(p, now)]
    new.sort(key=lambda p: (p.deadline or "9999", p.published))

    subject, text_body, html_body = build_email(new)
    if DRY_RUN:
        print(subject)
        print(text_body)
        Path("eis_preview.html").write_text(html_body, encoding="utf-8")
        print("[EIS] DRY RUN: e-mail not sent, state not saved (HTML preview in eis_preview.html).")
        return

    send_email(subject, text_body, html_body)
    stamp = now.strftime("%Y-%m-%d %H:%M")
    for p in new:
        record = asdict(p)
        record["first_seen"] = stamp
        state[str(p.id)] = record
    save_state(state)
    print(f"[EIS] Sent e-mail with {len(new)} new procurements and updated {STATE_FILE}.")


if __name__ == "__main__":
    main()
