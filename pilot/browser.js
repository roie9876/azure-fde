const storageKey='fde-pilot-pending';

export function pending() {
  return JSON.parse(sessionStorage.getItem(storageKey)||'null');
}

function delay(milliseconds,signal) {
  return new Promise(resolve=>{
    const finish=()=>{
      clearTimeout(timer);
      signal.removeEventListener('abort',finish);
      resolve();
    };
    const timer=setTimeout(finish,milliseconds);
    signal.addEventListener('abort',finish,{once:true});
    if(signal.aborted)finish();
  });
}

async function request(url,method,job,data,phase,signal) {
  const headers={'X-FDE':'workspace','X-FDE-Pilot':job.owner,'Idempotency-Key':job.item.id};
  const options={method,headers,cache:'no-store',redirect:'error'};
  if(data) {
    headers['Content-Type']='application/json';
    options.body=JSON.stringify(data);
  }
  for(let attempt=0;;attempt++) {
    let response;
    try {
      response=await fetch(url,{...options,signal:AbortSignal.timeout(20000)});
    } catch {
      if(method==='DELETE'||signal.aborted||method==='POST'&&attempt>=2)throw Error('Job connection interrupted.');
    }
    if(response?.ok)return response.json();
    if(response&&response.status<500) {
      const error=await response.json().catch(()=>({}));
      if(response.status===404)sessionStorage.removeItem(storageKey);
      throw Error(typeof error.detail==='string'?error.detail:'Job request rejected.');
    }
    if(method==='DELETE'||method==='POST'&&attempt>=2)throw Error('Job service unavailable.');
    if(signal.aborted)throw signal.reason;
    phase.textContent='Reconnecting';
    await delay(Math.min(8000,1000*2**attempt),signal);
  }
}

export async function* events({item,data,original,signal,phase,resume}) {
  const job=original||{item,owner:crypto.randomUUID(),start:Date.now()};
  let offset=0;
  const call=(method,url,body)=>request(url,method,job,body,phase,signal);
  try {
    if(!original) {
      const accepted=await call('POST','/api/solo/jobs',data);
      job.id=accepted.id;
      sessionStorage.setItem(storageKey,JSON.stringify(job));
    }
    const url=`/api/solo/jobs/${job.id}`;
    while(!signal.aborted) {
      const state=await call('GET',url);
      if(signal.aborted)break;
      if(state.status==='cancelled') {
        sessionStorage.removeItem(storageKey);
        throw Error('Job cancelled.');
      }
      if(state.status==='paused') {
        phase.textContent='Interrupted. Saved evidence available.';
        await resume(signal);
        if(signal.aborted)break;
        await call('POST',url+'/resume');
        offset=0;
        continue;
      }
      if(state.status==='queued')phase.textContent='Queued';
      if(state.status==='running'&&!offset)phase.textContent='Researching';
      for(const event of state.events.slice(offset)) {
        offset++;
        if(event.type==='result'||event.type==='error')sessionStorage.removeItem(storageKey);
        yield event;
      }
      await delay(1000,signal);
    }
  } finally {
    if(signal.aborted&&job.id) {
      await call('DELETE',`/api/solo/jobs/${job.id}`);
      sessionStorage.removeItem(storageKey);
    }
  }
  throw signal.reason;
}