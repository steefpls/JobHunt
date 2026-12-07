# JobHunt (with native Unbrowse & password manager vault)

JobHunt finds jobs across **25 job sources** (Singapore/APAC boards, startup & remote tech boards,
direct Greenhouse/Lever/Ashby company boards, and any custom careers URL learned via **Unbrowse**),
decides which ones fit you, and for each match builds a tailored application package: a Harvard-style
resume, a cover letter, a match report and a PDF copy of the posting. When you approve a package
(or turn on auto-submit), it fills in the application form for you using your local **Unbrowse**
browser and encrypted **password manager vault** (or falls back to the built-in browser and OS keyring).
Everything runs on your own computer (macOS, Linux, or Windows) in a local web page.

## Credit

This is a rebuild of **Hyde's JobHunt** (https://github.com/hydrater/jobhunt),
a Claude Code skills project. The good ideas are his: the one-job-at-a-time
hunt loop, the Harvard resume and cover-letter templates, the match report, and
the honesty rules (never invent experience, never make up answers to screening
questions, only count a job as Applied after a real confirmation screen).
The original repository has no licence file, so ask Hyde before sharing this
rebuild publicly.

## What changed from the original

| Original | This version |
|---|---|
| One reused password in plain text in `credentials.txt`, read into the AI's context | Keys and passwords live in **Windows Credential Manager**, entered on the Accounts page. The AI only sees login *names*; the app types the values itself, only into real password boxes, and only on the sites you allow. Page text that echoes a secret is blanked before the AI sees it. |
| Job-site text could steer the AI (prompt injection) | Everything from the web is fenced off as untrusted data in every prompt. The AI can act only through a small set of form-filling tools: no shell, no file access, uploads limited to this job's resume and cover letter. |
| One huge Claude Code session re-reading whole page snapshots | Plain Python code searches the boards and extracts clean posting text. Each AI call is a fresh, short request (judge, tailor, company summary, or one apply step), with token and dollar caps per job and per run, and the cost shown per job. |
| Needed Claude Code, Node and a hand-run `npm install` (and the README didn't match the package files) | No Claude Code and no Node. `setup.bat` installs everything into this folder. The AI is called over HTTP with your own key (OpenCode Go by default; OpenRouter, Anthropic or any OpenAI-compatible endpoint also work). |
| `applications.csv` edited by the AI | A SQLite tracker that only code writes, with **Export CSV** on the Dashboard. |
| Outputs scattered across folders | One folder per job, browsable from the Dashboard. |
| Auto-applied by default | **Draft mode by default**: nothing is sent until you press *Approve & apply*. |

## Install

### macOS & Linux

1. Install and start [Unbrowse](https://unbrowse.ai/#install) for direct first-party API routes, per-site sessions, and the local encrypted password manager vault (optional — JobHunt falls back automatically to its built-in browser when Unbrowse isn't running).
2. Run **`./setup.sh`** (creates `.venv`, installs dependencies + the official `unbrowse` Python SDK from `unbrowse-ai/unbrowse-core`, and installs headless Chromium for PDF rendering).
3. Run **`./run.sh`**. Your browser opens at `http://127.0.0.1:8765`.

### Windows

1. Unzip the folder anywhere (for example `Documents\JobHunt`).
2. Double-click **`setup.bat`**. It:
   - finds Python 3.11 or newer (if there is none it offers to install Python 3.12 with `winget`),
   - creates `.venv\` here and installs the exact package versions in `requirements.txt`,
   - downloads the Chromium browser JobHunt uses into `.browsers\` (about 700 MB on disk).

   You can run it again at any time; it only fixes what's missing.
3. Double-click **`run.bat`**. Your browser opens at http://127.0.0.1:8765.
   Keep the black window open while you use JobHunt and close it to stop.
   Closed the browser tab? Double-click `run.bat` again: it opens the JobHunt
   that's already running.

### Updates

`run.bat` checks GitHub each time it starts and, when there is a newer version,
copies it in before JobHunt opens. Your `data\` folder (profile, CVs, tracker,
job folders, logins), `.venv\` and `.browsers\` are never touched. When the
package list changes it reinstalls the packages too. Offline, it just starts the
version you have. To turn updates off, set the environment variable
`JOBHUNT_NO_UPDATE=1`. A copy cloned with git updates the same way.

You can see it happen in the app:

- After an update, a green **JobHunt was updated: what's new** box lists the
  changes until you press *Got it*.
- The sidebar shows the version you're on and when JobHunt last checked for updates
  (or that it couldn't, when offline).
- While JobHunt runs it checks again every few hours. When a newer version is out,
  a **Restart & update** button closes JobHunt, installs it and opens it again.
- A running JobHunt is never updated under itself: a second `run.bat` just opens it.

### The AI key

- If a file called `opencode_key.txt` sits next to `run.bat`, JobHunt moves the
  key into Windows Credential Manager the first time it starts, sets OpenCode Go
  with the `deepseek-v4.1-flash` model, and **deletes the file**. Settings then
  shows "OpenCode Go key: set", with a Replace button.
- Otherwise, paste a key on the **Accounts** page.

The key is never written to a file by JobHunt, never shown on any page, and
never sent to the AI as text.

## Using it

1. **Profile**: upload your past CVs (PDF, Word, text) and click *Build my
   profile with AI*, or type it in. Check it carefully: the AI uses only facts from here.
   Fill in the **Screening answers** too (work authorisation, notice period,
   expected salary...): forms are answered from these exactly, and a question you
   left empty sends the job to you as *Needs you*. Your expected salary is also the
   hunt's salary floor: postings that state a lower range are skipped.
   Contact details, screening answers and the profile text are saved together by one
   *Save profile* button, and JobHunt asks before you leave a page with unsaved changes.
2. **Scope**: the search words to type into job sites, words to skip outright
   (for example *intern*), and a free-text description of what you want and what
   to avoid. A guide next to the box says what helps the AI decide; press
   *Draft from my profile* to have the AI write a first version from your Profile,
   then check it.
3. **Accounts**: click a site to open JobHunt's browser and log in yourself
   (Singpass, 2FA and captchas are fine, because it is you doing it). When you close
   the window, JobHunt checks each site and shows **Logged in** or **Not logged in**
   next to it (*Check again* re-checks; the sign-in can expire). Optionally
   save application-site logins (Workday and similar) with the sites each one may
   be used on (required). There is no Google login on purpose: the browser that
   fills in forms should not be signed in to your email.
4. **Hunt**: pick how many jobs and which sites, then *Start*. Until your AI key,
   Profile and Scope are done, Start is greyed out and the page lists what's missing.
   The first hunt has the **Practice board** ticked: it is a fake job board and application
   site built into the app. After a practice hunt, JobStreet and LinkedIn are ticked;
   once you pick sites yourself, your choice is kept. The estimate shows tokens, cost and expected speed before you start.
   When a hunt finishes, the Hunt page says what it found and how many packages are
   waiting for your approval (the browser tab shows that number too).
   **Build from a link** (below the hunt) builds the package for one job you found yourself: paste its
   JobStreet, LinkedIn, MyCareersFuture or Indeed link, or a company careers page. It runs the hunt's fit check
   (the match report says how well it fits, and builds it even when it says it doesn't), then the usual package,
   company summary and market pay, and opens the job when it's done. A page behind a login or a robot check: paste
   the job's text with its company and title instead, and no page is loaded. Indeed shows a job's own page only
   when you're logged in to Indeed on Accounts. A job you already have is opened, not built twice.
5. **Dashboard**: every package, with the ones waiting for your approval at the top,
   each with a one-line note on the company (what it does, where, how big).
   Open one to see the company summary first, preview the PDFs and match report, approve it, open its folder, or set
   Interview / Offer / Rejected. A job in Offer has **Accepted** and **Turned it down**, and a box for the pay,
   start date and answer-by date. A job marked **Needs you** says why JobHunt stopped,
   links to the fix (a missing screening answer, a login, a cap) and, where it can,
   offers *Try again*. The Notes box is yours; what JobHunt did is listed under it.
   **Make Word copies** (under Files) saves the resume and cover letter as `.docx` for sending or editing
   yourself (no AI). JobHunt itself always sends the PDFs; changes made in Word don't reach them, and Word may
   break lines or pages a little differently, so check a copy before you send it.

### Job folder layout

```
data\jobs\2026-10-13_Lumen-Analytics_Backend-Software-Engineer-Python\
    posting.pdf            the posting as captured
    resume.pdf             tailored resume      (resume.html = editable source)
    cover_letter.pdf       tailored cover letter (cover_letter.html)
    match_report.md        requirement-by-requirement audit, gaps, score
    company.md             the company summary and the pages it came from
    apply_confirmation.pdf only after a confirmed submission
    resume.docx, cover_letter.docx   Word copies, only when you press Make Word copies
```

Edit `resume.html` or `cover_letter.html` in Notepad, then press *Rebuild PDFs*
on the job page.

Everything personal (profile, CVs, tracker, job folders, browser profile) is in
`data\`. Back that folder up to keep your history.

### Sites

| Site | How | Status |
|---|---|---|
| Practice board | built in | fully tested |
| MyCareersFuture | public job-search API | search tested live (Oct 2026). Applying needs Singpass, so these jobs are handed to you. |
| JobStreet | reads pages in the browser | search, postings and salaries tested live (Oct 2026). A search card whose pay tops out below your expected salary is skipped without opening it. |
| LinkedIn | public guest job pages | search and postings tested live without logging in (Oct 2026). LinkedIn often answers "too many requests" (HTTP 429): the hunt waits 45 seconds and tries once more. If LinkedIn shows a sign-in wall, the hunt skips it for that run. |
| Indeed | reads the search page via Unbrowse (or minimized browser fallback) | search, descriptions and route-first fetch supported. Logged out you get page 1 (15 newest jobs) per keyword; importing your Indeed session on Connections allows more pages. |
| Glints, NodeFlair, FastJobs, foundit, eFinancialCareers, Glassdoor, Careers@Gov | Unbrowse first-party route learning + structured HTML/JSON fallback | SG & APAC boards (Glints parses embedded `__NEXT_DATA__` directly; JS/bot-gated boards auto-learn via Unbrowse). |
| Wellfound, YC Work at a Startup | Unbrowse route learning + HTML fallback | Startup boards with equity & salary ranges. |
| HN Who is Hiring, Remotive, RemoteOK, Himalayas, Jobicy, We Work Remotely, Arbeitnow | Open JSON/RSS feeds + Unbrowse route replay | Fast structured remote, startup & visa-sponsored tech feeds. |
| Greenhouse, Lever, Ashby | Direct company ATS JSON APIs + Unbrowse | Configurable company slug watchlists on **Preferences → Direct company ATS boards**. |
| Custom job boards (`unbrowse_custom`) | Unbrowse route learning | Add any public job board or careers search URL template (`{query}`, `{location}`) on **Preferences**. |

### Password manager vault (Unbrowse)

On **Connections → Password manager vault**, JobHunt wires directly into your local encrypted Unbrowse vault (plus bridged macOS Login Keychain logins when running on macOS):

- **Zero plaintext in agent code or prompts:** applications use opaque references (`vault:<site>:<account>`, `vault:code:<site>:<account>` for TOTP 2-step codes, `vault:new:<site>:<account>` for unique generated passwords on sign-up when *Allow creating new accounts* is enabled, and `vault:ask:<site>:<account>`). `vault_reveal` is blocked by code.
- **Fail-closed domain scoping:** every vault reference is checked against the active page's registrable domain, blocked mailbox/local hosts, per-site blocklist policy (`vault_policy.blocked_sites`), and input field type before sending to the node. Control-plane invariants are modeled in `spec/app/unbrowse_vault_apply.qnt`.
- **CSV import & migration:** upload or paste CSV exports from **1Password, Bitwarden, Apple Passwords, Chrome, Edge, Firefox, LastPass, or Dashlane**, or copy existing legacy OS-keyring logins into the vault in one click.
- **One-click per-site session import:** import cookies for one job board at a time from your real browser without sweeping unrelated websites, or sign in inside the Unbrowse window (`ask_owner`). Human checks and CAPTCHAs are always handed to you — never bypassed.

Pacing: 4–9 seconds between page loads and at most 15 applications per hour
per site by default (Settings).

### Company summaries

Every package starts with a short summary of the company at the top of its job page:
what it does, its industry, where the job is, where the company's office is, where
it is headquartered, how big it is, how it is registered, and anything notable. It
is about the company, written from pages about the company first, and only from
pages JobHunt read:

- **Singapore's company registry** (ACRA's open data on data.gov.sg, no login or
  key): registered name, UEN, status, registered office address, registered business
  activity and the date it was registered. The employer's name is looked up exactly,
  in all its spellings (Pte. Ltd., Pte Ltd, Private Limited...); when no single
  registered company has that very name, the summary says so instead of picking one.
- the job board's own company record, where it can be read without logging in:
  MyCareersFuture's job record (company description, registered business, staff
  count, workplace address) and JobStreet's company page (website, size, address,
  overview). LinkedIn's company pages need a login and Indeed's sit behind its human
  check, so they are never read;
- the company's own website (its home page and its contact or about page): the one
  the board or the posting names, the one Wikipedia names, or else the first result
  of **one web search** (DuckDuckGo) whose address carries the company's name, or
  finally the company's name with .com.sg, .sg or .com. A site found by search or by
  name must name the company and Singapore (or its registered postal code or UEN),
  and is marked "check it is theirs". Websites open in a separate browser with none
  of your logins, and a website that tries to send JobHunt to your own PC or home
  network is not read;
- **Wikipedia**, for larger companies: only an article that is clearly this company,
  or the group a regional company belongs to ("Applied Materials South East Asia Pte
  Ltd" reads the article on Applied Materials, marked as its group).
- the posting itself. *What they do* comes from the posting only when no page about
  the company described it, and then says **From the job posting**.

**Recruiter postings.** When an agency posts for a client it doesn't name, the summary
says so honestly: **Posted by** the agency, with facts about the agency itself (from
the registry and its website), and **Hiring for: unnamed client**, with what the
posting says about the client, marked as from the posting. The client is never
described as the agency.

**Where the job is** is the job board's own location field (for example "Kent Ridge,
Singapore"), credited to the posting.

The AI must quote the exact words behind every fact, and JobHunt checks each quote
against the page it names: a fact whose quote, numbers or place names aren't on that
page is left out, so anything the pages don't say shows as **Not found**. A
headquarters or size must also be called that on the page ("Headquartered in ...",
"Company size: ..."), so a job's location can't pass for the headquarters. The sources
are listed under the summary (point at a source mark to see the quoted words).

It costs one small AI call per package on the filter model (counted in the job's AI
use and in the hunt estimate; about $0.0004 a lookup with the default model), a few
calls to the registry, the search and Wikipedia, and two to five page loads, paced like
the hunt. A page or search with a robot check or a sign-in wall is skipped, never
worked around (a search that shows one is left alone for the rest of the hunt). A
lookup that fails never holds up or fails the package: the job page says what went
wrong, and **Look up this company** (or **Refresh**) on the job page tries again. A
refresh that could read fewer pages than last time (one was blocked, say) keeps the
fuller summary. Press **Refresh** on an older package to redo its summary with the new
sources.

## Safety rules the app enforces

- Draft mode by default; auto-submit asks for confirmation.
- A job is marked **Applied** only when the AI quotes a confirmation message that
  the code then finds on the page. Anything else becomes **Needs you** with the link.
- Screening questions are answered by code rules, not AI judgement: if a form asks
  about work authorisation, sponsorship, notice period, salary, years of experience
  or relocation and your Profile has no saved answer for it, the run stops as
  **Needs you**.
- The applying browser can't open JobHunt's own pages, other local addresses or
  webmail, and the AI's "go to address" tool only reaches the site the application
  is on. Saved passwords are typed only on the sites listed for that login.
- The browser's own password manager and autofill are off, so nothing typed into a
  form is saved by the browser.
- Marketing and "share my data" boxes are never ticked.
- A cheap code check warns in the match report if the resume names an employer or
  school that isn't in your profile.
- The web page only answers on 127.0.0.1, accepts form posts only from its own
  address and port, and runs under a strict Content-Security-Policy (no inline
  scripts), so text from a job posting can't act on the page.

## For developers

```
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest
```

Every copy updates itself from `main` when `run.bat` starts it, git clones too,
so in a clone you're changing, set `JOBHUNT_NO_UPDATE=1` or an update will copy
`main` over your work. Everything pushed to `main` reaches users at their next start.

The tests swap Credential Manager for an in-memory keyring and the AI for a
scripted fake, serve the practice board locally, and run a full draft hunt plus
Approve & apply in headless Chromium. They check that no secret value reaches a
prompt, a log line, the tracker or any file.

Code map (`jobhunt\`): `sites.py` and `extract.py` (crawling), `company.py` and `company_sources.py` (company summaries; `ssic.tsv` is the registry's industry codes, from the Department of Statistics), `prompts.py` (every
prompt), `llm.py` (HTTP client and spending caps), `hunt.py` (the hunt loop and
background runner), `applyagent.py` (form filling), `render.py` and `documents\`
(templates), `db.py` (tracker), `secrets_store.py` and `first_run.py` (keys),
`login_browser.py` and `login_check.py` (job-site logins and whether they worked),
`updates.py` (version, update notices and Restart & update; the updating itself is
`update.py` next to `run.bat`), `web\` (UI), `demo_board.py` (practice site),
`achievements.py` and `web\static\eggs.js` (a surprise for the user: please don't spoil it).
