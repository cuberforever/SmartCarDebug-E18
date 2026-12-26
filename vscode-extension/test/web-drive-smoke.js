// The runner owns a private, loopback-only demo Host. Never target live devices.
const assert = require("node:assert/strict");

module.exports = async function exerciseDrive({browser, base, page, capture}) {
  const health = await (await fetch(base + "/api/v1/health")).json();
  assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
  assert(health.demo && health.mode === "host");
  const status = await (await fetch(base + "/api/v1/triggers")).json();
  assert.equal(status.demo, true);
  assert.equal(status.enabled, true, status.reason);

  const fires = [], arms = [], bearer = [];
  const inspect = request => {
    if (!request.url().includes("/api/v1/triggers")) return;
    if (request.headers().authorization) bearer.push(request.url());
    if (request.method() !== "POST") return;
    (request.url().endsWith("/arm") ? arms : fires).push(request.postDataJSON());
  };
  const state = expected => page.waitForSelector('#drive[data-state="' + expected + '"]');
  const direct = await browser.newPage({viewport:{width:800,height:480},hasTouch:true});
  try {
    direct.setDefaultTimeout(7000);
    const resources = [], sockets = [], binary = [], snapshots = [];
    // Even when the operator paired an Edge in another view, kiosk requests
    // must use the local session and carry no bearer token.
    await direct.addInitScript(() => sessionStorage.setItem("smartcarPair", "demo-token-not-for-triggers"));
    direct.on("request", request => {
      if (request.url().includes("/api/v1/triggers") && request.headers().authorization) bearer.push(request.url());
    });
    direct.on("request", request => resources.push(request.url()));
    direct.on("websocket", socket => {
      sockets.push(socket.url());
      if (!socket.url().endsWith("/events?status_only=1")) return;
      socket.on("framereceived", ({payload}) => {
        if (typeof payload !== "string") binary.push(payload.length);
        else if (JSON.parse(payload).type === "snapshot") snapshots.push(true);
      });
    });
    await direct.goto(base + "/#drive");
    await direct.waitForSelector('#drive[data-state="locked"]');
    assert(sockets.some(url => url.endsWith("/events?status_only=1")));
    const fits = () => direct.evaluate(() => {
      const heading = document.querySelector("#drive").getBoundingClientRect();
      return heading.top === 0 && document.querySelector(".workspace").getBoundingClientRect().height === 0 &&
        document.querySelector("#drive-fire").getBoundingClientRect().bottom <= innerHeight;
    });
    assert(await fits(), "触屏直达页无需先滚过调试工作台");
    assert(!resources.some(url => /(?:workbench|logs|annotations|telemetry)\.js|api\/v1\/(?:indexes|annotations|logs)/.test(url)));
    await direct.tap("#drive-arm");
    await direct.waitForSelector('#drive[data-state="armed"]');
    await direct.evaluate(() => window.dispatchEvent(new Event("blur")));
    await direct.waitForSelector('#drive[data-state="locked"]');
    assert(await direct.locator("#drive-fire").isDisabled());
    await direct.tap("#drive-arm");
    await direct.waitForSelector('#drive[data-state="armed"]');
    await direct.reload();
    await direct.waitForSelector('#drive[data-state="locked"]');
    assert(await direct.locator("#drive-fire").isDisabled());
    assert(snapshots.length >= 2,"每次直达均需确认当前设备快照");
    assert.deepEqual(binary,[],"直达面板不能接收波形和图像");
    assert.deepEqual(bearer,[]);
    // The actual /fire command is intercepted before it can reach even the
    // disposable Host. Lose its response and check that review survives reload.
    await direct.route("**/api/v1/triggers/fire", r=>r.fulfill({status:504,json:{detail:"timeout"}}));
    await direct.tap("#drive-arm");
    await direct.waitForSelector('#drive[data-state="armed"]');
    await direct.tap("#drive-fire");
    await direct.waitForSelector('#drive[data-state="unknown"]');
    const reviewKey = "smartcar.ui.trigger-review.v1";
    const review = await direct.evaluate(key=>JSON.parse(sessionStorage.getItem(key)),reviewKey);
    assert.deepEqual(Object.keys(review).sort(),["command","device"]);
    assert(review.device.includes(status.device_id) && review.command.includes("发车"));
    await direct.reload();
    await direct.waitForSelector('#drive[data-state="unknown"]');
    assert(await fits());
    assert(await direct.locator("#drive-arm").isDisabled());
    assert(await direct.locator("#drive-fire").isDisabled());
    await direct.tap("#drive-back");
    await direct.waitForSelector("#symbols .symbol-row");
    assert(await direct.locator("#drive").isHidden());
    await direct.tap("#open-drive");
    await direct.waitForSelector('#drive[data-state="unknown"]');
    assert.match(await direct.locator("#drive-feedback").textContent(),/demo-a.*发车.*未知/);
    assert.equal(await direct.locator("#drive-fire-label").textContent(),"暂停发送");
    assert.equal(await direct.locator("#drive-arm-label").textContent(),"已锁定");
    await direct.locator("#drive-ack").evaluate(button=>button.click());
    assert(await direct.locator("#drive-arm").isDisabled());
    await direct.tap("#drive-ack");
    await direct.waitForSelector('#drive[data-state="locked"]');
    assert.equal(await direct.evaluate(key=>sessionStorage.getItem(key),reviewKey),null);
  } finally { await direct.close(); }
  page.on("request", inspect);
  await page.click("#open-drive");
  await state("locked");
  assert.equal(await page.locator("#drive-link").textContent(), "模拟设备");
  assert(await page.locator("#drive-fire").isDisabled());
  assert.equal(arms.length + fires.length, 0);
  await capture("drive-large");
  for (const [width, height] of [[1024,600], [800,480], [640,360], [480,800], [375,720], [320,568]]) {
    await page.setViewportSize({width, height});
    const bounds = await page.evaluate(() => {
      const arm = document.getElementById("drive-arm").getBoundingClientRect();
      const fire = document.getElementById("drive-fire").getBoundingClientRect();
      return {width: document.documentElement.scrollWidth, bottom: fire.bottom,
        height: document.documentElement.scrollHeight,
        overlap: Math.min(arm.right, fire.right) > Math.max(arm.left, fire.left) &&
          Math.min(arm.bottom, fire.bottom) > Math.max(arm.top, fire.top)};
    });
    assert(bounds.width <= width && !bounds.overlap, JSON.stringify({width, height, ...bounds}));
    if (width >= 640 || height >= 720) assert(bounds.bottom <= height, "发车按钮未完全显示 " + JSON.stringify(bounds));
    if ([375,800,640].includes(width)) await capture("drive-" + width);
  }
  await page.setViewportSize({width:800, height:480});
  await page.click("#drive-arm");
  await state("armed");
  await capture("drive-armed");
  await page.click("#drive-arm");
  await state("locked");
  assert.equal(fires.length, 0);
  await page.click("#drive-arm");
  await state("armed");
  await page.click("#drive-back");
  assert(await page.locator("#drive").isHidden());
  await page.goBack();
  await state("locked");
  assert(await page.locator("#drive-fire").isDisabled());
  await page.click("#drive-arm");
  await state("armed");
  // Use the actual command path against the disposable simulator only.
  await page.click("#drive-fire");
  await state("accepted");
  await capture("drive-accepted");
  assert.equal(fires.length, 1);
  assert.equal(arms.length, 3);
  assert.deepEqual(arms[0], {device_id: status.device_id, session_id: status.session_id, action_id: 1});
  assert.deepEqual(Object.keys(fires[0]).sort(), ["action_id", "device_id", "session_id", "ticket"]);
  assert(await page.locator("#drive-fire").isDisabled());
  assert.match(await page.locator("#drive-feedback").textContent(), /仅确认接收/);
  assert(!await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]).includes("ticket")));
  assert.equal(await page.evaluate(()=>sessionStorage.getItem("smartcar.ui.trigger-review.v1")),null);

  // A changed workspace cancels the ticket, even if the same page stays visible.
  await page.click("#drive-arm");
  await state("armed");
  const peer = await browser.newPage();
  try {
    await peer.goto(base);
    await peer.waitForSelector("#devices option[value=demo-b]", {state:"attached"});
    await peer.selectOption("#devices", "demo-b");
    await page.waitForFunction(() => document.getElementById("drive-id").textContent === "demo-b");
    await state("locked");
    assert(await page.locator("#drive-fire").isDisabled());
    await peer.selectOption("#devices", "demo-a");
    await page.waitForFunction(() => document.getElementById("drive-id").textContent === "demo-a");
    await state("locked");
  } finally { await peer.close(); }

  // Render untrusted gateway labels as text and consume the old ticket on selection.
  const custom = {...status, actions:[...status.actions, {id:7,label:"<b>灯光</b>"}]};
  await page.route("**/api/v1/triggers", route => route.fulfill({json:custom}));
  await page.click("#drive-refresh");
  await page.waitForSelector("#drive-actions:visible");
  await page.click("#drive-arm");
  await state("armed");
  await page.selectOption("#drive-action", "7");
  await state("locked");
  assert(await page.locator("#drive-fire").isDisabled());
  assert.equal(await page.locator("#drive-fire-label").textContent(),"模拟<b>灯光</b>");
  assert.equal(await page.locator("#drive-fire b").count(),0);
  assert.equal(fires.length,1);
  await page.selectOption("#drive-action", "1");
  await page.unroute("**/api/v1/triggers");
  await page.route("**/api/v1/triggers", route => route.fulfill({status:404, json:{detail:"Not Found"}}));
  await page.click("#drive-refresh");
  await state("blocked");
  assert.match(await page.locator("#drive-feedback").textContent(), /升级网关/);
  await page.unroute("**/api/v1/triggers");
  await page.click("#drive-refresh");
  await state("locked");
  await page.route("**/api/v1/triggers/fire", route => route.fulfill({status:504, json:{detail:"timeout"}}));
  await page.click("#drive-arm");
  await state("armed");
  await page.click("#drive-fire");
  await state("unknown");
  assert(await page.locator("#drive-arm").isDisabled());
  assert(await page.locator("#drive-fire").isDisabled());
  assert.match(await page.locator("#drive-feedback").textContent(), /结果未知/);
  await page.click("#drive-ack");
  await state("locked");
  await page.unroute("**/api/v1/triggers/fire");
  assert.equal(fires.length, 2);
  assert.equal(bearer.length, 0);
  page.off("request", inspect);
  await page.click("#drive-back");
  await page.setViewportSize({width:1500,height:920});
  console.log("PASS drive lifecycle, simulated command, lost acknowledgement and response sizes");
};
