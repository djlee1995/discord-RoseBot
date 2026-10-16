"""
백발봇 공통 UI / 진입점
=========================
모드를 고르고 봇을 넣고 빼는 화면 흐름을 담당한다.

  ##입장  →  [🎵 음악모드] [🛡️ 위협모드] [🚬 연막모드] [👋 종료]
      🎵 음악모드 : 검색어/유튜브 링크 팝업 → 재생
      🛡️ 위협모드 : 팔라딘 이름 팝업 → 즉시 시작
      🚬 연막모드 : 리프 알림 O/X → 담당자 입력 팝업 → 즉시 시작
      👋 종료     : 확인 화면 거쳐 봇 퇴장 (모든 상태 초기화)

  그 외
      - 봇이 강제 퇴장되면 상태 자동 초기화
      - 연막/위협 사용 중에는 음악 명령 차단
      - 주인 DM으로 1(정지) / 2(시작) 원격 조작

모드별 동작은 smoke_module / threat_module, 공통 기능은 bot_core 참고.
"""

import asyncio

import discord

import bot_core as core
import smoke_module
import threat_module


# 연막/위협 사용 중 차단할 음악 명령어 (재생에 영향 주는 것들)
MUSIC_CMDS = {"재생", "링크", "스킵", "일시정지", "재개", "정지"}

# 연막모드 버튼 표시 여부 (잠시 숨김 중 — True로 바꾸면 다시 나옴)
# ※ 버튼만 숨긴 것이고 `##연막` 명령어는 그대로 동작함
SHOW_SMOKE_MODE = False

GREET_PHRASE = "안녕하세요. 원하시는 모드를 선택해주세요"
MUSIC_MODE_PHRASE = "노래 제목이나 링크를 입력해주세요"


def phrases():
    return [GREET_PHRASE, MUSIC_MODE_PHRASE]


class CtxShim:
    """interaction을 ctx처럼 쓰기 위한 어댑터 (guild/author/channel/send만 필요)."""
    def __init__(self, interaction):
        self.guild = interaction.guild
        self.author = interaction.user
        self.channel = interaction.channel

    async def send(self, *args, **kwargs):
        return await self.channel.send(*args, **kwargs)


async def owner_or_deny(ctx) -> bool:
    """허용된 사용자면 True. 아니면 음성+채팅으로 거부 안내 후 False.
    (명령어 전용. 버튼/팝업은 누구나 쓸 수 있음)"""
    if core.is_owner(ctx):
        return True
    await ctx.send(f"🚫 {core.DENY_PHRASE}")
    # 타이머 실행 중엔 거부 음성이 안내를 끊으므로 채팅으로만
    if not core.is_running(ctx.guild.id):
        vc = core.voice_of(ctx.guild)
        if vc and vc.is_connected():
            await core.speak(vc, core.DENY_PHRASE)
    return False


# =========================
# 퇴장
# =========================
async def leave_guild(guild, channel=None):
    """봇 퇴장 + 연막/위협/음악 상태 전부 초기화."""
    guild_id = guild.id
    await core.cancel_timer(guild_id)
    core.sessions.pop(guild_id, None)
    await core.finalize_panel(guild_id)

    try:
        import music_module
        music_module.queues.pop(guild_id, None)
        music_module.current_song.pop(guild_id, None)
        await music_module._finalize_player(guild_id, "👋 종료했습니다.")
    except Exception:
        pass

    voice_client = core.voice_of(guild)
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


CONFIRM_EMBED = discord.Embed(
    title="👋 정말 종료할까요?",
    description="봇이 음성 채널에서 나갑니다.",
    color=0xDA373C,
)


class ConfirmLeaveView(discord.ui.View):
    """종료 확인: 패널 메시지가 그 자리에서 확인 화면으로 바뀜 (O/X 방식).
    restore: 취소 시 원래 패널로 되돌리는 함수 interaction -> (embed, view)"""
    def __init__(self, restore):
        super().__init__(timeout=None)
        self.restore = restore

    @discord.ui.button(label="종료", emoji="👋", style=discord.ButtonStyle.danger)
    async def btn_yes(self, interaction, button):
        await interaction.response.edit_message(
            embed=discord.Embed(title="👋 종료했습니다.", color=core.COLOR_ENDED),
            view=None,
        )
        # 확인 메시지가 곧 안내라 별도 채팅 메시지는 안 보냄 (channel=None)
        await leave_guild(interaction.guild, channel=None)

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary)
    async def btn_no(self, interaction, button):
        embed, view = self.restore(interaction)
        await interaction.response.edit_message(embed=embed, view=view)


