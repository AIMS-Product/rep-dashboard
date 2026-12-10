"""Read month-to-date Avoma scorecard averages for dashboard reps."""

from __future__ import annotations

import json
from collections import defaultdict
from math import isfinite
from time import sleep
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


AVOMA_API_BASE = "https://api.avoma.com/v1"
PACIFIC = ZoneInfo("America/Los_Angeles")
SCORECARD_TEMPLATE = "VP Closing Call Scorecard"
RATE_LIMIT_BACKOFF = (15, 30, 60, 120, 240)


# Verified Close login aliases for the active VP reps' Avoma accounts.
AVOMA_EMAIL_ALIASES = {
    f"{name}@vendingpreneurshq.com": f"{name}@modern-amenities.com"
    for name in ("ariella", "christian", "eric", "luke", "robin", "scott")
}


CANONICAL_AVOMA_EMAILS = {alias: email for email, alias in AVOMA_EMAIL_ALIASES.items()}


def canonical_avoma_email(value):
    email = str(value or "").strip().casefold()
    return CANONICAL_AVOMA_EMAILS.get(email, email)


def score_for_close_email(scores, email):
    email = canonical_avoma_email(email)
    if email in scores:
        return scores[email]
    return scores.get(AVOMA_EMAIL_ALIASES.get(email, ""), {})


def fetch_avoma_mtd_scores(api_key: str, *, as_of=None, audit_path=None):
    """Return per-rep mean and call count for local-calendar MTD."""
    cutoff = as_of.astimezone(PACIFIC) if as_of else datetime.now(PACIFIC)
    start = cutoff.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    evaluations = fetch_avoma_evaluations(api_key, start, cutoff, audit_path=audit_path)
    return summarize_avoma_scores(evaluations, start, cutoff, cutoff)


def fetch_avoma_evaluations(api_key, local_start, cutoff, *, audit_path=None, resource="scorecard_evaluations",
                            attendee_emails=(), stop_after_ids=()):
    """Fetch evaluations once for all reporting windows in the release."""
    if not api_key:
        return None
    utc_start = local_start.astimezone(timezone.utc)
    utc_now = cutoff.astimezone(timezone.utc)
    params = {"from_date": utc_start.isoformat(timespec="seconds").replace("+00:00", "Z"),
              "to_date": utc_now.isoformat(timespec="seconds").replace("+00:00", "Z"), "page_size": 100}
    if attendee_emails:
        params["attendee_emails"] = ",".join(attendee_emails)
    url = f"{AVOMA_API_BASE}/{resource}/?{urlencode(params)}"
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    evaluations: list[dict[str, Any]] = []

    remaining = set(stop_after_ids)
    seen = set()
    while url:
        route = urlsplit(url)
        if (route.scheme, route.netloc, route.path) != ("https", "api.avoma.com", f"/v1/{resource}/") or url in seen:
            raise RuntimeError(f"Avoma {resource} API returned invalid pagination")
        seen.add(url)
        request = Request(url, headers=headers)
        payload = read_avoma_json(request, resource)
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            raise RuntimeError("Avoma scorecard API returned an unexpected response")
        rows = payload["results"]
        evaluations.extend(rows)
        if stop_after_ids:
            remaining.difference_update(row.get("uuid") for row in rows)
            if not remaining:
                break
        url = payload.get("next")

    if audit_path is not None:
        audit_path.write_text(json.dumps({"as_of": cutoff.isoformat(), "evaluations": evaluations}))
        audit_path.chmod(0o600)
    return evaluations


