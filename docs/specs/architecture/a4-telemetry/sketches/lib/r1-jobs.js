let combined=false, recovered=false, light=false, page='list', filter='All work', selected=2, budget=false, offer='', parent='list', entry=0;
const attention=document.getElementById('attention'), recovery=document.getElementById('recovery');
let seen=false,seenLink=false;
attention.onchange=()=>{seenLink=false;draw()};
recovery.onchange=()=>{seen=false;draw()};
const start=new URL(location.href).searchParams;
combined=start.get("layout")==="B";
recovered=start.get("state")==="recovered";
if(start.get("view")==="night")page="night";
const main=document.querySelector('main');
const btn=(id,t,cls='')=>'<button class="'+cls+'" data-do="'+id+'">'+t+'</button>';
const toggle=(id,t,on)=>'<button data-do="'+id+'" aria-pressed="'+on+'">'+t+'</button>';
const bars=(p)=>'<span class="track"><i style="width:'+p+'%"></i></span>';
const items=()=>[
 ['02:00','Nightly · Nov 30',recovered?'14 digests · Recovered after 292 retries':'Analyse · Retrying after 3 timeouts',recovered?'Done':'Retrying',recovered?'$12.47':'$0.61 so far',recovered?'ok':'bad','Nights'],
 ['01:54','Deep read','Sparse features in language models','Done','4m 12s','ok','My jobs'],
 ['01:32','Notion','18 events delivered','Done','6s','ok','Background'],
 ['01:16','Release links','Provider unavailable · HTTP 503','Failed','2 attempts','bad','Background'],
 ['Nov 29','Re-run · Interpretability','186 papers graded','Done','$0.54','ok','My jobs'],
 ['Nov 29','Nightly · Nov 29','No new papers · 2 weeklies','Done','$0.18','ok','Nights']
];
function row(r,i){
 return btn('entry'+i,'<time>'+r[0]+'</time><span><b>'+r[1]+'</b><span class="sub">'+r[2]+'</span></span><span class="right"><span class="status '+r[5]+'">'+r[3]+'</span><span class="cost mute">'+r[4]+'</span></span><span class="chev">›</span>','row')
}
function head(title,link=''){
 return '<header><h1>'+title+'</h1>'+link+'</header>'
}
function spend(full){
 const month=recovered?'113.47':'101.61';
 return btn('budget','<span class="line"><b>November spend</b><span class="num">$'+month+' of $150 '+(full||budget?'▴':'▾')+'</span></span>'+bars(Number(month)/1.5)+'<span class="line sub"><span>Projected $'+(recovered?'117':'105')+'</span><span>Next nightly · Dec 1, 02:00 MT</span></span>','meter cut')+
 (full||budget?'<div class="split"><div class="line"><span>Anthropic</span><span class="num">$'+(recovered?'82.47':'70.61')+' of $100</span></div>'+bars(recovered?82:71)+'<div class="line">OpenRouter <span class="num">$31.00 of $50</span></div>'+bars(62)+'<p class="sub">Deep reads · $8.12 at list prices · subscription</p></div>':'')
}
function list(){
 let top=combined?'':btn('runs','‹ Runs and cost','crumb');
 top+=head(combined?'Activity and cost':'Jobs','<time>Nov 30 · '+(recovered?'08:01':'02:06')+' MT</time>');
 const alarm=!recovered&&attention.value!=='act';
 const link=attention.value==='all'&&!seenLink;
 const keep=recovered&&recovery.value!=='clear'&&!seen;
 if(alarm||link||keep||!offer)top+='<h2>Needs attention</h2>';
 if(alarm)top+=btn('entry0','<span class="line"><b>Nightly · Analyse stalled</b><span class="status bad">3 timeouts ›</span></span><p>No database connection after 30s. Retrying automatically.</p><p class="sub">Last progress at 02:03 · 1,128 papers classified</p>','box cut');
 if(keep)top+='<section class="note cut"><div class="line"><b class="ok">Nightly recovered · 08:01</b>'+btn('entry0','View steps ›','link')+'</div><p>14 digests written after 292 retries · $12.47</p>'+(recovery.value==='ack'?btn('ack','Acknowledge','act'):'<p class="sub">Shown until the next nightly</p>')+'</section>';
 if(link)top+='<section class="box cut"><div class="line"><b>Release links · Lookup failed</b>'+btn('entry3','View attempts ›','link')+'</div><p>Provider unavailable after two attempts. Other work can continue.</p><div class="actions">'+btn('ackLink','Acknowledge','act')+'</div></section>';
 if(!offer)top+='<section class="box ask cut"><div class="line"><b>Re-run · Mechanistic interpretability</b><span class="status">Not run</span></div><p class="sub">Topic edited · 476 papers · about $0.67 · $5.00 ceiling</p><div class="actions">'+btn('now','Run now','act primary')+btn('tonight','With tonight’s run','act')+btn('discard','Discard','act')+'</div></section>';
 else top+='<div class="note line">Re-run · '+offer+btn('undo','Undo sketch action','link')+'</div>';
 if(combined)top+=spend(false);
 const r=items();
 if(offer&&offer!=='Discarded')r.splice(1,0,['Now','Re-run · Mechanistic interpretability','476 papers · $5.00 ceiling',offer,'','warn','My jobs']);
 if(!recovered)r[0][2]='1,128 classified · Waiting to retry';
 const tabs=['All work','My jobs','Nights','Background'];
 return top+'<div class="tabs">'+tabs.map((t,i)=>toggle('filter'+i,t,t===filter)).join('')+'<time>Most recent first</time></div><div class="cut">'+r.map((x,i)=>filter==='All work'||x[6]===filter?row(x,i===0?0:offer&&offer!=='Discarded'?i===1?6:i-1:i):'').join('')+'</div>'
}
function night(){
 let s=btn('back','‹ '+(parent==='runs'?'Runs and cost':combined?'Activity and cost':'Jobs'),'crumb')+head('Nightly · Nov 30','<span class="status '+(recovered?'ok':'bad')+'">'+(recovered?'Done · Recovered':'Retrying')+'</span>');
 s+='<div class="line sub"><span>'+(recovered?'02:00–08:01 MT · 6h 01m':'Started 02:00 MT · 6 min elapsed')+'</span><b class="num">'+(recovered?'$12.47':'$0.61 so far')+'</b></div>';
 s+='<div class="box '+(recovered?'note':'')+'">'+(recovered?'Analyse succeeded on attempt 293. The 07:30 batch deadline had passed, so the remaining calls ran at the normal price.':'Analyse has timed out three times waiting for a database connection. The next attempt is automatic.')+'</div><h2>Steps</h2>';
 const steps=[
 ['Intake','1,272 papers fetched','1m 42s','Fetched the day’s listings. All categories answered.'],
 ['Classify','1,128 classified','1m 18s','Finished at 02:03. No classification failures.'],
 ['Analyse',recovered?'292 timeouts · Succeeded at 07:39':'3 timeouts · Last at 02:06',recovered?'5h 36m':'3m',''],
 ['Grade','1,201 papers graded','8m','Grading finished at 07:47. No papers left ungraded.'],
 ['Text passes','62 Briefs ready','11m wait','Briefs finished at 07:58. The digest writer could proceed.'],
 ['Digests','14 digests written','3m','Completed at 08:01. All 14 digests are available.']
 ];
 steps.forEach(([name,info,duration,desc],i)=>{
 const pending=!recovered&&i>2;
 const tone=pending?'mute':i===2?(recovered?'warn':'bad'):'ok';
 const body='<span class="dot '+tone+'"></span><span><b>'+name+'</b>'+(pending?'':'<span class="sub">'+info+'</span>')+'</span><span class="status '+tone+'">'+(pending?'Waiting':duration)+'</span><span class="chev">'+(pending?'':selected===i?'−':'+')+'</span>';
 s+=pending?'<div class="step">'+body+'</div>':'<button class="step" data-do="step'+i+'" aria-expanded="'+(selected===i)+'">'+body+'</button>';
 if(selected===i&&!pending)s+=i!==2?'<div class="note">'+desc+'</div>':'<section class="trace"><div class="line"><b>Database · Connection timeout</b><span class="num bad">× '+(recovered?'292':'3')+'</span></div><p>The model journal waited 30s for a connection while checking for an existing batch.</p><div class="line sub"><span>Peak queue</span><span class="num">~1,100 waiting · 10 connections</span></div><div class="line sub"><span>First timeout</span><span class="num">02:03 MT</span></div><div class="line sub"><span>'+(recovered?'Recovered':'Last timeout')+'</span><span class="num">'+(recovered?'07:39 MT':'02:06 MT')+'</span></div></section>';
 });
 return s
}
function draw(){
 document.querySelector('nav').innerHTML='<div class="toggle">'+toggle('A','A · Separate Jobs',!combined)+toggle('B','B · Combined',combined)+'</div><div class="toggle">'+toggle('before','02:06 · Stalled',!recovered)+toggle('after','08:01 · Recovered',recovered)+'</div>'+btn('theme',light?'Dark mode':'Light mode','theme');
 main.className=light?'light':'';
 if(page==='list')main.innerHTML=list();
 if(page==='runs')main.innerHTML=head('Runs and cost',btn('list','All jobs ›','link'))+spend(false)+'<h2>Nights</h2>'+row(items()[0],0)+row(items()[5],5)+'<h2>Recent jobs</h2>'+row(items()[1],1)+row(items()[4],4);
 if(page==='night')main.innerHTML=night();
 if(page==='other'){
 const details=[
 [],
 ['Deep read requested at 01:54 MT','Source retrieved · LaTeX','Read completed at 01:58 MT · 4m 12s'],
 ['01:32:00 MT · 18 events queued','01:32:06 MT · 18 delivered','No events waiting'],
 ['01:16:00 MT · Model provider returned 503','01:16:08 MT · Second attempt returned 503','No links recorded. The rest of the pipeline continued.'],
 ['186 papers selected','186 papers graded · no failures','$0.54 spent of a $5.00 ceiling'],
 ['No new listings on Sunday','Two weekly digests written','Finished at 02:05 MT'],
 ['476 papers selected · $5.00 ceiling','No calls made yet']
 ];
 const r=items()[entry]||['Now','Re-run · Mechanistic interpretability','476 papers',offer,''];
 main.innerHTML=btn('back','‹ '+(parent==='runs'?'Runs and cost':combined?'Activity and cost':'Jobs'),'crumb')+head(r[1]) +'<div class="box '+(entry===3?'':'note')+'"><b>'+r[3]+' · '+r[4]+'</b><p>'+r[2]+'</p></div><h2>Activity</h2>'+details[entry].map(d=>'<div class="split">'+d+'</div>').join('');
 }
}
document.addEventListener('click',e=>{
 const key=e.target.closest('button')?.dataset.do;
 if(!key)return;
 if(key==='A'||key==='B'){combined=key==='B';page='list';budget=false;parent='list'}
 if(key==='ack')seen=true;
 if(key==='ackLink')seenLink=true;
 if(key==='theme')light=!light;
 if(key==='before'||key==='after'){recovered=key==='after';seen=false;selected=2}
 if(key==='runs'||key==='list'){page=key;budget=key==='runs'}
 if(key==='budget')budget=!budget;
 if(key==='back'){page=parent;if(parent==='list'&&!combined)budget=false;}
 if(key.startsWith('filter'))filter=['All work','My jobs','Nights','Background'][+key.at(-1)];
 if(key.startsWith('entry')){
 if(page==='list'||page==='runs')parent=page;
 entry=+key.at(-1);page=entry===0?'night':'other';selected=2;
 }
 if(key.startsWith('step'))selected=selected===+key.at(-1)?-1:+key.at(-1);
 if(['now','tonight','discard','undo'].includes(key))offer=({now:'Queued',tonight:'Tonight',discard:'Discarded',undo:''})[key];
 draw();
 if(key.startsWith('entry')||key==='runs'||key==='back'||key==='list')window.scrollTo(0,0);
 document.querySelector('[data-do="'+key+'"]')?.focus({preventScroll:true})
});
draw();
