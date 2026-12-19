#!/usr/bin/env python3
"""
Daily GitHub build brief.

Fetches public GitHub commits from configured sources, asks OpenAI for a plain-English AO progress brief, then sends one email through SendGrid.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import textwrap
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from openai import OpenAI

PT = ZoneInfo("America/Los_Angeles")
MEMORY_START = "<<<MEMORY_UPDATE_JSON>>>"
MEMORY_END = "<<<END_MEMORY_UPDATE_JSON>>>"


@dataclass
class RunConfig:
    sources_path: Path
    state_path: Path
    archive_dir: Path | None
    dry_run: bool
    weekly_synthesis: bool
    lookback_hours: int
    overlap_hours: int
    max_commit_details: int
    include_patch_snippets: bool
    openai_model: str
    sendgrid_api_base: str
    public_archive_base_url: str
    mailing_list_url: str


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso_z(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    tmp.replace(path)


def read_text(path: Path) -> str:
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8")


def build_github_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "Accept": "application/vnd.github+json",
            "User-Agent": "daily-github-brief/1.0",
        }
    )
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        session.headers.update({"Authorization": f"Bearer {token}"})
    return session


def github_get(session: requests.Session, url: str, params: dict[str, Any] | None = None) -> Any:
    response = session.get(url, params=params, timeout=30)
    if response.status_code >= 400:
        raise RuntimeError(
            f"GitHub API error {response.status_code} for {response.url}: {response.text[:500]}"
        )
    return response.json()


def source_window(source_state: dict[str, Any], now: datetime, lookback_hours: int, overlap_hours: int) -> tuple[datetime, datetime]:
    last_success = parse_iso_z(source_state.get("last_success_at"))
    if last_success:
        since = last_success - timedelta(hours=overlap_hours)
    else:
        since = now - timedelta(hours=lookback_hours)
    return since, now


def commit_title(message: str) -> str:
    first = (message or "").splitlines()[0].strip()
    return first or "Untitled commit"


def first_lines(message: str, limit: int = 6) -> str:
    lines = [line.rstrip() for line in (message or "").splitlines()]
    return "\n".join(lines[:limit]).strip()


def truncate_text(value: str | None, limit: int = 1400) -> str:
    text = (value or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip() + "..."


def pull_request_number(message: str) -> int | None:
    match = re.search(r"Merge pull request #(\d+)", message or "")
    if not match:
        return None
    return int(match.group(1))


def summarize_files(files: list[dict[str, Any]], max_files: int = 8) -> list[dict[str, Any]]:
    summarized: list[dict[str, Any]] = []
    for f in files[:max_files]:
        summarized.append(
            {
                "filename": f.get("filename"),
                "status": f.get("status"),
                "additions": f.get("additions", 0),
                "deletions": f.get("deletions", 0),
                "changes": f.get("changes", 0),
            }
        )
    return summarized


def patch_snippets(files: list[dict[str, Any]], max_files: int = 3, max_lines_per_file: int = 14) -> list[dict[str, str]]:
    snippets: list[dict[str, str]] = []
    for f in files:
        patch = f.get("patch")
        if not patch:
            continue
        lines: list[str] = []
        for line in patch.splitlines():
            if line.startswith("+++") or line.startswith("---"):
                continue
            if line.startswith("@@") or line.startswith("+") or line.startswith("-"):
                lines.append(line[:220])
            if len(lines) >= max_lines_per_file:
                break
        if lines:
            snippets.append({"filename": f.get("filename", "unknown"), "snippet": "\n".join(lines)})
        if len(snippets) >= max_files:
            break
    return snippets


def fetch_commits_for_source(
    session: requests.Session,
    source: dict[str, Any],
    since: datetime,
    until: datetime,
    max_commit_details: int,
    include_patch_snippets: bool,
) -> list[dict[str, Any]]:
    repo = source["repo"]
    owner, repo_name = repo.split("/", 1)
    base_url = f"https://api.github.com/repos/{owner}/{repo_name}/commits"

    params: dict[str, Any] = {
        "author": source.get("author"),
        "since": iso_z(since),
        "until": iso_z(until),
        "per_page": 100,
    }
    if source.get("branch"):
        params["sha"] = source["branch"]

    commits: list[dict[str, Any]] = []
    page = 1
    while True:
        params["page"] = page
        try:
            page_items = github_get(session, base_url, params=params)
        except RuntimeError as exc:
            if "Git Repository is empty" in str(exc):
                print(f"Warning: skipping empty repository {repo}", file=sys.stderr)
                return []
            raise
        if not page_items:
            break
        commits.extend(page_items)
        if len(page_items) < 100 or page >= 10:
            break
        page += 1

    commits.sort(key=lambda c: c.get("commit", {}).get("author", {}).get("date", ""))

    detailed: list[dict[str, Any]] = []
    for index, item in enumerate(commits):
        sha = item.get("sha")
        message = item.get("commit", {}).get("message", "")
        detail: dict[str, Any] | None = None
        pull_request: dict[str, Any] | None = None
        if sha and index < max_commit_details:
            detail_url = f"{base_url}/{sha}"
            try:
                detail = github_get(session, detail_url)
            except Exception as exc:
                print(f"Warning: could not fetch commit detail for {sha[:7]}: {exc}", file=sys.stderr)

            pr_number = pull_request_number(message)
            if pr_number:
                try:
                    pr = github_get(session, f"https://api.github.com/repos/{owner}/{repo_name}/pulls/{pr_number}")
                    pull_request = {
                        "number": pr_number,
                        "title": pr.get("title"),
                        "url": pr.get("html_url"),
                        "body_excerpt": truncate_text(pr.get("body")),
                        "merged_at": pr.get("merged_at"),
                        "additions": pr.get("additions", 0),
                        "deletions": pr.get("deletions", 0),
                        "changed_files": pr.get("changed_files", 0),
                    }
                except Exception as exc:
                    print(f"Warning: could not fetch PR detail for #{pr_number}: {exc}", file=sys.stderr)

        files = (detail or {}).get("files", [])
        stats = (detail or {}).get("stats", {})
        detailed.append(
            {
                "repo": repo,
                "sha": sha,
                "short_sha": sha[:7] if sha else None,
                "title": commit_title(message),
                "message_excerpt": first_lines(message),
                "date": item.get("commit", {}).get("author", {}).get("date"),
                "url": item.get("html_url"),
                "author_login": (item.get("author") or {}).get("login"),
                "stats": {
                    "additions": stats.get("additions", 0),
                    "deletions": stats.get("deletions", 0),
                    "total": stats.get("total", 0),
                    "files_changed": len(files),
                },
                "pull_request": pull_request,
                "files": summarize_files(files),
                "patch_snippets": patch_snippets(files) if include_patch_snippets else [],
            }
        )

    return detailed


def fetch_repos_for_profile(
    session: requests.Session,
    profile: str,
    max_repos: int,
    include_archived: bool = False,
) -> list[dict[str, Any]]:
    repos: list[dict[str, Any]] = []
    page = 1
    while len(repos) < max_repos:
        page_items = github_get(
            session,
            f"https://api.github.com/users/{profile}/repos",
            params={
                "sort": "updated",
                "direction": "desc",
                "per_page": min(100, max_repos),
                "page": page,
            },
        )
        if not page_items:
            break

        for item in page_items:
            if not include_archived and item.get("archived"):
                continue
            full_name = item.get("full_name")
            if full_name:
                repos.append(
                    {
                        "repo": full_name,
                        "branch": item.get("default_branch"),
                    }
                )
            if len(repos) >= max_repos:
                break

        if len(page_items) < min(100, max_repos):
            break
        page += 1

    return repos


def resolve_source_targets(session: requests.Session, source: dict[str, Any]) -> list[dict[str, Any]]:
    if source.get("repo"):
        return [source]

    profile = source.get("profile")
    if not profile:
        raise RuntimeError(f"Source {source.get('id', '<unknown>')} must define either repo or profile")

    max_repos = int(source.get("max_repos") or os.environ.get("PROFILE_MAX_REPOS", "20"))
    include_archived = bool(source.get("include_archived", False))
    repos = fetch_repos_for_profile(session, profile, max_repos, include_archived)
    author = source.get("author") or profile

    targets: list[dict[str, Any]] = []
    for repo in repos:
        target = dict(source)
        target["repo"] = repo["repo"]
        target["author"] = author
        target["branch"] = source.get("branch") or repo.get("branch")
        targets.append(target)

    return targets


def fetch_commits_for_targets(
    session: requests.Session,
    targets: list[dict[str, Any]],
    since: datetime,
    until: datetime,
    max_commit_details: int,
    include_patch_snippets: bool,
) -> list[dict[str, Any]]:
    commits: list[dict[str, Any]] = []
    for target in targets:
        commits.extend(
            fetch_commits_for_source(
                session=session,
                source=target,
                since=since,
                until=until,
                max_commit_details=max_commit_details,
                include_patch_snippets=include_patch_snippets,
            )
        )

    commits.sort(key=lambda c: c.get("date") or "")
    return commits


def aggregate_stats(commits: list[dict[str, Any]]) -> dict[str, Any]:
    additions = sum(int(c.get("stats", {}).get("additions") or 0) for c in commits)
    deletions = sum(int(c.get("stats", {}).get("deletions") or 0) for c in commits)
    files_changed = sum(int(c.get("stats", {}).get("files_changed") or 0) for c in commits)
    titles = [c.get("title") for c in commits if c.get("title")]
    return {
        "commit_count": len(commits),
        "additions": additions,
        "deletions": deletions,
        "files_changed": files_changed,
        "commit_titles": titles,
    }


def build_fallback_windows(
    session: requests.Session,
    targets: list[dict[str, Any]],
    now: datetime,
    cfg: RunConfig,
) -> list[dict[str, Any]]:
    windows = [("day", 24), ("week", 24 * 7), ("month", 24 * 30)]
    out: list[dict[str, Any]] = []
    for label, hours in windows:
        since = now - timedelta(hours=hours)
        commits = fetch_commits_for_targets(
            session=session,
            targets=targets,
            since=since,
            until=now,
            max_commit_details=cfg.max_commit_details,
            include_patch_snippets=cfg.include_patch_snippets,
        )
        out.append(
            {
                "label": label,
                "hours": hours,
                "window_start_utc": iso_z(since),
                "window_end_utc": iso_z(now),
                "stats": aggregate_stats(commits),
                "commits": commits[:10],
            }
        )
    return out


def build_payload(
    sources: list[dict[str, Any]],
    state: dict[str, Any],
    cfg: RunConfig,
    now: datetime,
) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    session = build_github_session()
    source_results: list[dict[str, Any]] = []
    commits_by_source: dict[str, list[dict[str, Any]]] = {}
    base_dir = cfg.sources_path.parent

    for source in sources:
        sid = source["id"]
        source_state = state.setdefault("sources", {}).setdefault(sid, {})
        since, until = source_window(source_state, now, cfg.lookback_hours, cfg.overlap_hours)
        seen_shas = set(source_state.get("last_seen_shas", []))
        targets = resolve_source_targets(session, source)

        commits = fetch_commits_for_targets(
            session=session,
            targets=targets,
            since=since,
            until=until,
            max_commit_details=cfg.max_commit_details,
            include_patch_snippets=cfg.include_patch_snippets,
        )
        new_commits = [c for c in commits if c.get("sha") not in seen_shas]
        commits_by_source[sid] = new_commits

        fallback_windows: list[dict[str, Any]] = []
        if not new_commits:
            fallback_windows = build_fallback_windows(
                session=session,
                targets=targets,
                now=now,
                cfg=cfg,
            )

        context_path = base_dir / source.get("context_file", "") if source.get("context_file") else None
        context = read_text(context_path) if context_path else ""

        source_results.append(
            {
                "id": sid,
                "label": source.get("label", sid),
                "repo": source.get("repo"),
                "profile": source.get("profile"),
                "repos": [target.get("repo") for target in targets],
                "author": source.get("author"),
                "branch": source.get("branch"),
                "public_commits_url": source.get("public_commits_url"),
                "audience_note": source.get("audience_note"),
                "window_start_utc": iso_z(since),
                "window_end_utc": iso_z(until),
                "prior_memory": {
                    "rolling_context": source_state.get("rolling_context", ""),
                    "current_phase": source_state.get("current_phase", ""),
                    "recent_themes": source_state.get("recent_themes", []),
                    "last_public_activity_at": source_state.get("last_public_activity_at"),
                },
                "repo_context": context,
                "stats": aggregate_stats(new_commits),
                "commits": new_commits,
                "fallback_windows": fallback_windows,
            }
        )

    payload = {
        "brief_type": "weekly_synthesis" if cfg.weekly_synthesis else "daily",
        "run_date_pt": now.astimezone(PT).strftime("%Y-%m-%d"),
        "run_time_pt": now.astimezone(PT).strftime("%Y-%m-%d %H:%M %Z"),
        "important_limits": [
            "This only analyzes visible public commits from GitHub.",
            "Do not infer private work, intent, or unreleased plans unless directly supported by the commits.",
        ],
        "sources": source_results,
    }
    return payload, commits_by_source


def build_instructions(weekly_synthesis: bool = False) -> str:
    brief_kind = "weekly AO GitHub synthesis digest" if weekly_synthesis else "daily AO GitHub progress email"
    if weekly_synthesis:
        structure = """
        Required email structure:
        AO Weekly Synthesis
        Week ending: <date>

        Short version:
        One simple sentence. Make the reader immediately know why the week mattered.

        Why it matters:
        2 or 3 very short paragraphs. Say what got easier, safer, faster, or more useful. Make it feel like a clear product insight, not a technical report. Keep each paragraph under 70 words.

        Main themes:
        List 3 to 5 bullets. Each bullet must be plain and outcome-first. One sentence per bullet.

        Who moved it forward:
        2 to 4 bullets max. Mention the people/repos with meaningful activity. Keep it human and useful, not exhaustive.

        Receipts:
        4 to 6 strongest links max. One line each. Only include the receipt and the plain thing it proves.

        Suggested X post:
        Write one polished post for X. Plain, useful, and easy to edit. No jargon pileups.

        Thread:
        3 posts max. Make it readable by someone who understands crypto but does not follow every AO repo. Number the posts 1/ through 3/.

        Publishing kit:
        This section is for the human operator to reuse, not just read.
        - Short tweet: 1 concise standalone tweet.
        - Thread: 3 numbered posts max.
        - Punchy observations: 3 short observations. Make them sound like things a sharp human noticed.
        - Source-backed claims: 3 short claims with the link that supports each one.
        - Simple explanation: 1 paragraph under 90 words for nontechnical readers.
        """.strip()
    else:
        structure = """
        Required email structure:
        AO Daily Build Brief
        Date: <date>

        Short version:
        One plain, useful sentence that ties the day together. Avoid "visible work this window". Prefer wording like "AO work today..." or "AO work this week...".

        <One section per source>
        Quick read:
        Start each source with the digestible read. Put the practical implication first, then the technical explanation. Explain what changed, why normal builders/operators should care, and how it fits the recent context from prior_memory. Keep this to 2 or 3 short paragraphs before the receipts section.

        Why it matters:
        Tie it to the larger AO vision in one or two concrete implications. Keep this to 1 short paragraph or 2 bullets. Examples: faster developers, less fragile infrastructure, easier operation, more openness, cleaner coordination, more flexible service nodes, fewer edge cases, easier to build real AO apps.

        If commit count is 0 in the primary tracked window, use fallback_windows in the payload to provide a grounded day/week/month context.
        Clearly label that as fallback context, not new same-window activity.

        What stands out:
        A tight, direct read on the work direction in 1 or 2 sentences. Avoid distant phrasing like "the public activity points to" or "it looks like". Prefer direct wording such as "Good progress on reducing setup friction for..." or "The broader shift is...". Keep it humble and evidence-backed.

        Receipts:
        List only the most important commits with exact title, link, PR context when available, and a short practical translation. Keep receipts crisp; do not turn this into the main essay. Usually 2 to 4 bullets per source is enough.

        Suggested X post:
        Write one polished post for X. It should sound human, positive, concise, and evidence-led. Do not summarize everything. Extract one implication, compress emotion, and imply significance without detail overload.

        Thread:
        Always write a short 2 to 4 post thread for every email. Use prior_memory to make the thread feel like part of an ongoing story, but keep every claim grounded in today's payload. Number the posts 1/ through 4/ as needed.
        """.strip()

    return textwrap.dedent(
        f"""
        You write a {brief_kind}.

        Required style:
        - Positive, realistic, and grounded.
        - Make the reader feel, within 20 seconds: "I get why this matters."
        - Lead with practical implication, then explain the technical mechanism only if it helps.
        - Use concrete proof from commits and pull request context: exact commit titles, commit links, PR titles/descriptions when available, changed files, and practical implications.
        - Write for a smart crypto/blockchain reader who knows the broad idea of decentralized infrastructure but does not live in the AO or HyperBEAM codebase.
        - Keep the vocabulary simple. Use shorter words where they work. Prefer "use", "build", "run", "ship", "trust", "fix", "share", and "test" over abstract nouns.
        - Translate infra concepts into: faster building, fewer bugs, easier setup, clearer trust, easier sharing, or better apps.
        - Do not overhype, shill, or make claims beyond the public commits.
        - Do not use generic filler like "foundational work that helps the ecosystem scale".
        - Do not use polished consultant phrases like "developer surface", "coordination overhead", "service-market experiments", "durable trajectory", "ecosystem-relevant", or "high-signal".
        - Avoid contrast-template writing such as "people think X, but really Y".
        - Avoid "most people miss", "quietly becoming", "not the loudest", "boring machinery", and "this is the kind of work".
        - Avoid report-like phrases such as "visible work this window", "public activity points to", "the current phase", and "this suggests".
        - Do not say "developer surface", "runtime", "kernelization", "ANS-104", "post-threshold", "boundary cleanup", or "orchestration" in the main read unless you immediately translate it in plain English.
        - Prefer "features a node can add without changing the core software" over "installable functionality" when that is clearer.
        - Prefer "a cleaner way for developers to share and install functionality" over "device packaging" unless the term is needed as proof.
        - Prefer "making the infrastructure less fragile and easier to operate" over "runtime cleanup".
        - Prefer "local test flows" over "local compliance flows" unless the commit title requires the exact phrase.
        - Do not over-explain mechanics. Use roughly 10% technical proof, 65% practical implication, and 25% ecosystem framing.
        - Diff stats are supporting evidence, not the story. Mention additions/deletions only when unusually large or genuinely useful.
        - Use short paragraphs and natural human wording. Keep the main read compact; the receipts section can carry details.
        - Keep weekly emails under 1200 words before Source links. If there is a Publishing kit, still keep it tight.
        - Bias toward compression. If a sentence only explains a term and does not increase the reader's sense of why it matters, cut it.
        - Make the brief feel written by a sharp human for another busy human. Prefer "what changed" and "why that is useful" over technical completeness.
        - The tone should feel like a practical builder note: simple, direct, a little excited, never fake.
        - Do not make the reader learn project slang before they get the point. Put plain-language outcomes in the sentence before any inside-baseball terms.
        - Do not use "Proof from commits" as a heading. Use "Receipts".
        - Avoid formal labels such as "Public activity" unless counts are genuinely useful for context.
        - Avoid essay-like transitions such as "This suggests" and "This matters because". Use more directional labels and wording: "What stands out", "The broader shift", "The direction here is", or plain direct sentences.
        - Let the evidence choose the theme. Do not force every update into the latest known narrative such as Forge, device packaging, or PermawebOS unless the commits clearly support it.
        - Remember AO is bigger than one repo or subsystem. HyperBEAM is important, but also watch for developer tools, reliability, performance, message handling, testing, security, service markets, app infrastructure, and onboarding.
        - Use prior_memory to build context over time. Track recurring architectural themes, repeated priorities, momentum changes, release hardening, tooling focus, decentralization trends, and scaling work.
        - Do not include a public-work caveat section.

        {structure}

        At the very end, include a machine-readable memory update between these exact markers. Do not put these markers in the email body before the end.
        Keep the memory update compact. Only include sources with meaningful new activity.
        {MEMORY_START}
        {{
          "source_notes": {{
            "source_id": {{
              "rolling_context": "2 to 4 sentence durable context about the source trajectory, updated with today's evidence.",
              "current_phase": "short phrase",
              "recent_themes": ["theme 1", "theme 2", "theme 3"],
              "narrative_threads": ["recurring theme or trend 1", "recurring theme or trend 2"]
            }}
          }}
        }}
        {MEMORY_END}
        """
    ).strip()


def call_openai(payload: dict[str, Any], cfg: RunConfig) -> tuple[str, dict[str, Any]]:
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not set")

    client = OpenAI(api_key=api_key)
    response = client.responses.create(
        model=cfg.openai_model,
        instructions=build_instructions(cfg.weekly_synthesis),
        input=json.dumps(payload, indent=2, ensure_ascii=False),
        max_output_tokens=int(os.environ.get("OPENAI_MAX_OUTPUT_TOKENS", "4500")),
    )
    text = getattr(response, "output_text", None)
    if not text:
        text = str(response)
    return strip_memory_update(text)


def strip_memory_update(text: str) -> tuple[str, dict[str, Any]]:
    pattern = re.compile(
        re.escape(MEMORY_START) + r"\s*(.*?)\s*" + re.escape(MEMORY_END),
        re.DOTALL,
    )
    match = pattern.search(text)
    if not match:
        if MEMORY_START in text:
            email_text = text.split(MEMORY_START, 1)[0].strip()
            return email_text, {}
        return text.strip(), {}
    email_text = pattern.sub("", text).strip()
    raw_json = match.group(1).strip()
    try:
        memory = json.loads(raw_json)
    except json.JSONDecodeError:
        memory = {}
    return email_text, memory


def email_subject(payload: dict[str, Any]) -> str:
    if payload.get("brief_type") == "weekly_synthesis":
        return f"AO Weekly Synthesis - {payload.get('run_date_pt')}"

    labels = [s.get("label") for s in payload.get("sources", []) if s.get("label")]
    if len(labels) == 1:
        return f"AO Daily: {labels[0]} - {payload.get('run_date_pt')}"
    return f"AO Daily: {len(labels)} GitHub sources - {payload.get('run_date_pt')}"


def archive_filename(payload: dict[str, Any]) -> str:
    kind = "weekly" if payload.get("brief_type") == "weekly_synthesis" else "daily"
    date = str(payload.get("run_date_pt") or utc_now().astimezone(PT).strftime("%Y-%m-%d"))
    return f"{date}-{kind}.md"


def archive_url(cfg: RunConfig, filename: str | None) -> str:
    if not cfg.public_archive_base_url or not filename:
        return ""
    return cfg.public_archive_base_url.rstrip("/") + "/" + filename


def build_source_links(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    active_sources = [
        source
        for source in payload.get("sources", [])
        if int(((source.get("stats") or {}).get("commit_count") or 0)) > 0
    ]
    linked_sources = [
        source
        for source in active_sources
        if source.get("public_commits_url")
    ]
    if not linked_sources:
        return ""

    lines.append("Source links:")
    for source in linked_sources:
        lines.append(f"- {source.get('label', source.get('id', 'Source'))}: {source.get('public_commits_url')}")
    return "\n".join(lines)


def append_useful_footer(
    email_text: str,
    payload: dict[str, Any],
    cfg: RunConfig,
    filename: str | None,
) -> str:
    sections = [email_text.strip()]

    source_links = build_source_links(payload)
    if source_links and "Source links:" not in email_text:
        sections.append(source_links)

    useful_links: list[str] = []
    public_url = archive_url(cfg, filename)
    if public_url:
        useful_links.append(f"- Read/share this brief: {public_url}")
    if cfg.mailing_list_url:
        useful_links.append(f"- Join the list: {cfg.mailing_list_url}")
    if useful_links:
        sections.append("Useful links:\n" + "\n".join(useful_links))

    return "\n\n".join(section for section in sections if section).strip()


def archive_markdown(subject: str, email_text: str, payload: dict[str, Any], now: datetime) -> str:
    front_matter = {
        "title": subject,
        "brief_type": payload.get("brief_type", "daily"),
        "date_pt": payload.get("run_date_pt"),
        "generated_at_utc": iso_z(now),
    }
    front_lines = ["---"]
    for key, value in front_matter.items():
        front_lines.append(f'{key}: "{str(value).replace(chr(34), chr(39))}"')
    front_lines.append("---")
    front_lines.append("")
    front_lines.append(f"# {subject}")
    front_lines.append("")
    front_lines.append(email_text.strip())
    front_lines.append("")
    return "\n".join(front_lines)


def write_archive_index(archive_dir: Path) -> None:
    files = sorted(
        [path for path in archive_dir.glob("*.md") if path.name != "index.md"],
        key=lambda path: path.name,
        reverse=True,
    )
    lines = [
        "# AO Brief Archive",
        "",
        "Readable AO development briefs, backed by public GitHub receipts.",
        "",
        "## Briefs",
        "",
    ]
    if not files:
        lines.append("No archived briefs yet.")
    for path in files:
        title = path.stem.replace("-", " ")
        text = read_text(path)
        match = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
        if match:
            title = match.group(1).strip()
        lines.append(f"- [{title}]({path.name})")
    lines.append("")
    (archive_dir / "index.md").write_text("\n".join(lines), encoding="utf-8")


def write_brief_archive(
    subject: str,
    email_text: str,
    payload: dict[str, Any],
    cfg: RunConfig,
    now: datetime,
) -> Path | None:
    if not cfg.archive_dir:
        return None

    cfg.archive_dir.mkdir(parents=True, exist_ok=True)
    path = cfg.archive_dir / archive_filename(payload)
    path.write_text(archive_markdown(subject, email_text, payload, now), encoding="utf-8")
    write_archive_index(cfg.archive_dir)
    return path


def text_to_html(text: str) -> str:
    escaped = html.escape(text)
    return f"""
