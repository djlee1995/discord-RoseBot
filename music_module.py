import os
import sys
import json
import shlex
import discord
import asyncio
import re
import subprocess
from collections import deque
from discord.utils import get


# =========================
# 유튜브 쿠키 (클라우드 IP 차단 우회용)
# =========================
# 봇 실행 위치에 cookies.txt 가 있으면 yt-dlp 에 자동으로 전달.
# 없으면 아무 영향 없음. ("Sign in to confirm you're not a bot" 에러 대응)
def _cookie_args():
    candidates = [
        os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "cookies.txt"),
        os.path.join(os.getcwd(), "cookies.txt"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt"),
    ]
    for p in candidates:
        if os.path.exists(p):
            return ["--cookies", p]
    return []

# =========================
# 전역 상태
# =========================
queues = {}
play_locks = {}
current_song = {}
player_msg = {}            # guild_id -> 재생판 메시지 (버튼이 붙는 단 하나의 메시지)
_view_factory = None       # setup_music에서 주입되는 버튼 뷰 생성자
_song_modal_factory = None # setup_music에서 주입 (노래 추가 팝업 생성자, 모드 선택 UI에서 사용)
_ytdlp_bin = None          # setup_music에서 주입 (곡 길이 백그라운드 조회용)

# 재생판 색상 (임베드 왼쪽 줄)
_COLOR_PLAYING = 0x23A55A  # 초록: 재생 중
_COLOR_PAUSED = 0xF0B232   # 노랑: 일시정지
_COLOR_STOPPED = 0x4E5058  # 회색: 종료


def _player_embed(bot, guild) -> "discord.Embed":
    """현재 곡 + 대기열을 요약한 재생판 임베드."""
    guild_id = guild.id
    song = current_song.get(guild_id)
    vc = get(bot.voice_clients, guild=guild)
    q = queues.get(guild_id) or []

    if song and vc and vc.is_connected() and (vc.is_playing() or vc.is_paused()):
        paused = vc.is_paused()
        title = "⏸️ 일시정지" if paused else "🎵 재생 중"
        color = _COLOR_PAUSED if paused else _COLOR_PLAYING
        lines = [f"**{song['title']}**"]
        if song.get("seek_offset"):
            lines[0] += f"  ({format_position(song['seek_offset'])} 지점부터)"
        if q:
            lines.append("")
            lines.append(f"대기열 ({len(q)}곡)")
            lines += [f"{i+1}. {it['title']}" for i, it in enumerate(list(q)[:5])]
            if len(q) > 5:
                lines.append(f"…외 {len(q)-5}곡")
        return discord.Embed(title=title, description="\n".join(lines), color=color)

    return discord.Embed(title="🎵 재생 종료", color=_COLOR_STOPPED)


async def _refresh_player(bot, guild):
    """재생판 갱신 (새 메시지 없음). 다른 메시지가 변신한 경우 대비해 버튼도 갱신."""
    msg = player_msg.get(guild.id)
    if msg is None:
        return
    try:
        if _view_factory is not None:
            await msg.edit(embed=_player_embed(bot, guild), view=_view_factory())
        else:
            await msg.edit(embed=_player_embed(bot, guild))
    except Exception:
        pass


async def _ensure_player_panel(bot, ctx):
    """재생판이 없으면 생성, 있으면 갱신.
    채팅에 밀려 맨 아래가 아니게 되면 삭제 후 맨 아래로 다시 내림."""
    guild_id = ctx.guild.id
    msg = player_msg.get(guild_id)

    if msg is not None:
        # 재생판이 여전히 채널 맨 아래면 내용만 수정 (가장 빠름)
        if getattr(msg.channel, "last_message_id", None) == msg.id:
            await _refresh_player(bot, ctx.guild)
            return
        # 위로 밀렸으면 지우고 아래에 새로 띄움
        player_msg.pop(guild_id, None)
        try:
            await msg.delete()
        except Exception:
            pass

    try:
        view = _view_factory() if _view_factory else None
        player_msg[guild_id] = await ctx.send(embed=_player_embed(bot, ctx.guild), view=view)
    except Exception:
        pass