def fetch_avoma_meeting(api_key, meeting_id):
    request = Request(f"{AVOMA_API_BASE}/meetings/{quote(meeting_id, safe='')}/",
                      headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
    return read_avoma_json(request, "meetings")


def retry_delay(retry_after, fallback):
    if retry_after.isdecimal():
        return max(1, int(retry_after))
    try:
        retry_at = parsedate_to_datetime(retry_after)
    except ValueError:
        return fallback
    return max(1, (retry_at.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds())


def read_avoma_json(request, resource):
    for attempt in range(len(RATE_LIMIT_BACKOFF) + 1):
        try:
            with urlopen(request, timeout=45) as response:
                return json.loads(response.read().decode())
        except HTTPError as error:
            retry_after = error.headers.get("Retry-After", "")
            if error.code == 429 and attempt < len(RATE_LIMIT_BACKOFF):
                delay = retry_delay(retry_after, RATE_LIMIT_BACKOFF[attempt])
                if delay <= 300:
                    sleep(delay)
                    continue
            elif error.code in {500, 502, 503, 504} and attempt < 3:
                delay = retry_delay(retry_after, 2**attempt)
                if delay <= 300:
                    sleep(delay)
                    continue
            raise RuntimeError(f"Avoma {resource} API returned HTTP {error.code}") from error
        except (URLError, TimeoutError, OSError) as error:
            raise RuntimeError(f"Could not reach the Avoma {resource} API") from error


def valid_score(value):
    return type(value) in (float, int) and isfinite(value) and 0 <= value <= 5


def evaluation_revision(evaluation):
    try:
        modified = datetime.fromisoformat(str(evaluation.get("modified") or "").replace("Z", "+00:00"))
    except ValueError:
        modified = datetime.min.replace(tzinfo=timezone.utc)
    return modified.replace(tzinfo=modified.tzinfo or timezone.utc), str(evaluation.get("uuid") or "")


def question_rows(evaluation):
    return {
        row["question_uuid"]: row for row in (evaluation.get("evaluations") or [])
        if isinstance(row, dict) and isinstance(row.get("question_uuid"), str) and row["question_uuid"]
    }


def avoma_step_catalog(evaluations):
    """Use the newest observed question labels, including steps Avoma left unscored."""
    steps = {}
    for evaluation in sorted(evaluations or [], key=evaluation_revision):
        for step_id, row in question_rows(evaluation).items():
            label, order = row.get("question_text"), row.get("order")
            if isinstance(label, str) and label.strip() and type(order) is int:
                steps[step_id] = {"id": step_id, "label": label.strip(), "order": order}
    return sorted(steps.values(), key=lambda step: (step["order"], step["id"]))


def summarize_avoma_scores(evaluations, local_start, end_exclusive, cutoff):
    if evaluations is None:
        return {}, {"available": False, "reason": "missing_api_key"}

    start_utc = local_start.astimezone(timezone.utc)
    end_utc = end_exclusive.astimezone(timezone.utc)
    # One score per rep per call, using the last revision of the evaluation.
    latest_by_rep_meeting: dict[tuple[str, str], dict[str, Any]] = {}
    for evaluation in evaluations:
        if evaluation.get("scorecard_template_name") != SCORECARD_TEMPLATE:
            continue
        meeting = evaluation.get("meeting") or {}
        try:
            meeting_start = datetime.fromisoformat(
                str(meeting.get("start_at") or "").replace("Z", "+00:00")
            ).astimezone(timezone.utc)
        except ValueError:
            continue
        if not start_utc <= meeting_start < end_utc:
            continue

        scored_for = evaluation.get("scored_for") or {}
        email = canonical_avoma_email(scored_for.get("email"))
        meeting_uuid = str(meeting.get("uuid") or "").strip()
        score = evaluation.get("overall_score")
        if not email or not meeting_uuid or not valid_score(score):
            continue
        key = (email, meeting_uuid)
        previous = latest_by_rep_meeting.get(key)
        if previous is None or evaluation_revision(evaluation) > evaluation_revision(previous):
            latest_by_rep_meeting[key] = evaluation

    calls_by_email = defaultdict(list)
    for (email, _meeting_uuid), evaluation in latest_by_rep_meeting.items():
        calls_by_email[email].append(evaluation)

    scores = {}
    for email, calls in calls_by_email.items():
        step_scores = defaultdict(list)
        for call in calls:
            for step_id, row in question_rows(call).items():
                if valid_score(row.get("score")):
                    step_scores[step_id].append(row["score"])
        scores[email] = {
            "score": sum(call["overall_score"] for call in calls) / len(calls),
            "count": len(calls),
            "steps": {step_id: {"score": sum(values) / len(values), "count": len(values)}
                      for step_id, values in step_scores.items()},
        }
    meta = {
        "available": True,
        "source": "Avoma scorecard evaluations",
        "scorecard": SCORECARD_TEMPLATE,
        "timezone": "America/Los_Angeles",
        "period_start": local_start.date().isoformat(),
        "period_end": (end_exclusive - timedelta(microseconds=1)).date().isoformat(),
        "scale_max": 5,
        "evaluation_count": sum(item["count"] for item in scores.values()),
        "generated_at": cutoff.isoformat(timespec="seconds"),
    }
    print(
        f"  Avoma QA: {meta['evaluation_count']} scored calls across {len(scores)} reps "
        f"({meta['period_start']} through {meta['period_end']}, Pacific)",
        flush=True,
    )
    return scores, meta
