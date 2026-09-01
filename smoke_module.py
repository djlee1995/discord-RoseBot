import os
import re
import time
import random
import hashlib
import tempfile
import asyncio

import discord
from discord.utils import get

# =========================
# 연막(스모크) 로테이션 타이머 + 음성 TTS 알림
# =========================
#
# ■ 명령어 정리
#
#   ##입장
#     -> 명령 친 사람이 있는 음성 채널에 봇 입장
#        + 공통 음성(연막 시작/리프/카운트다운 등) 미리 캐싱해 시작 지연 제거
#
#   퇴장은 각 패널의 [👋 종료] 버튼으로 (확인 화면 거쳐 퇴장, 상태 전부 초기화)
#        진행 중인 연막 타이머와 저장된 진행상태(재개 위치)도 함께 초기화
#
#   ##연막 A,B,C                    ※ ##입장 먼저 필수
#     -> "연막 시작" 음성과 함께 시작 (첫 담당자 A가 그 순간 연막 사용, 1분 유지)
#        다음 담당자에게 "10초 전" / 5초 카운트다운(오·사·삼·이·일) 안내
#        A -> B -> C, 한 바퀴 끝나면 "리프 돌려주세요"
#        이후 역순(C -> B -> A)으로 핑퐁 반복 (정지/나가기 전까지)
#        이름은 콤마/공백 혼용 가능, 2명 이상
#        ※ 다시 치면 기존 타이머 취소 후 새로 시작 (중복 알림 없음)
#
#   ##연막 (이름 없이)             ※ ##입장 먼저 필수
#     -> 심플 모드: "연막 시작" 음성 후, 이름/리프 없이
#        1분마다 "연막 10초 전" / 5초 카운트다운만 반복
#
#   ##연막노리프 A,B,C               ※ ##입장 먼저 필수
#     -> ##연막과 동일하되 "리프 돌려주세요" 안내만 생략
#        이름 없이 쓰면 심플 모드 + 시작 시 "연막 시작" 안내
#
#   🛡️ 위협모드 (모드 선택 버튼 -> 팔라딘 이름 입력)
#     -> "위협 시작" 안내 후, 1분마다 "{이름}님 위협써야해요" 음성 알림만 반복
#        (10초 전 / 5초 카운트다운 없음. 순수 알림용)
#        상태판 버튼은 ▶️/⏸️ 와 👋 종료만 표시 (순서 조정 불필요)
#
#   조작(정지/시작/뒤로/앞으로)은 명령어 없이 전부 "상태판" 버튼으로:
#     ##연막 시작 시 상태판 메시지 하나가 뜨고, 모든 조작은 이 메시지가
#     즉시 수정되며 반영됨 (⏪ 뒤로 · ▶️ 시작 · ⏸️ 정지 · ⏩ 앞으로)
#     - 정지: 순서/다음 차례 기억, 봇은 채널에 남음
#     - 시작: 정지 지점의 다음 담당자가 즉시 사용하며 재개
#     - 뒤로/앞으로: 정지 상태에서 차례를 한 명씩 조정 (늦게 쓴 사람 보정)
#     - 상태판에는 진행상태/방향 반영된 순서/지금·다음 차례(리프)가 항상 표시
#   DM 컨트롤: 봇 DM으로 1(정지) / 2(시작) — 서버 상태판도 자동 갱신
#
# ■ 권한
#   연막 계열 명령어는 OWNER_USERNAMES(주인)만 사용 가능.
#   다른 사람이 치면 채팅+음성으로 "주니대장님만 사용가능합니다" 안내.
#   ##입장/버튼/음악 명령어(music_module)는 제한 없음.
#
# ■ 기타
#   - 알림 음성: edge-tts(여성 ko-KR-SunHiNeural)로 생성, ffmpeg로 재생 (인터넷 필요)
#   - 생성된 음성은 임시폴더(rosebot_tts)에 캐싱되어 재사용
#   - 시간/문구/목소리/볼륨은 아래 상수(SLOT_SECONDS, TTS_VOICE 등)에서 조절

SLOT_SECONDS = 60          # 연막 1개 유지 시간(초)
WARN2_BEFORE = 10          # 안내 시점(교대 N초 전)
COUNTDOWN_FROM = 5         # 카운트다운 시작(교대 N초 전부터 1초 단위)

# 카운트다운 숫자를 한글로 읽어 발음을 또렷하게 (숫자 "5"는 gTTS에서 "오"가 뭉개짐)
# 발음이 계속 이상하면 값만 바꾸면 됨 (예: 5 -> "다섯")
COUNTDOWN_WORDS = {5: "오", 4: "사", 3: "삼", 2: "이", 1: "일"}


def _count_word(c: int) -> str:
    return COUNTDOWN_WORDS.get(c, str(c))


def _common_phrases():
    """이름과 무관해서 항상 쓰이는 문구들 (##입장 때 미리 캐싱)."""
    ps = [
        GREET_PHRASE,
        SMOKE_MODE_PHRASE,
        REEF_ON_PHRASE,
        REEF_OFF_PHRASE,
        MUSIC_MODE_PHRASE,
        THREAT_ASK_PHRASE,
        THREAT_START_PHRASE,
        "연막 시작",
        "리프 돌려주세요",
        DENY_PHRASE,
        f"연막 {WARN2_BEFORE}초 전",
    ]
    ps += [_count_word(c) for c in range(1, COUNTDOWN_FROM + 1)]
    return ps

# 전역 상태 (guild_id 단위)
_smoke_tasks = {}          # guild_id -> asyncio.Task (실행 중일 때만)
_smoke_stop = {}           # guild_id -> asyncio.Event
_smoke_state = {}          # guild_id -> {"names","no_reef","say_start","simple","next_turn"}
                           # 정지/재개를 위한 진행 위치 저장. 종료 때만 삭제됨.
                           # 이 상태가 존재하는 동안(정지 중 포함)은 음악 명령 차단.
_smoke_ctrl_msg = {}       # guild_id -> 상태판 메시지 (버튼이 붙는 단 하나의 메시지)
_view_factory = None       # setup_smoke에서 주입되는 버튼 뷰 생성자 (guild_id를 받음)
_confirm_leave_factory = None  # 종료 확인 뷰 생성자 (music_module에서도 사용)

