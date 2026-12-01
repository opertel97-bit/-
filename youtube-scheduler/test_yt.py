"""오프라인 테스트 (유튜브/Claude 에 실제로 접속하지 않음).  실행: python -m unittest test_yt"""
import io
import json
from contextlib import redirect_stdout
import tempfile
import unittest
from datetime import date, datetime, time
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import yt

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 11, 5, 12, 0, tzinfo=KST)


def row(vid, **kw):
    r = {c: "" for c in yt.COLUMNS}
    r.update(video_id=vid, current_title=f"쇼츠 {vid}", current_privacy="private", is_short="Y", duration_sec="40")
    r.update(kw)
    return r


def video(vid, privacy="private", publish_at=None, title=None, tags=None):
    st = {"privacyStatus": privacy, "selfDeclaredMadeForKids": False, "embeddable": True, "uploadStatus": "processed"}
    if publish_at:
        st["publishAt"] = publish_at
    sn = {"title": title or f"쇼츠 {vid}", "description": "", "categoryId": "24", "defaultLanguage": "ko"}
    if tags:
        sn["tags"] = tags
    return {"id": vid, "snippet": sn, "status": st}


class FakeYouTube:
    """videos().list / videos().update 만 흉내내는 가짜 API."""

    def __init__(self, videos, fail=None):
        self.store = {v["id"]: v for v in videos}
        self.updates = []
        self.fail = fail or {}

    def videos(self):
        return self

    def list(self, part, id, maxResults=50):
        items = [json.loads(json.dumps(self.store[i])) for i in id.split(",") if i in self.store]
        return SimpleNamespace(execute=lambda: {"items": items})

    def update(self, part, body):
        def run():
            if body["id"] in self.fail:
                err = Exception("boom")
                err.content = json.dumps({"error": {"message": "nope", "errors": [{"reason": self.fail[body["id"]]}]}}).encode()
                raise err
            self.updates.append((part, body))
            v = self.store[body["id"]]
            for k in ("snippet", "status"):
                if k in body:
                    v[k].update(body[k])
            return v
        return SimpleNamespace(execute=run)


class TimeTests(unittest.TestCase):
    def test_parse_and_convert(self):
        dt = yt.parse_local("2026/11/10 18:00", KST)
        self.assertEqual(yt.to_api_time(dt), "2026-11-10T09:00:00Z")
        self.assertEqual(yt.fmt_local(yt.parse_api_time("2026-11-10T09:00:00.000Z"), KST), "2026-11-10 18:00")

    def test_duration(self):
        self.assertEqual(yt.iso_duration_seconds("PT1M5S"), 65)
        self.assertEqual(yt.iso_duration_seconds("PT2H"), 7200)
        self.assertEqual(yt.iso_duration_seconds(""), 0)


class ScheduleTests(unittest.TestCase):
    def test_fills_empty_slots_in_order_and_skips_taken(self):
        rows = [row("a"), row("b", publish_at="2026-11-10 20:00"), row("c"), row("d", current_privacy="public"), row("e")]
        times = [time(18), time(20), time(22)]
        changes = yt.plan_schedule(rows, date(2026, 11, 10), times, KST, NOW)
        got = {r["video_id"]: r["publish_at"] for r in rows}
        self.assertEqual(got["a"], "2026-11-10 18:00")
        self.assertEqual(got["b"], "2026-11-10 20:00")  # 이미 있던 시간 유지
        self.assertEqual(got["c"], "2026-11-10 22:00")  # 20:00 은 b 가 사용 중
        self.assertEqual(got["d"], "")  # 공개 영상은 예약 대상 아님
        self.assertEqual(got["e"], "2026-11-11 18:00")
        self.assertEqual(len(changes), 3)

    def test_skips_past_slots(self):
        rows = [row("a")]
        yt.plan_schedule(rows, date(2026, 11, 5), [time(9), time(12), time(18)], KST, NOW)
        self.assertEqual(rows[0]["publish_at"], "2026-11-05 18:00")

    def test_overwrite_reassigns(self):
        rows = [row("a", publish_at="2026-12-01 18:00"), row("b", publish_at="2026-12-01 20:00")]
        yt.plan_schedule(rows, date(2026, 11, 10), [time(19)], KST, NOW, overwrite=True)
        self.assertEqual([r["publish_at"] for r in rows], ["2026-11-10 19:00", "2026-11-11 19:00"])


class CheckTests(unittest.TestCase):
    def levels(self, r):
        return [(lvl, msg) for _, lvl, msg in yt.check_rows([r], KST, NOW)]

    def test_errors(self):
        self.assertTrue(any("제목이" in m for _, m in self.levels(row("a", new_title="가" * 101))))
        self.assertTrue(any("< >" in m for _, m in self.levels(row("a", new_title="<특가>"))))
        self.assertTrue(any("지났" in m for _, m in self.levels(row("a", publish_at="2026-11-01 18:00"))))
        self.assertTrue(any("비공개" in m for _, m in self.levels(row("a", current_privacy="unlisted", publish_at="2026-12-01 18:00"))))
        self.assertTrue(any("60개" in m for _, m in self.levels(row("a", new_description=" ".join(f"#t{i}" for i in range(61))))))

    def test_duplicate_time_warns(self):
        rows = [row("a", publish_at="2026-12-01 18:00"), row("b", publish_at="2026-12-01 18:00")]
        probs = yt.check_rows(rows, KST, NOW)
        self.assertEqual([p[1] for p in probs], ["WARN"])

    def test_clean_row(self):
        self.assertEqual(self.levels(row("a", new_title="좋은 제목", new_description="본문\n\n#shorts", publish_at="2026-12-01 18:00")), [])


class ComposeTests(unittest.TestCase):
    cfg = {"writing": {"fixed_hashtags": ["#shorts"], "max_generated_hashtags": 2, "description_footer": "전체 영상은 채널에서!",
                       "default_tags": ["채널"], "max_generated_tags": 3}}

    def test_description_topic_hashtags_first(self):
        d = yt.compose_description("본문입니다.", ["췌장암 증상", "#shorts", "초과"], self.cfg)
        self.assertEqual(d, "본문입니다.\n\n전체 영상은 채널에서!\n\n#췌장암증상 #shorts")

    def test_existing_body_not_duplicated(self):
        body = "기존 설명\n\n전체 영상은 채널에서!\n#췌장암"
        d = yt.compose_description(body, ["췌장암", "소화불량"], self.cfg)
        self.assertEqual(d, body + "\n\n#소화불량 #shorts")

    def test_tags(self):
        self.assertEqual(yt.compose_tags(["고양이", "#채널", "밈", "버려짐"], self.cfg), "채널, 고양이, 밈")


