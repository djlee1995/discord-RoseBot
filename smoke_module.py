"""
연막(스모크) 로테이션 타이머
=========================
담당자들이 1분씩 번갈아 연막을 쓰도록 음성으로 카운트해 주는 모드.

  진행:  교대 10초 전 안내 → 오·사·삼·이·일 카운트다운 → "OO 연막 시작"
  순서:  A → B → C → (리프 돌려주세요) → 역순 C → B → A → (리프) → 반복
  입력:  이름(`붕붕,리드,주니`) / 숫자만(`3` = 3명 기준) / 비우면 심플 모드

  ##연막 A,B,C        주인 전용 (버튼으로도 시작 가능, 버튼은 누구나)
  ##연막노리프 A,B,C   "리프 돌려주세요" 안내만 생략

공통 기능(타이머·상태판·TTS·권한)은 bot_core, 화면 흐름은 bot_ui 참고.
"""

import re
import time
import asyncio

import discord

import bot_core as core


# =========================
# 음성 문구
# =========================
SMOKE_MODE_PHRASE = "리프 알림 여부를 체크해주세요"
REEF_ON_PHRASE = "리프 알림을 켰습니다. 담당자 순서를 입력해주세요"
REEF_OFF_PHRASE = "리프 알림을 껐습니다. 담당자 순서를 입력해주세요"
START_PHRASE = "연막 시작"
REEF_PHRASE = "리프 돌려주세요"

MODE = "smoke"


def phrases():
    """##입장 때 미리 캐싱할 문구 (이름과 무관한 것들)."""
    ps = [
        SMOKE_MODE_PHRASE,
        REEF_ON_PHRASE,
        REEF_OFF_PHRASE,
        START_PHRASE,
        REEF_PHRASE,
        f"연막 {core.WARN2_BEFORE}초 전",
    ]
    ps += [core.count_word(c) for c in range(1, core.COUNTDOWN_FROM + 1)]
    return ps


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
    """턴 k의 담당자가 그 라운드의 마지막인가(= '리프 돌려주세요' 시점)."""
    return (k % n) == (n - 1)


# =========================
# 상태판 임베드
# =========================
def panel_embed(guild_id: int) -> discord.Embed:
    st = core.session(guild_id)
    if st is None:
        return discord.Embed(title="🚬 연막 세션이 종료되었습니다.", color=core.COLOR_ENDED)

    running = core.is_running(guild_id)
    names = st["names"]
    nt = st["next_turn"]
    no_reef = st["no_reef"]
    count_n = st.get("count_n", 0)

    title = f"🚬 연막 — {core.status_text(guild_id)}" + ("  [노리프]" if no_reef else "")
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
        color=core.status_color(guild_id),
    )


# =========================
# 타이머 (턴 동작)
# =========================
async def _start_timer(guild_id: int, resume: bool = False):
    """연막 타이머 시작/재개. 세션 정보는 core.sessions에 이미 있어야 함."""
    st = core.sessions[guild_id]
    ctx = st["ctx"]
    names = st["names"]
    no_reef = st["no_reef"]
    say_start = st["say_start"]
    count_n = st.get("count_n", 0)
    start_turn = st["next_turn"] if resume else 0
    simple = not names
    # n: 리프 주기 계산용 인원수 (이름 모드=이름 수, 숫자 모드=count_n, 심플=0)
    n = len(names) if names else count_n

    async def on_start(vc):
        if resume:
            if not simple:
                # 재개: 정지했던 지점의 다음 담당자가 즉시 사용
                person = rotation_person(start_turn, names)
                await core.speak(vc, f"{person} {START_PHRASE}")
            else:
                await core.speak(vc, START_PHRASE)
            # 그 차례가 라운드 마지막이면 리프도 (노리프/심플은 생략)
            if n and is_round_end(start_turn, n) and not no_reef:
                await core.speak(vc, REEF_PHRASE)
        elif say_start:
            await core.speak(vc, START_PHRASE)

    async def on_turn(vc, m, base, sleep_until):
        # 안내 문구: 이름 있으면 "{이름} 연막", 없으면 "연막"
        if simple:
            label = "연막"
            next_person = None
        else:
            next_person = rotation_person(m, names)
            label = f"{next_person} 연막"

        # 10초 전
        if not await sleep_until(base - core.WARN2_BEFORE):
            return False
        await core.speak(vc, f"{label} {core.WARN2_BEFORE}초 전")

        # 5초 카운트다운 (타이밍이 중요해 재생 완료를 기다리지 않음)
        for c in range(core.COUNTDOWN_FROM, 0, -1):
            if not await sleep_until(base - c):
                return False
            await core.speak(vc, core.count_word(c), wait=False)

        # 교대 시점
        if not await sleep_until(base):
            return False
        if simple:
            await core.speak(vc, START_PHRASE)
        else:
            await core.speak(vc, f"{next_person} {START_PHRASE}")

        # 한 바퀴 다 썼으면 리프 안내
        if n and is_round_end(m, n) and not no_reef:
            await core.speak(vc, REEF_PHRASE)
        return True

    core.launch_timer(
        guild_id,
        lambda stop: core.turn_timer(
            ctx, stop, on_turn, on_start=on_start,
            start_turn=start_turn, slot=st.get("slot", core.SLOT_SECONDS),
        ),
    )


