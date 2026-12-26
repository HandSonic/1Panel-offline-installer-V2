"""Negative trust and independent-failure tests with invented versions/jobs."""
import copy,json,sys,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from test_resolved_inventory import responses
from test_runtime_contract import runtime,ROOT
from runtime_contract import validate
from runtime_inventory import vendor,plan
from resolved_inventory import ARCHES
from publication_outcomes import products,collect
from upstream_outcomes import verify_jobs,validate as upper_validate

class RuntimeIsolationTests(unittest.TestCase):
 def test_one_vendor_arch_failure_preserves_other_arches_and_requested_failure(self):
  checksum,obs=responses('v2.99.0','stable','official',ARCHES)
  obs['arm64'].update(status=0,bytes=None)
  value=vendor('v2.99.0','stable','official',checksum,obs)
  self.assertEqual(set(value['archives']),set(ARCHES)-{'arm64'})
  self.assertEqual(value['failures'],{'arm64':'Vendor archive endpoint unavailable'})
  self.assertEqual(value['requested_architectures'],list(ARCHES))
 def test_vendor_checksum_failure_is_not_absence_or_failure_of_other_source(self):
  checksum,obs=responses('v2.99.0','stable','enterprise',('amd64','arm64'))
  checksum.update(status=0,body=b'')
  failed=vendor('v2.99.0','stable','enterprise',checksum,obs)
  self.assertEqual(failed['availability'],'failed');self.assertEqual(set(failed['failures']),set(ARCHES))
  v=runtime();i=v['inventory'];i,_=plan(v['version'],v['mode'],v['source_contract'],v['source_contract_sha256'],i['official'],failed,i['docker'],i['compose'])
  self.assertEqual(i['matrix']['official'],v['inventory']['matrix']['official'])
  self.assertEqual(i['matrix']['enterprise-original'],list(ARCHES))
 def test_absent_custom_contract_preserves_independent_vendor_inputs(self):
  v=runtime();v.update(source_contract=None,source_contract_sha256=None,upstream=None,configuration_sources={},custom_failure='Custom source contract authentication failed')
  i=v['inventory'];v['inventory'],_=plan(v['version'],v['mode'],None,None,i['official'],i['enterprise'],i['docker'],i['compose'])
  self.assertIs(validate(v,v['version']),v)
  self.assertEqual(len(v['inventory']['rows']),17)
  v['custom_failure']=''
  with self.assertRaises(ValueError):validate(v,v['version'])
 def test_custom_resolution_failure_and_vendor_network_failure_do_not_mask_each_other(self):
  from resolved_transport import resolve
  def read(url,method='GET'):
   if '/enterprise/' in url:raise OSError('synthetic transient')
   checksum,obs=responses('v2.99.0','stable','official',('amd64','arm64'))
   if url.endswith('checksums.txt'):return {k:v for k,v in checksum.items() if k!='url'}
   return next({k:v for k,v in row.items() if k!='url'} for row in obs.values() if row['url']==url)
  with patch('resolved_transport.public_controls',side_effect=ValueError('bad source contract')):
   v=resolve('v2.99.0','stable',ROOT,read=read)
  self.assertIsNone(v['source_contract']);self.assertEqual(set(v['inventory']['official']['archives']),{'amd64','arm64'})
  self.assertEqual(v['inventory']['enterprise']['availability'],'failed')
 def test_non_utf8_vendor_manifest_fails_only_that_source_without_accepting_valid_lines(self):
  from resolved_transport import resolve
  version='v2.99.0'
  official=responses(version,'stable','official',('amd64','arm64'))
  enterprise=responses(version,'stable','enterprise',('amd64','arm64'))
  damaged=enterprise[0]['body']+b'\n\xff'
  def read(url,method='GET'):
   checksum,obs=enterprise if '/enterprise/' in url else official
   if url.endswith('checksums.txt'):
    return dict(status=checksum['status'],body=damaged if '/enterprise/' in url else checksum['body'])
   return next({k:v for k,v in row.items() if k!='url'} for row in obs.values() if row['url']==url)
  with patch('resolved_transport.public_controls',side_effect=ValueError('unavailable custom source')):
   value=resolve(version,'stable',ROOT,read=read)
  failed=value['inventory']['enterprise']
  self.assertEqual(failed['availability'],'failed')
  self.assertEqual(failed['archives'],{})
  self.assertEqual(set(value['inventory']['official']['archives']),{'amd64','arm64'})
 def test_latest_package_failure_cannot_reuse_old_success(self):
  rows=products({'official':['amd64','arm64']});jobs=[]
  for index,row in enumerate(rows):
   for attempt in (1,2):
    jobs.append({'id':100+index*10+attempt,'name':f'publication_packages ({row["source"]}, {row["arch"]})','run_id':91,'run_attempt':attempt,'head_sha':'a'*40,'status':'completed','conclusion':'failure' if index==1 and attempt==2 else 'success','html_url':f'https://github.com/HandSonic/1Panel-offline-installer-V2/actions/runs/91/job/{100+index*10+attempt}'})
  result=collect(jobs,rows,91,2,'a'*40)
  self.assertEqual([r['status'] for r in result],['success','failure'])
  self.assertEqual([r['producer_run_attempt'] for r in result],[2,2])
  for fault in ('cancelled','skipped','in_progress'):
   wrong=copy.deepcopy(jobs);wrong[-1]['conclusion']=fault
   with self.assertRaises(ValueError):collect(wrong,rows,91,2,'a'*40)

