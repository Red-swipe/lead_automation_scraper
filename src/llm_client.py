"""Provider chain for Gemini and Groq. No credential values are logged."""
import json
import os
import re
import time
import warnings

warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning)

import requests
from dotenv import load_dotenv

from paths import ROOT, CONFIG_FILE, ENV_FILE

BASE = ROOT
load_dotenv(ENV_FILE)


def _key(name):
    return (os.getenv(name) or "").strip().strip("\"'").strip()


GEMINI_KEY = _key("GEMINI_API_KEY")
GROQ_KEY = _key("GROQ_API_KEY")
GEMINI_MODELS = ["gemini-flash-latest", "gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.8-flash"]
GROQ_PREFERENCES = [
    "llama-3.3-70b-versatile", "llama-3.1-8b-instant",
    "llama3-70b-8192", "llama3-8b-8192",
    "qwen/qwen3.8-27b", "openai/gpt-oss-120b",
    "openai/gpt-oss-20b", "allam-2-7b",
]
_groq_models = None
_active = None
_dead = {}
_swapped_back = False
_last_call_monotonic = None

DEFAULT_LLM_MIN_GAP_SECONDS = 3.0
LLM_TIMEOUT_SECONDS = 60


def _redact(value):
    text = str(value)
    for secret in (GEMINI_KEY, GROQ_KEY):
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


class ProviderUnavailable(Exception):
    def __init__(self, message, category=None, provider="", retry_after=None, details=None):
        super().__init__(message)
        if category is None:
            category, _reason, inferred_retry = classify_error(message)
            if retry_after is None:
                retry_after = inferred_retry
        self.category = category
        self.provider = provider
        self.retry_after = retry_after
        self.details = details or []


def strip_preamble(text):
    text = str(text or "").strip()
    text = re.sub(r"^```(?:text|plaintext)?\s*|\s*```$", "", text, flags=re.I).strip()
    text = re.sub(r"^(?:subject\s*:\s*[^\n]+\n+|here(?:'s| is) (?:the )?(?:email|message)\s*:?\s*|(?:email|message|body|final answer)\s*:\s*)", "", text, flags=re.I)
    text = text.strip().strip('"“”')
    text = re.sub(r"\n\s*(?:Best regards|Regards|Sincerely|Thanks|Thank you),?\s*\n.*$", "", text, flags=re.I | re.S).strip()
    return text


def _config_primary():
    try:
        value = json.loads(CONFIG_FILE.read_text(encoding="utf-8")).get("primary_provider", "gemini")
        return "groq" if str(value).lower() == "groq" else "gemini"
    except Exception:
        return "gemini"


def get_llm_min_gap():
    try:
        val = json.loads(CONFIG_FILE.read_text(encoding="utf-8")).get("llm_min_gap_seconds", DEFAULT_LLM_MIN_GAP_SECONDS)
        return max(0.0, float(val))
    except Exception:
        return DEFAULT_LLM_MIN_GAP_SECONDS


def enforce_llm_gap(sleep_fn=time.sleep, min_gap=None):
    """Ensure at least llm_min_gap_seconds elapsed since the previous LLM call."""
    global _last_call_monotonic
    gap = get_llm_min_gap() if min_gap is None else max(0.0, float(min_gap))
    now = time.monotonic()
    if _last_call_monotonic is not None and gap > 0:
        elapsed = now - _last_call_monotonic
        if elapsed < gap:
            sleep_fn(gap - elapsed)
    _last_call_monotonic = time.monotonic()


def parse_retry_after(text="", headers=None):
    """Extract suggested retry delay in seconds from headers or error text."""
    if headers:
        for key in ("Retry-After", "retry-after", "x-ratelimit-reset-requests", "x-ratelimit-reset-tokens"):
            val = headers.get(key)
            if val:
                m = re.search(r"(\d+(?:\.\d+)?)\s*s?", str(val).strip(), re.I)
                if m:
                    try:
                        return float(m.group(1))
                    except ValueError:
                        pass
    s = str(text or "")
    for pat in (
        r"retry\s*(?:in|after|delay)\D{0,15}(\d+(?:\.\d+)?)\s*s",
        r"try\s+again\s+in\s+(\d+(?:\.\d+)?)\s*s",
        r"retry_delay\s*\{\s*seconds:\s*(\d+)",
        r"seconds:\s*(\d+)",
    ):
        m = re.search(pat, s, re.I)
        if m:
            try:
                return float(m.group(1))
            except ValueError:
                pass
    return None


