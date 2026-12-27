"""子智能体团队：把一单拆给八个岗位，各管一段，谁也不替谁签字。

为什么真拆，而不是给同一次调用贴八个标签：
- 听写官只负责听、复核官只负责查，两边不共享推理上下文 —— 这正是 maker-checker
  的本意。同一个上下文既写又查，等于自己给自己判卷；
- 合规官手里全是确定性工具（限额、账户状态），它说的每句话都能指到出处；
- 陪办官最后出场，把前面发现的"不能办"翻成客户听得懂的话，而不是甩一句报错。

每个岗位声明自己用什么引擎、能碰哪些工具、绑定哪些技能。编排层照声明派活，
界面照声明点亮。工具优先走 MCP 子进程，起不来就退回进程内直调，
并且把"降级了"写在结果里，不装作还在走协议。
"""

from __future__ import annotations

import threading

from .mcp_client import MCPClient
from .mcp_server import McpServer

# 引擎口径：规则=纯本地判断，模型=一次模型调用，MCP=通过工具协议执行
AGENTS = [
    {"id": "rewriter", "name": "改写官", "desc": "把口语补成自足指令，逐条留痕",
     "engine": "规则", "tools": []},
    {"id": "router", "name": "意图官", "desc": "切段、判意图、拆一句话里的多件事",
     "engine": "规则", "tools": []},
    {"id": "scribe", "name": "听写官", "desc": "把口述抽成字段，只报听到的",
     "engine": "模型", "tools": ["extract_tail"]},
    {"id": "ledger", "name": "查账官", "desc": "账号归属、撞号候选、账户状态",
     "engine": "MCP", "tools": ["lookup_account", "account_status"]},
    {"id": "guard", "name": "合规官", "desc": "限额、户名卡一致、状态异常，该拦就拦",
     "engine": "MCP", "tools": ["check_limit", "account_status"]},
    {"id": "clerk", "name": "制单官", "desc": "补全字段、算大写、出凭证",
     "engine": "MCP", "tools": ["emit_voucher"]},
    {"id": "auditor", "name": "复核官", "desc": "逐字段回原文核对，可选独立重听",
     "engine": "模型", "tools": []},
    {"id": "host", "name": "陪办官", "desc": "把结论翻成柜员能直接照着说的话",
     "engine": "技能", "tools": []},
]

AGENT_BY_ID = {a["id"]: a for a in AGENTS}


class ToolBridge:
    """工具桥：优先 MCP 子进程，不可用时退回进程内直调。

    降级必须显式暴露（source 字段），否则演示时说"走了 MCP"就是假话。
    """

    def __init__(self, book, use_mcp: bool = True, cmd: list[str] | None = None):
        self.book = book
        self.local = McpServer(book)
        self.client: MCPClient | None = None
        self.source = "local"
        self.error = ""
        self.tools: list[dict] = []
        # 一条 stdio 管道只能对答一次。批量压测是多线程并发进来的，
        # 不加锁会出现"甲发的问题收到乙的答案"，账目上这是绝对不能有的错。
        self._lock = threading.Lock()
        if not use_mcp:
            self.error = "MCP 已关闭（--no-mcp）"
            return
        try:
            c = MCPClient(cmd)
            c.initialize()
            self.tools = c.list_tools()
            self.client = c
            self.source = "mcp"
        except Exception as exc:  # noqa: BLE001 - 工具进程起不来不该让整场演示失败
            self.error = f"MCP 启动失败，已降级为进程内直调：{exc}"
            self.source = "local"

    def call(self, tool_name: str, **kwargs) -> dict:
        # 参数名用 tool_name：工具自己可能有名为 name 的入参（lookup_account）
        with self._lock:
            if self.client is not None:
                try:
                    return self.client.call_tool(tool_name, kwargs)
                except Exception as exc:  # noqa: BLE001
                    self.error = f"MCP 调用失败，已降级：{exc}"
                    self.source = "local"
                    dying = self.client
                    self.client = None
                    try:
                        dying.close()
                    except Exception:  # noqa: BLE001 - 关进程失败不影响结果
                        pass
            return self.local.call(tool_name, kwargs)

    def close(self) -> None:
        if self.client is not None:
            self.client.close()
            self.client = None
