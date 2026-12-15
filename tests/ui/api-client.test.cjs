const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {runInNewContext} = require('node:vm');

function client(fetch) {
  const window = {};
  const document = {hidden:false, addEventListener(){}, getElementById(){return null}};
  runInNewContext(readFileSync(join(__dirname,'../../agentops/ui/api.js'),'utf8'),
    {window, document, fetch, Headers, AbortSignal, Date, localStorage:{getItem(){return 'priority'}}});
  return window.agentopsApi;
}

test('parallel tools share one authorization request and keep their own signals', async () => {
  let authorizations = 0, requests = 0;
  const signal = new AbortController().signal;
  const api = client(async (url, options) => {
    if (url.startsWith('/api/launcher')) { ++authorizations; return Response.json({token:'session'}); }
    assert.equal(options.headers.get('X-Launch-Token'),'session');
    assert.equal(options.signal,signal); ++requests; return Response.json({ok:true});
  });
  await Promise.all(Array.from({length:8},()=>api.authorizedFetch('/api/tool',{signal})));
  assert.equal(authorizations,1); assert.equal(requests,8);
});

test('a restarted dashboard refreshes authorization after rejection', async () => {
  let authorizations = 0, requests = 0;
  const api = client(async (url, options) => {
    if (url.startsWith('/api/launcher')) return Response.json({token:'session-'+(++authorizations)});
    ++requests;
    return options.headers.get('X-Launch-Token')==='session-1'
      ? new Response('',{status:403}) : Response.json({ok:true});
  });
  assert.equal((await api.authorizedFetch('/api/tool')).status,200);
  assert.equal(authorizations,2); assert.equal(requests,2);
});

test('an ambiguous mutation failure is never retried', async () => {
  let submissions = 0;
  const api = client(async url => {
    if (url.startsWith('/api/launcher')) return Response.json({token:'session'});
    ++submissions; throw Error('connection lost');
  });
  await assert.rejects(api.authorizedFetch('/api/tool',{method:'POST',body:'{}'}),/connection lost/);
  assert.equal(submissions,1);
});

test('failed authorization does not poison subsequent requests', async () => {
  let attempts = 0;
  const api = client(async url => {
    if (url.startsWith('/api/launcher') && ++attempts===1) return new Response('',{status:503});
    return Response.json({token:'session'});
  });
  await assert.rejects(api.launcher(),/authorization|authentication/i);
  assert.equal((await api.launcher()).token,'session');
});
