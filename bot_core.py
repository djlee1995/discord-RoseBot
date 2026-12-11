"""
백발봇 공통 코어
=========================
연막모드 / 위협모드가 함께 쓰는 공통 기능만 모아둔 모듈.

  - TTS 생성/재생 (edge-tts로 mp3 생성 → ffmpeg로 음성채널 재생, 파일 캐싱)
  - 사용 권한 (연막/위협 명령어는 주인만, 버튼은 누구나)
  - 세션 상태 (한 서버에서 한 번에 한 모드만 동작)
  - 상태판 관리 (버튼이 붙는 단 하나의 메시지를 계속 수정)
  - 공통 턴 타이머 (N초 간격 반복 + 정지/재개, 각 모드가 턴 동작만 구현)

모드별 동작은 smoke_module / threat_module 이 register_mode() 로 등록한다.
"""

import os
import time
import hashlib
import tempfile
import asyncio

import discord
from discord.utils import get


# =========================
# 설정값
# =========================
SLOT_SECONDS = 60          # 기본 턴 간격(초)
WARN2_BEFORE = 10          # 교대 N초 전 안내
COUNTDOWN_FROM = 5         # 교대 N초 전부터 1초 단위 카운트다운

# 카운트다운 숫자를 한글로 읽어 발음을 또렷하게 (숫자 "5"는 "오"가 뭉개짐)
COUNTDOWN_WORDS = {5: "오", 4: "사", 3: "삼", 2: "이", 1: "일"}

# TTS 목소리 (Microsoft Edge 신경망 TTS)
# 여성: ko-KR-SunHiNeural(기본) / ko-KR-JiMinNeural / ko-KR-SeoHyeonNeural
#       ko-KR-YuJinNeural / ko-KR-SoonBokNeural
# 남성: ko-KR-InJoonNeural / ko-KR-HyunsuNeural
TTS_VOICE = "ko-KR-SunHiNeural"

# 재생 볼륨 배수 (1.0=원음, 2.0=2배). 너무 키우면 찢어짐
TTS_VOLUME = 2.0

# 이 유저네임(핸들)을 가진 사람만 명령어 사용 가능. 대소문자 무시.
OWNER_USERNAMES = {"djlee1995"}
DENY_PHRASE = "주니대장님만 사용가능합니다"

# TTS 캐시 폴더
_TTS_DIR = os.path.join(tempfile.gettempdir(), "rosebot_tts")
os.makedirs(_TTS_DIR, exist_ok=True)

# app.py에서 주입 (configure)
BOT = None
FFMPEG_BIN = "ffmpeg"


def configure(bot, ffmpeg_bin: str):
    """app.py에서 봇 인스턴스와 ffmpeg 경로를 한 번만 주입."""
    global BOT, FFMPEG_BIN
    BOT = bot
    FFMPEG_BIN = ffmpeg_bin


def count_word(c: int) -> str:
    return COUNTDOWN_WORDS.get(c, str(c))


# =========================
# 세션 상태 (guild_id 단위)
# =========================
tasks = {}      # guild_id -> asyncio.Task (실행 중일 때만 존재)
stops = {}      # guild_id -> asyncio.Event
sessions = {}   # guild_id -> 세션 정보 dict
                #   공통 키: mode("smoke"/"threat"), next_turn, next_at, ctx, slot
                #   나머지는 모드별로 자유롭게 사용
                #   종료(👋) 전까지 유지되며, 존재하는 동안 음악 기능이 잠김
ctrl_msg = {}   # guild_id -> 상태판 메시지 (버튼이 붙는 단 하나의 메시지)


def is_running(guild_id: int) -> bool:
    return guild_id in tasks


def session(guild_id: int):
    return sessions.get(guild_id)


# =========================
# 모드 등록 (연막/위협이 자기 동작을 코어에 알려줌)
# =========================
MODES = {}   # name -> {"embed": fn(gid)->Embed, "view": fn(gid)->View, "start": async fn(gid, resume)}


def register_mode(name: str, embed, view, start):
    """모드별 상태판/버튼/타이머 시작 방법을 등록."""
    MODES[name] = {"embed": embed, "view": view, "start": start}


def _mode_spec(guild_id: int):
    st = sessions.get(guild_id)
    if not st:
        return None
    return MODES.get(st.get("mode"))