def classify_error(exc_or_text, status_code=None, headers=None):
    """Classify an error into: daily_quota, rate_limit, auth, timeout, server, network, or unknown.

    Returns (category, short_reason, retry_after_seconds).
    """
    s = str(exc_or_text or "")
    low = s.lower()
    retry_after = parse_retry_after(s, headers=headers)

    if status_code in (401, 403) or any(x in low for x in (
        "401", "403", "invalid api key", "api key not valid", "expired key",
        "invalid or expired key", "unauthorized", "forbidden", "key missing"
    )):
        return "auth", "invalid or expired key", None

    if status_code == 429 or any(x in low for x in ("429", "resource_exhausted", "resourceexhausted", "rate_limit", "rate limit", "quota", "too many requests")):
        # Distinguish daily quota vs per-minute rate limit.
        if any(x in low for x in (
            "daily", "per day", "rpd", "requestsperday", "limit: 0",
            "daily quota", "quota exceeded for day", "free_tier_requests"
        )):
            return "daily_quota", "daily quota exhausted", retry_after
        if any(x in low for x in (
            "per minute", "rpm", "tpm", "rate limit", "rate_limit",
            "too many requests", "retry in", "try again in", "retry_delay"
        )) or retry_after is not None:
            return "rate_limit", "per-minute rate limit", retry_after
        return "daily_quota", "quota exhausted", retry_after

    if any(x in low for x in ("timeout", "timed out", "deadline", "readtimeout", "connecttimeout")):
        return "timeout", "request timeout", None

    if (status_code and status_code >= 500) or any(x in low for x in ("500", "502", "503", "504", "unavailable", "internal server")):
        return "server", "server error (5xx)", None

    if any(x in low for x in ("connection", "connectionerror", "dns", "name or service", "ssl", "network", "unreachable")):
        return "network", "network error", None

    return "unknown", _redact(s[:100]) or "unknown error", None


def _classify(exc):
    _cat, reason, _retry = classify_error(exc)
    return reason


def _gemini(prompt):
    if not GEMINI_KEY:
        raise ProviderUnavailable("Gemini key missing", category="auth", provider="gemini")
    import google.generativeai as genai
    genai.configure(api_key=GEMINI_KEY)
    last = None
    for model in GEMINI_MODELS:
        for attempt in range(3):
            try:
                result = genai.GenerativeModel(model).generate_content(
                    prompt, request_options={"retry": None, "timeout": LLM_TIMEOUT_SECONDS}
                )
                return strip_preamble(result.text), f"gemini:{model}"
            except Exception as exc:
                last = exc
                cat, reason, retry_after = classify_error(exc)
                if cat in ("daily_quota", "rate_limit", "auth"):
                    raise ProviderUnavailable(reason, category=cat, provider="gemini", retry_after=retry_after) from None
                if "404" in str(exc) or "not found" in str(exc).lower():
                    break
                if attempt < 2:
                    time.sleep(2 ** attempt)
    cat, reason, retry_after = classify_error(last) if last else ("unknown", "no Gemini models available", None)
    raise ProviderUnavailable(reason, category=cat, provider="gemini", retry_after=retry_after)


def _get_groq_models():
    global _groq_models
    if _groq_models is not None:
        return _groq_models
    if not GROQ_KEY:
        raise ProviderUnavailable("Groq key missing", category="auth", provider="groq")
    last = None
    for attempt in range(3):
        try:
            r = requests.get(
                "https://api.groq.com/openai/v1/models",
                headers={"Authorization": f"Bearer {GROQ_KEY}"},
                timeout=LLM_TIMEOUT_SECONDS,
            )
            if r.status_code in (401, 403, 429):
                cat, reason, retry_after = classify_error(r.text, status_code=r.status_code, headers=r.headers)
                raise ProviderUnavailable(reason, category=cat, provider="groq", retry_after=retry_after)
            r.raise_for_status()
            break
        except ProviderUnavailable:
            raise
        except Exception as exc:
            last = exc
            if attempt < 2:
                time.sleep(2 ** attempt)
    else:
        cat, reason, retry_after = classify_error(last) if last else ("network", "Groq model discovery failed", None)
        raise ProviderUnavailable(reason, category=cat, provider="groq", retry_after=retry_after)
    available = {m.get("id") for m in r.json().get("data", [])}
    preferred = [m for m in GROQ_PREFERENCES if m in available]
    preferred += sorted(m for m in available if m and
                        not any(x in m.lower() for x in ("guard", "whisper", "orpheus"))
                        and m not in preferred)
    if not preferred:
        raise ProviderUnavailable("no usable Groq chat models", category="unknown", provider="groq")
    _groq_models = preferred
    return preferred


