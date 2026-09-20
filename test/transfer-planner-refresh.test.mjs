import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const core=readFileSync(new URL('../app-core.js',import.meta.url),'utf8');
const section=(first,next)=>core.slice(core.indexOf(first),core.indexOf(next,core.indexOf(first)+first.length));
const clone=x=>JSON.parse(JSON.stringify(x));
const num=(x,d=0)=>Number.isFinite(Number(x))?Number(x):d;
const clamp=(x,a,b)=>Math.max(a,Math.min(b,x));
function payload(){
  return {players:[{id:1,n:'Test player',p:'MID',t:'ARS',c:5,gw:{6:{mean:5,baseUtility:5.2,utility:5.2,pAppear:.8,sd:2,confidence:80}}},
    {id:2,n:'Alternative',p:'MID',t:'CHE',c:5,gw:{6:{mean:4,baseUtility:4,utility:4,pAppear:.9,sd:2,confidence:80}}}],
    gws:[6],squadIds:[1],purchase:{1:4.8},bank:.5,free:2,maxMoves:2,maxHit:4,threshold:.25,lockedIds:[],
    chips:{wc:[],fh:[],bb:[],tc:[]},hybrid:{decay:.9,ftScale:1,riskCoeff:0},sensitivity:null};
}
function harness(){
  let current=payload(),now=Date.parse('2026-09-20T12:00:00Z'),ready=true,legal=true,timerId=0;
  const nodes=new Map(),workers=[],timers=new Map(),renders=[],messages=[];
  const node=id=>{if(!nodes.has(id))nodes.set(id,{innerHTML:'',disabled:false,style:{},classList:{add(){},remove(){}}});return nodes.get(id)};
  const state={squad:Array.from({length:15},(_,i)=>i),transfer:{sensitivityRuns:0}};
  const box={S:state,Date:class extends Date{static now(){return now}},TextEncoder,num,clamp,
    document:{getElementById:node},productionDataReady:()=>ready,legal:()=>legal,squadPlayers:()=>state.squad,
    transferPlannerPayload:()=>clone(current),flash:message=>messages.push(message),esc:String,
    performance:{now:()=>now},URL:{revokeObjectURL(){}},
    setTimeout(fn,ms){const id=++timerId;timers.set(id,{fn,ms});return id},clearTimeout:id=>timers.delete(id),
    createTransferWorker(){const w={terminate(){this.terminated=true},postMessage(m){this.sent=clone(m)}};workers.push(w);return w},
    renderTransferResult(result,t0,fingerprint,inputs){state.transfer.last={...result,verdictFingerprint:fingerprint,verdictInputs:inputs};renders.push(state.transfer.last)}
  };
  vm.createContext(box);
  vm.runInContext(section('function accuracyHashValue(','function accuracyEvent(')+
    section('function verdictPlannerFingerprint(','function transferPlannerPayload(')+
    section('let ACTIVE_TRANSFER_WORKER=','function transferPlanText(')+
    section('function runTransferPlanner(','\nconst STRATEGY_PROFILES='),box);
  return{box,state,node,workers,timers,renders,messages,get current(){return current},set current(v){current=v},
    advance:ms=>now+=ms,setReady:v=>ready=v,setLegal:v=>legal=v,
    result(w=workers.at(-1)){w.onmessage({data:{type:'result',result:{plan:[{gw:6,moves:[]}]}}})},
    retry(){const entry=[...timers.entries()].find(([,t])=>t.ms===0);assert.ok(entry,'retry queued');timers.delete(entry[0]);entry[1].fn()}};
}

test('real role-evidence decay cannot repeatedly discard an otherwise unchanged route',()=>{
  const h=harness();
  vm.runInContext(section('const ROLE_INTEL=','function poissonTail('),h.box);
  h.state.roleIntel={events:[{id:'doubt',type:'fitness_doubt',affectedKey:'api:1',confidence:.8,createdAt:h.box.Date.now()-3600000}]};
  h.box.stableKey=()=> 'api:1';
  const appearance=()=>h.box.roleIntelFor({id:1}).availabilityFactor*.9;
  h.current.players[0].gw[6].pAppear=appearance();
  h.box.runTransferPlanner();
  h.advance(20000);h.current.players[0].gw[6].pAppear=appearance();
  const {secondaryBudgetMs,...sent}=h.workers[0].sent.payload;
  assert.notEqual(h.box.verdictPlannerFingerprint(sent),h.box.verdictPlannerFingerprint(h.current));
  h.result();
  assert.equal(h.renders.length,1,'elapsed time must not force the guarded retry');
  assert.equal(h.workers.length,1);
  assert.equal(h.box.transferPlanIsStale(),false,'Verdict must accept the same completed route');
});

test('forecast tolerance is pairwise, crosses decimal rounding boundaries, and never accumulates',()=>{
  const h=harness(),a=payload(),b=clone(a);a.players[0].gw[6].mean=5.0004999;b.players[0].gw[6].mean=5.0005001;
  assert.equal(h.box.transferPlannerInputsMatch(a,b),true);
  h.current=a;h.box.runTransferPlanner();h.current=b;h.result();
  h.current.players[0].gw[6].mean+=.002;
  assert.equal(h.box.transferPlanIsStale(),true,'compare against the original sent snapshot, not the previous check');
});

test('candidate and object-key ordering do not make equivalent inputs stale',()=>{
  const h=harness(),a=payload(),b=clone(a);b.players.reverse();b.hybrid={riskCoeff:0,ftScale:1,decay:.9};
  assert.equal(h.box.transferPlannerInputsMatch(a,b),true);
  b.players.pop();assert.equal(h.box.transferPlannerInputsMatch(a,b),false,'candidate membership remains exact');
});

