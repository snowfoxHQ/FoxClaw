"""
Foxclaw — 工具注册表(ToolRegistry / function-calling)

病根(见):系统里散落多套"用关键词猜用户意图"的
启发式(_model_augment / _skill_augment …),各管一摊、彼此不知情,加一处碰坏一处。
设计目的是让 LLM 自主决定"自己决定用哪个工具"。

本模块给出**单一意图决策源**的地基:把能力声明成 function-calling 工具(JSON Schema),
交给模型自己选。ToolRegistry 只持有**工具声明(schema)**;工具的**执行**由 Agent 侧
`_dispatch_tool` 绑定(recall_memory 需要 agent 的 HMR),这样注册表保持无状态、
可跨 Agent 复用。

模型无关:schema 用 OpenAI tools 通用格式;ModelRouter.call_tools 负责按 provider 适配/降级。
安全:执行前经 per-tool deny(env FOXCLAW_TOOL_DENY,逗号分隔)+ 可接 SkillPolicy 闸。
"""
from __future__ import annotations
import os
from typing import Any


def _tool(name: str, description: str, properties: dict, required: list,
          tier: str = "core") -> dict:
    """构造一个 OpenAI-format function tool 声明。

    tier 仅用于分级下发的元数据,不进入发给模型的 schema(body 内不含)。
    """
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
        "_tier": tier,
    }


def public_schema(schema: dict) -> dict:
    """去掉分级元数据,返回可发给 provider 的 schema。"""
    return {k: v for k, v in schema.items() if not k.startswith("_")}


RECALL_MEMORY = _tool(
    "recall_memory",
    "从用户的个人记忆(HMR)里语义召回既往信息:过去的对话、偏好、事实、结论等。"
    "当回答依赖'用户之前说过/记录过什么'时调用;通用常识不需要调用。",
    {"query": {"type": "string", "description": "召回用的语义查询"},
     "top_k": {"type": "integer", "description": "召回条数(1-20,默认 5)"}},
    ["query"],
)

SCREEN_CAPTURE = _tool(
    "screen_capture",
    "截取屏幕并返回 base64 PNG 图像与像素尺寸。默认全屏；传 region={x,y,width,height} "
    "只截指定区域；传 target=窗口句柄或标题子串只截该窗口。region 与 target 不能同时传。",
    {"region": {"type": "object",
                "description": "屏幕区域，x/y 为左上角屏幕坐标，width/height 为像素尺寸",
                "properties": {"x": {"type": "integer"}, "y": {"type": "integer"},
                               "width": {"type": "integer"}, "height": {"type": "integer"}},
                "required": ["x", "y", "width", "height"]},
     "target": {"type": "string",
                "description": "窗口句柄(数字字符串)或标题子串；与 region 互斥"}},
    [], tier="on_demand")

WINDOW_LIST = _tool(
    "window_list",
    "列举当前所有可见窗口(句柄/标题/窗口类名)。当需要定位或了解用户当前打开了哪些"
    "窗口时调用。",
    {}, [], tier="on_demand")

UI_TREE = _tool(
    "ui_tree",
    "枚举前台窗口的可交互元素树(UI Automation),返回控件名/类型/坐标。当需要精确"
    "定位要点击或输入的位置时调用(比坐标点击更可靠)。delta=true 只返回相对上次的"
    "变化与稳定控件引用。",
    {"delta": {"type": "boolean", "description": "只返回相对上次的变化与稳定引用",
               "default": False},
     "target": {"type": "string", "description": "目标窗口标题子串或句柄，留空为前台窗口"}},
    [], tier="on_demand")

OCR = _tool(
    "ocr",
    "对当前屏幕做 OCR 文字识别,返回整屏文本与逐词坐标框。当需要读取屏幕上显示的"
    "文字内容时调用。delta=true 只返回相对上次变化的文字行。",
    {"delta": {"type": "boolean", "description": "只返回相对上次变化的文字行",
               "default": False}},
    [], tier="on_demand")

