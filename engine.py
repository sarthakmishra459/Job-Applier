"""Overnight ATS application engine.

Secrets and profile data are loaded only when the pipeline is run, so this module
can be imported for validation and unit testing without external configuration.
"""
from __future__ import annotations

import json
import hashlib
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from groq import Groq
from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError, sync_playwright
import requests
from dotenv import load_dotenv
from pypdf import PdfReader
from docx import Document

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
# Keep model selection configurable because Groq retires model IDs over time.
# These are current GPT-OSS defaults; override them in .env/Actions if needed.
MODEL_RESUME = os.environ.get("GROQ_RESUME_MODEL", "openai/gpt-oss-20b")
MODEL_REASONING = os.environ.get("GROQ_REASONING_MODEL", "openai/gpt-oss-120b")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
DISCOVERY_TIMEOUT = 30


def env_json(name: str, default: Any) -> Any:
    raw = os.environ.get(name)
    return json.loads(raw) if raw else default


def normalize_job(job: dict[str, Any], source: str) -> dict[str, Any]:
    """Convert Greenhouse, Lever, and Ashby records to one internal shape."""
    if source == "greenhouse":
        return {"url": job.get("absolute_url", ""), "company": job.get("company_name", ""),
                "title": job.get("title", ""), "location": (job.get("location") or {}).get("name", ""),
                "description": job.get("content", ""), "job_type": job.get("metadata", ""), "published_at": job.get("updated_at", "")}
    if source == "lever":
        categories = job.get("categories") or {}
        return {"url": job.get("hostedUrl", ""), "company": job.get("categories", {}).get("team", ""),
                "title": job.get("text", ""), "location": categories.get("location", ""),
                "description": job.get("descriptionPlain", "") + "\n" + job.get("additionalPlain", ""),
                "job_type": categories.get("commitment", ""),
                "published_at": job.get("createdAt", "")}
    return {"url": job.get("jobUrl", "") or job.get("applyUrl", ""), "company": "",
            "title": job.get("title", ""), "location": (job.get("location") or {}).get("name", "") if isinstance(job.get("location"), dict) else job.get("location", ""),
            "description": job.get("descriptionPlain", "") or job.get("description", ""),
            "job_type": job.get("employmentType", "") or job.get("employment_type", ""),
            "published_at": job.get("publishedAt", "")}


def canonical_job_url(url: str) -> str:
    """Use one stable DB identity for a posting despite tracking parameters."""
    parts = urlsplit(str(url).strip())
    if not parts.scheme or not parts.netloc:
        return str(url).strip()
    tracking_prefixes = ("utm_", "ref", "source", "jobsite", "job_site", "gh_src")
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
             if not (key.lower().startswith(tracking_prefixes) or key.lower() in {"fbclid", "gclid"})]
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), urlencode(query), ""))


def find_prior_application(conn: sqlite3.Connection, url: str) -> tuple[Any, ...] | None:
    """Find exact or legacy non-canonical records already in the SQLite ledger."""
    prior = conn.execute(
        "SELECT status, attempts, job_url FROM applied_jobs WHERE job_url = ?",
        (url,),
    ).fetchone()
    if prior:
        return prior
    identity = canonical_job_url(url)
    for candidate in conn.execute("SELECT status, attempts, job_url FROM applied_jobs"):
        if canonical_job_url(candidate[2]) == identity:
            return candidate
    return None


def submission_confirmed(page: Page, before_url: str) -> bool:
    """Require an ATS confirmation signal before recording SUCCESS."""
    try:
        page.wait_for_timeout(2500)
        body = page.locator("body").inner_text(timeout=5000).lower()
    except Exception:
        body = ""
    confirmation_markers = (
        "application submitted", "application has been submitted",
        "thank you for applying", "thank you for your application",
        "we received your application", "we've received your application",
        "successfully applied", "your application was sent",
        "application confirmation", "application received",
    )
    if any(marker in body for marker in confirmation_markers):
        return True
    current_url = page.url.lower()
    return current_url != before_url.lower() and any(
        marker in current_url for marker in ("confirmation", "submitted", "thank-you", "thankyou", "success")
    )


