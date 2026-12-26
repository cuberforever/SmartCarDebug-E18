// A standalone Edge panel and the Host's /#drive share a controller and
// status-only stream. A demo Host may serve drive.html directly for this test.
const assert = require("node:assert/strict");

module.exports = async function exerciseEdgePanel({browser, base, capture}) {
  assert.match(base,/^http:\/\/127\.0\.0\.1:\d+$/);
  const health = await (await fetch(base+"/api/v1/health")).json();
  assert(health.demo && ["edge","host"].includes(health.mode));
  const host = health.mode==="host";
  const entry = host ? "/drive.html" : "/";
  const page = await browser.newPage({viewport:{width:800,height:480},hasTouch:true,isMobile:true});
  page.setDefaultTimeout(6000);
  const requests=[], sockets=[], binary=[], errors=[], fires=[];
  const wait = state=>page.waitForSelector('#drive[data-state="'+state+'"]');
  const button = id=>page.locator("#drive-"+id);
  const shot = name=>capture((host?"host-panel-":"edge-panel-")+name,page);
  const fit = async () => {
    const metrics=await page.evaluate(()=>{
      function box(selector) {
        const el = document.querySelector(selector), rect = el.getBoundingClientRect();
        return [rect.x,rect.y,rect.width,rect.height].map(Math.round);
      }
      return {width:innerWidth,height:innerHeight, overflow:document.documentElement.scrollWidth-innerWidth, safety:box(".drive-safety"),
        arm:box("#drive-arm"), fire:box("#drive-fire"), feedback:box("#drive-feedback"), ack:box("#drive-ack")};
    });
    const {height,overflow,arm,fire,feedback,ack} = metrics;
    assert(overflow<=1 && arm[3]>=56 && fire[3]>=56,JSON.stringify(metrics));
    for (const box of [arm,fire,feedback,ack,metrics.safety]) assert(box[1]>=0 && box[1]+box[3]<=height+1,JSON.stringify(metrics));
  };
  try {
    if (!host) {
      for (const path of ["/","/index.html","/drive.html"]) {
        const document = await fetch(base+path);
        assert.equal(document.status,200);
        assert.match(document.headers.get("content-security-policy"),/self/);
        assert.match(await document.text(),/body data-page="drive" data-kiosk/);
      }
      for (const path of ["/workbench.js","/annotation-ai.js","/logs.html","/annotations.css"])
        assert.equal((await fetch(base+path)).status,404);
    }
    page.on("pageerror",error=>errors.push(error.message));
    page.on("console",message=>{
      if (/content security policy/i.test(message.text())) errors.push(message.text());
    });
    page.on("request",request=>requests.push([request.method(),new URL(request.url()).pathname]));
    page.on("websocket",socket=>{
      sockets.push(socket.url());
      socket.on("framereceived",frame=>{ if(typeof frame.payload!=="string") binary.push(frame.payload.length); });
    });
    await page.route("**/api/v1/triggers/fire",route=>{
      fires.push(route.request().postDataJSON());
      return route.fulfill({status:504,json:{detail:"演示超时"}});
    });
    await page.goto(base+entry);
    await wait("locked");
    assert.equal(await page.locator("nav,input,textarea,dialog,#drive-back,#live,#ai-open,.workspace,.topbar").count(),0);
    assert.equal(await page.locator("body[data-kiosk]").count(),1);
    assert.match(await button("link").textContent(),/模拟/);
    await fit();
    await shot("800x480");
    await page.tap("#drive-arm");
    await wait("armed");
    await page.evaluate(()=>window.dispatchEvent(new Event("offline")));
    await wait("blocked");
    assert(await button("fire").isDisabled());
    assert(await button("arm").isDisabled());
    await shot("offline");
    await page.tap("#drive-refresh");
    await wait("locked");
    await page.setViewportSize({width:480,height:320});
    await page.goto(base+entry+"#drive");
    await page.reload();
    await wait("locked");
    await fit();
    await page.tap("#drive-arm");
    await wait("armed");
    await fit();
    await shot("480x320");
    await page.tap("#drive-fire");
    await wait("unknown");
    assert.equal(fires.length,1);
    assert(await button("arm").isDisabled());
    assert(await button("fire").isDisabled());
    await shot("480x320-unknown");
    await fit();
    await page.tap("#drive-ack");
    await wait("locked");
    for (const [width,height] of [[375,720],[320,568]]) {
      await page.setViewportSize({width,height});
      await fit();
      await shot(width+"x"+height);
    }
    const allowed=new Set([entry,"/drive.css","/drive-entry.js","/triggers.js","/api/v1/triggers","/api/v1/triggers/arm","/api/v1/triggers/fire"]);
    assert.deepEqual(requests.filter(([,path])=>!allowed.has(path)),[]);
    assert(sockets.length>=2 && sockets.every(url=>url.endsWith("/events?status_only=1")));
    assert.deepEqual(binary,[]);
    assert.deepEqual(errors,[]);
    console.log("PASS standalone Edge panel "+entry+" and #drive, minimal resources, offline relock & lost reply, 800x480, 480x320, 375x720, 320x568");
  } catch(error) {
    await shot("failure");
    console.error("Edge panel error",requests,errors);
    throw error;
  } finally {
    await page.close();
  }
};
