#!/usr/bin/env python3
"""유튜브 쇼츠 예약 · 제목 · 설명란(해시태그) 자동화 도구.

공식 YouTube Data API v3 만 사용합니다 (브라우저 자동 클릭 없음).
영상 삭제, 재업로드, 즉시 공개 전환은 이 도구로는 절대 일어나지 않습니다.

  python yt.py auth        구글 계정 연결 (최초 1회)
  python yt.py fetch       내 채널의 비공개 쇼츠 목록을 plan.csv 로 가져오기
  python yt.py generate    Claude 로 제목 · 설명 · 해시태그 · 태그 초안 채우기
  python yt.py schedule    예약 시간 자동 배정 (예: 매일 18:00, 20:00, 22:00)
  python yt.py check       plan.csv 검사 (글자 수, 시간 중복, 지난 시간 등)
  python yt.py apply       변경 내용 미리보기 (--execute 를 붙여야 실제 반영)
  python yt.py verify      유튜브에 실제로 반영됐는지 다시 확인
  python yt.py linklist    스튜디오에서 직접 연결할 '관련 동영상' 체크리스트 만들기
  python yt.py calendar    롱폼 · 쇼츠 예약 달력을 브라우저로 보기
  python yt.py comment     공개된 예약 쇼츠에 채널 댓글 달기 (--execute 로 실제 실행)
  python yt.py replies     답글 안 단 시청자 댓글 모으기 → Claude 가 답글 작성 → --import 로 달기
  python yt.py transcript  내 영상 자막을 텍스트로 받기 (답글 근거용)
  python yt.py export      해시태그 없는 영상 목록 → Claude 대화창에 붙여넣기용 (무료)
  python yt.py import      Claude 가 준 해시태그(tags.txt)를 plan.csv 에 채우기
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import zlib
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

BASE = Path(__file__).resolve().parent

# plan.csv 열 순서. current_* 는 fetch 가 유튜브에서 읽어온 값(덮어씀),
# 나머지는 사용자가 엑셀로 편집하는 값(fetch 가 건드리지 않음).
COLUMNS = [
    "video_id",
    "current_title",
    "current_privacy",
    "current_publish_at",
    "duration_sec",
    "is_short",
    "memo",
    "related_longform",
    "new_title",
    "new_description",
    "new_tags",
    "publish_at",
    "apply_status",
    "studio_link",
    "comment",
]
USER_COLUMNS = {"memo", "related_longform", "new_title", "new_description", "new_tags", "publish_at", "apply_status", "comment"}

TITLE_MAX = 100
DESCRIPTION_MAX_BYTES = 5000
TAGS_MAX_CHARS = 500
HASHTAG_RECOMMENDED_MAX = 15
HASHTAG_HARD_MAX = 60
MIN_LEAD = timedelta(minutes=15)  # 지금부터 최소 이만큼 뒤여야 예약 가능

QUOTA_UPDATE = 50  # videos.update 1회 비용 (기본 할당량: 하루 10,000)

HASHTAG_RE = re.compile(r"(?<![\w#])#([^\s#]+)")


class UserError(Exception):
    """사용자에게 그대로 보여줄 오류."""


# ---------------------------------------------------------------- 설정 / 파일


def load_config() -> dict:
    path = BASE / "config.yaml"
    if not path.exists():
        example = BASE / "config.example.yaml"
        if not example.exists():
            raise UserError("config.yaml 이 없습니다.")
        print("※ config.yaml 이 없어 config.example.yaml 을 사용합니다. 복사해서 내 채널에 맞게 고쳐주세요.")
        path = example
    with path.open(encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    cfg.setdefault("timezone", "Asia/Seoul")
    cfg.setdefault("plan_file", "plan.csv")
    cfg.setdefault("shorts_max_seconds", 180)
    cfg.setdefault("client_secret_file", "client_secret.json")
    cfg.setdefault("token_file", "token.json")
    cfg.setdefault("schedule", {})
    cfg.setdefault("channel", {})
    cfg.setdefault("writing", {})
    cfg.setdefault("claude", {})
    return cfg


def tz_of(cfg: dict) -> ZoneInfo:
    return ZoneInfo(cfg["timezone"])


def resolve(cfg: dict, key: str) -> Path:
    p = Path(cfg[key])
    return p if p.is_absolute() else BASE / p


def load_plan(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = []
        for raw in csv.DictReader(f):
            rows.append({c: (raw.get(c) or "").strip() for c in COLUMNS})
        return rows


def save_plan(rows: list[dict], path: Path) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    # utf-8-sig: 윈도우 엑셀에서 한글이 깨지지 않도록 BOM 포함
    with tmp.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in COLUMNS})
    try:
        os.replace(tmp, path)
    except PermissionError:
        raise UserError(f"{path.name} 을 저장할 수 없습니다. 엑셀에서 파일을 닫고 다시 실행해주세요. (임시 저장본: {tmp.name})")


# ---------------------------------------------------------------- 시간 / 값 변환


def parse_local(text: str, tz: ZoneInfo) -> datetime:
    """'2026-11-10 18:00' 같은 한국 시간 문자열 -> 시간대 포함 datetime."""
    s = text.strip().replace("/", "-").replace(".", "-").replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=tz)
        except ValueError:
            pass
    raise ValueError(f"시간 형식을 알 수 없음: {text!r} (예: 2026-11-10 18:00)")


def fmt_local(dt: datetime, tz: ZoneInfo) -> str:
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def parse_api_time(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def to_api_time(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_duration_seconds(d: str) -> int:
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", d or "")
    if not m:
        return 0
    days, h, mi, s = (int(x or 0) for x in m.groups())
    return ((days * 24 + h) * 60 + mi) * 60 + s


def split_tags(text: str) -> list[str]:
    return [t.strip() for t in re.split(r"[,\n]", text or "") if t.strip()]


def tags_length(tags: list[str]) -> int:
    # 유튜브는 공백이 있는 태그를 따옴표로 감싸 계산하고, 쉼표도 글자 수에 포함
    return sum(len(t) + (2 if " " in t else 0) for t in tags) + max(len(tags) - 1, 0)


def natural_key(s: str):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", s or "")]


def dedupe(items):
    seen, out = set(), []
    for x in items:
        k = x.lower()
        if x and k not in seen:
            seen.add(k)
            out.append(x)
    return out


def normalize_hashtag(h: str) -> str:
    h = re.sub(r"\s+", "", h.strip()).lstrip("#")
    return f"#{h}" if h else ""


# ---------------------------------------------------------------- 유튜브 API


SCOPE_MANAGE = "https://www.googleapis.com/auth/youtube"
SCOPE_COMMENT = "https://www.googleapis.com/auth/youtube.force-ssl"  # 댓글 달기에 필요
ALL_SCOPES = [SCOPE_MANAGE, SCOPE_COMMENT]


def has_scopes(granted, need_comments: bool) -> bool:
    need = ALL_SCOPES if need_comments else [SCOPE_MANAGE]
    return set(need) <= set(granted or [])


def get_service(cfg: dict, interactive: bool = True, need_comments: bool = False):
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError:
        raise UserError("구글 라이브러리가 없습니다. 먼저 `pip install -r requirements.txt` 를 실행해주세요.")

    token_path = resolve(cfg, "token_file")
    secret_path = resolve(cfg, "client_secret_file")
    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path))  # 저장된 권한 범위 그대로 읽음
        if not has_scopes(creds.scopes, need_comments):
            print("※ 댓글 권한이 추가되어 구글 로그인을 한 번 더 해야 합니다.")
            creds = None
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception:
                creds = None
        if not creds or not creds.valid:
            if not interactive:
                raise UserError("구글 로그인이 필요합니다. cmd 에서 `python yt.py auth` 를 먼저 실행해주세요.")
            if not secret_path.exists():
                raise UserError(f"{secret_path.name} 이 없습니다. README 의 'Google Cloud 설정' 을 따라 받은 파일을 이 폴더에 두세요.")
            flow = InstalledAppFlow.from_client_secrets_file(str(secret_path), ALL_SCOPES)
            creds = flow.run_local_server(port=0)
        token_path.write_text(creds.to_json(), encoding="utf-8")
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def api_error_text(e: Exception) -> tuple[str, str]:
    """HttpError -> (reason, message)."""
    content = getattr(e, "content", b"")
    try:
        err = json.loads(content.decode("utf-8"))["error"]
        reason = (err.get("errors") or [{}])[0].get("reason", "")
        return reason, err.get("message", str(e))
    except Exception:
        return "", str(e)


def list_upload_ids(yt) -> tuple[str, list[str]]:
    ch = yt.channels().list(part="snippet,contentDetails", mine=True).execute()
    items = ch.get("items") or []
    if not items:
        raise UserError("이 구글 계정에 연결된 유튜브 채널을 찾지 못했습니다. 브랜드 계정이면 로그인 시 해당 채널을 선택해야 합니다.")
    channel_title = items[0]["snippet"]["title"]
    uploads = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    ids, token = [], None
    while True:
        resp = yt.playlistItems().list(part="contentDetails", playlistId=uploads, maxResults=50, pageToken=token).execute()
        ids += [it["contentDetails"]["videoId"] for it in resp.get("items", [])]
        token = resp.get("nextPageToken")
        if not token:
            break
    ids = list(dict.fromkeys(ids))  # 업로드 목록이 같은 영상을 중복으로 줄 때가 있음
    # 업로드 목록은 최근 예약 · 비공개 영상을 빠뜨리는 경우가 있어 '내 영상 검색'으로 보충
    try:
        ids += search_my_video_ids(yt, set(ids))
    except Exception as e:  # 검색이 실패해도 업로드 목록만으로 계속 진행
        reason, msg = api_error_text(e)
        print(f"※ 최근 영상 보충 검색 실패 ({reason or msg}). 최근 예약 영상 일부가 빠질 수 있습니다.")
    return channel_title, ids


SEARCH_MAX_PAGES = 12  # 페이지당 50개 · 할당량 100 (최대 600개)


def search_my_video_ids(yt, known: set[str]) -> list[str]:
    """'내 영상 검색'을 끝까지 넘기며 업로드 목록에 없는 영상 ID 를 모음.
    업로드 목록이 페이지마다 중복 · 누락이 생겨 빠진 영상이 여기저기 흩어져 있으므로 중간에 멈추지 않음."""
    extra, token = [], None
    for _ in range(SEARCH_MAX_PAGES):
        resp = yt.search().list(part="id", forMine=True, type="video", order="date", maxResults=50, pageToken=token).execute()
        page = [it["id"]["videoId"] for it in resp.get("items", []) if it.get("id", {}).get("videoId")]
        new = [i for i in page if i not in known]
        extra += new
        known.update(new)
        token = resp.get("nextPageToken")
        if not page or not token:
            break
    return extra


def local_known_ids(cfg: dict) -> list[str]:
    """이전에 읽어온 영상 ID (plan.csv · videos_cache.json). 업로드 목록에서 빠져도 다시 조회하기 위함."""
    plan_path = resolve(cfg, "plan_file")
    ids = [r["video_id"] for r in load_plan(plan_path)]
    cache = plan_path.with_name("videos_cache.json")
    if cache.exists():
        try:
            ids += list(json.loads(cache.read_text(encoding="utf-8")))
        except (ValueError, OSError):
            pass
    return ids


def all_my_videos(yt, cfg: dict) -> tuple[str, dict[str, dict]]:
    """채널의 모든 영상 정보. 업로드 목록 + 내 영상 검색 + 이전에 읽은 영상을 합쳐 누락을 줄임."""
    channel_title, ids = list_upload_ids(yt)
    seen = set(ids)
    local = [i for i in dict.fromkeys(local_known_ids(cfg)) if i not in seen]
    videos = get_videos(yt, ids + local)  # 삭제된 영상은 응답에서 자연히 빠짐
    print(f"영상 {len(videos)}개 확인")
    return channel_title, videos


def get_videos(yt, ids: list[str]) -> dict[str, dict]:
    out = {}
    for i in range(0, len(ids), 50):
        chunk = ids[i : i + 50]
        resp = yt.videos().list(part="snippet,status,contentDetails,liveStreamingDetails", id=",".join(chunk)).execute()
        for v in resp.get("items", []):
            out[v["id"]] = v
    return out


# ---------------------------------------------------------------- 명령: auth / fetch


def cmd_auth(cfg, args):
    yt = get_service(cfg, need_comments=True)
    title, ids = list_upload_ids(yt)
    print(f"연결 완료: 채널 '{title}' (업로드 {len(ids)}개 확인)")


def cmd_fetch(cfg, args):
    tz = tz_of(cfg)
    yt = get_service(cfg, interactive=True)
    channel_title, videos = all_my_videos(yt, cfg)
    ids = list(videos)
    plan_path = resolve(cfg, "plan_file")
    rows = load_plan(plan_path)
    by_id = {r["video_id"]: r for r in rows}
    max_short = int(cfg["shorts_max_seconds"])

    counts = {"private": 0, "unlisted": 0, "public": 0, "scheduled": 0}
    new_rows = []
    for vid, v in videos.items():
        st, sn = v.get("status", {}), v.get("snippet", {})
        privacy = st.get("privacyStatus", "")
        counts[privacy] = counts.get(privacy, 0) + 1
        if st.get("publishAt"):
            counts["scheduled"] += 1
        dur = iso_duration_seconds(v.get("contentDetails", {}).get("duration", ""))
        # 처리 중인 영상은 길이가 0으로 나올 수 있어 일단 쇼츠 후보로 둠
        is_short = dur <= max_short
        if not args.all_types and not is_short:
            continue
        if not args.include_public and privacy != "private":
            continue
        current = {
            "video_id": vid,
            "current_title": sn.get("title", ""),
            "current_privacy": privacy,
            "current_publish_at": fmt_local(parse_api_time(st["publishAt"]), tz) if st.get("publishAt") else "",
            "duration_sec": str(dur),
            "is_short": "Y" if is_short else "N",
            "studio_link": f"https://studio.youtube.com/video/{vid}/edit",
        }
        if vid in by_id:
            by_id[vid].update(current)  # 사용자가 편집한 열은 그대로 유지
        else:
            row = {c: "" for c in COLUMNS}
            row.update(current)
            row["publish_at"] = current["current_publish_at"]  # 이미 예약된 시간은 그대로 가져옴
            new_rows.append(row)

    new_rows.sort(key=lambda r: natural_key(r["current_title"]))
    rows += new_rows
    save_plan(rows, plan_path)

    cache = resolve(cfg, "plan_file").with_name("videos_cache.json")
    cache.write_text(json.dumps(videos, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"채널 '{channel_title}': 업로드 {len(ids)}개 · 비공개 {counts['private']} · 일부공개 {counts.get('unlisted', 0)} · 공개 {counts.get('public', 0)} · 예약됨 {counts['scheduled']}")
    print(f"plan.csv: 새로 추가 {len(new_rows)}개, 전체 {len(rows)}개 → {plan_path}")
    if not rows:
        print("※ 대상 영상이 없습니다. 스튜디오의 '초안' 영상은 API 에 안 보일 수 있으니, 스튜디오에서 초안을 열어 '비공개'로 저장한 뒤 다시 fetch 해보세요.")


# ---------------------------------------------------------------- 명령: schedule


def iter_slots(start: date, times: list[time], tz: ZoneInfo):
    d = start
    while True:
        for t in times:
            yield datetime.combine(d, t, tzinfo=tz)
        d += timedelta(days=1)


def parse_times(text: str) -> list[time]:
    out = []
    for part in re.split(r"[,\s]+", text.strip()):
        if part:
            h, m = part.split(":")
            out.append(time(int(h), int(m)))
    if not out:
        raise UserError("--times 가 비었습니다. 예: --times 18:00,20:00,22:00")
    return sorted(set(out))


def plan_schedule(rows, start: date, times: list[time], tz, now: datetime, overwrite=False, include_long=False, limit=None):
    """비어 있는 publish_at 에 슬롯을 순서대로 배정. 바뀐 (row, 값) 목록 반환."""
    targets = [
        r for r in rows
        if r["current_privacy"] == "private"
        and (include_long or r["is_short"] == "Y")
        and (overwrite or not r["publish_at"])
    ]
    if limit:
        targets = targets[:limit]
    target_ids = {r["video_id"] for r in targets}
    taken = set()
    for r in rows:
        if r["video_id"] not in target_ids and r["publish_at"]:
            try:
                taken.add(parse_local(r["publish_at"], tz))
            except ValueError:
                pass
    slots = (s for s in iter_slots(start, times, tz) if s >= now + MIN_LEAD and s not in taken)
    changes = []
    for r, slot in zip(targets, slots):
        value = fmt_local(slot, tz)
        if r["publish_at"] != value:
            changes.append((r, r["publish_at"], value))
        r["publish_at"] = value
    return changes


def cmd_schedule(cfg, args):
    tz = tz_of(cfg)
    plan_path = resolve(cfg, "plan_file")
    rows = load_plan(plan_path)
    if not rows:
        raise UserError("plan.csv 가 비었습니다. 먼저 `python yt.py fetch` 를 실행해주세요.")
    times = parse_times(args.times or ",".join(cfg["schedule"].get("times") or ["18:00", "20:00", "22:00"]))
    now = datetime.now(tz)
    start = date.fromisoformat(args.start) if args.start else (now + MIN_LEAD).date()
    changes = plan_schedule(rows, start, times, tz, now, overwrite=args.overwrite, include_long=args.include_long, limit=args.limit)
    if not changes:
        print("새로 배정할 영상이 없습니다. (이미 시간이 있는 영상은 --overwrite 를 붙여야 다시 배정합니다)")
        return
    for r, old, new in changes:
        arrow = f"{old} → {new}" if old else new
        print(f"  {arrow}   {r['new_title'] or r['current_title']}")
    save_plan(rows, plan_path)
    print(f"{len(changes)}개 예약 시간 배정 완료 (아직 유튜브에는 반영 안 됨 → `python yt.py apply` 로 확인)")


# ---------------------------------------------------------------- 명령: generate (Claude)


def wants_title(cfg: dict) -> bool:
    # 기본값 False: 제목은 건드리지 않고 설명란 · 해시태그 · 태그만 작성
    return bool(cfg["writing"].get("generate_title", False))


def gen_schema(cfg: dict) -> dict:
    props = {
        "video_id": {"type": "string"},
        "target_viewer": {"type": "string"},
        "description": {"type": "string"},
        "hashtags": {"type": "array", "items": {"type": "string"}},
        "tags": {"type": "array", "items": {"type": "string"}},
    }
    if wants_title(cfg):
        props["title"] = {"type": "string"}
    return {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": props,
                    "required": list(props),
                    "additionalProperties": False,
                },
            }
        },
        "required": ["items"],
        "additionalProperties": False,
    }


def build_system_prompt(cfg: dict) -> str:
    ch, wr = cfg["channel"], cfg["writing"]
    n_hash = wr.get("max_generated_hashtags", 4)
    n_tags = wr.get("max_generated_tags", 10)
    fixed = " ".join(normalize_hashtag(h) for h in (wr.get("fixed_hashtags") or []))
    lines = [
        "너는 유튜브 쇼츠의 노출·검색 담당자야. 목표는 각 영상이 '이 내용이 꼭 필요한 시청자'에게 추천·검색되도록",
        "설명란 해시태그와 검색 태그를 고르는 것이야. 한국어로 작성해.",
        "",
        f"채널 이름: {ch.get('name', '')}",
        f"채널 소개: {ch.get('about', '')}",
        f"말투/톤: {ch.get('tone', '')}",
        "",
        "각 영상마다 이렇게 생각해:",
        "1. target_viewer: 제목과 기존 설명으로 영상의 핵심 주제를 파악하고, 이 영상이 꼭 필요한 시청자를 한 줄로 적어.",
        "   (예: '최근 소화불량과 등 통증이 있는 50~60대', '무릎이 아파 운동을 망설이는 중년')",
        "2. 그 시청자가 유튜브 검색창에 실제로 칠 법한 말을 떠올려.",
        "",
        f"hashtags (설명란 맨 아래에 붙는 해시태그, {n_hash}개 이하, 중요한 순서대로):",
        "- 1번: 영상의 핵심 주제 키워드 (질환명·부위·운동명 등 가장 구체적인 것)",
        "- 2번: 시청자의 증상·고민·상황을 담은 키워드",
        "- 나머지: 주제가 속한 분야 키워드 1개 (예: 건강정보, 운동법). 너무 넓은 단어만으로 채우지 마.",
        "- 사람들이 실제로 검색하는 흔한 표기를 써. 억지로 만든 합성어 금지. 띄어쓰기 없이.",
        "- 영상과 관계없는 유행 해시태그나 오해를 부르는 해시태그 금지 (유튜브 정책 위반).",
        f"- {fixed} 는 프로그램이 따로 붙이니 넣지 마." if fixed else "",
        "",
        f"tags (설명란에 안 보이는 검색용 태그, {n_tags}개 이하):",
        "- 핵심 키워드, 동의어·다른 표기(예: 췌장암/췌장 암), 검색 문구(예: 췌장암 초기증상, 췌장암 원인)를 섞어.",
        "- 영상에 나온 전문가 이름이나 프로그램명이 제목·설명에 있으면 포함해도 돼.",
        "",
        "description (설명 본문):",
        "- 2~3문장. 이 영상에서 무엇을 알 수 있는지 핵심 키워드를 자연스럽게 넣어 써.",
        "- 해시태그, 링크, 채널 고정 문구는 넣지 마 (프로그램이 따로 붙임).",
        "",
        "공통 규칙:",
        "- 제목·기존 설명·메모·관련 롱폼에 없는 사실을 지어내지 마. 과장이나 단정적인 효과 주장 금지.",
        "- 꺾쇠괄호(< >) 사용 금지.",
        "- 입력으로 받은 video_id 를 그대로 돌려줘.",
    ]
    if wants_title(cfg):
        lines += [
            f"- title: 새 제목 {wr.get('title_max_chars', 40)}자 이내. 첫 몇 글자에 핵심 궁금증이나 이득이 드러나게.",
        ]
    if ch.get("extra_rules"):
        lines += [f"- {x}" for x in ch["extra_rules"]]
    examples = [t for t in (ch.get("title_examples") or []) if t and not t.startswith("예시 제목")]
    if wants_title(cfg) and examples:
        lines += ["", "이 채널에서 반응이 좋았던 제목 예시 (스타일만 참고):"] + [f"- {t}" for t in examples]
    return "\n".join(l for l in lines if l is not None)


def compose_description(body: str, hashtags: list[str], cfg: dict) -> str:
    """본문 + 고정 문구 + 해시태그. 본문에 이미 있는 문구·해시태그는 중복으로 붙이지 않음."""
    wr = cfg["writing"]
    limit = int(wr.get("max_generated_hashtags", 4))
    body = body.strip()
    already = {h.lower() for h in HASHTAG_RE.findall(body)}
    tags = [t for t in dedupe(
        [normalize_hashtag(h) for h in hashtags[:limit]] + [normalize_hashtag(h) for h in (wr.get("fixed_hashtags") or [])]
    ) if t and t[1:].lower() not in already]
    parts = [body]
    footer = (wr.get("description_footer") or "").strip()
    if footer and footer not in body:
        parts.append(footer)
    if tags:
        parts.append(" ".join(tags))
    return "\n\n".join(p for p in parts if p)


def compose_tags(tags: list[str], cfg: dict) -> str:
    wr = cfg["writing"]
    limit = int(wr.get("max_generated_tags", 10))
    merged = dedupe([t.strip().lstrip("#") for t in (wr.get("default_tags") or []) + tags[:limit]])
    while merged and tags_length(merged) > TAGS_MAX_CHARS:
        merged.pop()
    return ", ".join(merged)


def call_claude(client, cfg: dict, items: list[dict]) -> list[dict]:
    cl = cfg["claude"]
    what = "제목·설명·해시태그·태그" if wants_title(cfg) else "설명·해시태그·태그 (제목은 그대로 둠)"
    resp = client.beta.messages.create(
        model=cl.get("model", "claude-opus-5-5"),
        max_tokens=16000,
        system=build_system_prompt(cfg),
        messages=[{"role": "user", "content": f"아래 영상들의 {what}를 써줘.\n\n" + json.dumps(items, ensure_ascii=False, indent=1)}],
        output_config={"effort": cl.get("effort", "medium"), "format": {"type": "json_schema", "schema": gen_schema(cfg)}},
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",  # 안전 분류기가 거절하면 서버가 다른 모델로 자동 재시도
    )
    if resp.stop_reason == "refusal":
        raise UserError("Claude 가 이 묶음 작성을 거절했습니다. 제목·메모 내용을 확인해주세요.")
    if resp.stop_reason == "max_tokens":
        raise UserError("응답이 잘렸습니다. config.yaml 의 claude.batch_size 를 줄여주세요.")
    text = next((b.text for b in resp.content if b.type == "text"), "")
    return json.loads(text)["items"]


def cmd_generate(cfg, args):
    try:
        import anthropic
    except ImportError:
        raise UserError("anthropic 라이브러리가 없습니다. `pip install -r requirements.txt` 를 실행해주세요.")
    plan_path = resolve(cfg, "plan_file")
    rows = load_plan(plan_path)
    targets = [
        r for r in rows
        if (args.include_long or r["is_short"] == "Y")
        and r["current_privacy"] != "public"
        and (args.overwrite or not r["new_description"])
    ]
    if args.only:
        wanted = set(split_tags(args.only))
        targets = [r for r in targets if r["video_id"] in wanted]
    if args.limit:
        targets = targets[: args.limit]
    if not targets:
        print("작성할 영상이 없습니다. (이미 new_description 이 있는 영상은 --overwrite 를 붙여야 다시 씁니다)")
        return

    cache_path = plan_path.with_name("videos_cache.json")
    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    keep_body = cfg["writing"].get("keep_existing_description", True)

    client = anthropic.Anthropic()
    batch = int(cfg["claude"].get("batch_size", 10))
    done = 0
    for i in range(0, len(targets), batch):
        chunk = targets[i : i + batch]
        items, old = [], {}
        for r in chunk:
            old[r["video_id"]] = (cache.get(r["video_id"], {}).get("snippet", {}).get("description") or "").strip()
            items.append({
                "video_id": r["video_id"],
                "title": r["current_title"],
                "memo": r["memo"],
                "related_longform": r["related_longform"],
                "existing_description": old[r["video_id"]][:1500],
            })
        try:
            results = call_claude(client, cfg, items)
        except anthropic.AuthenticationError:
            raise UserError("Anthropic API 키가 없거나 잘못됐습니다. 환경변수 ANTHROPIC_API_KEY 를 설정해주세요.")
        except anthropic.RateLimitError:
            print("요청 한도 초과. 잠시 후 다시 실행하면 남은 영상부터 이어서 작성합니다.")
            break
        except (anthropic.APIConnectionError, anthropic.InternalServerError) as e:
            print(f"일시적 오류로 중단: {e}. 다시 실행하면 이어서 작성합니다.")
            break
        by_id = {it["video_id"]: it for it in results}
        for r in chunk:
            it = by_id.get(r["video_id"])
            if not it:
                print(f"  ! 결과 누락: {r['current_title']}")
                continue
            if wants_title(cfg):
                r["new_title"] = it["title"].strip()
            # 이미 설명을 써둔 영상은 그 글을 살리고 해시태그만 붙임
            body = old[r["video_id"]] if (keep_body and old[r["video_id"]]) else it["description"]
            r["new_description"] = compose_description(body, it["hashtags"], cfg)
            r["new_tags"] = compose_tags(it["tags"], cfg)
            done += 1
            print(f"  ✓ {r['current_title']}")
            print(f"      대상: {it.get('target_viewer', '')}")
            print(f"      해시태그: {' '.join('#' + h for h in HASHTAG_RE.findall(r['new_description']))}")
        save_plan(rows, plan_path)  # 묶음마다 저장 (중간에 끊겨도 보존)
    print(f"{done}개 작성 완료. plan.csv 를 열어 확인·수정한 뒤 `python yt.py check` 를 실행하세요.")


# ---------------------------------------------------------------- 명령: check


def check_rows(rows: list[dict], tz: ZoneInfo, now: datetime) -> list[tuple[dict, str, str]]:
    """(row, 'ERROR'|'WARN', 메시지) 목록. ERROR 가 있는 행은 apply 에서 건너뜀."""
    problems = []
    seen_times: dict[datetime, str] = {}
    for r in rows:
        def add(level, msg):
            problems.append((r, level, msg))

        t = r["new_title"]
        if t:
            if len(t) > TITLE_MAX:
                add("ERROR", f"제목이 {len(t)}자 (최대 {TITLE_MAX}자)")
            if "<" in t or ">" in t:
                add("ERROR", "제목에 < > 사용 불가")
        d = r["new_description"]
        if d:
            size = len(d.encode("utf-8"))
            if size > DESCRIPTION_MAX_BYTES:
                add("ERROR", f"설명이 {size}바이트 (최대 {DESCRIPTION_MAX_BYTES}바이트, 한글은 1자=3바이트)")
            if "<" in d or ">" in d:
                add("ERROR", "설명에 < > 사용 불가")
            n = len(HASHTAG_RE.findall(d))
            if n > HASHTAG_HARD_MAX:
                add("ERROR", f"해시태그 {n}개: {HASHTAG_HARD_MAX}개를 넘으면 유튜브가 해시태그를 전부 무시함")
            elif n > HASHTAG_RECOMMENDED_MAX:
                add("WARN", f"해시태그 {n}개: 너무 많음 (3~5개 권장)")
        if r["new_tags"]:
            n = tags_length(split_tags(r["new_tags"]))
            if n > TAGS_MAX_CHARS:
                add("ERROR", f"태그 합계 {n}자 (최대 {TAGS_MAX_CHARS}자)")
        p = r["publish_at"]
        if p and p != r["current_publish_at"]:
            try:
                dt = parse_local(p, tz)
            except ValueError as e:
                add("ERROR", str(e))
            else:
                if r["current_privacy"] != "private":
                    add("ERROR", f"'{r['current_privacy']}' 상태 영상은 예약 불가 (비공개 영상만 예약 가능)")
                if dt < now + MIN_LEAD:
                    add("ERROR", f"예약 시간 {p} 이 이미 지났거나 너무 가까움")
        if p:
            try:
                dt = parse_local(p, tz)
                if dt in seen_times:
                    add("WARN", f"예약 시간 {p} 이 '{seen_times[dt]}' 과 겹침")
                else:
                    seen_times[dt] = r["new_title"] or r["current_title"]
            except ValueError:
                pass
        if r["is_short"] == "Y" and r["duration_sec"] == "0":
            add("WARN", "영상 길이가 0초로 나옴 (아직 처리 중일 수 있음)")
    return problems


def print_problems(problems) -> None:
    for r, level, msg in problems:
        mark = "✗" if level == "ERROR" else "△"
        print(f"  {mark} [{level}] {r['new_title'] or r['current_title']} ({r['video_id']}): {msg}")


def cmd_check(cfg, args):
    tz = tz_of(cfg)
    rows = load_plan(resolve(cfg, "plan_file"))
    problems = check_rows(rows, tz, datetime.now(tz))
    if not problems:
        print(f"문제 없음 ({len(rows)}개 검사)")
        return
    print_problems(problems)
    errors = sum(1 for p in problems if p[1] == "ERROR")
    print(f"오류 {errors}개, 주의 {len(problems) - errors}개")
    if errors:
        sys.exit(1)


# ---------------------------------------------------------------- 명령: apply / verify


def scheduled_status(st: dict, want: datetime) -> dict:
    """예약 시간만 바꾸고 나머지 공개 설정(아동용 여부 등)은 그대로 유지하는 status body."""
    new_status = {"privacyStatus": "private", "publishAt": to_api_time(want)}
    for k in ("selfDeclaredMadeForKids", "embeddable", "license", "publicStatsViewable", "containsSyntheticMedia"):
        if k in st:
            new_status[k] = st[k]
    return new_status


def desired_changes(row: dict, video: dict, tz: ZoneInfo) -> tuple[dict | None, list[str]]:
    """plan 행과 유튜브 현재 상태를 비교해 (update 요청 body 또는 None, 변경 설명 목록)."""
    sn, st = video.get("snippet", {}), video.get("status", {})
    notes = []
    new_snip = None

    title = row["new_title"] or sn.get("title", "")
    desc = row["new_description"] if row["new_description"] else sn.get("description", "")
    tags = split_tags(row["new_tags"]) if row["new_tags"] else (sn.get("tags") or [])
    if title != sn.get("title", ""):
        notes.append(f"제목: {sn.get('title', '')!r} → {title!r}")
    if desc != sn.get("description", ""):
        preview = desc.replace("\n", " ")[:50]
        notes.append(f"설명: 변경 ({len(desc)}자) {preview}…")
    if tags != (sn.get("tags") or []):
        notes.append(f"태그: {', '.join(tags)}")
    if notes:
        new_snip = {"title": title, "description": desc, "categoryId": sn.get("categoryId", "22")}
        if tags:
            new_snip["tags"] = tags
        for k in ("defaultLanguage", "defaultAudioLanguage"):
            if sn.get(k):
                new_snip[k] = sn[k]

    new_status = None
    if row["publish_at"]:
        want = parse_local(row["publish_at"], tz)
        have = parse_api_time(st["publishAt"]) if st.get("publishAt") else None
        if have != want:
            new_status = scheduled_status(st, want)
            old = fmt_local(have, tz) if have else "없음"
            notes.append(f"예약: {old} → {row['publish_at']} ({tz.key})")

    if not new_snip and not new_status:
        return None, []
    body = {"id": video["id"]}
    if new_snip:
        body["snippet"] = new_snip
    if new_status:
        body["status"] = new_status
    return body, notes


def select_rows(rows, args):
    out = [r for r in rows if r["new_title"] or r["new_description"] or r["new_tags"] or r["publish_at"]]
    if args.only:
        wanted = set(split_tags(args.only))
        out = [r for r in out if r["video_id"] in wanted]
    return out


def apply_rows(yt, rows: list[dict], targets: list[dict], tz: ZoneInfo, now: datetime, execute: bool,
               limit: int | None, save, backup_dir: Path | None = None, confirm=None) -> dict:
    problems = [p for p in check_rows(targets, tz, now) if p[1] == "ERROR"]
    bad = {id(r) for r, _, _ in problems}
    if problems:
        print("다음 영상은 오류가 있어 건너뜁니다:")
        print_problems(problems)

    videos = get_videos(yt, [r["video_id"] for r in targets])
    plan = []
    for r in targets:
        if id(r) in bad:
            continue
        v = videos.get(r["video_id"])
        if not v:
            print(f"  ! 유튜브에서 찾을 수 없음: {r['current_title']} ({r['video_id']})")
            continue
        if r["publish_at"] and v.get("status", {}).get("privacyStatus") != "private":
            print(f"  ! 비공개 상태가 아니어서 예약을 건너뜀: {r['current_title']}")
            continue
        body, notes = desired_changes(r, v, tz)
        if body:
            plan.append((r, v, body, notes))
    if limit:
        plan = plan[:limit]

    stats = {"planned": len(plan), "ok": 0, "failed": 0}
    if not plan:
        print("유튜브에 반영할 변경 사항이 없습니다. (이미 모두 같음)")
        return stats

    for r, v, body, notes in plan:
        print(f"\n■ {v['snippet'].get('title', '')}  ({r['video_id']})")
        for n in notes:
            print(f"    - {n}")
    print(f"\n총 {len(plan)}개 영상 · 예상 할당량 {len(plan) * QUOTA_UPDATE} / 하루 10,000")

    if not execute:
        print("\n[미리보기] 아직 아무것도 바뀌지 않았습니다. 실제 반영: python yt.py apply --execute")
        return stats
    if confirm and not confirm(len(plan)):
        print("취소했습니다.")
        return stats

    if backup_dir:
        backup_dir.mkdir(exist_ok=True)
        stamp = datetime.now(tz).strftime("%Y%m%d-%H%M%S")
        bpath = backup_dir / f"before-apply-{stamp}.json"
        bpath.write_text(json.dumps({r["video_id"]: v for r, v, _, _ in plan}, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"원래 값 백업: {bpath}")

    for r, v, body, notes in plan:
        parts = ",".join(k for k in ("snippet", "status") if k in body)
        try:
            yt.videos().update(part=parts, body=body).execute()
        except Exception as e:  # googleapiclient.errors.HttpError 등
            reason, msg = api_error_text(e)
            r["apply_status"] = f"실패 {datetime.now(tz):%m-%d %H:%M}: {reason or msg}"[:200]
            stats["failed"] += 1
            print(f"  ✗ {r['current_title']}: {reason} {msg}")
            save(rows)
            if reason in ("quotaExceeded", "dailyLimitExceeded"):
                print("오늘 할당량을 다 썼습니다. 내일 다시 실행하면 남은 영상만 처리합니다.")
                break
            continue
        r["apply_status"] = f"완료 {datetime.now(tz):%m-%d %H:%M}"
        if "snippet" in body:
            r["current_title"] = body["snippet"]["title"]
        if "status" in body:
            r["current_publish_at"] = r["publish_at"]
        stats["ok"] += 1
        print(f"  ✓ {body.get('snippet', {}).get('title') or r['current_title']}")
        save(rows)
    print(f"\n완료 {stats['ok']}개, 실패 {stats['failed']}개. 확인: python yt.py verify")
    return stats


def cmd_apply(cfg, args):
    tz = tz_of(cfg)
    plan_path = resolve(cfg, "plan_file")
    rows = load_plan(plan_path)
    targets = select_rows(rows, args)
    if not targets:
        print("반영할 내용이 없습니다. new_title / new_description / new_tags / publish_at 중 하나를 채워주세요.")
        return
    yt = get_service(cfg, interactive=False)

    def confirm(n):
        if args.yes:
            return True
        return input(f"\n{n}개 영상을 실제로 수정합니다. 계속할까요? (y/N) ").strip().lower() == "y"

    apply_rows(yt, rows, targets, tz, datetime.now(tz), args.execute, args.limit,
               save=lambda rs: save_plan(rs, plan_path), backup_dir=BASE / "backups", confirm=confirm)


# ---------------------------------------------------------------- 명령: list (영상 제목 목록)

PRIVACY_KO = {"public": "공개", "private": "비공개", "unlisted": "일부공개"}


def video_list_lines(videos: dict, tz: ZoneInfo, max_short: int, kind: str) -> list[str]:
    rows = []
    for vid, v in videos.items():
        st, sn = v.get("status", {}), v.get("snippet", {})
        is_short = iso_duration_seconds(v.get("contentDetails", {}).get("duration", "")) <= max_short
        if (kind == "short") != is_short:
            continue
        when = st.get("publishAt") or sn.get("publishedAt") or ""
        state = "예약" if st.get("publishAt") and st.get("privacyStatus") != "public" else PRIVACY_KO.get(st.get("privacyStatus", ""), "")
        rows.append((when, state, sn.get("title", ""), vid))
    rows.sort(key=lambda r: r[0], reverse=True)
    return [f"{i}. {fmt_local(parse_api_time(w), tz) if w else '-'} | {s} | {t}" for i, (w, s, t, _) in enumerate(rows, 1)]


def cmd_list(cfg, args):
    tz = tz_of(cfg)
    yt = get_service(cfg, interactive=True)
    _, videos = all_my_videos(yt, cfg)
    resolve(cfg, "plan_file").with_name("videos_cache.json").write_text(json.dumps(videos, ensure_ascii=False, indent=1), encoding="utf-8")
    kind = "long" if args.long else "short"
    lines = video_list_lines(videos, tz, int(cfg["shorts_max_seconds"]), kind)
    out = resolve(cfg, "plan_file").with_name(f"{'longform' if kind == 'long' else 'shorts'}_list.txt")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{'롱폼' if kind == 'long' else '쇼츠'} {len(lines)}개 (최신순) → {out.name}")
    open_in_notepad(out)


# ---------------------------------------------------------------- 명령: reschedule (달력에서 옮긴 일정을 유튜브 예약에 반영)

RESCHEDULE_FILE = "reschedule.txt"
RESCHEDULE_HELP = "# 달력에서 '옮긴 내용 복사' 를 누르고 여기에 붙여넣으세요.  형식: 영상ID|2026-11-28 20:00|메모\n"


def find_video_by_name(key: str, videos: dict) -> tuple[str | None, str]:
    """'(박용택 원장 1부)' 같은 이름표나 제목 일부로 공개 전 영상을 찾음. 같은 이름이 여럿이면 예약된 것을 우선."""
    k = _norm(key)
    cands = []
    for vid, v in videos.items():
        st, title = v.get("status", {}), v.get("snippet", {}).get("title", "")
        if st.get("privacyStatus") == "public" or not k:
            continue
        if k == _norm(content_label(title)) or k in _norm(title):
            cands.append((vid, title, bool(st.get("publishAt"))))
    scheduled = [c for c in cands if c[2]]
    if len(cands) == 1:
        return cands[0][0], ""
    if len(scheduled) == 1:  # '- 비공개' 사본 · 이전버전보다 지금 예약돼 있는 영상
        return scheduled[0][0], ""
    if not cands:
        return None, "공개 전 영상 중에 이 이름이 없어요"
    return None, "여러 영상이 해당돼요: " + " / ".join(t[:40] for _, t, _ in cands[:4])


def parse_reschedule(text: str, tz: ZoneInfo, videos: dict | None = None) -> tuple[list[tuple[str, datetime, str]], list[str]]:
    """'영상ID 또는 주소 또는 이름표/제목 일부|2026-11-28 20:00|메모' 줄들."""
    items, errors = {}, []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [x.strip() for x in line.split("|")]
        try:
            when = parse_local(parts[1], tz)
        except (ValueError, IndexError):
            errors.append(line)
            continue
        key = parts[0]
        if re.search(r"(?:v=|youtu\.be/|shorts/|live/)[\w-]{11}", key) or re.fullmatch(r"[A-Za-z0-9_-]{11}", key):
            vid = video_id_from(key)
        else:
            vid, why = find_video_by_name(key, videos or {})
            if not vid:
                errors.append(f"{line}   ← {why}")
                continue
        items[vid] = (vid, when, parts[2] if len(parts) > 2 else key)  # 같은 영상이 또 나오면 아래 줄 기준
    return list(items.values()), errors


def run_reschedule(yt, items, tz: ZoneInfo, now: datetime, confirm, backup_dir: Path | None = None) -> dict:
    stats = {"planned": 0, "ok": 0, "failed": 0, "skipped": 0}
    videos = get_videos(yt, [vid for vid, _, _ in items])
    plan = []
    for vid, when, memo in items:
        v = videos.get(vid)
        name = memo or vid
        if not v:
            print(f"  ! 내 채널에서 찾을 수 없음: {name} ({vid})")
            stats["skipped"] += 1
            continue
        st, title = v.get("status", {}), v.get("snippet", {}).get("title", vid)
        name = memo or content_label(title) or title[:40]
        if st.get("privacyStatus") not in ("private", "unlisted"):
            print(f"  ! 이미 공개된 영상이라 예약을 바꿀 수 없음: {name}")
            stats["skipped"] += 1
            continue
        if when < now + MIN_LEAD:
            print(f"  ! 지금부터 15분 이후로만 예약할 수 있음: {name} → {fmt_local(when, tz)}")
            stats["skipped"] += 1
            continue
        have = parse_api_time(st["publishAt"]) if st.get("publishAt") else None
        if have == when:
            stats["skipped"] += 1
            continue
        plan.append((vid, v, when, have, name))
    stats["planned"] = len(plan)
    if not plan:
        print("바꿀 예약이 없습니다. (이미 모두 같은 시간)")
        return stats
    plan.sort(key=lambda x: x[2])
    print()
    unlisted = 0
    for vid, v, when, have, name in plan:
        old = fmt_local(have, tz)[5:] if have else "예약 없음"
        flag = ""
        if v.get("status", {}).get("privacyStatus") == "unlisted":
            flag, unlisted = "   (지금 일부공개 → 예약으로 바뀜)", unlisted + 1
        print(f"  {name}:  {old}  →  {fmt_local(when, tz)[5:]}{flag}")
    if unlisted:
        print(f"\n※ 일부공개 영상 {unlisted}개는 예약(비공개)으로 바뀌어서, 공개 시간 전까지는 일부공개 링크로 볼 수 없어요.")
    print(f"\n총 {len(plan)}개 · 예상 할당량 {len(plan) * QUOTA_UPDATE} / 하루 10,000")
    if not confirm(len(plan)):
        print("취소했습니다. 아무것도 바뀌지 않았습니다.")
        return stats
    if backup_dir:
        backup_dir.mkdir(exist_ok=True)
        bpath = backup_dir / f"before-reschedule-{datetime.now(tz):%Y%m%d-%H%M%S}.json"
        bpath.write_text(json.dumps({vid: v for vid, v, _, _, _ in plan}, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"원래 예약 백업: {bpath.name}")
    for vid, v, when, have, name in plan:
        body = {"id": vid, "status": scheduled_status(v.get("status", {}), when)}
        try:
            yt.videos().update(part="status", body=body).execute()
        except Exception as e:
            reason, msg = api_error_text(e)
            stats["failed"] += 1
            print(f"  ✗ {name}: {reason} {msg}")
            if reason in ("quotaExceeded", "dailyLimitExceeded"):
                print("오늘 할당량을 다 썼습니다. 내일 같은 명령을 다시 실행하면 남은 것만 바뀝니다.")
                break
            continue
        stats["ok"] += 1
        print(f"  ✓ {name}  →  {fmt_local(when, tz)[5:]}")
    print(f"\n완료 {stats['ok']}개, 실패 {stats['failed']}개. 달력 확인: python yt.py calendar")
    return stats


def cmd_reschedule(cfg, args):
    tz = tz_of(cfg)
    path = resolve(cfg, "plan_file").with_name(RESCHEDULE_FILE)
    items, errors = ([], [])
    cache = resolve(cfg, "plan_file").with_name("videos_cache.json")
    known = json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else {}
    if path.exists():
        items, errors = parse_reschedule(path.read_text(encoding="utf-8-sig"), tz, known)
    if not items:
        if not errors:
            path.write_text(RESCHEDULE_HELP, encoding="utf-8")
            print(f"{path.name} 를 메모장으로 엽니다. 달력에서 '옮긴 내용 복사' 한 것을 붙여넣고 저장(Ctrl+S)한 뒤 이 명령을 다시 실행하세요.")
            open_in_notepad(path)
            return
    for line in errors:
        print(f"  ! 건너뜀: {line}")
    if errors:
        print("  (영상 이름을 못 찾으면 먼저 python yt.py calendar 를 실행해 목록을 새로 받은 뒤 다시 해보세요)")
    if not items:
        return
    yt = get_service(cfg, interactive=True)

    def confirm(n):
        if args.yes:
            return True
        return input(f"\n{n}개 영상의 예약 시간을 실제로 바꿉니다. 계속할까요? (y/N) ").strip().lower() == "y"

    run_reschedule(yt, items, tz, datetime.now(tz), confirm, BASE / "backups")


def cmd_verify(cfg, args):
    tz = tz_of(cfg)
    rows = load_plan(resolve(cfg, "plan_file"))
    targets = select_rows(rows, args)
    yt = get_service(cfg, interactive=False)
    videos = get_videos(yt, [r["video_id"] for r in targets])
    ok = 0
    for r in targets:
        v = videos.get(r["video_id"])
        if not v:
            print(f"  ✗ 찾을 수 없음: {r['current_title']}")
            continue
        _, notes = desired_changes(r, v, tz)
        if notes:
            print(f"  ✗ 아직 다름: {r['new_title'] or r['current_title']}")
            for n in notes:
                print(f"      - {n}")
        else:
            ok += 1
    print(f"plan.csv 와 일치: {ok}/{len(targets)}")


# ---------------------------------------------------------------- 명령: linklist


def cmd_linklist(cfg, args):
    plan_path = resolve(cfg, "plan_file")
    rows = [r for r in load_plan(plan_path) if r["related_longform"]]
    if not rows:
        print("related_longform 열이 비었습니다. plan.csv 에 쇼츠별로 연결할 롱폼(제목 또는 링크)을 적어주세요.")
        return
    lines = [
        "# 관련 동영상(롱폼) 연결 체크리스트",
        "",
        "스튜디오 링크 → '관련 동영상' → 아래 롱폼 선택 → 저장. (공식 API 미지원이라 직접 설정)",
        "",
    ]
    for r in rows:
        lines.append(f"- [ ] {r['new_title'] or r['current_title']} → **{r['related_longform']}**  ")
        lines.append(f"      {r['studio_link']}")
    out = plan_path.with_name("longform_checklist.md")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{len(rows)}개 → {out}")


# ---------------------------------------------------------------- 명령: calendar (예약 달력)

CALENDAR_FILE = "calendar.html"


ROLE_PREFIX = re.compile(r"^.*?(센터장|전문의|당뇨딸)\s*")


def content_label(title: str) -> str:
    """제목 속 마지막 괄호 '(임정민 원장 1부)' → '임정민 원장 1부'. 직함 앞부분은 떼고 '김용진1부' 는 '김용진 1부' 로."""
    found = re.findall(r"[(（]([^()（）]+)[)）]", title or "")
    if not found:
        return ""
    label = " ".join(found[-1].split())
    trimmed = ROLE_PREFIX.sub("", label)
    label = trimmed or label
    return re.sub(r"(?<=[가-힣])(\d+부)", r" \1", label)


def calendar_events(videos: dict, tz: ZoneInfo, max_short: int) -> tuple[list[dict], dict]:
    """영상 목록 -> 달력 이벤트. 예약된 영상은 예약 시각, 공개된 영상은 공개 시각에 표시."""
    events, undated = [], {"long": 0, "short": 0}
    for vid, v in videos.items():
        st, sn = v.get("status", {}), v.get("snippet", {})
        dur = iso_duration_seconds(v.get("contentDetails", {}).get("duration", ""))
        kind = "short" if dur <= max_short else "long"
        privacy = st.get("privacyStatus")
        premiere = (v.get("liveStreamingDetails") or {}).get("scheduledStartTime")
        if st.get("publishAt") and privacy != "public":
            when, state = parse_api_time(st["publishAt"]), "scheduled"
        elif sn.get("liveBroadcastContent") == "upcoming" and premiere:  # 최초 공개(프리미어) 예약
            when, state = parse_api_time(premiere), "scheduled"
        elif privacy == "public" and sn.get("publishedAt"):
            when, state = parse_api_time(sn["publishedAt"]), "published"
        else:
            if privacy == "private":
                undated[kind] += 1
            continue
        local = when.astimezone(tz)
        events.append({
            "id": vid, "title": sn.get("title", ""), "who": content_label(sn.get("title", "")), "kind": kind, "state": state,
            "date": local.strftime("%Y-%m-%d"), "time": local.strftime("%H:%M"),
        })
    events.sort(key=lambda e: (e["date"], e["time"]))
    return events, undated


CALENDAR_PLAN_FILE = "calendar_plan.txt"
CALENDAR_PLAN_HELP = """# 달력에만 미리 그려보는 일정 계획 (유튜브에는 아무것도 바꾸지 않음)
# 새 영상(아직 업로드 전):   추가|날짜 시간|이름표          예) 추가|2026-11-22 20:00|박용택 원장 1부
# 기존 예약 옮기기:          이동|원래 날짜|찾을 이름|새 날짜  예) 이동|2026-11-22|유정완|2026-11-28
# 날짜는 2026-11-22 또는 11/22 처럼. 이동은 시간을 그대로 두고, 원래 날짜의 롱폼 중 이름이 들어간 것을 옮김.
"""


def _plan_date(text: str, today: date) -> date:
    text = text.strip()
    m = re.fullmatch(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})", text)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.fullmatch(r"(\d{1,2})[-./](\d{1,2})", text)
    if not m:
        raise ValueError(text)
    d = date(today.year, int(m.group(1)), int(m.group(2)))
    return d.replace(year=d.year + 1) if (today - d).days > 60 else d  # 12월에 1월 일정을 적는 경우


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def apply_calendar_plan(events: list[dict], plan_text: str, today: date, tray: list[dict] | None = None) -> tuple[list[dict], list[dict]]:
    """calendar_plan.txt 의 '추가' · '이동' 을 달력 이벤트에 덧그림. 실제 예약은 바꾸지 않음.
    '추가' 이름표가 예약 안 된 롱폼(tray)과 같으면 그 영상에 연결하고 tray 에서 뺌 (reschedule 로 바로 반영 가능)."""
    notes: list[dict] = []
    events = [dict(e) for e in events]
    adds, moves = [], []
    for raw in plan_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [x.strip() for x in line.split("|")]
        try:
            if parts[0] == "추가" and len(parts) >= 3:
                when = parts[1].split()
                d = _plan_date(when[0], today)
                t = when[1] if len(when) > 1 else "20:00"
                if not re.fullmatch(r"\d{1,2}:\d{2}", t):
                    raise ValueError(t)
                adds.append((d.isoformat(), t.zfill(5), parts[2]))
            elif parts[0] == "이동" and len(parts) >= 4:
                moves.append((_plan_date(parts[1], today).isoformat(), parts[2], _plan_date(parts[3], today).isoformat()))
            else:
                raise ValueError(line)
        except (ValueError, IndexError):
            notes.append({"level": "warn", "text": f"이해하지 못한 줄: {line}"})
    md = lambda iso: f"{int(iso[5:7])}/{int(iso[8:10])}"
    original = [(e["date"], e) for e in events if e["kind"] == "long"]  # 옮기기 전 날짜를 따로 기억
    ghosts = []
    for src, key, dst in moves:  # 원래 상태 기준으로 한꺼번에 옮김 (22→28, 28→30 이 이어서 밀리지 않도록)
        hits = [e for d0, e in original if d0 == src and _norm(key) in _norm(e.get("who") or e["title"])]
        if not hits:
            if any(d0 == dst and _norm(key) in _norm(e.get("who") or e["title"]) for d0, e in original):
                notes.append({"level": "ok", "text": f"{md(src)} → {md(dst)} {key}: 이미 옮겨져 있어요"})
            else:
                notes.append({"level": "warn", "text": f"{md(src)} 에 '{key}' 롱폼이 없어요 (이동 {md(src)} → {md(dst)})"})
            continue
        if len(hits) > 1:
            notes.append({"level": "warn", "text": f"{md(src)} 에 '{key}' 롱폼이 {len(hits)}개라 모두 {md(dst)} 로 옮겼어요. 하나만 옮길 거면 이름을 더 자세히 적어주세요"})
        for e in hits:
            ghosts.append(dict(e, plan="ghost", to=dst))
            e.update(date=dst, plan="moved", src=src)
            notes.append({"level": "ok", "text": f"{md(src)} → {md(dst)} {e.get('who') or e['title']}"})
    events += ghosts
    for d, t, name in adds:
        if any(e["kind"] == "long" and not e.get("plan") and e["date"] == d and _norm(name) in _norm(e.get("who") or e["title"]) for e in events):
            notes.append({"level": "ok", "text": f"{md(d)} {name}: 이미 예약돼 있어요"})
            continue
        match = [e for e in (tray or []) if _norm(name) and _norm(name) == _norm(e.get("who"))]
        if len(match) == 1:
            tray.remove(match[0])
            events.append(dict(match[0], state="scheduled", date=d, time=t, plan="new", unsched=True))
            notes.append({"level": "ok", "text": f"{md(d)} {t} {name} 추가 (업로드된 영상과 연결됨)"})
            continue
        events.append({"id": "", "title": name, "who": name, "kind": "long", "state": "scheduled", "date": d, "time": t, "plan": "new"})
        notes.append({"level": "warn", "text": f"{md(d)} {t} {name}: 업로드된 '예약 안 된 롱폼' 중 같은 이름이 없어 빈 블록으로만 표시해요 (예약 반영 안 됨)"})
    per_day: dict[str, list[dict]] = {}
    for e in events:
        if e["kind"] == "long" and e["state"] == "scheduled" and e.get("plan") != "ghost":
            per_day.setdefault(e["date"], []).append(e)
    for d in sorted(per_day):
        if len(per_day[d]) > 1:
            names = ", ".join(f"{e['time']} {e.get('who') or e['title'][:20]}" for e in sorted(per_day[d], key=lambda x: x["time"]))
            notes.append({"level": "warn", "text": f"{md(d)} 에 롱폼 {len(per_day[d])}개: {names}"})
    events.sort(key=lambda e: (e["date"], e["time"]))
    return events, notes


def unscheduled_longs(videos: dict, max_short: int) -> list[dict]:
    """예약 시간이 없는 비공개 롱폼 (달력 위 '예약 안 된 롱폼' 칸에서 끌어다 놓을 수 있게)."""
    out = []
    for vid, v in videos.items():
        st, sn = v.get("status", {}), v.get("snippet", {})
        if st.get("privacyStatus") not in ("private", "unlisted") or st.get("publishAt") or sn.get("liveBroadcastContent") == "upcoming":
            continue
        if iso_duration_seconds(v.get("contentDetails", {}).get("duration", "")) <= max_short:
            continue
        title = sn.get("title", "")
        out.append({"id": vid, "title": title, "who": content_label(title), "kind": "long", "state": "unscheduled", "date": "", "time": "",
                    "privacy": st.get("privacyStatus")})
    out.sort(key=lambda e: natural_key(e["who"] or e["title"]))
    return out


def render_calendar(events: list[dict], undated: dict, channel: str, now: datetime, refresh: int = 0, plan: list[dict] | None = None,
                    tray: list[dict] | None = None) -> str:
    template = (BASE / "calendar_template.html").read_text(encoding="utf-8")
    data = {
        "channel": channel, "today": now.strftime("%Y-%m-%d"), "generated": now.strftime("%Y-%m-%d %H:%M:%S" if refresh else "%Y-%m-%d %H:%M"),
        "events": events, "undated": undated, "refresh": refresh, "plan": plan, "tray": tray or [],
    }
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")  # 제목에 </script> 가 있어도 안전
    return template.replace("/*__DATA__*/null", payload)


def write_calendar(cfg, videos: dict, channel_title: str, refresh: int = 0, verbose: bool = False) -> tuple[Path, int, int]:
    tz = tz_of(cfg)
    events, undated = calendar_events(videos, tz, int(cfg["shorts_max_seconds"]))
    plan_path = resolve(cfg, "plan_file").with_name(CALENDAR_PLAN_FILE)
    notes = None
    tray = unscheduled_longs(videos, int(cfg["shorts_max_seconds"]))
    if plan_path.exists():
        shown, notes = apply_calendar_plan(events, plan_path.read_text(encoding="utf-8-sig"), datetime.now(tz).date(), tray)
        if verbose:
            warns = [n["text"] for n in notes if n["level"] == "warn"]
            print(f"일정 계획({plan_path.name}) 반영 · 확인할 점 {len(warns)}개")
            for w in warns:
                print(f"  ⚠ {w}")
    out = resolve(cfg, "plan_file").with_name(CALENDAR_FILE)
    out.write_text(render_calendar(shown if notes is not None else events, undated, channel_title, datetime.now(tz), refresh, notes, tray), encoding="utf-8")
    scheduled = [e for e in events if e["state"] == "scheduled"]
    longs = sum(1 for e in scheduled if e["kind"] == "long")
    return out, longs, len(scheduled) - longs


def watch_calendar(cfg, yt, videos: dict, channel_title: str, every: int, sleep=None, rounds: int | None = None) -> None:
    """이미 아는 영상들의 예약 정보만 다시 받아 달력을 갱신 (1회에 영상 50개당 할당량 1)."""
    import time as _time
    sleep = sleep or _time.sleep
    ids = list(videos)
    tz = tz_of(cfg)
    last = None
    n = 0
    while rounds is None or n < rounds:
        sleep(every)
        n += 1
        try:
            fresh = get_videos(yt, ids)
        except Exception as e:  # 잠깐의 네트워크 오류로 멈추지 않도록
            reason, msg = api_error_text(e)
            print(f"[{datetime.now(tz):%H:%M:%S}] 갱신 실패 ({reason or msg}) · 다음 차례에 다시 시도합니다")
            continue
        videos.clear()
        videos.update(fresh)  # 끝낼 때 마지막 상태로 달력을 고정하기 위해
        _, longs, shorts = write_calendar(cfg, fresh, channel_title, every)
        sig = json.dumps({k: (v.get("status", {}).get("publishAt"), v.get("status", {}).get("privacyStatus"), v.get("snippet", {}).get("title")) for k, v in fresh.items()}, sort_keys=True)
        if sig != last and last is not None:
            print(f"[{datetime.now(tz):%H:%M:%S}] 변경 반영 · 예약된 롱폼 {longs}개 · 쇼츠 {shorts}개")
        last = sig


def cmd_calendar(cfg, args):
    if getattr(args, "edit_plan", False):
        plan_path = resolve(cfg, "plan_file").with_name(CALENDAR_PLAN_FILE)
        if not plan_path.exists():
            plan_path.write_text(CALENDAR_PLAN_HELP, encoding="utf-8")
        print(f"{plan_path.name} 를 엽니다. 저장한 뒤 `python yt.py calendar` 로 달력을 다시 여세요. (계획을 지우려면 이 파일을 지우면 됩니다)")
        open_in_notepad(plan_path)
        return
    yt = get_service(cfg, interactive=True)
    channel_title, videos = all_my_videos(yt, cfg)
    cache = resolve(cfg, "plan_file").with_name("videos_cache.json")
    cache.write_text(json.dumps(videos, ensure_ascii=False, indent=1), encoding="utf-8")  # 다음 조회 때 누락 보충용
    every = max(30, int(args.every)) if getattr(args, "watch", False) else 0
    out, longs, shorts = write_calendar(cfg, videos, channel_title, every, verbose=True)
    print(f"예약된 롱폼 {longs}개 · 쇼츠 {shorts}개 → {out.name} (브라우저로 열기)")
    if sys.platform == "win32":
        try:
            os.startfile(str(out))
        except OSError:
            pass
    if every:
        print(f"실시간 모드: {every}초마다 스튜디오에서 바꾼 예약을 달력에 반영합니다. 이 창은 켜두세요 (끝내려면 Ctrl+C).")
        print("※ 새로 올린 영상은 끝내고 다시 실행해야 들어옵니다.")
        try:
            watch_calendar(cfg, yt, videos, channel_title, every)
        except KeyboardInterrupt:
            write_calendar(cfg, videos, channel_title, 0)  # 자동 새로고침 끄기
            print("실시간 모드를 끝냈습니다.")


# ---------------------------------------------------------------- 명령: comment (공개된 쇼츠에 채널 댓글)

DEFAULT_COMMENTS = [
    "풀영상은 쇼츠 하단에서 확인하실 수 있어요 👇",
    "전체 영상은 쇼츠 하단 영상에서 보실 수 있어요 👇",
    "더 자세한 내용은 쇼츠 하단 풀영상에서 확인해보세요 🙂",
]


def pick_comment(row: dict, texts: list[str]) -> str | None:
    """plan.csv 의 comment 열: 비우면 기본 문구(영상마다 돌아가며), '-' 면 댓글 안 담, 그 외엔 그 문구."""
    custom = (row.get("comment") or "").strip()
    if custom == "-":
        return None
    if custom:
        return custom
    return texts[zlib.crc32(row["video_id"].encode()) % len(texts)]  # 같은 문구 반복을 줄여 스팸 판정 예방


def comment_candidates(rows: list[dict], tz: ZoneInfo, now: datetime, days: int) -> list[dict]:
    """예약 시간이 최근 days 일 안에 지난 쇼츠 (PC 가 꺼져 있던 동안 놓친 것도 다음 실행 때 처리)."""
    out = []
    for r in rows:
        if r["is_short"] != "Y" or not r["publish_at"]:
            continue
        try:
            t = parse_local(r["publish_at"], tz)
        except ValueError:
            continue
        if now - timedelta(days=days) <= t <= now:
            out.append(r)
    return out


def channel_commented(yt, video_id: str, channel_id: str) -> bool:
    token = None
    for _ in range(3):  # 새 쇼츠는 댓글이 적어 보통 1페이지면 충분
        resp = yt.commentThreads().list(part="snippet", videoId=video_id, maxResults=100, pageToken=token).execute()
        for it in resp.get("items", []):
            author = it["snippet"]["topLevelComment"]["snippet"].get("authorChannelId", {}).get("value")
            if author == channel_id:
                return True
        token = resp.get("nextPageToken")
        if not token:
            return False
    return False


def extra_short_rows(rows: list[dict], cache: dict, recent: dict, tz: ZoneInfo, now: datetime, days: int, max_short: int) -> list[dict]:
    """plan.csv 에 없는 쇼츠(스튜디오에서 직접 예약한 것)도 자동 댓글 대상으로.
    cache: videos_cache.json (예약 시간 기억), recent: 방금 받은 최근 공개 영상들."""
    have = {r["video_id"] for r in rows}
    out = {}
    for src in (cache, recent):
        for vid, v in src.items():
            if vid in have or vid in out:
                continue
            st, sn = v.get("status", {}), v.get("snippet", {})
            if iso_duration_seconds(v.get("contentDetails", {}).get("duration", "")) > max_short:
                continue
            when = st.get("publishAt") or (sn.get("publishedAt") if st.get("privacyStatus") == "public" else None)
            if not when:
                continue
            t = parse_api_time(when)
            if not (now - timedelta(days=days) <= t <= now):
                continue
            row = {c: "" for c in COLUMNS}
            row.update(video_id=vid, current_title=sn.get("title", ""), is_short="Y", publish_at=fmt_local(t, tz))
            out[vid] = row
    return list(out.values())


def recent_public_videos(yt, max_results: int = 25) -> dict:
    """최근 공개된 내 영상 (검색 1회 · 할당량 100). 스튜디오에서 예약한 쇼츠를 놓치지 않기 위함."""
    resp = yt.search().list(part="id", forMine=True, type="video", order="date", maxResults=max_results).execute()
    ids = [it["id"]["videoId"] for it in resp.get("items", []) if it.get("id", {}).get("videoId")]
    return get_videos(yt, ids) if ids else {}


def run_comments(yt, rows, tz, now, days, texts, execute, done_ids: set | None = None) -> dict:
    """done_ids: 이미 댓글을 단(또는 있는 것을 확인한) 쇼츠. 주면 건너뛰고, 새로 확인한 것을 여기에 더함."""
    stats = {"posted": 0, "failed": 0, "waiting": 0, "done": 0}
    cands = [r for r in comment_candidates(rows, tz, now, days) if done_ids is None or r["video_id"] not in done_ids]
    if not cands:
        print(f"최근 {days}일 안에 공개 시간이 지난 예약 쇼츠가 없습니다.")
        return stats
    channel_id = yt.channels().list(part="id", mine=True).execute()["items"][0]["id"]
    videos = get_videos(yt, [r["video_id"] for r in cands])
    todo = []
    for r in cands:
        text = pick_comment(r, texts)
        if text is None:
            continue
        v = videos.get(r["video_id"])
        if not v or v.get("status", {}).get("privacyStatus") != "public":
            stats["waiting"] += 1  # 아직 공개 전 (유튜브 반영이 몇 분 늦을 수 있음)
            continue
        try:
            if channel_commented(yt, r["video_id"], channel_id):
                stats["done"] += 1
                if done_ids is not None:
                    done_ids.add(r["video_id"])
                continue
        except Exception as e:
            reason, msg = api_error_text(e)
            print(f"  - 건너뜀 ({reason or msg}): {r['current_title']}")
            continue
        todo.append((r, text))
    for r, text in todo:
        print(f"  {'→' if execute else '(미리보기)'} {r['current_title']}  :  {text}")
    if not todo:
        print(f"새로 댓글 달 영상 없음 (이미 댓글 있음 {stats['done']}개 · 아직 공개 전 {stats['waiting']}개)")
        return stats
    if not execute:
        print(f"\n[미리보기] {len(todo)}개 영상에 위 댓글을 답니다. 실제로 달기: python yt.py comment --execute")
        return stats
    for r, text in todo:
        body = {"snippet": {"videoId": r["video_id"], "topLevelComment": {"snippet": {"textOriginal": text}}}}
        try:
            yt.commentThreads().insert(part="snippet", body=body).execute()
            stats["posted"] += 1
            if done_ids is not None:
                done_ids.add(r["video_id"])
        except Exception as e:
            reason, msg = api_error_text(e)
            stats["failed"] += 1
            print(f"  ✗ {r['current_title']}: {reason} {msg}")
            if reason in ("quotaExceeded", "dailyLimitExceeded"):
                break
    print(f"댓글 {stats['posted']}개 달림, 실패 {stats['failed']}개")
    return stats


LONG_COMMENT_FILE = "longform_comments.txt"
LONG_COMMENT_HELP = "# 롱폼이 공개되면 자동으로 달 채널 댓글. 한 줄에 하나: 영상주소 또는 영상ID|댓글  (줄바꿈은 \\n)\n"


def run_longform_comments(yt, path: Path, execute: bool, channel_id: str | None = None) -> dict:
    """longform_comments.txt 에 적어둔 롱폼이 공개되면 그 댓글을 한 번만 단다. 달고 나면 파일에서 빼서 _done 파일로 옮김."""
    stats = {"posted": 0, "failed": 0, "waiting": 0, "done": 0}
    if not path.exists():
        return stats
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    pairs = []
    for key, text in parse_replies("\n".join(lines)):
        try:
            vid = video_id_from(key)
        except UserError:
            print(f"  - 영상 주소를 알 수 없어 건너뜀: {key}")
            continue
        if text.strip() and not is_no_post(text):
            pairs.append((vid, text))
    if not pairs:
        return stats
    print(f"[롱폼] 댓글 예약 {len(pairs)}개 확인")
    channel_id = channel_id or yt.channels().list(part="id", mine=True).execute()["items"][0]["id"]
    videos = get_videos(yt, list(dict.fromkeys(v for v, _ in pairs)))
    todo, finished = [], set()
    for vid, text in pairs:
        v = videos.get(vid)
        if not v:
            print(f"  - 내 채널에서 찾을 수 없는 영상: {vid}")
            continue
        title = v.get("snippet", {}).get("title", vid)
        if v.get("status", {}).get("privacyStatus") != "public":
            stats["waiting"] += 1
            continue
        try:
            if channel_commented(yt, vid, channel_id):
                stats["done"] += 1
                finished.add(vid)
                continue
        except Exception as e:
            reason, msg = api_error_text(e)
            print(f"  - 건너뜀 ({reason or msg}): {title}")
            continue
        todo.append((vid, title, text))
    for vid, title, text in todo:
        print(f"  {'→' if execute else '(미리보기)'} {title}  :  {text}")
    if not todo:
        print(f"  새로 댓글 달 롱폼 없음 (이미 댓글 있음 {stats['done']}개 · 아직 공개 전 {stats['waiting']}개)")
    elif not execute:
        print(f"\n[미리보기] 롱폼 {len(todo)}개에 위 댓글을 답니다. 실제로 달기: python yt.py comment --execute")
        return stats
    for vid, title, text in todo:
        body = {"snippet": {"videoId": vid, "topLevelComment": {"snippet": {"textOriginal": text}}}}
        try:
            yt.commentThreads().insert(part="snippet", body=body).execute()
            stats["posted"] += 1
            finished.add(vid)
        except Exception as e:
            reason, msg = api_error_text(e)
            stats["failed"] += 1
            print(f"  ✗ {title}: {reason} {msg}")
            if reason in ("quotaExceeded", "dailyLimitExceeded"):
                break
    if todo:
        print(f"  롱폼 댓글 {stats['posted']}개 달림, 실패 {stats['failed']}개")
    if execute and finished:  # 끝난 영상 줄은 빼서 기록 파일로 (다음 실행 때 다시 확인하지 않도록)
        keep, moved = [], []
        for line in lines:
            key = line.split("|", 1)[0].strip()
            try:
                hit = "|" in line and not line.strip().startswith("#") and video_id_from(key) in finished
            except UserError:
                hit = False
            (moved if hit else keep).append(line)
        path.write_text("\n".join(keep) + "\n", encoding="utf-8")
        done_file = path.with_name(path.stem + "_done.txt")
        with done_file.open("a", encoding="utf-8") as f:
            f.write("\n".join(moved) + "\n")
    return stats


COMMENT_DONE_FILE = "comment_done.txt"  # 댓글 단 쇼츠 ID (5분마다 확인할 때 API 를 쓰지 않으려고 기억)
LOGIN_ALERT_FILE = ".login_alert"
LOGIN_ALERT_EVERY = 3 * 3600  # 로그인 만료 알림 창은 3시간에 한 번만


def auto_service(cfg, base: Path, auto: bool):
    """작업 스케줄러 실행 중 로그인이 끊겼으면 종료 코드 3 → 배치 파일이 알림 창을 띄움 (3시간에 한 번)."""
    try:
        return get_service(cfg, interactive=not auto, need_comments=True)
    except UserError as e:
        marker = base / LOGIN_ALERT_FILE
        import time as _time
        if auto and (not marker.exists() or _time.time() - marker.stat().st_mtime > LOGIN_ALERT_EVERY):
            marker.write_text(str(e), encoding="utf-8")
            print(f"[{datetime.now(tz_of(cfg)):%Y-%m-%d %H:%M}] 오류: {e}", file=sys.stderr)
            sys.exit(3)
        raise


def quick_candidates(rows, cache, tz, now, days, max_short, done) -> list[dict]:
    """API 없이 plan.csv · videos_cache.json 만으로 '공개 시간이 지났는데 아직 댓글 확인 안 한 쇼츠'."""
    extra = extra_short_rows(rows, cache, {}, tz, now, days, max_short)
    return [r for r in comment_candidates(rows + extra, tz, now, days) if r["video_id"] not in done]


def cmd_comment(cfg, args):
    tz = tz_of(cfg)
    base = resolve(cfg, "plan_file").parent
    long_file = resolve(cfg, "plan_file").with_name(LONG_COMMENT_FILE)
    if getattr(args, "edit_long", False):
        if not long_file.exists():
            long_file.write_text(LONG_COMMENT_HELP, encoding="utf-8")
        print(f"{long_file.name} 를 엽니다. '영상주소|댓글' 형식으로 적고 저장(Ctrl+S)하세요.")
        open_in_notepad(long_file)
        return
    rows = load_plan(resolve(cfg, "plan_file"))
    texts = cfg.get("comment", {}).get("texts") or DEFAULT_COMMENTS
    now = datetime.now(tz)
    max_short = int(cfg["shorts_max_seconds"])
    cache_path = resolve(cfg, "plan_file").with_name("videos_cache.json")
    done_path = base / COMMENT_DONE_FILE
    done = set(done_path.read_text(encoding="utf-8").split()) if done_path.exists() else set()

    def load_cache():
        try:
            return json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
        except ValueError:
            return {}

    if getattr(args, "quick", False):
        # 5분마다: 공개 시간이 막 지난 쇼츠가 있을 때만 유튜브에 접속 (그 외엔 할당량 0)
        cands = quick_candidates(rows, load_cache(), tz, now, args.days, max_short, done)
        if not cands:
            return
        yt = auto_service(cfg, base, args.auto)
        print(f"[{now:%Y-%m-%d %H:%M}] 공개된 쇼츠 댓글 확인 (빠른 확인)")
        run_comments(yt, cands, tz, now, args.days, texts, args.execute, done)
        if args.execute:
            done_path.write_text("\n".join(sorted(done)) + "\n", encoding="utf-8")
        return

    yt = auto_service(cfg, base, args.auto)
    print(f"[{now:%Y-%m-%d %H:%M}] 공개된 쇼츠 댓글 확인")
    if getattr(args, "refresh", False):
        _, videos = all_my_videos(yt, cfg)  # 스튜디오에서 예약한 쇼츠까지 공개 시간을 미리 알아둠
        cache_path.write_text(json.dumps(videos, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"  예약 정보 새로 받음 ({len(videos)}개)")
    try:
        recent = recent_public_videos(yt)
    except Exception as e:  # 검색이 막혀도 plan.csv · 캐시만으로 계속
        reason, msg = api_error_text(e)
        print(f"  ※ 최근 공개 영상 확인 실패 ({reason or msg}) · 예약 목록 기준으로만 확인합니다")
        recent = {}
    extra = extra_short_rows(rows, load_cache(), recent, tz, now, args.days, max_short)
    run_comments(yt, rows + extra, tz, now, args.days, texts, args.execute, done)
    if args.execute:
        done_path.write_text("\n".join(sorted(done)) + "\n", encoding="utf-8")
    run_longform_comments(yt, long_file, args.execute)


# ---------------------------------------------------------------- 명령: replies (시청자 댓글 반자동 답글)

REPLIES_TODO_FILE = "replies_todo.txt"
REPLIES_FILE = "replies.txt"
DEFAULT_REPLY_FOOTER = "구독 좋아요 하이프까지 해주시면 더 나은 건강 정보로 보답드리겠습니다."


def one_line(text: str) -> str:
    return " ".join((text or "").split()).replace("|", "｜")


def video_id_from(text: str) -> str:
    """유튜브 주소(watch?v= · youtu.be · shorts) 또는 영상 ID 에서 11자리 ID 추출."""
    m = re.search(r"(?:v=|youtu\.be/|shorts/|live/)([\w-]{11})", text or "")
    if m:
        return m.group(1)
    if re.fullmatch(r"[\w-]{11}", (text or "").strip()):
        return text.strip()
    raise UserError(f"영상 주소나 ID 를 알 수 없습니다: {text}")


def fetch_unanswered(yt, channel_id: str, now: datetime, days: int, max_pages: int = 5, video_id: str | None = None) -> list[dict]:
    """시청자가 쓰고 채널이 아직 답글을 안 단 댓글 (최신순).
    video_id 가 없으면 채널 전체의 최근 days 일, 있으면 그 영상의 모든 댓글."""
    out, token = [], None
    where = {"videoId": video_id} if video_id else {"allThreadsRelatedToChannelId": channel_id}
    for _ in range(max_pages):  # 페이지당 할당량 1
        resp = yt.commentThreads().list(
            part="snippet,replies", order="time", maxResults=100, textFormat="plainText", pageToken=token, **where,
        ).execute()
        for th in resp.get("items", []):
            top = th["snippet"]["topLevelComment"]
            sn = top["snippet"]
            if not video_id and parse_api_time(sn["publishedAt"]) < now - timedelta(days=days):
                return out
            if sn.get("authorChannelId", {}).get("value") == channel_id:
                continue  # 채널이 쓴 댓글
            replies = (th.get("replies") or {}).get("comments", [])
            if any(r["snippet"].get("authorChannelId", {}).get("value") == channel_id for r in replies):
                continue  # 이미 답글 달았음
            # 답글이 많은 댓글은 일부만 함께 오므로, 전부 확인해서 채널 답글이 있는지 봄
            if th["snippet"].get("totalReplyCount", 0) > len(replies) and channel_replied(yt, top["id"], channel_id):
                continue
            out.append({
                "id": top["id"], "video_id": th["snippet"].get("videoId", ""),
                "author": sn.get("authorDisplayName", ""), "text": sn.get("textDisplay", ""),
            })
        token = resp.get("nextPageToken")
        if not token:
            break
    return out


def parse_replies(text: str) -> list[tuple[str, str]]:
    """'댓글ID|답글' 줄들. '#' 로 시작하는 줄과 빈 줄은 무시, 답글 속 \\n 은 줄바꿈."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "|" not in line:
            continue
        cid, reply = (x.strip() for x in line.split("|", 1))
        if cid:
            out.append((cid, reply.replace("\\n", "\n")))
    return out