def _groq(prompt):
    last = None
    for model in _get_groq_models():
        for attempt in range(3):
            try:
                r = requests.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {GROQ_KEY}", "Content-Type": "application/json"},
                    json={"model": model, "messages": [{"role": "user", "content": prompt}], "temperature": 0.6, "max_tokens": 350},
                    timeout=LLM_TIMEOUT_SECONDS,
                )
                if r.status_code in (401, 403, 429):
                    cat, reason, retry_after = classify_error(r.text, status_code=r.status_code, headers=r.headers)
                    raise ProviderUnavailable(reason, category=cat, provider="groq", retry_after=retry_after)
                r.raise_for_status()
                return strip_preamble(r.json()["choices"][0]["message"]["content"]), f"groq:{model}"
            except ProviderUnavailable:
                raise
            except Exception as exc:
                last = exc
                if attempt < 2:
                    time.sleep(2 ** attempt)
    cat, reason, retry_after = classify_error(last) if last else ("unknown", "no Groq models available", None)
    raise ProviderUnavailable(reason, category=cat, provider="groq", retry_after=retry_after)


def generate(prompt, enforce_gap=True):
    """Generate once through provider chain and return (message, provider:model)."""
    global _active, _swapped_back
    if enforce_gap:
        enforce_llm_gap()

    primary = _active or _config_primary()
    order = [primary, "groq" if primary == "gemini" else "gemini"]
    reasons = []
    details = []
    for provider in order:
        if _dead.get(provider):
            reasons.append(f"{provider}: {_dead[provider]}")
            details.append((provider, _dead.get(f"{provider}_cat", "unknown"), _dead[provider], None))
            continue
        try:
            text, used = (_gemini if provider == "gemini" else _groq)(prompt)
            if _active != provider:
                if _active:
                    print(f"{_active.title()} unavailable, switching to {provider.title()}")
                else:
                    print(f"Active provider: {provider.title()}")
                _active = provider
            return text, used
        except Exception as exc:
            if isinstance(exc, ProviderUnavailable):
                cat, reason, retry_after = exc.category, str(exc), exc.retry_after
            else:
                cat, reason, retry_after = classify_error(exc)
            reason = _redact(reason)[:140]
            # Only permanently mark dead for auth or daily_quota; rate_limit may recover after wait.
            if cat in ("auth", "daily_quota"):
                _dead[provider] = reason
                _dead[f"{provider}_cat"] = cat
            reasons.append(f"{provider}: {reason}")
            details.append((provider, cat, reason, retry_after))
            if provider == "groq" and not _swapped_back and not _dead.get("gemini"):
                _swapped_back = True
                continue

    cats = [d[1] for d in details]
    if "daily_quota" in cats and all(c in ("daily_quota", "auth") for c in cats):
        overall_cat = "daily_quota"
    elif "rate_limit" in cats:
        overall_cat = "rate_limit"
    elif "auth" in cats and all(c == "auth" for c in cats):
        overall_cat = "auth"
    else:
        overall_cat = cats[0] if cats else "unknown"

    retries = [d[3] for d in details if d[3] is not None]
    suggested_retry = max(retries) if retries else None
    message = "Both providers unavailable: " + "; ".join(reasons)
    raise ProviderUnavailable(
        message,
        category=overall_cat,
        provider=",".join(d[0] for d in details),
        retry_after=suggested_retry,
        details=details,
    )


def reset_for_tests():
    global _active, _swapped_back, _groq_models, _last_call_monotonic
    _active = None
    _swapped_back = False
    _groq_models = None
    _last_call_monotonic = None
    _dead.clear()


def test_provider(provider):
    """Run one explicit provider smoke call without changing chain state."""
    fn = _gemini if provider.lower() == "gemini" else _groq
    return fn("Reply with the single word ready")
