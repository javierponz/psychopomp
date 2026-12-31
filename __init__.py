"""Psychopomp — every week, Hermes helps you write a page of your life; if you ever go
silent for good, it carries your words to the people you love.

The Book (a page a week, a year in review), sealed letters, and the watch: silence,
check-ins, then your witness's code on any channel before anything is carried. A
rehearsal plays the whole passage on a virtual clock, on any surface.
"""

from __future__ import annotations

import fcntl
import json
import logging
import threading
import time
from typing import Annotated, Literal

from hermes_sdk import CommandContext, HookContext, Plugin, SessionService, SetupContext, ToolCall, ToolError, gateway, turn
from hermes_sdk.hooks import AddContext, Inbound, Skip, TurnInput
from pydantic import Field

from . import psychopomp_core as core
from .psychopomp_store import Store, doctor

log = logging.getLogger("psychopomp")
TICK_SECONDS = 30
RITUAL_EVERY_SECONDS = 6 * 3600  # offer the page at most every 6 h while it is due

plugin = Plugin()
plugin.skill("weekly-page", "skills/weekly-page/SKILL.md")  # the weekly ritual, loaded when you say yes


def _chat(session: SessionService) -> str:
    """platform:chat of the messaging conversation behind this call ('' in Desktop, a terminal, cron)."""
    origin = session.origin
    return f"{origin.platform.strip().lower()}:{origin.chat_id}" if origin else ""


# --- every turn on every surface: heartbeat + the weekly ritual -----------------

def _is_you(ctx: HookContext, event: TurnInput, state: dict) -> bool:
    """Whether a person who may be you wrote this turn. Work Hermes starts by itself must not keep the watch
    quiet after you are gone, and neither must your witness writing to it."""
    platform = (event.platform or "").lower()
    s = ctx.session
    if platform in ("cron", "webhook") or s.cron or s.turn_origin or s.fork_origin or s.kanban_task_id:
        return False
    if s.webhook_delivery_platforms is not None or s.in_delegated_child(include_subprocesses=True):
        return False
    senders = [f"{platform}:{event.sender_id}", _chat(s)]
    owner, witness = state["owner"]["channels"], core.trusted_channels(state)
    return any(core._in(c, owner) for c in senders) or not any(core._in(c, witness) for c in senders)


@plugin.on(turn.before_start)
def on_turn(ctx: HookContext, event: TurnInput) -> AddContext | None:
    try:
        store, now = Store(ctx.services), time.time()
        with store.locked_state() as s:
            if not _is_you(ctx, event, s):
                return None
            store.sync(s)
            was = s["phase"]
            actions = core.heartbeat(s, now)
            due = core.page_due(s, now)
            offered = s["book"].get("offered_at") or 0
            ritual = None
            if due and now - offered > RITUAL_EVERY_SECONDS:
                s["book"]["offered_at"] = now
                ritual = core.ritual_prompt(due, s["owner"]["name"])
        store.perform_soon(actions)
        if was != "watching":
            store.notify_desktop()
        return AddContext(ritual) if ritual else None
    except Exception as exc:  # noqa: BLE001 - never block a turn
        log.warning("psychopomp heartbeat failed: %s", exc)
        return None


# --- omni input: codes on any channel, before the gateway's sender check ----------

@plugin.on(gateway.before_dispatch)
def on_gateway_message(ctx: HookContext, event: Inbound) -> Skip | None:
    try:
        src = event.source_view
        platform = str(src.get("platform") or "").lower()
        store = Store(ctx.services)
        with store.locked_state() as s:
            actions, handled = core.inbound(s, f"{platform}:{src.get('user_id')}", event.text,
                                            reply_to=f"{platform}:{src.get('chat_id')}")
        store.perform_soon(actions)  # replies go out through Hermes' delivery
        return Skip("psychopomp") if handled else None
    except Exception as exc:  # noqa: BLE001
        log.warning("psychopomp inbound check failed: %s", exc)
        return None


# --- background: the ticker -----------------------------------------------------

def _ticker(store: Store, stop: threading.Event) -> None:
    """One process at a time advances the watch (whichever holds the lock)."""
    with open(store.dir / "ticker.lock", "w") as lock_file:
        held = False
        while not stop.wait(TICK_SECONDS if held else 0):
            try:
                if not held:
                    try:
                        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        held = True
                    except OSError:
                        stop.wait(TICK_SECONDS)
                        continue
                with store.locked_state() as s:
                    store.sync(s)
                    actions = core.tick(s)
                store.perform(actions)
            except Exception as exc:  # noqa: BLE001
                log.warning("psychopomp tick failed: %s", exc)


