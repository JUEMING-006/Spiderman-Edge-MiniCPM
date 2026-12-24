"""Strict versioned local configuration. These are not wire messages."""
from copy import deepcopy
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError


TEXT={'type':'string','minLength':1,'pattern':r'\S'}
ID={**TEXT,'pattern':r'^[A-Za-z0-9_-]{1,80}$'}
TIME={'type':'integer','minimum':0}


def obj(properties, required=None):
    return {'type':'object','properties':properties,'required':list(properties) if required is None else required,
            'additionalProperties':False}


ACTION=obj({'device_role':ID,'capability':{'enum':['indicator.on','indicator.off','indicator.read','sample.inspect']}})
CHECK=obj({'check_id':ID,'label':TEXT,'target':TEXT,'source_role':ID,'expected_state':TEXT,
           'required':{'type':'boolean'},'max_age_ms':{'type':'integer','minimum':1},'owner':TEXT,
           'action':ACTION},['check_id','label','target','source_role','expected_state','required','max_age_ms','owner'])
SCENE=obj({'version':{'const':'1'},'scene_id':ID,'revision':ID,'checks':{'type':'array','minItems':1,'items':CHECK}})
DEPLOYMENT=obj({'version':{'const':'1'},'deployment_id':ID,'revision':ID,
    'sources':{'type':'object','propertyNames':ID,'additionalProperties':ID},
    'device_roles':{'type':'object','propertyNames':ID,'additionalProperties':{'anyOf':[ID,{'type':'null'}]}}})
OBS=obj({'check_id':ID,'evidence_id':ID,'task_id':ID,'source_id':ID,'observed_at_ms':TIME,
         'evidence_ref':TEXT,'finding':{'enum':['known','uncertain','error']},'observed_state':TEXT,'detail':TEXT},
        ['check_id','evidence_id','task_id','source_id','observed_at_ms','evidence_ref','finding','detail'])
OBS['allOf']=[{'if':{'properties':{'finding':{'const':'known'}}},
               'then':{'required':['observed_state']},'else':{'not':{'required':['observed_state']}}}]
BATCH=obj({'version':{'const':'1'},'inspection_id':ID,'scene_id':ID,'scene_revision':ID,
    'deployment_id':ID,'deployment_revision':ID,'observations':{'type':'array','items':OBS},
    'exceptions':{'type':'array','items':obj({'check_id':ID,'until_ms':TIME,'reason':TEXT,'actor':TEXT})}})
SCHEMAS={'scene':SCENE,'deployment':DEPLOYMENT,'batch':BATCH}
for schema in SCHEMAS.values(): Draft202012Validator.check_schema(schema)


def validated(kind, payload):
    try:
        Draft202012Validator(SCHEMAS[kind]).validate(payload)
    except ValidationError as exc:
        path='.'.join(map(str,exc.absolute_path)) or '$'
        raise ValueError(f'{kind}.{path}: {exc.message}') from None
    return deepcopy(payload)


def unique(rows, key):
    result={}
    for row in rows:
        if row[key] in result: raise ValueError('duplicate '+key)
        result[row[key]]=row
    return result