def reply_footers(cfg: dict) -> list[str]:
    rc = cfg.get("reply", {})
    if rc.get("footers"):
        return list(rc["footers"])
    return [rc.get("footer", DEFAULT_REPLY_FOOTER)]


def with_footer(reply: str, footer) -> str:
    """footer 가 여러 개면 댓글마다 돌아가며 사용 (같은 문장 반복을 줄임)."""
    reply = reply.strip()
    footers = footer if isinstance(footer, list) else [footer]
    footers = [f for f in footers if f]
    if not footers or any(f in reply for f in footers):
        return reply
    f = footers[zlib.crc32(reply.encode()) % len(footers)]
    return f"{reply}\n\n{f}"


NO_POST = {"-", "SKIP", "REVIEW"}  # 답글 안 담 (REVIEW 는 운영자가 직접 판단)


def is_no_post(reply: str) -> bool:
    return reply.strip().upper() in NO_POST


def channel_replied(yt, parent_id: str, channel_id: str) -> bool:
    resp = yt.comments().list(part="snippet", parentId=parent_id, maxResults=100).execute()
    return any(c["snippet"].get("authorChannelId", {}).get("value") == channel_id for c in resp.get("items", []))


def import_replies(yt, src: Path, footers: list[str], limit: int | None, delay: float, yes: bool, tz: ZoneInfo, sleep=None) -> int:
    import time as _time
    sleep = sleep or _time.sleep
    # 같은 댓글이 여러 번 있으면 아래에 새로 붙여넣은 답글로 대체 (자리는 처음 위치 유지)
    pairs = list(dict(parse_replies(src.read_text(encoding="utf-8-sig"))).items())
    batch = pairs[:limit] if limit else pairs
    rest = pairs[len(batch):]
    items = [(cid, with_footer(r, footers)) for cid, r in batch if not is_no_post(r)]
    review = [cid for cid, r in batch if r.strip().upper() == "REVIEW"]
    for cid, r in items:
        print(f"■ {cid}\n{r}\n")
    if review:
        print(f"직접 확인할 댓글 {len(review)}개 (답글 안 담): {', '.join(review)}")
    print(f"이번에 {len(items)}개 답글 · 남은 것 {len(rest)}개 · 예상 할당량 {len(items) * 50} / 하루 10,000")
    if not items and not rest:
        return 0
    if items and not yes and input("\n위 답글을 실제로 답니다. 계속할까요? (y/N) ").strip().lower() != "y":
        print("취소했습니다.")
        return 0
    ok, failed_at, failed = 0, None, set()
    channel_id = yt.channels().list(part="id", mine=True).execute()["items"][0]["id"] if items else None
    for n, (cid, r) in enumerate(items):
        try:
            if channel_replied(yt, cid, channel_id):  # 이미 답글 단 댓글은 다시 달지 않음 (파일을 새로 붙여넣어도 안전)
                print(f"  - 이미 답글 있음, 건너뜀: {cid}")
                continue
            yt.comments().insert(part="snippet", body={"snippet": {"parentId": cid, "textOriginal": r}}).execute()
            ok += 1
            print(f"  ✓ {ok}/{len(items)}")
        except Exception as e:
            reason, msg = api_error_text(e)
            print(f"  ✗ {cid}: {reason} {msg}")
            failed.add(cid)  # 실패한 답글은 파일에 남겨 다음에 다시 시도
            if reason in ("quotaExceeded", "dailyLimitExceeded"):
                failed_at = n
                break
        if delay and n + 1 < len(items):
            sleep(delay)  # 한꺼번에 몰아서 달지 않도록 간격
    done_ids = ({cid for cid, _ in items[: failed_at if failed_at is not None else len(items)]} - failed) | {cid for cid, r in batch if is_no_post(r)}
    remaining = [(cid, r) for cid, r in pairs if cid not in done_ids]
    stamp = f"{datetime.now(tz):%Y%m%d-%H%M%S}"
    src.with_name(f"replies_done_{stamp}.txt").write_text(
        "\n".join(f"{cid}|{r}" for cid, r in batch if cid in done_ids) + "\n", encoding="utf-8")
    if remaining:
        src.write_text("\n".join(f"{cid}|{r.replace(chr(10), chr(92) + 'n')}" for cid, r in remaining) + "\n", encoding="utf-8")
        if failed:
            print(f"실패 {len(failed)}개는 {src.name} 에 남겨뒀습니다. 위 ✗ 사유를 확인해주세요.")
        print(f"답글 {ok}개 달림. 남은 {len(remaining)}개는 {src.name} 에 그대로 있으니 내일 같은 명령으로 이어서 다세요.")
    else:
        src.unlink()
        print(f"답글 {ok}개 달림. 모두 끝났습니다.")
    return ok