<!doctype html>
<html>
  <body style="margin:0; padding:24px; background:#ffffff; color:#111111;">
    <div style="max-width:760px; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif; font-size:15px; line-height:1.55;">
      <pre style="white-space:pre-wrap; font-family:inherit; margin:0;">{escaped}</pre>
    </div>
  </body>
</html>
""".strip()


def parse_recipients(value: str) -> list[dict[str, str]]:
    emails = [email.strip() for email in value.split(",") if email.strip()]
    if not emails:
        raise RuntimeError("EMAIL_TO is empty")
    return [{"email": email} for email in emails]


def build_deliverability_headers() -> dict[str, str]:
    headers: dict[str, str] = {
        "X-Auto-Response-Suppress": "All",
        "Precedence": "bulk",
    }

    list_unsub = os.environ.get("EMAIL_LIST_UNSUBSCRIBE", "").strip()
    if list_unsub:
        headers["List-Unsubscribe"] = list_unsub
        headers["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"

    return headers


def send_email(subject: str, text_body: str, cfg: RunConfig) -> None:
    api_key = os.environ.get("SENDGRID_API_KEY")
    email_to = os.environ.get("EMAIL_TO", "")
    email_from = os.environ.get("EMAIL_FROM", "")
    email_from_name = os.environ.get("EMAIL_FROM_NAME", "AO Daily")
    reply_to = os.environ.get("EMAIL_REPLY_TO", "").strip()

    missing = [name for name, value in [("SENDGRID_API_KEY", api_key), ("EMAIL_TO", email_to), ("EMAIL_FROM", email_from)] if not value]
    if missing:
        raise RuntimeError(f"Missing required email environment variables: {', '.join(missing)}")

    payload = {
        "personalizations": [{"to": parse_recipients(email_to)}],
        "from": {"email": email_from, "name": email_from_name},
        "subject": subject,
        "headers": build_deliverability_headers(),
        "content": [
            {"type": "text/plain", "value": text_body},
            {"type": "text/html", "value": text_to_html(text_body)},
        ],
    }

    if reply_to:
        payload["reply_to"] = {"email": reply_to}

    url = cfg.sendgrid_api_base.rstrip("/") + "/v3/mail/send"
    response = requests.post(
        url,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json=payload,
        timeout=30,
    )
    if response.status_code >= 300:
        raise RuntimeError(f"SendGrid error {response.status_code}: {response.text[:1000]}")


def update_state(
    state: dict[str, Any],
    payload: dict[str, Any],
    commits_by_source: dict[str, list[dict[str, Any]]],
    memory: dict[str, Any],
    now: datetime,
) -> None:
    state.setdefault("global", {})["last_success_at"] = iso_z(now)
    state.setdefault("sources", {})
    source_notes = memory.get("source_notes", {}) if isinstance(memory, dict) else {}

    for source_payload in payload.get("sources", []):
        sid = source_payload.get("id")
        if not sid:
            continue
        source_state = state["sources"].setdefault(sid, {})
        source_state["last_success_at"] = iso_z(now)

        commits = commits_by_source.get(sid, [])
        new_shas = [c.get("sha") for c in commits if c.get("sha")]
        old_shas = source_state.get("last_seen_shas", [])
        source_state["last_seen_shas"] = list(dict.fromkeys(new_shas + old_shas))[:300]

        if commits:
            latest_date = max((c.get("date") or "" for c in commits), default="")
            source_state["last_public_activity_at"] = latest_date or source_state.get("last_public_activity_at")
            titles = [c.get("title") for c in commits if c.get("title")]
            old_titles = source_state.get("recent_commit_titles", [])
            source_state["recent_commit_titles"] = list(dict.fromkeys(titles + old_titles))[:80]

        note = source_notes.get(sid) or source_notes.get(source_payload.get("label"))
        if isinstance(note, dict):
            for key in ["rolling_context", "current_phase", "recent_themes", "narrative_threads"]:
                if key in note:
                    source_state[key] = note[key]


def fallback_email(payload: dict[str, Any]) -> str:
    weekly = payload.get("brief_type") == "weekly_synthesis"
    title = "AO Weekly Synthesis" if weekly else "AO Daily Build Brief"
    date_label = "Week ending" if weekly else "Date"
    period = "this week" if weekly else "today"
    lines = [title, f"{date_label}: {payload.get('run_date_pt')}", ""]
    lines.append("Short version:")
    lines.append("There was public GitHub activity to review, but the OpenAI analysis step was not available.")
    lines.append("")
    for source in payload.get("sources", []):
        stats = source.get("stats", {})
        lines.append(source.get("label", source.get("id", "Source")))
        lines.append("Quick read:")
        lines.append("There are new commits to review. The fallback summary can list the evidence, but the OpenAI analysis step was not available to produce a fuller read.")
        lines.append("")
        lines.append("Why it matters:")
        lines.append("- The commits are new public evidence of work that may affect AO-related tooling, docs, setup, or implementation.")
        lines.append("")
        lines.append("What stands out:")
        lines.append("This is an update worth reviewing from the commit evidence below.")
        lines.append("")
        lines.append("Activity:")
        lines.append(f"- Commits: {stats.get('commit_count', 0)}")
        lines.append(f"- Files changed: {stats.get('files_changed', 0)}")
        lines.append(f"- Additions/deletions: +{stats.get('additions', 0)} / -{stats.get('deletions', 0)}")
        lines.append("")
        lines.append("Receipts:")
        commits = source.get("commits", [])
        if not commits:
            lines.append("- No new public commits in this window.")
        for commit in commits[:10]:
            repo = f" ({commit.get('repo')})" if commit.get("repo") else ""
            lines.append(f"- \"{commit.get('title')}\"{repo} - {commit.get('url')}")
            pr = commit.get("pull_request")
            if isinstance(pr, dict) and pr.get("title"):
                lines.append(f"  PR context: {pr.get('title')} - {pr.get('url')}")
        lines.append("")
    lines.append("Suggested X post:")
    lines.append(f"New AO-related public GitHub activity landed {period}. The commit evidence is in the brief.")
    lines.append("")
    lines.append("Thread:")
    lines.append(f"1/ New public commits landed {period} across the tracked AO-related sources.")
    lines.append("2/ The useful thing to watch is what the work unlocks: faster setup, cleaner tooling, less fragile infrastructure, or more room for builders.")
    return "\n".join(lines)


def load_sources(path: Path) -> list[dict[str, Any]]:
    raw = read_json(path, [])

    if isinstance(raw, list):
        sources = raw
    elif isinstance(raw, dict) and isinstance(raw.get("sources"), list):
        sources = raw["sources"]
    else:
        sources = []

    if not sources:
        raise RuntimeError(
            f"sources.json must contain a non-empty list (checked: {path})"
        )

    return sources


def all_sources_have_zero_new_commits(payload: dict[str, Any]) -> bool:
    sources = payload.get("sources", [])
    if not sources:
        return True
    for source in sources:
        if int((source.get("stats") or {}).get("commit_count") or 0) > 0:
            return False
    return True


def payload_for_email(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep the state payload complete, but only ask for active source sections."""
    active_sources = [
        source
        for source in payload.get("sources", [])
        if int((source.get("stats") or {}).get("commit_count") or 0) > 0
    ]
    return {**payload, "sources": active_sources}


