/* One authorization session per dashboard; ambiguous mutations are never retried. */
(() => {
  let info, pending, token, fetchedAt = 0, view = 'priority';
  try { view = localStorage.getItem('agentops-view') || view; } catch {}
  document.addEventListener('agentops-view', event => { view = event.detail.view; });

  async function launcher({fresh = false} = {}) {
    if (pending) return pending;
    if (!fresh && info && Date.now() - fetchedAt < 1000) return info;
    pending = (async () => {
      const response = await fetch('/api/launcher?compact=1', {signal: AbortSignal.timeout(15000)});
      if (!response.ok) throw Error('Dashboard authorization unavailable. Refresh and try again.');
      const result = await response.json();
      const value = result.token || result.launch_token;
      if (typeof value !== 'string' || !value) throw Error('Dashboard authorization unavailable. Refresh and try again.');
      info = result; token = value; fetchedAt = Date.now();
      return result;
    })();
    try { return await pending; } finally { pending = null; }
  }

  async function authorizedFetch(path, options = {}) {
    if (!token) await launcher();
    const used = token;
    const send = () => {
      const headers = new Headers(options.headers);
      headers.set('X-Launch-Token', token);
      return fetch(path, {...options, headers});
    };
    const response = await send();
    if (response.status !== 403) return response;
    // The server rejects an invalid token before entering any action handler.
    // Never retry a timeout, disconnect or other ambiguous submission failure.
    if (used === token) await launcher({fresh: true});
    return send();
  }

  const isView = expected => view === expected;
  const shouldPoll = expected => isView(expected) && !document.hidden &&
    document.getElementById('auto')?.getAttribute('aria-pressed') !== 'false';
  window.agentopsApi = {launcher, authorizedFetch, isView, shouldPoll};
})();