@plugin.setup
def start(ctx: SetupContext) -> None:
    stop = threading.Event()
    ctx.on_cleanup(stop.set)
    threading.Thread(target=_ticker, args=(Store(ctx.services), stop), name="psychopomp-ticker", daemon=True).start()


# --- commands -------------------------------------------------------------------

PHASES = {
    "watching": "All is well.",
    "checking_in": "You have been quiet; Hermes is checking in.",
    "awaiting_trusted": "Waiting for your witness's code.",
    "delivered": "Your Book and letters have been carried.",
}
USAGE = ("/psychopomp [status | here | invite <name> | rehearse | confirm <code> | watch | rest | doctor | test]")


def _fmt(v: dict) -> str:
    w = v["trusted"]
    return "\n".join([
        "☤ Psychopomp",
        (f"Keeping watch · {PHASES[v['phase']]} (silent {v['silent_days']:.1f} of {v['silence_days']} days)"
         if v["armed"] else "Resting: Hermes is not keeping watch. /psychopomp watch to start."),
        f"Reaches you on: {', '.join(c.split(':')[0].capitalize() for c in v['owner']['channels']) or '— (/psychopomp here)'}",
        f"Witness: {w['name'] or '—'}" + ("" if w["channels"] else " (not joined yet: /psychopomp invite <name>)"),
        f"Book: {len(v['book']['pages'])} page(s)" + (" · this week's page is due" if v["book"]["due"] else ""),
        f"Sealed letters: {len(v['letters'])}",
    ])


def _rehearse_in_chat(ctx: CommandContext, store: Store) -> str:
    """One message, edited day by day, where the surface supports it; else the whole run at once."""
    message, chat = ctx.session.post("☤ Rehearsal begins…"), _chat(ctx.session)
    if not message.ok:
        return store.rehearse_now()

    def show(card: str, last: bool) -> None:
        nonlocal message
        edited = message.edit(card)
        if edited.ok:
            message = edited
        elif last and chat:  # this host lost the message: you still need the code it ends with
            store.send_to(chat, card)

    reply, _ = store.start_rehearsal(on_step=show)
    return "" if reply == "Rehearsal started." else reply


@plugin.command("psychopomp", "Your Book, your letters, your witness",
                args_hint="[status|here|invite <name>|rehearse|watch|doctor]")
def run(ctx: CommandContext, raw: str) -> str:
    store = Store(ctx.services)
    parts = (raw or "").strip().split()
    verb = parts[0].lower() if parts else "status"
    rest = " ".join(parts[1:])
    with store.locked_state() as s:
        store.sync(s)
    if verb == "rehearse":
        return _rehearse_in_chat(ctx, store)
    if verb == "confirm":
        return store.confirm_rehearsal(rest) if rest else "Usage: /psychopomp confirm PSY-123456"
    if verb == "here":
        chat = _chat(ctx.session)
        if not chat:
            return ("Send /psychopomp here from the chat where Hermes should reach you: your Telegram, "
                    "WhatsApp or Signal chat with Hermes.")
        store.set_owner_channel(chat)
        return (f"Got it. I'll reach you here on {chat.split(':')[0].capitalize()}: your weekly page, and "
                "check-ins if you ever go quiet.")
    if verb == "test":
        chans = store.read_state()["owner"]["channels"]
        out = []
        for c in chans:
            try:
                store.send_to(c, "☤ Psychopomp: this is where I will reach you.")
                out.append(f"✓ {c.split(':')[0].capitalize()}")
            except Exception as exc:  # noqa: BLE001
                out.append(f"✗ {c.split(':')[0].capitalize()}: {exc}")
        return "Test message: " + (", ".join(out) or "nowhere yet. Send /psychopomp here from your phone.")
    with store.locked_state() as s:
        if verb in ("watch", "arm"):
            s["armed"] = True
            core.heartbeat(s)
            core._log(s, time.time(), "Hermes is keeping watch.")
        elif verb in ("rest", "disarm"):
            s["armed"] = False
            core._log(s, time.time(), "Hermes is resting.")
        elif verb == "reset":
            core.heartbeat(s)
            s["phase"] = "watching"
        elif verb == "invite":
            code = core.invite(s, name=rest)
        view = core.public_view(s)
        snapshot = json.loads(json.dumps(s))
    store.notify_desktop()
    if verb == "invite":
        return ("Forward this to your witness:\n\n"
                f"“I'd like you to be my witness in Psychopomp: if I ever go silent for a long time, my Hermes "
                f"will ask you to confirm before it passes on what I've left for the people I love. To accept, "
                f"send this to my Hermes (the same bot I use): {code}”")
    if verb == "doctor":
        issues = doctor(snapshot)
        return "All good. Hermes is keeping watch." if not issues else "Psychopomp doctor:\n- " + "\n- ".join(issues)
    if verb not in ("status", "watch", "arm", "rest", "disarm", "reset"):
        return USAGE
    return _fmt(view)