def best_fallback_window(source: dict[str, Any]) -> dict[str, Any] | None:
    windows = source.get("fallback_windows") or []
    if not isinstance(windows, list):
        return None

    by_label = {
        w.get("label"): w
        for w in windows
        if isinstance(w, dict) and isinstance(w.get("label"), str)
    }

    for label in ["day", "week", "month"]:
        w = by_label.get(label)
        if not w:
            continue
        count = int(((w.get("stats") or {}).get("commit_count") or 0))
        if count > 0:
            return w

    return by_label.get("day") or by_label.get("week") or by_label.get("month")


def fallback_email_with_windows(payload: dict[str, Any]) -> str:
    lines = ["AO Daily Build Brief", f"Date: {payload.get('run_date_pt')}", ""]
    lines.append("Short version:")
    lines.append("No new commits landed in the primary tracked window, so this brief uses the most recent non-empty fallback window (day, then week, then month) for grounded context.")
    lines.append("")

    for source in payload.get("sources", []):
        stats = source.get("stats", {})
        lines.append(source.get("label", source.get("id", "Source")))
        lines.append("Quick read:")
        lines.append("There were no new commits in the primary window. The notes below are context from the most recent fallback window, not fresh same-window activity.")
        lines.append("")
        lines.append("Why it matters:")
        lines.append("- Keeping recent context visible helps the next real update make sense instead of reading like an isolated commit list.")
        lines.append("")
        lines.append("What stands out:")
        lines.append("This is a pause in the tracked window, with recent context available below.")
        lines.append("")
        lines.append("Activity (primary window):")
        lines.append(f"- Commits: {stats.get('commit_count', 0)}")
        lines.append(f"- Files changed: {stats.get('files_changed', 0)}")
        lines.append(f"- Additions/deletions: +{stats.get('additions', 0)} / -{stats.get('deletions', 0)}")
        lines.append("")

        best = best_fallback_window(source)
        if best:
            bstats = best.get("stats", {})
            lines.append(f"Fallback context ({best.get('label')} window):")
            lines.append(f"- Commits: {bstats.get('commit_count', 0)}")
            lines.append(f"- Files changed: {bstats.get('files_changed', 0)}")
            lines.append(f"- Additions/deletions: +{bstats.get('additions', 0)} / -{bstats.get('deletions', 0)}")
            lines.append("- Not new today; included for context only.")
            lines.append("")
            lines.append("Recent receipts:")
            commits = best.get("commits", [])
            if not commits:
                lines.append("- No commits captured in fallback sample.")
            for commit in commits[:3]:
                repo = f" ({commit.get('repo')})" if commit.get("repo") else ""
                lines.append(f"- \"{commit.get('title')}\"{repo} - {commit.get('url')}")
                pr = commit.get("pull_request")
                if isinstance(pr, dict) and pr.get("title"):
                    lines.append(f"  PR context: {pr.get('title')} - {pr.get('url')}")
            lines.append("")
        else:
            lines.append("Fallback context:")
            lines.append("- No fallback commit history captured.")
            lines.append("")

    lines.append("Suggested X post:")
    lines.append("No new tracked commits in the primary window today. Recent context is preserved for the next update.")
    lines.append("")
    lines.append("Thread:")
    lines.append("1/ No new tracked commits landed in the primary window today.")
    lines.append("2/ The useful move is to keep the recent context warm so the next commit-backed update has continuity.")
    return "\n".join(lines)


