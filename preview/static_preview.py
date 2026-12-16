"""Build the initial directory from rendered Django pages, without a script dependency."""

import base64
import re


def avatar(index):
    letter = "MLAJNSIELMAU"[index]
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="100" height="100">
        <rect width="100" height="100" fill="hsl({index * 137},52%,39%)"/>
        <text x="50" y="67" text-anchor="middle" fill="white" font-size="50" font-family="system-ui">{letter}</text>
    </svg>"""
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


def directory(pages):
    # Labels and radio inputs work even in an iframe that blocks scripts and navigation.
    tabs = {
        "/starter-packs/": "Community packs",
        "/starter-packs/?tab=your": "Your packs",
        "/python/": "Python developers",
        "/conferences/": "Conferences",
    }
    paths = [*tabs, "/python-sea/", *(path for path in pages if path.startswith("/s/"))]
    ids = {path: f"view-{i}" for i, path in enumerate(paths)}
    sections = []
    images = {f"/avatar/{i}": avatar(i) for i in range(12)}

    def link(match):
        target = ids.get(match[1])
        if target:
            return f'<label for="{target}"{match[2]}>{match[3]}</label>'
        return match[3]

    for path in paths:
        html = pages[path]["html"]
        main = re.search(r"<main\b.*?</main>", html, re.S)[0]
        main = re.sub(r"<(script|form|button|footer)\b.*?</\1>", "", main, flags=re.S)
        main = re.sub(r'<a\s+href="([^"]*)"([^>]*)>(.*?)</a>', link, main, flags=re.S)
        main = re.sub(r'\s(?:id|href|srcset)="[^"]*"', "", main)
        main = re.sub(
            r'<img\b[^>]*?src="([^"]*)"[^>]*>',
            lambda m: m[0].replace(m[1], images[m[1]]) if m[1] in images else "",
            main,
        )
        checked = "checked" if path == paths[0] else ""
        sections.append(f'<input type="radio" name="view" id="{ids[path]}" {checked}><div>{main}</div>')
    nav = "".join(f'<label for="{ids[path]}">{name}</label>' for path, name in tabs.items())
    return f"""<div id="directory" class="bg-gray-100 text-gray-900 dark:bg-gray-950 dark:text-white">
        <header><strong>FEDIDEVS</strong> · Signed in as Mira · Read-only preview<nav>{nav}</nav></header>
        {"".join(sections)}
    </div>"""
