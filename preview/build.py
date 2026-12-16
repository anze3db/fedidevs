"""Build the standalone demo using the current environment and tracked app files."""

import ast
import base64
import gzip
import html
import io
import json
import re
import subprocess
import sys
import sysconfig
import tempfile
import zipfile
from pathlib import Path

from static_preview import directory

HERE = Path(__file__).parent
SITE = Path(sysconfig.get_path("purelib"))
RUNTIME = Path(sys.argv[1])
OUTPUT = Path(sys.argv[2])


def adapt(path, source):
    """Only modify the packaged copies. Keep service imports out of Wasm."""
    if path == "accounts/models.py":
        source = source.replace(
            "from django.contrib.postgres.indexes import GinIndex", "from django.db.models import Index as GinIndex"
        )
        source = source.replace(
            "from django.contrib.postgres.search import SearchVectorField",
            "from django.db.models import TextField as SearchVectorField",
        )
    if path == "mastodon_auth/models.py":
        source = source.replace(
            "from accounts.misskey_api import is_misskey_family", "def is_misskey_family(software): return False"
        )
    if path == "starter_packs/models.py":
        source = source.replace(
            "from django.contrib.postgres.fields import ArrayField",
            "def ArrayField(field, **kwargs): return models.JSONField(**kwargs)",
        )
    if path == "starter_packs/views.py":
        tree = ast.parse(source)
        tree.body = [
            node
            for node in tree.body
            if not isinstance(node, ast.ImportFrom)
            or (
                node.module.startswith(
                    (
                        "collections",
                        "django",
                        "accounts.models",
                        "mastodon_auth.models",
                        "starter_packs.models",
                        "stats.models",
                    )
                )
                and "postgres" not in node.module
            )
        ]
        source = ast.unparse(tree).split("@shared_task")[0]
        source = source.replace("languages__contains=[language]", """languages__icontains='"' + language + '"'""")
        source = re.sub(r"search=SearchQuery\((\w+), search_type='websearch'\)", r"search__icontains=\1", source)
        source += """
def crawlone(user):
    return Account.objects.filter(username_at_instance='@' + user).first()

def get_splash_image_signature(pack):
    return pack.splash_image_signature
"""
    if path == "fedidevs/urls.py":
        source = source.replace("from fedidevs import views as fedidevs_views", "import offline as fedidevs_views")
        source = source.replace("from mastodon_auth import views as mastodon_views", "import offline as mastodon_views")
        source = re.sub(r'    path\("__.*', "", source)
    return source


def bundle():
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as out:
        for package in ("django", "asgiref", "sqlparse", "django_cotton", "heroicons", "tailwind"):
            for file in sorted((SITE / package).rglob("*")):
                rel = file.relative_to(SITE)
                if (
                    file.is_file()
                    and file.suffix in {".py", ".html", ".zip", ".txt"}
                    and not {"static"} & set(rel.parts)
                ):
                    if str(rel) == "django/utils/version.py":
                        out.writestr(
                            str(rel),
                            file.read_text().replace("git_changeset = get_git_changeset()", "git_changeset = None"),
                        )
                    else:
                        out.write(file, rel)
        out.write("/usr/share/zoneinfo/UTC", "zones/UTC")
        for file in ("runtime.py", "offline.py"):
            out.write(HERE / file, file)
        tracked = subprocess.check_output(["git", "ls-files"], text=True).splitlines()  # noqa: S607
        for path in tracked:
            file = Path(path)
            if path == "fedidevs/urls.py" or re.fullmatch(
                r"(accounts|announcements|confs|mastodon_auth|posts|starter_packs|stats|theme)/(__init__.py|models.py|views.py|templates/.*\.html|templatetags/.*\.py)",
                path,
            ):
                if path != "mastodon_auth/views.py":
                    out.writestr(path, adapt(path, file.read_text()))
    return archive.getvalue()


def snapshots(app):
    """Render the same seeded views for frames where WebAssembly is unavailable."""
    with tempfile.TemporaryDirectory() as work:
        with zipfile.ZipFile(io.BytesIO(app)) as archive:
            archive.extractall(work)
        result = subprocess.check_output([sys.executable, "-S", "runtime.py"], cwd=work)
    return result


def encode(data):
    return base64.b64encode(data).decode()


def compressed(data):
    return encode(gzip.compress(data, mtime=0))


assets = {"/static/css/dist/styles.css": Path("theme/static/css/dist/styles.css").read_text()}
for file in [
    Path("static/logo.png"),
    *Path("static/languages").glob("*.png"),
    *Path("static/frameworks").glob("*.png"),
]:
    assets["/" + str(file)] = "data:image/png;base64," + encode(file.read_bytes())
app = bundle()
rendered = snapshots(app)
css = assets.pop("/static/css/dist/styles.css")
payload = {
    "app": encode(app),
    "snapshots": compressed(rendered),
    "assets": compressed(json.dumps(assets).encode()),
    "stdlib": encode((RUNTIME / "python_stdlib.zip").read_bytes()),
    "wasm": compressed((RUNTIME / "pyodide.asm.wasm").read_bytes()),
    "lock": json.loads((RUNTIME / "pyodide-lock.json").read_text()),
}
loader = (RUNTIME / "pyodide.mjs").read_text().split("export{")[0]
module = (RUNTIME / "pyodide.asm.mjs").read_text().split("export default _createPyodideModule;")[0]
shell = (HERE / "shell.html.in").read_text()
shell = shell.replace("/*CSS*/", css)
shell = shell.replace("<!--DIRECTORY-->", directory(json.loads(rendered)))
OUTPUT.with_suffix(".lite.html").write_text(shell.partition("<script>")[0] + "</body></html>\n")
shell = shell.replace("/*PYODIDE*/", loader + "\nconst loadPyodide = dt;\n" + module)
OUTPUT.write_text(shell.replace("/*DATA*/", json.dumps(payload)))

if "--artifact" in sys.argv[3:]:
    # Some viewers insert HTML fragments without running script elements. Bundle the
    # startup code as a user-initiated handler, with the data kept separate.
    page, scripts = shell.split("<script>\n", 1)
    app, runtime = scripts.split('</script>\n<script type="module">\n')
    runtime = runtime.split("</script>")[0].replace("import.meta.url", '"https://demo.invalid/"')
    app = app.replace("/*DATA*/", 'JSON.parse(document.getElementById("bundle").textContent)')
    handler = f"""
        // Inline handlers resolve document.URL before the browser URL constructor.
        const URL = window.URL;
        this.disabled = true;
        this.textContent = "Starting Django…";
        (() => {{
            {runtime}
        }})();
        {app}
    """
    button = f"""<button type="button" style="background:#244fc1;color:white;padding:10px 18px;border-radius:8px;cursor:pointer"
        onclick="{html.escape(handler)}">Start Django</button>"""
    page = page.replace("<header>", f"<header>{button} · ", 1)
    data = html.escape(json.dumps(payload), quote=False)
    OUTPUT.with_suffix(".artifact.html").write_text(page + f'<div hidden id="bundle">{data}</div></body></html>\n')