def detect_application_blocker(page: Page) -> str | None:
    """Detect anti-bot/challenge pages before treating a click as an application."""
    try:
        body = page.locator("body").inner_text(timeout=5000).lower()
    except Exception:
        body = ""
    markers = (
        ("cloudflare challenge", "Cloudflare challenge"),
        ("verify you are human", "human verification"),
        ("checking your browser", "browser verification"),
        ("challenge-platform", "Cloudflare challenge"),
        ("cf-chl-", "Cloudflare challenge"),
        ("captcha", "CAPTCHA"),
        ("hcaptcha", "hCaptcha"),
        ("recaptcha", "reCAPTCHA"),
        ("access denied", "access denied"),
    )
    for marker, label in markers:
        if marker in body:
            return label
    for selector in (
        "iframe[src*='challenges.cloudflare.com']",
        "iframe[src*='recaptcha']",
        "iframe[src*='hcaptcha']",
        "#challenge-running",
        "#cf-chl-widget",
        ".cf-turnstile",
    ):
        try:
            if page.locator(selector).count() and page.locator(selector).first.is_visible():
                return "anti-bot challenge"
        except Exception:
            continue
    return None


def save_application_evidence(page: Page, url: str, status: str) -> Path | None:
    """Save a private-run evidence screenshot for success and blocked outcomes."""
    try:
        evidence_dir = ROOT / os.environ.get("EVIDENCE_DIR", "evidence")
        evidence_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        path = evidence_dir / f"{status.lower()}_{digest}.png"
        page.screenshot(path=str(path), full_page=True, timeout=15000)
        return path
    except Exception as exc:
        print(f"[WARN] Could not save application evidence: {exc}", file=sys.stderr)
        return None


