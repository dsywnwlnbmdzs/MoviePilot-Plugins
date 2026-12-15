"""Use MP's configured model only; send filenames, never account or playback data."""
from __future__ import annotations

import asyncio
import json

from .strm_naming import english_title
from ...utils.bt_naming import (NamingRejected, evidence, identity_prefix, is_standard,
                                parse_choices, render, inbox_system_prompt, normalize_inbox_prompt)


class InboxNamer:
    def __init__(self, prompt=None):
        self.unavailable = False
        self.prompt = normalize_inbox_prompt(prompt)

    def name(self, source, info, season, episode, team=""):
        prefix = identity_prefix(info.title, english_title(info), info.year, season, episode)
        if is_standard(source, prefix):
            return source, "already_standard"
        tags, notes, _ = evidence(source, team)
        if not tags and not notes:
            return render(source, prefix, {"tags": [], "notes": []}, team), "normalized"
        if self.unavailable:
            raise NamingRejected("ai_unavailable")
        try:
            choices = self._request(source, tags, notes, self.prompt)
        except Exception:
            self.unavailable = True
            raise NamingRejected("ai_unavailable") from None
        return render(source, prefix, choices, team), "ai_named"

    @staticmethod
    def _request(source, tags, notes, prompt=None):
        from app.agent.llm.helper import LLMHelper
        from app.runtime.loop import main_loop_registry
        from app.runtime.settings import get_runtime_setting

        if not get_runtime_setting("AI_AGENT_ENABLE"):
            raise NamingRejected("ai_disabled")
        loop = main_loop_registry.require()
        try:
            if asyncio.get_running_loop() is loop:
                raise NamingRejected("ai_worker_required")
        except RuntimeError:
            pass
        system = inbox_system_prompt(prompt)
        data = json.dumps({"filename": source, "tags": tags, "notes": notes}, ensure_ascii=False)
        async def call():
            model = await LLMHelper.get_llm(streaming=False, web_search_mode="disabled")
            try:
                response = await model.ainvoke([("system", system), ("human", data)])
                return parse_choices(LLMHelper.extract_text_content(getattr(response, "content", response)))
            finally:
                await LLMHelper.close_llm(model)
        async def bounded():
            return await asyncio.wait_for(call(), timeout=45)
        coroutine = bounded()
        try:
            future = asyncio.run_coroutine_threadsafe(coroutine, loop)
        except Exception:
            coroutine.close()
            raise
        try:
            return future.result(timeout=50)
        except Exception:
            future.cancel()
            raise