async def ask_leave(interaction, restore):
    """어느 패널에서든 종료 버튼 -> 그 메시지가 확인 화면으로 바뀜."""
    await interaction.response.edit_message(
        embed=CONFIRM_EMBED, view=ConfirmLeaveView(restore)
    )


CHANGE_EMBED = discord.Embed(
    title="🔄 모드를 변경할까요?",
    description="지금 진행 중인 내용이 초기화됩니다.\n(봇은 음성 채널에 그대로 있습니다)",
    color=core.COLOR_INFO,
)


class ConfirmChangeView(discord.ui.View):
    """변경 확인: 패널 메시지가 그 자리에서 확인 화면으로 바뀜 (O/X 방식).
    restore   : 취소 시 원래 패널로 되돌리는 함수 interaction -> (embed, view)
    on_confirm: 변경 확정 시 먼저 실행할 정리 작업 (음악 대기열 비우기 등)"""
    def __init__(self, restore, on_confirm=None):
        super().__init__(timeout=None)
        self.restore = restore
        self.on_confirm = on_confirm

    @discord.ui.button(label="변경", emoji="🔄", style=discord.ButtonStyle.primary)
    async def btn_yes(self, interaction, button):
        if self.on_confirm is not None:
            try:
                self.on_confirm(interaction)
            except Exception:
                pass
        await _do_change(interaction)

    @discord.ui.button(label="취소", style=discord.ButtonStyle.secondary)
    async def btn_no(self, interaction, button):
        embed, view = self.restore(interaction)
        await interaction.response.edit_message(embed=embed, view=view)


async def _do_change(interaction):
    """실제 변경: 진행 중인 타이머/세션만 정리하고 모드 선택 화면으로 전환.
    (봇은 음성 채널에 그대로 남음)"""
    guild_id = interaction.guild_id
    await core.cancel_timer(guild_id)
    core.sessions.pop(guild_id, None)
    core.ctrl_msg.pop(guild_id, None)   # 이 메시지가 곧 모드 선택 화면이 됨
    await interaction.response.edit_message(
        embed=mode_select_embed(), view=ModeSelectView()
    )


async def ask_change(interaction, restore, on_confirm=None):
    """🔄 변경 버튼 -> 그 메시지가 확인 화면으로 바뀜 (취소하면 원래 패널로 복귀)."""
    await interaction.response.edit_message(
        embed=CHANGE_EMBED, view=ConfirmChangeView(restore, on_confirm)
    )


async def back_to_modes(interaction):
    """확인 없이 바로 모드 선택으로 (내부용)."""
    await _do_change(interaction)


# music_module의 종료 버튼에서도 쓰도록 노출 (확인 임베드, 확인 뷰)
confirm_leave_factory = (CONFIRM_EMBED, ConfirmLeaveView)


# =========================
# 모드 선택
# =========================
def mode_select_embed(title="🎛️ 모드 선택") -> discord.Embed:
    return discord.Embed(
        title=title,
        description="아래에서 모드를 선택하세요.",
        color=core.COLOR_INFO,
    )


class ModeSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        # 연막모드를 숨김 처리한 경우 해당 버튼만 제거
        if not SHOW_SMOKE_MODE:
            for child in list(self.children):
                if getattr(child, "label", None) == "연막모드":
                    self.remove_item(child)

    # 버튼은 아래 정의 순서대로 배치됨: 음악 → 위협 → 연막 → 종료
    @discord.ui.button(label="음악모드", emoji="🎵", style=discord.ButtonStyle.primary)
    async def btn_music_mode(self, interaction, button):
        if interaction.guild_id in core.sessions:
            await interaction.response.send_message(
                "🚫 연막/위협 사용 중에는 음악을 사용할 수 없습니다.", ephemeral=True
            )
            return
        try:
            from music_module import _song_modal_factory
            if _song_modal_factory is None:
                raise RuntimeError
            await interaction.response.send_modal(_song_modal_factory())
            # 음악 재생 중엔 안내 음성 생략 (음악을 끊지 않기 위해)
            core.speak_bg(interaction.guild, MUSIC_MODE_PHRASE, skip_if_music=True)
        except Exception:
            await interaction.response.send_message(
                "⚠️ 음악 모듈이 준비되지 않았습니다.", ephemeral=True
            )

    @discord.ui.button(label="위협모드", emoji="🛡️", style=discord.ButtonStyle.secondary)
    async def btn_threat_mode(self, interaction, button):
        await interaction.response.send_modal(threat_module.ThreatModal())
        core.speak_bg(interaction.guild, threat_module.THREAT_ASK_PHRASE)

    @discord.ui.button(label="연막모드", emoji="🚬", style=discord.ButtonStyle.secondary)
    async def btn_smoke_mode(self, interaction, button):
        await interaction.response.edit_message(
            embed=smoke_module.reef_choice_embed(),
            view=smoke_module.ReefChoiceView(),
        )
        core.speak_bg(interaction.guild, smoke_module.SMOKE_MODE_PHRASE)

    @discord.ui.button(label="종료", emoji="👋", style=discord.ButtonStyle.danger)
    async def btn_end(self, interaction, button):
        # 취소하면 모드 선택 화면으로 복귀
        await ask_leave(interaction, lambda i: (mode_select_embed(), ModeSelectView()))


# =========================
# 등록
# =========================
def setup_ui(bot, ffmpeg_bin: str = None):
    core.register_phrases(phrases)

    @bot.command(name="입장")
    async def join(ctx):
        # 사용 중엔 봇을 다른 채널로 끌고 가거나 인사말로 안내를 끊지 않도록 차단
        if ctx.guild.id in core.sessions:
            vc = core.voice_of(ctx.guild)
            if vc and vc.is_connected():
                await ctx.send("🚫 사용 중이라 이동할 수 없습니다. (👋 종료 후 이용)")
                return

        voice_client = await core.connect_voice(bot, ctx)
        if voice_client is None:
            return

        # 입장 안내 + 모드 선택 (메시지 하나로)
        await ctx.send(
            embed=mode_select_embed(f"✅ '{voice_client.channel.name}' 채널에 입장했습니다"),
            view=ModeSelectView(),
        )
        await core.speak(voice_client, GREET_PHRASE)
        # 이름과 무관한 공통 문구를 미리 받아둬 시작 지연 제거
        asyncio.create_task(core.pregenerate(core.common_phrases()))

    @bot.listen("on_voice_state_update")
    async def _on_kick(member, before, after):
        """봇이 음성 채널에서 (강제)퇴장되면 상태 완전 초기화."""
        if member.id != bot.user.id:
            return
        if before.channel is None or after.channel is not None:
            return  # 입장/이동은 무시, 퇴장만 처리
        guild_id = before.channel.guild.id
        # 종료 버튼으로 정상 퇴장한 경우엔 이미 정리돼 있어 아무것도 안 함
        if guild_id not in core.sessions and guild_id not in core.tasks:
            return
        core.sessions.pop(guild_id, None)
        await core.cancel_timer(guild_id)
        await core.finalize_panel(guild_id, "⚠️ 봇이 음성 채널에서 퇴장되어 초기화했습니다.")

    @bot.check
    async def _block_music(ctx):
        """연막/위협 사용 중에는 음악 명령 차단 (안내 음성이 끊기는 것 방지)."""
        if (
            ctx.command is not None
            and ctx.command.name in MUSIC_CMDS
            and ctx.guild is not None
            and ctx.guild.id in core.sessions
        ):
            await ctx.send("🚫 사용 중에는 음악 명령을 사용할 수 없습니다. (👋 종료 후 이용)")
            return False
        return True

    @bot.listen("on_message")
    async def _dm_control(message):
        """주인 DM 간편 컨트롤: 1 = 정지, 2 = 시작 (서버 상태판도 자동 갱신)."""
        if message.guild is not None or message.author.bot:
            return
        if not core.is_owner_user(message.author):
            return
        content = message.content.strip()
        if content not in ("1", "2"):
            return

        targets = list(core.sessions.keys())
        if not targets:
            await message.channel.send("진행 중인 타이머가 없습니다. 서버에서 `##입장`으로 시작하세요.")
            return

        for gid in targets:
            err = await (core.pause_core(gid) if content == "1" else core.resume_core(gid))
            await core.refresh_panel(gid)
            if err:
                await message.channel.send(err)
            else:
                await message.channel.send(
                    "⏸️ 정지했습니다." if content == "1" else "▶️ 이어서 시작합니다."
                )