class ApplyTests(unittest.TestCase):
    def run_apply(self, rows, fake, execute=True, limit=None):
        saved = []
        stats = yt.apply_rows(fake, rows, yt.select_rows(rows, SimpleNamespace(only=None)), KST, NOW, execute, limit,
                              save=lambda rs: saved.append(True), confirm=lambda n: True)
        return stats, saved

    def test_dry_run_changes_nothing(self):
        fake = FakeYouTube([video("a")])
        stats, _ = self.run_apply([row("a", new_title="새 제목", publish_at="2026-11-10 18:00")], fake, execute=False)
        self.assertEqual(stats["planned"], 1)
        self.assertEqual(fake.updates, [])

    def test_schedule_and_metadata(self):
        fake = FakeYouTube([video("a")])
        r = row("a", new_title="새 제목", new_description="설명\n\n#shorts", new_tags="고양이, 밈", publish_at="2026-11-10 18:00")
        stats, saved = self.run_apply([r], fake)
        self.assertEqual(stats["ok"], 1)
        part, body = fake.updates[0]
        self.assertEqual(part, "snippet,status")
        self.assertEqual(body["snippet"], {"title": "새 제목", "description": "설명\n\n#shorts", "categoryId": "24",
                                           "tags": ["고양이", "밈"], "defaultLanguage": "ko"})
        self.assertEqual(body["status"]["privacyStatus"], "private")
        self.assertEqual(body["status"]["publishAt"], "2026-11-10T09:00:00Z")
        self.assertFalse(body["status"]["selfDeclaredMadeForKids"])
        self.assertTrue(r["apply_status"].startswith("완료"))
        # 다시 실행하면 이미 같으므로 아무것도 안 보냄 (중복 방지)
        stats2, _ = self.run_apply([r], fake)
        self.assertEqual(stats2["planned"], 0)
        self.assertEqual(len(fake.updates), 1)

    def test_schedule_only_sends_status_part(self):
        fake = FakeYouTube([video("a")])
        self.run_apply([row("a", publish_at="2026-11-10 18:00")], fake)
        self.assertEqual(fake.updates[0][0], "status")

    def test_never_schedules_public_video(self):
        fake = FakeYouTube([video("a", privacy="public")])
        stats, _ = self.run_apply([row("a", publish_at="2026-11-10 18:00")], fake)  # plan 상 private 이어도 실제 상태로 재확인
        self.assertEqual(fake.updates, [])
        self.assertEqual(stats["planned"], 0)

    def test_limit_and_failure_recorded(self):
        fake = FakeYouTube([video("a"), video("b"), video("c")], fail={"a": "forbidden"})
        rows = [row(v, new_title=f"새 {v}") for v in "abc"]
        stats, _ = self.run_apply(rows, fake, limit=2)
        self.assertEqual((stats["ok"], stats["failed"]), (1, 1))
        self.assertIn("forbidden", rows[0]["apply_status"])
        self.assertEqual(rows[2]["apply_status"], "")  # limit 밖은 손대지 않음

    def test_quota_stops_loop(self):
        fake = FakeYouTube([video("a"), video("b")], fail={"a": "quotaExceeded"})
        stats, _ = self.run_apply([row("a", new_title="x"), row("b", new_title="y")], fake)
        self.assertEqual(fake.updates, [])
        self.assertEqual(stats["failed"], 1)


class CsvTests(unittest.TestCase):
    def test_roundtrip_keeps_korean_and_newlines(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "plan.csv"
            rows = [row("a", new_title="제목, 쉼표", new_description="첫 줄\n\n#쇼츠")]
            yt.save_plan(rows, p)
            self.assertTrue(p.read_bytes().startswith(b"\xef\xbb\xbf"))  # 엑셀용 BOM
            self.assertEqual(yt.load_plan(p)[0]["new_description"], "첫 줄\n\n#쇼츠")
            self.assertEqual(yt.load_plan(p)[0]["new_title"], "제목, 쉼표")


class FakeClaude:
    def __init__(self, items):
        self.items, self.calls = items, []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kw):
        self.calls.append(kw)
        text = json.dumps({"items": self.items})
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text=text)])


BASE_CFG = {"channel": {"name": "운동과 건강함"}, "writing": {"fixed_hashtags": ["#shorts"]}, "claude": {}}


class ClaudeTests(unittest.TestCase):
    def test_schema_has_no_title_by_default(self):
        props = yt.gen_schema(BASE_CFG)["properties"]["items"]["items"]["properties"]
        self.assertNotIn("title", props)
        cfg = {**BASE_CFG, "writing": {"generate_title": True}}
        self.assertIn("title", yt.gen_schema(cfg)["properties"]["items"]["items"]["properties"])
        self.assertNotIn("새 제목", yt.build_system_prompt(BASE_CFG))

    def test_call_claude_parses_structured_output(self):
        fake = FakeClaude([{"video_id": "a", "target_viewer": "50대", "description": "D", "hashtags": ["#x"], "tags": ["y"]}])
        out = yt.call_claude(fake, BASE_CFG, [{"video_id": "a"}])
        self.assertEqual(out[0]["description"], "D")
        self.assertEqual(fake.calls[0]["model"], "claude-opus-5-5")
        self.assertEqual(fake.calls[0]["output_config"]["format"]["type"], "json_schema")

    def test_refusal_raises(self):
        client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(
            create=lambda **kw: SimpleNamespace(stop_reason="refusal", content=[]))))
        with self.assertRaises(yt.UserError):
            yt.call_claude(client, BASE_CFG, [])

    def test_generate_keeps_titles_and_existing_description(self):
        import anthropic
        with tempfile.TemporaryDirectory() as d:
            plan = Path(d) / "plan.csv"
            yt.save_plan([row("a", current_title="췌장암, 이 증상 놓치면 늦습니다"), row("b")], plan)
            (Path(d) / "videos_cache.json").write_text(json.dumps({"b": {"snippet": {"description": "직접 쓴 설명"}}}), encoding="utf-8")
            fake = FakeClaude([
                {"video_id": "a", "target_viewer": "소화불량 50대", "description": "새 본문", "hashtags": ["췌장암", "소화불량", "건강정보"], "tags": ["췌장암 초기증상"]},
                {"video_id": "b", "target_viewer": "x", "description": "버려질 본문", "hashtags": ["무릎운동"], "tags": ["무릎"]},
            ])
            cfg = {**BASE_CFG, "plan_file": str(plan)}
            orig = anthropic.Anthropic
            anthropic.Anthropic = lambda: fake
            try:
                yt.cmd_generate(cfg, SimpleNamespace(include_long=False, overwrite=False, only=None, limit=None))
            finally:
                anthropic.Anthropic = orig
            a, b = yt.load_plan(plan)
            self.assertEqual(a["new_title"], "")  # 제목은 건드리지 않음
            self.assertEqual(a["new_description"], "새 본문\n\n#췌장암 #소화불량 #건강정보 #shorts")
            self.assertEqual(a["new_tags"], "췌장암 초기증상")
            self.assertEqual(b["new_description"], "직접 쓴 설명\n\n#무릎운동 #shorts")
            self.assertIn("췌장암, 이 증상", fake.calls[0]["messages"][0]["content"])


