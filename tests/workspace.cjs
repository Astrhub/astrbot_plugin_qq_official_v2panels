const assert = require("node:assert/strict");
const { chromium } = require("/opt/playwright-core");
const snapshot = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const phase = process.argv[3];

async function open() {
  const browser = await chromium.launch({executablePath: "/opt/chrome/chrome-headless-shell"});
  const page = await browser.newPage({ viewport: {width: 1080, height: 900} });
  page.setDefaultTimeout(7500);
  const errors = [];
  page.on("pageerror", err => errors.push(err.name));
  await page.goto(process.argv[2]);
  const frame = page.frameLocator("iframe");
  const at = id => frame.locator("#" + id);
  const status = text => at("status").filter({hasText: text}).waitFor();
  const checkWidth = async () => {
    assert(await frame.locator("html").evaluate(el => el.scrollWidth <= el.clientWidth));
  };
  await at("editor").waitFor();
  return {browser, page, errors, frame, at, status, checkWidth};
}

async function gate() {
  const {browser, page, errors, frame, at, status, checkWidth} = await open();
  try {
    assert.equal(await at("platform").inputValue(), "hook");
    assert.match(await at("publishGate").innerText(), /panel_writes/);
    assert(await at("approvePublish").isDisabled());
    assert(await at("publish").isDisabled());
    assert.equal(await at("platform").inputValue(), "hook");
    await page.route(/\/load$/, route => route.fulfill({
      status: 503, contentType: "application/json",
      body: JSON.stringify({status: "error", code: "unavailable", message: "目录读取失败"}),
    }));
    await at("scene").selectOption("c2c");
    await status("目录读取失败");
    assert.equal(await at("scene").inputValue(), "group");
    assert(await at("scene").isVisible() && await at("scene").isEnabled());
    await page.unroute(/\/load$/);
    await at("refresh").click();
    await frame.locator("#editor:enabled").waitFor();
    await frame.locator("summary").click();
    await at("file").setInputFiles({name:"export.json", mimeType:"application/json", buffer:Buffer.from(snapshot)});
    await at("approve").check();
    await at("import").click();
    await status("已导入四个场景");
    await frame.locator("summary").click();
    assert.match(await at("selected").innerText(), /\/sid/);
    await at("search").fill("/help");
    await at("choices").getByRole("button", {name: "添加"}).first().click();
    const selected = at("selected").locator("li");
    await selected.last().getByRole("button", {name: "上移"}).click();
    assert.equal(await selected.first().locator("strong").innerText(), "/help");
    await at("preview").click();
    await status("预览已生成");
    assert.deepEqual(await at("items").locator("strong").allTextContents(), ["/help", "/sid", "/v2menu"]);
    await selected.first().getByRole("button", {name: "移除"}).click();
    assert(await at("confirm").isDisabled());
    await at("scope").selectOption("specific");
    await at("preview").click();
    await status("请填写目标");
    assert.equal(await at("targets").getAttribute("aria-invalid"), "true");
    await at("targets").fill("001-hook");
    assert.equal(await at("targets").getAttribute("aria-invalid"), null);
    await at("preview").click();
    await status("预览已生成");
    assert.match(await at("items").innerText(), /\/v2menu/);
    assert(await at("save").isDisabled());
    await at("scene").selectOption("dm");
    await frame.getByText("继续编辑").click();
    await frame.locator("#editor:enabled").waitFor();
    assert.equal(await at("scene").inputValue(), "group");
    await at("search").fill("s");
    await at("platform").evaluate(el => el.ownerDocument.defaultView.scrollTo(0, 0));
    await checkWidth();
    await page.screenshot({path:"/results/desktop.png"});
    await page.setViewportSize({width:390, height:900});
    await checkWidth();
    await page.evaluate(() => send({kind:"context", context:{isDark:true}}));
    await frame.locator('html[data-theme="dark"]').waitFor();
    await at("preview").evaluate(el => el.scrollIntoView({block:"center"}));
    await page.screenshot({path:"/results/mobile.png"});
    await at("scene").selectOption("c2c");
    await frame.getByText("放弃修改", {exact:true}).click();
    await status("已读取本地草稿");
    await at("mode").selectOption("menu");
    await at("preview").click();
    await status("预览已生成");
    await at("confirm").check();
    await at("save").click();
    await status("草稿已保存");
    await at("refresh").click();
    await status("已读取本地草稿");
    assert.equal(await at("mode").inputValue(), "menu");
    assert.match(await at("revision").innerText(), /2/);
    assert(await at("reserve").isDisabled());
    await at("approveScope").check();
    await at("reserve").click();
    await status("已在本地预留");
    assert(await at("release").isDisabled());
    await at("reconcile").click();
    await status("核对完成");
    assert.match(await at("observation").innerText(), /有 2 个面板，未接管/);
    await at("refresh").click();
    await status("已读取本地草稿");
    assert.match(await at("scopeState").innerText(), /本地预留：草稿版本 2/);
    assert.match(await at("observation").innerText(), /有 2 个面板/);
    assert.equal(await at("publish").innerText(), "创建 QQ 面板");
    assert.match(await at("publishGate").innerText(), /panel_writes/);
    assert(await at("publish").isDisabled());
    await at("reservation").evaluate(el => el.scrollIntoView({block:"center"}));
    await checkWidth();
    await page.screenshot({path:"/results/reservation-mobile.png"});
    await page.setViewportSize({width:1080, height:900});
    await page.evaluate(() => send({kind:"context", context:{isDark:false}}));
    await frame.locator('html:not([data-theme="dark"])').waitFor();
    await at("platform").evaluate(el => el.ownerDocument.defaultView.scrollTo(0, 0));
    await checkWidth();
    await page.screenshot({path:"/results/reservation-desktop.png"});
    await at("approveScope").check();
    await at("release").click();
    await status("已释放本地预留");
    assert.match(await at("scopeState").innerText(), /尚未预留/);
    assert.match(await at("revision").innerText(), /2/);
    assert.match(await at("publishGate").innerText(), /panel_writes/);
    assert(await at("publish").isDisabled());
    assert.deepEqual(errors, []);
    console.log("Chromium", browser.version(), "import, validation, discard/cancel, preview, confirm, save, reserve, check, release and the closed publish gate passed");
  } finally {
    await browser.close();
  }
}

