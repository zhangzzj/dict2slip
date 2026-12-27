"""技能注册：把"遇到这种情况怎么办"写成可加载的技能文件。

为什么做成外部文件而不是写死在代码里：
- 柜面的处置办法是业务规则，会改。改规则不该改代码、更不该重训模型；
- 技能要能被界面展示出来，柜员得知道系统此刻在按哪一条办；
- 每个技能自己声明"由谁执行、要用哪些工具"，编排层照此派活，
  这样"多智能体协作"是规则驱动的，不是写死的流程图。

技能文件是 Markdown + 极简 front matter，刻意不用 YAML 库：
评审机器断网，少一个依赖就少一个起不来的理由。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_DIR = Path(__file__).resolve().parent / "skills"

_FM = re.compile(r"^---\s*\n(.*?)\n---\s*\n(.*)$", re.S)


@dataclass
class Skill:
    name: str
    title: str = ""
    agents: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    triggers: list[str] = field(default_factory=list)
    kind: str = ""
    default: bool = False
    body: str = ""
    path: str = ""

    def as_public(self) -> dict:
        return {
            "name": self.name,
            "title": self.title,
            "agents": list(self.agents),
            "tools": list(self.tools),
            "triggers": list(self.triggers),
            "kind": self.kind,
        }

    def section(self, title: str) -> str:
        """取技能正文里某一节的文字，用于拼话术。"""
        m = re.search(r"##\s*" + re.escape(title) + r"\s*\n(.*?)(?=\n##\s|\Z)", self.body, re.S)
        return (m.group(1).strip() if m else "")


def _split_list(v: str) -> list[str]:
    return [x.strip() for x in re.split(r"[,，、]", v or "") if x.strip()]


def parse_skill(path: Path) -> Skill | None:
    text = path.read_text(encoding="utf-8")
    m = _FM.match(text)
    if not m:
        return None
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    if not meta.get("name"):
        return None
    return Skill(
        name=meta["name"],
        title=meta.get("title", meta["name"]),
        agents=_split_list(meta.get("agents", "")),
        tools=_split_list(meta.get("tools", "")),
        triggers=_split_list(meta.get("triggers", "")),
        kind=meta.get("kind", ""),
        default=str(meta.get("default", "")).lower() in ("true", "1", "yes"),
        body=m.group(2).strip(),
        path=str(path),
    )


class SkillRegistry:
    def __init__(self, path: Path | None = None):
        self.path = Path(path or DEFAULT_DIR)
        self.skills: list[Skill] = []
        self.reload()

    def reload(self) -> None:
        self.skills = []
        if not self.path.is_dir():
            return
        for f in sorted(self.path.glob("*.md")):
            s = parse_skill(f)
            if s:
                self.skills.append(s)

    def get(self, name: str) -> Skill | None:
        return next((s for s in self.skills if s.name == name), None)

    def match(self, text: str = "", kind: str = "") -> list[Skill]:
        """按决策类型优先、关键词其次匹配。

        有 kind 的技能只认 kind：否则"尾号"这种词会在每一笔转账里命中，
        技能面板从头到尾全亮，等于没有。
        """
        hits: list[Skill] = []
        for s in self.skills:
            if s.kind:
                if kind and s.kind == kind:
                    hits.append(s)
                continue
            if text and any(t and t in text for t in s.triggers):
                hits.append(s)
        # 什么都没命中时，落回常规流程。界面上要能看出"这次没有特殊情形"，
        # 而不是技能面板一片空白让人以为是没接上。
        if not hits:
            hits = [s for s in self.skills if s.default]
        return hits

    def as_public(self) -> list[dict]:
        return [s.as_public() for s in self.skills]
