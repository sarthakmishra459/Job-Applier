# Autonomous Overnight Job Application Engine

This private-repository workflow polls official Greenhouse, Lever, and Ashby public ATS feeds, ranks openings against your skills/profile, tailors a resume with Groq using the committed `AI_Resume.pdf` as the canonical source, compiles it with Typst, fills supported ATS forms with Playwright, and records outcomes in SQLite.

## Setup

1. Copy `profile_truth.example.json` to `profile_truth.json` and replace the example data. Keep the real profile out of git.
2. Install Python dependencies, Playwright Chromium, and Typst.
3. Create a local `.env` file for secrets such as `GROQ_API_KEY`. It is git-ignored and loaded automatically by `engine.py`. For GitHub Actions, use repository secrets instead.
4. Set `GROQ_API_KEY`, `PROFILE_TRUTH` (JSON), and `JOB_SOURCES` (JSON). Example:

   `[{"kind":"greenhouse","token":"acme","company":"Acme"},{"kind":"lever","token":"acme","company":"Acme"},{"kind":"ashby","token":"acme","company":"Acme"}]`

   The token is the board slug in the ATS URL. Add `preferences.target_titles` to your profile to override the default engineering title set.
5. Run `RUN_ONCE=1 python engine.py` to test discovery once, or omit `RUN_ONCE` for a continuously scanning worker. Set `MATCH_THRESHOLD` (default `0.45`), `SCAN_INTERVAL_SECONDS` (default `900`), and `MAX_ATTEMPTS` (default `2`) as needed.
6. Configure the same values as GitHub Actions secrets for scheduled runs. For a scan that reacts within minutes, use a long-lived worker (self-hosted runner, VM, or container); scheduled GitHub Actions is not an instant event stream.

`BASE_RESUME_PATH` optionally overrides the base resume path; it defaults to `AI_Resume.docx` and supports `.docx` or `.pdf`. The editable DOCX is read for resume-grounded tailoring, while the generated output is rendered from `template.typ` so projects, education, achievements, and JD-specific skills remain editable.

For broad discovery, set `JOBSPY_ENABLED=1`. JobSpy searches supported public job boards concurrently and feeds normalized results into the existing matcher and application flow. The default set is Indeed and Naukri; LinkedIn, Glassdoor, and ZipRecruiter commonly return 403/429 responses from GitHub-hosted runners and are not enabled by default. Optional settings are `JOBSPY_SITES`, `JOBSPY_LOCATIONS`, `JOBSPY_RESULTS`, and `JOBSPY_HOURS_OLD`; see `.env.example`. Use `JOB_SOURCES` instead when you want to poll known Greenhouse, Lever, or Ashby boards directly. JobSpy is a discovery adapter only; it does not bypass logins, CAPTCHAs, rate limits, or private application portals.

The current profile is configured for full-time roles only: India roles may be onsite, hybrid, or remote; foreign roles are accepted only when remote, so no foreign work visa is claimed. `JOB_SOURCES` should contain the public Greenhouse, Lever, and Ashby boards to scan; there is no universal public API covering every job board.

### No-login job discovery

Do not use `my.greenhouse.io/dashboard` for discovery. That is a candidate dashboard and requires an account session. The engine reads published public ATS feeds instead:

- Greenhouse: `https://boards-api.greenhouse.io/v1/boards/<board-token>/jobs?content=true`
- Lever: `https://api.lever.co/v0/postings/<company-slug>?mode=json`
- Ashby: `https://api.ashbyhq.com/posting-api/job-board/<job-board-name>`

These feeds expose public job postings without logging in. Applications are opened at the public posting URL. If a company requires login, CAPTCHA, or a private portal, the engine records the job as blocked rather than bypassing that protection. Lever documents its Postings API as publicly accessible, and Ashby documents its public job-posting API. See the official [Lever Postings API](https://hire.lever.co/developer/support) and [Ashby public job posting API](https://developers.ashbyhq.com/docs/public-job-posting-api).

The engine deduplicates by URL, retries failed applications up to `MAX_ATTEMPTS`, and stores outcomes in `applications.db`. `RUN_ONCE=1` is the safest smoke test before enabling unattended submissions.

### Gemini fallback

Set `GEMINI_API_KEY` locally in `.env` and add a repository secret with the same name for GitHub Actions. Groq is tried first; Gemini `gemini-2.5-flash-lite` is used automatically when Groq is unavailable, rate-limited, quota-exhausted, or returns an unusable response. Google’s free tier has model and quota limits, so it is a fallback rather than an unlimited provider. Do not put either API key in workflow YAML or commit them.

### Groq connection troubleshooting

The engine performs a Groq preflight before opening application pages. `API reachable and key accepted` means the runner can reach Groq and the repository secret is valid. HTTP 401 means the `GROQ_API_KEY` Actions secret is missing, expired, or revoked; replace it in **Settings → Secrets and variables → Actions → Repository secrets**. A network error means the runner cannot reach `api.groq.com`, so retry from a fresh workflow run or use a self-hosted runner/network that permits outbound HTTPS. Never paste the key into workflow YAML or logs.
