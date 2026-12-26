// Exercise the actual page with the same two counter sources returned by an Edge:
// 0 directly recorded gaps, but 15 inferred ranges containing 23 missing samples.
const assert=require("node:assert/strict");

module.exports=async function exerciseHistory({page,capture}){
  const stats={
    samples:{count:7500,recorded:7500,dropped:0}, gaps:{count:15,missing_samples:23},
    variables:{
      v1:{name:"ticks",raw_samples:3750,min:1,max:3800,mean:1894.3,gap_count:12,missing_samples:18,unit:"demo.c"},
      v2:{name:"gain",raw_samples:3750,min:1.25,max:2.5,mean:1.8,gap_count:3,missing_samples:5,unit:"demo.c"},
    },
    events:{total:2},params:{total:1},incomplete:false,corrupt:false,
  };
  const gaps=Array.from({length:15},(_,i)=>({var_key:i<12?"v1":"v2",reason:"sequence_gap",reasons:[],
    source:"inferred",missing:i<6||i===12||i===13?2:1}));
  Object.assign(gaps[0],{from_us:30000,to_us:60000});
  const samples={
    raw_total:7500, gap_count:15, missing_samples:23, gaps, downsampled:true,
    page:1,total:6,has_more:false,
    samples:[["v1",1,1],["v1",20,20],["v1",40,40],["v2",1,1.25],["v2",20,1.7],["v2",40,2.5]].map(([var_key,seq,value])=>
      ({var_key,name:stats.variables[var_key].name,seq,value,source_us:seq*10000,segment:0})),
    series:Object.entries(stats.variables).map(([var_key,entry])=>({var_key,...entry})),
  };
  const calls=[];
  const reply=(key,body)=>async route=>{
    calls.push(key);
    await route.fulfill({json:body});
  };
  const tab=label=>page.locator("#session-files .history-tabs").getByRole("button",{name:label,exact:true}).click();
  const files=page.locator("#session-files");
  await page.route("**/api/v1/history/stats?*",reply("stats",stats));
  await page.route("**/api/v1/history/samples?*",reply("samples",samples));
  try{
    await tab("详情");
    await files.getByText(/录制端丢弃.*录制端缺口/).waitFor();
    assert.deepEqual(calls,[],"打开详情不得额外扫描录制分片");
    await tab("统计");
    await files.locator(".history-table tbody tr").first().waitFor();
    const text=await files.innerText();
    assert.match(text,/样本合计 7500/);
    assert.match(text,/采样缺口 15 段/);
    assert.match(text,/缺样数 23/);
    assert.match(text,/录制端丢弃 0/);
    assert.match(text,/设备序号推断/);
    assert.equal(await files.locator(".history-table tbody tr").count(),2);
    const first=await files.locator(".history-table tbody tr").first().locator("td").allTextContents();
    assert.deepEqual(first.slice(0,4),["ticks","3750","12","18"]);
    assert.deepEqual(calls,["stats"]);
    await capture("history-gap-statistics");
    await files.locator("details summary").click();
    await files.locator("details pre").waitFor();
    assert.deepEqual(JSON.parse(await files.locator("details pre").textContent()),stats);
    assert.deepEqual(calls,["stats"],"展开 JSON 复用已有响应");
    await tab("曲线");
    await files.locator(".history-reasons").waitFor();
    assert.equal(await files.locator(".history-reasons").textContent(),"设备序号不连续 15 段");
    assert(!/sequence_gap/.test(await files.innerText()));
    assert.equal(await files.locator(".history-chart").count(),2);
    const ink=await files.locator(".history-chart").evaluateAll(plots=>plots.map(canvas=>[195,600].map(x=>
      canvas.getContext("2d").getImageData(x,0,6,canvas.height).data.some((value,i)=>i%4===3&&value>0))));
    assert.deepEqual(ink,[[false,true],[true,true]],"断开有真实缺口的线段，普通降采样线段继续显示");
    await capture("history-gap-curves");
    await files.locator("details summary").click();
    await files.locator("details pre").waitFor();
    assert.equal(JSON.parse(await files.locator("details pre").textContent()).gaps.length,15);
    assert.deepEqual(calls,["stats","samples"]);
    await tab("文件");
  }finally{
    await page.unroute("**/api/v1/history/stats?*");
    await page.unroute("**/api/v1/history/samples?*");
  }
  console.log("PASS recorder counters vs inferred sample gaps, per-variable statistics and original JSON, one query per tab");
};
