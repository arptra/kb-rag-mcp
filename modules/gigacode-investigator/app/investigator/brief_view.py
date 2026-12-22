"""Readable Markdown and a self-contained printable HTML document."""

import re
from html import escape

CSS = """
:root{color-scheme:light;--ink:#182d33;--accent:#006b55;--line:#d8e1dc;--muted:#52696b}
*{box-sizing:border-box}body{margin:0;background:#eef3ef;color:var(--ink);font:17px/1.62 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:900px;margin:32px auto;background:#fff;padding:56px 7%;box-shadow:0 5px 30px #1438290b;border-top:6px solid var(--accent)}
header,.eyebrow{display:flex;justify-content:space-between;flex-wrap:wrap;gap:12px;align-items:baseline}
header{padding-bottom:22px;border-bottom:1px solid var(--line)}
header b,small,h3{font-size:12px;letter-spacing:.09em;font-weight:650;text-transform:uppercase;color:var(--accent)}
article{padding:32px 0;border-bottom:1px solid var(--line)}
h1,h2{font:normal 2.1em/1.16 Georgia,serif;letter-spacing:-.02em;margin:16px 0}
h2{font-size:1.5em;margin-top:34px}h3{margin:0 0 8px}
p{margin:0 0 .75em}aside{border-left:3px solid var(--accent);background:#eff8f4;padding:20px 24px;margin:24px 0}
aside p:last-child,li p:last-child{margin-bottom:0}.open{color:#905313}
a{color:var(--accent);text-underline-offset:3px}ol{padding:0;list-style:none;margin-bottom:26px}
li{display:grid;grid-template-columns:44px 1fr;gap:8px;padding:16px 0;border-top:1px solid var(--line)}
li span{color:var(--accent);font:normal 22px Georgia,serif}li a,footer,.terms{font-size:14px;color:var(--muted)}
footer{padding-top:20px}details{margin:15px 0}summary{cursor:pointer}blockquote{margin:10px 0;padding-left:16px;border-left:2px solid var(--line)}
main{overflow-wrap:anywhere}@media(max-width:650px){main{margin:0;padding:26px 5%}h1{font-size:1.8em}li{grid-template-columns:30px 1fr}}
@media print{body{background:white;font-size:11pt}main{box-shadow:none;margin:0;padding:0}li,aside,details{break-inside:avoid}h1,h2,h3{break-after:avoid}article+article{break-before:page}}
"""


def md(text):
    return re.sub(r"([\\_\[\]*~|#" + chr(96) + r"])", r"\\\1", escape(text, quote=False))


def render(case_id, sections):
    markdown = [f"# Разбор обращения · {md(case_id)}", ""]
    html = [
        '<!doctype html><html lang="ru"><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">",
        f"<title>Разбор обращения · {escape(case_id)}</title><style>{CSS}</style><body><main>",
        f"<header><b>Разбор обращения</b><span>{escape(case_id)}</span></header>",
    ]
    for s in sections:
        qid = s["question"]
        style = "" if s["confirmed"] else "open"
        markdown += [
            f"## {qid} · {md(s['title'])}",
            "",
            f"**{md(s['level'])}**",
            "",
            md(s["finding"]),
            "",
            "### Вывод",
            "",
            md(s["conclusion"]),
            "",
            "### Как это проверили",
            "",
        ]
        html += [
            f'<article><div class="eyebrow"><small>{qid}</small><small class="{style}">{escape(s["level"])}</small></div>',
            f"<h1>{escape(s['title'])}</h1><p>{escape(s['finding'])}</p>",
            f"<aside><h3>Вывод</h3><p>{escape(s['conclusion'])}</p></aside>",
        ]
        if s["steps"]:
            html.append("<h2>Как это проверили</h2><ol>")
            for n, step in enumerate(s["steps"], 1):
                ref = step["id"]
                line = " ".join(step[k] for k in ("why", "action", "inference"))
                link = f"evidence/{ref}.json"
                markdown.extend([f"{md(line)} [Проверка {n}]({link})", ""])
                html.append(
                    f'<li><span>{n:02d}</span><div>{escape(line)} <a href="{link}">Источник</a></div></li>'
                )
            html.append("</ol>")
        else:
            markdown += ["Успешных проверок нет.", ""]
            html.append("<p>Успешных проверок нет.</p>")
        if s.get("experiment_results"):
            markdown += ["### Результаты экспериментов", ""]
            html.append("<h2>Результаты экспериментов</h2>")
            for line in s["experiment_results"]:
                markdown += [md(line), ""]
                html.append(f"<p>{escape(line)}</p>")
            if s.get("required_fact"):
                line = "Необходимый факт · " + s["required_fact"]
                markdown += [f"**{md(line)}**", ""]
                html.append(f"<aside>{escape(line)}</aside>")
        markdown += ["### Что предлагаем", "", md(s["proposal"]), "", "### Термины из corp-kb", ""]
        html += [
            f"<h2>Что предлагаем</h2><p>{escape(s['proposal'])}</p>",
            '<div class="terms"><h3>Термины из corp-kb</h3>',
        ]
        grouped = {}
        for term in s["terms"]:
            grouped.setdefault(term["source"], []).append(term["name"])
        for key, names in grouped.items():
            doc = s["kb"][key]
            source = " · ".join(v for v in (doc["title"], doc["index"], doc["document"]) if v)
            label = ", ".join(names)
            markdown.extend([f"**{md(label)}** · {md(source)}", ""])
            html.append(
                f"<details><summary><b>{escape(label)}</b> · {escape(source)}</summary><blockquote>{escape(doc['excerpt'])}</blockquote></details>"
            )
        html.append("</div></article>")
    markdown += ["[Технический отчёт](report.md)", ""]
    html.append(
        '<footer><a href="report.md">Технический отчёт и журнал проверок</a></footer></main></body></html>'
    )
    return "\n".join(markdown), "\n".join(html)
