"""Evaluate local checklist facts, without collecting data or submitting actions."""
from collections import Counter
from .checklist_config import validated, unique
from ..decision.rules import RuleBackend, Judgment, JudgmentRequest
from ..protocol import validate


def evaluate(scene, deployment, batch, *, now_ms, devices=(), backend=None):
    if type(now_ms) is not int or now_ms<0: raise ValueError('now_ms must be a nonnegative integer')
    scene=validated('scene',scene);deployment=validated('deployment',deployment);batch=validated('batch',batch)
    checks=unique(scene['checks'],'check_id')
    if not any(c['required'] for c in checks.values()): raise ValueError('at least one required check is needed')
    for field,expected in (('scene_id',scene['scene_id']),('scene_revision',scene['revision']),
                           ('deployment_id',deployment['deployment_id']),('deployment_revision',deployment['revision'])):
        if batch[field]!=expected: raise ValueError('batch scope mismatch: '+field)
    observations=unique(batch['observations'],'check_id');exceptions=unique(batch['exceptions'],'check_id')
    if (observations.keys() | exceptions.keys())-checks.keys(): raise ValueError('unknown check_id')
    captures={}
    for obs in observations.values():
        capture=(obs['source_id'],obs['observed_at_ms'],obs['evidence_ref'])
        if obs['evidence_id'] in captures and captures[obs['evidence_id']]!=capture:
            raise ValueError('conflicting evidence identity')
        captures[obs['evidence_id']]=capture
    descriptors={};device_errors=[]
    for device in devices:
        try: info=validate(device.describe(),'device')
        except (OSError,ValueError) as exc:
            device_errors.append(str(exc));continue
        if info['device_id'] in descriptors: raise ValueError('duplicate actual device identity')
        descriptors[info['device_id']]=info
    backend=backend if backend is not None else RuleBackend()
    items=[]
    for key,check in checks.items():
        obs=observations.get(key);exception=exceptions.get(key)
        source=deployment['sources'].get(check['source_role'])
        item={'check_id':key,'label':check['label'],'target':check['target'],'required':check['required'],
              'owner':check['owner'],'status':'review','reason':'missing_observation','observation':obs}
        if source is None: item['reason']='source_unbound'
        elif obs is not None:
            if obs['source_id']!=source: item['reason']='wrong_source'
            elif obs['observed_at_ms']>now_ms: item['reason']='future_evidence'
            elif now_ms>=obs['observed_at_ms']+check['max_age_ms']: item['reason']='stale_evidence'
            elif obs['finding']!='known': item['reason']=obs['finding']
            elif exception is not None and exception['until_ms']>now_ms:
                item.update(status='exempt',reason='active_exception',exception=exception)
            else:
                try:
                    judgment=backend.judge(JudgmentRequest(obs['observed_state'],check['expected_state'],obs['detail']))
                    if (not isinstance(judgment,Judgment) or judgment.outcome not in ('match','mismatch','review')
                            or not isinstance(judgment.reason,str) or not judgment.reason.strip()
                            or not isinstance(judgment.backend,str) or not judgment.backend.strip()):
                        raise ValueError('invalid judgment')
                    item.update(status={'match':'normal','mismatch':'abnormal','review':'review'}[judgment.outcome],
                                reason=judgment.outcome,backend=judgment.backend,judgment_reason=judgment.reason)
                except (OSError,ValueError): item['reason']='backend_error'
        if 'action' in check:
            action=check['action'];device_id=deployment['device_roles'].get(action['device_role'])
            info=descriptors.get(device_id)
            available=info is not None and action['capability'] in info['capabilities']
            item['action_option']={**action,'device_id':device_id,'available':available,
                'authorization':'required','reason':('capability_verified' if available else
                    'unbound' if device_id is None else 'device_unavailable' if info is None else 'unsupported_capability')}
        items.append(item)
    pending=[item for item in items if item['required'] and item['status'] not in ('normal','exempt')]
    status='needs_attention' if any(i['status']=='abnormal' for i in pending) else 'needs_review' if pending else 'passed'
    counts=Counter(i['status'] for i in items)
    return {'version':'1','inspection_id':batch['inspection_id'],'scene_id':scene['scene_id'],
        'scene_revision':scene['revision'],'deployment_id':deployment['deployment_id'],
        'deployment_revision':deployment['revision'],'evaluated_at_ms':now_ms,'status':status,
        'counts':{key:counts[key] for key in ('normal','abnormal','exempt','review')},'items':items,
        'pending_check_ids':[i['check_id'] for i in pending],
        'optional_warnings':[i['check_id'] for i in items if not i['required'] and i['status'] in ('abnormal','review')],
        'device_errors':device_errors,'execution_requested':False}
