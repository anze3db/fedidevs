const { readFileSync } = require("node:fs");
const { chromium, webkit } = require("playwright");
const { pathToFileURL } = require("node:url");
const assert = require("node:assert/strict");

(async () => {
    const engine = process.env.WEBKIT ? webkit : chromium;
    const browser = await engine.launch({executablePath: process.env.WEBKIT || process.env.CHROME});
    try {
        const page = await browser.newPage();
        page.setDefaultTimeout(4000);
        page.on("pageerror", console.error);
        await page.context().setOffline(true);
        await page.goto(pathToFileURL(process.argv[2]).href);
        const notice = page.locator("#notice");
        const content = page.locator("#page");
        const check = async text => {
            assert.match(await notice.innerText(), /Signed in as Mira/);
            assert.ok((await content.innerText()).includes(text), (await content.innerText()).slice(0,400));
        };
        try {
            await page.waitForFunction(() => !document.querySelector("#notice").textContent.startsWith("Starting"), null, {timeout:30000});
            await check("Python & Django");
            await page.click('[data-url="/python/"]');
            await check("Mira Chen");
            await page.click('[data-url="/conferences/"]');
            await check("Python by the Sea");
            await page.click('[data-url="/starter-packs/"]');
            await page.click('a[href="/starter-packs/create/"]');
            await page.fill("#title", "Offline test");
            await page.fill("#description", "Testing in Chromium");
            await page.click('form[method="post"] button[type="submit"]:visible');
            await page.click("input[hx-post]:visible");
            await check("1 account in your starter pack");
            await page.getByText("Review",{exact:true}).first().click();
            await page.getByText("Finish",{exact:true}).first().click();
            await check("Offline test");
            await page.click('[hx-post$="/publish"]:visible');
            await page.click('[data-url="/starter-packs/"]');
            await check("Offline test");
            console.log("Offline preview passed");

            // Model a viewer that permits scripts but refuses WebAssembly.
            const host = await browser.newPage({viewport: {width: 835, height: 1100}});
            await host.context().setOffline(true);
            await host.setContent('<iframe sandbox="allow-scripts" width="800" height="1000"></iframe>');
            const html = readFileSync(process.argv[2], "utf8");
            await host.locator("iframe").evaluate((frame, src) => {
                frame.srcdoc = src.replace(" 'wasm-unsafe-eval'", "");
            }, html);
            const frame = host.frameLocator("iframe");
            await frame.locator("#notice").filter({hasText:"Read-only preview"}).waitFor({timeout:10000});
            await frame.locator('a[href="/s/demo-0/"]').first().click();
            assert.match(await frame.locator("#page").innerText(), /Mira Chen/);
            await frame.locator('[data-url="/conferences/"]').click();
            await frame.locator('a[href="/python-sea/"]').first().click();
            assert.match(await frame.locator("#page").innerText(), /Python by the Sea/);
            console.log("Restricted viewer passed");

            await host.setContent('<iframe sandbox="" width="800" height="1000"></iframe>');
            await host.locator("iframe").evaluate((frame, src) => { frame.srcdoc = src; }, html);
            const directory = host.frameLocator("iframe").locator("#directory");
            await directory.getByText("Python & Django", {exact:true}).first().click();
            assert.match(await directory.innerText(), /Mira Chen/);
            await directory.getByText("Conferences", {exact:true}).click();
            assert.match(await directory.innerText(), /Python by the Sea/);
            await directory.getByText("Your packs", {exact:true}).click();
            assert.match(await directory.innerText(), /Python & Django/);
            console.log("Script-free viewer passed");

            const lite = readFileSync(process.argv[2].replace(/\.html$/, ".lite.html"), "utf8");
            assert.ok(!lite.includes("<script"));
            await host.locator("iframe").evaluate((frame, src) => { frame.srcdoc = src; }, lite);
            await directory.getByText("Python developers", {exact:true}).click();
            assert.match(await directory.innerText(), /Mira Chen/);
            console.log("Lite preview passed");

            if (process.argv.includes("--artifact")) {
                const artifact = readFileSync(process.argv[2].replace(/\.html$/, ".artifact.html"), "utf8");
                await host.setContent('<iframe sandbox="allow-scripts" width="800" height="1000"></iframe>');
                host.on("pageerror", console.error);
                await host.locator("iframe").evaluate((el, html) => { el.srcdoc = html; }, artifact);
                await frame.getByRole("button", {name: "Start Django"}).click();
                const status = frame.locator("#notice");
                await status.filter({hasText: /Django live|Read-only preview/}).waitFor({timeout:30000});
                assert.match(await status.innerText(), /Django live/);
                await frame.locator('a[href="/starter-packs/create/"]').click();
                await frame.locator("#title").fill("Artifact test");
                await frame.locator("#description").fill("Created inside a sandboxed frame");
                await frame.locator('form[method="post"] button[type="submit"]:visible').click();
                await frame.locator("input[hx-post]:visible").first().click();
                assert.match(await frame.locator("#page").innerText(), /1 account in your starter pack/);
                console.log("Interactive artifact passed");
            }
        } catch (error) {
            console.error((await notice.innerText()).slice(-800));
            throw error;
        }
    } finally { await browser.close(); }
})();