# =========================
# 시작
# =========================
async def run_smoke(ctx, members: str, no_reef: bool, always_start: bool = True, panel_msg=None):
    """연막 시작 (명령어/버튼 공용. 권한 확인은 호출부에서).
    panel_msg: 주어지면 새 메시지 대신 그 메시지를 상태판으로 변신시킴."""
    guild_id = ctx.guild.id

    # 담당자 파싱: 콤마/공백 혼용 허용
    names = [x.strip() for x in re.split(r"[,\s]+", members) if x.strip()]

    # 숫자 하나만 입력 -> 숫자 모드 (3 = 3명 기준, 3번마다 리프)
    count_n = 0
    if len(names) == 1 and names[0].isdigit():
        count_n = int(names[0])
        names = []
        if count_n < 2:
            await ctx.send("⚠️ 인원수는 2 이상으로 입력해주세요. 예) `##연막 3`")
            return

    simple = len(names) == 0

    if not simple and len(names) < 2:
        await ctx.send("⚠️ 담당자를 2명 이상 입력하거나, 이름 없이 입력하세요.")
        return

    # 실수 방지: ##입장을 먼저 해야만 시작 가능 (자동 입장 없음)
    voice_client = core.voice_of(ctx.guild)
    if voice_client is None or not voice_client.is_connected():
        await ctx.send("⚠️ 먼저 `##입장`으로 봇을 음성 채널에 입장시켜 주세요.")
        return

    # 이미 진행 중인 타이머가 있으면 취소하고 새로 시작(중복 방지)
    await core.cancel_timer(guild_id)

    # 세션 저장 → 이 순간부터 음악 기능 잠김 (종료 전까지 유지)
    core.sessions[guild_id] = {
        "mode": MODE,
        "names": names,
        "no_reef": no_reef,
        "say_start": always_start or (not simple),
        "count_n": count_n,
        "next_turn": 1,
        "ctx": ctx,
    }

    await core.stop_music(guild_id, "🚬 연막 시작으로 음악을 정지했습니다.")
    if voice_client.is_playing() or voice_client.is_paused():
        voice_client.stop()

    # 이전 세션의 상태판이 남아있으면 종료 처리
    await core.finalize_panel(guild_id)

    await _start_timer(guild_id)
    await core.show_panel(ctx, guild_id, panel_msg)

    # 이름별 대사는 백그라운드로 미리 생성 (다음 안내는 최소 40초 뒤)
    extra = []
    for nm in names:
        extra.append(f"{nm} 연막 {core.WARN2_BEFORE}초 전")
        extra.append(f"{nm} {START_PHRASE}")
    asyncio.create_task(core.pregenerate(phrases() + extra))


