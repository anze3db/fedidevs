# Fedidevs in one HTML file

Run from the repository root with the project's locked dependencies installed, Node, and system UTC zoneinfo (Linux or macOS).

```sh
uv sync --locked
npm install --prefix /tmp/fedipreview pyodide@314.0.8 playwright
.venv/bin/python preview/build.py /tmp/fedipreview/node_modules/pyodide /tmp/fedipreview/demo.html
/tmp/fedipreview/node_modules/.bin/playwright install chromium
NODE_PATH=/tmp/fedipreview/node_modules node preview/smoke.cjs /tmp/fedipreview/demo.html
```

Open the generated file directly in Chromium. The first load unpacks Python and Django on the main thread. The preview signs in as Mira and creates twelve synthetic accounts, six packs and a conference. Try creating a pack, selecting accounts, reviewing and publishing. Use Back in the demo bar. Reload to discard all changes.

The shell embeds Pyodide, the Python standard library, selected packages, Django code, templates, compiled CSS and images. The build adapts copies of the models and views for SQLite, skips service imports and disables Django's development-version Git probe. The locked Pyodide loader and source transformations are version-sensitive. Run the offline smoke test after upgrades.

Django's test client keeps the session and dispatches requests synchronously in memory. This bypasses normal network and CSRF handling. Never serve the preview runtime as a backend or include real data. The build does not read the site's settings, database, uploads or .env.

This prototype covers directory browsing and starter packs. PostgreSQL arrays and full-text queries use JSON and substring matching. The shell handles links, forms and selected HTMX actions, and skips page scripts. Charts, some menus, federation, OAuth, email delivery, background jobs and generated share images are outside the demo.

## Restricted viewers

Some HTML viewers allow JavaScript but block WebAssembly. In that case the demo stays in read-only mode with Django-rendered snapshots of the seeded directory, individual packs, developer lists and conferences. The first directory is plain HTML with CSS tabs, so it remains browsable even if scripts never run. The build also writes a smaller `demo.lite.html` containing only this read-only directory. The smoke test exercises both modes, including a sandboxed frame with WebAssembly disabled.

To retrieve the full standalone file from PR #264 without rebuilding, run the following with GitHub CLI and open the resulting file in a browser that allows WebAssembly.

```sh
gh api repos/anze3db/fedidevs/pulls/264/artifacts/1 --jq .artifact.body > Fedidevs.html
```

## GitHub Pages

Same-repository PRs automatically publish at `https://anze3db.github.io/fedidevs/pr-<number>/`. The build uses the PR merge commit. The publishing job copies only the generated HTML into the dedicated `gh-pages` branch, then deploys the entire branch through Pages (source set to GitHub Actions). Closing a PR removes its directory from the next deployment. Past versions remain in Git history.

These are public previews. All paths share an origin, so only trusted repository branches are eligible. Never include secrets or real user data. The build job has read-only repository access. The deployment job never executes the generated page.

## Click-to-start artifact

Append `--artifact` to both the build and smoke commands to generate and test `demo.artifact.html`. This experimental version keeps the rendered directory visible until the reviewer presses **Start Django**. It bundles the startup code in the click handler for viewers that insert HTML without running script elements. It still needs JavaScript and WebAssembly permission. Look for **Django live** before editing. All form data stays in the in-memory Django client.
