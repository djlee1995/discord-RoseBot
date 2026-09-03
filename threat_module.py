"""
위협(팔라딘) 알림 타이머
=========================
팔라딘 1명이 1분마다 위협을 쓰도록 음성으로 알려주는 모드.
연막과 달리 10초 전 안내나 카운트다운 없이, 순수 알림만 반복한다.

  진행:  "위협 시작" → 1분 뒤부터 매분 "OO님 위협써야해요"
  입력:  모드 선택 [🛡️ 위협모드] → 팝업에 팔라딘 이름

  놀리기 버전: THREAT_TEASES에 등록된 이름이면 2회차부터 놀리는 문구가 나온다.
  한 사이클(전체 문구 수)마다 순서를 새로 섞되, 사이클 안에서는 모든 문구가
  정확히 한 번씩 나오고 사이클 경계에서 같은 문구가 연속되지 않는다.

공통 기능(타이머·상태판·TTS·권한)은 bot_core, 화면 흐름은 bot_ui 참고.
"""

import time
import random
import asyncio

import discord

import bot_core as core


# =========================
# 음성 문구
# =========================
THREAT_ASK_PHRASE = "팔라딘 입력해주세요"
THREAT_START_PHRASE = "위협 시작"
THREAT_SUFFIX = "님 위협써야해요"

MODE = "threat"

# 특정 이름 전용 놀리기 버전 (첫 호출은 정상, 2회차부터 아래 문구가 랜덤 순서로 순환)
# 다른 사람도 추가하려면 "이름": [문구, ...] 형태로 넣으면 됨. 개수는 자유.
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
        "좆슨님 위협써야해요",
    ],
}


def phrases():
    """##입장 때 미리 캐싱할 문구 (이름과 무관한 것들)."""
    return [THREAT_ASK_PHRASE, THREAT_START_PHRASE]


def threat_phrase(guild_id: int, name: str, call_no: int) -> str:
    """위협 호출 문구. call_no는 1부터.
    1회차는 기본 안내, 2회차부터 놀리기 버전(있으면).
    순서는 매 사이클마다 새로 섞되, 한 사이클 안에서 모든 문구가 한 번씩 나옴."""
    teases = THREAT_TEASES.get(name.strip())
    if not teases or call_no < 2:
        return f"{name}{THREAT_SUFFIX}"

    st = core.session(guild_id)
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


# =========================
# 상태판 임베드
# =========================
def panel_embed(guild_id: int) -> discord.Embed:
    st = core.session(guild_id)
    if st is None:
        return discord.Embed(title="🛡️ 위협 세션이 종료되었습니다.", color=core.COLOR_ENDED)

    running = core.is_running(guild_id)
    name = st.get("threat", "")

    lines = [f"팔라딘: **{name}**"]
    if running and st.get("next_at"):
        # 디스코드가 클라이언트에서 실시간으로 카운트다운해 줌
        lines.append(f"다음 알림 <t:{int(st['next_at'])}:R>")
    elif not running:
        lines.append("▶️ 시작하면 이어서 알립니다")

    return discord.Embed(
        title=f"🛡️ 위협 — {core.status_text(guild_id)}",
        description="\n".join(lines),
        color=core.status_color(guild_id),
    )