def cmd_replies(cfg, args):
    tz = tz_of(cfg)
    base = resolve(cfg, "plan_file").parent
    auto = getattr(args, "auto", False)
    if args.do_import:
        src = base / REPLIES_FILE
        if not src.exists() or not parse_replies(src.read_text(encoding="utf-8-sig")):
            if auto:
                print(f"[{datetime.now(tz):%Y-%m-%d %H:%M}] 달 답글이 없습니다 ({src.name} 비어 있음).")
                return
            src.write_text("", encoding="utf-8")
            print(f"{src.name} 를 메모장으로 엽니다. Claude 가 준 답글을 붙여넣고 저장(Ctrl+S)한 뒤 이 명령을 다시 실행하세요.")
            open_in_notepad(src)
            return
        yt = get_service(cfg, interactive=not auto, need_comments=True)
        if auto:
            print(f"[{datetime.now(tz):%Y-%m-%d %H:%M}] 예약 답글 달기")
        import_replies(yt, src, reply_footers(cfg), args.limit, args.delay, args.yes or auto, tz)
        return

    yt = get_service(cfg, interactive=not auto, need_comments=True)
    channel_id = yt.channels().list(part="id", mine=True).execute()["items"][0]["id"]
    vid = video_id_from(args.video) if args.video else None
    todo = fetch_unanswered(yt, channel_id, datetime.now(tz), args.days, max_pages=20 if vid else 5, video_id=vid)
    if not todo:
        print("답글이 필요한 시청자 댓글이 없습니다." if vid else f"최근 {args.days}일 동안 답글이 필요한 시청자 댓글이 없습니다.")
        return
    titles = {v: x["snippet"]["title"] for v, x in get_videos(yt, list({t["video_id"] for t in todo})).items()}
    lines = ["# 형식: 댓글ID|영상 제목|작성자|댓글 내용  → 전체 복사해서 Claude 에게 '답글 써줘' 라고 붙여넣으세요"]
    lines += [f"{t['id']}|{one_line(titles.get(t['video_id'], ''))}|{one_line(t['author'])}|{one_line(t['text'])}" for t in todo]
    out = base / REPLIES_TODO_FILE
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"답글 안 단 시청자 댓글 {len(todo)}개 → {out.name}")
    open_in_notepad(out)


