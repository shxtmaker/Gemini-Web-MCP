"use strict";(()=>{var b={userTurnSelectors:["user-query","[data-test-id='user-query']",".user-query-container","[data-message-author-role='user']"],modelTurnSelectors:["model-response","[data-test-id='model-response']",".model-response-container","[data-message-author-role='model']"],actionBarSelectors:["message-actions .buttons-container-v2","message-actions .actions-container","message-actions",".response-footer",".action-buttons"],inputBoxSelectors:["rich-textarea .ql-editor[contenteditable='true']","div.ql-editor[contenteditable='true']","div[contenteditable='true'][role='textbox']","div[contenteditable='true'][aria-label]","textarea[aria-label*='Gemini' i]","textarea"]},pe=[/^copy(\s+code)?$/i,/^复制(代码|内容)?$/,/^已复制$/,/^copied!?$/i,/^转\s*agent$/i,/^此条转\s*agent$/i,/^show drafts?$/i,/^显示草稿$/,/^listen$/i,/^朗读$/,/^good response$/i,/^bad response$/i,/^share\s*&?\s*export$/i,/^分享和导出$/,/^modify response$/i,/^修改回复$/,/^more$/i,/^更多$/],fe=new Set(["BUTTON","SVG","STYLE","SCRIPT","NOSCRIPT","MAT-ICON","MESSAGE-ACTIONS","TTS-CONTROL","FEEDBACK-BUTTONS"]);function ae(t){let e=t.trim();return e?pe.some(n=>n.test(e)):!1}function ge(t){let n=t.replace(/\r\n/g,`
`).replace(/\u00A0/g," ").split(`
`),r=[],o=!1;for(let a of n){if(a.trim().startsWith("```")){o=!o,r.push(a.replace(/\s+$/,""));continue}!o&&ae(a)||r.push(o?a.replace(/\s+$/,""):a.replace(/[ \t]+$/g,""))}return r.join(`
`).replace(/\n{3,}/g,`

`).trim()}function oe(t,e){let n=s=>{if(!s)return"";let d=(s.getAttribute("class")||"").match(/(?:language-|lang-)([a-z0-9_+#.-]+)/i);return d?d[1].toLowerCase():""},r=n(t);if(r)return r;let o=n(t?.parentElement);if(o)return o;let i=e?.querySelector(".code-block-decoration span, .code-block-header span, [data-test-id='code-block-language']")?.textContent?.trim().toLowerCase()||"";return i&&/^[a-z0-9_+#.-]{1,20}$/i.test(i)&&!ae(i)?i:""}function q(t){if(t.nodeType===3)return t.textContent||"";if(t.nodeType!==1)return"";let e=t,n=e.tagName.toUpperCase();if(fe.has(n)||e.getAttribute("aria-hidden")==="true"&&n!=="CODE"&&n!=="PRE"||e.hasAttribute("data-agy-injected"))return"";if(n==="CODE-BLOCK"||n==="DIV"&&e.classList.contains("code-block")){let o=e.querySelector("pre code")||e.querySelector("code")||e.querySelector("pre");if(o){let a=oe(o,e),i=(o.textContent||"").replace(/^\n+|\n+$/g,"");return`
\`\`\`${a}
${i}
\`\`\`

`}}if(n==="PRE"){let o=e.querySelector("code")||e,a=oe(o,e.parentElement),i=(o.textContent||"").replace(/^\n+|\n+$/g,"");return`
\`\`\`${a}
${i}
\`\`\`

`}if(n==="CODE"){let o=(e.textContent||"").trim();return o?`\`${o.replace(/`/g,"\\`")}\``:""}if(n==="BR")return`
`;let r=Array.from(e.childNodes).map(q).join("");switch(n){case"H1":return`
# ${r.trim()}

`;case"H2":return`
## ${r.trim()}

`;case"H3":return`
### ${r.trim()}

`;case"H4":return`
#### ${r.trim()}

`;case"P":return r.trim()?`${r.trim()}

`:"";case"STRONG":case"B":return r.trim()?`**${r.trim()}**`:"";case"EM":case"I":return r.trim()?`*${r.trim()}*`:"";case"A":{let o=e.getAttribute("href")||"",a=r.trim();return a?/^https?:\/\//i.test(o)?`[${a}](${o})`:a:""}case"LI":return e.parentElement?.tagName.toUpperCase()==="OL"?`${Array.from(e.parentElement?.children||[]).filter(s=>s.tagName.toUpperCase()==="LI").indexOf(e)+1}. ${r.trim()}
`:`- ${r.trim()}
`;case"UL":case"OL":return`
${r}
`;case"BLOCKQUOTE":{let o=r.trim().split(`
`).map(a=>`> ${a}`).join(`
`);return o?`
${o}

`:""}case"TR":{let o=Array.from(e.children).filter(a=>a.tagName==="TD"||a.tagName==="TH").map(a=>q(a).replace(/\s+/g," ").trim());return o.length?`| ${o.join(" | ")} |
`:""}case"TABLE":return`
${r}
`;default:return r}}function U(t){let e=t.querySelector("message-content .markdown")||t.querySelector(".markdown")||t.querySelector(".query-text")||t.querySelector("message-content")||t;return ge(q(e))}function L(t,e){for(let n of e){let r=Array.from(t.querySelectorAll(n));if(r.length>0)return r}return[]}function ie(t=document){for(let e of b.inputBoxSelectors){let n=t.querySelector(e);if(n&&n.offsetParent!==null)return n}for(let e of b.inputBoxSelectors){let n=t.querySelector(e);if(n)return n}return null}function z(t=document){let e=L(t,b.userTurnSelectors),n=L(t,b.modelTurnSelectors),r=[...e.map(i=>({role:"user",el:i})),...n.map(i=>({role:"model",el:i}))],o=r.filter((i,s)=>r.findIndex(c=>c.el===i.el)===s);o.sort((i,s)=>{let c=i.el.compareDocumentPosition(s.el);return c&Node.DOCUMENT_POSITION_FOLLOWING?-1:c&Node.DOCUMENT_POSITION_PRECEDING?1:0});let a=[];for(let i of o){let s=U(i.el);s&&a.push({role:i.role,markdown:s})}return a}function se(t){return t.map(e=>`${e.role==="user"?"### \u7528\u6237":"### Gemini"}

${e.markdown}`).join(`

---

`)}function F(t,e){let n=t.replace(/\s*[-–|]\s*Google Gemini\s*$/i,"").replace(/^Google Gemini$/i,"").replace(/^Gemini$/i,"").trim();if(n&&n.length>=2)return n.slice(0,80);let r=e.find(o=>o.role==="user");return r?r.markdown.split(`
`)[0].replace(/^#+\s*/,"").trim().slice(0,60):"\u6765\u81EA\u7F51\u9875\u7248 Gemini \u7684\u8BA8\u8BBA"}var V="agy-gemini-bridge-root",de="data-agy-reply-btn",l=null,S=null,E=null,x=null,p=null,g=!0,ue=!1,W=null,K=!1,J=null,Y=null,h=null,w=null,le=new Set,be=`
  :host {
    all: initial;
    font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
    color-scheme: light dark;
  }
  .capsule {
    position: fixed;
    top: 12px;
    right: 76px;
    z-index: 2147483640;
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 5px 10px 5px 11px;
    border-radius: 999px;
    background: rgba(24, 24, 27, 0.88);
    color: #f4f4f5;
    border: 1px solid rgba(255, 255, 255, 0.14);
    backdrop-filter: blur(12px);
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.28);
    font-size: 12px;
    line-height: 1;
  }
  @media (prefers-color-scheme: light) {
    .capsule {
      background: rgba(255, 255, 255, 0.92);
      color: #18181b;
      border-color: rgba(15, 23, 42, 0.14);
      box-shadow: 0 8px 24px rgba(15, 23, 42, 0.12);
    }
  }
  .dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: #f59e0b;
    flex-shrink: 0;
  }
  .dot.ok {
    background: #10b981;
  }
  .cap-status {
    font-size: 11.5px;
    opacity: 0.8;
    user-select: none;
  }
  .cap-btn {
    border: none;
    border-radius: 999px;
    padding: 5px 11px;
    background: #0ea5e9;
    color: #ffffff;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    transition: background-color 140ms ease, transform 100ms ease;
  }
  .cap-btn:hover {
    background: #0284c7;
  }
  .cap-btn:active {
    transform: scale(0.97);
  }
  .cap-btn-ghost {
    background: transparent;
    color: inherit;
    border: 1px solid rgba(148, 163, 184, 0.35);
    padding: 4px 8px;
    font-weight: 500;
  }
  .cap-btn-ghost:hover {
    background: rgba(14, 165, 233, 0.16);
    border-color: #0ea5e9;
  }
  .toast {
    position: fixed;
    bottom: 24px;
    right: 24px;
    z-index: 2147483645;
    max-width: 390px;
    padding: 10px 14px;
    border-radius: 10px;
    background: rgba(24, 24, 27, 0.95);
    color: #f4f4f5;
    border: 1px solid rgba(14, 165, 233, 0.45);
    box-shadow: 0 12px 32px rgba(0, 0, 0, 0.35);
    font-size: 12.5px;
    line-height: 1.45;
    display: none;
  }
  .toast.show {
    display: block;
  }
  .toast.error {
    border-color: rgba(239, 68, 68, 0.65);
  }
  .toast.ok {
    border-color: rgba(16, 185, 129, 0.6);
  }
  .overlay {
    position: fixed;
    inset: 0;
    z-index: 2147483644;
    background: rgba(0, 0, 0, 0.45);
    backdrop-filter: blur(4px);
    display: none;
    justify-content: flex-end;
  }
  .overlay.open {
    display: flex;
  }
  .drawer {
    width: min(470px, 94vw);
    height: 100%;
    background: #18181b;
    color: #ececef;
    border-left: 1px solid rgba(255, 255, 255, 0.12);
    box-shadow: -12px 0 36px rgba(0, 0, 0, 0.42);
    display: flex;
    flex-direction: column;
    padding: 16px 18px;
    gap: 12px;
    box-sizing: border-box;
  }
  @media (prefers-color-scheme: light) {
    .drawer {
      background: #ffffff;
      color: #18181b;
      border-left-color: rgba(15, 23, 42, 0.12);
    }
  }
  .drawer-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .drawer-head h2 {
    margin: 0;
    font-size: 15px;
    font-weight: 600;
  }
  .drawer-sub {
    font-size: 12px;
    opacity: 0.72;
  }
  .field {
    display: flex;
    flex-direction: column;
    gap: 5px;
  }
  .field label {
    font-size: 12px;
    opacity: 0.78;
  }
  .field-row {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 10px;
  }
  .input,
  .select,
  .textarea {
    width: 100%;
    box-sizing: border-box;
    padding: 7px 10px;
    border-radius: 8px;
    border: 1px solid rgba(148, 163, 184, 0.3);
    background: rgba(127, 127, 127, 0.1);
    color: inherit;
    font-family: inherit;
    font-size: 12.5px;
  }
  .textarea {
    flex: 1;
    min-height: 200px;
    resize: none;
    font-family: "Cascadia Code", Consolas, monospace;
    font-size: 12px;
    line-height: 1.5;
  }
  .preview-wrap {
    flex: 1;
    min-height: 0;
    display: flex;
    flex-direction: column;
    gap: 5px;
  }
  .check-row {
    display: flex;
    align-items: center;
    gap: 8px;
    font-size: 12.5px;
    cursor: pointer;
  }
  .drawer-foot {
    display: flex;
    justify-content: flex-end;
    gap: 8px;
    padding-top: 8px;
    border-top: 1px solid rgba(148, 163, 184, 0.2);
  }
  .btn {
    height: 34px;
    padding: 0 14px;
    border-radius: 8px;
    border: 1px solid rgba(148, 163, 184, 0.35);
    background: transparent;
    color: inherit;
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
  }
  .btn-primary {
    background: #0ea5e9;
    border-color: #0ea5e9;
    color: #fff;
    font-weight: 600;
  }
  .btn-primary:hover {
    background: #0284c7;
  }
  .btn-primary:disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }
`;function m(t,e="info"){$(),x&&(x.textContent=t,x.className=`toast show ${e==="info"?"":e}`,W&&window.clearTimeout(W),W=window.setTimeout(()=>{x?.classList.remove("show")},4600))}function v(t){ue=t,S&&(S.className=t?"dot ok":"dot"),E&&(E.textContent=t?"Antigravity \u5DF2\u8FDE\u63A5":"\u672A\u8FDE\u63A5")}function $(){if(l)return;let t=document.getElementById(V);t&&t.remove();let e=document.createElement("div");e.id=V,e.setAttribute("data-agy-injected","1"),document.documentElement.appendChild(e),l=e.attachShadow({mode:"open"});let n=document.createElement("style");n.textContent=be;let r=document.createElement("div");r.className="capsule",S=document.createElement("span"),S.className="dot",E=document.createElement("span"),E.className="cap-status",E.textContent="\u8FDE\u63A5\u4E2D";let o=document.createElement("button");o.type="button",o.className="cap-btn",o.textContent="\u6574\u6BB5\u8F6C Agent",o.addEventListener("click",()=>{ye()});let a=document.createElement("button");a.type="button",a.className="cap-btn cap-btn-ghost",a.textContent="\u56DE AGY",a.title="\u5207\u56DE Antigravity \u7A97\u53E3",a.addEventListener("click",async()=>{try{let u=await chrome.runtime.sendMessage({type:"FOCUS_ANTIGRAVITY"});u?.ok||m(u?.error||u?.data?.message||"\u5207\u56DE Antigravity \u5931\u8D25\uFF0C\u8BF7\u786E\u8BA4\u6269\u5C55\u5DF2\u914D\u5BF9","error")}catch{m("\u6269\u5C55\u8FDE\u63A5\u5DF2\u91CD\u7F6E\uFF0C\u8BF7\u5237\u65B0\u5F53\u524D Gemini \u9875\u9762\u540E\u91CD\u8BD5","error")}}),r.append(S,E,o,a),x=document.createElement("div"),x.className="toast",p=document.createElement("div"),p.className="overlay",p.addEventListener("click",u=>{u.target===p&&C()});let i=document.createElement("div");i.className="drawer",i.setAttribute("role","dialog"),i.setAttribute("aria-modal","true"),i.setAttribute("aria-labelledby","agy-drawer-title"),i.addEventListener("keydown",u=>{u.key==="Escape"&&(u.preventDefault(),C())});let s=document.createElement("div");s.className="drawer-head";let c=document.createElement("h2");c.id="agy-drawer-title",c.textContent="\u8F6C\u4EA4\u5230 Antigravity Agent";let d=document.createElement("button");d.type="button",d.className="btn",d.textContent="\u5173\u95ED",d.addEventListener("click",C),s.append(c,d);let f=document.createElement("div");f.className="drawer-sub",f.id="agy-drawer-sub",f.textContent="\u786E\u8BA4\u4E0B\u65B9\u4E0A\u4E0B\u6587\u3001\u76EE\u6807\u9879\u76EE\u4E0E\u6A21\u578B\u540E\u518D\u6D3E\u53D1\u3002";let M=document.createElement("div");M.className="field";let Z=document.createElement("label");Z.textContent="\u4EFB\u52A1\u6807\u9898";let k=document.createElement("input");k.id="agy-title",k.className="input",k.type="text",M.append(Z,k);let O=document.createElement("div");O.className="field-row";let B=document.createElement("div");B.className="field";let ee=document.createElement("label");ee.textContent="\u76EE\u6807 Antigravity \u9879\u76EE";let H=document.createElement("select");H.id="agy-project",H.className="select",B.append(ee,H);let j=document.createElement("div");j.className="field";let te=document.createElement("label");te.textContent="\u6267\u884C\u6A21\u578B";let A=document.createElement("select");A.id="agy-model",A.className="select";for(let[u,me]of[["flash","flash\uFF08\u5747\u8861\u5FEB\u901F\uFF09"],["pro","pro\uFF08\u6DF1\u5EA6\u63A8\u7406\uFF09"],["flash_lite","flash_lite\uFF08\u6781\u901F\u8F7B\u91CF\uFF09"]]){let R=document.createElement("option");R.value=u,R.textContent=me,A.appendChild(R)}j.append(te,A),O.append(B,j);let D=document.createElement("div");D.className="preview-wrap";let ne=document.createElement("label");ne.textContent="\u63D0\u53D6\u7684 Markdown \u5185\u5BB9\uFF08\u53EF\u7F16\u8F91\u88C1\u526A\uFF09";let G=document.createElement("textarea");G.id="agy-content",G.className="textarea",D.append(ne,G);let P=document.createElement("label");P.className="check-row";let N=document.createElement("input");N.id="agy-focus-after",N.type="checkbox",N.checked=!0;let re=document.createElement("span");re.textContent="\u6D3E\u53D1\u5B8C\u6210\u540E\u81EA\u52A8\u5207\u56DE Antigravity \u7A97\u53E3",P.append(N,re);let _=document.createElement("div");_.className="drawer-foot";let T=document.createElement("button");T.type="button",T.className="btn",T.textContent="\u53D6\u6D88",T.addEventListener("click",C);let y=document.createElement("button");y.id="agy-confirm",y.type="button",y.className="btn btn-primary",y.textContent="\u786E\u8BA4\u8F6C\u4EA4 Agent",y.addEventListener("click",()=>{xe()}),_.append(T,y),i.append(s,f,M,O,D,P,_),p.appendChild(i),l.append(n,r,x,p)}function C(){p?.classList.remove("open"),h=null,w&&w.isConnected&&w.focus(),w=null}async function X(t){if($(),!l||!p)return;w=document.activeElement instanceof HTMLElement?document.activeElement:null,h=t;let e=l.getElementById("agy-title"),n=l.getElementById("agy-content"),r=l.getElementById("agy-project"),o=l.getElementById("agy-model"),a=l.getElementById("agy-drawer-sub");e.value=t.title,n.value=t.content,r.replaceChildren();let i=document.createElement("option");i.value="",i.textContent="\u9ED8\u8BA4 / \u5F53\u524D\u9879\u76EE",r.appendChild(i),p.classList.add("open"),e.focus();let s=null;try{s=await chrome.runtime.sendMessage({type:"GET_PROJECTS"})}catch{v(!1),a.textContent="\u6269\u5C55\u4E0A\u4E0B\u6587\u5DF2\u66F4\u65B0\uFF0C\u8BF7\u5237\u65B0\u5F53\u524D Gemini \u9875\u9762\u540E\u91CD\u8BD5\u3002";return}if(s?.ok&&s.data){v(!0),s.data.defaultModel&&(o.value=s.data.defaultModel),r.replaceChildren();let c=s.data.projects||[{id:"",label:"\u9ED8\u8BA4 / \u5F53\u524D\u9879\u76EE"}];for(let d of c){let f=document.createElement("option");f.value=d.id,f.textContent=d.label,r.appendChild(f)}a.textContent=s.data.mode==="direct_ls"?"\u786E\u8BA4\u540E\u5C06\u76F4\u63A5\u901A\u8FC7\u5B98\u65B9 ConversationService \u521B\u5EFA\u65B0 Agent \u4F1A\u8BDD\u3002":"\u786E\u8BA4\u540E\u5C06\u5199\u5165 Antigravity \u5F85\u6D3E\u53D1\u961F\u5217\u5E76\u81EA\u52A8\u590D\u5236\u5230\u526A\u8D34\u677F\uFF08\u5728\u5BF9\u8BDD\u6267\u884C /gemini-handoff \u5373\u53EF\u4E00\u952E\u62C9\u53D6\uFF09\u3002"}else v(!1),a.textContent=s?.error||"\u5C1A\u672A\u8FDE\u63A5 Antigravity Bridge\uFF0C\u8BF7\u70B9\u51FB\u6269\u5C55\u56FE\u6807\u5B8C\u6210\u914D\u5BF9\u3002"}async function xe(){if(!l||!h)return;let t=l.getElementById("agy-title"),e=l.getElementById("agy-content"),n=l.getElementById("agy-project"),r=l.getElementById("agy-model"),o=l.getElementById("agy-focus-after"),a=l.getElementById("agy-confirm"),i=e.value.trim();if(!i){m("\u8F6C\u4EA4\u5185\u5BB9\u4E0D\u80FD\u4E3A\u7A7A","error");return}a.disabled=!0,a.textContent="\u8F6C\u4EA4\u4E2D...";try{let s=await chrome.runtime.sendMessage({type:"DISPATCH_HANDOFF",payload:{title:t.value.trim()||h.title,content:i,sourceUrl:h.sourceUrl,granularity:h.granularity,projectId:n.value,model:r.value,focusAntigravity:o.checked}});s?.ok?(v(!0),C(),m(s.data?.message||"\u5DF2\u6210\u529F\u8F6C\u4EA4\u81F3 Antigravity Agent","ok")):m(s?.error||"\u8F6C\u4EA4\u5931\u8D25\uFF0C\u8BF7\u68C0\u67E5 Antigravity \u914D\u5BF9\u72B6\u6001","error")}catch{m("\u6269\u5C55\u8FDE\u63A5\u5DF2\u91CD\u7F6E\uFF0C\u8BF7\u5237\u65B0\u5F53\u524D Gemini \u9875\u9762\u540E\u91CD\u8BD5","error")}finally{a.disabled=!1,a.textContent="\u786E\u8BA4\u8F6C\u4EA4 Agent"}}async function ye(){let t=z(document);if(t.length===0){m("\u672A\u80FD\u81EA\u52A8\u8BC6\u522B\u5F53\u524D\u9875\u9762\u5BF9\u8BDD\u5185\u5BB9\uFF1B\u8BF7\u9009\u4E2D\u4EFB\u610F\u6587\u672C\u540E\u53F3\u952E\u70B9\u51FB\u300C\u53D1\u9001\u5230 Antigravity Agent\u300D\u3002","error");return}let e=se(t),n=F(document.title,t);await X({granularity:"conversation",title:n,content:e,sourceUrl:location.href})}function Ee(t){let e=document.createElement("button");return e.type="button",e.setAttribute(de,"1"),e.setAttribute("data-agy-injected","1"),e.textContent="\u6B64\u6761\u8F6C Agent",e.title="\u5C06\u6B64\u6761 Gemini \u56DE\u590D\u8F6C\u4EA4\u5230 Antigravity Agent",Object.assign(e.style,{marginLeft:"8px",padding:"3px 10px",borderRadius:"999px",border:"1px solid rgba(14, 165, 233, 0.45)",background:"rgba(14, 165, 233, 0.12)",color:"#0ea5e9",fontSize:"12px",fontWeight:"600",cursor:"pointer",lineHeight:"1.4",verticalAlign:"middle"}),e.addEventListener("click",n=>{n.preventDefault(),n.stopPropagation();let r=U(t);if(!r){m("\u672A\u80FD\u63D0\u53D6\u6B64\u6761\u56DE\u590D\u5185\u5BB9\uFF0C\u8BF7\u9009\u4E2D\u6587\u672C\u540E\u53F3\u952E\u53D1\u9001\u3002","error");return}let o=z(document),a=F(document.title,o);X({granularity:"message",title:a,content:r,sourceUrl:location.href})}),e}function Q(){!g||K||(K=!0,requestAnimationFrame(()=>{if(K=!1,!g)return;let t=L(document,b.modelTurnSelectors);for(let e of t){if(e.querySelector(`[${de}="1"]`))continue;let n=null;for(let o of b.actionBarSelectors){let a=e.querySelector(o);if(a){n=a;break}}let r=Ee(e);if(n)n.appendChild(r);else{let o=document.createElement("div");o.setAttribute("data-agy-injected","1"),o.style.marginTop="8px",o.appendChild(r),e.appendChild(o)}}}))}function he(t){let e=ie(document);if(!e)return!1;if(e.focus(),e instanceof HTMLTextAreaElement||e instanceof HTMLInputElement){let i=e.value.trim();return e.value=i?`${i}

${t}`:t,e.dispatchEvent(new InputEvent("input",{bubbles:!0,inputType:"insertText",data:t})),e.dispatchEvent(new Event("change",{bubbles:!0})),!0}let n=(e.textContent||"").trim(),r=n?`${n}

${t}`:t;e.replaceChildren();let o=r.split(`
`);for(let i of o){let s=document.createElement("p");i.length===0?s.appendChild(document.createElement("br")):s.textContent=i,e.appendChild(s)}e.dispatchEvent(new InputEvent("input",{bubbles:!0,cancelable:!1,inputType:"insertText",data:t}));let a=window.getSelection();if(a){let i=document.createRange();i.selectNodeContents(e),i.collapse(!1),a.removeAllRanges(),a.addRange(i)}return!0}async function I(){if(document.visibilityState==="visible")try{let t=await chrome.runtime.sendMessage({type:"HEARTBEAT_AND_POLL",title:document.title,url:location.href});v(!!t?.ok);let e=t?.data?.pendingInbox||[];for(let n of e){if(le.has(n.id))continue;he(n.text)?(le.add(n.id),await chrome.runtime.sendMessage({type:"ACK_INBOX",id:n.id}),m("\u5DF2\u9884\u586B\u6765\u81EA Antigravity \u7684\u8349\u7A3F\uFF0C\u8BF7\u786E\u8BA4\u540E\u624B\u52A8\u6309\u56DE\u8F66\u53D1\u9001\u3002","ok")):m("\u6536\u5230\u6765\u81EA Antigravity \u7684\u8349\u7A3F\uFF0C\u4F46\u672A\u5B9A\u4F4D\u5230\u8F93\u5165\u6846\uFF0C\u8BF7\u7B49\u5F85\u9875\u9762\u52A0\u8F7D\u5B8C\u6210\u3002","error")}}catch{v(!1)}}function ce(){Y||!document.body||(Y=new MutationObserver(()=>{Q()}),Y.observe(document.body,{childList:!0,subtree:!0}))}async function ve(){try{g=(await chrome.runtime.sendMessage({type:"GET_CONFIG"}))?.config?.injectUi!==!1}catch{g=!0}g&&($(),Q(),ce()),chrome.runtime.onMessage.addListener((t,e,n)=>{if(t?.type==="OPEN_HANDOFF_DRAWER"&&t.payload)return X(t.payload),n({ok:!0}),!0;if(t?.type==="TOGGLE_INJECT_UI"){g=!!t.injectUi;let r=document.getElementById(V);return r&&(r.style.display=g?"":"none"),g&&($(),Q(),ce()),n({ok:!0}),!0}}),document.addEventListener("visibilitychange",()=>{document.visibilityState==="visible"&&I()}),window.addEventListener("focus",()=>{I()}),await I(),J=window.setInterval(()=>{(ue||document.visibilityState==="visible")&&I()},2500)}window.addEventListener("beforeunload",()=>{J&&window.clearInterval(J)});ve();})();