def discover_jobs(sources: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Poll the official public ATS feeds configured in JOB_SOURCES."""
    found: list[dict[str, Any]] = []
    session = requests.Session()
    session.headers.update({"User-Agent": "job-applier/1.0 (ATS feed reader)"})
    for source in sources:
        kind = source["kind"].lower()
        token = source.get("token") or source.get("board") or source.get("site")
        if not token:
            print(f"[WARN] Missing board token in source: {source}", file=sys.stderr); continue
        if kind == "greenhouse":
            endpoint = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"
        elif kind == "lever":
            endpoint = f"https://api.lever.co/v0/postings/{token}?mode=json"
        elif kind == "ashby":
            endpoint = f"https://api.ashbyhq.com/posting-api/job-board/{token}"
        else:
            print(f"[WARN] Unsupported source kind: {kind}", file=sys.stderr); continue
        try:
            response = session.get(endpoint, timeout=DISCOVERY_TIMEOUT)
            response.raise_for_status()
            payload = response.json()
            records = payload.get("jobs", []) if isinstance(payload, dict) else payload
            for record in records:
                job = normalize_job(record, kind)
                if job["url"]:
                    job["source"] = kind
                    job["board"] = token
                    if not job["company"]: job["company"] = source.get("company", token)
                    found.append(job)
            print(f"[DISCOVERY] {kind}/{token}: {len(records)} openings")
        except Exception as exc:
            print(f"[WARN] Discovery failed for {kind}/{token}: {exc}", file=sys.stderr)
    return found


def discover_jobs_with_jobspy(profile: dict[str, Any]) -> list[dict[str, Any]]:
    """Broad discovery adapter for public job-board search results.

    JobSpy is intentionally discovery-only; application submission still goes
    through the original posting URL and the engine's normal safety checks.
    """
    try:
        from jobspy import scrape_jobs
    except Exception as exc:
        raise RuntimeError("Install python-jobspy or disable JOBSPY_ENABLED") from exc
    preferences = profile.get("preferences", {})
    sites = env_json("JOBSPY_SITES", ["indeed", "naukri"])
    locations = env_json("JOBSPY_LOCATIONS", ["India", "Remote"])
    titles = preferences.get("search_terms") or preferences.get("target_titles", ["Software Engineer"])
    found: list[dict[str, Any]] = []
    for title in titles:
        for location in locations:
            try:
                rows = scrape_jobs(site_name=sites, search_term=title, location=location,
                                   results_wanted=int(os.environ.get("JOBSPY_RESULTS", "25")),
                                   hours_old=int(os.environ.get("JOBSPY_HOURS_OLD", "72")),
                                   country_indeed="India" if location == "India" else "USA")
                for row in rows.to_dict("records"):
                    url = row.get("job_url_direct") or row.get("job_url")
                    if not url:
                        continue
                    found.append({"url": url, "company": row.get("company", "Unknown"),
                                  "title": row.get("title", ""), "location": row.get("location", location),
                                  "description": row.get("description", ""), "job_type": row.get("job_type", ""),
                                  "source": row.get("site", "jobspy")})
            except Exception as exc:
                print(f"[WARN] JobSpy search failed for {title}/{location}: {exc}", file=sys.stderr)
    unique = {canonical_job_url(job["url"]): job for job in found}
    print(f"[DISCOVERY] JobSpy found {len(unique)} unique openings")
    return list(unique.values())


def required_experience_years(text: str) -> float | None:
    """Extract an explicit minimum experience requirement from a JD."""
    normalized = re.sub(r"\s+", " ", text.lower())
    patterns = (
        r"(?:at least|minimum(?: of)?|requires?)[^\d]{0,20}(\d+(?:\.\d+)?)\s*\+?\s*years?",
        r"(\d+(?:\.\d+)?)\s*\+\s*years?\s+(?:of\s+)?experience",
        r"(\d+(?:\.\d+)?)\s*(?:-|to)\s*(\d+(?:\.\d+)?)\s+years?\s+(?:of\s+)?experience",
        r"(?:at least|minimum(?: of)?|requires?)[^\d]{0,20}(\d+(?:\.\d+)?)\s*months?",
    )
    values: list[float] = []
    for index, pattern in enumerate(patterns):
        for match in re.finditer(pattern, normalized):
            value = float(match.group(1))
            if index == 3:
                value /= 12
            values.append(value)
    return max(values) if values else None


def exceeds_experience_limit(job: dict[str, Any], profile: dict[str, Any]) -> bool:
    """Reject seniority beyond the candidate's configured target range."""
    preferences = profile.get("preferences", {})
    configured = os.environ.get("MAX_EXPERIENCE_YEARS")
    maximum = float(configured) if configured else float(preferences.get("maximum_required_experience_years", 1))
    title = str(job.get("title", "")).lower()
    description = str(job.get("description", ""))
    senior_title = re.search(r"\b(senior|sr\.?|staff|principal|lead|manager|director|head|architect)\b", title)
    required = required_experience_years(f"{title} {description}")
    return bool(senior_title or (required is not None and required > maximum))


def is_excluded_company(job: dict[str, Any], profile: dict[str, Any]) -> bool:
    """Prevent applications to the candidate's current or explicitly excluded employers."""
    excluded = profile.get("preferences", {}).get("excluded_companies", [])
    company = str(job.get("company", "")).casefold()
    return any(str(name).casefold() in company for name in excluded)


def score_job(job: dict[str, Any], profile: dict[str, Any]) -> tuple[float, list[str]]:
    """Score an opening using profile skills, target titles, location, and preferences."""
    text = f"{job.get('title', '')} {job.get('description', '')}".lower()
    skills = [str(s) for s in profile.get("master_skills", [])]
    hits = [skill for skill in skills if re.search(r"(?<![a-z0-9])" + re.escape(skill.lower()) + r"(?![a-z0-9])", text)]
    preferences = profile.get("preferences", {})
    if is_excluded_company(job, profile):
        return 0.0, []
    if exceeds_experience_limit(job, profile):
        return 0.0, []
    job_type = str(job.get("job_type", "")).lower()
    if preferences.get("full_time_only") and job_type and any(term in job_type for term in ("intern", "part-time", "contract", "temporary", "freelance")):
        return 0.0, []
    wanted_titles = preferences.get("target_titles", ["software engineer", "backend engineer", "full stack", "platform engineer", "python engineer"])
    title_hit = any(str(title).lower() in job.get("title", "").lower() for title in wanted_titles)
    location = f"{job.get('location', '')} {job.get('description', '')}".lower()
    remote = any(term in location for term in ("remote", "distributed", "work from home"))
    remote_pref = str(preferences.get("remote_preference", "")).lower()
    open_to_all_work_modes = any(term in remote_pref for term in ("hybrid", "office", "open to"))
    foreign_remote_only = bool(preferences.get("foreign_onsite_or_hybrid_allowed") is False and preferences.get("foreign_remote_allowed_without_visa"))
    india_role = any(term in location for term in ("india", "hyderabad", "bengaluru", "bangalore", "mumbai", "delhi", "pune", "chennai", "noida", "gurugram", "gurgaon"))
    location_ok = (india_role and open_to_all_work_modes) or (foreign_remote_only and remote) or (not foreign_remote_only and (open_to_all_work_modes or remote or "remote" not in remote_pref))
    score = min(1.0, len(hits) / max(5, min(10, len(skills) or 5)) * 0.65 + (0.2 if title_hit else 0) + (0.15 if location_ok else 0))
    return round(score, 3), hits


def load_profile() -> dict[str, Any]:
    raw = os.environ.get("PROFILE_TRUTH")
    path = ROOT / "profile_truth.json"
    if raw:
        return json.loads(raw)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    raise RuntimeError("Set PROFILE_TRUTH or create profile_truth.json from the example.")


def load_base_resume_text() -> str:
    """Extract the committed editable resume so tailoring starts from the real resume."""
    configured = os.environ.get("BASE_RESUME_PATH", "AI_Resume.docx")
    path = Path(configured)
    if not path.is_absolute():
        path = ROOT / path
    if not path.exists():
        print(f"[WARN] Base resume not found at {path}; using profile truth only.", file=sys.stderr)
        return ""
    try:
        if path.suffix.lower() == ".docx":
            document = Document(str(path))
            paragraphs = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
            for table in document.tables:
                for row in table.rows:
                    paragraphs.append(" | ".join(cell.text.strip() for cell in row.cells))
            return "\n".join(paragraphs)[:30000]
        reader = PdfReader(str(path))
        return "\n".join(page.extract_text() or "" for page in reader.pages)[:30000]
    except Exception as exc:
        print(f"[WARN] Could not extract base resume {path}: {exc}; using profile truth only.", file=sys.stderr)
        return ""


def clean_llm_json_response(raw_text: str) -> dict[str, Any]:
    cleaned = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL | re.IGNORECASE).strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL).strip()
    decoder = json.JSONDecoder()
    for start, char in enumerate(cleaned):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(cleaned[start:])
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError:
            continue
    raise json.JSONDecodeError("No complete JSON object in model response", cleaned, 0)


