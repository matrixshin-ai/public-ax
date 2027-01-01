"""
auto-publish 알림 (GitHub Issue). gh CLI와 GH_TOKEN을 쓴다. 표준 라이브러리만 사용.

- hold --report <auto_publish 결과 JSON>: 이번 실행에서 처음 보류된 anchor_id가 있으면 Issue 1건.
  이미 열려 있는 hold Issue에 있는 ID는 다시 올리지 않는다 (보류 앵커는 매일 재시도되므로).
- failure [--report]: 실행 실패 알림. 같은 사유의 열린 실패 Issue가 있으면 댓글만 달고, 없으면 새로 연다.
  성공 없이 실패한 날짜(KST)가 URGENT_DAYS일이 되면 [긴급] Issue를 1건 연다(열려 있으면 다시 열지 않음).
- recovered: 실행이 성공하면 열린 실패·긴급 Issue에 댓글을 달고 닫는다.
- weekly: 지난 7일 공개 건수(auto-publish 커밋), 품질 보정 공개, 보류 건(hold Issue), 원본 소멸로
  내린 앵커(auto-publish 커밋의 unpublish 줄), 실행 실패 수를 Issue 1건으로 올린다.
- Issue 본문에는 anchor_id·사유 코드·건수·실행 링크만 쓴다.
  새 주간 Issue를 만든 뒤 이전에 열려 있던 주간 요약 Issue는 번호만 적은 댓글을 남기고 닫는다
  (새 Issue 생성이 실패하면 이전 Issue는 그대로 둔다).
- --dry-run: Issue를 만들지 않고 제목·본문(과 닫을 이전 주간 Issue 번호)만 출력한다.
"""
import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

KST = timezone(timedelta(hours=9))
LABEL_HOLD = "auto-publish-hold"
LABEL_WEEKLY = "auto-publish-weekly"
LABEL_FAILURE = "auto-publish-failure"
LABEL_URGENT = "auto-publish-urgent"
URGENT_DAYS = 3
UNKNOWN_REASON = "UNKNOWN"  # 결과 JSON을 쓰기 전에 실패한 경우 (체크아웃·설치·테스트 단계 등)
REASON_RE = re.compile(r"^\w+$", re.A)
WORKFLOW = "auto-publish.yml"
COMMIT_PREFIX = "auto-publish"
ID_LINE_RE = re.compile(r"^- `?([0-9a-f]{8})`?\s*(?:—|-)?\s*(.*)$", re.M)
COMMIT_LINE_RE = re.compile(r"^- ([0-9a-f]{8}) daily/\S+(?: \[quality: ([^\]]+)\])?$", re.M)
UNPUBLISH_LINE_RE = re.compile(r"^- unpublish ([0-9a-f]{8}) daily/\S+ \((\w+)\)$", re.M)


def gh(*args) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True, encoding="utf-8").stdout


