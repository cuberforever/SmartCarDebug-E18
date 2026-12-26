// Present a registered Linux catalog and a second, unrelated ELF to the real UI.
// The page is read-only. Intercept unexpected mutations before they reach the Host.
const assert = require("node:assert/strict");

module.exports = async function exerciseRegistration({browser, base, capture}) {
  assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
  const read = async path => (await fetch(base + "/api/v1/" + path)).json();
  assert.equal((await read("health")).demo, true);
  const workspace = await read("workspace");
  const target = workspace.devices.find(unit => unit.device_id === workspace.selected);
  const elf = await read("indexes/" + target.active_index);
  const catalog = {
    ...elf, source: "车控程序", arch: "EM_SMARTCAR", digest: "c".repeat(64),
    variables: elf.variables.map((variable, ordinal) => ({
      ...variable, address: (ordinal + 1) * 4, file: "vehicle.c",
    })),
  };
  Object.assign(target, {
    name: "Linux 车控", simulated: true, transport: "local_socket", param_flash: false,
    active_index: catalog.digest,
  });
  const page = await browser.newPage({viewport:{width:1024,height:700}, hasTouch:true});
  page.setDefaultTimeout(6000);
  const errors = [], writes = [], modelRequests = [];
  let showFullEdge = false;
  try {
    page.on("pageerror", error => errors.push(error.message));
    await page.addInitScript(() => {
      window.WebSocket = class { static OPEN = 1; readyState = 0; send() {} };
      window.open = (...args) => { window.legacyLink=args; };
    });
    await page.route("**/api/v1/**", route => {
      const request = route.request();
      if (request.method() !== "GET") {
        writes.push(request.url());
        return route.abort();
      }
      const path = new URL(request.url()).pathname;
      if (showFullEdge && path.endsWith("/health")) return route.fulfill({json:{...workspace,mode:"edge",demo:true}});
      if (showFullEdge && path.includes("/annotation-ai")) {modelRequests.push(path);return route.abort();}
      if (path.endsWith("/workspace")) return route.fulfill({json:workspace});
      if (path.endsWith("/indexes")) return route.fulfill({json:[catalog, elf]});
      if (path.endsWith("/indexes/" + catalog.digest)) return route.fulfill({json:catalog});
      return route.continue();
    });
    for (const remote of [false,true]) {
      if (remote) Object.assign(target, {source:"remote", transport:"remote", source_transport:"local_socket"});
      await page.goto(base);
      await page.waitForSelector('#symbols .symbol-row small:text("注册编号 1")');
      if (!remote) {
        await page.tap("#network summary");
        assert(await page.locator("#join-edge").isVisible());
        assert(await page.locator("#open-edge").isHidden());
        await page.tap("#legacy-edge summary");
        await page.fill("#edge-url","old-edge.invalid");
        await page.tap("#open-edge");
        assert.deepEqual(await page.evaluate(()=>window.legacyLink),["https://old-edge.invalid:8765","_blank","noopener,noreferrer"]);
        await page.tap("#network summary");
      }
      assert.match(await page.locator("#connection").textContent(), remote ? /远程 Linux/ : /Linux 本机/);
      await page.tap("#setup summary");
      await page.waitForSelector("#registration-help");
      assert.match(await page.locator("#index-state").textContent(), /车控程序注册/);
      assert(await page.locator("#file").isEnabled());
      for (const id of ["bind","edge-upload","upload-bind","import-index"]) {
        assert(await page.locator("#" + id).isHidden(), id + " should not replace the registered catalog");
      }
      if (!remote) await capture("linux-registration",page);
      await page.selectOption("#indexes",elf.digest);
      await page.waitForSelector('#symbols .symbol-row small:text("0x")');
      await page.waitForSelector("#return-to-registered");
      assert.match(await page.locator("#index-state").textContent(), /离线预览/);
      assert(await page.locator("#symbols .symbol-watch input").first().isDisabled());
      await page.tap("#return-to-registered");
      await page.waitForSelector('#symbols .symbol-row small:text("注册编号 1")');
      assert.equal(await page.locator("#indexes").inputValue(),catalog.digest);
    }
    showFullEdge = true;
    await page.goto(base);
    await page.waitForSelector('#title:has-text("Edge")');
    await page.tap("#ai-open");
    await page.waitForSelector('#ai-setup-title:has-text("电脑 Host")');
    assert(await page.locator("#ai-config-guide").isHidden());
    assert(await page.locator("#ai-start").isHidden());
    assert.deepEqual(modelRequests,[]);
    assert.deepEqual(writes,[]);
    assert.deepEqual(errors,[]);
    console.log("PASS local and paired Linux registered catalogs, offline ELF preview and return");
  } finally {
    await page.close();
  }
};