# 사전 캐싱할 음성 문구 제공자 (각 모듈이 등록)
_phrase_providers = []


def register_phrases(fn):
    """##입장 때 미리 만들어둘 문구 목록을 반환하는 함수를 등록."""
    _phrase_providers.append(fn)


def common_phrases():
    """등록된 모든 모듈의 사전 캐싱 문구를 모아서 반환."""
    ps = [DENY_PHRASE]
    for fn in _phrase_providers:
        try:
            ps += list(fn())
        except Exception:
            pass
    return ps


# =========================
# 사용 권한
# =========================
def is_owner_user(user) -> bool:
    """유저 객체 기반 주인 확인 (DM 컨트롤 등에서 사용)."""
    uname = (getattr(user, "name", None) or "").lower()
    gname = (getattr(user, "global_name", None) or "").lower()
    allowed = {n.lower() for n in OWNER_USERNAMES}
    return uname in allowed or gname in allowed


def is_owner(ctx) -> bool:
    return is_owner_user(ctx.author)


# =========================
# TTS 생성/재생
# =========================
def _tts_path(text: str) -> str:
    # 목소리를 바꾸면 캐시도 새로 생성되도록 voice를 키에 포함
    key = hashlib.md5(f"{TTS_VOICE}|{text}".encode("utf-8")).hexdigest()
    return os.path.join(_TTS_DIR, f"{key}.mp3")


async def generate_tts(text: str) -> str:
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


async def pregenerate(phrases):
    """필요한 문구들을 병렬로 미리 생성해 재생 지연을 방지."""
    async def _one(p):
        try:
            await generate_tts(p)
        except Exception as e:
            print(f"[TTS] 사전 생성 실패({p!r}): {e}")

    # 중복 제거 후 동시 생성 (순차 대비 수 배 빠름)
    await asyncio.gather(*(_one(p) for p in dict.fromkeys(phrases)))


async def speak(voice_client, text: str, wait: bool = True):
    """
    TTS 문구를 음성 채널에서 재생.
    wait=True  : 재생이 끝날 때까지 대기 (일반 안내용)
    wait=False : 재생 시작만 하고 바로 반환 (카운트다운처럼 타이밍이 중요할 때)
    """
    if not voice_client or not voice_client.is_connected():
        return
    try:
        path = await generate_tts(text)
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
        source = discord.FFmpegPCMAudio(path, executable=FFMPEG_BIN, options="-vn")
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


def speak_bg(guild, phrase: str, skip_if_music: bool = False):
    """음성 안내를 백그라운드로 재생 (버튼 응답을 막지 않음)."""
    vc = get(BOT.voice_clients, guild=guild) if BOT else None
    if not vc or not vc.is_connected():
        return
    if skip_if_music and (vc.is_playing() or vc.is_paused()):
        return   # 재생 중인 음악을 끊지 않음
    asyncio.create_task(speak(vc, phrase))


# =========================
# 음성 연결
# =========================
async def connect_voice(bot, ctx):
    if not ctx.author.voice:
        await ctx.send("먼저 음성 채널에 들어가 주세요!")
        return None
    channel = ctx.author.voice.channel
    voice_client = get(bot.voice_clients, guild=ctx.guild)

    if voice_client is not None:
        if voice_client.channel != channel:
            await voice_client.move_to(channel)
        return voice_client

    # 유령 상태 정리:
    # 봇이 비정상 종료(재배포 등)되면 디스코드 쪽에는 아직 음성채널에 있는 것으로
    # 남아, 새로 접속할 때 핸드셰이크가 1006으로 끊긴다. 먼저 떠난 뒤 접속한다.
    try:
        if ctx.guild.me and ctx.guild.me.voice is not None:
            await ctx.guild.change_voice_state(channel=None)
            await asyncio.sleep(1.5)
    except Exception:
        pass

    # 1006(비정상 종료)은 일시적인 경우가 많아 한 번 더 시도
    for attempt in range(2):
        try:
            return await channel.connect(timeout=60, reconnect=False, self_deaf=False)
        except discord.errors.ConnectionClosed as e:
            if attempt == 0:
                print(f"[음성] 연결 실패(code={e.code}) → 정리 후 재시도")
                try:
                    await ctx.guild.change_voice_state(channel=None)
                except Exception:
                    pass
                await asyncio.sleep(2)
                continue
            await ctx.send(
                "⚠️ 음성 연결에 실패했습니다. 잠시 후 다시 시도해주세요.\n"
                "계속 실패하면 음성채널의 봇을 우클릭 → 연결 끊기 후 다시 `##입장` 해보세요."
            )
            return None


