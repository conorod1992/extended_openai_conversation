import{a as e,i as t,o as n,r}from"./tool-yaml-editor-adapter-pDlmfFGp.js";var i=`ha-yaml-editor`,a=`tool-yaml-native`;function o(e){return!e||typeof e!=`object`?!1:Object.keys(e).length===1&&typeof e.__eoai_management_yaml_v1__==`string`||Object.values(e).some(o)}var s=null,c=`spec:
  name: my_tool
  description: Describe what this tool does.
  parameters:
    type: object
    properties: {}
function:
  type: native
  name: ''
`,l=Object.freeze({spec:Object.freeze({name:`my_tool`,description:`Describe what this tool does.`,parameters:Object.freeze({type:`object`,properties:Object.freeze({})})}),function:Object.freeze({type:`native`,name:``})}),u=`
  #tool-dialog.tool-dialog {
    width: min(1100px, calc(100vw - 32px));
    max-height: calc(100dvh - 32px);
    overflow: hidden;
  }
  #tool-dialog.tool-dialog[open] {
    display: flex;
    flex-direction: column;
  }
  #tool-dialog .tool-dialog-body {
    display: flex;
    flex: 1 1 auto;
    flex-direction: column;
    min-height: 0;
    overflow: hidden;
  }
  #tool-dialog .tool-editor-label {
    display: flex;
    flex: 1 1 auto;
    flex-direction: column;
    height: auto;
    min-height: 0;
    overflow: hidden;
  }
  #${a} {
    display: block;
    flex: 1 1 auto;
    width: 100%;
    min-height: 0;
    height: 100%;
    cursor: text;
  }
  #tool-dialog .dialog-actions {
    flex: 0 0 auto;
  }
  #${a}[hidden] { display: none; }
  #tool-yaml[hidden] { display: none !important; }
`;async function d(e=globalThis.customElements,t=globalThis.document){return e?.get?.(i)?!0:e?.whenDefined?(s||(s=(async()=>{if(t?.createElement)try{await(t.createElement(`partial-panel-resolver`)?.getRoutes?.([{component_name:`developer-tools`,url_path:`a`}]))?.routes?.a?.load?.(),e.get?.(i)||await t.createElement(`developer-tools-router`)?.routerOptions?.routes?.service?.load?.()}catch{}return e.get?.(i)||await e.whenDefined(i),!0})().finally(()=>{s=null})),s):!1}function f(e,t=null){return t!==null||String(e||``).replace(/\r\n/g,`
`)!==c?null:{spec:{name:l.spec.name,description:l.spec.description,parameters:{type:`object`,properties:{}}},function:{type:`native`,name:``}}}function p(e){let t=e?._repairToolIndex;if(!Number.isInteger(t))return null;let n=e?._result?.function_repair?.invalid_tools;if(!Array.isArray(n))return null;let r=n.find(e=>Number(e?.index)===t)?.tool;return!r||typeof r!=`object`||Array.isArray(r)?null:r}function m(e){let t=e.shadowRoot?.querySelector(`ha-code-editor`),n=t?.shadowRoot?.querySelector(`.cm-editor`);t&&n&&(t.style.height=`100%`,t.style.minHeight=`0`,n.style.height=`100%`,n.style.minHeight=`0`)}function h(e){if(!e||e.querySelector(`style[data-native-tool-yaml]`))return;let t=document.createElement(`style`);t.dataset.nativeToolYaml=``,t.textContent=u,e.append(t)}function g(s){let c=s?.shadowRoot,l=c?.querySelector(`#tool-yaml`),u=c?.querySelector(`#${a}`);if(!l||!u)return;h(c);let g=t(s);if(g?.nativeEditor===u){g.retryNative?.();return}let _=g?.getYaml?.()??String(l.value??``),v=!1,y=!1,b=0,x=r(s),S=!1,C=!1,w=new Set,T=()=>{if(y)return;let e=u.shadowRoot?.querySelector(`ha-code-editor`);for(let t of[u,u.shadowRoot,e?.shadowRoot])t&&!w.has(t)&&(E?.observe(t,{subtree:!0,childList:!0,attributes:!0,attributeFilter:[`aria-label`,`tabindex`]}),w.add(t));let t=e?.shadowRoot?.querySelector(`.cm-content`);if(!t)return;if(!e.shadowRoot.querySelector(`style[data-eoc-yaml-accessibility]`)){let t=document.createElement(`style`);t.dataset.eocYamlAccessibility=``,t.textContent=`.cm-editor .cm-tooltip{background:var(--card-background-color);color:var(--primary-text-color);border-color:var(--divider-color)}.cm-editor .cm-panel.cm-panel-lint ul li[aria-selected]{background:var(--secondary-background-color);color:var(--primary-text-color)}`,e.shadowRoot.append(t)}let n=u.getAttribute?.(`aria-label`)||`Function Tool YAML`;t.getAttribute(`aria-label`)!==n&&t.setAttribute(`aria-label`,n),t.tabIndex!==0&&(t.tabIndex=0),m(u)},E=globalThis.MutationObserver?new MutationObserver(T):null;T();let D=()=>!y&&s?._toolYamlEditorAdapter===I&&u.isConnected,O=()=>{v=!1,u.hidden=!0,l.hidden=!1},k=async(e,t)=>{if(o(e))return O(),!1;try{u.setValue(e);let n=u.yaml;await u.updateComplete;let r=u.shadowRoot?.querySelector(`ha-code-editor`);if(await r?.updateComplete,!t())return!1;if(typeof n!=`string`||C&&n!==_||r?.codemirror?.state.doc.toString()!==n||u.yaml!==n)return O(),!1;let i=c.activeElement===l;return v=!0,l.hidden=!0,u.hidden=!1,m(u),i&&u.focus?.(),!0}catch{return t()&&O(),!1}},A,j=async(e,t=A)=>{O();let n=++b;if(typeof u.setValue!=`function`)return;let r=x,i=()=>D()&&!S&&n===b&&r.isCurrent();if(!i())return;try{u.inDialog=!0}catch{return}let a=async()=>{if(!String(e||``).trim()){i()&&await k({},i)&&(u.isValid=!0);return}let n=String(e??``)===String(s._toolInitialYaml??``)?p(s):null;if(n){i()&&await k(n,i);return}let r=f(e,s._toolOriginalName??null);if(t||r){i()&&await k(t||r,i);return}try{let t=await s._call(`tools`,`validate_yaml`,{yaml:e});if(!i())return;if(t?.valid){await k(t.config,i);return}O()}catch{i()&&O()}},o;try{await Promise.race([a(),new Promise(e=>{o=setTimeout(()=>{i()&&(++b,O()),e()},5e3)})])}finally{clearTimeout(o)}},M=()=>{N(),_=String(l.value??``),A=void 0,n(s,_)},N=()=>{S=!0,++b},P=e=>{v&&(++b,_=String(u.yaml??``),A=void 0,l.value=_,n(s,_,e.detail||{}))},F=()=>{let e=c.querySelector(`#tool-dialog`),t=c.querySelector(`#tool-save`);e?.open&&t&&!t.disabled&&t.click()};l.addEventListener?.(`input`,M),l.addEventListener?.(`pointerdown`,N),l.addEventListener?.(`keydown`,N),u.addEventListener(`value-changed`,P),u.addEventListener(`editor-save`,F);let I={textarea:l,nativeEditor:u,retryNative(){v||L()},getYaml(){return _},setYaml(e,t,{preserveText:n=!1}={}){return _=String(e??``),C=n,A=t?.spec&&t?.function?t:void 0,l.value=_,++b,S=!1,x=r(s),j(_)},focus(){v&&typeof u.focus==`function`?u.focus():l.focus()},destroy(){y||(y=!0,E?.disconnect(),w.clear(),++b,l.removeEventListener?.(`input`,M),l.removeEventListener?.(`pointerdown`,N),l.removeEventListener?.(`keydown`,N),u.removeEventListener?.(`value-changed`,P),u.removeEventListener?.(`editor-save`,F))}};e(s,I);let L=()=>{D()&&typeof u.setValue==`function`&&j(_)};customElements.get(i)?L():d().then(e=>{D()&&(e?L():O())}).catch(()=>{D()&&O()})}export{g as bindNativeToolYaml,d as ensureNativeYamlEditor,f as nativeStarterConfig,p as repairToolConfig};import"./management-core-CHmDrmER.js";import"./rolldown-runtime-DK3Fl9T5.js";