async function publish() {
  const {browser, page, errors, frame, at, status, checkWidth} = await open();
  try {
    assert.equal(await at("platform").inputValue(), "hook");
    assert.equal(await at("scene").inputValue(), "group");
    await status("已读取本地草稿");
    assert.match(await at("scopeState").innerText(), /本地预留：草稿版本 2/);
    assert.match(await at("publishGate").innerText(), /发布条件已满足/);
    assert.equal(await at("publish").innerText(), "创建 QQ 面板");
    assert(await at("publish").isDisabled());
    await at("approvePublish").check();
    assert(await at("publish").isEnabled());
    await at("search").fill("/help");
    await at("choices").getByRole("button", {name: "添加"}).first().click();
    assert(await at("approvePublish").isDisabled());
    assert(await at("publish").isDisabled());
    await at("refresh").click();
    await frame.getByText("放弃修改", {exact:true}).click();
    await status("已读取本地草稿");
    assert(await at("approvePublish").isEnabled());
    await at("approvePublish").check();
    await at("publish").click();
    await frame.locator("#status.error").waitFor();
    assert.match(await at("status").innerText(), /草稿或预留已变更/);
    assert.equal(await at("approvePublish").isChecked(), false);
    assert(await at("publish").isDisabled());
    await page.route(/\/publish$/, async route => {
      await new Promise(resolve => setTimeout(resolve, 400));
      await route.continue();
    });
    await at("approvePublish").check();
    await at("publish").click();
    await status("正在发布到 QQ");
    assert.equal(await at("approvePublish").isChecked(), false);
    assert(await at("publish").isDisabled());
    await page.unroute(/\/publish$/);
    await status("发布结果未知");
    assert.match(await at("scopeState").innerText(), /操作结果未知/);
    assert.match(await at("operation").innerText(), /操作 ID：/);
    assert(await at("publish").isDisabled());
    assert(await at("approvePublish").isDisabled());
    await at("reconcile").click();
    await status("核对完成");
    assert.match(await at("scopeState").innerText(), /操作结果未知/);
    await at("publishBox").evaluate(el => el.scrollIntoView({block:"center"}));
    await checkWidth();
    await page.screenshot({path:"/results/publish-desktop.png"});
    await page.setViewportSize({width:390, height:900});
    await page.evaluate(() => send({kind:"context", context:{isDark:true}}));
    await frame.locator('html[data-theme="dark"]').waitFor();
    await at("publishBox").evaluate(el => el.scrollIntoView({block:"center"}));
    await checkWidth();
    await page.screenshot({path:"/results/publish-mobile.png"});
    assert.deepEqual(errors, []);
    console.log("Chromium", browser.version(), "open gate, separate publish confirmation, dirty reset, publish status and checks passed");
  } finally {
    await browser.close();
  }
}

(phase === "publish" ? publish() : gate()).catch(error => { console.error(error.message.replace(/eyJ[^ ]+/g,"[redacted]")); process.exitCode = 1; });