# ---------------------------------------------------------------- 명령: transcript (내 영상 자막 → 텍스트)


def srt_to_text(srt: str) -> str:
    out = []
    for line in srt.splitlines():
        line = line.strip()
        if not line or line.isdigit() or "-->" in line:
            continue
        line = re.sub(r"<[^>]+>", "", line)
        if not out or out[-1] != line:  # 자동 자막의 중복 줄 제거
            out.append(line)
    return "\n".join(out)


QUOTA_CAPTIONS = 250  # captions.list 50 + captions.download 200 (영상 1개당)


def srt_to_paragraphs(srt: str, every: int = 20) -> str:
    """SRT → '[03:15] 문장…' 단락 (약 every 초마다 새 단락). 자동 자막의 반복 줄은 뺌."""
    paras, cur, start, last = [], [], None, None
    for block in re.split(r"\n\s*\n", srt.replace("\r", "")):
        lines = [l.strip() for l in block.strip().splitlines() if l.strip()]
        times = [l for l in lines if "-->" in l]
        if not times:
            continue
        m = re.match(r"(\d+):(\d+):(\d+)", times[0])
        if not m:
            continue
        sec = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
        for text in lines[lines.index(times[0]) + 1:]:
            text = re.sub(r"<[^>]+>", "", text).strip()
            if not text or text == last:
                continue
            last = text
            if start is None or sec - start >= every:
                if cur:
                    paras.append((start, " ".join(cur)))
                cur, start = [], sec
            cur.append(text)
    if cur:
        paras.append((start, " ".join(cur)))
    stamp = lambda t: f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60:02d}:{t % 60:02d}"
    return "\n".join(f"[{stamp(t)}] {txt}" for t, txt in paras)


