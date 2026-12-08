"use strict";(()=>{var f={userTurnSelectors:["user-query","[data-test-id='user-query']",".user-query-container","[data-message-author-role='user']"],modelTurnSelectors:["model-response","[data-test-id='model-response']",".model-response-container","[data-message-author-role='model']"],actionBarSelectors:["message-actions .buttons-container-v2","message-actions .actions-container","message-actions",".response-footer",".action-buttons"],inputBoxSelectors:["rich-textarea .ql-editor[contenteditable='true']","div.ql-editor[contenteditable='true']","div[contenteditable='true'][role='textbox']","div[contenteditable='true'][aria-label]","textarea[aria-label*='Gemini' i]","textarea"]},ce=[/^copy(\s+code)?$/i,/^复制(代码|内容)?$/,/^已复制$/,/^copied!?$/i,/^转\s*agent$/i,/^此条转\s*agent$/i,/^show drafts?$/i,/^显示草稿$/,/^listen$/i,/^朗读$/,/^good response$/i,/^bad response$/i,/^share\s*&?\s*export$/i,/^分享和导出$/,/^modify response$/i,/^修改回复$/,/^more$/i,/^更多$/],de=new Set(["BUTTON","SVG","STYLE","SCRIPT","NOSCRIPT","MAT-ICON","MESSAGE-ACTIONS","TTS-CONTROL","FEEDBACK-BUTTONS"]);function ne(t){let e=t.trim();return e?ce.some(n=>n.test(e)):!1}function ue(t){let n=t.replace(/\r\n/g,`
`).replace(/\u00A0/g," ").split(`
`),o=[],r=!1;for(let a of n){if(a.trim().startsWith("```")){r=!r,o.push(a.replace(/\s+$/,""));continue}!r&&ne(a)||o.push(r?a.replace(/\s+$/,""):a.replace(/[ \t]+$/g,""))}return o.join(`
`).replace(/\n{3,}/g,`

`).trim()}function te(t,e){let n=s=>{if(!s)return"";let d=(s.getAttribute("class")||"").match(/(?:language-|lang-)([a-z0-9_+#.-]+)/i);return d?d[1].toLowerCase():""},o=n(t);if(o)return o;let r=n(t?.parentElement);if(r)return r;let i=e?.querySelector(".code-block-decoration span, .code-block-header span, [data-test-id='code-block-language']")?.textContent?.trim().toLowerCase()||"";return i&&/^[a-z0-9_+#.-]{1,20}$/i.test(i)&&!ne(i)?i:""}function P(t){if(t.nodeType===3)return t.textContent||"";if(t.nodeType!==1)return"";let e=t,n=e.tagName.toUpperCase();if(de.has(n)||e.getAttribute("aria-hidden")==="true"&&n!=="CODE"&&n!=="PRE"||e.hasAttribute("data-agy-injected"))return"";if(n==="CODE-BLOCK"||n==="DIV"&&e.classList.contains("code-block")){let r=e.querySelector("pre code")||e.querySelector("code")||e.querySelector("pre");if(r){let a=te(r,e),i=(r.textContent||"").replace(/^\n+|\n+$/g,"");return`
\`\`\`${a}
${i}
\`\`\`

`}}if(n==="PRE"){let r=e.querySelector("code")||e,a=te(r,e.parentElement),i=(r.textContent||"").replace(/^\n+|\n+$/g,"");return`
\`\`\`${a}
${i}
\`\`\`

`}if(n==="CODE"){let r=(e.textContent||"").trim();return r?`\`${r.replace(/`/g,"\\`")}\``:""}if(n==="BR")return`
`;let o=Array.from(e.childNodes).map(P).join("");switch(n){case"H1":return`
# ${o.trim()}

`;case"H2":return`
## ${o.trim()}

`;case"H3":return`
### ${o.trim()}

`;case"H4":return`
#### ${o.trim()}

`;case"P":return o.trim()?`${o.trim()}

`:"";case"STRONG":case"B":return o.trim()?`**${o.trim()}**`:"";case"EM":case"I":return o.trim()?`*${o.trim()}*`:"";case"A":{let r=e.getAttribute("href")||"",a=o.trim();return a?/^https?:\/\//i.test(r)?`[${a}](${r})`:a:""}case"LI":return e.parentElement?.tagName.toUpperCase()==="OL"?`${Array.from(e.parentElement?.children||[]).filter(s=>s.tagName.toUpperCase()==="LI").indexOf(e)+1}. ${o.trim()}
`:`- ${o.trim()}
`;case"UL":case"OL":return`
${o}
`;case"BLOCKQUOTE":{let r=o.trim().split(`
`).map(a=>`> ${a}`).join(`
`);return r?`
${r}

`:""}case"TR":{let r=Array.from(e.children).filter(a=>a.tagName==="TD"||a.tagName==="TH").map(a=>P(a).replace(/\s+/g," ").trim());return r.length?`| ${r.join(" | ")} |
`:""}case"TABLE":return`
${o}
`;default:return o}}function q(t){let e=t.querySelector("message-content .markdown")||t.querySelector(".markdown")||t.querySelector(".query-text")||t.querySelector("message-content")||t;return ue(P(e))}function k(t,e){for(let n of e){let o=Array.from(t.querySelectorAll(n));if(o.length>0)return o}return[]}function oe(t=document){for(let e of f.inputBoxSelectors){let n=t.querySelector(e);if(n&&n.offsetParent!==null)return n}for(let e of f.inputBoxSelectors){let n=t.querySelector(e);if(n)return n}return null}function R(t=document){let e=k(t,f.userTurnSelectors),n=k(t,f.modelTurnSelectors),o=[...e.map(i=>({role:"user",el:i})),...n.map(i=>({role:"model",el:i}))],r=o.filter((i,s)=>o.findIndex(c=>c.el===i.el)===s);r.sort((i,s)=>{let c=i.el.compareDocumentPosition(s.el);return c&Node.DOCUMENT_POSITION_FOLLOWING?-1:c&Node.DOCUMENT_POSITION_PRECEDING?1:0});let a=[];for(let i of r){let s=q(i.el);s&&a.push({role:i.role,markdown:s})}return a}function re(t){return t.map(e=>`${e.role==="user"?"### \u7528\u6237":"### Gemini"}

${e.markdown}`).join(`

---

`)}function U(t,e){let n=t.replace(/\s*[-–|]\s*Google Gemini\s*$/i,"").replace(/^Google Gemini$/i,"").replace(/^Gemini$/i,"").trim();if(n&&n.length>=2)return n.slice(0,80);let o=e.find(r=>r.role==="user");return o?o.markdown.split(`
`)[0].replace(/^#+\s*/,"").trim().slice(0,60):"\u6765\u81EA\u7F51\u9875\u7248 Gemini \u7684\u8BA8\u8BBA"}var K="agy-gemini-bridge-root",ie="data-agy-reply-btn",l=null,v=null,y=null,g=null,u=null,p=!0,se=!1,z=null,F=!1,Y=null,E=null,ae=new Set,pe=`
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
`;function b(t,e="info"){L(),g&&(g.textContent=t,g.className=`toast show ${e==="info"?"":e}`,z&&window.clearTimeout(z),z=window.setTimeout(()=>{g?.classList.remove("show")},4600))}function T(t){se=t,v&&(v.className=t?"dot ok":"dot"),y&&(y.textContent=t?"Antigravity \u5DF2\u8FDE\u63A5":"\u672A\u8FDE\u63A5")}function L(){if(l)return;let t=document.getElementById(K);t||(t=document.createElement("div"),t.id=K,t.setAttribute("data-agy-injected","1"),document.documentElement.appendChild(t)),l=t.attachShadow({mode:"open"});let e=document.createElement("style");e.textContent=pe;let n=document.createElement("div");n.className="capsule",v=document.createElement("span"),v.className="dot",y=document.createElement("span"),y.className="cap-status",y.textContent="\u8FDE\u63A5\u4E2D";let o=document.createElement("button");o.type="button",o.className="cap-btn",o.textContent="\u6574\u6BB5\u8F6C Agent",o.addEventListener("click",()=>{fe()});let r=document.createElement("button");r.type="button",r.className="cap-btn cap-btn-ghost",r.textContent="\u56DE AGY",r.title="\u5207\u56DE Antigravity \u7A97\u53E3",r.addEventListener("click",()=>{chrome.runtime.sendMessage({type:"FOCUS_ANTIGRAVITY"})}),n.append(v,y,o,r),g=document.createElement("div"),g.className="toast",u=document.createElement("div"),u.className="overlay",u.addEventListener("click",_=>{_.target===u&&A()});let a=document.createElement("div");a.className="drawer";let i=document.createElement("div");i.className="drawer-head";let s=document.createElement("h2");s.textContent="\u8F6C\u4EA4\u5230 Antigravity Agent";let c=document.createElement("button");c.type="button",c.className="btn",c.textContent="\u5173\u95ED",c.addEventListener("click",A),i.append(s,c);let d=document.createElement("div");d.className="drawer-sub",d.id="agy-drawer-sub",d.textContent="\u786E\u8BA4\u4E0B\u65B9\u4E0A\u4E0B\u6587\u3001\u76EE\u6807\u9879\u76EE\u4E0E\u6A21\u578B\u540E\u518D\u6D3E\u53D1\u3002";let m=document.createElement("div");m.className="field";let J=document.createElement("label");J.textContent="\u4EFB\u52A1\u6807\u9898";let w=document.createElement("input");w.id="agy-title",w.className="input",w.type="text",m.append(J,w);let I=document.createElement("div");I.className="field-row";let $=document.createElement("div");$.className="field";let Q=document.createElement("label");Q.textContent="\u76EE\u6807 Antigravity \u9879\u76EE";let M=document.createElement("select");M.id="agy-project",M.className="select",$.append(Q,M);let O=document.createElement("div");O.className="field";let X=document.createElement("label");X.textContent="\u6267\u884C\u6A21\u578B";let C=document.createElement("select");C.id="agy-model",C.className="select";for(let[_,le]of[["flash","flash\uFF08\u5747\u8861\u5FEB\u901F\uFF09"],["pro","pro\uFF08\u6DF1\u5EA6\u63A8\u7406\uFF09"],["flash_lite","flash_lite\uFF08\u6781\u901F\u8F7B\u91CF\uFF09"]]){let G=document.createElement("option");G.value=_,G.textContent=le,C.appendChild(G)}O.append(X,C),I.append($,O);let B=document.createElement("div");B.className="preview-wrap";let Z=document.createElement("label");Z.textContent="\u63D0\u53D6\u7684 Markdown \u5185\u5BB9\uFF08\u53EF\u7F16\u8F91\u88C1\u526A\uFF09";let H=document.createElement("textarea");H.id="agy-content",H.className="textarea",B.append(Z,H);let D=document.createElement("label");D.className="check-row";let S=document.createElement("input");S.id="agy-focus-after",S.type="checkbox",S.checked=!0;let ee=document.createElement("span");ee.textContent="\u6D3E\u53D1\u5B8C\u6210\u540E\u81EA\u52A8\u5207\u56DE Antigravity \u7A97\u53E3",D.append(S,ee);let j=document.createElement("div");j.className="drawer-foot";let h=document.createElement("button");h.type="button",h.className="btn",h.textContent="\u53D6\u6D88",h.addEventListener("click",A);let x=document.createElement("button");x.id="agy-confirm",x.type="button",x.className="btn btn-primary",x.textContent="\u786E\u8BA4\u8F6C\u4EA4 Agent",x.addEventListener("click",()=>{me()}),j.append(h,x),a.append(i,d,m,I,B,D,j),u.appendChild(a),l.append(e,n,g,u)}function A(){u?.classList.remove("open"),E=null}async function V(t){if(L(),!l||!u)return;E=t;let e=l.getElementById("agy-title"),n=l.getElementById("agy-content"),o=l.getElementById("agy-project"),r=l.getElementById("agy-model"),a=l.getElementById("agy-drawer-sub");e.value=t.title,n.value=t.content,o.replaceChildren();let i=document.createElement("option");i.value="",i.textContent="\u9ED8\u8BA4 / \u5F53\u524D\u9879\u76EE",o.appendChild(i),u.classList.add("open");let s=await chrome.runtime.sendMessage({type:"GET_PROJECTS"});if(s?.ok&&s.data){T(!0),s.data.defaultModel&&(r.value=s.data.defaultModel),o.replaceChildren();let c=s.data.projects||[{id:"",label:"\u9ED8\u8BA4 / \u5F53\u524D\u9879\u76EE"}];for(let d of c){let m=document.createElement("option");m.value=d.id,m.textContent=d.label,o.appendChild(m)}a.textContent=s.data.mode==="direct_ls"?"\u786E\u8BA4\u540E\u5C06\u76F4\u63A5\u901A\u8FC7\u5B98\u65B9 ConversationService \u521B\u5EFA\u65B0 Agent \u4F1A\u8BDD\u3002":"\u786E\u8BA4\u540E\u5C06\u5199\u5165 Antigravity \u5F85\u6D3E\u53D1\u961F\u5217\u5E76\u81EA\u52A8\u590D\u5236\u5230\u526A\u8D34\u677F\uFF08\u5728\u5BF9\u8BDD\u6267\u884C /gemini-handoff \u5373\u53EF\u4E00\u952E\u62C9\u53D6\uFF09\u3002"}else T(!1),a.textContent=s?.error||"\u5C1A\u672A\u8FDE\u63A5 Antigravity Bridge\uFF0C\u8BF7\u70B9\u51FB\u6269\u5C55\u56FE\u6807\u5B8C\u6210\u914D\u5BF9\u3002"}async function me(){if(!l||!E)return;let t=l.getElementById("agy-title"),e=l.getElementById("agy-content"),n=l.getElementById("agy-project"),o=l.getElementById("agy-model"),r=l.getElementById("agy-focus-after"),a=l.getElementById("agy-confirm"),i=e.value.trim();if(!i){b("\u8F6C\u4EA4\u5185\u5BB9\u4E0D\u80FD\u4E3A\u7A7A","error");return}a.disabled=!0,a.textContent="\u8F6C\u4EA4\u4E2D...";try{let s=await chrome.runtime.sendMessage({type:"DISPATCH_HANDOFF",payload:{title:t.value.trim()||E.title,content:i,sourceUrl:E.sourceUrl,granularity:E.granularity,projectId:n.value,model:o.value,focusAntigravity:r.checked}});s?.ok?(T(!0),A(),b(s.data?.message||"\u5DF2\u6210\u529F\u8F6C\u4EA4\u81F3 Antigravity Agent","ok")):b(s?.error||"\u8F6C\u4EA4\u5931\u8D25\uFF0C\u8BF7\u68C0\u67E5 Antigravity \u914D\u5BF9\u72B6\u6001","error")}finally{a.disabled=!1,a.textContent="\u786E\u8BA4\u8F6C\u4EA4 Agent"}}async function fe(){let t=R(document);if(t.length===0){b("\u672A\u80FD\u81EA\u52A8\u8BC6\u522B\u5F53\u524D\u9875\u9762\u5BF9\u8BDD\u5185\u5BB9\uFF1B\u8BF7\u9009\u4E2D\u4EFB\u610F\u6587\u672C\u540E\u53F3\u952E\u70B9\u51FB\u300C\u53D1\u9001\u5230 Antigravity Agent\u300D\u3002","error");return}let e=re(t),n=U(document.title,t);await V({granularity:"conversation",title:n,content:e,sourceUrl:location.href})}function ge(t){let e=document.createElement("button");return e.type="button",e.setAttribute(ie,"1"),e.setAttribute("data-agy-injected","1"),e.textContent="\u6B64\u6761\u8F6C Agent",e.title="\u5C06\u6B64\u6761 Gemini \u56DE\u590D\u8F6C\u4EA4\u5230 Antigravity Agent",Object.assign(e.style,{marginLeft:"8px",padding:"3px 10px",borderRadius:"999px",border:"1px solid rgba(14, 165, 233, 0.45)",background:"rgba(14, 165, 233, 0.12)",color:"#0ea5e9",fontSize:"12px",fontWeight:"600",cursor:"pointer",lineHeight:"1.4",verticalAlign:"middle"}),e.addEventListener("click",n=>{n.preventDefault(),n.stopPropagation();let o=q(t);if(!o){b("\u672A\u80FD\u63D0\u53D6\u6B64\u6761\u56DE\u590D\u5185\u5BB9\uFF0C\u8BF7\u9009\u4E2D\u6587\u672C\u540E\u53F3\u952E\u53D1\u9001\u3002","error");return}let r=R(document),a=U(document.title,r);V({granularity:"message",title:a,content:o,sourceUrl:location.href})}),e}function W(){!p||F||(F=!0,requestAnimationFrame(()=>{if(F=!1,!p)return;let t=k(document,f.modelTurnSelectors);for(let e of t){if(e.querySelector(`[${ie}="1"]`))continue;let n=null;for(let r of f.actionBarSelectors){let a=e.querySelector(r);if(a){n=a;break}}let o=ge(e);if(n)n.appendChild(o);else{let r=document.createElement("div");r.setAttribute("data-agy-injected","1"),r.style.marginTop="8px",r.appendChild(o),e.appendChild(r)}}}))}function be(t){let e=oe(document);if(!e)return!1;if(e.focus(),e instanceof HTMLTextAreaElement||e instanceof HTMLInputElement){let i=e.value.trim();return e.value=i?`${i}

${t}`:t,e.dispatchEvent(new InputEvent("input",{bubbles:!0,inputType:"insertText",data:t})),e.dispatchEvent(new Event("change",{bubbles:!0})),!0}let n=(e.textContent||"").trim(),o=n?`${n}

${t}`:t;e.replaceChildren();let r=o.split(`
`);for(let i of r){let s=document.createElement("p");i.length===0?s.appendChild(document.createElement("br")):s.textContent=i,e.appendChild(s)}e.dispatchEvent(new InputEvent("input",{bubbles:!0,cancelable:!1,inputType:"insertText",data:t}));let a=window.getSelection();if(a){let i=document.createRange();i.selectNodeContents(e),i.collapse(!1),a.removeAllRanges(),a.addRange(i)}return!0}async function N(){if(document.visibilityState==="visible")try{let t=await chrome.runtime.sendMessage({type:"HEARTBEAT_AND_POLL",title:document.title,url:location.href});T(!!t?.ok);let e=t?.data?.pendingInbox||[];for(let n of e){if(ae.has(n.id))continue;be(n.text)?(ae.add(n.id),await chrome.runtime.sendMessage({type:"ACK_INBOX",id:n.id}),b("\u5DF2\u9884\u586B\u6765\u81EA Antigravity \u7684\u8349\u7A3F\uFF0C\u8BF7\u786E\u8BA4\u540E\u624B\u52A8\u6309\u56DE\u8F66\u53D1\u9001\u3002","ok")):b("\u6536\u5230\u6765\u81EA Antigravity \u7684\u8349\u7A3F\uFF0C\u4F46\u672A\u5B9A\u4F4D\u5230\u8F93\u5165\u6846\uFF0C\u8BF7\u7B49\u5F85\u9875\u9762\u52A0\u8F7D\u5B8C\u6210\u3002","error")}}catch{T(!1)}}async function xe(){try{p=(await chrome.runtime.sendMessage({type:"GET_CONFIG"}))?.config?.injectUi!==!1}catch{p=!0}p&&(L(),W(),new MutationObserver(()=>{W()}).observe(document.body,{childList:!0,subtree:!0})),chrome.runtime.onMessage.addListener((t,e,n)=>{if(t?.type==="OPEN_HANDOFF_DRAWER"&&t.payload)return V(t.payload),n({ok:!0}),!0;if(t?.type==="TOGGLE_INJECT_UI"){p=!!t.injectUi;let o=document.getElementById(K);return o&&(o.style.display=p?"":"none"),p&&(L(),W()),n({ok:!0}),!0}}),document.addEventListener("visibilitychange",()=>{document.visibilityState==="visible"&&N()}),window.addEventListener("focus",()=>{N()}),await N(),Y=window.setInterval(()=>{(se||document.visibilityState==="visible")&&N()},2500)}window.addEventListener("beforeunload",()=>{Y&&window.clearInterval(Y)});xe();})();