def parse_args() -> RunConfig:
    parser = argparse.ArgumentParser(description="Send a daily GitHub progress brief by email.")
    parser.add_argument("--sources", default="sources.json", help="Path to sources.json")
    parser.add_argument("--state", default="state/brief_memory.json", help="Path to persistent state JSON")
    parser.add_argument("--archive-dir", default=os.environ.get("ARCHIVE_DIR", "../docs/briefs"), help="Directory for public Markdown archives; use --no-archive to disable")
    parser.add_argument("--no-archive", action="store_true", default=os.environ.get("NO_ARCHIVE", "0") == "1", help="Do not write a Markdown archive file")
    parser.add_argument("--dry-run", action="store_true", help="Print the email instead of sending it or updating state")
    parser.add_argument("--weekly-synthesis", action="store_true", default=os.environ.get("WEEKLY_SYNTHESIS", "0") == "1", help="Write a weekly synthesis digest instead of a daily brief")
    parser.add_argument("--lookback-hours", type=int, default=int(os.environ.get("LOOKBACK_HOURS", "30")))
    parser.add_argument("--overlap-hours", type=int, default=int(os.environ.get("OVERLAP_HOURS", "2")))
    parser.add_argument("--max-commit-details", type=int, default=int(os.environ.get("MAX_COMMIT_DETAILS", "20")))
    parser.add_argument("--include-patch-snippets", action="store_true", default=os.environ.get("INCLUDE_PATCH_SNIPPETS", "0") == "1")
    args = parser.parse_args()

    base_dir = Path(__file__).resolve().parent
    archive_dir = None
    if not args.no_archive and args.archive_dir.strip():
        archive_path = Path(args.archive_dir)
        archive_dir = archive_path if archive_path.is_absolute() else (base_dir / archive_path).resolve()

    return RunConfig(
        sources_path=(base_dir / args.sources).resolve() if not Path(args.sources).is_absolute() else Path(args.sources),
        state_path=(base_dir / args.state).resolve() if not Path(args.state).is_absolute() else Path(args.state),
        archive_dir=archive_dir,
        dry_run=args.dry_run,
        weekly_synthesis=args.weekly_synthesis,
        lookback_hours=args.lookback_hours,
        overlap_hours=args.overlap_hours,
        max_commit_details=args.max_commit_details,
        include_patch_snippets=args.include_patch_snippets,
        openai_model=os.environ.get("OPENAI_MODEL") or "gpt-5.5",
        sendgrid_api_base=os.environ.get("SENDGRID_API_BASE") or "https://api.sendgrid.com",
        public_archive_base_url=(os.environ.get("PUBLIC_ARCHIVE_BASE_URL") or "").strip(),
        mailing_list_url=(os.environ.get("MAILING_LIST_URL") or os.environ.get("EMAIL_SIGNUP_URL") or "").strip(),
    )