test('economics, squad, chips, settings and significant forecasts remain strict guards',()=>{
  const h=harness();
  const edits=[p=>p.bank+=.00001,p=>p.purchase[1]+=.1,p=>p.players[0].c+=.1,p=>p.free++,p=>p.maxMoves--,
    p=>p.maxHit=0,p=>p.threshold=.5,p=>p.hybrid.decay=.8,p=>p.squadIds=[2],p=>p.lockedIds=[1],
    p=>p.chips.bb=[6],p=>p.gws=[7],p=>p.sensitivity={runs:10},p=>p.players[0].gw[6].mean+=.01,
    p=>p.players[0].gw[6].sd+=.01,p=>p.players[0].gw[6].pAppear-=.02,p=>p.players[0].gw[6].confidence--];
  for(const edit of edits){const a=payload(),b=clone(a);edit(b);assert.equal(h.box.transferPlannerInputsMatch(a,b),false,String(edit))}
});

test('a real refresh retries with the new snapshot and a second real change stops safely',()=>{
  const h=harness();h.box.runTransferPlanner();h.current.bank+=.1;h.result();assert.equal(h.renders.length,0);h.retry();
  assert.equal(h.workers[1].sent.payload.bank,h.current.bank);
  h.current.free++;h.result();assert.equal(h.renders.length,0);assert.equal(h.workers.length,2);
  assert.match(h.node('transferPlanOut').innerHTML,/changed/);
});

test('an unchanged retry renders successfully',()=>{
  const h=harness();h.box.runTransferPlanner();h.current.players[0].gw[6].mean++;h.result();h.retry();h.result();
  assert.equal(h.renders.length,1);assert.equal(h.box.transferPlanIsStale(),false);
});

test('cancellation clears worker and timeout and ignores late messages',()=>{
  const h=harness();h.box.runTransferPlanner();const w=h.workers[0];h.node('btnCancelTransferPlan').onclick();
  assert.equal(w.terminated,true);assert.equal(h.timers.size,0);h.result(w);w.onerror({});
  assert.equal(h.renders.length,0);assert.match(h.node('transferPlanOut').innerHTML,/cancelled/);
});

test('a superseded queued retry cannot replace a newer user run',()=>{
  const h=harness();h.box.runTransferPlanner();h.current.bank++;h.result();
  const oldRetry=[...h.timers.values()].find(t=>t.ms===0).fn;
  h.box.runTransferPlanner();oldRetry();assert.equal(h.workers.length,2);h.result();assert.equal(h.renders.length,1);
});

test('a late error from an old worker cannot stop a newer route',()=>{
  const h=harness();h.box.runTransferPlanner();const old=h.workers[0];h.box.runTransferPlanner();old.onerror({});
  assert.equal(h.workers[1].terminated,undefined);h.result();assert.equal(h.renders.length,1);
});

test('invalid data at completion cannot publish a route',()=>{
  const h=harness();h.box.runTransferPlanner();h.setReady(false);h.result();assert.equal(h.renders.length,0);
  assert.match(h.node('transferPlanOut').innerHTML,/validated|data/i);
});

test('the production worker completes a legal route through the refreshed-input guard',()=>{
  const h=harness(),html=readFileSync(new URL('../FPL_Engine_OTB.html',import.meta.url),'utf8');
  const block=id=>html.match(new RegExp(`<script id="${id}" type="text/plain">([\\s\\S]*?)<\\/script>`))[1];
  const positions=['GK','GK','DEF','DEF','DEF','DEF','DEF','MID','MID','MID','MID','MID','FWD','FWD','FWD'];
  const p=payload();p.gws=[6,7];p.players=positions.map((pos,id)=>({id,n:`Player ${id}`,p:pos,t:`Club ${id%5}`,c:5,
    gw:Object.fromEntries(p.gws.map(g=>[g,{mean:4,baseUtility:4,utility:4,pAppear:.9,sd:2,confidence:80}]))}));
  p.squadIds=p.players.map(p=>p.id);p.purchase=Object.fromEntries(p.players.map(p=>[p.id,5]));h.current=p;
  h.box.runTransferPlanner();const worker=h.workers[0];
  const runtime={performance,console,postMessage:data=>{
    if(data.type==='result'){h.advance(20000);h.current.players[0].gw[6].pAppear+=.00001}
    worker.onmessage({data});
  }};
  vm.createContext(runtime);vm.runInContext(block('workerCommonSource')+'\n'+block('transferWorkerSource'),runtime);
  runtime.onmessage({data:worker.sent});
  assert.equal(h.renders.length,1,h.node('transferPlanOut').innerHTML);assert.equal(h.renders[0].plan.length,2);
  assert.equal(h.renders[0].plan[0].moves.length,0);assert.equal(h.renders[0].finalBank,.5);
  assert.equal(h.box.transferPlanIsStale(),false);
});

test('applying an obsolete route is blocked before confirmation or squad mutation',()=>{
  const h=harness();h.box.runTransferPlanner();h.result();h.state.transfer.last.plan[0].moves=[{outId:1,inId:2}];
  h.current.bank+=.1;let confirmations=0;h.box.confirm=()=>{confirmations++;return true};
  vm.runInContext(section('function applyFirstTransferStep(','\n'),h.box);
  const original=h.state.squad.slice();h.box.applyFirstTransferStep();
  assert.deepEqual(h.state.squad,original);assert.equal(confirmations,0);assert.match(h.messages.at(-1),/fresh transfer route/);
});