def groq_preflight(api_key: str) -> None:
    """Separate network/auth failures from model-generation failures."""
    try:
        response = requests.get(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=20,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"Cannot reach api.groq.com from this runner: {type(exc).__name__}: {exc}") from exc
    if response.status_code == 401:
        raise RuntimeError("Groq rejected GROQ_API_KEY (HTTP 401). Replace the GitHub Actions secret with a newly generated key.")
    if response.status_code >= 400:
        raise RuntimeError(f"Groq preflight failed with HTTP {response.status_code}: {response.text[:200]}")
    print(f"[GROQ] API reachable and key accepted; {len(response.json().get('data', []))} models listed")


def describe_groq_error(exc: Exception) -> str:
    cause = exc.__cause__ or exc.__context__
    detail = f"; cause={type(cause).__name__}: {cause}" if cause else ""
    return f"{type(exc).__name__}: {exc}{detail}"


def groq_retry_delay(exc: Exception, attempt: int) -> float:
    match = re.search(r"try again in ([0-9.]+)s", str(exc), flags=re.IGNORECASE)
    if match:
        return min(60.0, float(match.group(1)) + 1.0)
    return min(10.0, 2 ** attempt)


def call_gemini(api_key: str, messages: list[dict[str, str]], temperature: float = 0.1) -> dict[str, Any]:
    """Call Gemini lazily so Groq-only installations keep working."""
    try:
        from google import genai
        from google.genai import types
    except ImportError as exc:
        raise RuntimeError("Install google-genai to use the Gemini fallback.") from exc
    prompt = "\n\n".join(f"{item['role'].upper()}:\n{item['content']}" for item in messages)
    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            temperature=temperature,
            max_output_tokens=int(os.environ.get("GEMINI_MAX_OUTPUT_TOKENS", "1400")),
            response_mime_type="application/json",
        ),
    )
    return clean_llm_json_response(response.text or "")


def call_groq_with_fallback(client: Groq | None, primary_model: str, fallback_model: str,
                            messages: list[dict[str, str]], temperature: float = 0.1) -> dict[str, Any]:
    errors: list[str] = []
    retry_count = max(1, int(os.environ.get("GROQ_RETRIES", "3")))
    models = list(dict.fromkeys((primary_model, fallback_model)))
    if client is not None:
        for model in models:
            for attempt in range(1, retry_count + 1):
                try:
                    kwargs: dict[str, Any] = {"model": model, "messages": messages, "temperature": temperature}
                    if os.environ.get("GROQ_JSON_MODE", "0") == "1":
                        kwargs["response_format"] = {"type": "json_object"}
                    kwargs["max_tokens"] = int(os.environ.get("GROQ_MAX_COMPLETION_TOKENS", "1400"))
                    response = client.chat.completions.create(**kwargs)
                    return clean_llm_json_response(response.choices[0].message.content or "")
                except Exception as exc:
                    errors.append(f"Groq {model} attempt {attempt}/{retry_count}: {describe_groq_error(exc)}")
                    print(f"[WARN] {errors[-1]}", file=sys.stderr)
                    if "tokens per day" in str(exc).lower() or "t[p]?d" in str(exc).lower():
                        print("[WARN] Groq daily quota exhausted; skipping remaining Groq models", file=sys.stderr)
                        break
                    if attempt < retry_count:
                        time.sleep(groq_retry_delay(exc, attempt))
            if errors and "tokens per day" in errors[-1].lower():
                break
            print(f"[WARN] Groq {model} failed; attempting next provider", file=sys.stderr)
    gemini_key = os.environ.get("GEMINI_API_KEY")
    if gemini_key:
        try:
            print(f"[LLM] Trying Gemini fallback model {GEMINI_MODEL}")
            return call_gemini(gemini_key, messages, temperature)
        except Exception as exc:
            errors.append(f"Gemini {GEMINI_MODEL}: {describe_groq_error(exc)}")
            print(f"[WARN] {errors[-1]}", file=sys.stderr)
    else:
        print("[WARN] GEMINI_API_KEY is not configured; no LLM fallback is available", file=sys.stderr)
    raise RuntimeError("All configured LLM providers failed: " + " | ".join(errors))