class ImportExportTests(unittest.TestCase):
    TEXT = """
  a|새 본문입니다.|#췌장암 #췌장암증상 #shorts|췌장암, 췌장암 증상
b|버려질 본문|#남성호르몬 #남성건강 #shorts|남성호르몬
zzz|plan 에 없음|#x|y
깨진 줄
"""

    def test_parse_and_merge_keeps_existing_description(self):
        items = yt.parse_import_lines(self.TEXT)
        self.assertEqual(set(items), {"a", "b", "zzz"})
        rows = [row("a"), row("b")]
        cache = {"b": {"snippet": {"description": "기존 설명\n#남성건강"}}}
        filled, kept, missing = yt.import_rows(rows, items, cache)
        self.assertEqual((filled, kept, missing), (2, 1, ["zzz"]))
        self.assertEqual(rows[0]["new_description"], "새 본문입니다.\n\n#췌장암 #췌장암증상 #shorts")
        self.assertEqual(rows[0]["new_tags"], "췌장암, 췌장암 증상")
        self.assertEqual(rows[1]["new_description"], "기존 설명\n#남성건강\n\n#남성호르몬 #shorts")
        # 두 번 실행해도 같은 결과
        yt.import_rows(rows, items, cache)
        self.assertEqual(rows[1]["new_description"], "기존 설명\n#남성건강\n\n#남성호르몬 #shorts")

    def test_cli_export_then_import(self):
        with tempfile.TemporaryDirectory() as d:
            plan = Path(d) / "plan.csv"
            yt.save_plan([row("a", current_title="제목A"), row("b", current_title="제목B", new_description="이미 씀")], plan)
            cfg = {"plan_file": str(plan), "writing": {}}
            yt.cmd_export(cfg, SimpleNamespace(all=False))
            self.assertEqual((Path(d) / "for_claude.txt").read_text(encoding="utf-8"), "a|제목A\n")
            (Path(d) / "tags.txt").write_text("a|본문|#태그 #shorts|태그", encoding="utf-8")
            yt.cmd_import(cfg, SimpleNamespace(file=None))
            a, b = yt.load_plan(plan)
            self.assertEqual(a["new_description"], "본문\n\n#태그 #shorts")
            self.assertEqual(b["new_description"], "이미 씀")
            self.assertFalse((Path(d) / "tags.txt").exists())  # 처리 후 보관용 이름으로 바뀜


class CalendarTests(unittest.TestCase):
    def vids(self):
        def v(vid, title, dur, privacy, publish_at=None, published=None):
            st = {"privacyStatus": privacy}
            if publish_at:
                st["publishAt"] = publish_at
            return {"id": vid, "snippet": {"title": title, "publishedAt": published or "2026-11-01T00:00:00Z"},
                    "status": st, "contentDetails": {"duration": dur}}
        return {
            "L1": v("L1", "롱폼 예약", "PT25M", "private", "2026-11-12T11:00:00Z"),
            "S1": v("S1", "쇼츠 예약 </script>", "PT40S", "private", "2026-11-11T12:00:00Z"),
            "P1": v("P1", "공개된 쇼츠", "PT30S", "public", published="2026-11-09T22:00:00Z"),
            "D1": v("D1", "초안 롱폼", "PT10M", "private"),
            "D2": v("D2", "초안 쇼츠", "PT20S", "private"),
            "U1": v("U1", "일부공개", "PT20S", "unlisted"),
        }

    def test_events(self):
        events, undated = yt.calendar_events(self.vids(), KST, 180)
        got = [(e["id"], e["kind"], e["state"], e["date"], e["time"]) for e in events]
        self.assertEqual(got, [
            ("P1", "short", "published", "2026-11-10", "07:00"),
            ("S1", "short", "scheduled", "2026-11-11", "21:00"),
            ("L1", "long", "scheduled", "2026-11-12", "20:00"),
        ])
        self.assertEqual(undated, {"long": 1, "short": 1})

    def test_content_label(self):
        L = yt.content_label
        self.assertEqual(L('"벌어진 틈 메워달라고 하지 마세요" 밥 먹을 때마다… (임정민 원장 1부)'), "임정민 원장 1부")
        self.assertEqual(L("마운자로, 살만 빠지는 줄 아셨나요? (비만당뇨센터장 김용진1부)"), "김용진 1부")
        self.assertEqual(L("“혈당 96이 244까지” (당뇨딸 오은영 님 통합본)"), "오은영 님 통합본")
        self.assertEqual(L("소변은 찝찝하고 (비뇨기 전문의 유정완 원장) - 이전버전"), "유정완 원장")
        self.assertEqual(L("“좋은 것만 챙겨 먹으면 될까?” (강형창 원장 특집) - 비공개"), "강형창 원장 특집")
        self.assertEqual(L("거북목, 굽은 등 집에서 '이 동작'으로 잡아보세요 #건강"), "")
        self.assertEqual(L("“돈 안드는 방법들입니다” 약 없이 7가지 방법 ｜가장 쉽게 (양혁용 원장 2부)"), "양혁용 원장 2부")

    def test_calendar_plan(self):
        def v(title, at):
            return {"snippet": {"title": title}, "status": {"privacyStatus": "private", "publishAt": at},
                    "contentDetails": {"duration": "PT25M"}}
        vids = {
            "Y1": v("야간뇨 (비뇨기 전문의 유정완 원장 통합본)", "2026-11-22T11:00:00Z"),
            "Y2": v("남성호르몬 (비뇨기 전문의 유정완 선생님)", "2026-11-28T11:00:00Z"),
            "K1": v("매일 먹던 (강형창 원장 통합본)", "2026-11-26T11:00:00Z"),
        }
        events, _ = yt.calendar_events(vids, KST, 180)
        plan = """# 메모
추가|2026-11-22 20:00|박용택 원장 1부
이동|2026-11-22|유정완|2026-11-28
이동|11/28|유정완|11/30
추가|11/26|박용택 원장 2부
이동|2026-12-05|유정완|2026-12-10
아무말
"""
        shown, notes = yt.apply_calendar_plan(events, plan, date(2026, 11, 19))
        where = {(e["id"], e.get("plan")): e["date"] for e in shown}
        self.assertEqual(where[("Y1", "moved")], "2026-11-28")  # 22 → 28
        self.assertEqual(where[("Y2", "moved")], "2026-11-30")  # 원래 28일 것만 30일로 (이어서 밀리지 않음)
        self.assertEqual(where[("Y1", "ghost")], "2026-11-22")
        self.assertEqual(where[("K1", None)], "2026-11-26")      # 옮기지 않은 영상은 그대로
        new = [e for e in shown if e.get("plan") == "new"]
        self.assertEqual([(e["date"], e["time"], e["who"]) for e in new],
                         [("2026-11-22", "20:00", "박용택 원장 1부"), ("2026-11-26", "20:00", "박용택 원장 2부")])
        warns = [n["text"] for n in notes if n["level"] == "warn"]
        self.assertTrue(any("12/5" in w and "없어요" in w for w in warns))  # 없는 영상 이동
        self.assertTrue(any("아무말" in w for w in warns))                   # 잘못 적은 줄
        self.assertTrue(any("11/26" in w and "롱폼 2개" in w for w in warns))  # 같은 날 롱폼 2개
        self.assertEqual(len([e for e in events if e.get("plan")]), 0)        # 원본은 그대로
        tray = [{"id": "PARK1", "title": "무릎 (박용택 원장 1부)", "who": "박용택 원장 1부", "kind": "long", "state": "unscheduled", "date": "", "time": ""}]
        linked, notes2 = yt.apply_calendar_plan(events, "추가|11/22 20:00|박용택 원장 1부\n추가|11/26|박용택 원장 2부", date(2026, 11, 19), tray)
        park = [e for e in linked if e.get("plan") == "new"]
        self.assertEqual([(e["id"], e["date"], e.get("unsched")) for e in park], [("PARK1", "2026-11-22", True), ("", "2026-11-26", None)])
        self.assertEqual(tray, [])  # 연결된 영상은 '예약 안 된 롱폼' 칸에서 빠짐
        self.assertTrue(any("빈 블록" in n["text"] for n in notes2 if n["level"] == "warn"))
        html = yt.render_calendar(shown, {"long": 0, "short": 0}, "채널", NOW, 0, notes)
        self.assertIn('"plan": [', html)

    def test_video_list_lines(self):
        lines = yt.video_list_lines(self.vids(), KST, 180, "short")
        self.assertEqual(lines[0], "1. 2026-11-11 21:00 | 예약 | 쇼츠 예약 </script>")
        self.assertEqual(len(lines), 4)
        self.assertTrue(any("| 공개 | 공개된 쇼츠" in l for l in lines))
        self.assertEqual(len(yt.video_list_lines(self.vids(), KST, 180, "long")), 2)

    def test_render_escapes_script(self):
        events, undated = yt.calendar_events(self.vids(), KST, 180)
        html = yt.render_calendar(events, undated, "운동과 건강함", NOW)
        self.assertNotIn("/*__DATA__*/null", html)
        self.assertEqual(html.count("</script>"), 1)  # 제목 속 </script> 는 이스케이프됨
        self.assertIn("운동과 건강함", html)


