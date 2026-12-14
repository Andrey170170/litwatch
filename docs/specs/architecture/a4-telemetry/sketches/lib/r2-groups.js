const params=new URL(location.href).searchParams;
let mode=params.get('detail')==='page'?'page':'inline', scene=params.get('state')||'busy', light=false, filter=0, open='', focusStep=2, groupFilter='all', chunk=0, detail=-1, job='', section='jobs',spent=false,originalY=0;
const main=document.querySelector('main'), nav=document.querySelector('nav');


document.querySelector('footer').innerHTML='Illustrative activity based on two nights in Litwatch. The controls above Settings change the sketch only. Reload to reset. &nbsp; <a style="color:inherit" href="r1-jobs.html">Round 1 ›</a>';
const btn=(id,name,cls='link')=>'<button class="'+cls+'" data-do="'+id+'">'+name+'</button>';
const toggle=(id,name,on)=>'<button data-do="'+id+'" aria-pressed="'+on+'">'+name+'</button>';
const money=x=>'$'+x.toFixed(2);
const tabs=['All work','My jobs','Nights','Background'];
function data(){
 const busy=scene==='busy', stalled=scene==='stalled';
 const date=busy?'Dec 8':'Nov 30', now=busy?'02:30':stalled?'02:06':'08:01';
 const cost=busy?2.87:stalled?.61:12.47;
 const rows=[
 ['night','02:00','Nightly · '+date,busy?'1,634 graded · 5 digests · 30 min':stalled?'1,128 classified · Waiting to retry':'14 digests · 292 retries · 6h 01m',stalled?'Retrying':busy?'Done':'Recovered',money(cost)+(stalled?' so far':''),stalled?'bad':'ok',2],
 ['links','01:56','Release links','28 checked · 4 lookups failed','4 failed','32 items','bad',3],
 ['deep','01:54','Deep read','Sparse features in language models','Done','4m 12s','ok',1],
 ['notion','01:32','Notion','18 events delivered in 3 batches','Done','3 items','ok',3],
 ['rerun','00:47','Re-run · Interpretability','186 papers graded · 4 chunks','Done','$0.54','ok',1]
 ];
 if(busy)rows.unshift(['passes','02:20','Full-text passes','113 batched calls · 1 normal call','Done','$6.23','ok',3]);
 if(job&&job!=='Discarded')rows.unshift(['offer',now,'Re-run · Mechanistic interpretability','476 papers · $5.00 ceiling',job,'','warn',1]);
 return {rows,date,now,cost,stalled,busy};
}
function summary(r){
 const [id,time,title,subtitle,status,price,tone]=r, expanded=open===id;
 return '<button data-do="row-'+id+'" class="row" aria-expanded="'+expanded+'"><time>'+time+'</time><span><b>'+title+'</b><span class="sub">'+subtitle+'</span></span><span class="right"><span class="status '+tone+'">'+status+'</span><span class="cost mute">'+price+'</span></span><span class="chev">'+(mode==='page'?'›':expanded?'−':'+')+'</span></button>';
}
function night(){
 const {stalled,busy}=data();
 const steps=busy?[
 ['Intake','1,497 papers fetched','3m 30s','Every scheduled category answered.'],
 ['Classify','Classification complete','1m 30s','The classifier finished at 02:05.'],
 ['Analyse','1,593 analysed','9m 30s','Batch completed at 02:14:30.'],
 ['Grade','1,634 graded','5m 30s','Judging finished at 02:20.'],
 ['Text passes','Queue checked and passes dispatched','1s','The passes ran independently. '+btn('goto-passes','See full-text passes ›')],
 ['Digests','5 dailies written','2m','All 4 picks had Briefs when the writer started.']
 ]:[
 ['Intake','1,272 papers fetched','1m 42s','Every scheduled category answered.'],
 ['Classify','1,128 classified','1m 18s','Classification finished at 02:03.'],
 ['Analyse',stalled?'3 timeouts · Last at 02:06':'292 timeouts · Succeeded at 07:39',stalled?'3m':'5h 36m',''],
 ['Grade','1,201 papers graded','8m','Grading finished at 07:47.'],
 ['Text passes','62 Briefs ready','1s','Dispatched to the passes lane.'],
 ['Digests','14 digests written','3m','Completed at 08:01.']
 ];
 let out=busy?'<div class="note">All six steps finished. The nightly run cost $2.87. Full-text passes are shown separately.</div>':'<div class="box '+(stalled?'':'note')+'">'+(stalled?'Analyse is retrying automatically. Grading and digests are waiting.':'Analyse recovered on attempt 293, past the 07:30 batch deadline. The remaining calls ran at normal prices.')+'</div>';
 steps.forEach(([name,info,took,desc],i)=>{
 const pending=stalled&&i>2;
 const tone=pending?'mute':!busy&&i===2?(stalled?'bad':'warn'):'ok';
 if(i===5&&!stalled)out+='<div class="between">Digests waited '+(busy?'8 min':'11 min')+' for text passes</div>';
 const body='<span class="dot '+tone+'"></span><span><b>'+name+'</b>'+(pending?'':'<span class="sub">'+info+'</span>')+'</span><span class="status '+tone+'">'+(pending?'Waiting':took)+'</span><span class="chev">'+(pending?'':focusStep===i?'−':'+')+'</span>';
 out+=pending?'<div class="step">'+body+'</div>':'<button class="step" data-do="step-'+i+'" aria-expanded="'+(i===focusStep)+'">'+body+'</button>';
 if(!pending&&focusStep===i)out+=desc?'<div class="note">'+desc+'</div>':'<section class="trace"><div class="line"><b>Database · Connection timeout</b><span class="num bad">× '+(stalled?'3':'292')+'</span></div><p>The model journal waited 30s for a connection while checking for an existing batch.</p><div class="line sub">Peak queue <span class="num">~1,100 waiting · 10 connections</span></div><div class="line sub">First timeout <span class="num">02:03 MT</span></div><div class="line sub">'+(stalled?'Last timeout':'Recovered')+'<span class="num">'+(stalled?'02:06':'07:39')+' MT</span></div></section>';
 });
 return out;
}
function group(id){
 const links=id==='links', passes=id==='passes', notion=id==='notion';
 const count=links?32:passes?115:notion?3:4;
 const failed=[1,6,13,29];
 const ids=links&&groupFilter==='failed'?failed:Array.from({length:count},(_,i)=>i+1);
 let html=links?'<div class="tabs">'+toggle('show-failed','Failed · 4',groupFilter==='failed')+toggle('show-all','All · 32',groupFilter==='all')+'</div>':'';
 if(passes)html+='<p class="sub subhead">115 full-text runs · 114 model calls · $6.23 total</p>';
 for(const n of ids.slice(chunk*5,chunk*5+5)){
  const fail=links&&failed.includes(n);
  const title=notion?'Delivery '+n:id==='rerun'?'Chunk '+n:(links?'Find links':'Full text')+' · 2611.'+(12000+n);
  const sub=notion?'6 events delivered':id==='rerun'?(n===4?'36':'50')+' papers graded':fail?'Provider unavailable · HTTP 503':links?(n%3?'No links found':'1 link found'):n===115?'Already complete':n===114?'Normal call':'Batch call';
  html+='<button class="step" data-do="item-'+n+'" aria-expanded="'+(detail===n)+'"><span class="dot '+(fail?'bad':'ok')+'"></span><span><b>'+title+'</b><span class="sub">'+sub+'</span></span><span class="status '+(fail?'bad':'ok')+'">'+(fail?'Failed':'Done')+'</span><span class="chev">'+(detail===n?'−':'+')+'</span></button>';
  if(detail===n)html+='<div class="'+(fail?'trace':'note')+'">'+(fail?'Two attempts, 8s apart. Both returned HTTP 503. No result was saved. Other papers continued.':notion?'Events '+(6*n-5)+'–'+(6*n)+' delivered in order. Nothing left waiting in this batch.':id==='rerun'?'Papers '+(50*n-49)+'–'+Math.min(50*n,186)+' · No failures.':links?'The archive supplied the paper text. The lookup finished in 3s.':n===115?'No model call needed.':n===114?'Normal pricing · $0.58':'Batch pricing · $0.05')+'</div>';
 }
 if(ids.length>5)html+='<div class="pager">'+(chunk?btn('prev','‹ Previous'):'<span></span>')+'<span class="num">'+(5*chunk+1)+'–'+Math.min(ids.length,chunk*5+5)+' of '+ids.length+'</span>'+(chunk*5+5<ids.length?btn('next','Next ›'):'<span></span>')+'</div>';
 return html;
}
function content(r){
 const id=r[0];
 if(id==='night')return night();
 if(id==='deep')return '<div class="note">01:54 MT · Requested by you<br>01:55 MT · LaTeX source retrieved<br>01:58 MT · Deep read ready</div>';
 if(id==='offer')return '<div class="note">476 papers · No calls made yet.</div>';
 return group(id);
}
function draw(){
 const {date,rows,now,busy,stalled,cost}=data();
 nav.innerHTML='<div class="toggle">'+toggle('inline','A · Expand in place',mode==='inline')+toggle('page','B · Open page',mode==='page')+'</div><div class="toggle">'+toggle('busy','Busy night',busy)+toggle('stalled','Stalled',stalled)+toggle('recovered','Recovered',scene==='recovered')+'</div>'+btn('theme',light?'Dark mode':'Light mode','theme');
 main.className=light?'light':'';
 let html='<div class="system"><span>SETTINGS</span>'+toggle('jobs','Jobs',section==='jobs')+toggle('runs','Runs and cost',section==='runs')+'</div>';
 const current=rows.find(r=>r[0]===open);
 if(current&&mode==='page'){
  html+=btn('back','‹ '+(section==='jobs'?'Jobs':'Runs and cost'),'crumb')+'<header><h1>'+current[2]+'</h1><span class="status '+current[6]+'">'+current[4]+'</span></header><div class="costline"><span>'+current[1]+' MT · '+current[3]+'</span><span class="num">'+current[5]+'</span></div>'+content(current);
 }else if(section==='runs'){
  html+='<header><h1>Runs and cost</h1><time>'+date+' · '+now+' MT</time></header>';
  html+=btn('spend','<span class="line"><b>'+(busy?'December':'November')+' spend</b><span class="num">'+(busy?'$38.22':stalled?'$101.61':'$113.47')+' of $150 '+(spent?'▴':'▾')+'</span></span><span class="track"><i style="width:'+(busy?25:stalled?68:76)+'%"></i></span>','meter cut');
  if(spent)html+='<div class="split"><div class="line">Anthropic <span class="num">'+(busy?'$27.22':stalled?'$70.61':'$82.47')+' of $100</span></div><div class="line">OpenRouter <span class="num">'+(busy?'$11.00':'$31.00')+' of $50</span></div></div>';
  html+='<h2>Nights</h2><div class="split"><div class="line"><b>'+date+'</b><span class="num">'+money(cost+(busy?6.23:0))+(stalled?' so far':'')+'</span></div><p class="sub">'+money(cost)+' in the run'+(busy?' · $6.23 in full-text passes':'')+'</p>'+btn('goto-night','View nightly in Jobs ›')+'</div>';
 }else{
  html+='<header><h1>Jobs</h1><time>'+date+' · '+now+' MT</time></header>';
  if(stalled||!job)html+='<h2>Needs attention</h2>';
  if(stalled)html+=btn('goto-night','<span class="line"><b>Nightly · Analyse stalled</b><span class="status bad">3 timeouts ›</span></span><p>No database connection after 30s. Retrying automatically.</p><p class="sub">Last progress at 02:03 · 1,128 papers classified</p>','box cut');
  if(!job)html+='<section class="box ask cut"><div class="line"><b>Re-run · Mechanistic interpretability</b><span class="status">Not run</span></div><p class="sub">Topic edited · 476 papers · about $0.67 · $5.00 ceiling</p><div class="actions">'+btn('now','Run now','act primary')+btn('tonight','With tonight’s run','act')+btn('discard','Discard','act')+'</div></section>';
  else html+='<div class="note line">Re-run · '+job+' &nbsp; '+btn('undo','Undo sketch action')+'</div>';
  html+='<div class="tabs">'+tabs.map((t,i)=>toggle('filter-'+i,t,i===filter)).join('')+'<time>Most recent first</time></div>';
  for(const r of rows.filter(r=>!filter||r[7]===filter)){
   html+=summary(r);
   if(open===r[0])html+='<div class="group">'+content(r)+'</div>';
  }
 }
 main.innerHTML=html;
}
function pick(id){
 open=id;focusStep=scene==='busy'?-1:2;detail=-1;groupFilter=id==='links'?'failed':'all';chunk=0;
}
document.addEventListener('click',e=>{
 const key=e.target.closest('button')?.dataset.do;
 if(!key)return;
 const [action,id]=key.split('-');
 if(['busy','stalled','recovered'].includes(key)){scene=key;pick(open==='passes'&&!data().busy?'':open)}
 if(['inline','page'].includes(key))mode=key;
 if(key==='theme')light=!light;
 if(key==='jobs'||key==='runs'){section=key;pick('');filter=0}
 if(key==='spend')spent=!spent;
 if(key==='back')pick('');
 if(action==='filter'){filter=+id;pick('')}
 if(action==='row'||action==='goto'){
  originalY=scrollY;
  if(action==='goto'){section='jobs';filter=0}
  pick(action==='row'&&open===id?'':id)
 }
 if(action==='step')focusStep=focusStep===+id?-1:+id;
 if(action==='show'){groupFilter=id;chunk=0;detail=-1}
 if(action==='item')detail=detail===+id?-1:+id;
 if(key==='prev'||key==='next'){chunk+=key==='prev'?-1:1;detail=-1}
 if(['now','tonight','discard','undo'].includes(key)){job=({now:'Queued',tonight:'Tonight',discard:'Discarded',undo:''})[key];if(open==='offer')pick('')}
 draw();
 const target=document.querySelector('[data-do="'+key+'"]');
 target?.focus({preventScroll:true});
 if(key==='back')window.scrollTo(0,originalY);
 if((action==='row'||action==='goto')&&open){
  if(mode==='page')window.scrollTo(0,0);
  else document.querySelector('[data-do="row-'+open+'"]').scrollIntoView({block:'nearest'});
 }
 if(action==='goto'&&mode==='inline')document.querySelector('[data-do="row-'+open+'"]').scrollIntoView({block:'start'});
});
if(params.get('view')==='night')pick('night');
draw();
