"""Discover and parse portable ``SKILL.md`` files without external YAML libraries."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


SKILL_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


@dataclass(frozen=True)
class SkillDefinition:
    """Parsed metadata and instructions from one ``skills/<id>/SKILL.md`` file."""

    id: str
    name: str
    description: str
    category: str
    mcp_tools: tuple[str, ...]
    guardrails: tuple[str, ...]
    steps: tuple[str, ...]
    body: str
    raw_markdown: str
    path: str

    def to_summary(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "category": self.category,
            "mcp_tools": list(self.mcp_tools),
            "guardrails": list(self.guardrails),
            "steps": list(self.steps),
            "resource_uri": f"lab://skills/{self.id}",
        }

    def to_detail(self) -> dict:
        out = self.to_summary()
        out["body"] = self.body
        out["raw_markdown"] = self.raw_markdown
        return out


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and (
        (value[0] == '"' and value[-1] == '"')
        or (value[0] == "'" and value[-1] == "'")
    ):
        inner = value[1:-1]
        if value[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
        return inner
    return value


def _parse_inline_list(raw: str) -> list[str]:
    inner = raw.strip()[1:-1].strip()
    if not inner:
        return []
    items: list[str] = []
    cur: list[str] = []
    quote: Optional[str] = None
    escaped = False
    for ch in inner:
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if ch == "\\" and quote == '"':
            escaped = True
            cur.append(ch)
            continue
        if ch in ('"', "'"):
            if quote is None:
                quote = ch
            elif quote == ch:
                quote = None
            cur.append(ch)
            continue
        if ch == "," and quote is None:
            token = _unquote("".join(cur))
            if token:
                items.append(token)
            cur = []
            continue
        cur.append(ch)
    tail = _unquote("".join(cur))
    if tail:
        items.append(tail)
    return items


def parse_frontmatter(markdown: str) -> tuple[dict, str]:
    """Parse simple YAML frontmatter (scalars and string lists) using stdlib only."""
    normalized = markdown.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return {}, normalized.strip()
    end_idx = normalized.find("\n---\n", 4)
    if end_idx == -1:
        if normalized.endswith("\n---"):
            end_idx = len(normalized) - 4
            body = ""
        else:
            return {}, normalized.strip()
    else:
        body = normalized[end_idx + 5 :].strip()

    fm_lines = normalized[4:end_idx].splitlines()
    meta: dict[str, object] = {}
    current_list_key: Optional[str] = None

    for raw_line in fm_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if raw_line.startswith((" ", "\t")) and stripped.startswith("- "):
            if current_list_key is not None:
                lst = meta.setdefault(current_list_key, [])
                if isinstance(lst, list):
                    lst.append(_unquote(stripped[2:]))
            continue
        if ":" not in raw_line:
            current_list_key = None
            continue
        key, _, rest = raw_line.partition(":")
        key = key.strip()
        val = rest.strip()
        if not key:
            current_list_key = None
            continue
        if val == "":
            meta[key] = []
            current_list_key = key
        elif val.startswith("[") and val.endswith("]"):
            meta[key] = _parse_inline_list(val)
            current_list_key = None
        else:
            meta[key] = _unquote(val)
            current_list_key = None
    return meta, body


def resolve_skills_dir(explicit: Optional[str | Path] = None) -> Path:
    """Find the skills directory from explicit arg, env var, repo root, or /app/skills."""
    if explicit is not None:
        return Path(explicit)
    env_dir = os.environ.get("LAB_SKILLS_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    candidates = [
        Path(__file__).resolve().parents[3] / "skills",
        Path("/app/skills"),
        Path.cwd() / "skills",
    ]
    for cand in candidates:
        if cand.is_dir():
            return cand
    return candidates[0]


class SkillRegistry:
    """Loads and serves Skills over MCP definitions from ``skills/*/SKILL.md``."""

    def __init__(self, skills_dir: Optional[str | Path] = None) -> None:
        self.skills_dir = resolve_skills_dir(skills_dir)

    def _load_all(self) -> dict[str, SkillDefinition]:
        if not self.skills_dir.is_dir():
            return {}
        skills: dict[str, SkillDefinition] = {}
        for child in sorted(self.skills_dir.iterdir()):
            if not child.is_dir():
                continue
            skill_file = child / "SKILL.md"
            if not skill_file.is_file():
                continue
            raw = skill_file.read_text(encoding="utf-8")
            meta, body = parse_frontmatter(raw)
            sid = str(meta.get("id") or child.name).strip()
            if not SKILL_ID_PATTERN.fullmatch(sid):
                continue
            name = str(meta.get("name") or sid).strip()
            description = str(meta.get("description") or "").strip()
            category = str(meta.get("category") or "workflow").strip()
            mcp_tools = tuple(str(x) for x in (meta.get("mcp_tools") or []) if str(x).strip())
            guardrails = tuple(str(x) for x in (meta.get("guardrails") or []) if str(x).strip())
            steps = tuple(str(x) for x in (meta.get("steps") or []) if str(x).strip())
            skills[sid] = SkillDefinition(
                id=sid,
                name=name,
                description=description,
                category=category,
                mcp_tools=mcp_tools,
                guardrails=guardrails,
                steps=steps,
                body=body,
                raw_markdown=raw,
                path=str(skill_file),
            )
        return skills

    def list_skills(self, category: Optional[str] = None) -> list[SkillDefinition]:
        items = list(self._load_all().values())
        if category:
            cat = category.strip().lower()
            items = [s for s in items if s.category.lower() == cat]
        return items

    def get_skill(self, skill_id: str) -> Optional[SkillDefinition]:
        sid = (skill_id or "").strip()
        if not SKILL_ID_PATTERN.fullmatch(sid):
            return None
        return self._load_all().get(sid)
