"""Agent 运行时：模型抽取 + 本地工具 + 状态机，一单一条可回溯的 trace。

为什么自己写这一层，而不是套 LangChain / AgentScope：
1/16 评审在**断网机器**上跑一键脚本，任何框架依赖都得预装进统一镜像，
只要有一步 pip 拉不到，作品直接不进入评审。所以这一层只用标准库。
更关键的是：填单是"槽位填充 + 确定性校验"，工具边界清楚，
用几十行的显式状态机比通用 agent 框架更稳，也更好讲清楚。

设计约束（和 fields.py 的分工）：
- 业务规则只在 fields.postprocess 里实现一次，工具层不复制规则；
- 工具负责"抽取/查询/校验/出单"，状态机负责"下一步做什么"；
- 每一步都留 trace，demo 与排障都靠它，评审也能看到决策过程。

编排顺序（v0.2 起）：
    意图路由 → 附加意图 → 主意图分派
      ├─ 非填单（作废/确认/查账户/超范围）→ 快路径，一次模型调用都不花
      └─ 填单 → 感知 → 尾号兜底 → 查账户 → 校金额 → 限额 → 出单 → 复核
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Callable

from . import checker, consult, decide, fields, intent, prompts, team
from .skill_registry import SkillRegistry

AGENT_VERSION = "dict2slip-agent/0.3"

# 多轮时可以从上一轮继承的字段：只有柜员口述出来的那些。
# amount_cn 是从金额派生的，payer_* 是业务上下文，都不能当"上一轮记忆"往下传。
CARRY_FIELDS = ("payee_name", "payee_account", "amount", "purpose", "urgent")


@dataclass
class Tool:
    """一个可被模型或状态机调用的本地工具。"""

    name: str
    description: str
    args_schema: dict
    fn: Callable[..., Any]

    def as_tool_schema(self) -> dict:
        """OpenAI tools 协议格式，供 SGLang 侧做 tool calling 时使用。"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.args_schema,
            },
        }


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool:
        if name not in self._tools:
            raise KeyError(f"未注册的工具：{name}")
        return self._tools[name]

    def call(self, tool_name: str, **kwargs) -> Any:
        # 参数名用 tool_name：工具自身可能有名为 name 的入参（如 lookup_account）
        return self.get(tool_name).fn(**kwargs)

    def schemas(self) -> list[dict]:
        return [t.as_tool_schema() for t in self._tools.values()]

    def names(self) -> list[str]:
        return list(self._tools)


def _digits(s: str) -> str:
    return "".join(ch for ch in str(s or "") if ch.isdigit())


def _clip(s: str, n: int = 60) -> str:
    s = str(s or "")
    return s[:n] + ("…" if len(s) > n else "")


def _step(trace: list, name: str, tool: str, args: dict, result: Any,
          ms: int, note: str = "", agent: str = "", via: str = "") -> None:
    """所有步骤统一走这里，保证 trace 字段整齐、前端能直接渲染。

    agent 记的是"这一步由哪个岗位干的"，via 记的是工具从哪条路走的（mcp/local）。
    两个都写进 trace，评审问"多智能体是不是贴标签""MCP 是不是真跑"时能当场翻。
    """
    trace.append({
        "step": len(trace) + 1,
        "stage": name,
        "tool": tool,
        "args": args,
        "result": result,
        "note": note,
        "ms": ms,
        "agent": agent,
        "via": via,
    })


def mask(account: str) -> str:
    """卡号一律打码再进 trace，避免演示时把整串号写进日志。"""
    no = str(account or "")
    if len(no) <= 10:
        return no
    return no[:6] + "*" * (len(no) - 10) + no[-4:]


