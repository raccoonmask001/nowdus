"""A small Markdown renderer for the docs pages: headings with ids, paragraphs, lists (one level of
nesting), code fences, tables, block quotes, rules, and inline code, bold, italics and links.
Every piece of text is escaped, so a doc cannot add HTML of its own."""

from __future__ import annotations

import html
import re

DOC_LINKS = {"agents.md": "/docs/agents", "miners.md": "/docs/miners", "validators.md": "/docs/validators"}


def slug(text: str) -> str:
    return re.sub(r"\s+", "-", re.sub(r"[^\w\s-]", "", text.replace("`", "").lower()).strip())


def _href(url: str) -> str:
    path, _, frag = url.partition("#")
    if path in DOC_LINKS:
        path = DOC_LINKS[path]
    url = path + ("#" + frag if frag else "")
    return url if re.match(r"^(https?://|/|#)", url) else ""  # a repository path is not served here: plain text


def inline(text: str) -> str:
    out = []
    for i, part in enumerate(re.split(r"(`[^`]*`)", text)):
        if i % 2:
            out.append(f"<code>{html.escape(part[1:-1])}</code>")
            continue
        s = html.escape(part, quote=False)

        def link(m: re.Match) -> str:
            href = _href(html.unescape(m.group(2)))
            label = m.group(1)
            return f'<a href="{html.escape(href)}">{label}</a>' if href else label
        s = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", link, s)
        s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", s)
        out.append(s)
    return "".join(out)


def _cells(line: str) -> list[str]:
    line = line.strip().removeprefix("|").removesuffix("|")
    cells, cur, code = [], "", False
    for ch in line:
        if ch == "`":
            code = not code
        if ch == "|" and not code:
            cells.append(cur.strip())
            cur = ""
        else:
            cur += ch
    return cells + [cur.strip()]


LIST = re.compile(r"^(\s*)([-*]|\d+\.)\s+(.*)$")


def render(md: str) -> tuple[str, list[tuple[int, str, str]]]:
    """The HTML of a Markdown text, and its headings (level, id, text) for a table of contents."""
    lines = md.split("\n")
    out: list[str] = []
    toc: list[tuple[int, str, str]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        if line.startswith("```"):
            lang = line[3:].strip()
            body = []
            i += 1
            while i < len(lines) and not lines[i].startswith("```"):
                body.append(lines[i])
                i += 1
            i += 1
            cls = f' class="lang-{html.escape(lang)}"' if lang else ""
            out.append(f"<pre><code{cls}>{html.escape(chr(10).join(body))}</code></pre>")
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            n, text = len(m.group(1)), m.group(2).strip()
            hid = slug(text)
            if n in (2, 3):
                toc.append((n, hid, text.replace("`", "")))
            out.append(f'<h{n} id="{hid}">{inline(text)}</h{n}>')
            i += 1
            continue
        if re.match(r"^\s*(-{3,}|\*{3,})\s*$", line):
            out.append("<hr>")
            i += 1
            continue
        if line.lstrip().startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|?[\s:|-]+\|?\s*$", lines[i + 1]) \
                and "-" in lines[i + 1]:
            head = _cells(line)
            i += 2
            rows = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                rows.append(_cells(lines[i]))
                i += 1
            th = "".join(f"<th>{inline(c)}</th>" for c in head)
            trs = "".join("<tr>" + "".join(f"<td>{inline(c)}</td>" for c in r) + "</tr>" for r in rows)
            out.append(f"<table><thead><tr>{th}</tr></thead><tbody>{trs}</tbody></table>")
            continue
        if line.startswith(">"):
            body = []
            while i < len(lines) and lines[i].startswith(">"):
                body.append(lines[i][1:].strip())
                i += 1
            out.append(f"<blockquote><p>{inline(' '.join(body))}</p></blockquote>")
            continue
        m = LIST.match(line)
        if m and not m.group(1):
            ordered = m.group(2)[0].isdigit()
            items: list[list] = []  # [text, [sub items]]
            while i < len(lines):
                cur = lines[i]
                lm = LIST.match(cur)
                if lm and not lm.group(1):
                    if lm.group(2)[0].isdigit() != ordered:
                        break
                    items.append([lm.group(3), []])
                elif lm and items:
                    items[-1][1].append(lm.group(3))
                elif cur.strip() and cur.startswith(" ") and items:
                    if items[-1][1]:
                        items[-1][1][-1] += " " + cur.strip()
                    else:
                        items[-1][0] += " " + cur.strip()
                else:
                    break
                i += 1
            tag = "ol" if ordered else "ul"
            lis = []
            for text, sub in items:
                inner = "".join(f"<li>{inline(s)}</li>" for s in sub)
                lis.append(f"<li>{inline(text)}{f'<ul>{inner}</ul>' if sub else ''}</li>")
            out.append(f"<{tag}>{''.join(lis)}</{tag}>")
            continue
        body = []
        while i < len(lines) and lines[i].strip() and not re.match(r"^(#{1,6}\s|```|>|\s*\|)", lines[i]) \
                and not (LIST.match(lines[i]) and not LIST.match(lines[i]).group(1)):
            body.append(lines[i].strip())
            i += 1
        if not body:  # a line no rule took: show it as text
            body.append(lines[i].strip())
            i += 1
        out.append(f"<p>{inline(' '.join(body))}</p>")
    return "\n".join(out), toc