# --- tools for the agent ---------------------------------------------------------

CARD = ("Write the `show` line alone as its own paragraph in your reply (Hermes Desktop renders it as the page "
        "with an 'Add to my Book' button), then ask if they'd like changes. Do not repeat the page text.")
TEXT = ("Show the title and the full page to the user and ask if they'd like changes. "
        "When they say yes, call psychopomp_write_page with this draft_id.")


def _show_draft(d: dict, surface: str) -> dict:
    """Desktop draws the draft as a card with an 'Add to my Book' button; other surfaces show text."""
    show = f'::psychopomp-page{{draft="{d["id"]}"}}'
    if surface == "desktop":
        return {"show": show, "instructions": CARD}
    if surface in ("", "tui", "local", "api_server"):  # can't tell: let the model decide from its own context
        return {"show": show, "instructions": "If this conversation is in the Hermes Desktop app: " + CARD
                + " Anywhere else (a terminal, Telegram or another chat app): " + TEXT}
    return {"instructions": TEXT}


Kind = Literal["week", "year"]


@plugin.tool(emoji="☤")
def psychopomp_status(ctx: ToolCall) -> dict:
    """Psychopomp status: whether Hermes is keeping watch, the silence so far, the witness, Book pages, and the
    envelopes of sealed letters (never their words)."""
    with Store(ctx.services).locked_state() as s:
        out = core.public_view(s)
    out["book"]["pages"] = [{"title": p["title"], "kind": p["kind"], "written_at": p["written_at"]}
                            for p in out["book"]["pages"]]
    return out


@plugin.tool(emoji="☤")
def psychopomp_draft_page(
    ctx: ToolCall,
    title: Annotated[str, Field(description="A short, evocative title, e.g. 'Small brave things'")],
    text: Annotated[str, Field(description="The page in the user's voice")],
    kind: Kind = "week",
) -> dict | ToolError:
    """Propose a page of the user's Book (the weekly look-back, or the yearly review). It is NOT added yet: the
    user approves it (a button in Desktop, or 'yes' in chat, then psychopomp_write_page with the draft_id). Follow
    the result's instructions to show it. Before writing, load the skill 'psychopomp:weekly-page' (exactly that
    name): how to look back at the week and write the page."""
    store = Store(ctx.services)
    try:
        with store.locked_state() as s:
            d = core.draft_page(s, title, text, kind)
    except ValueError as exc:
        return ToolError(str(exc))
    store.notify_desktop()
    return {"draft_id": d["id"], "week": core.week_label(d["drafted_at"]),
            **_show_draft(d, (ctx.session.surface or "").lower())}


@plugin.tool(emoji="☤")
def psychopomp_write_page(
    ctx: ToolCall,
    draft_id: str | None = None,
    title: str | None = None,
    text: Annotated[str | None, Field(description="The page exactly as the user approved it")] = None,
    kind: Kind = "week",
) -> dict | ToolError:
    """Add an approved page to the user's Book. ONLY after the user said yes to the final text. Pass draft_id for a
    proposed draft (preferred), or title and text."""
    store = Store(ctx.services)
    try:
        with store.locked_state() as s:
            page = core.approve_draft(s, draft_id) if draft_id else core.write_page(s, title or "", text or "", kind)
    except ValueError as exc:
        return ToolError(str(exc))
    store.notify_desktop()
    return {**page, "week": core.week_label(page["written_at"]), "note": "Added to the Book."}


@plugin.tool(emoji="☤")
def psychopomp_read_book(ctx: ToolCall, last: Annotated[int, Field(ge=1)] = 8) -> dict:
    """Read the user's most recent Book pages, for continuity in the weekly page or the yearly review."""
    return {"pages": Store(ctx.services).read_state()["book"]["pages"][-last:]}


@plugin.tool(emoji="☤")
def psychopomp_seal_letter(
    ctx: ToolCall,
    to_name: str,
    body: str,
    subject: str | None = None,
    to_target: Annotated[str | None, Field(
        description="Optional channel, e.g. telegram:<id>. Empty: the witness passes it on.")] = None,
) -> dict | ToolError:
    """Seal a letter Hermes carries to someone only if the user goes silent for good and their witness confirms.
    Help write it in the user's voice. ONLY call after the user approved the final text. After sealing, its words
    are never shown again."""
    store = Store(ctx.services)
    try:
        with store.locked_state() as s:
            sealed = core.seal_letter(s, to_name, body, subject or "", to_target or "")
    except ValueError as exc:
        return ToolError(str(exc))
    store.notify_desktop()
    return {"sealed": sealed, "note": "Sealed. Its words are now hidden, even from Hermes."}