async def _finalize_player(guild_id: int, text: str = "🎵 재생을 마쳤습니다.") -> bool:
    """재생판 종료: 버튼 제거 + 종료 문구. 재생판이 없었으면 False."""
    msg = player_msg.pop(guild_id, None)
    if msg is None:
        return False
    try:
        await msg.edit(embed=discord.Embed(title=text, color=_COLOR_STOPPED), view=None)
    except Exception:
        pass
    return True

class _CtxShim:
    """interaction을 ctx처럼 쓰기 위한 어댑터 (guild/author/send만 필요)."""
    def __init__(self, interaction):
        self.guild = interaction.guild
        self.author = interaction.user
        self.channel = interaction.channel

    async def send(self, *args, **kwargs):
        return await self.channel.send(*args, **kwargs)


def _header_options(headers: dict) -> str:
    """yt-dlp가 준 HTTP 헤더를 ffmpeg 옵션 문자열로 변환.

    User-Agent는 전용 옵션(-user_agent)으로, 나머지는 -headers 로 넘긴다.
    (대체 클라이언트로 받은 유튜브 주소는 해당 헤더가 있어야 403이 안 난다)
    """
    if not headers:
        return ""

    opts = []
    extra = []
    for key, value in headers.items():
        if not value:
            continue
        if key.lower() == "user-agent":
            opts.append(f"-user_agent {shlex.quote(value)}")
        elif key.lower() in ("accept", "accept-language", "referer", "origin", "cookie"):
            extra.append(f"{key}: {value}")

    if extra:
        opts.append("-headers " + shlex.quote("\r\n".join(extra) + "\r\n"))
    return " ".join(opts)


def parse_position(text: str):
    """사용자가 입력한 위치를 '초'로 변환. 못 알아보면 None.

    지원 형식
      1:30:00 / 90:00 / 1:30       시:분:초 · 분:초
      1시간30분 / 2시간 / 90분 / 30초
      5400                         숫자만 = 분 (90 -> 90분). '초' 단위는 '5400초'처럼 명시
    """
    s = (text or "").strip().lower().replace(" ", "")
    if not s:
        return None

    # 1:30:00 / 90:00 형식
    if ":" in s:
        parts = s.split(":")
        if len(parts) > 3 or not all(p.isdigit() for p in parts if p != ""):
            return None
        nums = [int(p or 0) for p in parts]
        while len(nums) < 3:
            nums.insert(0, 0)          # 1:30 -> 0:1:30 (분:초)
        h, m, sec = nums
        return h * 3600 + m * 60 + sec

    # 1시간30분20초 형식 (단위 조합)
    total, matched = 0, False
    for value, unit in re.findall(r"(\d+)\s*(시간|분|초|h|m|s)", s):
        matched = True
        v = int(value)
        total += v * 3600 if unit in ("시간", "h") else v * 60 if unit in ("분", "m") else v
    if matched:
        # 단위를 쓴 뒤 남은 글자가 있으면 오타로 간주
        if re.sub(r"\d+\s*(시간|분|초|h|m|s)", "", s):
            return None
        return total

    # 숫자만 -> 분으로 해석 (90 = 90분)
    if s.isdigit():
        return int(s) * 60
    return None


def format_position(seconds: int) -> str:
    """초를 1:30:00 / 5:30 형태로."""
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _get_lock(guild_id: int) -> asyncio.Lock:
    if guild_id not in play_locks:
        play_locks[guild_id] = asyncio.Lock()
    return play_locks[guild_id]

def _get_queue(guild_id: int) -> deque:
    if guild_id not in queues:
        queues[guild_id] = deque()
    return queues[guild_id]

