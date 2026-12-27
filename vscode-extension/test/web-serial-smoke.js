// Exercise the real picker with synthetic ports. Never ask the Host to scan
// or open hardware, even if this test is run on a machine with a car attached.
const assert = require("node:assert/strict");

module.exports = async function exerciseSerial({browser, base, capture}) {
  assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
  const read = async path => (await fetch(base + "/api/v1/" + path)).json();
  const health = await read("health");
  assert(health.demo && health.mode === "host");
  const snapshot = await read("workspace");
  const target = snapshot.devices.find(d=>d.device_id===snapshot.selected);
  const port = {name:"调试串口", port:"COM12", stable_id:"demo-port", transport:"spi", baud:42};
  const calls = [], errors = [];
  let capabilities = ["serial", "uart"], mode = "host", scanCount = 0;
  const budget = {transport:"uart",baud:921600,utilization:0.25,sample_bytes_per_second:12500,
    max_bytes_per_second:50000,sample_frames_per_second:160,max_frames_per_second:null};
  const page = await browser.newPage({viewport:{width:1280,height:800}});
  const node = id=>page.locator("#"+id);
  const open = async () => {
    await page.goto(base);
    await page.waitForSelector("#devices option:checked",{state:"attached"});
    if (!await node("setup").evaluate(el=>el.open)) await page.locator("#setup > summary").click();
    await page.waitForSelector("#setup .drawer");
  };
  const fits = async () => assert(await page.evaluate(()=>
    [document.documentElement,document.querySelector("#setup .drawer")].every(n=>n.scrollWidth<=n.clientWidth+1)));
  page.setDefaultTimeout(7000);
  try {
    page.on("pageerror",e=>errors.push(e.message));
    await page.addInitScript(()=>{window.WebSocket=class {static OPEN=1;readyState=0;send(){}};});
    await page.route("**/api/v1/**", route=>{
      const request = route.request();
      const path = new URL(request.url()).pathname;
      if (path.endsWith("/ports")) {scanCount++;return route.fulfill({json:[port]});}
      if (path.endsWith("/connect")) {
        assert.equal(request.method(),"POST");
        const command = request.postDataJSON();
        calls.push(command);
        Object.assign(target,{name:"测试 MCU",transport:command.transport||"serial",source_transport:command.transport||"serial",source:"local",
          link_stats:{rx_bytes_per_second:12340,tx_bytes_per_second:540,rx_frames_per_second:81,spi_slots_per_second:0},
          link_budget:command.transport==="uart"?{...budget,baud:command.baud}:null});
        snapshot.revision++;
        return route.fulfill({json:snapshot});
      }
      if (request.method()!=="GET") {errors.push("unexpected "+path); return route.abort();}
      if (path.endsWith("/health")) return route.fulfill({json:{...health,mode,capabilities}});
      if (path.endsWith("/workspace")) return route.fulfill({json:snapshot});
      return route.continue();
    });
    await open();
    await node("scan").click();
    await page.waitForSelector("#connect:enabled");
    assert.equal(await node("serial-mode").inputValue(),"usb_cdc");
    assert(await node("baud-field").isHidden());
    assert.match(await node("serial-hint").textContent(),/USB CDC.*旧版裸 v2.*不受串口波特率/);
    await node("connect").click();
    await page.waitForSelector("#connection:has-text('USB CDC')");
    assert.deepEqual(calls,[{stable_id:port.stable_id,port:port.port,transport:"usb_cdc"}]);
    if (!await node("setup").evaluate(el=>el.open)) await page.locator("#setup > summary").click();
    await node("serial-mode").selectOption("uart");
    assert.match(await node("serial-hint").textContent(),/8N1.*CRC-16\/CCITT-FALSE.*MCU 固件.*旧版裸 v2.*USB CDC/);
    await node("serial-baud").fill("115200.5");
    await node("connect").click();
    await page.waitForSelector("#baud-error:has-text('4000000')");
    assert.equal(calls.length,1);
    await node("serial-baud").fill("1300000");
    await node("connect").click();
    await page.waitForSelector("#link-budget:has-text('1300000')");
    assert.deepEqual(calls[1],{stable_id:port.stable_id,port:port.port,transport:"uart",baud:1300000});
    if (!await node("setup").evaluate(el=>el.open)) await page.locator("#setup > summary").click();
    assert(await node("baud-error").isHidden());
    assert.match(await node("connection").textContent(),/UART/);
    assert.match(await node("link-budget").textContent(),/8N1 · 采样余量 75%/);
    assert.match(await node("link-usage").textContent(),/12,500 \/ 50,000 B\/s · 160 帧\/s/);
    await fits();
    assert.match(await node("link-measured").textContent(),/接收 12.34 kB\/s · 发送 540 B\/s · 接收 81 帧\/s/);
    assert.doesNotMatch(await node("link-measured").textContent(),/SPI/);
    target.link_stats.rx_bytes_per_second=12800;
    await node("refresh-link").click();
    await page.waitForSelector("#link-measured:has-text('12.8 kB/s')");
    await capture("serial-uart",page);
    await page.setViewportSize({width:375,height:780});
    await fits();
    await capture("serial-phone",page);
    await node("serial-mode").selectOption("usb_cdc");
    assert(await node("baud-field").isHidden());
    capabilities=["serial"];
    await open();
    assert(await node("uart-option").evaluate(el=>el.disabled));
    assert.match(await node("serial-hint").textContent(),/USB CDC.*旧版裸 v2.*更新网关/);
    await node("scan").click();
    await node("connect").click();
    await page.waitForSelector("#connection:has-text('串口')");
    assert.deepEqual(calls[2],{stable_id:port.stable_id,port:port.port});
    Object.assign(target,{transport:"remote",source_transport:"spi",source:"remote",
      link_stats:{...target.link_stats,spi_slots_per_second:1600},
      link_budget:{...budget,transport:"spi",baud:undefined,speed_hz:8000000,poll_us:500,max_frames_per_second:640}});
    capabilities=["serial","uart"];
    await open();
    assert.match(await node("connection").textContent(),/远程 SPI/);
    assert.match(await node("link-measured").textContent(),/SPI 1600 次\/s/);
    assert.match(await node("link-budget").textContent(),/8 MHz · 轮询 500 µs/);
    assert.match(await node("link-usage").textContent(),/160 \/ 640 帧\/s/);
    assert(await node("scan").isVisible());
    assert(await node("edge-upload").isVisible());
    assert.equal(await page.locator("#serial-mode option[value=spi]").count(),0);
    await fits();
    await page.setViewportSize({width:1280,height:800});
    await capture("serial-remote-spi",page);
    mode="edge";
    for (const transport of ["spi","uart","usb_cdc"]) {
      capabilities=[transport];
      Object.assign(target,{transport,source:"local",source_transport:transport,online:false,link_budget:null});
      snapshot.managed={transport,paused:true};
      await open();
      assert(await node("recover-local").isVisible());
      assert.match(await node("serial-hint").textContent(),/TOML/);
      if(transport==="uart")assert.match(await node("serial-hint").textContent(),/CRC-16\/CCITT-FALSE/);
      for (const id of ["serial-picker","serial-method","baud-field","scan","connect","link-budget","link-traffic"])
        assert(await node(id).isHidden(),id);
      if(transport==="spi") await capture("serial-edge-spi",page);
    }
    assert.equal(calls.length,3);
    assert.equal(scanCount,2);
    assert.deepEqual(errors,[]);
    console.log("PASS serial picker, CDC backward compatibility, UART 8N1, SPI/Edge fixed ports, budgets and mobile");
  } finally { await page.close(); }
};