class CalendarWatchTests(unittest.TestCase):
    def test_watch_picks_up_studio_changes(self):
        base = CalendarTests().vids()
        changed = json.loads(json.dumps(base))
        changed["D1"]["status"]["publishAt"] = "2026-11-20T09:00:00Z"  # 스튜디오에서 새로 예약
        calls = []

        class Fake:
            def videos(self):
                def lst(**kw):
                    calls.append(kw["id"])
                    ids = kw["id"].split(",")
                    return SimpleNamespace(execute=lambda: {"items": [changed[i] for i in ids if i in changed]})
                return SimpleNamespace(list=lst)

        with tempfile.TemporaryDirectory() as d:
            cfg = {"plan_file": str(Path(d) / "plan.csv"), "timezone": "Asia/Seoul", "shorts_max_seconds": 180}
            videos = dict(base)
            out, longs, _ = yt.write_calendar(cfg, videos, "운동과 건강함", 60)
            self.assertEqual(longs, 1)
            self.assertIn('"refresh": 60', out.read_text(encoding="utf-8"))
            buf = io.StringIO()
            with redirect_stdout(buf):
                yt.watch_calendar(cfg, Fake(), videos, "운동과 건강함", 60, sleep=lambda s: None, rounds=2)
            html = out.read_text(encoding="utf-8")
            self.assertIn("2026-11-20", html)  # 새 예약이 달력에 반영됨
            self.assertEqual(len(calls), 2)  # 영상 50개 이하 → 갱신 1번에 API 1번
            self.assertEqual(videos["D1"]["status"]["publishAt"], "2026-11-20T09:00:00Z")
            yt.write_calendar(cfg, videos, "운동과 건강함", 0)
            self.assertIn('"refresh": 0', out.read_text(encoding="utf-8"))

    def test_watch_survives_api_error(self):
        class Boom:
            def videos(self):
                def lst(**kw):
                    raise RuntimeError("network down")
                return SimpleNamespace(list=lst)

        with tempfile.TemporaryDirectory() as d:
            cfg = {"plan_file": str(Path(d) / "plan.csv"), "timezone": "Asia/Seoul", "shorts_max_seconds": 180}
            buf = io.StringIO()
            with redirect_stdout(buf):
                yt.watch_calendar(cfg, Boom(), CalendarTests().vids(), "채널", 60, sleep=lambda s: None, rounds=1)
            self.assertIn("갱신 실패", buf.getvalue())


class RescheduleTests(unittest.TestCase):
    class Fake:
        def __init__(self, videos):
            self.v, self.updated = videos, []

        def videos(self):
            def lst(part, id):
                return SimpleNamespace(execute=lambda: {"items": [dict(self.v[i], id=i) for i in id.split(",") if i in self.v]})

            def upd(part, body):
                return SimpleNamespace(execute=lambda: self.updated.append(body))
            return SimpleNamespace(list=lst, update=upd)

    def test_parse_and_apply(self):
        text = """# 메모
https://youtu.be/AAAAAAAAAA1|2026-11-28 20:00|유정완 통합본
BBBBBBBBBB2|2026-11-22 20:00|박용택 1부
CCCCCCCCCC3|2026-11-30 20:00|이미 공개
DDDDDDDDDD4|2026-11-19 20:00|이미 같음
EEEEEEEEEE5|2026-11-01 20:00|과거
잘못된 줄
"""
        items, errors = yt.parse_reschedule(text, KST)
        self.assertEqual(len(items), 5)
        self.assertEqual(errors, ["잘못된 줄"])
        st = lambda **kw: {"status": dict(kw), "snippet": {"title": "t"}}
        fake = self.Fake({
            "AAAAAAAAAA1": st(privacyStatus="private", publishAt="2026-11-22T11:00:00Z", selfDeclaredMadeForKids=False),
            "BBBBBBBBBB2": st(privacyStatus="private"),
            "CCCCCCCCCC3": st(privacyStatus="public"),
            "DDDDDDDDDD4": st(privacyStatus="private", publishAt="2026-11-19T11:00:00Z"),
            "EEEEEEEEEE5": st(privacyStatus="private"),
            "FFFFFFFFFF6": st(privacyStatus="unlisted"),
        })
        items.append(("FFFFFFFFFF6", yt.parse_local("2026-12-05 20:00", KST), "박용택 3부 (일부공개)"))
        with redirect_stdout(io.StringIO()):
            stats = yt.run_reschedule(fake, items, KST, NOW, confirm=lambda n: False)
        self.assertEqual(fake.updated, [])  # 취소하면 아무것도 안 바뀜
        self.assertEqual(stats["planned"], 3)
        with redirect_stdout(io.StringIO()):
            stats = yt.run_reschedule(fake, items, KST, NOW, confirm=lambda n: True)
        got = {b["id"]: b["status"] for b in fake.updated}
        self.assertEqual(set(got), {"AAAAAAAAAA1", "BBBBBBBBBB2", "FFFFFFFFFF6"})
        self.assertEqual(got["FFFFFFFFFF6"], {"privacyStatus": "private", "publishAt": "2026-12-05T11:00:00Z"})  # 일부공개 → 예약
        self.assertEqual(got["AAAAAAAAAA1"], {"privacyStatus": "private", "publishAt": "2026-11-28T11:00:00Z", "selfDeclaredMadeForKids": False})
        self.assertEqual(got["BBBBBBBBBB2"]["publishAt"], "2026-11-22T11:00:00Z")
        self.assertEqual((stats["ok"], stats["skipped"]), (3, 3))

    def test_find_by_name(self):
        def v(title, privacy="private", at=None):
            st = {"privacyStatus": privacy}
            if at:
                st["publishAt"] = at
            return {"snippet": {"title": title}, "status": st}
        vids = {
            "A1": v("“나이 탓으로 넘긴 ‘이 변화’” (강형창 원장 특집)", at="2026-11-26T11:00:00Z"),
            "A2": v("“나이 탓으로 넘긴 ‘이 변화’” (강형창 원장 특집) - 비공개"),
            "B1": v("무릎 (박용택 원장 1부)", "unlisted"),
            "C1": v("“좋은 것만 챙겨 먹으면 될까?” (강형창 원장 특집)", at="2026-12-01T11:00:00Z"),
            "P1": v("공개됨 (박용택 원장 1부)", "public"),
        }
        text = """나이 탓으로 넘긴|2026-12-01 20:00
박용택 원장 1부|2026-11-22 20:00
강형창 원장 특집|2026-12-06 20:00
없는 영상|2026-12-06 20:00
"""
        items, errors = yt.parse_reschedule(text, KST, vids)
        self.assertEqual([i[0] for i in items], ["A1", "B1"])  # 예약된 쪽 우선, 공개된 영상은 제외
        self.assertEqual(len(errors), 2)
        self.assertIn("여러 영상", errors[0])  # 특집 2개 (둘 다 예약) → 제목 일부로 구분해야 함
        self.assertIn("없어요", errors[1])

    def test_unscheduled_tray(self):
        vids = {
            "L1": {"snippet": {"title": "무릎 (박용택 원장 2부)"}, "status": {"privacyStatus": "private"}, "contentDetails": {"duration": "PT20M"}},
            "L2": {"snippet": {"title": "무릎 (박용택 원장 1부)"}, "status": {"privacyStatus": "private"}, "contentDetails": {"duration": "PT20M"}},
            "L3": {"snippet": {"title": "예약됨"}, "status": {"privacyStatus": "private", "publishAt": "2026-11-22T11:00:00Z"}, "contentDetails": {"duration": "PT20M"}},
            "S1": {"snippet": {"title": "쇼츠"}, "status": {"privacyStatus": "private"}, "contentDetails": {"duration": "PT40S"}},
            "U1": {"snippet": {"title": "무릎 (박용택 원장 3부)"}, "status": {"privacyStatus": "unlisted"}, "contentDetails": {"duration": "PT20M"}},
            "P9": {"snippet": {"title": "공개됨"}, "status": {"privacyStatus": "public"}, "contentDetails": {"duration": "PT20M"}},
        }
        self.assertEqual([e["who"] for e in yt.unscheduled_longs(vids, 180)], ["박용택 원장 1부", "박용택 원장 2부", "박용택 원장 3부"])