def download_captions(yt, vid: str) -> str:
    tracks = yt.captions().list(part="snippet", videoId=vid).execute().get("items", [])
    if not tracks:
        raise UserError("자막 없음 (자동 자막이 아직 안 만들어졌을 수 있어요)")
    # 한국어 · 직접 올린 자막 우선, 없으면 자동 자막
    tracks.sort(key=lambda t: (t["snippet"].get("language", "") != "ko", t["snippet"].get("trackKind") == "asr"))
    try:
        data = yt.captions().download_media(id=tracks[0]["id"], tfmt="srt").execute()
    except Exception as e:
        reason, msg = api_error_text(e)
        raise UserError(f"자막을 받지 못함 ({reason or msg})")
    return data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)


def safe_filename(text: str) -> str:
    return re.sub(r'[\\/:*?"<>|\r\n]+', " ", text).strip()[:80] or "영상"


def cmd_transcript(cfg, args):
    if getattr(args, "scheduled", False):
        return transcript_scheduled(cfg, args)
    if not args.video:
        raise UserError("영상 주소를 넣거나, 예약된 롱폼 전부는 --scheduled 를 붙여주세요.")
    vid = video_id_from(args.video)
    yt = get_service(cfg, need_comments=True)
    title = get_videos(yt, [vid]).get(vid, {}).get("snippet", {}).get("title", vid)
    try:
        srt = download_captions(yt, vid)
    except UserError as e:
        raise UserError(f"{e}. 스튜디오 → 해당 영상 → 자막 → 점 3개 → 다운로드(.srt) 로 받아 내용을 붙여넣어 주세요.")
    text = srt_to_paragraphs(srt) if getattr(args, "times", False) else srt_to_text(srt)
    out = resolve(cfg, "plan_file").with_name(f"transcript_{vid}.txt")
    out.write_text(f"# {title}\n{text}\n", encoding="utf-8")
    print(f"자막 {len(text)}자 → {out.name}")
    open_in_notepad(out)