def voice_of(guild):
    return get(BOT.voice_clients, guild=guild) if BOT else None


async def stop_music(guild_id: int, notice: str):
    """진행 중인 음악을 정지하고 재생판을 닫음 (연막/위협 시작 시)."""
    try:
        import music_module
        if music_module.queues.get(guild_id):
            music_module.queues[guild_id].clear()
        music_module.current_song.pop(guild_id, None)
        await music_module._finalize_player(guild_id, notice)
    except Exception:
        pass


# =========================
# 상태판 (버튼이 붙는 단 하나의 메시지, 내용을 계속 수정)
# =========================
COLOR_RUNNING = 0x23A55A   # 초록: 진행 중
COLOR_PAUSED = 0xF0B232    # 노랑: 정지됨
COLOR_ENDED = 0x4E5058     # 회색: 종료
COLOR_INFO = 0x5865F2      # 파랑: 안내


def status_text(guild_id: int) -> str:
    return "▶️ 진행 중" if is_running(guild_id) else "⏸️ 정지됨"


def status_color(guild_id: int) -> int:
    return COLOR_RUNNING if is_running(guild_id) else COLOR_PAUSED


def panel_embed(guild_id: int) -> "discord.Embed":
    """현재 모드에 맞는 상태판 임베드 (모드가 등록한 빌더에 위임)."""
    spec = _mode_spec(guild_id)
    if spec is None:
        return discord.Embed(title="세션이 종료되었습니다.", color=COLOR_ENDED)
    return spec["embed"](guild_id)


def panel_view(guild_id: int):
    """현재 모드에 맞는 버튼 뷰."""
    spec = _mode_spec(guild_id)
    return spec["view"](guild_id) if spec else None


async def refresh_panel(guild_id: int):
    """상태판 갱신 (새 메시지 없음). 토글 버튼 라벨도 상태에 맞게 갱신."""
    msg = ctrl_msg.get(guild_id)
    if msg is None:
        return
    try:
        await msg.edit(embed=panel_embed(guild_id), view=panel_view(guild_id))
    except Exception:
        pass


async def finalize_panel(guild_id: int, text: str = None):
    """세션 종료: 상태판 버튼 제거 + 종료 문구로 교체."""
    msg = ctrl_msg.pop(guild_id, None)
    if msg is None:
        return
    try:
        embed = discord.Embed(title=text or "세션이 종료되었습니다.", color=COLOR_ENDED)
        await msg.edit(embed=embed, view=None)
    except Exception:
        pass


async def show_panel(ctx, guild_id: int, panel_msg=None):
    """상태판 띄우기. panel_msg가 있으면 그 메시지를 그 자리에서 변신시킴
    (모드 선택 메시지 -> 상태판). 실패하거나 없으면 새로 전송."""
    ctrl = None
    if panel_msg is not None:
        try:
            await panel_msg.edit(embed=panel_embed(guild_id), view=panel_view(guild_id))
            ctrl = panel_msg
        except Exception:
            ctrl = None
    if ctrl is None:
        ctrl = await ctx.send(embed=panel_embed(guild_id), view=panel_view(guild_id))
    ctrl_msg[guild_id] = ctrl
    return ctrl


# =========================
# 타이머
# =========================
async def cancel_timer(guild_id: int):
    """진행 중인 타이머 취소(중복/초기화 방지).
    취소 완료를 기다리지 않아 버튼 응답이 즉각적임
    (뒷정리는 타이머 태스크의 finally가 안전하게 처리)."""
    stop = stops.pop(guild_id, None)
    task = tasks.pop(guild_id, None)
    if stop:
        stop.set()
    if task:
        task.cancel()


