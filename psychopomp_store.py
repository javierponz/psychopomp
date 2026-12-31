"""Psychopomp I/O: the state file, settings, and carrying messages out.

One ``Store`` per profile, built from the SDK ``Services`` of whoever is calling: the agent half
(``__init__.py``) or the Desktop backend (``dashboard/plugin_api.py``). They may run in different
processes, so every read-modify-write holds an exclusive file lock.
"""

from __future__ import annotations

import contextlib
import contextvars
import fcntl
import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    from . import psychopomp_core as core
except ImportError:  # loaded as a top-level module (Desktop backend, tests)
    import psychopomp_core as core

log = logging.getLogger("psychopomp")
REHEARSAL_SECONDS_PER_DAY = 2.0

SETTINGS = {  # key -> default; plugin.yaml config_schema
    "owner_name": "",
    "silence_days": 30,
}


def apply_settings(state: dict, settings: dict) -> None:
    """Copy the two settings (Settings › Plugins › Psychopomp) into the state. Where Hermes reaches you comes
    from /psychopomp here and your witness from the invitation, so both live in the state."""
    if str(settings.get("owner_name") or "").strip():
        state["owner"]["name"] = str(settings["owner_name"]).strip()
    try:
        state["silence_days"] = max(1, int(settings.get("silence_days") or 30))
    except (TypeError, ValueError):
        pass


def doctor(state: dict) -> list:
    """Plain-language problems that would stop Psychopomp from keeping watch."""
    issues = []
    if not state["owner"]["channels"]:
        issues.append("Hermes has nowhere to reach you yet: send /psychopomp here from your phone (Telegram, …).")
    if not core.trusted_channels(state):
        issues.append("No witness yet: run /psychopomp invite <their name> and send them the message.")
    if not state["letters"] and not state["book"]["pages"]:
        issues.append("Nothing to carry yet: no pages in your Book and no sealed letters.")
    if not state.get("armed"):
        issues.append("Hermes is not keeping watch yet: /psychopomp watch.")
    if sys.platform == "darwin":
        issues.append("Hermes is running on a Mac, which sleeps. For real use, install Psychopomp on an "
                      "always-on Hermes (Hermes Cloud or a server).")
    return issues


