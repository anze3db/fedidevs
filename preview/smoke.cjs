const { chromium } = require("playwright");
const { pathToFileURL } = require("node:url");
const assert = require("node:assert/strict");

(async () => {
    const browser = await chromium.launch({executablePath: process.env.CHROME});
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
        } catch (error) {
            console.error((await notice.innerText()).slice(-800));
            throw error;
        }
    } finally { await browser.close(); }
})();