class UpperClient:
 def __init__(self,pr=False):
  self.head='a'*40;self.executed='c'*40 if pr else self.head;self.base='b'*40
  self.run={'id':91,'run_attempt':2,'head_sha':self.head,'status':'completed','conclusion':'failure','path':'.github/workflows/build.yml','event':'pull_request' if pr else 'workflow_dispatch','repository':{'full_name':'HandSonic/1Panel-Build-v2'},'head_repository':{'full_name':'HandSonic/1Panel-Build-v2'},'pull_requests':[{'base':{'sha':self.base},'head':{'sha':self.head}}]}
  names=['tests','prepare','build']+[f'compile ({a})' for a in ARCHES]
  self.jobs=[{'id':i+1,'name':n,'head_sha':self.head,'run_id':91,'run_attempt':2,'status':'completed','conclusion':'failure' if n=='compile (arm64)' else 'success','html_url':f'https://github.com/HandSonic/1Panel-Build-v2/actions/runs/91/job/{i+1}'} for i,n in enumerate(names)]
  outcomes=[{'architecture':a,'status':'failure' if a=='arm64' else 'success','stage':'compile','reason':'synthetic compile failure' if a=='arm64' else '', 'job_id':i+4,'job_url':self.jobs[i+3]['html_url']} for i,a in enumerate(ARCHES)]
  self.manifest={'schema_version':2,'version':'v2.99.0','producer_run_id':91,'producer_run_attempt':2,'producer_head_sha':self.head,'requested_architectures':list(ARCHES),'outcomes':outcomes,'artifacts':[{'architecture':a} for a in ARCHES if a!='arm64']}
  self.merge={'sha':self.executed,'parents':[{'sha':self.base},{'sha':self.head}]}