def transcript_scheduled(cfg, args, yt=None) -> list[Path]:
    """예약된(공개 전) 롱폼 자막을 transcripts 폴더에 '날짜_출연자.txt' 로 한꺼번에 저장. 이미 받은 영상은 건너뜀."""
    tz = tz_of(cfg)
    yt = yt or get_service(cfg, need_comments=True)
    _, videos = all_my_videos(yt, cfg)
    max_short = int(cfg["shorts_max_seconds"])
    todo = []
    for vid, v in videos.items():
        st, sn = v.get("status", {}), v.get("snippet", {})
        if st.get("privacyStatus") == "public" or not st.get("publishAt"):
            continue
        if iso_duration_seconds(v.get("contentDetails", {}).get("duration", "")) <= max_short:
            continue
        todo.append((parse_api_time(st["publishAt"]), vid, sn.get("title", vid)))
    todo.sort()
    folder = resolve(cfg, "plan_file").with_name("transcripts")
    folder.mkdir(exist_ok=True)
    have = {p.stem.rsplit("_", 1)[-1] for p in folder.glob("*.txt")}
    if not getattr(args, "overwrite", False):
        todo = [t for t in todo if t[1] not in have]
    if getattr(args, "limit", None):
        todo = todo[: args.limit]
    if not todo:
        print(f"새로 받을 예약 롱폼 자막이 없습니다 (이미 받은 것은 {folder.name} 폴더에 있어요).")
        return []
    print(f"예약된 롱폼 {len(todo)}개 자막 받기 · 예상 할당량 {len(todo) * QUOTA_CAPTIONS} / 하루 10,000")
    saved = []
    for when, vid, title in todo:
        name = content_label(title) or title[:30]
        try:
            srt = download_captions(yt, vid)
        except UserError as e:
            print(f"  ✗ {fmt_local(when, tz)[5:]} {name}: {e}")
            if "quotaExceeded" in str(e) or "dailyLimitExceeded" in str(e):
                print("오늘 할당량을 다 썼습니다. 내일 같은 명령을 다시 실행하면 남은 것만 받습니다.")
                break
            continue
        body = srt_to_paragraphs(srt) if not getattr(args, "plain", False) else srt_to_text(srt)
        path = folder / f"{fmt_local(when, tz)[:10]}_{safe_filename(name)}_{vid}.txt"
        path.write_text(f"# {title}\n# 공개 예정: {fmt_local(when, tz)} · https://youtu.be/{vid}\n\n{body}\n", encoding="utf-8")
        saved.append(path)
        print(f"  ✓ {fmt_local(when, tz)[5:]} {name}  ({len(body)}자)")
    print(f"\n{len(saved)}개 저장 → {folder}")
    if saved and sys.platform == "win32":
        try:
            os.startfile(str(folder))
        except OSError:
            pass
    return saved


