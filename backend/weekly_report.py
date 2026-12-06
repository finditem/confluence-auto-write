"""Weekly meeting note generator for the backend team: pulls commits from GitHub, creates a Confluence page."""
import os
from datetime import datetime, timedelta, timezone
from html import escape

import requests
from dotenv import load_dotenv

from common.confluence_client import get_or_create_folder, create_page_if_absent

load_dotenv()

KST = timezone(timedelta(hours=9))

# (display name, github username, confluence accountId)
PEOPLE = [
    ("유세정", "Yoosejeong", "712020:d5e6ae58-a92f-4c7a-9502-fe55e159428b"),
    ("박상혁", "sangcci", "712020:d3304c0e-4c6a-4a1d-aa2f-9155d174a641"),
]

# (repo, category) — one category per repo; every person shows every category, in this order,
# even with no commits, so people can fill in work the bot can't see
REPO_RULES = [
    ("finditem/FI-BE", "서버"),
    ("finditem/FI-INFRA", "인프라"),
    ("finditem/DOCS", "문서"),
]
CATEGORIES = [category for _, category in REPO_RULES]

GITHUB_API = "https://api.github.com"


def github_headers():
    return {
        "Authorization": f"Bearer {os.environ['BACKEND_GH_PAT']}",
        "Accept": "application/vnd.github+json",
    }


def fetch_commits(repo, author, since, until):
    params = {
        "author": author,
        "since": since.isoformat(),
        "until": until.isoformat(),
        "per_page": 100,
    }
    resp = requests.get(f"{GITHUB_API}/repos/{repo}/commits", headers=github_headers(), params=params)
    resp.raise_for_status()
    # merge commits (2+ parents) carry no work of their own — keep them out of summaries
    return [c for c in resp.json() if len(c["parents"]) < 2]


def build_work_summary(since, until):
    """{person_name: {category: [commit message, ...]}}"""
    summary = {name: {} for name, _, _ in PEOPLE}
    for repo, category in REPO_RULES:
        for name, username, _ in PEOPLE:
            messages = [c["commit"]["message"].splitlines()[0] for c in fetch_commits(repo, username, since, until)]
            if messages:
                summary[name].setdefault(category, []).extend(messages)
    return summary


def extract_openai_text(data):
    if data.get("output_text"):
        return data["output_text"].strip()
    texts = [
        content.get("text", "")
        for item in data.get("output", [])
        for content in item.get("content", [])
        if content.get("text")
    ]
    return "\n".join(texts).strip()


def summarize_commits(messages):
    """One-line Korean summary of a person's commit messages, via OpenAI Responses API."""
    if not messages:
        return ""
    prompt = (
        "다음은 한 사람이 이번 주에 작업한 Git 커밋 메시지 목록이다. "
        "회의록에 들어갈 한 줄 요약으로 압축해줘. 여러 작업이면 쉼표로 나열하고, "
        "설명 없이 요약 문장만 출력해.\n\n" + "\n".join(f"- {m}" for m in messages)
    )
    resp = requests.post(
        f"{os.environ['OPENAI_BASE_URL']}/responses",
        headers={
            "Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}",
            "Content-Type": "application/json",
        },
        json={"model": os.environ["OPENAI_MODEL"], "input": prompt},
    )
    resp.raise_for_status()
    return extract_openai_text(resp.json())


def summarize_work_summary(work_summary):
    """{person: {category: [commit message, ...]}} -> {person: {category: summary}}"""
    return {
        name: {category: summarize_commits(messages) for category, messages in categories.items()}
        for name, categories in work_summary.items()
    }


def render_mention(account_id):
    return f'<ac:link><ri:user ri:account-id="{account_id}" /></ac:link>'


LETTERS = "abcdefghijklmnopqrstuvwxyz"


def render_person_block(name, categories, letter):
    """'a. 이름:' then one '(카테고리) : 요약' line per category, same layout as the frontend report."""
    lines = [f'<p style="margin-left: 30.0px;">{letter}. {escape(name)}:</p>']
    for category in CATEGORIES:
        summary = categories.get(category)
        suffix = f" {escape(summary)}" if summary else ""
        lines.append(f'<p style="margin-left: 60.0px;">({escape(category)}) :{suffix}</p>')
    return "".join(lines)


def render_people_list(work_summary):
    return "".join(
        render_person_block(name, work_summary.get(name, {}), LETTERS[i])
        for i, (name, _, _) in enumerate(PEOPLE)
    )


def render_emoji(name, shortname, emoji_id, fallback):
    return (
        f'<ac:emoticon ac:name="{name}" ac:emoji-shortname="{shortname}" '
        f'ac:emoji-id="{emoji_id}" ac:emoji-fallback="{fallback}" />'
    )


CALENDAR_EMOJI = render_emoji("spiral-calendar-pad", ":spiral_calendar_pad:", "1f5d3", "🗓️")
PEOPLE_EMOJI = render_emoji("busts-in-silhouette", ":busts_in_silhouette:", "1f465", "👥")


def render_page(iso_date, work_summary):
    work_html = render_people_list(work_summary)
    next_work_html = render_people_list({})
    participants_html = "".join(
        f"<li>{render_mention(account_id)}</li>" for _, _, account_id in PEOPLE
    )
    return f"""
<h2>{CALENDAR_EMOJI} 날짜</h2>
<p><time datetime="{escape(iso_date)}" /></p>
<h2>{PEOPLE_EMOJI} 참여자</h2>
<ul>{participants_html}</ul>
<p>&nbsp;</p>
<p><strong>1. 작업 공유</strong></p>
{work_html}
<p>&nbsp;</p>
<p><strong>2. 이후 작업 공유</strong></p>
{next_work_html}
<p>&nbsp;</p>
<p><strong>3. 공유/이슈/질문 공유</strong></p>
<p>-</p>
<p>&nbsp;</p>
<p><strong>4. 프론트 미팅 공유 사항</strong></p>
<p>-</p>
""".strip()


def main():
    now = datetime.now(KST)
    since = now - timedelta(days=7)
    iso_date = now.strftime("%Y-%m-%d")
    title = now.strftime("%m월 %d일 미팅")
    monthly_folder_title = f"통합 {now.strftime('%y')}년 {now.month}월"

    base_url = os.environ["CONFLUENCE_BASE_URL"]
    space_key = os.environ["BACKEND_SPACE_KEY"]

    monthly_folder_id = get_or_create_folder(
        base_url=base_url,
        space_key=space_key,
        parent_id=os.environ["BACKEND_PARENT_PAGE_ID"],
        title=monthly_folder_title,
    )

    work_summary = build_work_summary(since, now)
    work_summary = summarize_work_summary(work_summary)
    body_html = render_page(iso_date, work_summary)

    result = create_page_if_absent(
        base_url=base_url,
        space_key=space_key,
        parent_id=monthly_folder_id,
        title=title,
        body_html=body_html,
    )
    if result is None:
        print(f"Page '{title}' already exists — left untouched")
    else:
        print(f"Created page: {result['_links']['base']}{result['_links']['webui']}")


if __name__ == "__main__":
    main()
