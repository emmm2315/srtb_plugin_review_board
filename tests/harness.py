"""本地测试的加载器：框架真实代码 + 假的宿主服务。只在本地跑，不随插件分发。

需要 ShiritaiBot 源码（环境变量 ``SHIRITAIBOT_SRC``，默认 ``D:\\ShiritaiBot\\src``）以及
jsonschema / pydantic / httpx / python-dotenv / croniter / psutil / tomli_w / aiosqlite。
"""

from __future__ import annotations

import copy
import importlib
import importlib.util
import itertools
import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN = ROOT / "srtb_plugin_review_board"
PLUGIN_ID = PLUGIN.name
SRC = Path(os.environ.get("SHIRITAIBOT_SRC") or r"D:\ShiritaiBot\src")

BOT = "99999"  # 机器人自己的 QQ 号
GROUP = "10001"
ADAPTER = "main"

# 与 shiritaibot.agent.commands 保持一致；那个模块会拖进 PIL 等重依赖，这里只抄指令名。
BUILTIN_COMMANDS = frozenset(
    {
        "help", "status", "context", "models", "model", "personas", "persona", "lang", "new",
        "clear", "stop", "goal", "tools", "permissions", "mode", "tasks", "memory", "approve",
        "deny", "grants", "cancel", "reset",
    }
)


def builtin_slash(text: str) -> bool:
    if not text.startswith("/"):
        return False
    parts = text[1:].split(maxsplit=1)
    return bool(parts) and parts[0].lower() in BUILTIN_COMMANDS


def bootstrap() -> None:
    """让 ``shiritaibot.api`` 和 ``shiritaibot.plugin.core.{hooks,manifest}``` 可以 import。"""
    if "shiritaibot.api" in sys.modules:
        return
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(SRC))
    import shiritaibot.api  # noqa: F401

    # plugin/core/__init__.py 会拖进飞书 SDK；只把 hooks / manifest 当普通模块加载。
    core = types.ModuleType("shiritaibot.plugin.core")
    core.__path__ = [str(SRC / "shiritaibot" / "plugin" / "core")]
    sys.modules["shiritaibot.plugin.core"] = core
    commands = types.ModuleType("shiritaibot.agent.commands")
    commands.BUILTIN_COMMANDS, commands.builtin_slash = BUILTIN_COMMANDS, builtin_slash
    sys.modules["shiritaibot.agent.commands"] = commands
    importlib.import_module("shiritaibot.plugin.core.hooks")
    importlib.import_module("shiritaibot.plugin.core.manifest")


class FakePlatform:
    """OneBot 协议端：记录调用，按需返回群成员，或者让发送失败。"""

    def __init__(self):
        self.self_id = BOT
        self.status = "connected"
        self.calls: list[tuple[str, dict]] = []
        self.members: dict[tuple[int, int], dict] = {}
        self.messages: dict[int, dict] = {}
        self.fail_send = False
        self._next_mid = itertools.count(4242)

    async def call(self, action: str, params: dict):
        self.calls.append((action, params))
        if action == "get_group_member_info":
            return dict(self.members.get((params["group_id"], params["user_id"]), {}))
        if action == "get_msg":
            return dict(self.messages.get(int(params["message_id"]), {}))
        if self.fail_send:
            raise RuntimeError("send failed")
        return {"message_id": next(self._next_mid)}


class FakeHost:
    """PluginManager 里插件会碰到的几个方法。"""

    def __init__(self):
        self.kv: dict[str, object] = {}
        self.replies: list[str] = []  # event.send / send_message 发出的文本
        self.platform_ = FakePlatform()
        self.llm_handler = None  # 可选异步回调 (prompt, messages, system, route) -> str

    async def kv_get(self, plugin, key, default=None):
        return copy.deepcopy(self.kv.get(f"{plugin}:{key}", default))

    async def kv_put(self, plugin, key, value):
        self.kv[f"{plugin}:{key}"] = copy.deepcopy(value)

    async def kv_delete(self, plugin, key):
        self.kv.pop(f"{plugin}:{key}", None)

    def platform(self, adapter_id):
        return self.platform_

    async def send_message(self, session, text):
        self.replies.append(text)

    async def enqueue(self, session, text):
        self.replies.append(text)

    async def llm_generate(self, prompt=None, messages=None, system="", route="light"):
        if self.llm_handler is not None:
            return await self.llm_handler(prompt, messages, system, route)
        raise RuntimeError("no llm configured in test")

    def plugin_list(self):
        return []


class FakeStore:
    def __init__(self):
        self.appended: list[tuple] = []

    async def append(self, *args, **kwargs):
        self.appended.append(args)

    async def activity(self, *args):
        pass


async def _noop(*args, **kwargs):
    return ""


def make_plugin(host: FakeHost, **settings):
    """按框架的方式加载 main.py 并实例化（清单默认值 + 测试传入的配置）。"""
    from shiritaibot.api import Context, PluginSettings
    from shiritaibot.plugin.core.manifest import read_v2

    settings_obj = PluginSettings({**read_v2(PLUGIN)["defaults"], **settings})
    context = Context(PLUGIN_ID, settings_obj, Path(tempfile.mkdtemp()), _noop, _noop, host=host)
    context.directory = PLUGIN
    name = f"{PLUGIN_ID}_under_test"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, PLUGIN / "main.py", submodule_search_locations=[str(PLUGIN)]
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        source = (PLUGIN / "main.py").read_text(encoding="utf-8")
        exec(compile(source, str(PLUGIN / "main.py"), "exec"), module.__dict__)
    return sys.modules[name].ReviewBoard(context, settings_obj)


def make_bus(plugin):
    from shiritaibot.plugin.core.hooks import HookBus, collect

    bus = HookBus(FakeStore(), lambda handler: True)
    bus.set(PLUGIN_ID, collect(PLUGIN_ID, plugin, bus.counter))
    return bus


def message(
    text, user, *, mid, name="", group=GROUP, adapter=None, segments=(), wake=False, owner=False
):
    """按 OneBot 适配器的方式拼一条群消息。"""
    from shiritaibot.api import MessageEvent

    adapter = ADAPTER if adapter is None else adapter
    return MessageEvent(
        session=f"group:{adapter}:{group}",
        text=text,
        sender_id=user,
        sender_name=name,
        platform="qq",
        adapter=adapter,
        group_id=group,
        message_id=mid,
        is_owner=owner,
        is_wake=wake,
        segments=list(segments),
        raw={},
    )


def file_segment(name="科普第1期.docx", **extra):
    return {"type": "file", "data": {"file": name, "file_id": "f1", **extra}}


def at(qq):
    return {"type": "at", "data": {"qq": qq}}
