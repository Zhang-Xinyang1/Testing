/* Load the active XMC-CP source and field mappings from the service. */
(function () {
  'use strict';

  function apiBase() {
    var base = window.APP_BASE || '/';
    if (base.charAt(base.length - 1) !== '/') base += '/';
    return base;
  }

  async function fetchJson(url) {
    var res = await fetch(url, { cache: 'no-store' });
    if (!res.ok) {
      var body = await res.json().catch(function () { return {}; });
      var error = new Error(body.error || url + ' -> HTTP ' + res.status);
      error.status = res.status;
      throw error;
    }
    return res.json();
  }

  async function load() {
    if (location.protocol === 'file:') throw new Error('请启动 Testing 服务后访问 http://127.0.0.1:8080');
    var base = apiBase();
    var config = await fetchJson(base + 'api/config');
    var data = await fetchJson(base + 'api/data');
    if (!config.production || !data.meta || !data.lots) throw new Error('请连接 XMC-CP 排产服务');
    return { data: data, config: config, mode: 'server' };
  }

  window.DataLoader = { load: load };
})();