# TTS 목소리 (Microsoft Edge 신경망 TTS)
# 여성: ko-KR-SunHiNeural(기본) / ko-KR-JiMinNeural / ko-KR-SeoHyeonNeural
#       ko-KR-YuJinNeural / ko-KR-SoonBokNeural
# 남성: ko-KR-InJoonNeural / ko-KR-HyunsuNeural
# 마음에 드는 목소리로 값만 바꾸면 됨.
TTS_VOICE = "ko-KR-SunHiNeural"

# 재생 볼륨 배수 (1.0=원음, 2.0=2배). 너무 키우면 찢어지니 2.0 권장, 더 크게=값 올리기
TTS_VOLUME = 2.0

# TTS 캐시 폴더
_TTS_DIR = os.path.join(tempfile.gettempdir(), "rosebot_tts")
os.makedirs(_TTS_DIR, exist_ok=True)


# =========================
# 사용 권한 (연막 명령어는 주인만 허용)
# =========================
# 이 유저네임(핸들)을 가진 사람만 연막 명령어 사용 가능. 대소문자는 무시.
OWNER_USERNAMES = {"djlee1995"}
# 거부 시 음성 안내 문구
DENY_PHRASE = "주니대장님만 사용가능합니다"
# 모드 선택 흐름 음성 안내 문구
GREET_PHRASE = "안녕하세요. 연막모드, 음악모드 중에 골라주세요"
SMOKE_MODE_PHRASE = "연막모드를 설정했습니다. 리프 알림 여부를 체크해주세요"
REEF_ON_PHRASE = "리프 알림을 켰습니다. 담당자 순서를 입력해주세요"
REEF_OFF_PHRASE = "리프 알림을 껐습니다. 담당자 순서를 입력해주세요"
MUSIC_MODE_PHRASE = "음악모드를 설정했습니다. 노래 제목이나 링크를 입력해주세요"
# 위협모드 (팔라딘 1명, 1분마다 호출 알림만)
THREAT_ASK_PHRASE = "팔라딘 입력해주세요"
THREAT_START_PHRASE = "위협 시작"
THREAT_SUFFIX = "님 위협써야해요"

# 특정 이름 전용 놀리기 버전 (첫 호출은 정상, 2회차부터 아래 문구를 순서대로 순환)
# 다른 사람도 추가하려면 "이름": [문구, ...] 형태로 넣으면 됨
THREAT_TEASES = {
    "작슨": [
        "작슨아 위협써라",
        "작슨아 위협 좀 쓰라고 병슨아",
        "작슨아 위협 안 쓰고 뭐해?",
        "작슨아 위협 빨리 돌려라",
        "답답하네 작슨아 아직도 안 했어?",
        "작슨아 자니? 위협 쓸 시간이야",
        "작슨아 위협 쓰라고 몇 번을 말해",
        "또 까먹었지 작슨아? 위협 써",
        "작슨아 손가락 어디 갔어? 위협 눌러",
        "작슨아 위협 안 쓰면 우리 다 죽는다",
    ],
}


def _threat_phrase(guild_id: int, name: str, call_no: int) -> str:
    """위협 호출 문구. call_no는 1부터.
    1회차는 기본 안내, 2회차부터 놀리기 버전.
    순서는 매 사이클마다 새로 섞되, 한 사이클 안에서 10개가 한 번씩 모두 나옴."""
    teases = THREAT_TEASES.get(name.strip())
    if not teases or call_no < 2:
        return f"{name}{THREAT_SUFFIX}"

    st = _smoke_state.get(guild_id)
    bag = (st or {}).get("tease_bag") or []
    if not bag:
        bag = random.sample(teases, len(teases))     # 이번 사이클 순서 셔플
        # 사이클이 넘어갈 때 같은 문구가 연속으로 나오지 않게
        if st and st.get("tease_last") == bag[0] and len(bag) > 1:
            bag[0], bag[-1] = bag[-1], bag[0]

    phrase = bag.pop(0)
    if st is not None:
        st["tease_bag"] = bag
        st["tease_last"] = phrase
    return phrase


def _is_owner_user_obj(user) -> bool:
    """유저 객체 기반 주인 확인 (DM 컨트롤에서 사용)."""
    uname = (getattr(user, "name", None) or "").lower()
    gname = (getattr(user, "global_name", None) or "").lower()
    allowed = {n.lower() for n in OWNER_USERNAMES}
    return uname in allowed or gname in allowed


def _is_owner(ctx) -> bool:
    return _is_owner_user_obj(ctx.author)


# =========================
# 로테이션 순서 계산 (정방향 <-> 역순 핑퐁)
# =========================
def rotation_person(k: int, names):
    """
    전역 턴 인덱스 k에 대한 담당자.
    round(=k//N)가 짝수면 정방향, 홀수면 역순.
    예) names=[A,B,C]
        k=0 A, 1 B, 2 C | 3 C, 4 B, 5 A | 6 A ...
    """
    n = len(names)
    rnd, pos = divmod(k, n)
    order = names if rnd % 2 == 0 else names[::-1]
    return order[pos]


def is_round_end(k: int, n: int) -> bool:
    """턴 k의 담당자가 그 라운드의 마지막 담당자인가(= '리프 돌려주세요' 시점)."""
    return (k % n) == (n - 1)


# =========================
# 상태판 (버튼이 붙는 단 하나의 메시지, 내용을 계속 수정)
# =========================
# 상태판 색상 (임베드 왼쪽 줄)
_COLOR_RUNNING = 0x23A55A   # 초록: 진행 중
_COLOR_PAUSED = 0xF0B232    # 노랑: 정지됨
_COLOR_ENDED = 0x4E5058     # 회색: 종료


