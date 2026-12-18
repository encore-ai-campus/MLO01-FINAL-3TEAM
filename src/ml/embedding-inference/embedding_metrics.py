"""Bounded, thread-safe Prometheus metrics; never record VOC text or IDs."""
import math
import threading
import time
from pathlib import Path
from collections import defaultdict
TASKS=("ticket_query","policy_query","ticket","policy_document")
BUCKETS=(.05,.1,.2,.3,.5,.75,1,1.5,2,3,4,6,8,12,18,30,60)
def labelstr(**labels):
    def esc(v):return str(v).replace("\\","\\\\").replace('"','\\"').replace("\n","\\n")
    return "{"+",".join(k+'="'+esc(v)+'"' for k,v in sorted(labels.items()))+"}" if labels else ""
def row(name,value,**labels):return name+labelstr(**labels)+" "+str(value)
def family(name,typ,help):return ["# HELP "+name+" "+help,"# TYPE "+name+" "+typ]
class Stats:
    def __init__(self,prefix,backends):
        self.prefix=prefix
        self.lock=threading.Lock()
        self.values={}
        for b in backends:
            for t in TASKS:
                for r in ("success","error"):
                    self.values[b,t,r]=[0,0.,[0]*(len(BUCKETS)+1)]
        self.inflight=defaultdict(int)
        self.vectors=defaultdict(int)
    def call(self,backend,metric_task,fn,*args,**kwargs):
        t=metric_task.name.lower()
        start=time.monotonic()
        with self.lock:self.inflight[backend,t]+=1
        outcome="error"
        try:
            result=fn(*args,**kwargs)
            outcome="success"
            return result
        finally:
            dt=time.monotonic()-start
            with self.lock:
                self.inflight[backend,t]-=1
                v=self.values[backend,t,outcome]
                v[0]+=1;v[1]+=dt
                for i,b in enumerate(BUCKETS):
                    if dt<=b:v[2][i]+=1
                v[2][-1]+=1
                if outcome=="success":self.vectors[backend,t]+=len(result)
    def render(self):
        p=self.prefix
        with self.lock:
            vals={k:(v[0],v[1],tuple(v[2])) for k,v in self.values.items()}
            inflight=dict(self.inflight);vectors=dict(self.vectors)
        out=family(p+"_requests_total","counter","Completed encode calls, by backend, task and outcome.")
        for (b,t,r),(n,_,__) in vals.items():out.append(row(p+"_requests_total",n,backend=b,task=t,outcome=r))
        out+=family(p+"_duration_seconds","histogram","Encode call elapsed time including queue and applicable transport.")
        for (b,t,r),(n,s,bins) in vals.items():
            labs={"backend":b,"task":t,"outcome":r}
            for le,count in zip((*BUCKETS,"+Inf"),bins):
                out.append(row(p+"_duration_seconds_bucket",count,le=le,**labs))
            out.extend((row(p+"_duration_seconds_sum",s,**labs),row(p+"_duration_seconds_count",n,**labs)))
        out+=family(p+"_inflight","gauge","Encode calls currently in progress, including waiting.")
        out+= [row(p+"_inflight",inflight.get((b,t),0),backend=b,task=t) for b,t in sorted({k[:2] for k in vals})]
        out+=family(p+"_vectors_total","counter","Successfully generated vectors.")
        out+= [row(p+"_vectors_total",vectors.get((b,t),0),backend=b,task=t) for b,t in sorted({k[:2] for k in vals})]
        return out
def queue_metrics(queue,backend,policy_queue=None):
    with queue._changed:
        sizes=[len(lane) for lane in queue._lanes]
        busy=int(queue._running)
    out=family("voc_embedding_engine_queue_requests","gauge","Outstanding requests per priority lane, including the active request.")
    out += [row("voc_embedding_engine_queue_requests",n,backend=backend,priority=p) for p,n in zip(("p0_query","p1_ticket","p2_policy"),sizes)]
    if policy_queue is not None:
        with policy_queue._changed:
            count = len(policy_queue._lanes[0])
            busy = int(busy or policy_queue._running)
        out.append(row("voc_embedding_engine_queue_requests", count, backend=backend, priority="p0_policy_query"))
    out+=family("voc_embedding_engine_busy","gauge","Whether one text is executing.")
    out.append(row("voc_embedding_engine_busy",busy,backend=backend))
    return out
def cgroup_metrics(component):
    out=[]
    for name,fn,kind,help in [
        ("voc_embedding_container_memory_bytes","memory.current","gauge","Cgroup memory usage including charged cache."),
        ("voc_embedding_container_memory_limit_bytes","memory.max","gauge","Cgroup memory limit when finite.")]:
        try:v=int((Path("/sys/fs/cgroup")/fn).read_text().strip())
        except (ValueError,OSError):continue
        out+=family(name,kind,help)+[row(name,v,component=component)]
    try:
        stats=dict(x.split() for x in Path("/sys/fs/cgroup/cpu.stat").read_text().splitlines())
        for name,key in [("voc_embedding_container_cpu_seconds_total","usage_usec"),("voc_embedding_container_cpu_throttled_seconds_total","throttled_usec")]:
            if key in stats:out+=family(name,"counter","Cgroup cumulative CPU seconds.")+[row(name,int(stats[key])/1e6,component=component)]
    except (ValueError,OSError):pass
    return out
def gateway_state(encoder):
    h=encoder.health()
    out=[]
    for n,typ,desc,val in [
      ("voc_embedding_gateway_ready","gauge","Gateway compatible backend available.",int(h["status"]=="ready")),
      ("voc_embedding_gateway_remote_ready","gauge","Intel passes gateway readiness check.",int(h["remote_ready"])),
      ("voc_embedding_gateway_fallback_ready","gauge","Mac compatible standby ready.",int(h["fallback_ready"])),
      ("voc_embedding_gateway_failovers_total","counter","Transitions away from Intel.",h["failovers"]),
      ("voc_embedding_gateway_failbacks_total","counter","Transitions to Intel, including initial activation.",h["failbacks"]),
      ("voc_embedding_gateway_remote_errors_total","counter","Failed remote inference attempts causing circuit opening.",h["remote_errors"])]:
        out+=family(n,typ,desc)+[row(n,val)]
    out+=family("voc_embedding_gateway_backend","gauge","Current preferred backend as one-hot gauge.")
    out += [row("voc_embedding_gateway_backend",int(h["backend"]==b),backend=b) for b in ("intel","mac","none")]
    with encoder.lock:
        match=encoder.remote_revision_match
    out+=family("voc_embedding_remote_revision_check_known","gauge","A remote revision response was available.")
    out.append(row("voc_embedding_remote_revision_check_known",int(match is not None)))
    out+=family("voc_embedding_remote_revision_match","gauge","Remote revision matched expected; absent when unknown.")
    if match is not None:out.append(row("voc_embedding_remote_revision_match",int(match)))
    out+=family("voc_embedding_model_info","gauge","Loaded or expected embedding revision.")
    out += [row("voc_embedding_model_info",1,component="gateway",revision=h["revision"] or "unavailable"),
            row("voc_embedding_model_info",1,component="mac",revision=encoder.local.key or "unavailable")]
    return out
def intel_state(encoder):
    return family("voc_embedding_model_info","gauge","Loaded embedding revision.")+[row("voc_embedding_model_info",1,component="intel",revision=encoder.key or "unavailable")]
def send_metrics(handler,lines):
    body=("\n".join(lines)+"\n").encode()
    handler.send_response(200)
    handler.send_header("Content-Type","text/plain; version=0.0.4; charset=utf-8")
    handler.send_header("Content-Length",str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)
