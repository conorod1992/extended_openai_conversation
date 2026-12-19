import{Ct as e,I as t}from"./management-core-Bi4qDldn.js";import{_ as n}from"./management-page-drafts-CVcU-iZT.js";var r=[[`usage_request_retention_days`,`Keep request details for`],[`usage_run_retention_days`,`Keep run details for`]];function i(e){let t=r.flatMap(([t],n)=>{let r=e?.[t],i=n===0?`request details`:`run details`;return!Number.isInteger(r)||r<0?[]:[r===0?`all ${i}`:`${i} older than ${r} days`]});return t.length?`Shorter Usage retention will delete ${t.join(` and `)}. Usage totals will be kept.`:``}function a(e,t,n){let r=e._draft?.[t]??e._result?.config?.[t],i=e._result?.options?.[t]||[],a=!i.some(e=>(e?.value??e)===r),o=i.map(t=>{let n=t?.value??t;return`<option value="${e._e(String(n))}" ${n===r?`selected`:``}>${e._e(t?.label??String(n))}</option>`});return`<div class="setting" data-field="${t}" data-setting data-search="${e._e(`${n} usage history retention details ${t}`.toLowerCase())}">
    <label for="config-${t}">${e._e(n)}</label>
    <select id="config-${t}" data-config="${t}" data-retention-config="${t}" data-type="number">${a?`<option value="" disabled selected>Suspended · History kept</option>`:``}${o.join(``)}</select>
    <small>${t===`usage_request_retention_days`?`Individual provider calls.`:`Completed conversation turns.`}</small>
    <span class="field-error" data-error="${t}"></span>
  </div>`}function o(t){return t._configDirty?e({configuration:!0,pending:!!t._configurationSaving}):``}function s(e){return`<section class="page-intro"><h1>Usage</h1><button type="button" class="quiet inline-route" data-page="usage-maintenance" data-subsection="usage">Back to usage summary</button></section><div class="content-card retention-surface">
    <section id="config-retention" data-config-section data-search="usage history retention request run details totals">
      <div class="card-heading"><div>
        <h2>Retention periods</h2>
        <p>Set separate periods for request and run details. Saving Disabled immediately deletes existing detailed history of that type. Overall usage totals are kept.</p>
      </div></div>
      <div class="form-grid">
        ${r.map(([t,n])=>a(e,t,n)).join(``)}
      </div>
    </section>
    ${o(e)}
    <span id="save-bar-anchor" class="sr-only"></span>
  </div>`}function c(t){let n=t.shadowRoot,r=n?.querySelector?.(`main #save-config`)?.closest(`.save-bar`);if(!t._configDirty){r?.remove?.();return}r||(n?.querySelector?.(`#save-bar-anchor`)?.insertAdjacentHTML(`beforebegin`,e({configuration:!0,pending:!!t._configurationSaving})),u(t))}function l(e){let t=e.shadowRoot;t&&(t.querySelectorAll(`[data-retention-config]`).forEach(t=>{t.addEventListener(`change`,()=>{let r=t.dataset.retentionConfig;r&&e._draft&&t.value!==``&&(e._draft[r]=Number(t.value),n(e,[r],t,!1),c(e))})}),u(e))}function u(e){let n=e.shadowRoot.querySelector(`#revert-config`);n&&!n.dataset.eocDiscardBound&&(n.dataset.eocDiscardBound=`true`,n.addEventListener(`click`,()=>{!e._configurationSaving&&e._configData?.config&&(t(e),e._eocMainMarkup=null,e._render())}))}export{s as n,i as r,l as t};