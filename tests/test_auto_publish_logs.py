"""
자동 공개 로그 규칙 검증: 공개 로그(stdout·stderr), 결과 JSON, 커밋 메시지, Issue 본문에
기사 제목·URL·본문, 원문 일치 문장, 생성 요약·관련성 문장, API 오류 원문이 나오지 않아야 한다.
가짜 vault와 가짜 모델 클라이언트를 쓰므로 네트워크·API 키가 필요 없다.
"""
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import anchor_safety as safety  # noqa: E402
import auto_publish  # noqa: E402
import auto_publish_github as notify  # noqa: E402
import export_direct_anchors as exporter  # noqa: E402
import unpublish_anchor  # noqa: E402

DATE = "2026-10-12"
PUBLISHED_DATE = "2026-10-10"

BODY_FILLER = ("현장 관계자는 이번 사업이 지역 제조업 경쟁력을 끌어올릴 것으로 기대한다고 밝혔다. "
               "회사는 내년 상반기까지 생산 라인 전체에 같은 방식을 확대 적용할 계획이다.")

# anchor_id -> (제목, 본문 앞부분, 모델 동작)
CASES = {
    "a0000001": ("울산 조선소 용접 로봇 도입 첫번째", "울산 동구 한 조선소가 용접 공정에 협동로봇 스무 대를 투입해 작업 시간을 크게 줄였다.", "good"),
    "a0000002": ("울산 석유화학 공장 디지털트윈 두번째", "울산 남구 석유화학 단지의 한 공장이 설비 전체를 가상공간에 옮긴 디지털트윈 시스템을 가동하기 시작했다.", "copy"),
    "a0000003": ("울산 자동차 부품사 AI 검사 세번째", "울산 북구 자동차 부품 협력사들이 영상 인공지능 기반 품질 검사 장비를 공동으로 구매하기로 했다.", "refusal"),
    "a0000004": ("울산 수소 충전 인프라 확대 네번째", "울산시는 수소 트럭 충전소 다섯 곳을 추가로 짓는 사업에 국비를 확보했다고 발표했다.", "error400"),
    "a0000005": ("울산 데이터센터 유치 협약 다섯번째", "울산시와 한 통신사가 인공지능 데이터센터 건립을 위한 업무협약을 맺고 부지 검토에 들어갔다.", "three"),
    "a0000006": ("울산 배터리 소재 공장 증설 여섯번째", "울산 울주군 배터리 소재 공장이 생산 능력을 두 배로 늘리는 증설 공사를 시작했다.", "longfirst"),
    "a0000007": ("울산 스마트팩토리 지원 일곱번째", "울산 중소 제조기업 서른 곳이 스마트팩토리 고도화 지원 사업 대상으로 새로 선정됐다.", "newline"),
    "a0000008": ("울산 산업AX 인재양성 여덟번째", "울산 지역 대학과 기업이 산업 인공지능 전환 실무 인재를 함께 길러내는 교육 과정을 열었다.", "badlabel"),
    "a0000009": ("울산 C:\\temp 로컬 경로 아홉번째", "울산 한 기업의 사례를 다룬 기사로 제목에 로컬 경로처럼 보이는 문자열이 들어 있다.", "good"),
    "a000000a": ("울산 공개 철회된 기사 열번째", "울산에서 있었던 일을 다룬 기사지만 공개를 철회해 다시 고르지 않아야 한다.", "good"),
}
EXCLUDED_ID = "a000000a"
ERROR_MESSAGE = "요청 거절 사유에 원문이 섞임: " + CASES["a0000004"][1]

GOOD = {
    "a0000001": "동구 조선소가 협동로봇을 용접 작업에 넣어 공정 시간을 단축했다.",
    "a0000005": "시와 통신사가 AI 데이터센터 건립 협약을 맺었다. 부지 검토가 시작됐다. 착공 시점은 미정이다.",
    "a0000006": "가" * 230 + ".",
    "a0000007": "중소 제조기업 30곳이 고도화 지원 대상이 됐다.\n지원은 연말까지 이어진다.",
    "a0000008": "지역 대학과 기업이 산업 AI 전환 실무 교육 과정을 공동 개설했다.",
    "a0000009": "한 기업 사례를 소개한 기사다.",
}
REASON = "울산 제조 현장의 AX 적용 사례로 참고할 수 있다."