# =========================
# yt-dlp 호출 함수 (비동기/논블로킹)
# =========================
async def get_stream_info(query: str, ytdlp_bin: str, allow_search: bool = True):
    is_url = bool(re.match(r"^(https?\:\/\/)?(www\.youtube\.com|youtu\.?be)\/.+$", query))
    is_search = allow_search and not is_url
    if is_search:
        query = f"ytsearch1:{query}"

    # 유튜브 JS 챌린지를 Deno로 푸는 데 시간이 걸리고, 재생 중(ffmpeg)에는
    # CPU를 나눠 쓰느라 더 느려진다. 클라우드 저사양에서도 되도록 넉넉하게.
    timeout_sec = 180 if is_search else 120

    def _run():
        return subprocess.run(
            [
                ytdlp_bin,
                "--force-ipv4",                    # 발급 IP와 재생 IP 불일치(403) 방지
                "--socket-timeout", "10",          # ✅ 네트워크 대기 제한
                "-f", "bestaudio/best",
                "--no-playlist",
                "--quiet",
                "--print", "url",
                "--print", "title",
                "--print", "original_url",
                # 재생용 HTTP 헤더(User-Agent 등)도 같이 받아 ffmpeg에 그대로 전달.
                # 유튜브가 데이터센터 IP를 막으면 yt-dlp가 대체 클라이언트
                # (ANDROID_VR / VISIONOS 등)로 주소를 받는데, 그 주소는 해당
                # 클라이언트의 헤더로 요청해야만 열려서 안 넘기면 403이 난다.
                "--print", "%(http_headers)j",
                *_cookie_args(),                   # cookies.txt 있으면 자동 사용
                query
            ],
            capture_output=True,
            text=True,
            timeout=timeout_sec
        )

    # 제한시간을 넉넉히 잡았으므로 재시도는 하지 않는다
    # (재시도하면 실패 시 사용자가 두 배로 기다리게 됨)
    try:
        result = await asyncio.to_thread(_run)
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            "조회가 너무 오래 걸립니다. 재생 중이라 서버가 바쁠 수 있어요.\n"
            "잠시 후 다시 시도하거나, 검색어 대신 유튜브 링크로 넣어보세요."
        )

    if result.returncode != 0:
        err = (result.stderr or "").strip()
        raise RuntimeError(f"yt-dlp 실행 실패: {err}")

    lines = result.stdout.strip().splitlines()
    if len(lines) < 3:
        raise RuntimeError("yt-dlp 결과가 올바르지 않습니다.")

    stream_url, title, original_url = lines[0], lines[1], lines[2]

    # 4번째 줄 = 헤더 JSON (구버전 yt-dlp 등으로 없으면 빈 값)
    headers = {}
    if len(lines) >= 4:
        try:
            parsed = json.loads(lines[3])
            if isinstance(parsed, dict):
                headers = {str(k): str(v) for k, v in parsed.items()}
        except Exception:
            pass

    return stream_url, title, original_url, headers

async def get_duration(url: str, ytdlp_bin: str) -> int:
    """
    영상 길이 조회도 thread에서 실행
    """
    def _run():
        return subprocess.run(
            [ytdlp_bin, "--force-ipv4", "--no-playlist", "--quiet",
             *_cookie_args(),                      # cookies.txt 있으면 자동 사용
             "--print", "duration", url],
            capture_output=True,
            text=True,
            timeout=90
        )

    try:
        result = await asyncio.to_thread(_run)
    except subprocess.TimeoutExpired:
        return 0
    except FileNotFoundError:
        return 0

    if result.returncode != 0:
        return 0

    out = result.stdout.strip()
    return int(out) if out.isdigit() else 0

# =========================
# 음성 연결 보장
# =========================
async def _ensure_connected(bot, ctx):
    if not ctx.author.voice:
        await ctx.send("먼저 음성 채널에 들어가 주세요!")
        return None

    channel = ctx.author.voice.channel
    voice_client = get(bot.voice_clients, guild=ctx.guild)

    # 없으면 새로 연결
    if voice_client is None:
        return await channel.connect(timeout=60, reconnect=False, self_deaf=False)

    # 다른 채널이면 이동
    if voice_client.channel != channel:
        await voice_client.move_to(channel)

    return voice_client