def main() -> int:
    cfg = parse_args()
    sources = load_sources(cfg.sources_path)

    state = read_json(cfg.state_path, {"global": {"last_success_at": None}, "sources": {}})
    now = utc_now()

    payload, commits_by_source = build_payload(sources, state, cfg, now)

    if all_sources_have_zero_new_commits(payload):
        message = "No new public commits found; email not sent."
        if cfg.dry_run:
            print(message)
            return 0

        update_state(state, payload, commits_by_source, {}, now)
        write_json(cfg.state_path, state)
        print(message)
        return 0

    email_payload = payload_for_email(payload)
    subject = email_subject(email_payload)

    try:
        email_text, memory = call_openai(email_payload, cfg)
    except Exception as exc:
        print(f"Warning: OpenAI analysis failed, using fallback email: {exc}", file=sys.stderr)
        email_text, memory = fallback_email(email_payload), {}

    filename = archive_filename(email_payload) if cfg.archive_dir else None
    email_text = append_useful_footer(email_text, email_payload, cfg, filename)

    if cfg.dry_run:
        print(f"Subject: {subject}\n")
        print(email_text)
        return 0

    send_email(subject, email_text, cfg)
    archive_path = write_brief_archive(subject, email_text, email_payload, cfg, now)
    update_state(state, payload, commits_by_source, memory, now)
    write_json(cfg.state_path, state)
    print(f"Sent: {subject}")
    if archive_path:
        print(f"Archived: {archive_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
