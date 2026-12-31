"""Desktop backend: /api/plugins/psychopomp/* for desktop/plugin.js."""

from __future__ import annotations

import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException
from hermes_sdk.services import DashboardServices

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import psychopomp_core as core  # noqa: E402
from psychopomp_store import Store  # noqa: E402


class Backend:
    """Handlers are plain functions, so file locks and deliveries run off the server's event loop."""

    def build_router(self, services: DashboardServices) -> APIRouter:
        router = APIRouter()

        def store() -> Store:  # per request: the profile it acts for
            return Store(services.services)

        @router.get("/state")
        def state():
            return core.public_view(store().read())

        @router.post("/seal")
        def seal(body: dict):
            try:
                with store().change() as s:
                    env = core.seal_letter(s, body.get("to_name", ""), body.get("body", ""),
                                           body.get("subject", ""), body.get("to_target", ""))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            return env

        @router.post("/withdraw")
        def withdraw(body: dict):
            with store().change() as s:
                ok = core.unseal(s, body.get("id", ""))
            return {"ok": ok}

        @router.post("/arm")
        def arm(body: dict):
            st = store()
            with st.change() as s:
                actions = core.set_watch(s, bool(body.get("armed")))
                view = core.public_view(s)
            st.perform_soon(actions)
            return view

        @router.post("/rehearse")
        def rehearse(body: dict):
            msg, thread = store().start_rehearsal(mirror=bool(body.get("mirror")))
            return {"message": msg, "started": thread is not None}

        @router.post("/rehearsal/stop")
        def rehearsal_stop():
            return {"ok": store().stop_rehearsal()}

        @router.post("/rehearsal/confirm")
        def rehearsal_confirm(body: dict):
            return {"message": store().confirm_rehearsal(body.get("code", ""))}

        @router.post("/invite")
        def invite(body: dict):
            with store().change() as s:
                code = core.invite(s, name=body.get("name", ""))
            return {"code": code}

        @router.post("/page/approve")
        def approve_page(body: dict):
            try:
                with store().change() as s:
                    page = core.approve_draft(s, body.get("draft", ""))
            except ValueError as exc:
                raise HTTPException(status_code=404, detail=str(exc))
            return page

        @router.get("/book")
        def book():
            """The Book exactly as your witness would receive it."""
            return {"html": core.render_book(store().read())}

        return router


dashboard_backend = Backend()
