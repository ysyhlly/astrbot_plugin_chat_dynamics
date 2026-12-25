"""Constrain only the supported local planner. Each operation has its own shape and live IDs."""
from __future__ import annotations

from ..sdk.agency import PLACES, SAFE_CHAIN, SIGNS


def _str(n, lo=1):
    return {"type":"string", "minLength":lo, "maxLength":n}


def _enum(values):
    return {"type":"string", "enum":list(values)}


def _array(item, lo=0, hi=3):
    return {"type":"array","items":item,"minItems":lo,"maxItems":hi}


def _record(**fields):
    return {"type":"object","properties":fields,"additionalProperties":False,"required":list(fields)}


def _form(name, branches):
    return {"type":"json_schema", "json_schema":{"name":name,"strict":True,"schema":{"anyOf":branches}}}


_HOURS = {"type":"integer","minimum":1,"maximum":720}
_BOOL = {"type":"boolean"}
_CUES = _array(_str(10,2),0,4)
_ATTENTION = _record(pull={"type":"integer","minimum":0,"maximum":3},question=_str(40,0), cues=_CUES,
                     plan=_array(_str(25),0,2))


def want(ctx):
    """No tools, addresses, or action menu in the first phase."""
    choices=[]

    def add(key,**fields):
        choices.append(_record(choice={"const":key},**fields))

    add("leave")
    if not ctx.get("lane"):
        add("wander",title=_str(22),text=_str(100))
        if ctx.get("private_notes"):
            add("daydream")
    new={"title":_str(32), "motive":_str(60),"next_step":_str(45), "attention":_ATTENTION,
         "after_hours":_HOURS,"again":_BOOL}
    if ctx.get("active_count",0)<6:
        add("new",**new)
    active=[k for k,g in ctx["goals"].items() if g["status"]=="active"]
    paused=[k for k,g in ctx["goals"].items() if g["status"]=="paused"]
    available=[k for k,g in ctx["goals"].items() if g["status"] in {"active","completed"}]
    if available:
        add("continue",id=_enum(available),reason=_str(45))
    if ctx["goals"]:
        add("drop",id=_enum(ctx["goals"]),reason=_str(45))
    if active:
        add("reshape",id=_enum(active),**new)
        add("pause",id=_enum(active),reason=_str(45),after_hours=_HOURS)
        finished={e["thread_id"] for e in ctx["events"] if e["operation"] in {
            "write","revise","compare","read","wiki_search","continue_project","reflect","take_snapshot",
            "opinion","collect","link","pattern","taste","mood","browse"}}
        done=[k for k in active if ctx["goals"][k]["thread_id"] in finished]
        if done:
            add("finish",id=_enum(done),reason=_str(45))
        if len(active)>1:
            for k in active:
                add("combine",id={"const":k},other_id=_enum(i for i in active if i!=k),motive=_str(55))
    if paused and ctx.get("active_count",0)<6:
        add("resume",id=_enum(paused),reason=_str(45),after_hours=_HOURS,again=_BOOL)
    return _form("agency_want",choices)


def diary(pages):
    return _form("agency_private",[_record(operation={"const":"leave"}),
        _record(operation={"const":"discard"},facet_id=_enum(pages)),
        _record(operation={"const":"reconsider"},facet_id=_enum(pages),topic=_str(24),text=_str(130))])


def how(ctx):
    sources=ctx["sources"]
    proof=ctx.get("experiences",{})
    opts=ctx["ops"]
    branches=[]
    material=_array(_enum(sources),1,3)
    pair=_array(_enum(sources),2,3)
    habit={"topic":_str(24),"text":_str(84),"cues":_CUES,"supports":_array(_enum(proof),2,4)}
    taste={"topic":_str(20),"disposition":_enum(SIGNS),"text":_str(72),"sources":material,"cues":_CUES}
    work={"work_title":_str(32),"text":_str(220)}
    forms={
        "consider":{"text":_str(100)},"compare":{"sources":pair,"text":_str(100)},
        "reflect":{"sources":material,"text":_str(100)},
        "opinion":{"topic":_str(28),"position":_str(90),"reason":_str(45),"sources":material},
        "read":{"sources":_array(_enum(k for k,v in sources.items() if v["kind"]!="group"),1,1)},
        "write":work,"revise":work,"start_project":work,"continue_project":work,
        "open":{"reason":_str(45)},"withdraw":{"reason":_str(45)},
        "offer":{"audience":_enum(ctx.get("targets",{})),"proactive":{"const":True},"reason":_str(55)},
        "distill":{"method_title":_str(35),"guidance":_str(120,10),"supports":_array(_enum(ctx["proof"]),2,4)},
        "wiki_search":{"query":_str(56,3)},"plan_tomorrow":{"text":_str(68)},
        "collect":{"work_title":_str(26),"text":_str(100),"position":_enum(PLACES)},
        "link":{"sources":pair,"text":_str(96)},"browse":{"query":_str(16,2)},
        "redesign":{"object_id":_enum(ctx.get("own",{})),"work_title":_str(26),"text":_str(100)},
        "arrange":{"object_id":_enum(ctx.get("own",{})),"position":_enum(PLACES)},
        "shelve":{"object_id":_enum(ctx.get("own",{}))},"revisit":{"item_id":_enum(ctx.get("library",{}))},
        "pastime":{"topic":_str(22),"text":_str(120)},"pattern":habit,"taste":taste,"mood":taste,
        "forget":{"facet_id":_enum(ctx.get("editable",{}))},
    }
    for op in sorted(opts):
        key={"const":op}
        if op=="reconsider":
            for i,f in ctx["editable"].items():
                pattern = f["kind"]=="pattern"
                if (pattern and "pattern" in opts) or (not pattern and sources):
                    branches.append(_record(operation=key,facet_id={"const":i},**(habit if pattern else taste),after_hours=_HOURS))
            continue
        fields={**forms.get(op,{})}
        if op in {"consider","compare","link"}:
            fields["attention"]=_ATTENTION
        if op in {"write","revise","compare","read","wiki_search","reflect","continue_project","take_snapshot"} and ctx["practices"]:
            fields["method_id"]=_enum(["",*ctx["practices"]])
        if op != "leave":
            fields["after_hours"]=_HOURS
        if op in SAFE_CHAIN and ctx.get("steps_left",0)>1:
            fields["again"]=_BOOL
        branches.append(_record(operation=key,**fields))
    return _form("agency_how",branches)