def typst_string(value: Any) -> str:
    """Escape user/profile text for a Typst string literal."""
    return json.dumps(str(value or ""), ensure_ascii=False)


def typst_value(value: Any) -> str:
    """Serialize profile data into Typst values, preserving arrays and records."""
    if isinstance(value, dict):
        fields = ", ".join(f"{key}: {typst_value(item)}" for key, item in value.items())
        return f"({fields})"
    if isinstance(value, (list, tuple)):
        items = ", ".join(typst_value(item) for item in value)
        if len(value) == 1:
            items += ","
        return f"({items})"
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "none"
    if isinstance(value, (int, float)):
        return str(value)
    return typst_string(value)


def generate_tailored_pdf(jd_text: str, output_pdf_path: str, profile: dict[str, Any], client: Groq,
                          base_resume_text: str = "") -> None:
    resume_profile = {
        "master_skills": profile.get("master_skills", []),
        "experience": profile.get("experience", []),
        "projects": [{"name": p.get("name"), "technologies": p.get("technologies", [])}
                     for p in profile.get("projects", [])],
    }
    prompt = f"""Tailor this candidate's resume to the job description.
Do not invent technologies, metrics, employers, dates, or experience. Mirror relevant JD terminology only when supported by the profile. Select at most 2 concise bullets per role.
Return only JSON with summary (string), skills (array of strings), and experience (array of objects with title, company, dates, bullets).

Relevant Candidate Facts:
{json.dumps(resume_profile, ensure_ascii=False)}

Canonical Base Resume (use this as the source of truth for wording, projects, skills, and experience):
{base_resume_text[:9000]}

Job Description:
{jd_text[:7000]}"""
    result = call_groq_with_fallback(client, MODEL_RESUME, MODEL_REASONING, [
        {"role": "system", "content": "You are an ATS resume optimizer. Output strict JSON only."},
        {"role": "user", "content": prompt},
    ], 0.15)
    personal = profile.get("personal", {})
    args = {
        "name": f"{personal.get('first_name', '')} {personal.get('last_name', '')}".strip(),
        "email": personal.get("email", ""), "phone": personal.get("phone", ""),
        "linkedin": personal.get("linkedin", ""), "github": personal.get("github", ""),
        "location": personal.get("location", ""), "summary": result.get("summary", ""),
        "skills": result.get("skills", []), "experience": result.get("experience", []),
        "projects": profile.get("projects", []), "education": profile.get("education", []),
        "achievements": profile.get("achievements", []),
    }
    lines = [f'#import "template.typ": resume', "#show: resume.with("]
    for key, value in args.items():
        lines.append(f"  {key}: {typst_value(value)},")
    lines.append(")")
    source = ROOT / "temp_generated_resume.typ"
    try:
        source.write_text("\n".join(lines), encoding="utf-8")
        subprocess.run(["typst", "compile", str(source), output_pdf_path], check=True, cwd=ROOT)
    finally:
        source.unlink(missing_ok=True)