async def turn_timer(ctx, stop: asyncio.Event, on_turn,
                     on_start=None, start_turn: int = 0, slot: int = SLOT_SECONDS):
    """
    공통 턴 타이머. slot초 간격으로 턴을 진행하며 매 턴 on_turn을 호출한다.

      on_start(vc)                          : 시작/재개 시 1회 (음성 안내 등)
      on_turn(vc, m, base, sleep_until)     : m번째 턴 처리. False 반환 시 종료
        - base       : 이번 턴의 교대 시각(초, t0 기준)
        - sleep_until: t0+offset 까지 대기. 정지되면 False 반환

    재개(start_turn>0) 시에는 지난 턴만큼 기준 시각을 당겨 간격을 유지한다.
    """
    guild_id = ctx.guild.id
    loop = asyncio.get_running_loop()

    voice_client = voice_of(ctx.guild)
    if not voice_client or not voice_client.is_connected():
        return

    t0 = loop.time() - start_turn * slot

    async def sleep_until(offset: float) -> bool:
        while True:
            if stop.is_set():
                return False
            now = loop.time() - t0
            if now >= offset:
                return True
            await asyncio.sleep(min(0.2, offset - now))

    try:
        if on_start is not None:
            await on_start(voice_client)

        k = start_turn
        while not stop.is_set():
            # 강제 퇴장 등으로 음성 연결이 끊겼으면 완전 초기화
            if not voice_client.is_connected():
                sessions.pop(guild_id, None)
                await finalize_panel(
                    guild_id,
                    "⚠️ 음성 연결이 끊겨 초기화했습니다. `##입장` 후 다시 시작하세요.",
                )
                break

            m = k + 1                 # 이번에 진행할 턴
            base = m * slot           # 이번 턴의 교대 시각(초)

            st = sessions.get(guild_id)
            if st is not None:
                st["next_turn"] = m
                # 다음 알림 시각(유닉스) -> 상태판에서 실시간 카운트다운 표시
                st["next_at"] = time.time() + max(0.0, base - (loop.time() - t0))
                asyncio.create_task(refresh_panel(guild_id))

            if await on_turn(voice_client, m, base, sleep_until) is False:
                break
            k = m
    except asyncio.CancelledError:
        pass
    except Exception as e:
        print(f"[타이머] 루프 오류: {e}")
        try:
            await ctx.send(f"⚠️ 타이머 오류: {e}")
        except Exception:
            pass
    finally:
        # 내 항목일 때만 정리 (취소 직후 새 타이머가 시작된 경우 대비)
        if tasks.get(guild_id) is asyncio.current_task():
            tasks.pop(guild_id, None)
        if stops.get(guild_id) is stop:
            stops.pop(guild_id, None)
        # 음성 채널 퇴장은 종료 버튼에서 처리 (여기서는 유지)


def launch_timer(guild_id: int, coro_factory):
    """정지 이벤트를 만들고 타이머 태스크를 등록. coro_factory(stop) -> coroutine"""
    stop = asyncio.Event()
    stops[guild_id] = stop
    task = asyncio.create_task(coro_factory(stop))
    tasks[guild_id] = task
    return task


# =========================
# 공통 조작 (버튼/DM 공용) — 성공 시 None, 실패 시 안내 문구 반환
# =========================
async def pause_core(guild_id: int):
    if guild_id not in sessions:
        return "진행 중인 타이머가 없습니다."
    if guild_id not in tasks:
        return "이미 정지돼 있습니다."
    await cancel_timer(guild_id)
    return None


async def resume_core(guild_id: int):
    st = sessions.get(guild_id)
    if st is None:
        return "정지된 타이머가 없습니다. `##입장` 후 모드를 선택하세요."
    if guild_id in tasks:
        return "이미 진행 중입니다."

    ctx = st["ctx"]
    voice_client = voice_of(ctx.guild)
    if voice_client is None or not voice_client.is_connected():
        return "⚠️ 먼저 `##입장`으로 봇을 음성 채널에 입장시켜 주세요."
    if voice_client.is_playing() or voice_client.is_paused():
        voice_client.stop()

    spec = _mode_spec(guild_id)
    if spec is None:
        return "재개할 수 없는 상태입니다."
    await spec["start"](guild_id, resume=True)
    return None


def step_core(guild_id: int, delta: int):
    st = sessions.get(guild_id)
    if st is None:
        return "진행 중인 타이머가 없습니다."
    if guild_id in tasks:
        return "⚠️ 먼저 ⏸️ 정지한 뒤에 순서를 조정할 수 있습니다."
    st["next_turn"] = max(0, st["next_turn"] + delta)
    return None
