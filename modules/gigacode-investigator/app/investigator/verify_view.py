"""Render the same scoped findings for a reader and for the Markdown archive."""

import re
from collections import Counter
from html import escape

from .brief_view import CSS, md

# Order the findings by the need for a correction. Keep the original claim IDs.
LABELS = {
    "contradicted": "Опровергнуто",
    "mixed": "Противоречие источников",
    "unknown": "Недостаточно данных",
    "supported": "Подтверждено",
}
STYLE = (
    CSS
    + """
.contradicted,.against{color:#a1342a}.mixed,.unknown{color:#88530b}.supported,.for{color:var(--accent)}
dl{display:grid;grid-template-columns:repeat(4,1fr);gap:16px;margin:26px 0}
dl div{border-top:3px solid;padding:10px 0}
dt{font-size:14px;line-height:1.3}dd{margin:8px 0 0;font:32px Georgia,serif}
aside{border-color:#b4711d;background:#fff6e8}
h2{font-size:1.35em;margin:12px 0 20px;line-height:1.35}
h3{margin-top:22px}aside h3{color:#88530b;margin-top:0}
figure{margin:16px 0;break-inside:avoid}
figcaption,footer,header span{font-size:14px;color:var(--muted)}
blockquote{white-space:pre-wrap;font-size:16px}
@media(max-width:700px){dl{grid-template-columns:repeat(2,1fr);gap:8px}}
@media print{article+article{break-before:auto}blockquote{font-size:10pt}dl{break-inside:avoid}}
"""
)


def inline(value):
    # Keep text from starting new Markdown blocks or breaking out of a quote.
    return md(" ".join(value.split()))


def render(data: dict) -> tuple[str, str]:
    claims = sorted(data["claims"], key=lambda c: tuple(LABELS).index(c["status"]))
    counts = Counter(c["status"] for c in claims)
    meta = " · ".join(filter(None, [data["target"], data["origin"], data["checked_at"]]))
    if not claims:
        summary = "Проверяемых утверждений не выделено. Оценить отчёт не удалось."
    else:
        summary = f"Подтверждено {counts['supported']} из {len(claims)}."
        if counts["contradicted"]:
            summary += " В первую очередь исправьте опровергнутые утверждения."
        elif counts["mixed"]:
            summary += " В первую очередь разберите расхождения между источниками."
        elif counts["unknown"]:
            summary += " Для части утверждений нужны дополнительные данные."
        summary += " Оценка относится только к выделенным утверждениям."

    markdown = ["# Проверка отчёта", inline(meta), summary, "| Результат | Число |\n| --- | ---: |"]
    html = [
        '<!doctype html><html lang="ru"><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">",
        f"<title>Проверка отчёта · {escape(data['target'])}</title><style>{STYLE}</style><body><main>",
        f"<header><b>Проверка фактов</b><span>{escape(meta)}</span></header>",
        f"<h1>Проверка отчёта</h1><p>{summary}</p><dl>",
    ]
    for key, label in LABELS.items():
        markdown[-1] += f"\n| {label} | {counts[key]} |"
        html.append(f'<div class="{key}"><dt>{label}</dt><dd>{counts[key]}</dd></div>')
    html.append("</dl>")
    if data["warnings"]:
        markdown.append("## Ограничения проверки")
        html.append("<aside><h3>Ограничения проверки</h3>")
        for warning in data["warnings"]:
            markdown.append(f"> {inline(warning)}")
            html.append(f"<p>{escape(warning)}</p>")
        html.append("</aside>")

    for c in claims:
        status = c["status"]
        label = LABELS[status]
        markdown.extend([f"## {inline(c['id'])} · {label}", f"> {inline(c['quote'])}"])
        html.extend(
            [
                f'<article><div class="eyebrow"><small>{escape(c["id"])}</small><small class="{status}">{label}</small></div>',
                f"<h2>«{escape(c['quote'])}»</h2>",
            ]
        )
        for field, heading in (
            ("challenge", "Что могло опровергнуть вывод"),
            ("reason", "Что удалось установить"),
        ):
            if c[field]:
                markdown.append(f"**{heading}**\n\n{inline(c[field])}")
                html.append(f"<h3>{heading}</h3><p>{escape(c[field])}</p>")
        for item in c["evidence"]:
            ref = item["id"]
            if not re.fullmatch(r"E[A-Za-z0-9_-]+", ref):
                raise ValueError("Некорректный идентификатор доказательства")
            link = f"evidence/{ref}.json"
            side = item["side"]
            caption = {"for": "В пользу утверждения", "against": "Против утверждения"}[side]
            source = " · ".join(filter(None, (item["source"], item["action"], item["version"])))
            markdown.extend(
                [
                    f"**{caption}** · {inline(source)} · [{ref}]({link})",
                    f"> {inline(item['quote'])}",
                ]
            )
            html.append(
                f'<figure><figcaption><b class="{side}">{caption}</b> · {escape(source)} · '
                f'<a href="{link}">{ref}</a></figcaption><blockquote>{escape(item["quote"])}</blockquote></figure>'
            )
        if c["next_step"]:
            markdown.extend(["**Что сделать дальше**", inline(c["next_step"])])
            html.append(f"<h3>Что сделать дальше</h3><p>{escape(c['next_step'])}</p>")
        html.append("</article>")

    fingerprint = f"Проверка {data['id']} · SHA-256 проверенного текста · {data['sha256']}"
    markdown.extend(["---", inline(fingerprint)])
    html.append(f"<footer>{escape(fingerprint)}</footer></main></body></html>")
    return "\n\n".join(markdown) + "\n", "\n".join(html)