def solve_form_fields(page: Page, profile: dict[str, Any], client: Groq) -> None:
    elements = page.locator("input:not([type='hidden']):not([type='file']), textarea, select").all()
    fields: list[dict[str, Any]] = []
    element_map: dict[int, Any] = {}
    for idx, el in enumerate(elements):
        try:
            if not el.is_visible():
                continue
            tag = el.evaluate("el => el.tagName.toLowerCase()")
            input_type = el.get_attribute("type") or "text"
            label = el.evaluate("""el => { let x=document.querySelector(`label[for='${el.id}']`) || el.closest('label') || el.parentElement?.querySelector('label'); return x?.innerText?.trim() || el.placeholder || el.name || el.id || ''; }""")
            options = el.evaluate("el => Array.from(el.options).map(o => o.text.trim())") if tag == "select" else []
            if label:
                fields.append({"id": idx, "label": label, "tag": tag, "type": input_type,
                               "required": bool(el.get_attribute("required")), "options": options})
                element_map[idx] = el
        except Exception:
            continue
    if not fields:
        return
    application_truth = {
        "personal": profile.get("personal", {}),
        "legal": profile.get("legal", {}),
        "preferences": {"notice_period": profile.get("preferences", {}).get("notice_period", "2 months")},
    }
    messages = [{"role": "system", "content": "Answer application fields from candidate truth. Output strict JSON only. Never invent an answer; omit fields whose answer is not supported by the candidate truth."}, {"role": "user", "content": f"Candidate truth:\n{json.dumps(application_truth, ensure_ascii=False)}\nImportant rules: India work authorization is Yes with no sponsorship required. US work authorization is No and sponsorship is required. For demographic dropdowns, Indian may appear as Asian or South Asian; choose the exact available option using the profile aliases. Notice period is 2 months.\nFields:\n{json.dumps(fields, ensure_ascii=False)}\nReturn {{\"answers\":[{{\"id\":0,\"value\":\"...\"}}]}}."}]
    for item in call_groq_with_fallback(client, MODEL_REASONING, MODEL_RESUME, messages, 0.0).get("answers", []):
        idx, value = item.get("id"), str(item.get("value", "")).strip()
        if idx not in element_map or not value:
            continue
        el = element_map[idx]
        try:
            tag, input_type = el.evaluate("el => el.tagName.toLowerCase()"), el.get_attribute("type") or "text"
            if tag in ("input", "textarea") and input_type not in ("checkbox", "radio"):
                el.fill(value)
            elif tag == "select":
                el.select_option(label=value)
            elif input_type in ("checkbox", "radio") and value.lower() in ("yes", "true", "1", "agree", "i accept"):
                el.check()
        except Exception as exc:
            print(f"[WARN] Could not set field {idx}: {exc}")


def application_action_label(element: Any) -> str:
    return " ".join(filter(None, (
        element.inner_text(),
        element.get_attribute("value"),
        element.get_attribute("aria-label"),
        element.get_attribute("title"),
        element.get_attribute("data-test-id"),
    ))).strip().lower()


def find_application_submit(page: Page, allow_navigation: bool = False) -> Any:
    """Dismiss consent overlays and select a safe application/form action."""
    # Some ATS-hosted pages show a Tealium consent dialog over the real Apply
    # control.  Only click unambiguous consent/close controls; never force-click
    # the application button through an overlay.
    consent_selectors = (
        "#__tealiumGDPRecModal button",
        "#onetrust-banner-sdk button",
        "#onetrust-close-btn-container button",
    )
    consent_terms = (
        "accept all", "allow all", "agree", "accept", "save preferences",
        "continue", "close", "got it", "i understand",
    )
    for selector in consent_selectors:
        for element in page.locator(selector).all():
            try:
                if not element.is_visible() or not element.is_enabled():
                    continue
                label = " ".join(filter(None, (
                    element.inner_text(),
                    element.get_attribute("aria-label"),
                    element.get_attribute("title"),
                ))).strip().lower()
                if any(term in label for term in consent_terms):
                    element.click(timeout=3000)
                    page.wait_for_timeout(250)
                    break
            except Exception:
                pass
    for selector in (
        "#system-ialert .system-ialert-close-button",
        "[role='dialog'] button[aria-label*='Close']",
        "#__tealiumGDPRecModal button[aria-label*='Close']",
    ):
        for element in page.locator(selector).all():
            try:
                if element.is_visible():
                    element.click(timeout=2000)
            except Exception:
                pass
    candidates = page.locator(
        "button, input[type='submit'], [role='button'], [role='link'][data-test-id*='apply']"
    ).all()
    for element in candidates:
        try:
            if not element.is_visible() or not element.is_enabled():
                continue
            label = application_action_label(element)
            if any(term in label for term in ("sign up", "signup", "log in", "login", "register", "create account")):
                continue
            if any(term in label for term in ("apply", "submit", "send application", "finish application", "complete application")):
                return element
            if allow_navigation and re.search(r"\b(next|continue|review application|save and continue)\b", label):
                return element
        except Exception:
            continue
    return None