DESKTOP_ACT = _tool(
    "desktop_act",
    "执行一个桌面操作(键鼠/窗口/剪贴板/shell/文件/UI)。action 形如 mouse:click、"
    "keyboard:type、window:focus、clipboard:read、shell:run、file:read、file:write、"
    "ui:click 等。写/副作用操作须经用户确认后才执行。",
    {"action": {"type": "string", "description": "操作标识,如 mouse:click / shell:run / file:write"},
     "args": {"type": "object", "description": "操作参数,如点击坐标 {x,y} / 输入文本 {text} / 命令 {command}"}},
    ["action"],
)


class ToolRegistry:
    """工具声明注册表(无状态,只持 schema)。执行由 Agent 侧按 name 分派。"""

    def __init__(self):
        self._tools: dict[str, dict] = {}

    def register(self, schema: dict) -> "ToolRegistry":
        name = schema["function"]["name"]
        self._tools[name] = schema
        return self

    def names(self) -> list[str]:
        return list(self._tools.keys())

    def schemas(self, *, names: list[str] | None = None,
                tier: str | None = None) -> list[dict]:
        """返回放行的工具 schema(经 FOXCLAW_TOOL_DENY 过滤)。

        names 非空 = 只要这些工具(按需拉取);tier 非空 = 只取该档。
        两者都留空 = 全部(向后兼容)。元数据 key 以 _ 开头,不发给 provider。
        """
        deny = _denied()
        out = []
        for n, s in self._tools.items():
            if n in deny:
                continue
            if names is not None and n not in names:
                continue
            if tier is not None and s.get("_tier") != tier:
                continue
            out.append(public_schema(s))
        return out

    def tier_of(self, name: str) -> str:
        s = self._tools.get(name)
        return (s.get("_tier") if s else None) or "core"

    def on_demand_names(self) -> list[str]:
        return [n for n, s in self._tools.items()
                if s.get("_tier") == "on_demand" and n not in _denied()]

    def schema_tokens(self, schemas: list[dict] | None = None) -> int:
        """工具 schema 的 token 估算,供 compaction 预算使用。"""
        from .compaction import estimate_tokens
        import json
        items = schemas if schemas is not None else self.schemas()
        return sum(estimate_tokens(json.dumps(s, ensure_ascii=False)) for s in items)

    def has(self, name: str) -> bool:
        return name in self._tools

    def param_schema(self, name: str) -> dict:
        """取某工具的 parameters JSON Schema(供执行侧校验)。

        schema 同时用于模型调用与执行侧校验：
        于是声明的 `required` 形同虚设;更严重的是 base._dispatch_tool 构造
        permission spec 时传 `params={}`(恒空)→ permission 管线 Stage 1 的
        必填校验**永不触发**,只靠下游手工 `if not q` 兜住。新增工具时无保护。

        本访问器让「发给模型的 schema」与「执行侧校验的 schema」共用同一份
        真源,消除声明与执行的双份真相。
        """
        t = self._tools.get(name)
        if not t:
            return {}
        return (t.get("function") or {}).get("parameters") or {}

    def validate_args(self, name: str, args: dict) -> list:
        """轻量校验工具入参,返回错误描述列表(空列表 = 通过)。

        刻意只校验三件事,不引第三方依赖(与项目「减少自研」一致,且 pyproject
        依赖表本就没有 jsonschema):
          1. 必填参数是否齐全;
          2. 参数类型是否符合 schema 声明的 basic type;
          3. (不做)未声明的额外字段 —— 放过,避免过度约束模型。

        返回非空时,调用方**必须**把错误回注给模型让其自修正,不得静默用空
        参数继续 —— 那会让模型误以为工具已执行。
        """
        schema = self.param_schema(name)
        if not schema:
            return []
        props = schema.get("properties") or {}
        required = schema.get("required") or []
        args = args if isinstance(args, dict) else {}
        errs: list[str] = []
        for k in required:
            if k not in args or args[k] in (None, ""):
                errs.append(f"缺少必填参数 {k}")
        _tmap: dict[str, Any] = {"string": str, "integer": int, "number": (int, float),
                 "boolean": bool, "array": list, "object": dict}
        for k, v in args.items():
            spec = props.get(k)
            if not isinstance(spec, dict):
                continue
            stype = spec.get("type")
            want = _tmap.get(stype) if isinstance(stype, str) else None
            if not want or not isinstance(v, want):
                if not (want is not bool and isinstance(v, bool)):
                    errs.append(f"参数 {k} 类型应为 {spec.get('type')},"
                                f"实为 {type(v).__name__}")
        return errs