# =========================
# 재생 로직
# =========================
async def _start_play(ctx, bot, item, ffmpeg_bin: str, seek_seconds=0):
    """
    ffmpeg_bin: windows=ffmpeg.exe or full path, linux=docker=ffmpeg
    """
    try:
        stream_url = item["stream_url"]
        title = item["title"]
        original_url = item["webpage_url"]
        headers = item.get("headers") or {}

        voice_client = get(bot.voice_clients, guild=ctx.guild)
        if not voice_client or not voice_client.is_connected():
            return

        def after_playing(error):
            if error:
                asyncio.run_coroutine_threadsafe(
                    ctx.send(f"⚠️ 재생 중 오류 발생: {error}"), bot.loop
                )
            asyncio.run_coroutine_threadsafe(play_next(ctx, bot, ffmpeg_bin), bot.loop)

        # yt-dlp가 준 헤더를 먼저 넣어야 함 (-i 앞의 입력 옵션으로 적용)
        before = _header_options(headers)
        before += " -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -nostdin"
        if seek_seconds > 0:
            before += f" -ss {seek_seconds}"

        source = discord.FFmpegPCMAudio(
            stream_url,
            executable=ffmpeg_bin,
            before_options=before,
            options="-vn"
        )

        voice_client.play(source, after=after_playing)

        # 같은 곡을 시크로 재시작하는 경우 이미 조회한 길이를 재사용
        prev = current_song.get(ctx.guild.id)
        known_duration = (
            prev.get("duration")
            if prev and prev.get("webpage_url") == original_url
            else None
        )

        song = {
            "title": title,
            "stream_url": stream_url,
            "webpage_url": original_url,
            "headers": headers,          # 시크로 재시작할 때 다시 사용
            "start_time": asyncio.get_running_loop().time(),
            "seek_offset": seek_seconds,
            "ctx": ctx,                  # 버튼 시크 등에서 사용
            "duration": known_duration,  # 백그라운드로 채워짐 (시크 반응속도용 캐시)
        }
        current_song[ctx.guild.id] = song

        # 곡 길이를 미리 조회해 캐싱 (시크 시 매번 조회하는 1~2초 지연 제거)
        if _ytdlp_bin and known_duration is None:
            async def _fill_duration(s=song, url=original_url):
                try:
                    s["duration"] = await get_duration(url, _ytdlp_bin)
                except Exception:
                    pass
            asyncio.create_task(_fill_duration())

        # 새 메시지 대신 재생판 갱신 (없으면 생성)
        await _ensure_player_panel(bot, ctx)

    except Exception as e:
        await ctx.send(f"⚠️ 재생 실패: {e}")
        asyncio.create_task(play_next(ctx, bot, ffmpeg_bin))

async def play_next(ctx, bot, ffmpeg_bin: str):
    guild_id = ctx.guild.id

    # 연막/위협 사용 중(정지 포함, 종료 전까지)이면 음악 모듈은 아무것도 하지 않음
    # (타이머가 음악을 정지시킬 때 '곡 끝남->다음 곡/퇴장' 로직이 끼어드는 것 방지)
    try:
        from bot_core import sessions
        if guild_id in sessions:
            return
    except ImportError:
        pass

    lock = _get_lock(guild_id)

    async with lock:
        voice_client = get(bot.voice_clients, guild=ctx.guild)
        if not voice_client or not voice_client.is_connected():
            return

        q = _get_queue(guild_id)

        if voice_client.is_playing() or voice_client.is_paused():
            return

        if not q:
            current_song.pop(guild_id, None)
            had_panel = await _finalize_player(guild_id, "🎵 대기열이 끝나 음성 채널에서 나갔습니다.")
            if not had_panel:
                await ctx.send("🎵 대기열이 비어 음성 채널에서 나갑니다!")
            await voice_client.disconnect()
            return

        item = q.popleft()
        await _start_play(ctx, bot, item, ffmpeg_bin)