class UploadListTests(unittest.TestCase):
    class Fake:
        def __init__(self, playlist_pages, search_pages, search_fail=False):
            self.pl, self.sp, self.fail, self.search_calls = playlist_pages, search_pages, search_fail, 0

        def channels(self):
            return SimpleNamespace(list=lambda **kw: SimpleNamespace(execute=lambda: {"items": [
                {"snippet": {"title": "운동과 건강함"}, "contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}]}))

        def playlistItems(self):
            def lst(pageToken=None, **kw):
                i = int(pageToken or 0)
                resp = {"items": [{"contentDetails": {"videoId": v}} for v in self.pl[i]]}
                if i + 1 < len(self.pl):
                    resp["nextPageToken"] = str(i + 1)
                return SimpleNamespace(execute=lambda: resp)
            return SimpleNamespace(list=lst)

        def search(self):
            def lst(pageToken=None, **kw):
                self.search_calls += 1
                if self.fail:
                    def boom():
                        e = Exception("x")
                        e.content = b'{"error":{"message":"quota","errors":[{"reason":"quotaExceeded"}]}}'
                        raise e
                    return SimpleNamespace(execute=boom)
                i = int(pageToken or 0)
                resp = {"items": [{"id": {"videoId": v}} for v in self.sp[i]]}
                if i + 1 < len(self.sp):
                    resp["nextPageToken"] = str(i + 1)
                return SimpleNamespace(execute=lambda: resp)
            return SimpleNamespace(list=lst)

    def test_dedupes_and_adds_missing_recent_videos(self):
        fake = self.Fake([["a", "b", "a"], ["c", "b"]], [["NEW1", "a", "NEW2"], ["b", "c"], ["NEVER"]])
        title, ids = yt.list_upload_ids(fake)
        self.assertEqual(title, "운동과 건강함")
        self.assertEqual(ids, ["a", "b", "c", "NEW1", "NEW2", "NEVER"])
        self.assertEqual(fake.search_calls, 3)  # 누락이 흩어져 있으므로 검색은 끝까지

    def test_search_failure_keeps_upload_list(self):
        fake = self.Fake([["a", "a", "b"]], [], search_fail=True)
        _, ids = yt.list_upload_ids(fake)
        self.assertEqual(ids, ["a", "b"])


class RobustListingTests(unittest.TestCase):
    def test_all_my_videos_requeries_previously_seen_ids(self):
        with tempfile.TemporaryDirectory() as d:
            plan = Path(d) / "plan.csv"
            yt.save_plan([row("OLD_SHORT")], plan)
            (Path(d) / "videos_cache.json").write_text(json.dumps({"OLD_LONG": {}, "GONE": {}}), encoding="utf-8")
            asked = []
            orig_list, orig_get = yt.list_upload_ids, yt.get_videos
            yt.list_upload_ids = lambda y: ("ch", ["a"])
            def fake_get(y, ids):
                asked.extend(ids)
                return {i: {"id": i} for i in ids if i != "GONE"}
            yt.get_videos = fake_get
            try:
                title, videos = yt.all_my_videos(None, {"plan_file": str(plan)})
            finally:
                yt.list_upload_ids, yt.get_videos = orig_list, orig_get
            self.assertEqual(asked, ["a", "OLD_SHORT", "OLD_LONG", "GONE"])
            self.assertEqual(set(videos), {"a", "OLD_SHORT", "OLD_LONG"})

    def test_premiere_counts_as_scheduled(self):
        v = {"P": {"snippet": {"title": "프리미어 롱폼", "liveBroadcastContent": "upcoming", "publishedAt": "2026-11-09T00:00:00Z"},
                   "status": {"privacyStatus": "public"}, "contentDetails": {"duration": "PT30M"},
                   "liveStreamingDetails": {"scheduledStartTime": "2026-11-30T10:00:00Z"}}}
        events, _ = yt.calendar_events(v, KST, 180)
        self.assertEqual([(e["state"], e["date"], e["time"], e["kind"]) for e in events], [("scheduled", "2026-11-30", "19:00", "long")])


class CommentTests(unittest.TestCase):
    class Fake:
        def __init__(self, videos, comments):
            self.v, self.c, self.posted = videos, comments, []

        def channels(self):
            return SimpleNamespace(list=lambda **kw: SimpleNamespace(execute=lambda: {"items": [{"id": "MYCH"}]}))

        def videos(self):
            return SimpleNamespace(list=lambda part, id: SimpleNamespace(execute=lambda: {
                "items": [dict(self.v[i], id=i) for i in id.split(",") if i in self.v]}))

        def commentThreads(self):
            def lst(videoId, **kw):
                items = [{"snippet": {"topLevelComment": {"snippet": {"authorChannelId": {"value": a}}}}} for a in self.c.get(videoId, [])]
                return SimpleNamespace(execute=lambda: {"items": items})

            def ins(part, body):
                return SimpleNamespace(execute=lambda: self.posted.append(body["snippet"]))
            return SimpleNamespace(list=lst, insert=ins)

    def test_comments_only_new_public_videos_once(self):
        pub = {"status": {"privacyStatus": "public"}}
        rows = [
            row("A", publish_at="2026-11-05 08:00"),             # 공개, 댓글 없음 -> 기본 문구
            row("B", publish_at="2026-11-05 11:00"),             # 공개, 이미 채널 댓글 -> 건너뜀
            row("C", publish_at="2026-11-05 09:00", comment="풀영상은 11/30 공개 예정이에요!"),  # 직접 쓴 문구
            row("D", publish_at="2026-11-05 10:00", comment="-"),  # 댓글 안 담
            row("E", publish_at="2026-11-05 11:30"),             # 시간은 지났지만 아직 비공개 -> 다음에
            row("F", publish_at="2026-11-06 08:00"),             # 아직 미래
            row("G", publish_at="2026-10-20 08:00"),             # 너무 오래됨
        ]
        fake = self.Fake({"A": pub, "B": pub, "C": pub, "D": pub, "E": {"status": {"privacyStatus": "private"}}},
                         {"B": ["someone", "MYCH"], "A": ["viewer"]})
        texts = ["문구1", "문구2"]
        stats = yt.run_comments(fake, rows, KST, NOW, 3, texts, execute=False)
        self.assertEqual(fake.posted, [])  # 미리보기에선 안 담
        stats = yt.run_comments(fake, rows, KST, NOW, 3, texts, execute=True)
        got = {(p["videoId"], p["topLevelComment"]["snippet"]["textOriginal"]) for p in fake.posted}
        self.assertEqual({v for v, _ in got}, {"A", "C"})
        self.assertIn(("C", "풀영상은 11/30 공개 예정이에요!"), got)
        self.assertIn(dict(got)["A"], texts)
        self.assertEqual((stats["posted"], stats["done"], stats["waiting"]), (2, 1, 1))

    def test_longform_comments_post_once_and_move_to_done(self):
        pub, priv = {"status": {"privacyStatus": "public"}, "snippet": {"title": "롱폼"}}, {"status": {"privacyStatus": "private"}}
        fake = self.Fake({"LONGAAAAAA1": pub, "LONGBBBBBB2": priv, "LONGCCCCCC3": pub}, {"LONGCCCCCC3": ["MYCH"]})
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "longform_comments.txt"
            f.write_text(yt.LONG_COMMENT_HELP
                         + "https://youtu.be/LONGAAAAAA1|임정민 원장님 1부 공개! 구독 부탁드려요!\\n2부도 곧 올라와요\n"
                         + "LONGBBBBBB2|아직 예약 중인 영상\n"
                         + "https://www.youtube.com/watch?v=LONGCCCCCC3|이미 댓글 단 영상\n", encoding="utf-8")
            stats = yt.run_longform_comments(fake, f, execute=False, channel_id="MYCH")
            self.assertEqual(fake.posted, [])
            stats = yt.run_longform_comments(fake, f, execute=True, channel_id="MYCH")
            self.assertEqual([p["videoId"] for p in fake.posted], ["LONGAAAAAA1"])
            self.assertEqual(fake.posted[0]["topLevelComment"]["snippet"]["textOriginal"], "임정민 원장님 1부 공개! 구독 부탁드려요!\n2부도 곧 올라와요")
            self.assertEqual((stats["posted"], stats["waiting"], stats["done"]), (1, 1, 1))
            left = f.read_text(encoding="utf-8")
            self.assertIn("LONGBBBBBB2", left)  # 아직 공개 전 → 남겨둠
            self.assertNotIn("LONGAAAAAA1", left)
            self.assertNotIn("LONGCCCCCC3", left)
            self.assertTrue(left.startswith("#"))
            self.assertIn("LONGAAAAAA1", (Path(d) / "longform_comments_done.txt").read_text(encoding="utf-8"))
            yt.run_longform_comments(fake, f, execute=True, channel_id="MYCH")
            self.assertEqual(len(fake.posted), 1)  # 다시 달지 않음

    def test_longform_comments_missing_file(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(yt.run_longform_comments(None, Path(d) / "x.txt", True)["posted"], 0)

    def test_studio_scheduled_shorts_are_included(self):
        def v(title, dur, **st):
            return {"snippet": {"title": title, "publishedAt": st.pop("pub", "2026-10-01T00:00:00Z")}, "status": st, "contentDetails": {"duration": dur}}
        rows = [row("A", publish_at="2026-11-05 08:00")]
        cache = {
            "A": v("이미 plan.csv 에 있음", "PT40S", privacyStatus="private", publishAt="2026-11-04T23:00:00Z"),
            "S1": v("스튜디오 예약 쇼츠", "PT40S", privacyStatus="private", publishAt="2026-11-05T00:00:00Z"),
            "S2": v("아직 미래", "PT40S", privacyStatus="private", publishAt="2026-11-06T09:00:00Z"),
            "L1": v("롱폼", "PT20M", privacyStatus="private", publishAt="2026-11-05T09:00:00Z"),
        }
        recent = {"S3": v("검색으로 찾은 공개 쇼츠", "PT50S", privacyStatus="public", pub="2026-11-05T01:00:00Z"),
                  "OLD": v("오래된 쇼츠", "PT50S", privacyStatus="public", pub="2026-10-01T01:00:00Z")}
        extra = yt.extra_short_rows(rows, cache, recent, KST, NOW, 3, 180)
        self.assertEqual({r["video_id"]: r["publish_at"] for r in extra}, {"S1": "2026-11-05 09:00", "S3": "2026-11-05 10:00"})
        self.assertTrue(all(r["is_short"] == "Y" and r["comment"] == "" for r in extra))

    def test_quick_check_uses_no_api_when_nothing_due(self):
        rows = [row("A", publish_at="2026-11-05 11:55"), row("B", publish_at="2026-11-05 09:00"), row("C", publish_at="2026-11-05 13:00")]
        cache = {"S1": {"snippet": {"title": "스튜디오 예약"}, "status": {"privacyStatus": "private", "publishAt": "2026-11-05T02:58:00Z"},
                        "contentDetails": {"duration": "PT40S"}}}
        got = yt.quick_candidates(rows, cache, KST, NOW, 3, 180, done={"B"})
        self.assertEqual({r["video_id"] for r in got}, {"A", "S1"})  # B 는 이미 댓글 · C 는 아직 미래
        self.assertEqual(yt.quick_candidates(rows, cache, KST, NOW, 3, 180, done={"A", "B", "S1"}), [])

    def test_done_ids_recorded_and_skipped(self):
        pub = {"status": {"privacyStatus": "public"}}
        rows = [row("A", publish_at="2026-11-05 08:00"), row("B", publish_at="2026-11-05 09:00"), row("W", publish_at="2026-11-05 11:00")]
        fake = self.Fake({"A": pub, "B": pub, "W": {"status": {"privacyStatus": "private"}}}, {"B": ["MYCH"]})
        done = set()
        with redirect_stdout(io.StringIO()):
            yt.run_comments(fake, rows, KST, NOW, 3, ["문구"], True, done)
        self.assertEqual(done, {"A", "B"})  # 단 것 + 이미 있던 것 · 공개 전(W)은 다음에 다시
        with redirect_stdout(io.StringIO()):
            yt.run_comments(fake, rows, KST, NOW, 3, ["문구"], True, done)
        self.assertEqual(len(fake.posted), 1)

    def test_scope_check(self):
        self.assertTrue(yt.has_scopes([yt.SCOPE_MANAGE], need_comments=False))
        self.assertFalse(yt.has_scopes([yt.SCOPE_MANAGE], need_comments=True))
        self.assertTrue(yt.has_scopes(yt.ALL_SCOPES, need_comments=True))


class ReplyTests(unittest.TestCase):
    @staticmethod
    def thread(cid, vid, author, text, when, replies=()):
        return {"id": cid, "snippet": {"videoId": vid, "topLevelComment": {"id": cid, "snippet": {
            "authorChannelId": {"value": author}, "authorDisplayName": author, "textDisplay": text, "publishedAt": when}}},
            "replies": {"comments": [{"snippet": {"authorChannelId": {"value": a}}} for a in replies]}}

    class Fake:
        def __init__(self, pages):
            self.pages, self.posted = pages, []

        def channels(self):
            return SimpleNamespace(list=lambda **kw: SimpleNamespace(execute=lambda: {"items": [{"id": "MYCH"}]}))

        def videos(self):
            return SimpleNamespace(list=lambda part, id: SimpleNamespace(execute=lambda: {
                "items": [{"id": i, "snippet": {"title": "췌장암 | 신호"}} for i in id.split(",")]}))

        def commentThreads(self):
            def lst(pageToken=None, **kw):
                i = int(pageToken or 0)
                resp = {"items": self.pages[i]}
                if i + 1 < len(self.pages):
                    resp["nextPageToken"] = str(i + 1)
                return SimpleNamespace(execute=lambda: resp)
            return SimpleNamespace(list=lst)

        replied = ()  # 이미 채널 답글이 달린 댓글 ID

        def comments(self):
            def lst(parentId, **kw):
                items = [{"snippet": {"authorChannelId": {"value": "MYCH"}}}] if parentId in self.replied else []
                return SimpleNamespace(execute=lambda: {"items": items})
            return SimpleNamespace(insert=lambda part, body: SimpleNamespace(execute=lambda: self.posted.append(body["snippet"])), list=lst)

    def test_fetch_unanswered(self):
        t = self.thread
        fake = self.Fake([[
            t("c1", "v1", "viewer1", "저도 등이\n아파요", "2026-11-05T02:00:00Z"),
            t("c2", "v1", "MYCH", "채널 댓글", "2026-11-05T01:00:00Z"),
            t("c3", "v2", "viewer2", "감사합니다", "2026-11-04T00:00:00Z", replies=["MYCH"]),
        ], [
            t("c4", "v2", "viewer3", "좋아요", "2026-11-03T00:00:00Z", replies=["viewer9"]),
            t("c5", "v2", "viewer4", "오래된 댓글", "2026-10-01T00:00:00Z"),
        ]])
        got = yt.fetch_unanswered(fake, "MYCH", NOW, 7)
        self.assertEqual([g["id"] for g in got], ["c1", "c4"])

    def test_export_and_import_flow(self):
        with tempfile.TemporaryDirectory() as d:
            plan = Path(d) / "plan.csv"
            cfg = {"plan_file": str(plan), "timezone": "Asia/Seoul"}
            fake = self.Fake([[self.thread("c1", "v1", "viewer1", "저도 | 그래요\n정말", "2026-11-10T00:00:00Z")]])
            orig = yt.get_service
            yt.get_service = lambda *a, **k: fake
            try:
                yt.cmd_replies(cfg, SimpleNamespace(do_import=False, days=30, yes=True, video=None, limit=None, delay=0))
                todo = (Path(d) / "replies_todo.txt").read_text(encoding="utf-8").splitlines()
                self.assertEqual(todo[1], "c1|췌장암 ｜ 신호|viewer1|저도 ｜ 그래요 정말")
                yt.cmd_replies(cfg, SimpleNamespace(do_import=True, days=7, yes=True, video=None, limit=None, delay=0))  # 빈 replies.txt 생성
                self.assertEqual(fake.posted, [])
                (Path(d) / "replies.txt").write_text("c1|공감합니다. 원장님께서는 꾸준한 관리가 중요하다고 하셨어요.\nc9|-\n", encoding="utf-8")
                yt.cmd_replies(cfg, SimpleNamespace(do_import=True, days=7, yes=True, video=None, limit=None, delay=0))
            finally:
                yt.get_service = orig
            self.assertEqual(fake.posted, [{"parentId": "c1", "textOriginal":
                "공감합니다. 원장님께서는 꾸준한 관리가 중요하다고 하셨어요.\n\n" + yt.DEFAULT_REPLY_FOOTER}])
            self.assertFalse((Path(d) / "replies.txt").exists())  # 두 번 달리지 않게 보관용 이름으로 바뀜


class ReplyBatchTests(unittest.TestCase):
    def test_video_mode_ignores_age(self):
        t = ReplyTests.thread
        fake = ReplyTests.Fake([[t("old", "v1", "viewer", "예전 댓글", "2025-01-01T00:00:00Z")]])
        self.assertEqual(yt.fetch_unanswered(fake, "MYCH", NOW, 7), [])
        self.assertEqual([x["id"] for x in yt.fetch_unanswered(fake, "MYCH", NOW, 7, video_id="v1")], ["old"])

    def test_limit_keeps_rest_for_next_time(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "replies.txt"
            src.write_text("a|첫째 답글\\n둘째 줄\nb|-\nc|셋째 답글\nd|넷째 답글\n", encoding="utf-8")
            fake = ReplyTests.Fake([[]])
            sleeps = []
            ok = yt.import_replies(fake, src, ["끝인사1", "끝인사2"], limit=2, delay=3, yes=True, tz=KST, sleep=sleeps.append)
            self.assertEqual(ok, 1)
            self.assertEqual(fake.posted[0]["parentId"], "a")
            self.assertTrue(fake.posted[0]["textOriginal"].startswith("첫째 답글\n둘째 줄\n\n끝인사"))
            self.assertEqual(sleeps, [])  # 1개뿐이라 간격 없음
            self.assertEqual(yt.parse_replies(src.read_text(encoding="utf-8")), [("c", "셋째 답글"), ("d", "넷째 답글")])
            ok = yt.import_replies(fake, src, ["끝인사"], limit=None, delay=3, yes=True, tz=KST, sleep=sleeps.append)
            self.assertEqual((ok, sleeps), (2, [3]))
            self.assertFalse(src.exists())
            self.assertEqual([p["parentId"] for p in fake.posted], ["a", "c", "d"])

    def test_footer_not_duplicated(self):
        self.assertEqual(yt.with_footer("고마워요\n\n끝인사", ["끝인사"]), "고마워요\n\n끝인사")

    def test_transcript(self):
        class Fake:
            def captions(self):
                return SimpleNamespace(
                    list=lambda **kw: SimpleNamespace(execute=lambda: {"items": [
                        {"id": "asr", "snippet": {"language": "ko", "trackKind": "asr"}},
                        {"id": "en", "snippet": {"language": "en", "trackKind": "standard"}},
                        {"id": "ko", "snippet": {"language": "ko", "trackKind": "standard"}}]}),
                    download_media=lambda id, tfmt: SimpleNamespace(execute=lambda: (
                        "1\n00:00:01,000 --> 00:00:02,000\n" + id + " 자막\n").encode()))

            def videos(self):
                return SimpleNamespace(list=lambda part, id: SimpleNamespace(execute=lambda: {"items": [{"id": id, "snippet": {"title": "롱폼"}}]}))
        with tempfile.TemporaryDirectory() as d:
            orig = yt.get_service
            yt.get_service = lambda *a, **k: Fake()
            try:
                yt.cmd_transcript({"plan_file": str(Path(d) / "plan.csv")}, SimpleNamespace(video="https://youtu.be/DJPMelNUU-w"))
            finally:
                yt.get_service = orig
            self.assertEqual((Path(d) / "transcript_DJPMelNUU-w.txt").read_text(encoding="utf-8"), "# 롱폼\nko 자막\n")


class TranscriptBatchTests(unittest.TestCase):
    SRT = ("1\n00:00:01,000 --> 00:00:03,000\n안녕하세요\n\n2\n00:00:03,000 --> 00:00:05,000\n안녕하세요\n오늘은\n\n"
           "3\n00:00:25,000 --> 00:00:27,000\n암 이야기\n\n4\n01:02:03,000 --> 01:02:05,000\n<c>마무리</c>\n")

    def test_paragraphs(self):
        self.assertEqual(yt.srt_to_paragraphs(self.SRT),
                         "[00:01] 안녕하세요 오늘은\n[00:25] 암 이야기\n[1:02:03] 마무리")

    def test_scheduled_batch(self):
        def v(title, privacy, at=None, dur="PT20M"):
            st = {"privacyStatus": privacy}
            if at:
                st["publishAt"] = at
            return {"snippet": {"title": title}, "status": st, "contentDetails": {"duration": dur}}
        vids = {
            "K4AAAAAAAAA": v("암 (강형창 원장 특집)", "private", "2026-12-06T11:00:00Z"),
            "P1AAAAAAAAA": v("무릎 (박용택 원장 1부)", "private", "2026-11-22T11:00:00Z"),
            "NOCAPAAAAAA": v("자막 없음 (임정민 원장 4부)", "private", "2026-12-08T11:00:00Z"),
            "PUBAAAAAAAA": v("공개됨 (임정민 원장 1부)", "public"),
            "DRAFTAAAAAA": v("초안 (박용택 원장 2부)", "unlisted"),
            "SHORTAAAAAA": v("쇼츠", "private", "2026-11-23T11:00:00Z", "PT40S"),
        }
        calls = []
        srt = self.SRT

        class Fake:
            def captions(self):
                def lst(part, videoId):
                    calls.append(videoId)
                    items = [] if videoId == "NOCAPAAAAAA" else [{"id": "c-" + videoId, "snippet": {"language": "ko", "trackKind": "asr"}}]
                    return SimpleNamespace(execute=lambda: {"items": items})
                return SimpleNamespace(list=lst, download_media=lambda id, tfmt: SimpleNamespace(execute=lambda: srt.encode()))

        with tempfile.TemporaryDirectory() as d:
            cfg = {"plan_file": str(Path(d) / "plan.csv"), "timezone": "Asia/Seoul", "shorts_max_seconds": 180}
            orig = yt.all_my_videos
            yt.all_my_videos = lambda y, c: ("채널", vids)
            try:
                with redirect_stdout(io.StringIO()):
                    saved = yt.transcript_scheduled(cfg, SimpleNamespace(), yt=Fake())
                    again = yt.transcript_scheduled(cfg, SimpleNamespace(), yt=Fake())
            finally:
                yt.all_my_videos = orig
            self.assertEqual([p.name for p in saved], ["2026-11-22_박용택 원장 1부_P1AAAAAAAAA.txt", "2026-12-06_강형창 원장 특집_K4AAAAAAAAA.txt"])
            self.assertIn("[00:25] 암 이야기", saved[0].read_text(encoding="utf-8"))
            self.assertIn("공개 예정: 2026-11-22 20:00", saved[0].read_text(encoding="utf-8"))
            self.assertEqual(again, [])  # 이미 받은 건 다시 안 받음 (자막 없던 영상만 다시 시도)
            self.assertEqual(calls.count("NOCAPAAAAAA"), 2)


class ReplyAutoTests(unittest.TestCase):
    def test_auto_with_nothing_pending_does_not_login_or_create_file(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = {"plan_file": str(Path(d) / "plan.csv"), "timezone": "Asia/Seoul"}
            orig = yt.get_service
            yt.get_service = lambda *a, **k: self.fail("로그인하면 안 됨")
            try:
                yt.cmd_replies(cfg, SimpleNamespace(do_import=True, days=7, yes=False, video=None, limit=20, delay=60, auto=True))
            finally:
                yt.get_service = orig
            self.assertFalse((Path(d) / "replies.txt").exists())

    def test_auto_posts_without_prompt(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "replies.txt").write_text("a|하나\nb|둘\nc|셋\n", encoding="utf-8")
            fake = ReplyTests.Fake([[]])
            cfg = {"plan_file": str(Path(d) / "plan.csv"), "timezone": "Asia/Seoul"}
            orig, orig_input = yt.get_service, __builtins__["input"] if isinstance(__builtins__, dict) else __builtins__.input
            yt.get_service = lambda *a, **k: fake
            import builtins
            builtins.input = lambda *a: self.fail("질문하면 안 됨")
            try:
                yt.cmd_replies(cfg, SimpleNamespace(do_import=True, days=7, yes=False, video=None, limit=2, delay=0, auto=True))
            finally:
                yt.get_service = orig
                builtins.input = orig_input
            self.assertEqual([p["parentId"] for p in fake.posted], ["a", "b"])
            self.assertEqual(yt.parse_replies((Path(d) / "replies.txt").read_text(encoding="utf-8")), [("c", "셋")])


class ReplySafetyTests(unittest.TestCase):
    def test_skips_already_replied_and_review(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "replies.txt"
            src.write_text("a|이미 단 답글\nb|REVIEW\nc|새 답글\nd|skip\n", encoding="utf-8")
            fake = ReplyTests.Fake([[]])
            fake.replied = {"a"}
            ok = yt.import_replies(fake, src, [""], limit=None, delay=0, yes=True, tz=KST)
            self.assertEqual(ok, 1)
            self.assertEqual([p["parentId"] for p in fake.posted], ["c"])
            self.assertEqual(fake.posted[0]["textOriginal"], "새 답글")  # 끝 멘트 비활성화(빈 문자열)


class ReplyOverrideTests(unittest.TestCase):
    def test_later_line_replaces_skip(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "replies.txt"
            src.write_text("a|-\nb|둘\na|새로 쓴 답글\n", encoding="utf-8")
            fake = ReplyTests.Fake([[]])
            yt.import_replies(fake, src, [""], limit=1, delay=0, yes=True, tz=KST)
            self.assertEqual(fake.posted, [{"parentId": "a", "textOriginal": "새로 쓴 답글"}])
            self.assertEqual(yt.parse_replies(src.read_text(encoding="utf-8")), [("b", "둘")])


class ReplyRobustnessTests(unittest.TestCase):
    def test_failed_reply_stays_in_file(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "replies.txt"
            src.write_text("a|하나\nb|둘\n", encoding="utf-8")
            fake = ReplyTests.Fake([[]])
            real_insert = fake.comments

            def comments():
                c = real_insert()
                def ins(part, body):
                    if body["snippet"]["parentId"] == "a":
                        def boom():
                            e = Exception("x")
                            e.content = b'{"error":{"message":"bad","errors":[{"reason":"processingFailure"}]}}'
                            raise e
                        return SimpleNamespace(execute=boom)
                    return c.insert(part, body)
                return SimpleNamespace(insert=ins, list=c.list)
            fake.comments = comments
            ok = yt.import_replies(fake, src, [""], limit=None, delay=0, yes=True, tz=KST)
            self.assertEqual(ok, 1)
            self.assertEqual(yt.parse_replies(src.read_text(encoding="utf-8")), [("a", "하나")])

    def test_thread_with_many_replies_checks_all(self):
        t = ReplyTests.thread("c1", "v1", "viewer", "질문", "2026-11-05T00:00:00Z", replies=["x"] * 5)
        t["snippet"]["totalReplyCount"] = 9
        fake = ReplyTests.Fake([[t]])
        fake.replied = {"c1"}  # 6번째 이후 답글에 채널 답글이 있음
        self.assertEqual(yt.fetch_unanswered(fake, "MYCH", NOW, 7, video_id="v1"), [])
        fake.replied = set()
        self.assertEqual(len(yt.fetch_unanswered(fake, "MYCH", NOW, 7, video_id="v1")), 1)


if __name__ == "__main__":
    unittest.main()