# =========================
# 상태판 버튼  [⏪ 뒤로] [⏯️ 정지↔시작] [⏩ 앞으로] [👋 종료]
# =========================
class SmokeControlView(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=None)
        running = core.is_running(guild_id)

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

        fwd = discord.ui.Button(label="앞으로", emoji="⏩", style=discord.ButtonStyle.secondary)
        fwd.callback = self._on_forward
        self.add_item(fwd)

        change = discord.ui.Button(label="변경", emoji="🔄", style=discord.ButtonStyle.primary)
        change.callback = self._on_change
        self.add_item(change)

        end = discord.ui.Button(label="종료", emoji="👋", style=discord.ButtonStyle.danger)
        end.callback = self._on_end
        self.add_item(end)

    @staticmethod
    async def _apply(interaction, err, t0=None, name=""):
        """실패면 본인에게만 안내, 성공이면 상태판을 그 자리에서 수정."""
        t1 = time.perf_counter()
        if err:
            await interaction.response.send_message(err, ephemeral=True)
        else:
            gid = interaction.guild_id
            await interaction.response.edit_message(
                embed=core.panel_embed(gid), view=core.panel_view(gid)
            )
        # 계측 로그: 처리(우리 코드) vs 응답전송(네트워크) vs WS핑(회선 상태)
        if t0 is not None:
            t2 = time.perf_counter()
            ping = core.BOT.latency * 1000 if core.BOT else -1
            print(f"[버튼] {name}: 처리 {(t1-t0)*1000:.0f}ms + 응답전송 "
                  f"{(t2-t1)*1000:.0f}ms = 총 {(t2-t0)*1000:.0f}ms (WS핑 {ping:.0f}ms)")

    async def _on_toggle(self, interaction):
        t0 = time.perf_counter()
        gid = interaction.guild_id
        if core.is_running(gid):
            err, name = await core.pause_core(gid), "정지"
        else:
            err, name = await core.resume_core(gid), "시작"
        await self._apply(interaction, err, t0, name)

    async def _on_back(self, interaction):
        t0 = time.perf_counter()
        await self._apply(interaction, core.step_core(interaction.guild_id, -1), t0, "뒤로")

    async def _on_forward(self, interaction):
        t0 = time.perf_counter()
        await self._apply(interaction, core.step_core(interaction.guild_id, 1), t0, "앞으로")

    async def _on_change(self, interaction):
        # 확인 후, 봇은 채널에 그대로 두고 모드 선택으로 복귀
        import bot_ui
        await bot_ui.ask_change(
            interaction,
            lambda i: (core.panel_embed(i.guild_id), core.panel_view(i.guild_id)),
        )

    async def _on_end(self, interaction):
        import bot_ui
        # 취소하면 연막 상태판으로 복귀
        await bot_ui.ask_leave(
            interaction,
            lambda i: (core.panel_embed(i.guild_id), core.panel_view(i.guild_id)),
        )


# =========================
# 모드 선택 2단계: 리프 알림 여부 (O/X) -> 담당자 입력 팝업
# =========================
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
        import bot_ui
        # 조용히 응답 처리 후 즉시 시작 (음성은 ##입장 때 캐싱돼 바로 나감)
        await interaction.response.defer()
        # 새 메시지를 만들지 않고, 리프 선택 메시지가 그대로 상태판으로 변신
        await run_smoke(
            bot_ui.CtxShim(interaction),
            str(self.names_input.value or ""),
            no_reef=self.no_reef,
            panel_msg=interaction.message,
        )


class ReefChoiceView(discord.ui.View):
    """연막모드 2단계: 리프 알림 여부 (O/X)."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="O", emoji="⭕", style=discord.ButtonStyle.success)
    async def btn_reef(self, interaction, button):
        await interaction.response.send_modal(SmokeNameModal(no_reef=False))
        core.speak_bg(interaction.guild, REEF_ON_PHRASE)

    @discord.ui.button(label="X", emoji="❌", style=discord.ButtonStyle.secondary)
    async def btn_noreef(self, interaction, button):
        await interaction.response.send_modal(SmokeNameModal(no_reef=True))
        core.speak_bg(interaction.guild, REEF_OFF_PHRASE)


def reef_choice_embed() -> discord.Embed:
    return discord.Embed(
        title="🚬 연막모드 — 리프 알림 여부",
        description="한 바퀴 돌 때마다 **리프 돌려주세요** 알림을 넣을까요?",
        color=core.COLOR_INFO,
    )


# =========================
# 등록
# =========================
def setup_smoke(bot, ffmpeg_bin: str = None):
    core.register_mode(MODE, embed=panel_embed, view=SmokeControlView, start=_start_timer)
    core.register_phrases(phrases)

    async def _owner_or_deny(ctx) -> bool:
        import bot_ui
        return await bot_ui.owner_or_deny(ctx)

    @bot.command(name="연막")
    async def smoke(ctx, *, members: str = ""):
        if not await _owner_or_deny(ctx):
            return
        await run_smoke(ctx, members, no_reef=False)

    @bot.command(name="연막노리프")
    async def smoke_noreef(ctx, *, members: str = ""):
        if not await _owner_or_deny(ctx):
            return
        await run_smoke(ctx, members, no_reef=True)