def _denied() -> set[str]:
    """被禁用的工具名集合(env FOXCLAW_TOOL_DENY,逗号分隔)。安全 kill-switch。"""
    raw = os.environ.get("FOXCLAW_TOOL_DENY", "")
    return {x.strip() for x in raw.split(",") if x.strip()}


def is_tool_denied(name: str) -> bool:
    return name in _denied()


def default_registry() -> ToolRegistry:
    """工具集:recall_memory + 桌面操控(感知 4 + 操作 1)。"""
    return (ToolRegistry()
            .register(RECALL_MEMORY)
            .register(SCREEN_CAPTURE)
            .register(WINDOW_LIST)
            .register(UI_TREE)
            .register(OCR)
            .register(DESKTOP_ACT))


TOOL_CAPABILITIES: dict[str, dict] = {
    "recall_memory": {"side_effect": "read", "read_only": True, "external": False,
                      "destructive": False, "parallel_safe": True},
    "screen_capture": {"side_effect": "read", "read_only": True, "external": False,
                       "destructive": False, "parallel_safe": True},
    "window_list": {"side_effect": "read", "read_only": True, "external": False,
                    "destructive": False, "parallel_safe": True},
    "ui_tree": {"side_effect": "read", "read_only": True, "external": False,
                "destructive": False, "parallel_safe": True},
    "ocr": {"side_effect": "read", "read_only": True, "external": False,
            "destructive": False, "parallel_safe": True},
    # desktop_act 覆盖 read(file:read/clipboard:read) 与 write(键鼠/shell/文件)混合动作,
    # 工具级统一 write(HITL),不标 destructive(否则触发 critical 契约);精确
    # destructive 由能力层 desktop_action_spec 按具体 action 细分。
    "desktop_act": {"side_effect": "write", "read_only": False, "external": False,
                    "destructive": False, "parallel_safe": False},
}
_DEFAULT_CAP = {"side_effect": "write", "read_only": False, "external": True, "destructive": False}

# 分离「执行状态」与「业务结果」两个维度——只读工具
# 成功执行但查询无命中,是合法执行结果(执行=SUCCESS,业务=EMPTY),必须落盘
# 可追溯证据,不得与失败(异常/超时/权限拒绝/参数错)混同。标记为模块常量,
# 生产方(_invoke_tool,仅 read_only 工具)与消费方(verify/_settle)按常量等值
# 判定,不靠任意字符串匹配;非只读工具绝不允许产生或套用该标记。
EMPTY_RESULT_MARKER = "(EMPTY_RESULT:工具执行成功,结果为空)"


def tool_capability(name: str) -> dict:
    """取工具能力分级;未声明 → fail-closed 兜底(有副作用,须 HITL)。"""
    return dict(TOOL_CAPABILITIES.get(name, _DEFAULT_CAP))


def tool_use_enabled() -> bool:
    """是否启用 function-calling 主路径。默认开；设 0 明确关闭。
    不支持 tools 的 provider 自动回退关键词增强链。"""
    raw = os.environ.get("FOXCLAW_TOOL_USE", "1").strip().lower()
    return raw in ("1", "true", "yes", "on")