def body_of(aid):
    return CASES[aid][1] + " " + BODY_FILLER


class FakeClient:
    def __init__(self):
        self.calls = {}
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **params):
        content = params["messages"][0]["content"]
        aid = next(a for a, (_, lead, _) in CASES.items() if lead in content)
        self.calls[aid] = self.calls.get(aid, 0) + 1
        mode = CASES[aid][2]
        if mode == "refusal":
            return SimpleNamespace(stop_reason="refusal", stop_details=SimpleNamespace(category="cyber"), content=[])
        if mode == "error400":
            request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
            raise anthropic.BadRequestError(ERROR_MESSAGE, response=httpx.Response(400, request=request), body=None)
        summary = body_of(aid)[:80] if mode == "copy" else GOOD[aid]
        label = "기타" if mode == "badlabel" else "울산 직접 관련"
        out = {"summary": summary, "relevance_type": label, "relevance_reason": REASON}
        return SimpleNamespace(stop_reason="end_turn", stop_details=None,
                               content=[SimpleNamespace(type="text", text=json.dumps(out, ensure_ascii=False))])


def make_vault(tmp_path: Path) -> Path:
    source = tmp_path / "vault" / "AX뉴스"
    folder = source / "2026" / DATE
    folder.mkdir(parents=True)
    for n, (aid, (title, _, _)) in enumerate(CASES.items(), 1):
        fm = (f"---\ntitle: '{title}'\ndate: {DATE}\nsource: 테스트일보\nsection: 기업·현장\ngrade: A\n"
              f"industries:\n- 조선\nurl: https://example.com/news/{aid}\nregion: 울산\n---\n")
        (folder / f"기사{n}_{aid}.md").write_text(fm + f"# {title}\n출처: 테스트일보\n\n{body_of(aid)}\n",
                                                encoding="utf-8")
    old = source / "2026" / PUBLISHED_DATE  # make_repo가 공개해 둔 앵커의 원본
    old.mkdir(parents=True)
    (old / "기존_b0000001.md").write_text(f"---\ntitle: '이미 공개된 앵커'\ndate: {PUBLISHED_DATE}\nregion: 울산\n---\n본문\n",
                                         encoding="utf-8")
    return source


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "daily").mkdir(parents=True)
    (repo / "config").mkdir()
    (repo / "config" / "auto_publish_exclude.txt").write_text(f"# 주석\n{EXCLUDED_ID}  # unpublished\n",
                                                               encoding="utf-8")
    old = {"anchor_id": "b0000001", "date": PUBLISHED_DATE, "title": "이미 공개된 앵커", "source": "테스트일보",
           "url": "https://example.com/old", "grade": "A", "section": "기업·현장", "industries": ["조선"],
           "tags": ["울산"], "summary": "이미 공개된 요약이다.", "ulsan_relevance": "울산 직접 관련: 참고.",
           "private_path": f"ax-vault-full/AX뉴스/2026/{PUBLISHED_DATE}/기존_b0000001.md"}
    (repo / "daily" / f"{PUBLISHED_DATE}.md").write_text(exporter.render_daily(PUBLISHED_DATE, [old]),
                                                         encoding="utf-8", newline="\n")
    (repo / "index.md").write_text("# 목차\n\n## 일자별 앵커\n\n(이전)\n\n## 운영 원칙\n\n- 원칙\n", encoding="utf-8")
    (repo / "README.md").write_text("# public-ax\n\n- 운영 현황: (이전)\n", encoding="utf-8")
    return repo


def forbidden_strings() -> list:
    out = [ERROR_MESSAGE, REASON]
    for aid, (title, _, _) in CASES.items():
        out += [title, f"https://example.com/news/{aid}"]
        body = body_of(aid)
        out += [body[i:i + 12] for i in range(0, len(body) - 12, 4)]  # 본문 조각
    for s in GOOD.values():
        out += [p for p in safety.split_sentences(safety.squash(s)) if len(p) >= 8]
    return out


def assert_no_leak(text: str):
    leaked = [s for s in forbidden_strings() if s in text]
    assert not leaked, f"공개 로그에 기사·요약 내용 {len(leaked)}건 유출"