# ---------------------------------------------------------------- 명령: export / import (Claude 대화창과 주고받기, 무료)

EXPORT_FILE = "for_claude.txt"
IMPORT_FILE = "tags.txt"


def open_in_notepad(path: Path) -> None:
    if sys.platform == "win32":
        try:
            os.startfile(str(path))  # 윈도우: 기본 프로그램(메모장)으로 열기
        except OSError:
            pass


def cmd_export(cfg, args):
    """아직 해시태그가 없는 영상의 'video_id|제목' 목록을 만들어 Claude 대화창에 붙여넣게 함."""
    plan_path = resolve(cfg, "plan_file")
    rows = [r for r in load_plan(plan_path) if args.all or not r["new_description"]]
    if not rows:
        print("새로 해시태그를 넣을 영상이 없습니다. (모두 작성됨 · 전체를 다시 하려면 --all)")
        return
    lines = [f"{r['video_id']}|{r['current_title']}" + (f"|메모: {r['memo']}" if r["memo"] else "") for r in rows]
    out = plan_path.with_name(EXPORT_FILE)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{len(rows)}개 영상 목록 → {out.name}")
    print("메모장 내용을 전체 복사(Ctrl+A, Ctrl+C)해서 Claude 에게 '해시태그 써줘' 라고 붙여넣으세요.")
    open_in_notepad(out)


