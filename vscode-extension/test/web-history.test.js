const {test,before} = require("node:test");
const assert = require("node:assert/strict");
const loadWebModule = require("./web-import");
let historyTotals, summarizeGapReasons, crossesSampleGap;
before(async () => { ({historyTotals,summarizeGapReasons,crossesSampleGap}=await loadWebModule("history-browser")); });

test("历史合计不使用录制端缺口、丢弃或已降采样的返回条数", () => {
  const stats={samples:{count:7500,recorded:7500,dropped:0},gaps:{count:15,missing_samples:23}};
  const curve={raw_total:7500,total:300,samples:[{value:5}],gap_count:15,missing_samples:23,gaps:[]};
  assert.deepEqual(historyTotals(stats),{samples:7500,gaps:15,missing:23});
  assert.deepEqual(historyTotals(curve),historyTotals(stats));
  assert.deepEqual(historyTotals({samples:{count:0},gaps:{count:0,missing_samples:0}}),{samples:0,gaps:0,missing:0});
  assert.deepEqual(historyTotals({samples:{recorded:300,dropped:0}}),{samples:null,gaps:null,missing:null});
});

test("由采样序号推断的 15 个缺口在曲线中只汇总一次", () => {
  const gaps=Array.from({length:15},()=>({reason:"sequence_gap",reasons:[],source:"inferred"}));
  assert.equal(summarizeGapReasons({gaps}),"设备序号不连续 15 段");
  assert.equal(summarizeGapReasons({gaps:[]}),"");
});

test("合并缺口的多种原因按段去重，截断、未知原因和未计数事件保留提示", () => {
  const data={gaps_truncated:true,gap_count:10,gaps:[
    {reason:"queue_full+disk_low",reasons:["queue_full","disk_low","queue_full"]},
    {reason:"queue_full"},{source:"inferred"},{reason:"custom"}]};
  const result=summarizeGapReasons(data);
  assert.match(result,/录制队列已满 2 段/);
  assert.match(result,/磁盘空间不足 1 段/);
  assert.match(result,/设备序号不连续 1 段/);
  assert.match(result,/custom 1 段/);
  assert.match(result,/前 4 段.*多个原因/);
  assert.equal(historyTotals(data).gaps,10);
});

test("降采样曲线仅在当前变量、会话可定位的真实采样缺口断线", () => {
  const first={var_key:"gain",session_id:"S",seq:10,source_us:100};
  const last={...first,seq:50,source_us:500};
  const gap={var_key:"gain",session_id:"S",from_us:200,to_us:260,reason:"sequence_gap"};
  assert.equal(crossesSampleGap(first,last),false);
  assert.equal(crossesSampleGap(first,last,[gap]),true);
  assert.equal(crossesSampleGap(last,first,[gap]),true);
  assert.equal(crossesSampleGap(first,last,[{...gap,from_us:100,to_us:500}]),true);
  for(const bad of [{var_key:"ticks"},{var_key:null},{session_id:"other"},{from_us:0,to_us:100},
    {from_us:500,to_us:600},{from_us:400,to_us:300},{from_us:null,to_us:null}]){
    assert.equal(crossesSampleGap(first,last,[{...gap,...bad}]),false,JSON.stringify(bad));
  }
});

test("仅给定缺样序号范围时支持 32 位回绕，不把正常抽点或重置当作缺口", () => {
  const first={var_key:"x",seq:0xfffffffe}, last={var_key:"x",seq:3};
  const gap={var_key:"x",from_seq:0xffffffff,to_seq:1};
  assert(crossesSampleGap(first,last,[gap]));
  assert(!crossesSampleGap(first,last,[{...gap,to_seq:3}]));
  assert(!crossesSampleGap({var_key:"x",seq:90},{var_key:"x",seq:2},[{var_key:"x",from_seq:91,to_seq:101}]));
  assert(!crossesSampleGap(first,last,[{var_key:"x",reason:"sequence_gap"}]));
});