def missing_required_fields(page: Page) -> list[str]:
    """Return visible required controls still empty after deterministic/LLM filling."""
    missing: list[str] = []
    elements = page.locator("input[required], textarea[required], select[required]").all()
    for element in elements:
        try:
            if not element.is_visible():
                continue
            tag = element.evaluate("el => el.tagName.toLowerCase()")
            input_type = (element.get_attribute("type") or "text").lower()
            if input_type in ("checkbox", "radio"):
                filled = element.is_checked()
            else:
                filled = bool(element.input_value().strip())
            if not filled:
                label = element.evaluate("""el => { let x=document.querySelector(`label[for='${el.id}']`) || el.closest('label') || el.parentElement?.querySelector('label'); return x?.innerText?.trim() || el.placeholder || el.name || el.id || 'required field'; }""")
                missing.append(label)
        except Exception:
            continue
    return missing


def execute_job_pipeline(job_list: list[dict[str, Any]], profile: dict[str, Any] | None = None) -> None:
    api_key = os.environ.get("GROQ_API_KEY")
    if not api_key and not os.environ.get("GEMINI_API_KEY"):
        raise RuntimeError("Set GROQ_API_KEY or GEMINI_API_KEY.")
    profile = profile or load_profile()
    base_resume_text = load_base_resume_text()
    if api_key:
        groq_preflight(api_key)
    timeout = float(os.environ.get("GROQ_TIMEOUT_SECONDS", "90"))
    client = Groq(api_key=api_key, timeout=timeout, max_retries=0) if api_key else None
    conn = sqlite3.connect(ROOT / "applications.db")
    conn.execute("CREATE TABLE IF NOT EXISTS applied_jobs (job_url TEXT PRIMARY KEY, company TEXT, status TEXT, details TEXT, applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, attempts INTEGER DEFAULT 0)")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(applied_jobs)")}
    if "attempts" not in columns:
        conn.execute("ALTER TABLE applied_jobs ADD COLUMN attempts INTEGER DEFAULT 0")
    conn.commit()
    with sync_playwright() as playwright:
        cdp_endpoint = os.environ.get("CDP_ENDPOINT", "").strip()
        browser_headless = os.environ.get("BROWSER_HEADLESS", "1").lower() in ("1", "true", "yes")
        if cdp_endpoint:
            print(f"[BROWSER] Connecting to persistent Chrome via CDP: {cdp_endpoint}")
            browser = playwright.chromium.connect_over_cdp(cdp_endpoint)
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            owns_browser = False
        else:
            browser = playwright.chromium.launch(headless=browser_headless, args=["--no-sandbox", "--disable-dev-shm-usage"])
            context = browser.new_context(user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/122 Safari/537.36")
            owns_browser = True
        page = context.new_page()
        try:
            for job in job_list:
                url, company = job["url"], job.get("company", "Unknown")
                prior = find_prior_application(conn, url)
                max_attempts = int(os.environ.get("MAX_ATTEMPTS", "2"))
                if prior and (prior[0] in ("SUCCESS", "SUBMISSION_UNVERIFIED", "BLOCKED") or int(prior[1] or 0) >= max_attempts):
                    print(f"[SKIP] Already recorded ({prior[0]}): {url}"); continue
                pdf_path = ROOT / f"resume_{int(time.time())}.pdf"
                try:
                    print(f"[PROCESSING] {url} ({company}) score={job.get('score', '?')} skills={','.join(job.get('skill_hits', []))}")
                    try:
                        page.goto(url, timeout=45000, wait_until="domcontentloaded")
                    except PlaywrightTimeoutError:
                        # Job boards often keep analytics/streaming requests open.
                        # Continue when the document itself loaded enough to inspect.
                        if not page.locator("body").count():
                            raise
                        print(f"[WARN] Navigation timed out after document load: {url}", file=sys.stderr)
                    page.wait_for_timeout(2500)
                    blocker = detect_application_blocker(page)
                    if blocker:
                        raise RuntimeError(f"BLOCKED: {blocker} detected; manual application required")
                    generate_tailored_pdf(page.inner_text("body")[:12000], str(pdf_path), profile, client, base_resume_text)
                    confirmed = False
                    max_form_steps = max(1, int(os.environ.get("MAX_FORM_STEPS", "8")))
                    for step in range(max_form_steps):
                        blocker = detect_application_blocker(page)
                        if blocker:
                            raise RuntimeError(f"BLOCKED: {blocker} detected during form step {step + 1}")
                        file_input = page.locator("input[type='file']")
                        if file_input.count():
                            file_input.first.set_input_files(str(pdf_path))
                        solve_form_fields(page, profile, client)
                        missing = missing_required_fields(page)
                        if missing:
                            raise RuntimeError(f"BLOCKED: required fields need review: {', '.join(missing[:8])}")
                        submit = find_application_submit(page, allow_navigation=step > 0)
                        if submit is None:
                            raise RuntimeError(f"BLOCKED: no safe application action found at form step {step + 1}")
                        action_label = application_action_label(submit)
                        before_url = page.url
                        submit.click(timeout=30000)
                        page.wait_for_timeout(1500)
                        blocker = detect_application_blocker(page)
                        if blocker:
                            raise RuntimeError(f"BLOCKED: {blocker} detected after form step {step + 1}")
                        if submission_confirmed(page, before_url):
                            confirmed = True
                            break
                        if any(term in action_label for term in ("submit", "send application", "finish application", "complete application")):
                            raise RuntimeError("SUBMISSION_UNVERIFIED: final submit was clicked without ATS confirmation; automatic retry disabled")
                    if confirmed:
                        save_application_evidence(page, url, "SUCCESS")
                        conn.execute("INSERT INTO applied_jobs(job_url,company,status,details,attempts) VALUES(?,?,?,?,1) ON CONFLICT(job_url) DO UPDATE SET status='SUCCESS', details=excluded.details, attempts=applied_jobs.attempts+1, applied_at=CURRENT_TIMESTAMP", (canonical_job_url(url), company, "SUCCESS", "ATS confirmation detected after submission."))
                        print(f"[SUCCESS] Verified ATS confirmation: {url}")
                    else:
                        raise RuntimeError("SUBMISSION_UNVERIFIED: form flow ended without ATS confirmation; automatic retry disabled")
                except Exception as exc:
                    if "Groq daily token quota is exhausted" in str(exc):
                        print(f"[FATAL] {exc}", file=sys.stderr)
                        raise
                    error_text = str(exc)
                    status = "BLOCKED" if error_text.startswith("BLOCKED:") else ("SUBMISSION_UNVERIFIED" if error_text.startswith("SUBMISSION_UNVERIFIED:") else "FAILED")
                    if status in ("BLOCKED", "SUBMISSION_UNVERIFIED"):
                        save_application_evidence(page, url, status)
                    conn.execute("INSERT INTO applied_jobs(job_url,company,status,details,attempts) VALUES(?,?,?,?,1) ON CONFLICT(job_url) DO UPDATE SET status=excluded.status, details=excluded.details, attempts=applied_jobs.attempts+1, applied_at=CURRENT_TIMESTAMP", (canonical_job_url(url), company, status, error_text))
                    print(f"[{status}] {url}: {error_text}", file=sys.stderr)
                finally:
                    conn.commit(); pdf_path.unlink(missing_ok=True); time.sleep(3)
        finally:
            if cdp_endpoint:
                page.close()
            elif owns_browser:
                browser.close()
            conn.close()


def run_worker() -> None:
    """Continuously discover, rank, and apply to new relevant openings."""
    profile = load_profile()
    sources = env_json("JOB_SOURCES", [])
    jobspy_enabled = os.environ.get("JOBSPY_ENABLED", "0").lower() in ("1", "true", "yes")
    if not sources and not jobspy_enabled:
        raise RuntimeError("Set JOB_SOURCES or enable broad discovery with JOBSPY_ENABLED=1.")
    threshold = float(os.environ.get("MATCH_THRESHOLD", "0.45"))
    interval = max(60, int(os.environ.get("SCAN_INTERVAL_SECONDS", "900")))
    once = os.environ.get("RUN_ONCE", "0").lower() in ("1", "true", "yes")
    while True:
        openings = discover_jobs(sources) if sources else discover_jobs_with_jobspy(profile)
        ranked: list[dict[str, Any]] = []
        for job in openings:
            score, hits = score_job(job, profile)
            job["score"], job["skill_hits"] = score, hits
            if score >= threshold and hits:
                ranked.append(job)
        ranked.sort(key=lambda item: item["score"], reverse=True)
        print(f"[MATCHING] {len(ranked)}/{len(openings)} openings passed threshold {threshold}")
        if ranked:
            execute_job_pipeline(ranked, profile)
        if once:
            return
        print(f"[IDLE] Next discovery scan in {interval} seconds")
        time.sleep(interval)


if __name__ == "__main__":
    if os.environ.get("JOB_SOURCES") or os.environ.get("JOBSPY_ENABLED"):
        run_worker()
    else:
        queue = json.loads(os.environ.get("JOB_QUEUE", "[]"))
        if not queue:
            print("Set JOB_SOURCES for discovery or JOB_QUEUE for direct URLs.", file=sys.stderr)
            raise SystemExit(2)
        execute_job_pipeline(queue)