def _panel_embed(guild_id: int) -> "discord.Embed":
    """현재 연막 상태를 요약한 상태판 임베드."""
    st = _smoke_state.get(guild_id)
    if st is None:
        return discord.Embed(title="🚬 연막 세션이 종료되었습니다.", color=_COLOR_ENDED)

    running = guild_id in _smoke_tasks
    status = "▶️ 진행 중" if running else "⏸️ 정지됨"
    names = st["names"]
    nt = st["next_turn"]
    no_reef = st["no_reef"]
    count_n = st.get("count_n", 0)

    # 위협모드: 팔라딘 1명, 1분마다 호출 알림만
    threat = st.get("threat")
    if threat:
        lines = [f"팔라딘: **{threat}**"]
        if running and st.get("next_at"):
            # 디스코드가 클라이언트에서 실시간으로 카운트다운해 줌
            lines.append(f"다음 알림 <t:{int(st['next_at'])}:R>")
        elif not running:
            lines.append("▶️ 시작하면 이어서 알립니다")
        return discord.Embed(
            title=f"🛡️ 위협 — {status}",
            description="\n".join(lines),
            color=_COLOR_RUNNING if running else _COLOR_PAUSED,
        )

    title = f"🚬 연막 — {status}" + ("  [노리프]" if no_reef else "")
    lines = []

    if names:
        n = len(names)
        rnd = (nt // n) % 2
        order = names if rnd == 0 else list(reversed(names))
        lines.append("순서: " + " → ".join(order) + ("  (역순)" if rnd else ""))

        upcoming = rotation_person(nt, names)
        up_reef = " (리프)" if is_round_end(nt, n) and not no_reef else ""
        if running:
            active = rotation_person(nt - 1, names) if nt >= 1 else upcoming
            lines.append(f"지금 연막: **{active}** · 다음: {upcoming}{up_reef}")
        else:
            lines.append(f"▶️ 시작하면 **{upcoming}**{up_reef}부터 이어갑니다")
    elif count_n:
        pos = (nt % count_n) + 1
        reef_mark = " (리프 차례)" if is_round_end(nt, count_n) and not no_reef else ""
        lines.append(f"{count_n}명 기준 1분 카운트 · 다음은 {pos}번째{reef_mark}")
        if not running:
            lines.append("▶️ 시작하면 이어서 카운트합니다")
    else:
        lines.append("1분 카운트 반복 (10초 전 · 5초 카운트)")
        if not running:
            lines.append("▶️ 시작하면 이어서 카운트합니다")

    return discord.Embed(
        title=title,
        description="\n".join(lines),
        color=_COLOR_RUNNING if running else _COLOR_PAUSED,
    )


async def _refresh_panel(guild_id: int):
    """상태판 메시지 갱신 (새 메시지 없음). 토글 버튼 라벨도 상태에 맞게 갱신."""
    msg = _smoke_ctrl_msg.get(guild_id)
    if msg is None:
        return
    try:
        if _view_factory is not None:
            await msg.edit(embed=_panel_embed(guild_id), view=_view_factory(guild_id))
        else:
            await msg.edit(embed=_panel_embed(guild_id))
    except Exception:
        pass


async def _finalize_panel(guild_id: int, text: str = None):
    """세션 종료: 상태판 버튼 제거 + 종료 문구로 교체."""
    msg = _smoke_ctrl_msg.pop(guild_id, None)
    if msg is None:
        return
    try:
        embed = discord.Embed(
            title=text or "🚬 연막 세션이 종료되었습니다.",
            color=_COLOR_ENDED,
        )
        await msg.edit(embed=embed, view=None)
    except Exception:
        pass


# =========================
# TTS 생성/재생
# =========================
def _tts_path(text: str) -> str:
    # 목소리를 바꾸면 캐시도 새로 생성되도록 voice를 키에 포함
    key = hashlib.md5(f"{TTS_VOICE}|{text}".encode("utf-8")).hexdigest()
    return os.path.join(_TTS_DIR, f"{key}.mp3")


async def _generate_tts(text: str) -> str:
    """edge-tts로 mp3 생성(캐시). 실패 시 예외.
    임시파일에 쓴 뒤 교체(atomic)해서 동시 생성돼도 파일이 깨지지 않음."""
    path = _tts_path(text)
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    import edge_tts  # 지연 임포트
    communicate = edge_tts.Communicate(text, TTS_VOICE)
    tmp = f"{path}.{os.getpid()}.{id(communicate)}.tmp"
    try:
        await communicate.save(tmp)
        os.replace(tmp, path)   # 원자적 교체
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    return path


async def _pregenerate(phrases):
    """필요한 문구들을 병렬로 미리 생성해 카운트다운 지연을 방지."""
    async def _one(p):
        try:
            await _generate_tts(p)
        except Exception as e:
            print(f"[TTS] 사전 생성 실패({p!r}): {e}")

    # 중복 제거 후 동시 생성 (순차 대비 수 배 빠름)
    await asyncio.gather(*(_one(p) for p in dict.fromkeys(phrases)))


async def _speak(voice_client, text: str, ffmpeg_bin: str, wait: bool = True):
    """
    TTS 문구를 음성 채널에서 재생.
    wait=True  : 재생이 끝날 때까지 대기 (일반 안내용)
    wait=False : 재생 시작만 하고 바로 반환 (카운트다운처럼 타이밍이 중요할 때)
    """
    if not voice_client or not voice_client.is_connected():
        return
    try:
        path = await _generate_tts(text)
    except Exception as e:
        print(f"[TTS] 생성 실패({text!r}): {e}")
        return

    # 이전 재생이 있으면 중단(안내가 우선)
    if voice_client.is_playing():
        voice_client.stop()

    done = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _after(err):
        if err:
            print(f"[TTS] 재생 오류: {err}")
        loop.call_soon_threadsafe(done.set)

    try:
        source = discord.FFmpegPCMAudio(
            path,
            executable=ffmpeg_bin,
            options="-vn",
        )
        source = discord.PCMVolumeTransformer(source, volume=TTS_VOLUME)
        voice_client.play(source, after=_after)
    except Exception as e:
        print(f"[TTS] play 실패: {e}")
        return

    if not wait:
        return  # 재생 시작만 하고 반환 (타이밍은 호출부의 sleep_until이 제어)

    try:
        await asyncio.wait_for(done.wait(), timeout=10)
    except asyncio.TimeoutError:
        if voice_client.is_playing():
            voice_client.stop()


# =========================
# 타이머 취소
# =========================
async def _cancel_timer(guild_id: int):
    """해당 서버에서 진행 중인 연막 타이머를 취소(중복/초기화 방지).
    취소 완료를 기다리지 않아 버튼 응답이 즉각적임 (뒷정리는 태스크의 finally가 안전하게 처리)."""
    stop = _smoke_stop.pop(guild_id, None)
    task = _smoke_tasks.pop(guild_id, None)
    if stop:
        stop.set()
    if task:
        task.cancel()


# =========================
# 음성 연결
# =========================
async def _connect_voice(bot, ctx):
    if not ctx.author.voice:
        await ctx.send("먼저 음성 채널에 들어가 주세요!")
        return None
    channel = ctx.author.voice.channel
    voice_client = get(bot.voice_clients, guild=ctx.guild)
    if voice_client is None:
        return await channel.connect(timeout=60, reconnect=False, self_deaf=False)
    if voice_client.channel != channel:
        await voice_client.move_to(channel)
    return voice_client


# =========================
# 메인 로테이션 루프
# =========================
async def _smoke_loop(bot, ctx, names, ffmpeg_bin: str, stop: asyncio.Event,
                      no_reef: bool = False, say_start: bool = True,
                      start_turn: int = 0, resume: bool = False,
                      count_n: int = 0, threat_name: str = ""):
    guild_id = ctx.guild.id
    simple = not names             # 이름 없음 -> 심플/숫자 모드
    # n: 리프 주기 계산용 인원수 (이름 모드=이름 수, 숫자 모드=count_n, 심플=0)
    n = len(names) if names else count_n
    loop = asyncio.get_running_loop()

    voice_client = get(bot.voice_clients, guild=ctx.guild)
    if not voice_client or not voice_client.is_connected():
        return

    # 기준 시각. 재개(start_turn>0) 시에는 이미 지난 턴만큼 과거로 당겨서
    # "다음 교대까지 60초" 간격이 유지되도록 보정
    t0 = loop.time() - start_turn * SLOT_SECONDS

    async def sleep_until(offset: float) -> bool:
        """t0+offset 까지 대기. 정지되면 False 반환."""
        while True:
            if stop.is_set():
                return False
            now = loop.time() - t0
            if now >= offset:
                return True
            await asyncio.sleep(min(0.2, offset - now))

    try:
        # 시작/재개 처리
        if threat_name:
            # 위협모드: 시작/재개 모두 "위협 시작"만 안내 (호출은 1분 뒤부터)
            await _speak(voice_client, THREAT_START_PHRASE, ffmpeg_bin)
        elif resume:
            if not simple:
                # 재개: 정지했던 지점의 다음 담당자가 즉시 사용 ("{이름} 연막 시작")
                person = rotation_person(start_turn, names)
                await _speak(voice_client, f"{person} 연막 시작", ffmpeg_bin)
            else:
                await _speak(voice_client, "연막 시작", ffmpeg_bin)
            # 그 차례가 라운드 마지막이면 리프도 (노리프/심플은 생략)
            if n and is_round_end(start_turn, n) and not no_reef:
                await _speak(voice_client, "리프 돌려주세요", ffmpeg_bin)
        elif say_start:
            # 신규 시작: 이름 무관 "연막 시작" (##입장 때 미리 캐싱됨)
            await _speak(voice_client, "연막 시작", ffmpeg_bin)

        k = start_turn
        while not stop.is_set():
            # 강제 퇴장 등으로 음성 연결이 끊겼으면 완전 초기화 (이벤트 감지 못한 경우 대비)
            if not voice_client.is_connected():
                _smoke_state.pop(guild_id, None)
                await _finalize_panel(guild_id, "⚠️ 음성 연결이 끊겨 연막 카운트를 초기화했습니다. `##입장` 후 다시 시작하세요.")
                break

            m = k + 1                       # 다음 턴
            base = m * SLOT_SECONDS         # 다음 교대 시각(초)

            # 정지/재개용 진행 위치 저장 (지금 카운트 중인 대상 = 다음 사용자)
            st = _smoke_state.get(guild_id)
            if st is not None:
                st["next_turn"] = m
                # 다음 알림 시각(유닉스) 저장 -> 상태판에서 실시간 카운트다운 표시
                st["next_at"] = time.time() + max(0.0, base - (loop.time() - t0))
                # 상태판 갱신 (지금 연막/다음 차례 표시)
                asyncio.create_task(_refresh_panel(guild_id))

            # 위협모드: 10초 전/카운트다운 없이 1분마다 호출 알림만
            if threat_name:
                if not await sleep_until(base):
                    break
                await _speak(voice_client, _threat_phrase(guild_id, threat_name, m), ffmpeg_bin)
                k = m
                continue

            # 안내 문구: 이름 있으면 "{이름} 연막", 없으면 "연막"
            if simple:
                label = "연막"
            else:
                next_person = rotation_person(m, names)
                label = f"{next_person} 연막"

            # 10초 전
            if not await sleep_until(base - WARN2_BEFORE):
                break
            await _speak(voice_client, f"{label} {WARN2_BEFORE}초 전", ffmpeg_bin)

            # 5초 카운트다운
            broke = False
            for c in range(COUNTDOWN_FROM, 0, -1):
                if not await sleep_until(base - c):
                    broke = True
                    break
                await _speak(voice_client, _count_word(c), ffmpeg_bin, wait=False)
            if broke or stop.is_set():
                break

            # 교대 시점
            if not await sleep_until(base):
                break

            # 카운트다운 끝나는 순간 "연막 시작" 안내 (모든 모드 공통)
            if simple:
                await _speak(voice_client, "연막 시작", ffmpeg_bin)
            else:
                await _speak(voice_client, f"{next_person} 연막 시작", ffmpeg_bin)
            # 한 바퀴(라운드) 다 썼으면 리프 안내 (숫자/이름 모드, 노리프면 생략)
            if n and is_round_end(m, n) and not no_reef:
                await _speak(voice_client, "리프 돌려주세요", ffmpeg_bin)

            k = m
    except asyncio.CancelledError:
        pass
    except Exception as e:
        print(f"[연막] 루프 오류: {e}")
        try:
            await ctx.send(f"⚠️ 연막 타이머 오류: {e}")
        except Exception:
            pass
    finally:
        # 내 항목일 때만 정리 (취소 직후 새 타이머가 시작된 경우 새 항목을 지우면 안 됨)
        if _smoke_tasks.get(guild_id) is asyncio.current_task():
            _smoke_tasks.pop(guild_id, None)
        if _smoke_stop.get(guild_id) is stop:
            _smoke_stop.pop(guild_id, None)
        # 음성 채널 퇴장은 종료 버튼에서 처리 (여기서는 유지)


# =========================
# 커맨드 등록
# =========================
# 연막 진행 중 차단할 음악 명령어 (재생에 영향 주는 것들)
MUSIC_CMDS = {"재생", "링크", "스킵", "일시정지", "재개", "정지"}


def setup_smoke(bot, ffmpeg_bin: str):

    @bot.listen("on_voice_state_update")
    async def _smoke_on_kick(member, before, after):
        """봇이 음성 채널에서 (강제)퇴장되면 연막 상태 완전 초기화."""
        if member.id != bot.user.id:
            return
        if before.channel is None or after.channel is not None:
            return  # 입장/이동은 무시, 퇴장만 처리
        guild_id = before.channel.guild.id
        # 종료 버튼으로 정상 퇴장한 경우엔 이미 정리돼 있어 아무것도 안 함
        if guild_id not in _smoke_state and guild_id not in _smoke_tasks:
            return
        _smoke_state.pop(guild_id, None)
        await _cancel_timer(guild_id)
        await _finalize_panel(guild_id, "⚠️ 봇이 음성 채널에서 퇴장되어 연막 카운트를 초기화했습니다.")

    @bot.check
    async def _block_music_during_smoke(ctx):
        """연막 카운트 진행 중에는 음악 명령 차단 (안내 음성이 끊기는 것 방지)."""
        if (
            ctx.command is not None
            and ctx.command.name in MUSIC_CMDS
            and ctx.guild is not None
            and ctx.guild.id in _smoke_state
        ):
            await ctx.send("🚫 연막 사용 중에는 음악 명령을 사용할 수 없습니다. (👋 종료 후 이용)")
            return False
        return True

    async def _owner_or_deny(ctx) -> bool:
        """허용된 사용자면 True. 아니면 음성+채팅으로 거부 안내 후 False."""
        if _is_owner(ctx):
            return True
        await ctx.send(f"🚫 {DENY_PHRASE}")
        # 연막 카운트 실행 중엔 거부 음성이 카운트 안내를 끊으므로 채팅으로만
        if ctx.guild.id not in _smoke_tasks:
            vc = get(bot.voice_clients, guild=ctx.guild)
            if vc and vc.is_connected():
                await _speak(vc, DENY_PHRASE, ffmpeg_bin)
        return False

    # =========================
    # 모드 선택 UI: ##입장 -> [🚬 연막모드] [🎵 음악모드] [👋 종료]
    # 연막모드 -> 리프 알림 여부(O/X) -> 담당자 입력 팝업 -> 즉시 시작
    # 음악모드 -> 음악 입력 팝업 / 종료 -> 확인 팝업 후 퇴장
    # =========================
    class _CtxShim:
        """interaction을 ctx처럼 쓰기 위한 어댑터."""
        def __init__(self, interaction):
            self.guild = interaction.guild
            self.author = interaction.user
            self.channel = interaction.channel

        async def send(self, *args, **kwargs):
            return await self.channel.send(*args, **kwargs)

    class SmokeNameModal(discord.ui.Modal):
        def __init__(self, no_reef: bool):
            super().__init__(title="연막 카운트 시작" + (" (노리프)" if no_reef else ""))
            self.no_reef = no_reef
            self.names_input = discord.ui.TextInput(
                label="담당자 순서 (비우면 심플모드)",
                placeholder="예: 붕붕,리드,주니  ·  숫자만: 3",
                required=False,
                max_length=200,
            )
            self.add_item(self.names_input)

        async def on_submit(self, interaction):
            # 조용히 응답 처리 후 즉시 시작 (음성은 ##입장 때 캐싱돼 바로 나감)
            await interaction.response.defer()
            # 새 메시지를 만들지 않고, 리프 선택 메시지가 그대로 연막 상태판으로 변신
            await _run_smoke(
                _CtxShim(interaction),
                str(self.names_input.value or ""),
                no_reef=self.no_reef,
                always_start=True,
                panel_msg=interaction.message,
            )

    class ThreatModal(discord.ui.Modal):
        """위협모드: 팔라딘 이름 입력 -> 1분마다 호출 알림."""
        def __init__(self):
            super().__init__(title="위협 알림 시작")
            self.name_input = discord.ui.TextInput(
                label="팔라딘 이름",
                placeholder="예: 붕붕",
                required=True,
                max_length=50,
            )
            self.add_item(self.name_input)

        async def on_submit(self, interaction):
            await interaction.response.defer()
            await _run_threat(
                _CtxShim(interaction),
                str(self.name_input.value).strip(),
                panel_msg=interaction.message,
            )

    def _speak_bg(guild, phrase: str, skip_if_music: bool = False):
        """음성 안내를 백그라운드로 재생 (버튼 응답을 막지 않음)."""
        vc = get(bot.voice_clients, guild=guild)
        if not vc or not vc.is_connected():
            return
        if skip_if_music and (vc.is_playing() or vc.is_paused()):
            return   # 재생 중인 음악을 끊지 않음
        asyncio.create_task(_speak(vc, phrase, ffmpeg_bin))

    class ReefChoiceView(discord.ui.View):
        """연막모드 2단계: 리프 알림 여부 (O/X)."""
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="O", emoji="⭕", style=discord.ButtonStyle.success)
        async def btn_reef(self, interaction, button):
            await interaction.response.send_modal(SmokeNameModal(no_reef=False))
            _speak_bg(interaction.guild, REEF_ON_PHRASE)

        @discord.ui.button(label="X", emoji="❌", style=discord.ButtonStyle.secondary)
        async def btn_noreef(self, interaction, button):
            await interaction.response.send_modal(SmokeNameModal(no_reef=True))
            _speak_bg(interaction.guild, REEF_OFF_PHRASE)

    class ModeSelectView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="연막모드", emoji="🚬", style=discord.ButtonStyle.secondary)
        async def btn_smoke_mode(self, interaction, button):
            embed = discord.Embed(
                title="🚬 연막모드 — 리프 알림 여부",
                description="한 바퀴 돌 때마다 **리프 돌려주세요** 알림을 넣을까요?",
                color=0x5865F2,
            )
            await interaction.response.edit_message(embed=embed, view=ReefChoiceView())
            _speak_bg(interaction.guild, SMOKE_MODE_PHRASE)

        @discord.ui.button(label="위협모드", emoji="🛡️", style=discord.ButtonStyle.secondary)
        async def btn_threat_mode(self, interaction, button):
            await interaction.response.send_modal(ThreatModal())
            _speak_bg(interaction.guild, THREAT_ASK_PHRASE)

        @discord.ui.button(label="음악모드", emoji="🎵", style=discord.ButtonStyle.primary)
        async def btn_music_mode(self, interaction, button):
            if interaction.guild_id in _smoke_state:
                await interaction.response.send_message(
                    "🚫 연막 사용 중에는 음악을 사용할 수 없습니다.", ephemeral=True
                )
                return
            try:
                from music_module import _song_modal_factory
                if _song_modal_factory is None:
                    raise RuntimeError
                await interaction.response.send_modal(_song_modal_factory())
                # 음악 재생 중엔 안내 음성 생략 (음악을 끊지 않기 위해)
                _speak_bg(interaction.guild, MUSIC_MODE_PHRASE, skip_if_music=True)
            except Exception:
                await interaction.response.send_message(
                    "⚠️ 음악 모듈이 준비되지 않았습니다.", ephemeral=True
                )

        @discord.ui.button(label="종료", emoji="👋", style=discord.ButtonStyle.danger)
        async def btn_end(self, interaction, button):
            # 취소하면 모드 선택 화면으로 복귀
            await _ask_leave(
                interaction,
                lambda i: (
                    discord.Embed(
                        title="🎛️ 모드 선택",
                        description="아래에서 모드를 선택하세요.",
                        color=0x5865F2,
                    ),
                    ModeSelectView(),
                ),
            )

    @bot.command(name="입장")
    async def join(ctx):
        # 연막 사용 중엔 봇을 다른 채널로 끌고 가거나 인사말로 카운트를 끊지 않도록 차단
        if ctx.guild.id in _smoke_state:
            vc = get(bot.voice_clients, guild=ctx.guild)
            if vc and vc.is_connected():
                await ctx.send("🚫 연막 사용 중이라 이동할 수 없습니다. (👋 종료 후 이용)")
                return

        voice_client = await _connect_voice(bot, ctx)
        if voice_client is None:
            return
        # 입장 안내 + 모드 선택 (메시지 하나로)
        embed = discord.Embed(
            title=f"✅ '{voice_client.channel.name}' 채널에 입장했습니다",
            description="아래에서 모드를 선택하세요.",
            color=0x5865F2,
        )
        await ctx.send(embed=embed, view=ModeSelectView())
        # 인사말 음성
        await _speak(voice_client, GREET_PHRASE, ffmpeg_bin)
        # 이름과 무관한 공통 문구(연막 시작·리프·카운트다운)를 미리 받아둬 시작 지연 제거
        asyncio.create_task(_pregenerate(_common_phrases()))

    async def _leave_guild(guild, channel=None):
        """봇 퇴장 + 연막/음악 상태 전부 초기화 (명령어/종료 버튼 공용)."""
        guild_id = guild.id
        # 연막 정리
        await _cancel_timer(guild_id)
        _smoke_state.pop(guild_id, None)
        await _finalize_panel(guild_id)
        # 음악 정리
        try:
            import music_module
            music_module.queues.pop(guild_id, None)
            music_module.current_song.pop(guild_id, None)
            await music_module._finalize_player(guild_id, "👋 종료했습니다.")
        except Exception:
            pass

        voice_client = get(bot.voice_clients, guild=guild)
        if voice_client and voice_client.is_connected():
            try:
                await voice_client.disconnect()
            except Exception:
                pass
            if channel:
                try:
                    await channel.send("👋 음성 채널에서 나갔습니다.")
                except Exception:
                    pass
        elif channel:
            try:
                await channel.send("봇이 음성 채널에 연결되어 있지 않습니다!")
            except Exception:
                pass

    class ConfirmLeaveView(discord.ui.View):
        """종료 확인: 패널 메시지가 그 자리에서 확인 화면으로 바뀜 (O/X 방식).
        restore: 취소 시 원래 패널로 되돌리는 함수 interaction -> (embed, view)"""
        def __init__(self, restore):
            super().__init__(timeout=None)
            self.restore = restore

        @discord.ui.button(label="종료", emoji="👋", style=discord.ButtonStyle.danger)
        async def btn_yes(self, interaction, button):
            await interaction.response.edit_message(
                embed=discord.Embed(title="👋 종료했습니다.", color=_COLOR_ENDED),
                view=None,
            )
            # 확인 메시지가 곧 안내라 별도 채팅 메시지는 안 보냄 (channel=None)
            await _leave_guild(interaction.guild, channel=None)

        @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary)
        async def btn_no(self, interaction, button):
            embed, view = self.restore(interaction)
            await interaction.response.edit_message(embed=embed, view=view)

    _CONFIRM_EMBED = discord.Embed(
        title="👋 정말 종료할까요?",
        description="봇이 음성 채널에서 나갑니다.",
        color=0xDA373C,
    )

    async def _ask_leave(interaction, restore):
        """어느 패널에서든 종료 버튼 -> 그 메시지가 확인 화면으로 바뀜."""
        await interaction.response.edit_message(
            embed=_CONFIRM_EMBED, view=ConfirmLeaveView(restore)
        )

    # music_module의 종료 버튼에서도 사용할 수 있게 주입 (확인 임베드, 확인 뷰)
    global _confirm_leave_factory
    _confirm_leave_factory = (_CONFIRM_EMBED, ConfirmLeaveView)

    async def _run_threat(ctx, name: str, panel_msg=None):
        """위협모드 시작: 팔라딘 1명, 1분마다 '{이름}님 위협써야해요' 알림."""
        guild_id = ctx.guild.id
        if not name:
            await ctx.send("⚠️ 팔라딘 이름을 입력해주세요.")
            return

        # 실수 방지: ##입장 먼저 (자동 입장 없음)
        voice_client = get(bot.voice_clients, guild=ctx.guild)
        if voice_client is None or not voice_client.is_connected():
            await ctx.send("⚠️ 먼저 `##입장`으로 봇을 음성 채널에 입장시켜 주세요.")
            return

        await _cancel_timer(guild_id)

        _smoke_state[guild_id] = {
            "names": [],
            "no_reef": True,
            "say_start": True,
            "simple": True,
            "count_n": 0,
            "threat": name,     # 위협모드 표시 (팔라딘 이름)
            "next_turn": 1,
            "ctx": ctx,
        }

        # 음악이 재생 중이면 정지 + 대기열 비우기 + 재생판 종료
        try:
            import music_module
            if music_module.queues.get(guild_id):
                music_module.queues[guild_id].clear()
            music_module.current_song.pop(guild_id, None)
            await music_module._finalize_player(guild_id, "🛡️ 위협 시작으로 음악을 정지했습니다.")
        except Exception:
            pass
        if voice_client.is_playing() or voice_client.is_paused():
            voice_client.stop()

        await _finalize_panel(guild_id)

        stop = asyncio.Event()
        _smoke_stop[guild_id] = stop
        task = asyncio.create_task(
            _smoke_loop(bot, ctx, [], ffmpeg_bin, stop, threat_name=name)
        )
        _smoke_tasks[guild_id] = task

        # 상태판: 모드 선택 메시지를 그 자리에서 변신
        ctrl = None
        if panel_msg is not None:
            try:
                await panel_msg.edit(
                    embed=_panel_embed(guild_id), view=SmokeControlView(guild_id)
                )
                ctrl = panel_msg
            except Exception:
                ctrl = None
        if ctrl is None:
            ctrl = await ctx.send(embed=_panel_embed(guild_id), view=SmokeControlView(guild_id))
        _smoke_ctrl_msg[guild_id] = ctrl

        # 호출 문구는 1분 뒤에 필요 -> 백그라운드로 미리 생성 (놀리기 버전 포함)
        phrases = [f"{name}{THREAT_SUFFIX}"] + THREAT_TEASES.get(name.strip(), [])
        asyncio.create_task(_pregenerate(phrases))

    async def _run_smoke(ctx, members: str, no_reef: bool, always_start: bool, panel_msg=None):
        """연막 시작 공용 로직 (권한 확인은 명령어 쪽에서만 — 버튼/팝업은 누구나).
        panel_msg: 주어지면 새 메시지 대신 그 메시지를 상태판으로 변신시킴."""
        guild_id = ctx.guild.id

        # 담당자 파싱: 콤마/공백 혼용 허용
        names = [x.strip() for x in re.split(r"[,\s]+", members) if x.strip()]

        # 숫자 하나만 입력 -> 숫자 모드 (##연막 3 = 3명 기준, 3번마다 리프)
        count_n = 0
        if len(names) == 1 and names[0].isdigit():
            count_n = int(names[0])
            names = []
            if count_n < 2:
                await ctx.send("⚠️ 인원수는 2 이상으로 입력해주세요. 예) `##연막 3`")
                return

        simple = len(names) == 0    # 이름 없이 -> 심플/숫자 모드

        if not simple and len(names) < 2:
            await ctx.send("⚠️ 담당자를 2명 이상 입력하거나, 이름 없이 입력하세요.")
            return

        # 실수 방지: 연막은 ##입장을 먼저 해야만 시작 가능 (자동 입장 없음)
        voice_client = get(bot.voice_clients, guild=ctx.guild)
        if voice_client is None or not voice_client.is_connected():
            await ctx.send("⚠️ 먼저 `##입장`으로 봇을 음성 채널에 입장시켜 주세요.")
            return

        # 이미 진행 중인 타이머가 있으면 취소하고 새로 시작(중복 방지/초기화)
        await _cancel_timer(guild_id)

        # "연막 시작"을 말할지: 노리프 명령은 항상, 일반 명령은 로테이션일 때만
        say_start = always_start or (not simple)

        # 진행상태를 먼저 저장 → 이 순간부터 음악 명령/자동 다음곡 전부 차단됨
        # (종료 전까지 유지. 정지 중에도 음악 금지)
        _smoke_state[guild_id] = {
            "names": names,
            "no_reef": no_reef,
            "say_start": say_start,
            "simple": simple,
            "count_n": count_n,
            "next_turn": 1,
            "ctx": ctx,   # 강제 퇴장 안내 메시지용
        }

        # 음악이 재생 중이면 정지 + 대기열 비우기 + 재생판 종료 (연막 안내와 충돌 방지)
        try:
            import music_module
            if music_module.queues.get(guild_id):
                music_module.queues[guild_id].clear()
            music_module.current_song.pop(guild_id, None)
            await music_module._finalize_player(guild_id, "🚬 연막 시작으로 음악을 정지했습니다.")
        except Exception:
            pass
        if voice_client.is_playing() or voice_client.is_paused():
            voice_client.stop()

        # 이전 세션의 상태판이 남아있으면 종료 처리
        await _finalize_panel(guild_id)

        phrases = list(_common_phrases())
        for nm in names:
            phrases.append(f"{nm} 연막 {WARN2_BEFORE}초 전")
            phrases.append(f"{nm} 연막 시작")   # 교대/재개 시 사용

        stop = asyncio.Event()
        _smoke_stop[guild_id] = stop

        # 바로 시작. "연막 시작"은 ##입장 때 미리 캐싱됨(없으면 즉시 생성 ~0.5초)
        task = asyncio.create_task(
            _smoke_loop(bot, ctx, names, ffmpeg_bin, stop,
                        no_reef=no_reef, say_start=say_start, count_n=count_n)
        )
        _smoke_tasks[guild_id] = task

        # 상태판: panel_msg가 있으면 그 메시지를 변신시키고, 없으면 새로 띄움
        ctrl = None
        if panel_msg is not None:
            try:
                await panel_msg.edit(
                    embed=_panel_embed(guild_id), view=SmokeControlView(guild_id)
                )
                ctrl = panel_msg
            except Exception:
                ctrl = None
        if ctrl is None:
            ctrl = await ctx.send(embed=_panel_embed(guild_id), view=SmokeControlView(guild_id))
        _smoke_ctrl_msg[guild_id] = ctrl

        # 이름별 대사 등 나머지는 백그라운드로 미리 생성 (다음 안내는 최소 40초 뒤)
        asyncio.create_task(_pregenerate(phrases))

    @bot.command(name="연막")
    async def smoke(ctx, *, members: str = ""):
        if not await _owner_or_deny(ctx):
            return
        await _run_smoke(ctx, members, no_reef=False, always_start=True)

    @bot.command(name="연막노리프")
    async def smoke_noreef(ctx, *, members: str = ""):
        if not await _owner_or_deny(ctx):
            return
        # "리프 돌려주세요" 안내 없이, 시작 시 "연막 시작" 항상 안내
        await _run_smoke(ctx, members, no_reef=True, always_start=True)

    # =========================
    # 코어 동작 (버튼/DM 공용) — 성공 시 None, 실패 시 안내 문구 반환
    # =========================
    async def _pause_core(guild_id: int):
        if guild_id not in _smoke_state:
            return "진행 중인 연막이 없습니다."
        if guild_id not in _smoke_tasks:
            return "이미 정지돼 있습니다."
        await _cancel_timer(guild_id)
        return None

    async def _resume_core(guild_id: int):
        st = _smoke_state.get(guild_id)
        if st is None:
            return "정지된 연막이 없습니다. 서버에서 `##연막`으로 시작하세요."
        if guild_id in _smoke_tasks:
            return "이미 진행 중입니다."
        ctx = st["ctx"]
        voice_client = get(bot.voice_clients, guild=ctx.guild)
        if voice_client is None or not voice_client.is_connected():
            return "⚠️ 먼저 `##입장`으로 봇을 음성 채널에 입장시켜 주세요."
        if voice_client.is_playing() or voice_client.is_paused():
            voice_client.stop()

        stop = asyncio.Event()
        _smoke_stop[guild_id] = stop
        task = asyncio.create_task(
            _smoke_loop(
                bot, ctx, st["names"], ffmpeg_bin, stop,
                no_reef=st["no_reef"], say_start=st["say_start"],
                start_turn=st["next_turn"], resume=True,
                count_n=st.get("count_n", 0),
                threat_name=st.get("threat", ""),
            )
        )
        _smoke_tasks[guild_id] = task
        return None

    def _step_core(guild_id: int, delta: int):
        st = _smoke_state.get(guild_id)
        if st is None:
            return "진행 중인 연막이 없습니다."
        if guild_id in _smoke_tasks:
            return "⚠️ 먼저 ⏸️ 정지한 뒤에 순서를 조정할 수 있습니다."
        st["next_turn"] = max(0, st["next_turn"] + delta)
        return None

    # =========================
    # 컨트롤 버튼 — 상태판 메시지를 즉시 수정 (가장 빠른 응답 방식)
    # [⏪ 뒤로] [⏯️ 정지↔시작 토글] [⏩ 앞으로]
    # =========================
    class SmokeControlView(discord.ui.View):
        def __init__(self, guild_id: int):
            super().__init__(timeout=None)
            running = guild_id in _smoke_tasks
            # 위협모드는 팔라딘 1명이라 순서 조정(뒤로/앞으로)이 필요 없음
            is_threat = bool((_smoke_state.get(guild_id) or {}).get("threat"))

            if not is_threat:
                back = discord.ui.Button(label="뒤로", emoji="⏪", style=discord.ButtonStyle.secondary)
                back.callback = self._on_back
                self.add_item(back)

            # 상태에 따라 라벨/색이 바뀌는 토글 버튼
            if running:
                toggle = discord.ui.Button(label="정지", emoji="⏸️", style=discord.ButtonStyle.secondary)
            else:
                toggle = discord.ui.Button(label="시작", emoji="▶️", style=discord.ButtonStyle.success)
            toggle.callback = self._on_toggle
            self.add_item(toggle)

            if not is_threat:
                fwd = discord.ui.Button(label="앞으로", emoji="⏩", style=discord.ButtonStyle.secondary)
                fwd.callback = self._on_forward
                self.add_item(fwd)

            end = discord.ui.Button(label="종료", emoji="👋", style=discord.ButtonStyle.danger)
            end.callback = self._on_end
            self.add_item(end)

        @staticmethod
        async def _apply(interaction, err, t0=None, name=""):
            """실패면 본인에게만 안내, 성공이면 상태판(내용+토글 버튼)을 그 자리에서 수정."""
            t1 = time.perf_counter()
            if err:
                await interaction.response.send_message(err, ephemeral=True)
            else:
                gid = interaction.guild_id
                await interaction.response.edit_message(
                    embed=_panel_embed(gid), view=SmokeControlView(gid)
                )
            # 계측 로그: 처리(우리 코드) vs 응답전송(네트워크) vs WS핑(회선 상태)
            if t0 is not None:
                t2 = time.perf_counter()
                ping = bot.latency * 1000 if bot.latency == bot.latency else -1
                print(f"[버튼] {name}: 처리 {(t1-t0)*1000:.0f}ms + 응답전송 {(t2-t1)*1000:.0f}ms = 총 {(t2-t0)*1000:.0f}ms (WS핑 {ping:.0f}ms)")

        async def _on_toggle(self, interaction):
            t0 = time.perf_counter()
            gid = interaction.guild_id
            if gid in _smoke_tasks:
                err = await _pause_core(gid)
                name = "정지"
            else:
                err = await _resume_core(gid)
                name = "시작"
            await self._apply(interaction, err, t0, name)

        async def _on_back(self, interaction):
            t0 = time.perf_counter()
            await self._apply(interaction, _step_core(interaction.guild_id, -1), t0, "뒤로")

        async def _on_forward(self, interaction):
            t0 = time.perf_counter()
            await self._apply(interaction, _step_core(interaction.guild_id, 1), t0, "앞으로")

        async def _on_end(self, interaction):
            # 취소하면 연막 상태판으로 복귀
            await _ask_leave(
                interaction,
                lambda i: (_panel_embed(i.guild_id), SmokeControlView(i.guild_id)),
            )

    # 모듈 레벨 _refresh_panel에서 토글 라벨을 갱신할 수 있게 주입
    global _view_factory
    _view_factory = SmokeControlView

    @bot.listen("on_message")
    async def _smoke_dm_control(message):
        """주인 DM 간편 컨트롤: 1 = 정지, 2 = 시작 (서버 상태판도 자동 갱신)."""
        if message.guild is not None or message.author.bot:
            return
        if not _is_owner_user_obj(message.author):
            return
        content = message.content.strip()
        if content not in ("1", "2"):
            return

        targets = list(_smoke_state.keys())
        if not targets:
            await message.channel.send("진행 중인 연막이 없습니다. 서버에서 `##연막`으로 시작하세요.")
            return

        for gid in targets:
            if content == "1":
                err = await _pause_core(gid)
            else:
                err = await _resume_core(gid)
            await _refresh_panel(gid)
            if err:
                await message.channel.send(err)
            else:
                await message.channel.send("⏸️ 정지했습니다." if content == "1" else "▶️ 이어서 시작합니다.")
