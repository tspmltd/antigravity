# -*- coding: utf-8 -*-
"""Safe R/W for docs/research_backlog.md ## Queue section only.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
DEFAULT_BACKLOG = Path(__file__).resolve().parents[3] / "docs" / "research_backlog.md"
QUEUE_STATUSES = (
    "pending",
    "running",
    "pass_stage1",
    "fail",
    "pass_stage2",
    "rejected",
)

_QUEUE_LINE_RE = re.compile(
    r"^- id=`(?P<id>[^`]+)`\s*\|\s*status=`(?P<status>[^`]+)`\s*\|\s*"
    r"feat=`(?P<feat>[^`]*)`\s*\|\s*note=`(?P<note>[^`]*)`\s*$"
)


@dataclass
class QueueItem:
    id: str
    status: str
    feat: str = ""
    note: str = ""
    updated_jst: str = field(default_factory=lambda: datetime.now(JST).isoformat())

    def to_line(self) -> str:
        st = self.status if self.status in QUEUE_STATUSES else "pending"
        return (
            f"- id=`{self.id}` | status=`{st}` | feat=`{self.feat}` | note=`{self.note}`"
        )


def _split_sections(text: str) -> Dict[str, str]:
    """Split markdown into heading -> body (heading line excluded from body)."""
    lines = text.splitlines(keepends=True)
    sections: Dict[str, List[str]] = {"__preamble__": []}
    current = "__preamble__"
    for line in lines:
        if line.startswith("# ") or line.startswith("## "):
            current = line.strip()
            sections[current] = []
        else:
            sections.setdefault(current, []).append(line)
    return {k: "".join(v) for k, v in sections.items()}


def _rebuild(title: str, sections: Dict[str, str], order: List[str]) -> str:
    parts: List[str] = [title.rstrip() + "\n"]
    for h in order:
        body = sections.get(h, "")
        parts.append("\n" + h + "\n")
        if body and not body.startswith("\n"):
            parts.append(body if body.endswith("\n") else body + "\n")
        else:
            parts.append(body if body.endswith("\n") or body == "" else body + "\n")
    # preserve unknown trailing ## sections
    known = set(order) | {"__preamble__", title.strip()}
    for h, body in sections.items():
        if h in known or h == "__preamble__":
            continue
        if h.startswith("## "):
            parts.append("\n" + h + "\n")
            parts.append(body if body.endswith("\n") or body == "" else body + "\n")
    return "".join(parts)


def read_queue(backlog_path: Path = DEFAULT_BACKLOG) -> List[QueueItem]:
    if not backlog_path.exists():
        return []
    text = backlog_path.read_text(encoding="utf-8")
    sections = _split_sections(text)
    body = sections.get("## Queue", "")
    items: List[QueueItem] = []
    for line in body.splitlines():
        m = _QUEUE_LINE_RE.match(line.strip())
        if not m:
            continue
        items.append(
            QueueItem(
                id=m.group("id"),
                status=m.group("status"),
                feat=m.group("feat"),
                note=m.group("note"),
            )
        )
    return items


def upsert_queue_item(
    item: QueueItem,
    backlog_path: Path = DEFAULT_BACKLOG,
) -> None:
    """Insert or replace a Queue line by id. Does not touch ## Next / Frozen locks."""
    if item.status not in QUEUE_STATUSES:
        raise ValueError(f"Invalid queue status: {item.status}")
    if not backlog_path.exists():
        raise FileNotFoundError(backlog_path)

    text = backlog_path.read_text(encoding="utf-8")
    title = "# Research Backlog — Tape Feature Discovery Queue"
    if not text.lstrip().startswith("# Research Backlog"):
        # still allow write into Queue if file was redefined
        pass
    sections = _split_sections(text)
    if "## Queue" not in sections:
        sections["## Queue"] = "\n"

    items = {q.id: q for q in read_queue(backlog_path)}
    items[item.id] = item
    ordered = sorted(items.values(), key=lambda q: q.id)
    queue_body = "\n".join(q.to_line() for q in ordered) + "\n"
    sections["## Queue"] = "\n" + queue_body

    # Detect actual H1 title
    h1 = next((k for k in sections if k.startswith("# ") and not k.startswith("## ")), title)
    order = [
        "## Queue",
        "## Next",
        "## Frozen locks",
        "## Phase8 MakerOffset × Trail/TP15",
        "## Archived evolution nudges",
    ]
    # Keep existing section order preference
    existing_h2 = [k for k in sections if k.startswith("## ")]
    final_order: List[str] = []
    for h in order:
        if h in sections:
            final_order.append(h)
    for h in existing_h2:
        if h not in final_order:
            final_order.append(h)

    new_text = _rebuild(h1 if h1.startswith("# ") else title, sections, final_order)
    # stamp updated line near top if present
    if "Updated:" in new_text:
        new_text = re.sub(
            r"Updated:.*",
            f"Updated: {datetime.now(JST).isoformat()}",
            new_text,
            count=1,
        )
    backlog_path.write_text(new_text, encoding="utf-8")


def summarize_queue(backlog_path: Path = DEFAULT_BACKLOG) -> Dict[str, int]:
    counts = {s: 0 for s in QUEUE_STATUSES}
    for q in read_queue(backlog_path):
        if q.status in counts:
            counts[q.status] += 1
    counts["total"] = sum(counts[s] for s in QUEUE_STATUSES)
    return counts