@pytest.fixture
def published(tmp_path, capsys):
    source, repo = make_vault(tmp_path), make_repo(tmp_path)
    client = FakeClient()
    report_path, msg_path = tmp_path / "report.json", tmp_path / "commit.txt"
    rc = auto_publish.main(["--source", str(source), "--repo-root", str(repo), "--today", "2026-10-17",
                            "--write", "--report", str(report_path), "--commit-message", str(msg_path)],
                           client=client)
    captured = capsys.readouterr()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    return SimpleNamespace(rc=rc, out=captured.out + captured.err, report=report, client=client, repo=repo,
                           source=source, msg=msg_path.read_text(encoding="utf-8"), tmp=tmp_path)


def test_logs_report_commit_message_have_no_article_content(published):
    assert published.rc == 0
    assert_no_leak(published.out)
    assert_no_leak(json.dumps(published.report, ensure_ascii=False))
    assert_no_leak(published.msg)
    title, body = notify.hold_issue(published.report, set())
    assert_no_leak(title + body)


def test_publish_and_hold_decisions(published):
    pub = {p["id"]: p for p in published.report["published"]}
    held = {h["id"]: h["codes"] for h in published.report["held"]}
    assert set(pub) == {"a0000001", "a0000005", "a0000007", "a0000008"}
    assert held == {
        "a0000002": ["COPY_RUN:summary"],
        "a0000003": ["SUMMARY_REFUSAL"],
        "a0000004": ["SUMMARY_API_ERROR"],
        "a0000006": ["FIRST_SENTENCE_TOO_LONG:summary"],
        "a0000009": ["LOCAL_PATH"],
    }
    assert pub["a0000005"]["quality"] == ["TOO_MANY_SENTENCES:summary"]
    assert pub["a0000008"]["quality"] == ["RELEVANCE_LABEL:relevance"]
    assert pub["a0000001"]["quality"] == [] and pub["a0000007"]["quality"] == []
    assert EXCLUDED_ID not in pub and EXCLUDED_ID not in held and EXCLUDED_ID not in published.client.calls
    assert published.client.calls["a0000002"] == 3  # COPY_RUN은 3회 재생성 후 보류


def test_written_files(published):
    daily = (published.repo / "daily" / f"{DATE}.md").read_text(encoding="utf-8")
    assert safety.daily_text_problems(daily) == []
    for aid in ("a0000001", "a0000005", "a0000007", "a0000008"):
        assert f"- 앵커 ID: {aid}" in daily
    for aid in ("a0000002", "a0000003", "a0000004", "a0000006", "a0000009", EXCLUDED_ID):
        assert aid not in daily
    assert "anchor_count: 4" in daily
    assert "부지 검토가 시작됐다. 착공" not in daily  # 3문장 -> 2문장으로 잘림
    assert "- 울산 AX 관련성: 울산 정책 참고사례: " in daily  # 라벨 보정
    assert "고도화 지원 대상이 됐다. 지원은" in daily  # 줄바꿈 정리
    assert "| 2026-10-12 | 4 |" in (published.repo / "index.md").read_text(encoding="utf-8")
    assert "2 files, 5 anchors" in (published.repo / "README.md").read_text(encoding="utf-8")


def test_commit_message_lists_ids_and_roundtrips_to_weekly(published):
    first, *rest = published.msg.splitlines()
    assert first == "auto-publish 2026-10-17: 4 anchors"
    ids, quality, vanished = notify.parse_publish_log(published.msg)
    assert sorted(ids) == ["a0000001", "a0000005", "a0000007", "a0000008"]
    assert quality == {"a0000005": "TOO_MANY_SENTENCES:summary", "a0000008": "RELEVANCE_LABEL:relevance"}
    assert vanished == [] and published.report["unpublished"] == []


def test_second_run_no_new_means_no_commit(published, capsys):
    before = {f.name: f.read_text(encoding="utf-8") for f in (published.repo / "daily").glob("*.md")}
    msg_path = published.tmp / "commit2.txt"
    client = FakeClient()
    rc = auto_publish.main(["--source", str(published.source), "--repo-root", str(published.repo),
                            "--today", "2026-10-18", "--write", "--commit-message", str(msg_path)], client=client)
    out = capsys.readouterr().out
    assert rc == 0 and not msg_path.exists()
    assert before == {f.name: f.read_text(encoding="utf-8") for f in (published.repo / "daily").glob("*.md")}
    assert set(client.calls) == {"a0000002", "a0000003", "a0000004", "a0000006", "a0000009"}  # 보류분만 재시도
    assert_no_leak(out)


