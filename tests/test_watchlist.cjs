// Isolated copy of the deployed form. GitHub reads/writes are simulated in memory.
const fs = require("node:fs"), vm = require("node:vm"), assert = require("node:assert/strict");
const html = fs.readFileSync("index.html","utf-8");
const original = [{ market:"kr", code:"005930", name:"삼성전자", ma_unit:"day", ma_period:120 },
                  { market:"us", code:"QQQ", name:"QQQ", ma_unit:"day", ma_period:60 }];
let data = structuredClone(original), writes = 0, conflict = false;
const els = {};
function register(source) {
  for (const [tag,id] of source.matchAll(/<[^>]*?\bid="([^"]+)"[^>]*>/g)) {
    els[id] = {style:{}, value:"", checked:tag.includes("checked"), showModal(){}, close(){},
      replaceChildren(el){this.message=el?.textContent}, set innerHTML(v){register(v)}};
  }
}
register(html);
const ctx = {
  window: {addEventListener(){}}, localStorage:{getItem(){return "mock"}},
  document:{getElementById(id){return els[id]},createElement(){return {}}},
  confirm(){return true},setTimeout(){},btoa,atob,
  fetch:async (url,opts)=>{
    if (opts.method==="PUT") {
      if (conflict) return {ok:false,status:409,json:async()=>({message:"conflict"})};
      const body=JSON.parse(opts.body);
      assert.equal(body.sha,"sha"+writes);
      data = JSON.parse(Buffer.from(body.content,"base64").toString("utf-8"));
      writes++;
      return {ok:true,json:async()=>({content:{sha:"sha"+writes}})};
    }
    return {ok:true,json:async()=>({content:Buffer.from(JSON.stringify(data)).toString("base64"),sha:"sha"+writes})};
  }
};
vm.createContext(ctx);
vm.runInContext(html.match(/<script>([\s\S]*?)<\/script>/)[1],ctx);
(async()=>{
  await ctx.loadWatchlist();
  ctx.editOptions(0);
  for (const field of ["near","volume","confirm","merge","trend"]) {
    const el=els["ma-edit-"+field];
    el.checked=!el.checked;
  }
  await ctx.saveOptions();
  assert.deepEqual(data[0], {...original[0],near_pct:1,confirm_bar:true,volume_only:true,merge_ma:false,show_trend:false});
  assert.deepEqual(data[1],original[1]);
  ctx.editOptions(0);
  for (const field of ["near","volume","confirm","merge","trend"]) {
    const el=els["ma-edit-"+field];
    el.checked=!el.checked;
  }
  conflict=true;
  await ctx.saveOptions();
  assert.match(els["edit-status"].message,/conflict/);
  assert.equal(data[0].near_pct,1);
  conflict=false;
  await ctx.saveOptions();
  assert.deepEqual(data,original);
  ctx.optionFields("ma-new");
  els["ma-new-near"].checked=true;
  els.market.value="kr";
  els.strategy.value="ma";
  els["ma-period"].value="20";
  for (const unit of ["5m","15m","30m","hour"]) {
    els.code.value="005930";
    els.unit.value=unit;
    await ctx.addEntry();
    assert.deepEqual(data.at(-1),{market:"kr",name:"005930",code:"005930",ma_unit:unit,ma_period:20,near_pct:1});
  }
  els.code.value="005930";
  await ctx.addEntry();
  assert.equal(writes,6);
  assert.deepEqual(data.slice(0,2),original);
  console.log("Watchlist option, conflict, duplicate and interval checks passed");
  els.setup.value="trend";
  els["new-profile"].value="auto";
  els.market.value="us";els.code.value="spy";
  await ctx.addEntry();
  assert.equal(data.at(-1).profile,"index");
  assert.equal(data.at(-1).ma_unit,"trend");
  const id=data.length-1;
  ctx.editTrend(id);
  ctx.changeProfile("crypto");
  for(const v of [0,77,100,20]){
    ctx.adjust(1,v);
    assert.equal(vm.runInContext("currentTrend.weights.reduce((s,x)=>s+x,0)",ctx),100);
  }
  for(const k of ["watch","warning","danger","urgent","crash","recovery","breakout"])els["mode-"+k].value="silent";
  for(const [u,v] of Object.entries({day:"silent",week:"sound",month:"off"})){
    assert.equal(vm.runInContext("modes.close_"+u,ctx),"silent");
    els["mode-close_"+u].value=v;
  }
  conflict=true;
  await ctx.saveTrend();
  assert.equal(data[id].profile,"index");
  conflict=false;
  await ctx.saveTrend();
  assert.equal(data[id].weights[1],20);
  assert.equal(data[id].alerts.danger,"silent");
  assert.equal(data[id].alerts.breakout,"silent");
  assert.equal(data[id].alerts.close_day,"silent");
  assert.equal(data[id].alerts.close_week,"sound");
  assert.equal(data[id].alerts.close_month,"off");
  await ctx.toggleTrend(id);
  assert.equal(data[id].enabled,false);
  data=[{...data[id],enabled:true},{...original[1],code:"SPY",enabled:false,archived:true}];
  await ctx.loadWatchlist();
  await ctx.switchRules(true);
  assert.deepEqual(data.map(e=>e.enabled),[false,true]);
  await ctx.switchRules(false);
  assert.deepEqual(data.map(e=>e.enabled),[true,false]);
  console.log("Trend profiles, conflict handling, alerts, weights and archive passed");
})().catch(e=>{console.error(e);process.exitCode=1});
