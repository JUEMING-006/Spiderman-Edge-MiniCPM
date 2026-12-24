"""Trusted local workflow fixtures. No model, network or device access."""
from ..decision.rules import CheckConfig
from .workflow import Workflow


def replay_workflow(payload, store):
    if not isinstance(payload,dict) or set(payload)!={'case_id','config','steps'}:
        raise ValueError('workflow replay requires case_id, config and steps')
    if not isinstance(payload['config'],dict) or not isinstance(payload['steps'],list) or not payload['steps']:
        raise ValueError('invalid workflow config or steps')
    try:
        config=CheckConfig(**payload['config'])
    except TypeError as exc:
        raise ValueError('invalid workflow configuration') from exc
    allowed={'observe':{'kind','at_ms','observation','evidence_id','scope'},
             'confirm':{'kind','at_ms','actor'},'handled':{'kind','at_ms','actor'},
             'cancel':{'kind','at_ms','actor'}}
    previous=-1
    for step in payload['steps']:
        if not isinstance(step,dict) or not isinstance(step.get('kind'),str) or step['kind'] not in allowed:
            raise ValueError('unknown workflow replay step')
        if set(step)!=allowed[step['kind']] or type(step['at_ms']) is not int or step['at_ms']<previous:
            raise ValueError('invalid workflow replay fields or time order')
        previous=step['at_ms']
    clock=[payload['steps'][0]['at_ms']]
    flow=Workflow(store,clock=lambda:clock[0])
    key=payload['case_id']
    flow.create(key,config)
    for step in payload['steps']:
        clock[0]=step['at_ms']
        if step['kind']=='observe':
            flow.observe(key,step['observation'],evidence_id=step['evidence_id'],scope=step['scope'])
        else:
            getattr(flow,step['kind'])(key,actor=step['actor'])
    return flow.get(key)