# =========================
# 타이머 (턴 동작)
# =========================
async def _start_timer(guild_id: int, resume: bool = False):
    """위협 타이머 시작/재개. 세션 정보는 core.sessions에 이미 있어야 함."""
    st = core.sessions[guild_id]
    ctx = st["ctx"]
    name = st["threat"]
    start_turn = st["next_turn"] if resume else 0

    async def on_start(vc):
        # 시작/재개 모두 "위협 시작"만 안내 (호출은 1분 뒤부터)
        await core.speak(vc, THREAT_START_PHRASE)

    async def on_turn(vc, m, base, sleep_until):
        # 10초 전/카운트다운 없이 1분마다 호출 알림만
        if not await sleep_until(base):
            return False
        await core.speak(vc, threat_phrase(guild_id, name, m))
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
async def run_threat(ctx, name: str, panel_msg=None):
    """위협모드 시작: 팔라딘 1명, 1분마다 '{이름}님 위협써야해요' 알림."""
    guild_id = ctx.guild.id
    name = (name or "").strip()
    if not name:
        await ctx.send("⚠️ 팔라딘 이름을 입력해주세요.")
        return

    # 실수 방지: ##입장을 먼저 해야만 시작 가능 (자동 입장 없음)
    voice_client = core.voice_of(ctx.guild)
    if voice_client is None or not voice_client.is_connected():
        await ctx.send("⚠️ 먼저 `##입장`으로 봇을 음성 채널에 입장시켜 주세요.")
        return

    await core.cancel_timer(guild_id)

    core.sessions[guild_id] = {
        "mode": MODE,
        "threat": name,
        "next_turn": 1,
        "ctx": ctx,
    }

    await core.stop_music(guild_id, "🛡️ 위협 시작으로 음악을 정지했습니다.")
    if voice_client.is_playing() or voice_client.is_paused():
        voice_client.stop()

    await core.finalize_panel(guild_id)

    await _start_timer(guild_id)
    await core.show_panel(ctx, guild_id, panel_msg)

    # 호출 문구는 1분 뒤에 필요 -> 백그라운드로 미리 생성 (놀리기 버전 포함)
    asyncio.create_task(core.pregenerate(
        [f"{name}{THREAT_SUFFIX}"] + THREAT_TEASES.get(name, [])
    ))


# =========================
# 상태판 버튼  [⏯️ 정지↔시작] [👋 종료]
# (팔라딘 1명이라 순서 조정(뒤로/앞으로)은 없음)
# =========================
class ThreatControlView(discord.ui.View):
    def __init__(self, guild_id: int):
        super().__init__(timeout=None)

        if core.is_running(guild_id):
            toggle = discord.ui.Button(label="정지", emoji="⏸️", style=discord.ButtonStyle.secondary)
        else:
            toggle = discord.ui.Button(label="시작", emoji="▶️", style=discord.ButtonStyle.success)
        toggle.callback = self._on_toggle
        self.add_item(toggle)

        change = discord.ui.Button(label="변경", emoji="🔄", style=discord.ButtonStyle.primary)
        change.callback = self._on_change
        self.add_item(change)

        end = discord.ui.Button(label="종료", emoji="👋", style=discord.ButtonStyle.danger)
        end.callback = self._on_end
        self.add_item(end)

    async def _on_change(self, interaction):
        # 확인 후, 봇은 채널에 그대로 두고 모드 선택으로 복귀
        import bot_ui
        await bot_ui.ask_change(
            interaction,
            lambda i: (core.panel_embed(i.guild_id), core.panel_view(i.guild_id)),
        )

    async def _on_toggle(self, interaction):
        t0 = time.perf_counter()
        gid = interaction.guild_id
        if core.is_running(gid):
            err, name = await core.pause_core(gid), "정지"
        else:
            err, name = await core.resume_core(gid), "시작"

        t1 = time.perf_counter()
        if err:
            await interaction.response.send_message(err, ephemeral=True)
        else:
            await interaction.response.edit_message(
                embed=core.panel_embed(gid), view=core.panel_view(gid)
            )
        t2 = time.perf_counter()
        ping = core.BOT.latency * 1000 if core.BOT else -1
        print(f"[버튼] {name}: 처리 {(t1-t0)*1000:.0f}ms + 응답전송 "
              f"{(t2-t1)*1000:.0f}ms = 총 {(t2-t0)*1000:.0f}ms (WS핑 {ping:.0f}ms)")

    async def _on_end(self, interaction):
        import bot_ui
        await bot_ui.ask_leave(
            interaction,
            lambda i: (core.panel_embed(i.guild_id), core.panel_view(i.guild_id)),
        )


# =========================
# 팔라딘 이름 입력 팝업
# =========================
class ThreatModal(discord.ui.Modal):
    def __init__(self):
        super().__init__(title="위협 알림 시작")
        self.name_input = discord.ui.TextInput(
            label="팔라딘 이름",
            placeholder="예: 작슨",
            required=True,
            max_length=50,
        )
        self.add_item(self.name_input)

    async def on_submit(self, interaction):
        import bot_ui
        await interaction.response.defer()
        await run_threat(
            bot_ui.CtxShim(interaction),
            str(self.name_input.value),
            panel_msg=interaction.message,
        )


# =========================
# 등록
# =========================
def setup_threat(bot, ffmpeg_bin: str = None):
    core.register_mode(MODE, embed=panel_embed, view=ThreatControlView, start=_start_timer)
    core.register_phrases(phrases)