def test_hold_issue_dedupes_already_reported(published):
    assert notify.hold_issue(published.report, {h["id"] for h in published.report["held"]}) is None
    title, body = notify.hold_issue(published.report, {"a0000002"})
    assert "a0000002" not in body and "a0000003" in body and "보류 4건" in title


def test_weekly_issue_body_only_ids_and_codes():
    from datetime import datetime
    title, body = notify.weekly_issue(datetime(2026, 10, 12), datetime(2026, 10, 19), ["a0000001"],
                                      {"a0000001": "TOO_LONG:summary"}, {"a0000002": "COPY_RUN:summary"}, 7, 1,
                                      ["b0000001"])
    assert "공개: 1건" in body and "보류: 1건" in body and "실행 실패: 1회" in body
    assert "- 원본 소멸로 내림: `b0000001`" in body
    assert "- 원본 소멸로 내림: 없음" in notify.weekly_issue(datetime(2026, 10, 12), datetime(2026, 10, 19),
                                                       [], {}, {}, 7, 0)[1]
    assert_no_leak(title + body)


def _run(source, repo, tmp_path, client, today="2026-10-17"):
    report, msg = tmp_path / f"report-{today}.json", tmp_path / f"msg-{today}.txt"
    rc = auto_publish.main(["--source", str(source), "--repo-root", str(repo), "--today", today, "--write",
                            "--report", str(report), "--commit-message", str(msg)], client=client)
    return rc, json.loads(report.read_text(encoding="utf-8")), (msg.read_text(encoding="utf-8") if msg.exists() else None)


def test_vanished_source_is_unpublished_and_excluded(tmp_path, capsys):
    source, repo = make_vault(tmp_path), make_repo(tmp_path)
    (source / "2026" / PUBLISHED_DATE / "기존_b0000001.md").unlink()  # 다른 기사의 related로 병합된 경우
    rc, report, msg = _run(source, repo, tmp_path, FakeClient())
    out = capsys.readouterr()
    assert rc == 0
    assert report["unpublished"] == [{"id": "b0000001", "daily": f"daily/{PUBLISHED_DATE}.md",
                                      "reason": "SOURCE_VANISHED"}]
    assert not (repo / "daily" / f"{PUBLISHED_DATE}.md").exists()  # 남은 블록 0개 -> 파일 삭제
    assert "| 2026-10-10 |" not in (repo / "index.md").read_text(encoding="utf-8")
    assert "1 files, 4 anchors" in (repo / "README.md").read_text(encoding="utf-8")
    exclude = (repo / "config" / "auto_publish_exclude.txt").read_text(encoding="utf-8")
    assert "b0000001  # unpublished 2026-10-17 SOURCE_VANISHED" in exclude
    assert msg.splitlines()[0] == "auto-publish 2026-10-17: 4 anchors, 1 unpublished"
    assert notify.parse_publish_log(msg)[2] == ["b0000001"]
    assert "b0000001" not in notify.parse_publish_log(msg)[0]
    assert "UNPUBLISH b0000001 daily/2026-10-10.md SOURCE_VANISHED" in out.out
    assert "이미 공개된 앵커" not in out.out + out.err + msg
    assert_no_leak(out.out + out.err + msg)

    # 다음 실행: 신규도 내림도 없으면 커밋 메시지를 만들지 않는다
    rc, report, msg = _run(source, repo, tmp_path, FakeClient(), today="2026-10-18")
    assert rc == 0 and msg is None and report["unpublished"] == []


def test_too_many_vanished_fails_without_changes(tmp_path, capsys):
    source, repo = make_vault(tmp_path), make_repo(tmp_path)
    extra = [_anchor(f"d000000{i}", "2026-10-11") for i in range(1, 6)]  # vault에 없는 공개 앵커 5건 추가
    (repo / "daily" / "2026-10-11.md").write_text(exporter.render_daily("2026-10-11", extra), encoding="utf-8",
                                                  newline="\n")
    (source / "2026" / PUBLISHED_DATE / "기존_b0000001.md").unlink()  # 합계 6건 소멸
    before = {p: p.read_text(encoding="utf-8") for p in repo.rglob("*") if p.is_file()}
    client = FakeClient()
    rc, report, msg = _run(source, repo, tmp_path, client)
    out = capsys.readouterr().out
    assert rc == 1 and report == {"error": "VANISHED_TOO_MANY", "vanished_count": 6} and msg is None
    assert "ERROR VANISHED_TOO_MANY count=6" in out
    assert before == {p: p.read_text(encoding="utf-8") for p in repo.rglob("*") if p.is_file()}
    assert client.calls == {}  # 요약 생성도 하지 않음

    # 정확히 5건이면 내린다
    (repo / "daily" / f"{PUBLISHED_DATE}.md").unlink()
    rc, report, _ = _run(source, repo, tmp_path, FakeClient())
    assert rc == 0 and sorted(u["id"] for u in report["unpublished"]) == [f"d000000{i}" for i in range(1, 6)]