# =========================
# 봇 커맨드 등록
# =========================
def setup_music(bot, ffmpeg_bin: str, ytdlp_bin: str):
    """
    app.py에서 OS에 맞게 해석한 ffmpeg_bin / ytdlp_bin을 받아서 사용
    """

    # =========================
    # 노래 추가 팝업 (버튼에서 열림 — 검색어/링크 입력)
    # =========================
    class SongModal(discord.ui.Modal):
        def __init__(self):
            super().__init__(title="음악 추가")
            self.query_input = discord.ui.TextInput(
                label="음악 검색어 또는 유튜브 링크",
                placeholder="예: 아이유 밤편지  ·  https://youtu.be/...",
                required=True,
                max_length=300,
            )
            self.add_item(self.query_input)

        async def on_submit(self, interaction):
            # 연막/위협 사용 중엔 차단
            try:
                from bot_core import sessions
                if interaction.guild_id in sessions:
                    await interaction.response.send_message(
                        "🚫 연막/위협 사용 중에는 음악을 사용할 수 없습니다.", ephemeral=True
                    )
                    return
            except ImportError:
                pass

            query = str(self.query_input.value).strip()
            guild = interaction.guild
            guild_id = guild.id

            # 봇이 음성 채널에 없으면 누른 사람의 채널로 입장
            voice_client = get(bot.voice_clients, guild=guild)
            if voice_client is None or not voice_client.is_connected():
                member = interaction.user
                if member.voice and member.voice.channel:
                    voice_client = await member.voice.channel.connect(
                        timeout=60, reconnect=False, self_deaf=False
                    )
                else:
                    await interaction.response.send_message(
                        "먼저 음성 채널에 들어가 주세요!", ephemeral=True
                    )
                    return

            # 검색은 수 초 걸릴 수 있으니 '생각 중' 표시 (본인에게만)
            await interaction.response.defer(ephemeral=True, thinking=True)

            # 재생판이 아직 없으면, 팝업을 연 메시지(모드 선택 등)를 재생판으로 변신시킴
            # (아래에 새 메시지가 쌓이는 것 방지)
            adopted = False
            if player_msg.get(guild_id) is None and interaction.message is not None:
                player_msg[guild_id] = interaction.message
                adopted = True

            try:
                stream_url, title, original_url, headers = await get_stream_info(
                    query, ytdlp_bin, allow_search=True
                )
                item = {
                    "query": query,
                    "title": title,
                    "stream_url": stream_url,
                    "webpage_url": original_url,
                    "headers": headers,
                }
                q = _get_queue(guild_id)
                q.append(item)
                # 확인 메시지는 3초 후 자동 삭제 (화면이 위로 밀리는 것 방지)
                confirm = await interaction.followup.send(
                    f"🎵 '{title}' 추가됨 (대기열 {len(q)}번)", ephemeral=True
                )
                async def _auto_del(m=confirm):
                    await asyncio.sleep(3)
                    try:
                        await m.delete()
                    except Exception:
                        pass
                asyncio.create_task(_auto_del())

                # ctx 대용 (channel.send만 있으면 됨)
                shim = _CtxShim(interaction)
                if not voice_client.is_playing() and not voice_client.is_paused():
                    await play_next(shim, bot, ffmpeg_bin)
                else:
                    await _ensure_player_panel(bot, shim)
            except Exception as e:
                # 변신 예약했던 메시지는 원복 (모드 선택 버튼 유지)
                if adopted:
                    player_msg.pop(guild_id, None)
                await interaction.followup.send(f"⚠️ 오류 발생: {e}", ephemeral=True)

    # =========================
    # 구간이동 팝업 (원하는 지점으로 바로 점프)
    # =========================
    class JumpModal(discord.ui.Modal):
        def __init__(self):
            super().__init__(title="구간 이동 (처음부터 기준)")
            self.pos_input = discord.ui.TextInput(
                label="이동할 위치 (영상 처음부터 기준)",
                placeholder="1시간  ·  20분  ·  30초  ·  1시간20분30초  ·  1:20:30",
                required=True,
                max_length=20,
            )
            self.add_item(self.pos_input)

        async def on_submit(self, interaction):
            guild_id = interaction.guild_id
            raw = str(self.pos_input.value)
            pos = parse_position(raw)
            if pos is None:
                await interaction.response.send_message(
                    f"⚠️ '{raw}'를 알아듣지 못했어요.\n"
                    "예) `1시간` · `20분` · `30초` · `1시간20분30초` · `1:20:30`\n"
                    "※ 단위 없이 숫자만 쓰면 **분**으로 인식해요 (`20` = 20분)",
                    ephemeral=True,
                )
                return

            vc = get(bot.voice_clients, guild=interaction.guild)
            song = current_song.get(guild_id)
            if not vc or not (vc.is_playing() or vc.is_paused()) or not song or not song.get("ctx"):
                await interaction.response.send_message("재생 중인 곡이 없습니다.", ephemeral=True)
                return

            # 곡 길이를 넘으면 안내 (길이는 곡 시작 때 백그라운드로 캐싱됨)
            duration = song.get("duration")
            if duration is None:
                duration = await get_duration(song["webpage_url"], ytdlp_bin)
            if duration and pos >= duration:
                await interaction.response.send_message(
                    f"⚠️ 이 곡은 {format_position(duration)}까지예요. "
                    f"({format_position(pos)}는 범위를 넘습니다)",
                    ephemeral=True,
                )
                return

            await interaction.response.defer()
            item = {
                "title": song["title"],
                "stream_url": song["stream_url"],
                "webpage_url": song["webpage_url"],
                "headers": song.get("headers"),
            }
            vc.stop()
            await _start_play(song["ctx"], bot, item, ffmpeg_bin, seek_seconds=pos)

    # =========================
    # 재생판 버튼 (누구나 사용 가능, 연막 중엔 차단)
    # 1줄: ➕ 추가 · ⏯️ 일시정지/재개 · ⏭️ 스킵 · 🛑 정지
    # 2줄: ⏪30 · ⏪10 · ⏩10 · ⏩30 (시크)
    # =========================
    class MusicControlView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)

        async def interaction_check(self, interaction) -> bool:
            try:
                from bot_core import sessions
                if interaction.guild_id in sessions:
                    await interaction.response.send_message(
                        "🚫 연막/위협 사용 중에는 음악을 조작할 수 없습니다.", ephemeral=True
                    )
                    return False
            except ImportError:
                pass
            return True

        def _vc(self, interaction):
            return get(bot.voice_clients, guild=interaction.guild)

        async def _edit(self, interaction):
            await interaction.response.edit_message(
                embed=_player_embed(bot, interaction.guild)
            )

        @discord.ui.button(label="추가", emoji="➕", style=discord.ButtonStyle.primary, row=0)
        async def btn_add(self, interaction, button):
            await interaction.response.send_modal(SongModal())

        @discord.ui.button(label="일시정지/재개", emoji="⏯️", style=discord.ButtonStyle.secondary, row=0)
        async def btn_toggle(self, interaction, button):
            vc = self._vc(interaction)
            if vc and vc.is_playing():
                vc.pause()
            elif vc and vc.is_paused():
                vc.resume()
            else:
                await interaction.response.send_message("재생 중인 곡이 없습니다.", ephemeral=True)
                return
            await self._edit(interaction)

        @discord.ui.button(label="스킵", emoji="⏭️", style=discord.ButtonStyle.secondary, row=0)
        async def btn_skip(self, interaction, button):
            vc = self._vc(interaction)
            if not vc or not (vc.is_playing() or vc.is_paused()):
                await interaction.response.send_message("재생 중인 곡이 없습니다.", ephemeral=True)
                return
            await interaction.response.defer()   # 다음 곡이 시작되면 재생판이 자동 갱신됨
            vc.stop()

        @discord.ui.button(label="변경", emoji="🔄", style=discord.ButtonStyle.primary, row=0)
        async def btn_change(self, interaction, button):
            # 확인 후, 봇은 채널에 그대로 두고 모드 선택으로 복귀
            def _cleanup(i):
                # 확정했을 때만 음악 정지 + 대기열 비우기
                gid = i.guild_id
                queues[gid] = deque()
                current_song.pop(gid, None)
                player_msg.pop(gid, None)
                vc = get(bot.voice_clients, guild=i.guild)
                if vc and (vc.is_playing() or vc.is_paused()):
                    vc.stop()

            import bot_ui
            await bot_ui.ask_change(
                interaction,
                lambda i: (_player_embed(bot, i.guild), MusicControlView()),
                on_confirm=_cleanup,
            )

        @discord.ui.button(label="종료", emoji="👋", style=discord.ButtonStyle.danger, row=0)
        async def btn_end(self, interaction, button):
            # 재생판이 그 자리에서 확인 화면으로 바뀜 (취소하면 재생판 복귀)
            try:
                from bot_ui import confirm_leave_factory
                if confirm_leave_factory is None:
                    raise RuntimeError
                confirm_embed, confirm_view = confirm_leave_factory
                await interaction.response.edit_message(
                    embed=confirm_embed,
                    view=confirm_view(
                        lambda i: (_player_embed(bot, i.guild), MusicControlView())
                    ),
                )
            except Exception:
                # 폴백: 확인 없이 정지+퇴장
                guild_id = interaction.guild_id
                vc = self._vc(interaction)
                if not vc or not vc.is_connected():
                    await interaction.response.send_message("봇이 음성 채널에 연결되어 있지 않습니다.", ephemeral=True)
                    return
                queues[guild_id] = deque()
                current_song.pop(guild_id, None)
                player_msg.pop(guild_id, None)
                await interaction.response.edit_message(
                    embed=discord.Embed(title="👋 종료했습니다.", color=_COLOR_STOPPED),
                    view=None,
                )
                await vc.disconnect()

        @discord.ui.button(label="구간이동", emoji="⏱️", style=discord.ButtonStyle.secondary, row=1)
        async def btn_jump(self, interaction, button):
            if current_song.get(interaction.guild_id) is None:
                await interaction.response.send_message("재생 중인 곡이 없습니다.", ephemeral=True)
                return
            await interaction.response.send_modal(JumpModal())

    # 모듈 레벨 헬퍼/다른 모듈에서 사용할 수 있게 주입
    global _view_factory, _ytdlp_bin, _song_modal_factory
    _view_factory = MusicControlView
    _ytdlp_bin = ytdlp_bin
    _song_modal_factory = SongModal

    @bot.command(name="재생")
    async def play(ctx, *, query: str):
        voice_client = await _ensure_connected(bot, ctx)
        if voice_client is None:
            return

        notice = await ctx.send(f"🔍 '{query}' 확인 중...")

        try:
            stream_url, title, original_url, headers = await get_stream_info(query, ytdlp_bin, allow_search=True)

            item = {
                "query": query,
                "title": title,
                "stream_url": stream_url,
                "webpage_url": original_url,
                "headers": headers,
            }

            q = _get_queue(ctx.guild.id)
            q.append(item)
            # 새 메시지 대신 확인 중 메시지를 결과로 수정 (스팸 감소)
            await notice.edit(content=f"🎵 '{title}' 추가됨 (대기열 {len(q)}번)")

            if not voice_client.is_playing() and not voice_client.is_paused():
                await play_next(ctx, bot, ffmpeg_bin)
            else:
                await _ensure_player_panel(bot, ctx)   # 재생판 갱신 + 맨 아래로

        except Exception as e:
            await notice.edit(content=f"⚠️ 오류 발생: {e}")

    @bot.command(name="링크")
    async def play_url(ctx, url: str):
        youtube_regex = re.compile(r"^(https?\:\/\/)?(www\.youtube\.com|youtu\.?be)\/.+$")
        if not youtube_regex.match(url):
            await ctx.send("⚠️ 유튜브 링크가 아닙니다.")
            return

        voice_client = await _ensure_connected(bot, ctx)
        if voice_client is None:
            return

        notice = await ctx.send("🔗 유튜브 링크 확인 중...")

        try:
            stream_url, title, original_url, headers = await get_stream_info(url, ytdlp_bin, allow_search=False)

            item = {
                "query": url,
                "title": title,
                "stream_url": stream_url,
                "webpage_url": original_url,
                "headers": headers,
            }

            q = _get_queue(ctx.guild.id)
            q.append(item)
            # 새 메시지 대신 확인 중 메시지를 결과로 수정 (스팸 감소)
            await notice.edit(content=f"🎵 '{title}' 추가됨 (대기열 {len(q)}번)")

            if not voice_client.is_playing() and not voice_client.is_paused():
                await play_next(ctx, bot, ffmpeg_bin)
            else:
                await _ensure_player_panel(bot, ctx)   # 재생판 갱신 + 맨 아래로

        except Exception as e:
            await notice.edit(content=f"⚠️ 오류 발생: {e}")

    @bot.command(name="대기열")
    async def queue_cmd(ctx):
        q = _get_queue(ctx.guild.id)
        if q:
            queue_list = [f"{i+1}. {item['title']}" for i, item in enumerate(q)]
            await ctx.send("🎶 대기열:\n" + "\n".join(queue_list))
        else:
            await ctx.send("대기열이 비었습니다!")

    @bot.command(name="스킵")
    async def skip(ctx):
        voice_client = get(bot.voice_clients, guild=ctx.guild)
        if voice_client and voice_client.is_playing():
            voice_client.stop()
            await ctx.send("⏭️ 현재 곡을 스킵합니다.")
        else:
            await ctx.send("재생 중인 곡이 없습니다.")

    @bot.command(name="일시정지")
    async def pause(ctx):
        voice_client = get(bot.voice_clients, guild=ctx.guild)
        if voice_client and voice_client.is_playing():
            voice_client.pause()
            await _refresh_player(bot, ctx.guild)
        else:
            await ctx.send("재생 중이 아닙니다.")

    @bot.command(name="재개")
    async def resume(ctx):
        voice_client = get(bot.voice_clients, guild=ctx.guild)
        if voice_client and voice_client.is_paused():
            voice_client.resume()
            await _refresh_player(bot, ctx.guild)
        else:
            await ctx.send("일시정지 상태가 아닙니다.")

    @bot.command(name="정지")
    async def stop(ctx):
        guild_id = ctx.guild.id
        voice_client = get(bot.voice_clients, guild=ctx.guild)

        if voice_client and voice_client.is_connected():
            queues[guild_id] = deque()
            current_song.pop(guild_id, None)
            had_panel = await _finalize_player(guild_id, "🛑 정지했습니다. 음성 채널에서 나갔습니다.")
            await voice_client.disconnect()
            if not had_panel:
                await ctx.send("🛑 정지 및 대기열 초기화, 음성 채널 퇴장")
        else:
            await ctx.send("봇이 음성 채널에 연결되어 있지 않습니다!")

    @bot.command(name="빨리감기")
    async def fast_forward(ctx, seconds: int):
        guild_id = ctx.guild.id
        voice_client = get(bot.voice_clients, guild=ctx.guild)

        if not voice_client or not voice_client.is_playing():
            await ctx.send("⚠️ 현재 재생 중인 곡이 없습니다.")
            return

        if guild_id not in current_song:
            await ctx.send("⚠️ 현재 곡 정보를 찾을 수 없습니다.")
            return

        song = current_song[guild_id]
        elapsed = int(asyncio.get_running_loop().time() - song["start_time"])
        current_pos = song["seek_offset"] + elapsed
        new_pos = current_pos + seconds

        duration = await get_duration(song["webpage_url"], ytdlp_bin)

        await ctx.send(f"⏩ {seconds}초 빨리감기 중...")

        if duration and new_pos >= duration:
            voice_client.stop()
            await ctx.send("곡이 끝나 다음 곡으로 넘어갑니다.")
            return

        voice_client.stop()
        item = {
            "title": song["title"],
            "stream_url": song["stream_url"],
            "webpage_url": song["webpage_url"],
            "headers": song.get("headers"),
        }
        await _start_play(ctx, bot, item, ffmpeg_bin, seek_seconds=new_pos)
        await ctx.send(f"⏩ {seconds}초 빨리감기 (현재 {new_pos}/{duration}초)")

    @bot.command(name="되감기")
    async def rewind(ctx, seconds: int):
        guild_id = ctx.guild.id
        voice_client = get(bot.voice_clients, guild=ctx.guild)

        if not voice_client or not voice_client.is_playing():
            await ctx.send("⚠️ 현재 재생 중인 곡이 없습니다.")
            return

        if guild_id not in current_song:
            await ctx.send("⚠️ 현재 곡 정보를 찾을 수 없습니다.")
            return

        song = current_song[guild_id]
        elapsed = int(asyncio.get_running_loop().time() - song["start_time"])
        current_pos = song["seek_offset"] + elapsed
        new_pos = max(0, current_pos - seconds)

        duration = await get_duration(song["webpage_url"], ytdlp_bin)

        await ctx.send(f"⏪ {seconds}초 되감기 중...")

        voice_client.stop()
        item = {
            "title": song["title"],
            "stream_url": song["stream_url"],
            "webpage_url": song["webpage_url"],
            "headers": song.get("headers"),
        }
        await _start_play(ctx, bot, item, ffmpeg_bin, seek_seconds=new_pos)
        await ctx.send(f"⏪ {seconds}초 되감기 (현재 {new_pos}/{duration}초)")