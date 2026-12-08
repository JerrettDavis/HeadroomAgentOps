import json
import shutil
import subprocess
import unittest
from pathlib import Path

import yaml


class BotAutomergeTests(unittest.TestCase):
    @unittest.skipUnless(
        shutil.which("node"), "Node is required to execute the workflow script"
    )
    def test_protected_branch_uses_supported_graphql_variables_and_head_guard(self):
        workflow = yaml.safe_load(
            Path(".github/workflows/bot-automerge.yml").read_text()
        )
        script = workflow["jobs"]["enable"]["steps"][0]["with"]["script"]
        harness = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const name = 'JerrettDavis/HeadroomAgentOps';
const sha = 'a'.repeat(40);
const pr = {number:1,node_id:'PR_test',state:'open',draft:false,user:{type:'Bot'},
  head:{sha,repo:{full_name:name}},base:{ref:'main',repo:{full_name:name}}};
const checks = async () => [{status:'completed',conclusion:'success'}];
const runs = async () => ['ci.yml','security.yml'].map((path,i) => ({
  id:i+1,workflow_id:i+1,event:'pull_request',path:'.github/workflows/'+path,
  status:'completed',conclusion:'success'}));
let calls = 0;
const github = {rest:{repos:{get:async()=>({data:{owner:{type:'User'},fork:false,
  archived:false,default_branch:'main',allow_squash_merge:true}}),
  getBranch:async()=>({data:{protected:true}}),listCommitStatusesForRef:async()=>[]},
  pulls:{get:async()=>({data:pr})},checks:{listForRef:checks},
  actions:{listWorkflowRunsForRepo:runs}},paginate:async(fn)=>fn(),
  graphql:async(query,variables)=>{
    assert.ok(!Object.hasOwn(variables,'method'), 'Octokit reserves the method option');
    assert.equal(variables.mergeMethod,'SQUASH');
    assert.equal(variables.sha,sha);
    assert.match(query,/expectedHeadOid:\s*\$sha/);
    assert.match(query,/mergeMethod:\s*\$mergeMethod/);
    calls++;
  }};
const context = {repo:{owner:'JerrettDavis',repo:'HeadroomAgentOps'},
  eventName:'pull_request_target',payload:{pull_request:{number:1}}};
vm.runInNewContext('(async()=>{'+SCRIPT+'})()', {github,context,core:{info:()=>{}}})
  .then(()=>assert.equal(calls,1)).catch(error=>{console.error(error);process.exitCode=1;});
"""
        harness = "const SCRIPT = " + json.dumps(script) + ";\n" + harness
        result = subprocess.run(
            ["node", "-e", harness], capture_output=True, text=True, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(
        shutil.which("node"), "Node is required to execute the workflow script"
    )
    def test_clean_protected_branch_and_automerge_race(self):
        workflow = yaml.safe_load(
            Path(".github/workflows/bot-automerge.yml").read_text()
        )
        script = workflow["jobs"]["enable"]["steps"][0]["with"]["script"]
        harness = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const name = 'JerrettDavis/HeadroomAgentOps';
const sha = 'a'.repeat(40);
const makePr = state => ({number:1,node_id:'PR_test',state:'open',draft:false,
  user:{type:'Bot'},mergeable:state === 'clean',mergeable_state:state,
  head:{sha,repo:{full_name:name}},base:{ref:'main',repo:{full_name:name}}});
const context = {repo:{owner:'JerrettDavis',repo:'HeadroomAgentOps'},
  eventName:'pull_request_target',payload:{pull_request:{number:1}}};
async function run(mode) {
  let gets = 0, merges = 0, graphqlCalls = 0;
  const checks = async () => [{status:mode === 'pending' ? 'in_progress' : 'completed',
    conclusion:'success'}];
  const runs = async () => ['ci.yml','security.yml'].map((path,i) => ({
    id:i+1,workflow_id:i+1,event:'pull_request',path:'.github/workflows/'+path,
    status:'completed',conclusion:'success'}));
  const github = {rest:{repos:{get:async()=>({data:{owner:{type:'User'},fork:false,
    archived:false,default_branch:'main',allow_squash_merge:true}}),
    getBranch:async()=>({data:{protected:true}}),listCommitStatusesForRef:async()=>[]},
    pulls:{get:async()=>{
      gets++;
      const state = mode === 'blocked' || mode === 'other-error' || mode === 'multiple-errors' ||
        (mode.startsWith('race') && gets < 3) ? 'blocked' : 'clean';
      const pr = makePr(state);
      if ((mode === 'changed' && gets === 2) ||
          (mode === 'race-changed' && gets === 3)) pr.head.sha = 'b'.repeat(40);
      return {data:pr};
    },
      merge:async(args)=>{assert.equal(args.sha,sha);assert.equal(args.merge_method,'squash');merges++;}},
    checks:{listForRef:checks},actions:{listWorkflowRunsForRepo:runs}},
    paginate:async(fn)=>fn(),graphql:async()=>{
      graphqlCalls++;
      if (mode.startsWith('race')) throw {errors:[{message:'Pull request Pull request is in clean status'}]};
      if (mode === 'other-error') throw new Error('unexpected error');
      if (mode === 'multiple-errors') throw {errors:[{message:'Pull request Pull request is in clean status'},
        {message:'another error'}]};
    }};
  const execution = vm.runInNewContext('(async()=>{'+SCRIPT+'})()', {github,context,core:{info:()=>{}}});
  if (['race-changed','other-error','multiple-errors'].includes(mode)) await assert.rejects(execution);
  else await execution;
  assert.equal(merges, ['clean','race'].includes(mode) ? 1 : 0);
  assert.equal(graphqlCalls, ['race','race-changed','blocked','other-error','multiple-errors'].includes(mode) ? 1 : 0);
}
(async()=>{for(const mode of ['clean','race','pending','blocked','changed','race-changed','other-error','multiple-errors']) await run(mode);})()
  .catch(error=>{console.error(error);process.exitCode=1;});
"""
        harness = "const SCRIPT = " + json.dumps(script) + ";\n" + harness
        result = subprocess.run(
            ["node", "-e", harness], capture_output=True, text=True, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