def _write_private(path: Path, text: str) -> None:
    """Replace ``path`` in one step, readable by its owner only: these are your letters."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


class Store:
    def __init__(self, services) -> None:
        # Paths are read once: a delivery that outlives a plugin reload must still record that it happened.
        self.dir = Path(services.data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.dir.chmod(0o700)
        self._profile = services.cli_prefix.split()[1:]  # "hermes -p work" -> ["-p", "work"]
        self._services = services

    # --- state ------------------------------------------------------------------

    @contextlib.contextmanager
    def _lock(self):
        with open(self.dir / "state.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _load(self) -> dict:
        path = self.dir / "state.json"
        try:
            state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else core.new_state()
        except ValueError:
            log.error("psychopomp: state.json unreadable; keeping a copy and starting fresh")
            path.rename(self.dir / f"state.broken.{int(time.time())}.json")
            state = core.new_state()
        for c in state.pop("joined_trusted", []):  # up to 0.4 a witness who joined was kept apart
            if not core._in(c, state["trusted"]["channels"]):
                state["trusted"]["channels"].append(c)
        try:
            settings = {k: self._services.settings.get(k, default) for k, default in SETTINGS.items()}
        except Exception as exc:  # noqa: BLE001 - the plugin was reloaded under us: keep the last settings
            log.debug("psychopomp: settings unavailable: %s", exc)
        else:
            apply_settings(state, settings)
        return state

    def read(self) -> dict:
        with self._lock():
            return self._load()

    @contextlib.contextmanager
    def change(self):
        """Yield the state under an exclusive lock. If it changed, save it and refresh the Desktop page."""
        with self._lock():
            state = self._load()
            before = json.dumps(state, indent=1)
            yield state
            after = json.dumps(state, indent=1)
            if after == before:
                return
            _write_private(self.dir / "state.json", after)
        try:
            self._services.events.emit("state.changed")
        except Exception as exc:  # noqa: BLE001 - the page also polls
            log.debug("psychopomp: page not refreshed: %s", exc)

    # --- carrying messages --------------------------------------------------------

    def send_to(self, target: str, text: str) -> None:
        """One message to ``platform:ref`` through Hermes' own delivery, from this profile's own bot."""
        # Public route only: the `hermes send` CLI (same delivery as the gateway, no agent loop). The text goes
        # over stdin, never argv, so it never shows up in `ps`.
        # ponytail: one process per message; swap for an SDK send service when Hermes ships one.
        exe = shutil.which("hermes")
        if exe:
            cli = [exe]
        elif importlib.util.find_spec("hermes_cli"):  # inside Hermes but its launcher isn't on PATH: run the same entry point
            cli = [sys.executable, "-c", "import sys; from hermes_cli.main import main; sys.argv[0] = 'hermes'; sys.exit(main())"]
        else:
            raise RuntimeError("the hermes CLI is not on PATH")
        run = subprocess.run([*cli, *self._profile, "send", "--to", target, "--json"],
                             input=text, capture_output=True, text=True, timeout=120)
        try:
            result = json.loads(run.stdout or "{}")
        except json.JSONDecodeError:
            result = {"error": (run.stderr or run.stdout or "send failed").strip()[:200]}
        if run.returncode != 0 or result.get("error") or result.get("success") is False:
            raise RuntimeError(result.get("error") or "send failed")

    def _send_any(self, targets: list, text: str) -> bool:
        """Send to each target; True when at least one took it."""
        ok = False
        for t in targets:
            try:
                self.send_to(t, text)
                ok = True
            except Exception as exc:  # noqa: BLE001 - a dead channel must not stop the others
                log.warning("psychopomp: could not carry to %s: %s", t, exc)
        return ok

    def send_book(self, targets: list, intro: str, state: dict) -> bool:
        """The Book as one HTML file (opens on any phone, prints well); plain text where files can't go."""
        name = "".join(ch for ch in core._name(state).title() if ch.isalnum()) or "Hermes"
        path = self.dir / f"The-Book-of-{name}.html"
        _write_private(path, core.render_book(state))
        text = intro + "\n\n" + "\n\n".join(f"{p['title']}\n{p['text']}" for p in state["book"]["pages"])
        sent = [self._send_any([t], f"{intro}\n[[as_document]]\nMEDIA:{path}") or self._send_any([t], text)
                for t in targets]
        return any(sent)

    def _carry_letter(self, a: dict) -> bool:
        if self._send_any(a["targets"], a["text"]):
            return True
        # the recipient's channel failed: the witness passes it on
        fallback = [c for c in core.trusted_channels(self.read()) if c not in a["targets"]]
        return self._send_any(fallback, f"I could not reach {a['to_name']} directly. Please pass this on.\n\n" + a["text"])

    def perform(self, actions: list) -> None:
        """Carry out actions from the core. What fails is logged; letters and the Book are tried again later."""
        for a in actions:
            try:
                if a["type"] == "send":
                    self.send_to(a["target"], a["text"])
                elif a["type"] == "letter":
                    if not self._carry_letter(a):
                        raise RuntimeError("no channel took the letter; I will try again")
                    with self.change() as s:
                        core.mark_delivered(s, a["id"])
                elif a["type"] == "book":
                    if not self.send_book(a["targets"], a["intro"], self.read()):
                        raise RuntimeError("no channel took the Book; I will try again")
                    with self.change() as s:
                        core.mark_book_delivered(s)
            except Exception as exc:  # noqa: BLE001 - one failure must not stop the others
                where = a.get("target") or ", ".join(a.get("targets", []))
                log.warning("psychopomp: could not carry to %s: %s", where, exc)
                with self.change() as s:
                    core._log(s, time.time(), f"Could not reach {where}: {exc}")

    def perform_soon(self, actions: list) -> None:
        if actions:
            threading.Thread(target=self.perform, args=(actions,), daemon=True).start()

    # --- rehearsal runner -----------------------------------------------------------

    def start_rehearsal(self, seconds_per_day: float = REHEARSAL_SECONDS_PER_DAY, *, mirror: bool = False,
                        on_step=None):
        """Play the passage on a virtual clock in a background thread. Returns (message, thread or None).
        ``on_step(card, last)`` gets the chat card after each day worth showing (the chat surfaces edit one
        message with it); the Desktop page polls the state instead; ``mirror`` also sends each step to your
        channels."""
        with self.change() as s:
            if (s.get("rehearsal") or {}).get("status") == "running":
                return "A rehearsal is already running.", None
            actions = core.rehearsal_start(s, time.time(), mirror=mirror)
            card = core.rehearsal_card(s)
        self.perform(actions)
        if on_step:
            on_step(card, False)

        def play():  # quiet days fly by; days with something to say get time to be read
            acts, quiet = actions, 0
            while True:
                time.sleep(seconds_per_day if acts else 0.15)
                with self.change() as s:
                    acts = core.rehearsal_step(s, time.time())
                    status, card = s["rehearsal"]["status"], core.rehearsal_card(s)
                self.perform(acts)
                quiet = 0 if acts else quiet + 1
                last = status != "running"
                if on_step and (acts or quiet % 8 == 0 or last):
                    try:
                        on_step(card, last)
                    except Exception as exc:  # noqa: BLE001 - a failed edit must not stop the clock
                        log.debug("psychopomp: rehearsal edit failed: %s", exc)
                if last:
                    return

        # The copied context keeps the chat bound, so on_step may edit the message it posted there.
        thread = threading.Thread(target=contextvars.copy_context().run, args=(play,),
                                  name="psychopomp-rehearsal", daemon=True)
        thread.start()
        return "Rehearsal started.", thread

    def rehearse_now(self) -> str:
        """The whole rehearsal at once, up to your witness's turn: for surfaces that can't show it live."""
        with self.change() as s:
            core.rehearsal_start(s, time.time(), mirror=False)
            while s["rehearsal"]["status"] == "running":
                core.rehearsal_step(s, time.time())
            card = core.rehearsal_card(s)
        return card

    def stop_rehearsal(self) -> bool:
        with self.change() as s:
            ok = core.rehearsal_stop(s, time.time())
        return ok

    def confirm_rehearsal(self, code: str) -> str:
        with self.change() as s:
            reh = s.get("rehearsal") or {}
            ok = reh.get("status") == "awaiting_code" and code.strip().upper() == (reh.get("sim") or {}).get("code")
            actions = core.rehearsal_confirm(s, time.time()) if ok else []
            card = core.rehearsal_card(s)
        self.perform(actions)
        return card if ok else "No rehearsal is waiting for that code."

    def set_owner_channel(self, channel: str) -> None:
        with self.change() as s:
            s["owner"]["channels"] = [channel]
            actions = core.heartbeat(s)
            core._log(s, time.time(), f"Hermes will reach you on {channel.split(':')[0].capitalize()}.")
        self.perform_soon(actions)