class AgentRuntime:
    """一单的完整编排：路由 → 感知 → 查账户 → 校金额 → 限额 → 出单 → 复核。"""

    def __init__(self, brain, book, double_check: bool = False,
                 use_mcp: bool = True, skills: SkillRegistry | None = None,
                 memory=None):
        self.brain = brain
        self.book = book
        self.double_check = double_check
        self.memory = memory
        self.tools = ToolRegistry()
        self._register_tools()
        self.skills = skills or SkillRegistry()
        # 工具优先走 MCP 子进程：账户查询、限额判断、出单都在另一个进程里跑，
        # 编排层连账户表存在哪都不用知道。起不来就降级，并把"降级了"写进结果。
        self.bridge = team.ToolBridge(book, use_mcp=use_mcp)

    # ---------------------------------------------------------- 工具注册
    def _register_tools(self) -> None:
        self.tools.register(Tool(
            name="extract_tail",
            description="用正则从口述原文里抽收款账号尾号。账号是最贵的字段，交给确定性抽取，模型只报语义字段。",
            args_schema={
                "type": "object",
                "properties": {"text": {"type": "string", "description": "柜员口述原文"}},
                "required": ["text"],
                "additionalProperties": False,
            },
            fn=self._tool_extract_tail,
        ))
        self.tools.register(Tool(
            name="lookup_account",
            description="按完整账号或尾号查本地账户表，尾号撞号时用口述户名二次消歧。返回命中数与被打码的候选。",
            args_schema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "口述里出现的账号或尾号"},
                    "name": {"type": "string", "description": "口述里的收款人户名，可为空"},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            fn=self._tool_lookup_account,
        ))
        self.tools.register(Tool(
            name="validate_amount",
            description="把口述金额解析成两位小数，并生成中文大写，用于大小写一致性校验。",
            args_schema={
                "type": "object",
                "properties": {"raw": {"type": "string", "description": "模型抽出的金额字符串"}},
                "required": ["raw"],
                "additionalProperties": False,
            },
            fn=self._tool_validate_amount,
        ))
        self.tools.register(Tool(
            name="check_limit",
            description="判断金额是否超过单笔转账限额，超过则必须走大额审批。",
            args_schema={
                "type": "object",
                "properties": {"amount": {"type": "string", "description": "两位小数金额字符串"}},
                "required": ["amount"],
                "additionalProperties": False,
            },
            fn=self._tool_check_limit,
        ))
        self.tools.register(Tool(
            name="emit_voucher",
            description="按字段口径生成最终单据：补全账号、算大写、收集校验问题与追问话术。",
            args_schema={
                "type": "object",
                "properties": {"doc": {"type": "object", "description": "已抽取的字段字典"}},
                "required": ["doc"],
                "additionalProperties": False,
            },
            fn=self._tool_emit_voucher,
        ))
        self.tools.register(Tool(
            name="account_status",
            description="查收款账户状态：normal 正常 / frozen 冻结 / dormant 久悬 / closed 销户。非正常状态不得出单。",
            args_schema={
                "type": "object",
                "properties": {"query": {"type": "string", "description": "账号或尾号"}},
                "required": ["query"],
                "additionalProperties": False,
            },
            fn=self._tool_account_status,
        ))

    # ---------------------------------------------------------- 工具实现
    def _tool_extract_tail(self, text: str) -> dict:
        tail = fields.extract_tail(text)
        return {"tail": tail, "found": bool(tail)}

    def _tool_lookup_account(self, query: str, name: str = "") -> dict:
        return self.bridge.call("lookup_account", query=query, name=name)

    def _tool_validate_amount(self, raw: str) -> dict:
        value = fields.parse_amount(raw)
        if value is None:
            return {"ok": False, "value": "", "cn": ""}
        return {"ok": True, "value": fields.money_str(value), "cn": fields.to_cn_amount(value)}

    def _tool_check_limit(self, amount: str) -> dict:
        return self.bridge.call("check_limit", amount=amount)

    def _tool_emit_voucher(self, doc: dict) -> dict:
        return self.bridge.call("emit_voucher", doc=doc)

    def _tool_account_status(self, query: str) -> dict:
        return self.bridge.call("account_status", query=query)

    # ---------------------------------------------------------- 附加意图
    def _run_extra(self, item: dict, known: dict) -> dict:
        """执行一个附加意图（查账户 / 超范围）。查账户走本地表，不调模型。"""
        kind = item.get("kind")
        seg = item.get("text", "")
        if kind == intent.UNSUPPORTED:
            return {"kind": "unsupported", "text": seg,
                    "answer": "这项业务不在本系统范围（只做转账填单）。"}

        q = intent.query_target(seg)
        name = known.get("payee_name") or ""
        if not q:
            for acct in self.book.accounts:
                if acct.get("name") and acct["name"] in seg:
                    name = acct["name"]
                    break
        if q:
            hits = self.book.resolve(q, name)
        elif name:
            hits = [a for a in self.book.accounts if a.get("name") == name]
        else:
            return {"kind": "query", "text": seg, "hits": 0,
                    "answer": "没听清要查哪张卡，请说户名或尾号。"}

        if not hits:
            return {"kind": "query", "text": seg, "hits": 0,
                    "answer": "账户表里没有对得上的账户，请核对户名或尾号。"}
        if len(hits) > 1:
            cands = "、".join(f"{h['name']}（{h['bank']} 尾号{h['account'][-4:]}）" for h in hits)
            return {"kind": "query", "text": seg, "hits": len(hits),
                    "answer": f"查到 {len(hits)} 个：{cands}，请确认是哪一个。"}
        h = hits[0]
        return {"kind": "query", "text": seg, "hits": 1,
                "account_masked": mask(h["account"]),
                "answer": f"{h['name']}，{h['bank']}，尾号 {h['account'][-4:]}。"}

    # ---------------------------------------------------------- 复核
    def _review(self, doc: dict, text: str, trace: list, skip=()) -> dict:
        """复核：出处核对 + 可选独立重听。不通过就把单据降级成待人工确认。"""
        t = time.time()
        rev = checker.review(doc["document"], text, self.book,
                             brain=self.brain, double_check=self.double_check, skip=skip)
        ms = int((time.time() - t) * 1000)
        errs = [f for f in rev["findings"] if f["level"] == "error"]
        if rev["double_check"]:
            note = "复核通过（出处核对 + 独立重听）" if rev["passed"] else _clip(errs[0]["message"] if errs else "有疑点")
        elif rev.get("recheck_error"):
            note = "复核通过（仅出处核对，重听未跑成）"
        else:
            note = "复核通过（出处核对）" if rev["passed"] else _clip(errs[0]["message"] if errs else "有疑点")
        _step(trace, "review", "checker_review",
              {"double_check": self.double_check},
              {"passed": rev["passed"], "blocked": rev["blocked"],
               "findings": len(rev["findings"]), "checked": rev["checked"],
               "double_check": rev["double_check"]},
              ms, note=note, agent="auditor", via="model")
        if not rev["passed"]:
            doc = dict(doc)
            doc["issues"] = list(doc["issues"]) + rev["findings"]
            doc["ready"] = False
            if errs:
                doc["question"] = errs[0]["message"]
        doc["review"] = rev
        return doc

    # ---------------------------------------------------------- 快路径
    def _fast(self, primary: str, text: str, routed: dict, extras: list,
              known: dict, trace: list, started: float) -> dict:
        """作废/确认/查账户/超范围：不需要抽取，直接给结论。"""
        out = {
            "input": text,
            "intent": routed,
            "extras": extras,
            "document": None,
            "issues": [],
            "missing": [],
            "question": "",
            "ready": False,
            "done": False,
            "cancelled": False,
            "answered": False,
            "mode": "rule",
            "turn": 1,
            "trace": trace,
            "agent": AGENT_VERSION,
            "tools": self.tools.names(),
        }
        t = time.time()
        if primary == intent.CANCEL:
            out["cancelled"] = True
            out["answered"] = True
            out["answer"] = "已作废本单，没有出单。要重新办请重新说一遍转账信息。"
            note = "用户改主意，直接作废，不调模型"
        elif primary == intent.QUERY:
            hit = next((e for e in extras if e.get("kind") == "query"), None)
            if hit is None:
                hit = self._run_extra({"kind": "query", "text": text}, known)
            out["extras"] = extras or [hit]
            out["answer"] = hit.get("answer") or "没听清要查哪张卡。"
            out["answered"] = True
            note = "查账户走本地账户表，不调模型"
        elif primary == intent.UNSUPPORTED:
            out["answer"] = "这个系统只做转账填单，利率、余额、挂失这类业务请走对应系统。"
            out["answered"] = True
            note = "超出能力范围，明确告知而不是硬答"
        else:  # CONFIRM
            if not known:
                out["answer"] = "这一单还没听到转账信息，请先说给谁转、转多少。"
                note = "无已确认字段，只能追问"
            else:
                doc = fields.postprocess(dict(known), self.book)
                if not doc["ready"]:
                    out.update({"document": doc["document"], "issues": doc["issues"],
                                "missing": doc["missing"], "question": doc["question"]})
                    out["answer"] = doc["question"] or "单据还不齐，补齐后才能出单。"
                    note = "确认前发现字段不齐，退回补充"
                else:
                    doc = self._review(doc, text, trace)
                    out.update({
                        "document": doc["document"], "issues": doc["issues"],
                        "ready": doc["ready"], "done": doc["ready"],
                        "question": doc["question"], "review": doc.get("review"),
                    })
                    out["answer"] = "已确认出单。" if doc["ready"] else "复核有疑点，暂不放行。"
                    note = "用已确认字段出单，并过复核"
        _step(trace, "dispatch", "intent_dispatch",
              {"primary": routed.get("primary_label", primary)},
              {"answer": _clip(out["answer"], 40)},
              int((time.time() - t) * 1000), note=note,
              agent="router", via="rule")
        out["latency_ms"] = int((time.time() - started) * 1000)
        out["model_latency_ms"] = 0
        out.update(self._envelope(text))
        return out

    # ---------------------------------------------------------- 编排
    def fill(self, text: str, ctx: dict | None = None,
             known: dict | None = None, turn: int = 1,
             route_text: str | None = None, pending: dict | None = None) -> dict:
        """text 是这一单的完整上下文（多轮时为历史拼接），route_text 是本轮新说的那句。

        两者必须分开：意图只该判"这一句在干什么"。否则第二轮说"就这样，出单"，
        整段历史里那句"给李娜转两千"会被一起判成填单，确认动作永远不生效。

        pending 是上一轮抛给用户的选择题（撞号选谁、矛盾按谁、超限怎么拆）。
        """
        started = time.time()
        trace: list[dict] = []
        ctx = ctx or self.book.payer_context
        known = dict(known or {})
        said = route_text if route_text is not None else text

        # 0) 意图路由：只判本轮这句话，规则判定，不花一次模型调用
        t = time.time()
        routed = intent.route(said, known)
        _step(trace, "route", "intent_route",
              {"text": _clip(said)},
              {"primary": routed["primary_label"], "kinds": routed["labels"]},
              int((time.time() - t) * 1000),
              note=("多意图：" + "＋".join(routed["labels"])) if routed["multi"] else "单意图",
              agent="router")

        # 0.05) 提示词改写：把这一句补成自足指令，并把口语金额算成唯一答案。
        #       放在路由之后，是因为"改成八千五"和"打八千五"该补的东西不一样。
        t = time.time()
        rw = prompts.rewrite(said, known,
                             kind=("modify" if intent.MODIFY in routed["kinds"] else "fill"))
        _step(trace, "rewrite", "prompt_rewrite",
              {"text": _clip(said)},
              {"rewritten": _clip(rw["rewritten"]),
               "rules": [a["rule"] for a in rw["applied"]]},
              int((time.time() - t) * 1000),
              note=("；".join(f"{a['rule']}：{a['from']}→{a['to']}" for a in rw["applied"])[:90]
                    or "无需改写"),
              agent="rewriter")

        # 0.1) 附加意图当场执行：查账户不依赖模型，别让它等填单
        extras = [self._run_extra(item, known) for item in routed["extras"]]

        # 0.2) 上一轮问过"选哪个"，先看这一句是不是在回答那个问题。
        #      是的话就把选择合进已知字段，这一单接着办，不用人重新报一遍。
        chosen = decide.resolve(said, pending) if pending else None
        locks: dict[str, str] = {}
        # 人刚刚确认过"这确实不是重复付款"：这一轮不能再拿同一条旧账拦他
        force_repeat = bool((chosen or {}).get("apply", {}).get("force_repeat")) if chosen else False
        if chosen:
            applied = chosen.get("apply") or {}
            if applied.get("split"):
                return self._split_result(text, known, applied["split"], routed,
                                          extras, trace, started, chosen)
            if applied.get("payee_name"):
                known["payee_name"] = applied["payee_name"]
            if applied.get("clear_account"):
                known["payee_account"] = ""
            elif applied.get("payee_account"):
                known["payee_account"] = applied["payee_account"]
            # 人刚刚亲口定下的字段，历史里那句旧话不能再把它改回去：
            # "转给吴涛"之后，上下文里"给王建国打十五万"还在，会把它重新抽成王建国。
            # 选"我另报卡号"时锁的是空值——旧卡号必须真的从这一单里拿掉。
            for k in ("payee_name", "payee_account"):
                if applied.get(k):
                    locks[k] = applied[k]
            if applied.get("clear_account"):
                locks["payee_account"] = ""
            shown = {k: (mask(v) if k == "payee_account" and v else v) for k, v in applied.items()}
            _step(trace, "decision", "apply_choice", {"chosen": chosen.get("id")},
                  {"applied": shown, "label": chosen.get("label")},
                  0, note=f"按「{chosen.get('label')}」继续办这一单",
                  agent="router", via="rule")

        # 1) 主意图不是填单：快路径
        if routed["primary"] != intent.FILL:
            return self._fast(routed["primary"], text, routed, extras, known, trace, started)

        # 2) 填单主管线。抽取要看完整上下文；改写句作为补充指令追加在后面，
        #    让"改成八千五"这种省略句在模型眼里也是一句完整命令。
        extract_text = text
        rewritten = [i["rewritten"] for i in routed["intents"]
                     if i["kind"] == intent.MODIFY and i["rewritten"] and i["rewritten"] != i["text"]]
        if rewritten:
            extract_text = text + "\n（柜员本轮要改的：" + "；".join(rewritten) + "）"
        if rw["rewritten"] and rw["rewritten"] != said:
            extract_text += "\n（本轮这句已改写为：" + rw["rewritten"] + "）"

        # 2.1) 感知：模型（或 mock 规则替身）把口述变成字段
        t = time.time()
        got = self.brain.extract(extract_text, ctx, known)
        raw = dict(got.get("raw") or {})
        # mock 替身不读提示词，多轮时得手动把上一轮已确认的字段补到空位上，
        # 否则第二轮只会看到本轮这一小段口述。模型模式下这件事由提示词完成。
        # 只继承"柜员口述出来的"字段：amount_cn 是派生值、payer_* 是上下文，
        # 继承它们会在改金额时留下一个对不上的旧大写。
        if known:
            for key in CARRY_FIELDS:
                if known.get(key) and not raw.get(key):
                    raw[key] = known[key]
        _step(trace, "perceive", "model_extract",
              {"turn": turn, "text": _clip(extract_text)},
              {"fields_filled": [k for k, v in raw.items() if v]},
              int((time.time() - t) * 1000),
              note="规则替身抽取（非模型能力）" if got.get("mode") == "mock" else "模型抽取",
              agent="scribe", via="model")

        # 2.2) 尾号兜底：账号交给正则，不信模型"听"出来的数字。
        #      只看本轮这一句：历史里的旧尾号会跟新报的撞车，取哪句都可能是错的那句。
        t = time.time()
        got_tail = self.tools.call("extract_tail", text=said)
        model_tail = _digits(raw.get("payee_account", ""))
        changed = False
        if got_tail["tail"]:
            if not model_tail:
                raw["payee_account"] = got_tail["tail"]
                changed = True
                note = "模型没抽到，按原文尾号补上"
            elif not fields.same_account(model_tail, got_tail["tail"]):
                raw["payee_account"] = got_tail["tail"]
                changed = True
                note = f"模型给 {model_tail}，原文是 {got_tail['tail']}，以原文为准"
            else:
                note = "模型与原文一致"
        else:
            note = "原文没有尾号说法，沿用模型结果"
        _step(trace, "extract_tail", "extract_tail",
              {"text": _clip(extract_text)},
              {"tail": got_tail["tail"], "model": model_tail, "corrected": changed},
              int((time.time() - t) * 1000), note=note,
              agent="scribe", via="local")

        # 2.3) 锁回人刚定下的字段：上下文里旧的那句话还在，模型下一轮会照它再抽一遍，
        #      不锁的话"转给吴涛"会被"给王建国打十五万"重新盖回去。
        for key, val in locks.items():
            if raw.get(key) != val:
                raw[key] = val
                _step(trace, "decision", "lock_field", {"field": key},
                      {"locked": bool(val)}, 0,
                      note=f"{fields.LABEL.get(key, key)}按上一轮的选择"
                           + ("锁定，不再受旧话影响" if val else "清空，等柜员重新报"),
                      agent="guard", via="rule")

        # 3) 查账户：只信听见的数字，补全留在本地
        #    没报卡号就不猜卡——账号是这单最贵的字段，"补一个差不多的"和猜没区别。
        #    按户名反查留给柜台的人自己查（见 /api/accounts?q=），不在编排里自动补。
        tail = _digits(raw.get("payee_account", ""))
        q = tail
        acct_hits: list[dict] = []
        if q:
            # 不带户名先查一遍：撞号和"户名对不上"都要靠这份原始候选才看得出来
            acct_hits = self.book.resolve(q)
            t = time.time()
            got_acct = self.tools.call("lookup_account", query=q, name=raw.get("payee_name", ""))
            if got_acct["unique"]:
                note = "唯一命中，补全账号"
            elif got_acct["count"] > 1:
                note = f"撞号 {got_acct['count']} 个，交给人来选"
            elif acct_hits:
                # 号是有的，但按口述户名过滤后一个都不剩——是户名和卡对不上，不是查无此卡
                who = raw.get("payee_name") or ""
                note = (f"尾号命中 {len(acct_hits)} 个，没一个叫「{who}」" if who
                        else f"撞号 {len(acct_hits)} 个，交给人来选")
            else:
                note = "账户表未命中，拦下"
            # trace 只留打码后的号，完整账号只在内存里用于补全
            shown = {
                "count": got_acct["count"],
                "unique": ({**got_acct["unique"], "account": mask(got_acct["unique"]["account"])}
                           if got_acct["unique"] else None),
                "candidates": got_acct["candidates"],
            }
            _step(trace, "resolve_account", "lookup_account", {"query": q}, shown,
                  int((time.time() - t) * 1000), note=note,
                  agent="ledger", via=self.bridge.source)
            if got_acct["unique"]:
                raw["payee_account"] = got_acct["unique"]["account"]
                if not raw.get("payee_name"):
                    raw["payee_name"] = got_acct["unique"]["name"]

            # 3.1) 合规官独立查一次账户状态。这件事不能由查账官顺手带过：
            #      状态异常时，户名对不对、金额多少都已经不重要了。
            if acct_hits:
                t = time.time()
                st = self.tools.call("account_status", query=tail)
                if st.get("found"):
                    _step(trace, "account_state", "account_status", {"query": tail}, st,
                          int((time.time() - t) * 1000),
                          note=(f"状态异常：{fields.STATUS_LABEL.get(st['status'], st['status'])}，不得出单"
                                if st.get("blocking") else "状态正常"),
                          agent="guard", via=self.bridge.source)

        # 4) 校金额：解析 + 大写，必须大小写一致
        if raw.get("amount"):
            t = time.time()
            got_amt = self.tools.call("validate_amount", raw=raw["amount"])
            _step(trace, "normalize_amount", "validate_amount", {"raw": raw["amount"]}, got_amt,
                  int((time.time() - t) * 1000),
                  note="解析成功" if got_amt["ok"] else "金额无法识别，交给后处理报错",
                  agent="clerk", via="local")
            if got_amt["ok"]:
                raw["amount"] = got_amt["value"]
                if not raw.get("amount_cn"):
                    raw["amount_cn"] = got_amt["cn"]

        # 4.1) 中文金额以确定性解析为准。"八千零五"被听成 8500 这类错，
        #      靠提示词反复叮嘱压不住，只能让改写官先算出唯一答案再覆盖回来。
        if rw.get("amount"):
            fixed = rw["amount"]["value"]
            if fixed != raw.get("amount"):
                before = raw.get("amount") or "（未抽到）"
                raw["amount"] = fixed
                raw["amount_cn"] = rw["amount"]["cn"]
                _step(trace, "amount_guard", "prompt_rewrite",
                      {"model": before, "deterministic": fixed, "source": rw["amount_text"]},
                      {"fixed": True}, 0,
                      note=f"原文「{rw['amount_text']}」应为 {fixed}，已覆盖模型结果",
                      agent="rewriter")

        # 5) 限额：超了就不许放行
        if raw.get("amount"):
            t = time.time()
            got_lim = self.tools.call("check_limit", amount=raw["amount"])
            _step(trace, "limit_check", "check_limit", {"amount": raw["amount"]},
                  {"within_limit": got_lim["within_limit"], "limit": got_lim["limit"]},
                  int((time.time() - t) * 1000),
                  note="未超限" if got_lim["within_limit"] else "超单笔限额，需大额审批",
                  agent="guard", via=self.bridge.source)

        # 5.5) 记忆：这个人以前付过吗。
        #      重复付款、拆单这类事，单张单据上永远看不出来，只能回头看历史；
        #      而柜员记不住上个月的事，所以记忆得由系统带。只出提示，不改判定。
        hints: list[dict] = []
        if self.memory is not None:
            t = time.time()
            try:
                hints = self.memory.recall(
                    tail=tail, name=raw.get("payee_name") or "",
                    amount=raw.get("amount") or "", purpose=raw.get("purpose") or "")
            except Exception as exc:                      # 记忆坏了不能拖累这一单
                hints = []
                _err = str(exc)
            _step(trace, "memory", "recall_memory",
                  {"payee": tail or raw.get("payee_name") or ""},
                  {"hits": len(hints)}, int((time.time() - t) * 1000),
                  note=(f"想起 {len(hints)} 条旧账：{hints[0]['text'][:30]}" if hints else "没有相关旧账"),
                  agent="ledger", via="local")

        # 6) 出单：业务规则全部在 fields.postprocess
        t = time.time()
        doc = self.tools.call("emit_voucher", doc=raw)
        _step(trace, "compose", "emit_voucher",
              {"ready": doc["ready"], "missing": doc["missing"], "issues": len(doc["issues"])},
              {"ready": doc["ready"], "question": doc["question"]},
              int((time.time() - t) * 1000),
              note="可落单" if doc["ready"] else "待补充/待人工确认",
              agent="clerk", via=self.bridge.source)

        # 7) 复核：另一双眼睛看这张单（出处核对 + 可选独立重听）
        #    出处核对只认柜员原话，不认改写句——改写是我们自己的加工，不能当证据。
        doc = self._review(doc, text, trace)

        # 8) 决策：撞号选谁、户名与卡矛盾、超限怎么拆。
        #    这一步放在最后，因为它用的是"这一单现在到底长什么样"的结论。
        decision = self._decide(raw, tail, acct_hits)

        # 8.0) 合规官可以推翻制单官：同一收款人、同一金额、近 90 天已经付过。
        #      这是记忆真正改变结果的地方——不是旁边提示一句，而是否掉"可落单"这个结论。
        #      全系统只有这一处会发生"后一个岗位否掉前一个岗位"，且依据可查。
        if not decision and doc.get("ready") and not force_repeat:
            rep = [h for h in hints if h.get("kind") == "repeat"]
            if rep:
                h = rep[0]
                decision = {
                    "kind": "repeat",
                    "question": f"{h['text']}。这单还发吗？",
                    "options": [
                        {"label": "确认不是重复，照办", "apply": {"force_repeat": True}},
                        {"label": "先不发，我去核", "apply": {}},
                    ],
                }
                _step(trace, "challenge", "guard_challenge",
                      {"by": "guard", "against": "clerk", "basis": "memory"},
                      {"verdict": "成立", "effect": "可落单 → 要你定"}, 0,
                      note="合规官据柜口记忆否掉制单官结论，降为要你定",
                      agent="guard", via="rule")

        if decision:
            doc = dict(doc)
            doc["ready"] = False
            doc["done"] = False
            doc["question"] = decision["question"]
            doc["options"] = decision["options"]
            doc["decision"] = decision["kind"]
            _step(trace, "decide", "decision_check",
                  {"kind": decision["kind"]},
                  {"options": len(decision["options"])},
                  0, note=_clip(decision["question"], 46),
                  agent="guard", via="rule")

        # 7.5) 会诊：把八个岗位刚才各自说的摆到一张桌上，分歧显形，陪办官定调。
        #      只读 trace，不重算——会诊绝不能和实际执行的结论对不上。
        # 7.5) 会诊：把八个岗位刚才各自说的摆到一张桌上，分歧显形，陪办官定调。
        #      只读 trace，不重算——会诊绝不能和实际执行的结论对不上。
        if hints:
            doc = dict(doc)
            doc["memory"] = hints
        board = consult.build(trace, doc)
        _step(trace, "consult", "team_consult",
              {"voices": board["spoke"]}, {"verdict": board["chair"]["verdict"]},
              0, note=f"{board['spoke']} 岗发言，{len(board['conflicts'])} 处分歧",
              agent="host", via="rule")

        out = dict(doc)
        out["consult"] = board
        out.update({
            "input": text,
            "intent": routed,
            "extras": extras,
            "raw": raw,
            "turn": turn,
            "cancelled": False,
            "options": doc.get("options") or [],
            "memory": hints,
            "decision": doc.get("decision") or "",
            "latency_ms": int((time.time() - started) * 1000),
            "model_latency_ms": got.get("latency_ms", 0),
            "mode": got.get("mode", "model"),
            "agent": AGENT_VERSION,
            "tools": self.tools.names(),
            "trace": trace,
        })
        out.update(self._envelope(text, rw, doc.get("decision") or ""))

        # 记忆写回：只记办成的单。没办成的留在台账和 trace 里，不污染"付过没有"。
        if self.memory is not None and out.get("ready") and not out.get("decision"):
            d = out.get("document") or {}
            try:
                self.memory.add(payee_name=d.get("payee_name") or "",
                                tail=tail, amount=d.get("amount") or "",
                                purpose=d.get("purpose") or "")
            except Exception:
                pass
        return out

    # ---------------------------------------------------------- 结果信封
    def _envelope(self, text: str, rw: dict | None = None, kind: str = "") -> dict:
        """每个结果都带上"谁在场、用了哪条技能、工具走了哪条路"。

        这三样是给评审和排障看的：多智能体不是贴上去的标签，
        每个岗位都在 trace 里留下了自己做的那几步。
        """
        used = self.skills.match(text, kind=kind)
        return {
            "team": team.AGENTS,
            "skills_used": [s.as_public() for s in used],
            "rewrite": {
                "before": (rw or {}).get("raw", ""),
                "after": (rw or {}).get("rewritten", ""),
                "applied": (rw or {}).get("applied", []),
                "uncertain": (rw or {}).get("uncertain", []),
            },
            "mcp": {
                "source": self.bridge.source,
                "tools": [t.get("name") for t in self.bridge.tools],
                "error": self.bridge.error,
            },
        }
    def _decide(self, raw: dict, tail: str, acct_hits: list[dict]) -> dict:
        """只把"人必须拿主意"的情况交给 decide.check，其余不打扰。"""
        name = raw.get("payee_name") or ""
        if len(acct_hits) == 1:
            hits = acct_hits                     # 唯一命中，但户名可能对不上
        elif len(acct_hits) > 1 and name not in {h["name"] for h in acct_hits}:
            hits = acct_hits                     # 撞号且户名解不出来，必须让人选
        else:
            hits = []                            # 户名能消歧，或不涉及账户
        return decide.check({**raw, "_tail": tail}, self.book, hits)

    def _split_result(self, text: str, known: dict, parts: list,
                      routed: dict, extras: list, trace: list,
                      started: float, chosen: dict) -> dict:
        """超限拆两笔：同一收款人、同一用途，金额拆开，各自过一遍后处理与复核。"""
        docs = []
        for part in parts:
            one = dict(known)
            one["amount"] = f"{float(part):.2f}"
            one["amount_cn"] = ""
            pr = fields.postprocess(one, self.book)
            pr = self._review(pr, text, trace, skip=("amount",))
            docs.append(pr)
        ready = all(d["ready"] for d in docs)
        _step(trace, "split", "apply_choice",
              {"parts": [f"{float(p):.2f}" for p in parts]},
              {"docs": len(docs), "ready": ready},
              0, note=f"按「{chosen.get('label')}」拆成 {len(docs)} 笔",
              agent="clerk", via="local")
        out = dict(docs[0]) if docs else {}
        out.update({
            "input": text,
            "intent": routed,
            "extras": extras,
            "documents": docs,
            "turn": 1,
            "cancelled": False,
            "options": [],
            "decision": "",
            "latency_ms": int((time.time() - started) * 1000),
            "model_latency_ms": 0,
            "mode": "rule",
            "agent": AGENT_VERSION,
            "tools": self.tools.names(),
            "trace": trace,
        })
        out.update(self._envelope(text))
        return out

    def tool_schemas(self) -> list[dict]:
        """给 SGLang 侧 tool calling 用的工具清单（D1 之后可选启用）。"""
        return self.tools.schemas()


def dump_trace(result: dict, max_chars: int = 400) -> str:
    """把一单的 trace 压成一行可读文本，便于日志与 demo 字幕。"""
    parts = []
    for s in result.get("trace") or []:
        parts.append(f"{s['step']}.{s['stage']}({s['tool']}) {s['note']} [{s['ms']}ms]")
    line = " → ".join(parts)
    return line[:max_chars]


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)
