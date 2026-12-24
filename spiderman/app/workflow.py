"""Persistent human handling and verification, independent of device execution."""
from dataclasses import asdict, replace
import json
import sqlite3

from .controller import now_ms
from .run_store import SqliteRunStore
from ..decision.rules import CheckConfig, DecisionContext, RulePolicy
from ..protocol import validate


class SqliteWorkflowStore:
    def __init__(self, path, *, readonly=False):
        self.db=SqliteRunStore(path,readonly=readonly)
        try:
            if not readonly:
                with self.db.connection:
                    self.db.connection.execute('CREATE TABLE IF NOT EXISTS workflows '
                        '(case_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, payload TEXT NOT NULL)')
        except Exception:
            self.db.close()
            raise

    def create(self, case):
        try:
            with self.db.connection:
                self.db.connection.execute('INSERT INTO workflows VALUES (?,?,?)',
                    (case['case_id'],case['revision'],json.dumps(case,ensure_ascii=False,allow_nan=False)))
        except sqlite3.IntegrityError:
            raise ValueError('duplicate workflow case') from None
        return case

    def get(self, case_id):
        row=self.db.connection.execute('SELECT payload FROM workflows WHERE case_id=?',(case_id,)).fetchone()
        if row is None:
            raise ValueError('unknown workflow case')
        return json.loads(row[0])

    def save(self, case):
        updated={**case,'revision':case['revision']+1}
        with self.db.connection:
            result=self.db.connection.execute('UPDATE workflows SET revision=?,payload=? '
                'WHERE case_id=? AND revision=?', (updated['revision'],
                json.dumps(updated,ensure_ascii=False,allow_nan=False),case['case_id'],case['revision']))
            if result.rowcount != 1:
                raise ValueError('workflow changed; reload current state before retrying')
        return updated

    def close(self): self.db.close()
    def __enter__(self): return self
    def __exit__(self,*exc): self.close()


class Workflow:
    def __init__(self, store, *, clock=now_ms, backend=None):
        self.store,self.clock,self.backend=store,clock,backend

    def get(self, case_id): return self.store.get(case_id)

    @staticmethod
    def _text(value):
        if not isinstance(value,str) or not value.strip():
            raise ValueError('identifier or actor must be a nonempty string')

    def create(self, case_id, config):
        self._text(case_id)
        if not isinstance(config,CheckConfig): raise ValueError('expected CheckConfig')
        return self.store.create({'case_id':case_id,'config':asdict(config),'revision':0,
            'state':'awaiting_observation','verification_after_ms':None,'evidence':[],
            'history':[{'event':'created','at_ms':self.clock()}]})

    @staticmethod
    def _active(case):
        if case['state'] in ('resolved','cancelled'):
            raise ValueError('workflow case is terminal')

    def observe(self, case_id, observation, *, evidence_id, scope):
        self._text(evidence_id)
        obs=validate(observation,'observation')
        case=self.get(case_id)
        config=CheckConfig(**case['config'])
        if not isinstance(scope,(tuple,list)) or tuple(scope)!=(config.scene_id,config.check_id,config.revision):
            raise ValueError('observation scope does not match saved configuration')
        for previous in case['evidence']:
            if previous['evidence_id']==evidence_id:
                if previous['observation']!=obs: raise ValueError('conflicting evidence identity')
                return case
            if previous['observation']['task_id']==obs['task_id']:
                raise ValueError('new evidence requires a new collection task')
        self._active(case)
        if case['state']=='handling': raise ValueError('record handling completion before verification')
        if case.get('last_observed_at_ms') is not None and obs['observed_at_ms']<=case['last_observed_at_ms']:
            raise ValueError('out-of-order observation cannot replace newer evidence')
        if case['verification_after_ms'] is not None and obs['observed_at_ms']<=case['verification_after_ms']:
            raise ValueError('verification evidence must be captured after handling')
        ctx=DecisionContext(obs['task_id'],config.scene_id,config.check_id,config.revision)
        # Judge compliance independently of whether any device action is configured.
        # Control grants remain exclusively in the existing execution path.
        advisory=replace(config,action=None,device_id=None)
        decision=RulePolicy(advisory,lambda:ctx,clock=self.clock,backend=self.backend).decide(obs,())
        if (obs['source']==config.source and obs['observed_at_ms']<=self.clock()
                and self.clock()<obs['observed_at_ms']+config.max_age_ms):
            case['last_observed_at_ms']=obs['observed_at_ms']
        case['evidence'].append({'evidence_id':evidence_id,'observation':obs.copy()})
        case['history'].append({'event':'observation','at_ms':self.clock(),'evidence_id':evidence_id,
                                'decision':asdict(decision)})
        if decision.outcome=='record' and decision.reason=='match' and obs['intent']=='report_marker':
            # Refreshing expired evidence must not bypass handling an open alert.
            alerted = any(event.get('decision', {}).get('outcome') == 'notify'
                          for event in case['history'])
            if alerted and case['verification_after_ms'] is None:
                case['state']='awaiting_confirmation'
            else:
                case['state']='resolved'
        elif decision.outcome=='notify':
            case['state']='awaiting_confirmation'
            case['verification_after_ms']=None
        else:
            case['state']='awaiting_verification' if case['verification_after_ms'] is not None else 'needs_review'
        return self.store.save(case)

    def confirm(self, case_id, *, actor):
        self._text(actor)
        case=self.get(case_id);self._active(case)
        if case['state']!='awaiting_confirmation': raise ValueError('case is not awaiting confirmation')
        obs=case['evidence'][-1]['observation'];config=CheckConfig(**case['config'])
        if self.clock()<obs['observed_at_ms'] or self.clock()>=obs['observed_at_ms']+config.max_age_ms:
            raise ValueError('confirmation evidence expired; collect fresh evidence')
        case['state']='handling'
        case['history'].append({'event':'confirmed','actor':actor,'at_ms':self.clock()})
        return self.store.save(case)

    def handled(self, case_id, *, actor):
        self._text(actor)
        case=self.get(case_id);self._active(case)
        if case['state']!='handling': raise ValueError('case is not being handled')
        if self.clock()<case['history'][-1]['at_ms']:
            raise ValueError('clock moved backwards during handling')
        case['state']='awaiting_verification'
        case['verification_after_ms']=self.clock()
        case['history'].append({'event':'handled','actor':actor,'at_ms':self.clock()})
        return self.store.save(case)

    def cancel(self, case_id, *, actor):
        self._text(actor)
        case=self.get(case_id)
        if case['state']=='cancelled':return case
        self._active(case)
        case['state']='cancelled'
        case['history'].append({'event':'cancelled','actor':actor,'at_ms':self.clock()})
        return self.store.save(case)
