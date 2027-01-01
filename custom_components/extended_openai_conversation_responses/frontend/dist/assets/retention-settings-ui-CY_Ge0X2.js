import{t as e}from"./rolldown-runtime-DK3Fl9T5.js";import{$t as t,I as n,Tn as r}from"./management-core-C6hSRb0G.js";var i=e({bindRetentionSettings:()=>d,renderRetentionSettings:()=>l,usageRetentionDeletionNotice:()=>o}),a=[[`usage_request_retention_days`,`Keep request details for`],[`usage_run_retention_days`,`Keep run details for`]];function o(e){let t=a.flatMap(([t],n)=>{let r=e?.[t],i=n===0?`request details`:`run details`;return!Number.isInteger(r)||r<0?[]:[r===0?`all ${i}`:`${i} older than ${r} days`]});return t.length?`Shorter Usage retention will delete ${t.join(` and `)}. Usage totals will be kept.`:``}function s(e,t,n){let r=e._draft?.[t]??e._result?.config?.[t],i=e._result?.options?.[t]||[],a=!i.some(e=>(e?.value??e)===r),o=i.map(t=>{let n=t?.value??t;return`<option value="${e._e(String(n))}" ${n===r?`selected`:``}>${e._e(t?.label??String(n))}</option>`});return`<div class="setting" data-field="${t}" data-setting data-search="${e._e(`${n} usage history retention details ${t}`.toLowerCase())}">
    <label for="config-${t}">${e._e(n)}</label>
    <select id="config-${t}" data-config="${t}" data-retention-config="${t}" data-type="number">${a?`<option value="" disabled selected>Suspended · History kept</option>`:``}${o.join(``)}</select>
    <small>${t===`usage_request_retention_days`?`Individual provider calls.`:`Completed conversation turns.`}</small>
    <span class="field-error" data-error="${t}"></span>
  </div>`}function c(e){return e._configDirty?r({configuration:!0,pending:!!e._configurationSaving}):``}function l(e){return`<section class="page-intro page-actions"><h1>Usage data retention</h1><button type="button" class="secondary inline-route" data-page="usage-maintenance" data-subsection="usage">Back to usage summary</button></section><div class="content-card retention-surface">
    <section id="config-retention" data-config-section data-search="usage history retention request run details totals">
      <div class="card-heading"><div>
        <h2>Retention periods</h2>
        <p>Set separate periods for request and run details. Saving Disabled immediately deletes existing detailed history of that type. Overall usage totals are kept.</p>
      </div></div>
      <div class="form-grid">
        ${a.map(([t,n])=>s(e,t,n)).join(``)}
      </div>
    </section>
    ${c(e)}
    <span id="save-bar-anchor" class="sr-only"></span>
  </div>`}function u(e){let t=e.shadowRoot,n=t?.querySelector?.(`main #save-config`)?.closest(`.save-bar`);if(!e._configDirty){n?.remove?.();return}n||(t?.querySelector?.(`#save-bar-anchor`)?.insertAdjacentHTML(`beforebegin`,r({configuration:!0,pending:!!e._configurationSaving})),f(e))}function d(e){let t=e.shadowRoot;t&&(t.querySelectorAll(`[data-retention-config]`).forEach(t=>{t.addEventListener(`change`,()=>{let r=t.dataset.retentionConfig;r&&e._draft&&t.value!==``&&(e._draft[r]=Number(t.value),n(e,[r],t,!1),u(e))})}),f(e))}function f(e){let n=e.shadowRoot.querySelector(`#revert-config`);n&&!n.dataset.eocDiscardBound&&(n.dataset.eocDiscardBound=`true`,n.addEventListener(`click`,()=>{!e._configurationSaving&&e._configData?.config&&(t(e),e._eocMainMarkup=null,e._render())}))}export{o as n,i as t};