def parse_import_lines(text: str) -> dict[str, list[str]]:
    """'video_id|설명 본문|#해시태그들|검색 태그' 형식 줄들을 읽음 (앞뒤 공백·빈 줄 무시)."""
    out = {}
    for line in text.splitlines():
        parts = [x.strip() for x in line.strip().split("|")]
        if len(parts) == 4 and parts[0]:
            out[parts[0]] = parts
    return out


def import_rows(rows: list[dict], items: dict[str, list[str]], cache: dict, keep_existing: bool = True) -> tuple[int, int, list[str]]:
    """plan 행에 설명 · 해시태그 · 태그를 채움. 이미 설명이 있는 영상은 그 글을 살리고 해시태그만 붙임."""
    cfg = {"writing": {"max_generated_hashtags": 20, "fixed_hashtags": []}}
    by_id = {r["video_id"]: r for r in rows}
    filled = kept = 0
    for vid, (_, body, hashtags, tags) in items.items():
        r = by_id.get(vid)
        if not r:
            continue
        old = (cache.get(vid, {}).get("snippet", {}).get("description") or "").strip()
        base = old if (keep_existing and old) else body
        r["new_description"] = compose_description(base, hashtags.split(), cfg)
        r["new_tags"] = tags
        filled += 1
        kept += bool(keep_existing and old)
    missing = [vid for vid in items if vid not in by_id]
    return filled, kept, missing


def cmd_import(cfg, args):
    plan_path = resolve(cfg, "plan_file")
    src = Path(args.file) if args.file else plan_path.with_name(IMPORT_FILE)
    if not src.exists():
        src.write_text("", encoding="utf-8")
        print(f"{src.name} 를 메모장으로 엽니다. Claude 가 준 내용을 붙여넣고 저장(Ctrl+S)한 뒤 이 명령을 다시 실행하세요.")
        open_in_notepad(src)
        return
    items = parse_import_lines(src.read_text(encoding="utf-8-sig"))
    if not items:
        print(f"{src.name} 에 읽을 내용이 없습니다. Claude 가 준 내용을 붙여넣고 저장한 뒤 다시 실행하세요.")
        open_in_notepad(src)
        return
    rows = load_plan(plan_path)
    cache_path = plan_path.with_name("videos_cache.json")
    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    filled, kept, missing = import_rows(rows, items, cache, cfg["writing"].get("keep_existing_description", True))
    save_plan(rows, plan_path)
    print(f"{filled}개 영상에 해시태그·태그 채움 (그중 기존 설명 유지 {kept}개)")
    if missing:
        print(f"※ plan.csv 에 없는 영상 {len(missing)}개는 건너뜀: {', '.join(missing[:5])}")
    if filled:
        src.rename(src.with_name(f"tags_done_{datetime.now():%Y%m%d-%H%M%S}.txt"))  # 다음번에 섞이지 않게 보관
        print("다음: python yt.py apply  (미리보기)")


# ---------------------------------------------------------------- CLI


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # 윈도우 콘솔 한글 출력
    p = argparse.ArgumentParser(description="유튜브 쇼츠 예약·제목·설명 자동화 (공식 API)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("auth", help="구글 계정 연결")

    f = sub.add_parser("fetch", help="비공개 쇼츠 목록을 plan.csv 로 가져오기")
    f.add_argument("--all-types", action="store_true", help="쇼츠가 아닌 롱폼도 포함")
    f.add_argument("--include-public", action="store_true", help="공개/일부공개 영상도 포함 (제목·설명 수정용)")

    g = sub.add_parser("generate", help="Claude 로 제목·설명·태그 작성")
    g.add_argument("--overwrite", action="store_true", help="이미 쓴 것도 다시 작성")
    g.add_argument("--limit", type=int, help="최대 N개만")
    g.add_argument("--only", help="이 video_id 들만 (쉼표 구분)")
    g.add_argument("--include-long", action="store_true", help="롱폼도 포함")

    s = sub.add_parser("schedule", help="예약 시간 자동 배정")
    s.add_argument("--start", help="시작 날짜 YYYY-MM-DD (기본: 오늘)")
    s.add_argument("--times", help="하루 시간들, 예: 18:00,20:00,22:00 (기본: config.yaml)")
    s.add_argument("--overwrite", action="store_true", help="이미 정해진 시간도 다시 배정")
    s.add_argument("--limit", type=int, help="최대 N개만")
    s.add_argument("--include-long", action="store_true", help="롱폼도 포함")

    sub.add_parser("check", help="plan.csv 검사")

    a = sub.add_parser("apply", help="유튜브에 반영 (기본은 미리보기)")
    a.add_argument("--execute", action="store_true", help="실제로 반영")
    a.add_argument("--limit", type=int, help="최대 N개만 (처음엔 --limit 1 로 테스트 권장)")
    a.add_argument("--only", help="이 video_id 들만 (쉼표 구분)")
    a.add_argument("--yes", action="store_true", help="확인 질문 생략")

    v = sub.add_parser("verify", help="반영 결과 확인")
    v.add_argument("--only", help="이 video_id 들만 (쉼표 구분)")

    ls = sub.add_parser("list", help="쇼츠(기본) 또는 롱폼 제목 전체를 최신순으로 메모장에")
    ls.add_argument("--long", action="store_true", help="롱폼 목록")

    rs = sub.add_parser("reschedule", help="달력에서 옮긴 일정을 유튜브 예약에 한 번에 반영 (확인 후)")
    rs.add_argument("--yes", action="store_true", help="확인 질문 생략")

    sub.add_parser("linklist", help="관련 동영상 수동 연결 체크리스트")

    cal = sub.add_parser("calendar", help="롱폼·쇼츠 예약 달력을 브라우저로 보기")
    cal.add_argument("--watch", action="store_true", help="켜두면 스튜디오에서 바꾼 예약이 달력에 자동 반영")
    cal.add_argument("--every", type=int, default=60, help="--watch 갱신 간격(초), 기본 60 · 최소 30")
    cal.add_argument("--edit-plan", action="store_true", help="달력에만 그려볼 일정 계획 적기 (calendar_plan.txt)")

    rp = sub.add_parser("replies", help="답글 안 단 시청자 댓글 모으기 / --import 로 답글 달기")
    rp.add_argument("--import", dest="do_import", action="store_true", help="replies.txt 의 답글을 실제로 달기")
    rp.add_argument("--days", type=int, default=7, help="최근 며칠 동안의 댓글을 볼지 (기본 7)")
    rp.add_argument("--yes", action="store_true", help="확인 질문 생략")
    rp.add_argument("--video", help="이 영상(주소 또는 ID)의 모든 댓글을 모으기")
    rp.add_argument("--limit", type=int, help="--import 때 이번에 달 답글 수 (나머지는 다음에)")
    rp.add_argument("--delay", type=float, default=4, help="답글 사이 간격(초), 기본 4")
    rp.add_argument("--auto", action="store_true", help="작업 스케줄러용: 확인 질문 · 로그인 창 · 메모장 없이 실행")

    tr = sub.add_parser("transcript", help="내 영상 자막을 텍스트로 받기 (답글 근거용) · --scheduled 로 예약 롱폼 전부")
    tr.add_argument("video", nargs="?", help="영상 주소 또는 ID")
    tr.add_argument("--scheduled", action="store_true", help="예약된 롱폼 자막을 transcripts 폴더에 한꺼번에 (시간 표시 포함)")
    tr.add_argument("--times", action="store_true", help="영상 하나 받을 때도 [03:15] 시간 표시")
    tr.add_argument("--plain", action="store_true", help="--scheduled 때 시간 표시 없이 글만")
    tr.add_argument("--overwrite", action="store_true", help="이미 받은 영상도 다시 받기")
    tr.add_argument("--limit", type=int, help="이번에 받을 최대 개수")

    cm = sub.add_parser("comment", help="공개된 예약 쇼츠에 채널 댓글 달기 (기본은 미리보기)")
    cm.add_argument("--execute", action="store_true", help="실제로 댓글 달기")
    cm.add_argument("--days", type=int, default=3, help="최근 며칠 안에 공개된 쇼츠까지 확인할지 (기본 3)")
    cm.add_argument("--auto", action="store_true", help="작업 스케줄러용: 로그인 창을 띄우지 않음")
    cm.add_argument("--edit-long", action="store_true", help="롱폼 공개 때 달 댓글 적기 (longform_comments.txt 열기)")
    cm.add_argument("--quick", action="store_true", help="5분마다용: 공개 시간이 막 지난 쇼츠가 있을 때만 유튜브 접속")
    cm.add_argument("--refresh", action="store_true", help="스튜디오 예약까지 예약 정보를 새로 받음 (하루 1번용)")

    e = sub.add_parser("export", help="해시태그 없는 영상 목록을 Claude 에게 줄 형태로 만들기")
    e.add_argument("--all", action="store_true", help="이미 작성된 영상도 포함")

    i = sub.add_parser("import", help="Claude 가 준 해시태그(tags.txt)를 plan.csv 에 채우기")
    i.add_argument("file", nargs="?", help="읽을 파일 (기본: tags.txt)")

    args = p.parse_args(argv)
    cfg = load_config()
    handler = {
        "auth": cmd_auth, "fetch": cmd_fetch, "generate": cmd_generate, "schedule": cmd_schedule,
        "check": cmd_check, "apply": cmd_apply, "verify": cmd_verify, "linklist": cmd_linklist,
        "export": cmd_export, "import": cmd_import, "calendar": cmd_calendar, "reschedule": cmd_reschedule, "list": cmd_list, "comment": cmd_comment, "replies": cmd_replies, "transcript": cmd_transcript,
    }[args.cmd]
    try:
        handler(cfg, args)
    except UserError as e:
        print(f"오류: {e}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