def run_url() -> str:
    server, repo, rid = (os.environ.get(k) for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    return f"{server}/{repo}/actions/runs/{rid}" if server and repo and rid else ""


def hold_issue(report: dict, already_reported: set):
    """(title, body) | None - 새로 보류된 ID만."""
    new = [h for h in report["held"] if h["id"] not in already_reported]
    if not new:
        return None
    title = f"[auto-publish] 보류 {len(new)}건 ({report['date']})"
    lines = ["자동 공개 조건을 통과하지 못해 공개하지 않은 앵커입니다. (ID와 사유 코드만 기록)", ""]
    lines += [f"- `{h['id']}` — {', '.join(h['codes'])}" for h in new]
    lines += ["", "보류 앵커는 마지막 공개 날짜 기준 7일 동안 매일 다시 시도합니다.",
              "공개하지 않기로 했으면 `config/auto_publish_exclude.txt`에 ID를 추가하고 이 Issue를 닫으세요."]
    if run_url():
        lines += ["", f"실행: {run_url()}"]
    return title, "\n".join(lines) + "\n"


def failure_reason(report_path: str):
    """(사유 코드, 사라진 앵커 수 | None). 코드 형식이 아니면 내용을 옮기지 않고 UNKNOWN."""
    try:
        with open(report_path, encoding="utf-8") as f:
            report = json.load(f)
    except (OSError, ValueError):
        return UNKNOWN_REASON, None
    reason = str(report.get("error") or "")
    return (reason if REASON_RE.match(reason) else UNKNOWN_REASON), report.get("vanished_count")


def failure_issue(reason: str, count, today: str):
    title = f"[auto-publish] 실행 실패 {today} ({reason})"
    lines = ["자동 공개 실행이 실패했습니다. 이번 실행에서는 아무것도 공개되지 않았을 수 있습니다.", "",
             f"사유 코드: {reason}"]
    if count:
        lines.append(f"원본이 사라진 공개 앵커 {count}건 - 삭제 커밋이 확인되지 않은 것이 5건을 넘거나 전체가 30건을 넘어 "
                     "내리지 않음. vault 상태를 확인하세요.")
    lines += ["", "같은 사유로 다시 실패하면 이 Issue에 댓글로 남고, 실행이 성공하면 자동으로 닫힙니다."]
    if run_url():
        lines += ["", f"실행: {run_url()}"]
    return title, "\n".join(lines) + "\n"


def same_reason_issue(issues: list, reason: str):
    """같은 사유의 열린 실패 Issue 번호 (여러 개면 가장 오래된 것)."""
    return min((i["number"] for i in issues if i["title"].endswith(f"({reason})")), default=None)


def failed_days(runs: list, today: str, current_run_id: str = "") -> list:
    """마지막 성공 이후 실패한 날짜(KST, 오름차순). 지금 실패 중인 실행은 today로 센다.
    예약 실행이 밀려 날짜가 건너뛰거나 하루에 두 번 돌 수 있어 날짜 수로 판정한다."""
    days = {today}
    for r in sorted(runs, key=lambda r: r["createdAt"], reverse=True):
        if str(r["databaseId"]) == current_run_id:
            continue
        if r["conclusion"] == "success":
            break
        if r["conclusion"] in ("failure", "timed_out", "startup_failure"):
            started = datetime.fromisoformat(r["createdAt"].replace("Z", "+00:00"))
            days.add(started.astimezone(KST).date().isoformat())
    return sorted(days)


def open_issues(label: str) -> list:
    return json.loads(gh("issue", "list", "--label", label, "--state", "open", "--limit", "200",
                         "--json", "number,title"))


def notify_failure(report_path: str, now: datetime, dry_run: bool):
    today = now.date().isoformat()
    reason, count = failure_reason(report_path)
    title, body = failure_issue(reason, count, today)
    number = same_reason_issue(open_issues(LABEL_FAILURE), reason)
    if number is None:
        number = create_issue(title, body, LABEL_FAILURE, dry_run)
    else:
        comment = f"{today} 같은 사유로 다시 실패했습니다. ({reason})" + (f"\n\n실행: {run_url()}" if run_url() else "")
        if dry_run:
            print(f"[dry-run] #{number} 댓글\n{comment}")
        else:
            gh("issue", "comment", str(number), "--body", comment)
            print(f"기존 실패 Issue #{number}에 댓글을 달았습니다.")

    runs = json.loads(gh("run", "list", "--workflow", WORKFLOW, "--limit", "50",
                         "--json", "databaseId,conclusion,createdAt"))
    days = failed_days(runs, today, os.environ.get("GITHUB_RUN_ID", ""))
    if len(days) < URGENT_DAYS or open_issues(LABEL_URGENT):
        return
    if not dry_run:
        subprocess.run(["gh", "label", "create", LABEL_URGENT, "--color", "B60205",
                        "--description", "자동 공개 연속 실패"], capture_output=True)  # 이미 있으면 실패해도 무시
    create_issue(f"[긴급] auto-publish {len(days)}일 연속 실패 ({days[0]} ~ {days[-1]})",
                 f"성공 없이 {len(days)}일째 실패하고 있어 새 앵커가 공개되지 않습니다.\n\n"
                 f"- 최근 사유 코드: {reason}\n" + (f"- 실패 Issue: #{number}\n" if number else "")
                 + "\n실행이 성공하면 자동으로 닫힙니다.\n", LABEL_URGENT, dry_run)


def close_recovered(dry_run: bool):
    comment = "자동 공개 실행이 성공해 자동으로 닫습니다." + (f"\n\n실행: {run_url()}" if run_url() else "")
    for issue in open_issues(LABEL_FAILURE) + open_issues(LABEL_URGENT):
        if dry_run:
            print(f"[dry-run] #{issue['number']} 닫기")
            continue
        gh("issue", "close", str(issue["number"]), "--comment", comment)
        print(f"복구 확인 - Issue #{issue['number']} 닫음")


def ids_in_open_hold_issues() -> set:
    issues = json.loads(gh("issue", "list", "--label", LABEL_HOLD, "--state", "open",
                           "--limit", "200", "--json", "body"))
    return {m.group(1) for i in issues for m in ID_LINE_RE.finditer(i.get("body") or "")}


def parse_publish_log(log_text: str):
    """git log 본문들 -> (공개 ID 목록, {ID: 품질 코드}, 원본 소멸로 내린 ID 목록)."""
    published, quality = [], {}
    for m in COMMIT_LINE_RE.finditer(log_text):
        published.append(m.group(1))
        if m.group(2):
            quality[m.group(1)] = m.group(2)
    vanished = [m.group(1) for m in UNPUBLISH_LINE_RE.finditer(log_text) if m.group(2) == "SOURCE_VANISHED"]
    return published, quality, vanished


def weekly_issue(start: datetime, end: datetime, published: list, quality: dict, held: dict,
                 runs_total: int, runs_failed: int, vanished: list = ()):
    title = f"[auto-publish] 주간 요약 {start:%Y-%m-%d} ~ {end:%Y-%m-%d}"
    lines = [f"- 공개: {len(published)}건", f"- 품질 보정 후 공개: {len(quality)}건"]
    lines += [f"  - `{aid}` — {codes}" for aid, codes in sorted(quality.items())]
    lines.append(f"- 보류: {len(held)}건")
    lines += [f"  - `{aid}` — {codes}" for aid, codes in sorted(held.items())]
    lines.append(f"- 원본 소멸로 내림: {', '.join(f'`{aid}`' for aid in vanished) if vanished else '없음'}")
    lines.append(f"- 실행 실패: {'없음' if not runs_failed else f'{runs_failed}회'} (전체 실행 {runs_total}회)")
    return title, "\n".join(lines) + "\n"


def collect_weekly(now: datetime):
    start = now - timedelta(days=7)
    log_text = subprocess.run(
        ["git", "log", f"--since={start.isoformat()}", f"--grep=^{COMMIT_PREFIX} ", "--format=%B"],
        check=True, capture_output=True, text=True, encoding="utf-8").stdout
    published, quality, vanished = parse_publish_log(log_text)
    held = {}
    for i in json.loads(gh("issue", "list", "--label", LABEL_HOLD, "--state", "all", "--limit", "200",
                           "--json", "body,createdAt")):
        if datetime.fromisoformat(i["createdAt"].replace("Z", "+00:00")) >= start:
            for m in ID_LINE_RE.finditer(i.get("body") or ""):
                if m.group(1) not in published:  # 재시도로 나중에 공개된 앵커는 보류에서 뺀다
                    held[m.group(1)] = m.group(2).strip()
    runs = [r for r in json.loads(gh("run", "list", "--workflow", WORKFLOW, "--limit", "100",
                                     "--json", "conclusion,createdAt"))
            if datetime.fromisoformat(r["createdAt"].replace("Z", "+00:00")) >= start]
    failed = sum(1 for r in runs if r.get("conclusion") == "failure")
    return start, published, quality, held, len(runs), failed, vanished


def create_issue(title: str, body: str, label: str, dry_run: bool):
    """새 Issue 번호 (dry-run이면 None)."""
    if dry_run:
        print(f"[dry-run] {title}\n{body}")
        return None
    url = gh("issue", "create", "--title", title, "--body", body, "--label", label).strip()
    print(f"Issue 생성: {title}")
    return int(url.rstrip("/").rsplit("/", 1)[-1])


def weekly_issues_to_close(open_numbers, new_number) -> list:
    """열린 주간 요약 Issue 중 방금 만든 것을 뺀 나머지."""
    return sorted(n for n in open_numbers if n != new_number)


def close_comment(new_number: int) -> str:
    return f"다음 주간 요약 #{new_number} 생성으로 자동 종료"


def close_previous_weekly(new_number, dry_run: bool):
    issues = json.loads(gh("issue", "list", "--label", LABEL_WEEKLY, "--state", "open",
                           "--limit", "100", "--json", "number"))
    for n in weekly_issues_to_close([i["number"] for i in issues], new_number):
        if dry_run:
            print(f"[dry-run] 이전 주간 요약 #{n} 닫기")
            continue
        gh("issue", "close", str(n), "--comment", close_comment(new_number))
        print(f"이전 주간 요약 #{n} 닫음")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_hold = sub.add_parser("hold")
    p_hold.add_argument("--report", required=True)
    p_hold.add_argument("--dry-run", action="store_true")
    p_fail = sub.add_parser("failure")
    p_fail.add_argument("--report", required=True)
    p_fail.add_argument("--dry-run", action="store_true")
    p_ok = sub.add_parser("recovered")
    p_ok.add_argument("--dry-run", action="store_true")
    p_week = sub.add_parser("weekly")
    p_week.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.cmd == "hold":
        report = json.loads(open(args.report, encoding="utf-8").read())
        issue = hold_issue(report, ids_in_open_hold_issues())
        if issue is None:
            print("새로 보류된 앵커 없음: Issue를 만들지 않습니다.")
            return
        create_issue(*issue, LABEL_HOLD, args.dry_run)
    elif args.cmd == "failure":
        notify_failure(args.report, datetime.now(KST), args.dry_run)
    elif args.cmd == "recovered":
        close_recovered(args.dry_run)
    else:
        now = datetime.now(KST)
        start, published, quality, held, total, failed, vanished = collect_weekly(now)
        new_number = create_issue(*weekly_issue(start, now, published, quality, held, total, failed, vanished),
                                  LABEL_WEEKLY, args.dry_run)
        close_previous_weekly(new_number, args.dry_run)


if __name__ == "__main__":
    main()