def _git_vault_with_deletions(tmp_path, n):
    """공개 앵커 n건이 vault에서 삭제 커밋으로 지워진 상태. (source, repo)"""
    source, repo = make_vault(tmp_path), make_repo(tmp_path)
    ids = [f"d00000{i:02d}" for i in range(1, n + 1)]
    (repo / "daily" / "2026-10-11.md").write_text(
        exporter.render_daily("2026-10-11", [_anchor(i, "2026-10-11") for i in ids]), encoding="utf-8", newline="\n")

    def git(*args):
        subprocess.run(["git", "-C", str(source), "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)

    git("init", "-q")
    files = [source / "2026" / f"병합된 기사_{i}.md" for i in ids]
    for f in files:
        f.write_text("x", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "add")
    for f in files:
        f.unlink()
    return source, repo, ids, git


def test_many_vanished_with_delete_commit_are_unpublished(tmp_path, capsys):
    source, repo, ids, git = _git_vault_with_deletions(tmp_path, 9)
    # 삭제 커밋 전(작업 폴더에서만 없음 = 체크아웃 이상)이면 실패
    rc, report, msg = _run(source, repo, tmp_path, FakeClient())
    assert rc == 1 and report == {"error": "VANISHED_TOO_MANY", "vanished_count": 9} and msg is None
    # 삭제 커밋이 있으면(정상 병합) 내리고 계속 진행
    git("add", "-A")
    git("commit", "-q", "-m", "merge")
    rc, report, msg = _run(source, repo, tmp_path, FakeClient())
    out = capsys.readouterr()
    assert rc == 0 and [u["id"] for u in report["unpublished"]] == ids and report["published"]
    assert "병합된 기사" not in out.out + out.err + msg
    assert_no_leak(out.out + out.err + msg)


def test_vanished_over_confirmed_cap_fails(tmp_path):
    source, repo, _, git = _git_vault_with_deletions(tmp_path, auto_publish.MAX_VANISHED_CONFIRMED + 1)
    git("add", "-A")
    git("commit", "-q", "-m", "merge")
    rc, report, msg = _run(source, repo, tmp_path, FakeClient())
    assert rc == 1 and report["error"] == "VANISHED_TOO_MANY" and msg is None


def test_exception_prints_type_only(tmp_path, capsys, monkeypatch):
    secret = CASES["a0000001"][1]

    def boom(*a, **k):
        raise ValueError(secret)

    monkeypatch.setattr(auto_publish, "run", boom)
    rc = auto_publish.main(["--source", str(tmp_path)], client=FakeClient())
    out = capsys.readouterr()
    assert rc == 1 and "ERROR ValueError" in out.out
    assert secret not in out.out + out.err


def test_missing_source_does_not_print_path(tmp_path, capsys):
    missing = tmp_path / "숨겨야할경로"
    rc = auto_publish.main(["--source", str(missing)], client=FakeClient())
    out = capsys.readouterr()
    assert rc == 2 and "SOURCE_MISSING" in out.out and "숨겨야할경로" not in out.out + out.err


def test_copy_run_threshold_is_50():
    body = "가나다라마바사아자차" * 10
    assert not [c for c, _, _ in safety.text_issues(body[:49] + ".", "관련.", body) if c == "COPY_RUN"]
    assert [c for c, _, _ in safety.text_issues(body[:50] + ".", "관련.", body) if c == "COPY_RUN"]


def test_truncate_sentences():
    assert safety.truncate_sentences("하나다. 둘이다. 셋이다.", 2, 200) == "하나다. 둘이다."
    assert safety.truncate_sentences("가" * 201 + ".", 2, 200) is None
    assert safety.truncate_sentences("가" * 150 + ". " + "나" * 80 + ".", 2, 200) == "가" * 150 + "."


def _anchor(aid, date=DATE):
    return {"anchor_id": aid, "date": date, "title": f"제목 {aid}", "source": "테스트일보",
            "url": f"https://example.com/{aid}", "grade": "A", "section": "기업·현장", "industries": ["조선"],
            "tags": ["울산", "조선"], "summary": "요약.", "ulsan_relevance": "울산 직접 관련: 이유.",
            "private_path": f"ax-vault-full/AX뉴스/2026/{date}/기사_{aid}.md"}


def test_remove_block_renumbers_and_recounts():
    a, b, c = _anchor("c0000001"), _anchor("c0000002"), _anchor("c0000003")
    full = exporter.render_daily(DATE, [a, b, c])
    assert unpublish_anchor.remove_block(full, "c0000002") == (exporter.render_daily(DATE, [a, c]), True)
    assert unpublish_anchor.remove_block(full, "c0000003") == (exporter.render_daily(DATE, [a, b]), True)
    assert unpublish_anchor.remove_block(exporter.render_daily(DATE, [a]), "c0000001") == (None, True)
    assert unpublish_anchor.remove_block(full, "ffffffff") == (full, False)


def test_unpublish_writes_index_readme_exclude(tmp_path, capsys):
    repo = make_repo(tmp_path)
    (repo / "daily" / f"{DATE}.md").write_text(
        exporter.render_daily(DATE, [_anchor("c0000001"), _anchor("c0000002")]), encoding="utf-8", newline="\n")
    assert unpublish_anchor.unpublish("c0000001", repo, write=True, today="2026-10-17") == 0
    daily = (repo / "daily" / f"{DATE}.md").read_text(encoding="utf-8")
    assert "c0000001" not in daily and "### 1. 제목 c0000002" in daily and "anchor_count: 1" in daily
    assert "| 2026-10-12 | 1 |" in (repo / "index.md").read_text(encoding="utf-8")
    assert "2 files, 2 anchors" in (repo / "README.md").read_text(encoding="utf-8")
    exclude = (repo / "config" / "auto_publish_exclude.txt").read_text(encoding="utf-8")
    assert "c0000001  # unpublished 2026-10-17" in exclude
    assert unpublish_anchor.unpublish("c0000002", repo, write=True) == 0  # 마지막 블록 -> 파일 삭제
    assert not (repo / "daily" / f"{DATE}.md").exists()
    assert "제목 c0000001" not in capsys.readouterr().out


def test_unpublish_reason_code_in_exclude(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "daily" / f"{DATE}.md").write_text(
        exporter.render_daily(DATE, [_anchor("c0000001"), _anchor("c0000002")]), encoding="utf-8", newline="\n")
    assert unpublish_anchor.unpublish("c0000001", repo, write=True, today="2026-10-24",
                                      reason="SCOPE_TIGHTENED") == 0
    exclude = (repo / "config" / "auto_publish_exclude.txt").read_text(encoding="utf-8")
    assert "c0000001  # unpublished 2026-10-24 SCOPE_TIGHTENED" in exclude


def test_region_only_needs_ulsan_in_evidence_or_loc():
    sel = exporter.selector
    base = {"title": "현대차 자율주행 트럭 실증", "industries": ["자동차"], "region": "울산", "ulsan_score": 8, "core": 1}
    assert sel.classify(base)[0] == "B1"
    assert sel.classify({**base, "evidence": "현대차-자율트럭-울산물류노선"})[0] == "A"
    assert sel.classify({**base, "loc": "울산 북구"})[0] == "A"
    assert sel.classify({**base, "evidence": "현대차-자율트럭-화성시", "core": 0})[0] == "B1"  # 제목 기업 키워드
    assert sel.classify({**base, "title": "울산 공장 AI 전환"})[0] == "A"  # 제목 울산은 그대로 A


def test_weekly_closes_only_previous_issues():
    assert notify.weekly_issues_to_close([1, 5, 9], 9) == [1, 5]
    assert notify.weekly_issues_to_close([3], None) == [3]  # dry-run: 새 Issue 없음
    assert notify.weekly_issues_to_close([], 4) == []
    assert notify.close_comment(12) == "다음 주간 요약 #12 생성으로 자동 종료"
    assert_no_leak(notify.close_comment(12))


def test_since_option_reaches_backfilled_articles(tmp_path):
    source, repo = make_vault(tmp_path), make_repo(tmp_path)
    (repo / "daily" / "2026-12-31.md").write_text(
        exporter.render_daily("2026-12-31", [_anchor("b0000001", "2026-12-31")]), encoding="utf-8", newline="\n")
    _, report, _ = _run(source, repo, tmp_path, FakeClient())
    assert report["since"] == "2026-12-24" and report["candidates"] == 0
    path = tmp_path / "since.json"
    assert auto_publish.main(["--source", str(source), "--repo-root", str(repo), "--since", DATE,
                              "--report", str(path)], client=FakeClient()) == 0
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["since"] == DATE and report["candidates"] > 0


def _fail_run(rid, created, conclusion="failure"):
    return {"databaseId": rid, "createdAt": created, "conclusion": conclusion}


def test_failed_days_counts_kst_dates_since_last_success():
    runs = [_fail_run(5, "2026-12-16T14:45:00Z", ""), _fail_run(4, "2026-12-15T23:40:00Z"),  # 둘 다 KST 12-16
            _fail_run(3, "2026-12-14T19:54:00Z"), _fail_run(2, "2026-12-14T04:00:00Z", "success"),
            _fail_run(1, "2026-12-13T04:00:00Z")]
    assert notify.failed_days(runs, "2026-12-16", "5") == ["2026-12-15", "2026-12-16"]


def test_failure_reason_never_copies_free_text(tmp_path):
    p = tmp_path / "r.json"
    assert notify.failure_reason(str(p)) == ("UNKNOWN", None)
    p.write_text(json.dumps({"error": CASES["a0000001"][1]}), encoding="utf-8")
    assert notify.failure_reason(str(p)) == ("UNKNOWN", None)
    p.write_text(json.dumps({"error": "VANISHED_TOO_MANY", "vanished_count": 9}), encoding="utf-8")
    assert notify.failure_reason(str(p)) == ("VANISHED_TOO_MANY", 9)


def test_failure_comments_then_urgent_once_then_recovers(tmp_path, monkeypatch, capsys):
    from datetime import datetime
    report = tmp_path / "r.json"
    issues, runs, calls = [], [], []

    def fake_gh(*args):
        if args[:2] == ("run", "list"):
            return json.dumps(runs)
        if args[:2] == ("issue", "list"):
            label = args[args.index("--label") + 1]
            return json.dumps([i for i in issues if i["label"] == label])
        calls.append((args[1], args[2] if args[1] != "create" else args[args.index("--title") + 1]))
        if args[1] == "create":
            issues.append({"number": len(issues) + 1, "title": args[args.index("--title") + 1],
                           "label": args[args.index("--label") + 1]})
            return f"https://example.com/issues/{len(issues)}\n"
        return ""

    monkeypatch.setattr(notify, "gh", fake_gh)
    monkeypatch.setattr(notify.subprocess, "run", lambda *a, **k: None)

    def fail(day, reason):
        report.write_text(json.dumps({"error": reason}), encoding="utf-8")
        notify.notify_failure(str(report), datetime(2026, 12, day, 13, tzinfo=notify.KST), False)
        runs.append(_fail_run(day, f"2026-12-{day:02d}T04:00:00Z"))

    fail(5, "VANISHED_TOO_MANY")
    fail(6, "VANISHED_TOO_MANY")
    assert calls == [("create", "[auto-publish] 실행 실패 2026-12-05 (VANISHED_TOO_MANY)"), ("comment", "1")]
    calls.clear()
    fail(7, "APIError")  # 다른 사유면 새 Issue, 3일째면 긴급 1건
    assert calls == [("create", "[auto-publish] 실행 실패 2026-12-07 (APIError)"),
                     ("create", "[긴급] auto-publish 3일 연속 실패 (2026-12-05 ~ 2026-12-07)")]
    calls.clear()
    fail(8, "VANISHED_TOO_MANY")  # 긴급 Issue가 열려 있으면 다시 만들지 않음
    assert calls == [("comment", "1")]
    calls.clear()
    notify.close_recovered(False)
    assert calls == [("close", "1"), ("close", "2"), ("close", "3")]
    assert_no_leak(capsys.readouterr().out)
