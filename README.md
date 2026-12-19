# automation
Automation for job postings

## EIS procurement alerts (architect)

`eis_watcher.py` checks the Latvian e-procurement system (EIS, https://www.eis.gov.lv/EKEIS/Supplier)
for open procurements relevant to an architect and e-mails the new ones to `ARCHITECT_EMAIL`.
It runs in the same GitHub Actions workflow, after the job watcher.

- **What it searches:** architecture/design CPV codes (71200000, 71220000, 71221000, 71240000,
  71242000, 71400000, 71420000 …) plus keywords: *Projektēšana* (titles with *būvniecība* are
  dropped, except "būvniecības ieceres dokumentācija"), *Arhitektūra*, *Arhitekts*,
  *Būvniecības ieceres dokumentācija*, *Būvprojekta izstrāde*, *Metu konkurss*,
  *Ainavu arhitektūra*, *Lokālplānojums*, *Detālplānojums*, *Interjera projekts*.
- **What it sends:** only procurements with status "Izsludināts" whose submission deadline has
  not passed: name + EIS link, contracting authority, deadline, place, CPV, procedure, contract
  length, interested-parties meeting and the IUB notice link. Sorted by nearest deadline.
- **Memory:** sent procurements are stored in `seen_procurements.json` (committed by the
  workflow), so each procurement is e-mailed only once.
- **Tuning:** edit `ARCHITECT_CPV_CODES`, `SEARCHES` and `GLOBAL_EXCLUDE_TITLE` at the top of
  `eis_watcher.py`.
- **Secrets:** `ARCHITECT_EMAIL` (one address or several separated by commas); the SMTP secrets
  are shared with the job watcher.
- **Local test without sending:** `EIS_DRY_RUN=1 uv run --with requests --with beautifulsoup4 --with tzdata python eis_watcher.py`
  prints the digest and writes `eis_preview.html`; nothing is e-mailed or saved.
