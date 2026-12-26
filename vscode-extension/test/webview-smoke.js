"use strict";

// Optional real-browser exercise for the Webview DOM. No editor, gateway,
// device, or external network access. Run with Playwright installed.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {chromium} = require("playwright");

const artifacts = process.argv[2] && path.resolve(process.argv[2]);
const asset = file => path.join(__dirname,"..","ui",file);
const deviceState = {
  scope:"host-1:car:session-1:index-1",revision:7,edge:12,groupsRevision:8,
  connected:true,online:true,bound:true,device:"一号车 · Linux",transportLabel:"远程车端",
  minimum:1,protocol:2,server:true,trusted:true,flash:true,
  annotationAvailable:true,annotationAIAvailable:true,annotationBuildId:"a".repeat(32),annotationIndexDigest:"d".repeat(64),
  status:{sample:"fresh",source:"remote",transport:"remote",mode:"host",age:26,index:"已绑定",
    build:"a".repeat(32),digest:"d".repeat(64),capabilities:["workbench","annotations","annotation_ai","triggers"]},
  plans:["弯道调试","直线加速","电机标定"],active:"弯道调试",legacyGroups:[],
  catalog:[],visibleGroups:["speed","steering"],
  groups:[
    {id:"speed",name:"速度控制",enabled:true,variables:{left:5,right:5},log_sites:["123:41"],log_enabled:true,log_period_ms:20},
    {id:"steering",name:"转向",enabled:true,variables:{angle:20},log_sites:[],log_enabled:false,log_period_ms:50}
  ],
  mcp:{enabled:true,configured:true,note:"VS Code 按需启动"},
  ledger:{supported:true,records:[{name:"kp",var_key:"kp",state:"last_confirmed",value:1.22,current_value:1.25}]},
  logGroups:[],sites:[
    {id:1,key:"123:41",name:"目标速度 %d",file:"control/speed.c",line:41,temp:true,listening:true,groups:[{name:"速度控制"}]},
    {id:2,key:"124:120",name:"回正误差 %f",file:"sensors/steering.cpp",line:120,temp:false,groups:[]}
  ],
  temporaryLog:{period_ms:100,alarm:false},
  rows:[
    {key:"left",name:"left_speed",value:123.25,annotation:{display_name:"左轮速度",unit:"cm/s"},file:"speed.c",persistent:5,groups:[{id:"speed",ms:5}]},
    {key:"right",name:"right_speed",value:124.4,annotation:{display_name:"右轮速度",unit:"cm/s"},file:"speed.c",persistent:5,groups:[{id:"speed",ms:5}]},
    {key:"angle",name:"servo.target_angle",value:-12.3,annotation:{display_name:"目标舵角",unit:"°"},file:"steering.cpp",persistent:20,groups:[{id:"steering",ms:20}]},
    {key:"kp",name:"controller.params.kp",value:1.25,file:"pid.c",temporary:10,writable:true,version:2,groups:[]}
  ]
};
for (const [i,name] of deviceState.plans.entries()) {
  const group = deviceState.groups[i % 2];
  const members = deviceState.rows.slice(i,i===1 ? 4 : 3).map(row=>({
    key:row.key,name:row.name,displayName:row.annotation?.display_name,period:20,
    groups:[{id:group.id,name:group.name,period:20,enabled:true}]
  }));
  deviceState.catalog.push({name,groups:[{...group,sites:group.log_sites}],members});
}

function themeCSS(light) {
  const vars = {
    "foreground":light?"#282c33":"#d6d8dc", "font-family":"'Segoe UI','Microsoft YaHei UI',sans-serif",
    "font-size":"13px","editor-font-size":"13px","editor-font-family":"Consolas, monospace",
    "descriptionForeground":light?"#565b65":"#a1abb6",
    "editor-background":light?"#ffffff":"#1e1f22","sideBar-background":light?"#f5f6f8":"#24262a",
    "sideBarSectionHeader-background":light?"#e6e8ed":"#2d3035","panel-border":light?"#d1d6df":"#3c4047",
    "focusBorder":"#3686ee","textLink-foreground":light?"#0d5bba":"#79b8ff","button-background":"#1564bc",
    "button-foreground":"#fff","button-hoverBackground":"#1959a9","list-hoverBackground":light?"#ebedf1":"#303439",
    "input-background":light?"#fff":"#30333a","input-foreground":light?"#222":"#ddd",
    "dropdown-background":light?"#fff":"#30333a","dropdown-foreground":light?"#222":"#ddd",
    "testing-iconPassed":light?"#177443":"#74c89a","errorForeground":light?"#ad222d":"#ff8585",
    "badge-background":light?"#d7dfed":"#464d5b","badge-foreground":light?"#183450":"#f6f7fa"
  };
  return ":root{"+Object.entries(vars).map(([k,v])=>"--vscode-"+k+":"+v).join(";")+"}";
}

