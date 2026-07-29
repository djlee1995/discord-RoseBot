import os
import sys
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
repeat_on = set()          # 🔁 한 곡 반복이 켜진 guild_id
_skip_once = set()         # 스킵으로 곡을 끝낸 경우 (반복 무시하고 다음 곡으로)
_manual_restart = set()    # 시크 등 수동 재시작 중 (play_next가 끼어들지 않게)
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
        if guild_id in repeat_on:
            title += "  🔁 반복"
        color = _COLOR_PAUSED if paused else _COLOR_PLAYING
        lines = [f"**{song['title']}**"]
        if song.get("seek_offset"):
            lines[0] += f"  ({song['seek_offset']}초 지점부터)"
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
            await msg.edit(embed=_player_embed(bot, guild), view=_view_factory(guild.id))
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
        view = _view_factory(guild_id) if _view_factory else None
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

    timeout_sec = 60 if is_search else 20  # ✅ 검색만 넉넉하게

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
                *_cookie_args(),                   # cookies.txt 있으면 자동 사용
                query
            ],
            capture_output=True,
            text=True,
            timeout=timeout_sec
        )

    # ✅ 1회 재시도(검색만)
    for attempt in range(2 if is_search else 1):
        try:
            result = await asyncio.to_thread(_run)
            break
        except subprocess.TimeoutExpired:
            if attempt == 0 and is_search:
                continue
            raise RuntimeError("yt-dlp 조회 시간이 너무 오래 걸립니다. 잠시 후 다시 시도하거나 링크로 요청해주세요.")

    if result.returncode != 0:
        err = (result.stderr or "").strip()
        raise RuntimeError(f"yt-dlp 실행 실패: {err}")

    lines = result.stdout.strip().splitlines()
    if len(lines) < 3:
        raise RuntimeError("yt-dlp 결과가 올바르지 않습니다.")

    stream_url, title, original_url = lines
    return stream_url, title, original_url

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
            timeout=15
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

        voice_client = get(bot.voice_clients, guild=ctx.guild)
        if not voice_client or not voice_client.is_connected():
            return

        def after_playing(error):
            if error:
                asyncio.run_coroutine_threadsafe(
                    ctx.send(f"⚠️ 재생 중 오류 발생: {error}"), bot.loop
                )
            asyncio.run_coroutine_threadsafe(play_next(ctx, bot, ffmpeg_bin), bot.loop)

        before = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -nostdin"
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

    # 시크 등 수동 재시작 중이면 개입하지 않음
    if guild_id in _manual_restart:
        _manual_restart.discard(guild_id)
        return

    # 연막 사용 중(정지 포함, ##나가기 전까지)이면 음악 모듈은 아무것도 하지 않음
    # (연막이 음악을 정지시킬 때 '곡 끝남->다음 곡/퇴장' 로직이 끼어드는 것 방지)
    try:
        from smoke_module import _smoke_state
        if guild_id in _smoke_state:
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

        # 🔁 한 곡 반복: 곡이 자연 종료됐고(스킵 아님) 반복이 켜져 있으면 같은 곡 재생
        skipped = guild_id in _skip_once
        _skip_once.discard(guild_id)
        song = current_song.get(guild_id)
        if guild_id in repeat_on and not skipped and song:
            item = {
                "title": song["title"],
                "stream_url": song["stream_url"],
                "webpage_url": song["webpage_url"],
            }
            await _start_play(ctx, bot, item, ffmpeg_bin)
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
            # 연막 사용 중엔 차단
            try:
                from smoke_module import _smoke_state
                if interaction.guild_id in _smoke_state:
                    await interaction.response.send_message(
                        "🚫 연막 사용 중에는 음악을 사용할 수 없습니다.", ephemeral=True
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
                stream_url, title, original_url = await get_stream_info(
                    query, ytdlp_bin, allow_search=True
                )
                item = {
                    "query": query,
                    "title": title,
                    "stream_url": stream_url,
                    "webpage_url": original_url,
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
    # 재생판 버튼 (누구나 사용 가능, 연막 중엔 차단)
    # 1줄: ➕ 추가 · ⏯️ 일시정지/재개 · ⏭️ 스킵 · 🛑 정지
    # 2줄: ⏪30 · ⏪10 · ⏩10 · ⏩30 (시크)
    # =========================
    class MusicControlView(discord.ui.View):
        def __init__(self, guild_id: int = 0):
            super().__init__(timeout=None)
            # 🔁 반복 버튼: 켜져 있으면 초록으로 표시
            for child in self.children:
                if getattr(child, "label", None) == "반복":
                    child.style = (
                        discord.ButtonStyle.success
                        if guild_id in repeat_on
                        else discord.ButtonStyle.secondary
                    )

        async def interaction_check(self, interaction) -> bool:
            try:
                from smoke_module import _smoke_state
                if interaction.guild_id in _smoke_state:
                    await interaction.response.send_message(
                        "🚫 연막 사용 중에는 음악을 조작할 수 없습니다.", ephemeral=True
                    )
                    return False
            except ImportError:
                pass
            return True

        def _vc(self, interaction):
            return get(bot.voice_clients, guild=interaction.guild)

        async def _edit(self, interaction):
            await interaction.response.edit_message(
                embed=_player_embed(bot, interaction.guild),
                view=MusicControlView(interaction.guild_id),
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
            _skip_once.add(interaction.guild_id)  # 반복 켜져 있어도 스킵은 다음 곡으로
            vc.stop()

        @discord.ui.button(label="종료", emoji="👋", style=discord.ButtonStyle.danger, row=0)
        async def btn_end(self, interaction, button):
            # 재생판이 그 자리에서 확인 화면으로 바뀜 (취소하면 재생판 복귀)
            try:
                from smoke_module import _confirm_leave_factory
                if _confirm_leave_factory is None:
                    raise RuntimeError
                confirm_embed, confirm_view = _confirm_leave_factory
                await interaction.response.edit_message(
                    embed=confirm_embed,
                    view=confirm_view(
                        lambda i: (_player_embed(bot, i.guild), MusicControlView(i.guild_id))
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

        async def _seek(self, interaction, delta: int):
            guild_id = interaction.guild_id
            vc = self._vc(interaction)
            song = current_song.get(guild_id)
            if not vc or not vc.is_playing() or not song or not song.get("ctx"):
                await interaction.response.send_message("재생 중인 곡이 없습니다.", ephemeral=True)
                return
            await interaction.response.defer()

            elapsed = int(asyncio.get_running_loop().time() - song["start_time"])
            new_pos = max(0, song["seek_offset"] + elapsed + delta)

            if delta > 0:
                # 곡 길이는 곡 시작 때 백그라운드로 캐싱됨 -> 즉시 사용 (조회 지연 없음)
                duration = song.get("duration")
                if duration is None:
                    duration = await get_duration(song["webpage_url"], ytdlp_bin)
                if duration and new_pos >= duration:
                    vc.stop()   # 곡 끝 -> 다음 곡
                    return

            item = {
                "title": song["title"],
                "stream_url": song["stream_url"],
                "webpage_url": song["webpage_url"],
            }
            _manual_restart.add(guild_id)   # play_next 개입 방지
            vc.stop()
            await _start_play(song["ctx"], bot, item, ffmpeg_bin, seek_seconds=new_pos)

        @discord.ui.button(label="30초", emoji="⏪", style=discord.ButtonStyle.secondary, row=1)
        async def btn_rew30(self, interaction, button):
            await self._seek(interaction, -30)

        @discord.ui.button(label="10초", emoji="⏪", style=discord.ButtonStyle.secondary, row=1)
        async def btn_rew10(self, interaction, button):
            await self._seek(interaction, -10)

        @discord.ui.button(label="10초", emoji="⏩", style=discord.ButtonStyle.secondary, row=1)
        async def btn_ff10(self, interaction, button):
            await self._seek(interaction, 10)

        @discord.ui.button(label="30초", emoji="⏩", style=discord.ButtonStyle.secondary, row=1)
        async def btn_ff30(self, interaction, button):
            await self._seek(interaction, 30)

        @discord.ui.button(label="반복", emoji="🔁", style=discord.ButtonStyle.secondary, row=1)
        async def btn_repeat(self, interaction, button):
            gid = interaction.guild_id
            if gid in repeat_on:
                repeat_on.discard(gid)
            else:
                repeat_on.add(gid)
            await self._edit(interaction)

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
            stream_url, title, original_url = await get_stream_info(query, ytdlp_bin, allow_search=True)

            item = {
                "query": query,
                "title": title,
                "stream_url": stream_url,
                "webpage_url": original_url,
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
            stream_url, title, original_url = await get_stream_info(url, ytdlp_bin, allow_search=False)

            item = {
                "query": url,
                "title": title,
                "stream_url": stream_url,
                "webpage_url": original_url,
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
            _skip_once.add(ctx.guild.id)   # 반복 켜져 있어도 다음 곡으로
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
            "webpage_url": song["webpage_url"]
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
            "webpage_url": song["webpage_url"]
        }
        await _start_play(ctx, bot, item, ffmpeg_bin, seek_seconds=new_pos)
        await ctx.send(f"⏪ {seconds}초 되감기 (현재 {new_pos}/{duration}초)")