class UpperOutcomeTests(unittest.TestCase):
 def fixture(self,pr=False):
  c=UpperClient(pr);c.state=c.run
  c.api=lambda *args:json.dumps(c.merge if '/git/commits/' in args[-1] else {'total_count':len(c.jobs),'jobs':c.jobs} if '/jobs?' in args[-1] else c.state)
  c.run=c.api
  return c
 def test_exact_partial_attempt_and_pr_merge_identity(self):
  for pr in (False,True):
   c=self.fixture(pr);self.assertEqual(verify_jobs(c.manifest,'v2.99.0',c.executed,c),[a for a in ARCHES if a!='arm64'])
 def test_shared_failures_cancel_missing_or_undeclared_jobs_reject(self):
  mutations=[lambda c:c.jobs[0].update(conclusion='failure'),lambda c:c.state.update(conclusion='cancelled'),lambda c:c.jobs.pop(),lambda c:c.jobs[2].update(run_attempt=1),lambda c:c.jobs[0].update(head_sha='f'*40),lambda c:c.manifest['outcomes'].pop(),lambda c:c.manifest['artifacts'].append({'architecture':'arm64'}),lambda c:c.jobs.append(dict(c.jobs[0],id=99,name='unknown',conclusion='failure'))]
  for mutate in mutations:
   c=self.fixture();mutate(c)
   with self.assertRaises(ValueError):verify_jobs(c.manifest,'v2.99.0',c.executed,c)
 def test_rerun_inherits_prior_success_but_latest_execution_and_exact_build_win(self):
  c=self.fixture()
  for job in c.jobs:
   if job['name'] not in ('build','compile (arm64)'):job['run_attempt']=1
  arm=next(job for job in c.jobs if job['name']=='compile (arm64)')
  old=dict(arm,id=99,run_attempt=1,conclusion='success',html_url=f'https://github.com/HandSonic/1Panel-Build-v2/actions/runs/91/job/99')
  c.jobs.extend([old,dict(arm,id=100,run_attempt=3,conclusion='success')])
  self.assertEqual(verify_jobs(c.manifest,'v2.99.0',c.executed,c),[a for a in ARCHES if a!='arm64'])
  row=next(row for row in c.manifest['outcomes'] if row['architecture']=='arm64')
  row.update(status='success',reason='',job_id=old['id'],job_url=old['html_url'])
  c.manifest['artifacts']=[{'architecture':a} for a in ARCHES]
  with self.assertRaises(ValueError):verify_jobs(c.manifest,'v2.99.0',c.executed,c)
 def package_fixture(self,partial=True):
  c=self.fixture();c.manifest['outcome_source']='package-step'
  for job in c.jobs:job['conclusion']='success'
  c.jobs.append(dict(c.jobs[2],id=99,name='matrix_status',conclusion='failure' if partial else 'success'))
  c.state['conclusion']='failure' if partial else 'success'
  for row in c.manifest['outcomes']:
   if row['status']=='failure':row.update(reason='Package step failure' if partial else '',status='failure' if partial else 'success')
  c.manifest['artifacts']=[{'architecture':row['architecture']} for row in c.manifest['outcomes'] if row['status']=='success']
  return c
 def test_prior_unexpanded_compile_is_not_an_extra_architecture(self):
  c=self.package_fixture(False)
  placeholder=dict(c.jobs[0],id=100,name='compile (${{ matrix.arch }})',run_attempt=1,
                   conclusion='skipped',steps=[],runner_id=None,runner_name=None,
                   labels=['ubuntu-latest'],completed_at='2030-01-01T00:00:00Z')
  c.jobs.append(placeholder)
  for created in ('2030-01-01T00:00:00Z','2030-01-01T00:00:01Z'):
   placeholder['created_at']=created
   self.assertEqual(verify_jobs(c.manifest,'v2.99.0',c.executed,c),list(ARCHES))
  placeholder.pop('created_at')
  for change in (dict(run_attempt=2),dict(name='compile (unknown)'),dict(status='in_progress'),
                 dict(conclusion='failure'),dict(steps=[{'name':'Package'}]),dict(runner_id=7),
                 dict(runner_name='hosted'),dict(run_id=92),dict(head_sha='f'*40),dict(id=1)):
   c.jobs[-1]=dict(placeholder,**change)
   with self.subTest(change=change),self.assertRaises(ValueError):
    verify_jobs(c.manifest,'v2.99.0',c.executed,c)
  for missing in ('steps','runner_id'):
   c.jobs[-1]={k:v for k,v in placeholder.items() if k!=missing}
   with self.subTest(missing=missing),self.assertRaises(ValueError):
    verify_jobs(c.manifest,'v2.99.0',c.executed,c)
  c.jobs[-1]=placeholder
  c.jobs.append(dict(placeholder,id=101))
  with self.assertRaisesRegex(ValueError,'Duplicate upper job execution'):
   verify_jobs(c.manifest,'v2.99.0',c.executed,c)
  c.jobs.pop()
  c.jobs[3].update(conclusion='skipped',steps=[],runner_id=None)
  with self.assertRaisesRegex(ValueError,'exact terminal compile job'):
   verify_jobs(c.manifest,'v2.99.0',c.executed,c)
  c.jobs.pop(3)
  with self.assertRaisesRegex(ValueError,'Upper architecture jobs differ'):
   verify_jobs(c.manifest,'v2.99.0',c.executed,c)
 def test_package_step_outcomes_bind_successful_jobs_and_final_status_gate(self):
  for partial in (False,True):
   c=self.package_fixture(partial)
   self.assertEqual(verify_jobs(c.manifest,'v2.99.0',c.executed,c),[row['architecture'] for row in c.manifest['artifacts']])
  faults=(lambda c:c.manifest.update(outcome_source='unknown'),
          lambda c:c.manifest['outcomes'][1].update(reason='GitHub job failure'),
          lambda c:c.jobs[4].update(conclusion='failure'),
          lambda c:c.jobs.pop(),lambda c:c.jobs[-1].update(conclusion='success'),
          lambda c:c.jobs[-1].update(run_attempt=1),
          lambda c:c.jobs.append(dict(c.jobs[0],id=100,name='unknown',conclusion='failure')))
  for mutate in faults:
   c=self.package_fixture();mutate(c)
   with self.assertRaises(ValueError):verify_jobs(c.manifest,'v2.99.0',c.executed,c)
  for selection in ([],['amd64','amd64'],['amd64','unknown'],['amd64',None]):
   c=self.package_fixture();c.manifest['requested_architectures']=selection
   with self.subTest(selection=selection),self.assertRaises(ValueError):upper_validate(c.manifest,'v2.99.0')
 def test_copied_success_preserves_original_execution_identity_only_with_exact_metadata(self):
  def copied_fixture():
   c=self.package_fixture(False)
   old=c.jobs[3]
   old.update(run_attempt=1,created_at='2030-01-02T03:00:00Z',started_at='2030-01-02T03:00:01Z',
              completed_at='2030-01-02T03:00:02Z',runner_id=71,runner_name='hosted-runner',
              runner_group_id=0,runner_group_name='GitHub Actions',labels=['ubuntu-latest'],
              steps=[{'name':'Package','status':'completed','conclusion':'success'}])
   copied=copy.deepcopy(old)
   copied.update(id=88,run_attempt=2,created_at='2030-01-02T04:00:00Z',runner_group_id=None,
                 html_url='https://github.com/HandSonic/1Panel-Build-v2/actions/runs/91/job/88')
   c.jobs.append(copied)
   return c,old,copied
  c,_,_=copied_fixture()
  self.assertEqual(verify_jobs(c.manifest,'v2.99.0',c.executed,c),list(ARCHES))
  for fault in ('different-step','different-runner','failure','missing-original','real-new-execution'):
   c,old,copied=copied_fixture()
   if fault=='different-step':copied['steps'][0]['name']='Different execution'
   if fault=='different-runner':copied['runner_id']+=1
   if fault=='failure':copied['conclusion']='failure'
   if fault=='missing-original':c.jobs.remove(old)
   if fault=='real-new-execution':copied['created_at']='2030-01-02T03:00:00Z'
   with self.subTest(fault=fault),self.assertRaises(ValueError):
    verify_jobs(c.manifest,'v2.99.0',c.executed,c)
 def test_receipt_validation_is_bound_to_exact_attempt_job_and_marker(self):
  from resolved_transport import verify_current_validation
  proof={'workflow_run_id':91,'workflow_run_attempt':2,'workflow_commit':'a'*40}
  job={'id':77,'name':'publication_prepare','run_id':91,'run_attempt':2,'head_sha':'a'*40,'status':'completed','conclusion':'success'}
  class Client:
   def run(self,*args):
    assert '/attempts/2/jobs?' in args[-1]
    return json.dumps({'total_count':1,'jobs':[job]})
  with patch('resolved_transport.read_job_log',return_value='VERIFIED_RELEASE_RECEIPT_SHA256='+'d'*64+'\n'):
   verify_current_validation(Client(),proof,'d'*64)
   for field,value in [('run_attempt',1),('head_sha','b'*40),('run_id',92),('status','in_progress')]:
    before=job[field];job[field]=value
    with self.assertRaises(ValueError):verify_current_validation(Client(),proof,'d'*64)
    job[field]=before
  with patch('resolved_transport.read_job_log',return_value='VERIFIED_RELEASE_RECEIPT_SHA256='+'e'*64+'\n'):
   with self.assertRaises(ValueError):verify_current_validation(Client(),proof,'d'*64)
 def test_pr_head_is_not_executed_merge_and_parents_cannot_drift(self):
  for parents in (['b'*40,'f'*40],['a'*40,'b'*40],['a'*40]):
   c=self.fixture(True);c.merge['parents']=[{'sha':p} for p in parents]
   with self.assertRaises(ValueError):verify_jobs(c.manifest,'v2.99.0',c.executed,c)

if __name__=='__main__':unittest.main()