async function main() {
  if (artifacts) fs.mkdirSync(artifacts,{recursive:true});
  const channel = process.env.SMARTCAR_BROWSER_CHANNEL || (process.platform==="win32"?"msedge":undefined);
  const browser = await chromium.launch({channel,headless:true});
  const errors = [];
  try {
    for (const [mode,width,height,light] of [["side",305,740,false],["monitor",1280,395,false],
         ["full",1024,800,true],["annotation-page",680,790,true]]) {
      const page = await browser.newPage({viewport:{width,height}});
      page.setDefaultTimeout(12000);
      page.on("pageerror",error=>errors.push(String(error)));
      await page.route("**/*",route=>route.abort());
      await page.setContent('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"></head><body class="'+mode+
        (light?' vscode-light':' vscode-dark')+'"><div id="notice" role="status"></div><main id="app" data-view="'+mode+'"></main></body></html>');
      await page.evaluate(()=>{
        let state={};
        window.sent=[];
        window.acquireVsCodeApi=()=>({
          getState:()=>state,setState:value=>{state=value;},postMessage:data=>window.sent.push(data)
        });
      });
      await page.addStyleTag({content:themeCSS(light)});
      await page.addStyleTag({path:asset("workbench.css")});
      if(mode==="annotation-page")await page.addStyleTag({path:asset("annotation-editor.css")});
      await page.addScriptTag({path:asset(mode==="annotation-page"?"annotation-editor.js":"controls.js")});
      await page.addScriptTag({path:asset("workbench.js")});
      const send = data=>page.evaluate(value=>window.dispatchEvent(new MessageEvent("message",{data:value})),data);
      const last = ()=>page.evaluate(()=>window.sent.at(-1));
      const capture = async name=>{if(artifacts)await page.screenshot({path:path.join(artifacts,name+".png"),timeout:30000});};
      const noOverflow = async name=>{
        const report=await page.evaluate(()=>{
          const nodes=[document.documentElement,...document.querySelectorAll(".monitor-pane,.watch-grid,.log-list,.connect,.managed,.annotation-grid")];
          return nodes.filter(el=>el.scrollWidth>el.clientWidth+1).map(el=>[el.className,el.scrollWidth,el.clientWidth]);
        });
        assert.deepEqual(report,[],name+" horizontal overflow: "+JSON.stringify(report));
      };
      const click = query=>page.getByText(query,{exact:true}).first().click();
      assert.equal((await last()).action,"ready");
      if(mode==="annotation-page") {
        await send({annotation:{ai:true,target:{build_id:"a".repeat(32)},variable:{name:"left_speed",type:"float",file:"speed.c",line:42}}});
        await send({annotation:{action:"ready",record:null}});
        const ai=page.getByText("AI 生成",{exact:true});
        assert(await ai.isEnabled());
        await click("AI 生成");
        assert.deepEqual(await last(),{action:"annotationGenerate",expected_revision:0});
        await send({annotation:{action:"annotationGenerate",record:{display_name:"左轮速度",description:"编码器得到的左轮线速度",unit:"cm/s",revision:7}}});
        assert(await ai.isDisabled());
        assert.equal(await page.locator("#display_name").inputValue(),"左轮速度");
        await page.locator("#display_name").fill("左轮速度（实测）");
        await send({annotation:{action:"annotationUpdate",record:{display_name:"后台生成",revision:8}}});
        assert.equal(await page.locator("#display_name").inputValue(),"左轮速度（实测）");
        await click("保存标注");
        assert.equal((await last()).expected_revision,7);
        await send({annotation:{action:"annotationSave",error:"冲突",code:"revision_mismatch",existing:{display_name:"线速度",revision:8}}});
        await click("复制本地内容");
        assert.equal((await last()).action,"annotationCopyDraft");
        await send({annotation:{copied:true}});
        await click("继续编辑本地内容");
        await capture("annotation");
        await click("保存标注");
        assert.equal((await last()).expected_revision,8);
        await noOverflow(mode);
      } else {
        await send({state:deviceState});
        await noOverflow(mode);
        await capture(mode);
        if(mode==="monitor"){
          await click("AI 批量标注");
          assert.equal((await last()).action,"annotationBatch");
          await click("AI 生成");
          assert.equal((await last()).target.var_key,"kp");
          await click("标注任务");
          assert.equal((await last()).action,"annotationJobs");
          const readOnly=page.getByLabel("允许 MCP 修改 RAM · left_speed",{exact:true});
          assert(await readOnly.isDisabled());
          assert.match(await readOnly.getAttribute("aria-description"),/只读变量/);
          const grant=page.getByLabel("允许 MCP 修改 RAM · controller.params.kp",{exact:true});
          assert(await grant.isEnabled());
          assert.match(await grant.getAttribute("aria-description"),/不会立即写入/);
          const input=page.getByLabel("写入 controller.params.kp",{exact:true});
          await input.fill("3.14");
          const changed=structuredClone(deviceState);
          changed.rows[0].value=99;
          changed.rows[3].version=3;
          changed.revision++;
          await send({state:changed});
          await send({state:{...changed,device:"一号车 · 设备名称有更新"}});
          assert.equal(await input.inputValue(),"3.14");
          assert(await input.evaluate(node=>node===document.activeElement));
          await input.press("Enter");
          const write = await last();
          assert.equal(write.action,"write");
          assert.equal(write.version,2);
          assert.equal(write.persist,false);
          await send({notice:"写入请求已取消"});await send({done:true});
          const search = page.getByRole("searchbox",{name:"筛选变量"});
          await search.fill("左轮 speed.c");
          assert.equal(await page.locator("[data-key]:visible").count(),1);
          await search.press("Escape");
          assert.equal(await page.locator("[data-key]:visible").count(),4);
          await page.locator("#monitor-watch").press("ArrowRight");
          await capture("logs");
          await noOverflow("logs");
          const rate=page.getByLabel("日志组周期");
          await rate.fill("0");
          assert(await page.getByText("应用本组设置",{exact:true}).isDisabled());
          await rate.fill("32");
          await send({state:{...changed,revision:99,groupsRevision:22}});
          await rate.press("Enter");
          assert.equal((await last()).period,32);
          assert.equal((await last()).groupsRevision,8);
          await send({done:true});
          await send({focus:"kp"});
          assert(await page.locator("#monitor-watch[aria-selected=true]").count());
          assert(await page.locator("[data-key=kp]").evaluate(node=>node.contains(document.activeElement)));
          await page.setViewportSize({width:360,height:680});
          await capture("monitor-narrow");
          await noOverflow("monitor-narrow");
        } else if (mode==="side") {
          const extra=page.getByLabel("手动追加 直线加速",{exact:true});
          assert(await extra.isEnabled());
          await extra.press("Space");
          assert.equal((await last()).action,"togglePlan");
          assert.equal((await last()).enabled,true);
          await send({done:true});
          await click("触屏控制");
          assert.equal((await last()).action,"openDrive");
          await send({done:true});
          await click("侧栏列表");
          for (const size of [240,275,320,395]) {
            await page.setViewportSize({width:size,height:760});
            await noOverflow(mode+" "+size);
          }
          await send({state:{...deviceState,registered:true,transportLabel:"远程车端 · Linux 程序",flash:false}});
          await page.locator("summary").first().click();
          assert.equal(await page.getByText("绑定索引",{exact:true}).count(),0);
          assert.equal(await page.getByText("导入 ELF / AXF",{exact:true}).count(),0);
          assert.equal(await page.getByText("Flash 保存记录",{exact:true}).count(),0);
          await noOverflow("registered");
          await capture("registered");
          await send({state:{...deviceState,connected:false,online:false,bound:false,device:"",scope:"empty",status:{},
            rows:[],groups:[],sites:[],catalog:[],plans:[],active:null,ledger:null}});
          assert.equal(await page.getByText("触屏控制",{exact:true}).count(),0);
          assert(await page.getByText("＋ 变量",{exact:true}).isDisabled());
          await capture("offline");
          await click("离线查看 ELF");
          assert.equal((await last()).action,"inspectArtifact");
        } else if(mode==="full") {
          await click("新建分组");
          assert(await page.getByLabel("分组名").isVisible());
          await page.getByLabel("分组名").fill("额外组");
          await page.getByLabel("分组名").press("Enter");
          assert.equal((await last()).action,"group");
          await send({done:true});
          await page.setViewportSize({width:420,height:800});
          await noOverflow("full-narrow");
        }
      }
      await page.close();
    }
    assert.deepEqual(errors,[]);
    console.log("Webviews: sidebar, monitor, plans, annotation and narrow screens passed");
  } finally {
    await browser.close();
    if(errors.length)console.error(errors);
  }
}
main().catch(error=>{console.error(error);process.exitCode=1;});
