let host, currentTable
const isBga=/(^|\.)boardgamearena\.com$/.test(location.hostname)
const replay=()=>isBga && ['/gamereview','/tablereplay','/tablereview'].includes(location.pathname)
const desk=()=>isBga && new URLSearchParams(location.search).get('table')||'general'
chrome.runtime.onMessage.addListener((msg,sender,reply)=>{
 if(msg.kind!=='toggle-note')return
 reply(true)
 if(host){host.hidden=!host.hidden;return}
 openBook(desk(),null,!replay())
})
window.addEventListener('message',e=>{
 const {kind,id,table}=e.data||{}
 if(e.source!==window||e.origin!==location.origin||kind!=='ark-table'||id!==new URLSearchParams(location.search).get('table') )return
 if(replay())openBook(id,table,false)
})
async function openBook(id,table,live){
 if(table)currentTable=table
 if(host)return
 const localKey='live:'+id
 const offline={notes:'',steps:[],offline:true}
 const old=live?((await chrome.storage.local.get(localKey))[localKey]||{}):await chrome.runtime.sendMessage({id,table}).catch(()=>offline) || offline
 if(old?.skip||host)return
 host=document.createElement('div')
 const shadow=host.attachShadow({mode:'closed'})
 shadow.innerHTML=`<style>
:host{position:fixed;right:18px;bottom:24px;z-index:2147483640;font:15px system-ui;color:#193457}
section{box-sizing:border-box;width:100%;height:100%;display:flex;flex-direction:column;background:#fffdf6;padding:14px;border-radius:14px;box-shadow:0 6px 28px #1235;border-top:5px solid #2563eb}
header{display:flex;align-items:center;justify-content:space-between}
article{display:grid;grid-template-columns:4ch minmax(0,1fr);gap:8px;margin:12px 0;background:repeating-linear-gradient(transparent 0 27px,#dbeafe 27px 28px);font:13px monospace}
pre,textarea{margin:0;padding:0;border:0;line-height:28px;box-sizing:border-box;background:transparent}
pre{color:#94a3b8;font:12px/28px monospace;overflow:hidden;text-align:right;pointer-events:none;min-height:0;height:0}
textarea{width:100%;font:15px/28px system-ui;color:#193457;outline:none;resize:none;min-height:0;height:100%}
article:focus-within{box-shadow:0 2px #bfdbfe}
button{display:block;margin:auto;background:#2563eb;color:white;border:0;border-radius:7px;padding:7px 14px;font:14px system-ui;cursor:pointer}
header button{margin:0;background:#eaf2ff;color:#2457a6;font-size:13px}
small{display:block;margin-top:8px;text-align:center}
header{cursor:move;touch-action:none;user-select:none}
section>div:not([hidden]){display:flex;flex-direction:column;flex:1;min-height:0}
article{flex:1;min-height:0}
aside{position:absolute;bottom:3px;right:4px;cursor:nwse-resize;touch-action:none;color:#94a3b8;padding:3px;user-select:none}
section:has([hidden]){height:auto}
section:has([hidden]) aside{display:none}
</style><section><header><b>复盘笔记</b><button>收起</button></header><div><article><textarea rows="7" placeholder="记录这局的想法…"></textarea></article><button>保存</button><small></small></div><aside title="拖动调整大小">◢</aside></section>`
 if(live)shadow.querySelector('b').textContent='对局记牌'
 document.documentElement.append(host)
 const [fold,save]=shadow.querySelectorAll('button'),box=shadow.querySelector('div'),note=shadow.querySelector('textarea'),status=shadow.querySelector('small')
 fold.onclick=()=>{box.hidden=!box.hidden;fold.textContent=box.hidden?'展开':'收起'}
 const send=body=>chrome.runtime.sendMessage({id,...body})
 const gutter=document.createElement('pre')
 note.before(gutter)
 note.wrap='off'
 let steps=[],previous=''
 function render(){
   gutter.style.height=note.clientHeight+'px'
   gutter.textContent=steps.map(n=>n==null?'·':'#'+n).join('\n')+'\n\n'
   gutter.scrollTop=note.scrollTop
 }
 note.onscroll=render
 const panel=host
 const layoutKey='notebookGeometry'
 let geometry=(await chrome.storage.local.get(layoutKey))[layoutKey]||{}
 function layout(){
   const w=Math.min(innerWidth,Math.max(220,geometry.w??328))
   const h=Math.min(innerHeight,Math.max(210,geometry.h??340))
   const x=Math.max(0,Math.min(innerWidth-w,geometry.x??innerWidth-w-18))
   const y=Math.max(0,Math.min(innerHeight-h,geometry.y??innerHeight-h-24))
   Object.assign(panel.style,{left:x+'px',top:y+'px',width:w+'px',height:box.hidden?'auto':h+'px',right:'auto',bottom:'auto'})
   return {x,y,w,h}
 }
 layout()
 fold.addEventListener('click',layout)
 window.addEventListener('resize',layout)
 for(const handle of shadow.querySelectorAll('header,aside')){
   handle.onpointerdown=e=>{
     if(e.target===fold||e.button!==0)return
     e.preventDefault()
     const start=layout()
     handle.setPointerCapture(e.pointerId)
     handle.onpointermove=move=>{
       const dx=move.clientX-e.clientX,dy=move.clientY-e.clientY
       geometry=handle.tagName==='HEADER'?{...start,x:start.x+dx,y:start.y+dy}:
         {...start,w:Math.min(innerWidth-start.x,start.w+dx),h:Math.min(innerHeight-start.y,start.h+dy)}
       geometry=layout()
     }
     handle.onlostpointercapture=()=>{
       handle.onpointermove=null
       chrome.storage.local.set({[layoutKey]:geometry})
     }
   }
 }
 const observer=new ResizeObserver(render)
 observer.observe(note)
 const key=(live?'liveDraft:':'draft:')+id
 let edited=false
 function completeSum(event){
   if(event.isComposing || !['=','＝'].includes(event.data))return
   const cursor=note.selectionStart
   const line=note.value.slice(0,cursor-1).split('\n').pop()
   const match=line.match(/(?:^|[：:，,。；;\s=＝])([+＋−－-]?\s*\d+(?:\s*[+＋−－-]\s*\d+)*)\s*$/u)
   if(!match || /[+＋−－-]\s*$/.test(line.slice(0,match.index)))return
   const expression=match[1].replace(/\s/g,'').replace(/＋/g,'+').replace(/[−－]/g,'-')
   const total=expression.match(/[+-]?\d+/g).reduce((sum,term)=>sum+BigInt(term),0n)
   note.setRangeText(String(total),cursor,cursor,'end')
 }
 note.oninput=event=>{
   completeSum(event)
   const action=document.body.innerText.match(/(?:行动|行動|Move|Action)\s*#\s*(\d+)/i)?.[1]
   const lines=note.value.split('\n'), before=previous.split('\n')
   let i=0,j=0
   while(i<lines.length && lines[i]===before[i])i++
   while(j<Math.min(lines.length,before.length)-i && lines.at(-1-j)===before.at(-1-j))j++
   steps.splice(i,before.length-i-j,...lines.slice(i,lines.length-j).map((line,k)=>line?(steps[i+k]&&k<before.length-i-j?steps[i+k]:action||null):null))
   previous=note.value
   render()
   edited=true
   chrome.storage.local.set({[key]:{text:note.value,base:old.notes,steps}})
   status.textContent='草稿已暂存'
 }
 const draft=(await chrome.storage.local.get(key))[key]
 const restore=draft!==undefined && (typeof draft==='string'||draft.base===old.notes||old.error||old.offline)
 if(!edited && restore)note.value=typeof draft==='string'?draft:draft.text

 if(!edited && !restore)note.value=old.notes||''
 status.textContent=old.offline?"":old.error||(restore?'已恢复草稿 · 桌号 '+id:'桌号 '+id)
 if(!edited){
   previous=note.value
   const saved=restore?draft.steps:old.steps
   steps=previous.split('\n').map((_,i)=>saved?.[i]??null)
   render()
 }
 if(!live && old.offline){
   save.hidden=true
   save.style.display='none'
   status.textContent=restore?'已恢复本机草稿':''
 }
 save.onclick=async()=>{
 save.disabled=true
 try{
 const notes=note.value
 const result=live?await chrome.storage.local.set({[localKey]:{notes,steps}}).then(()=>({})):await send({table:currentTable,notes,steps})
 if(!result.error && note.value===notes)await chrome.storage.local.remove(key)
 status.textContent=result.error||'已保存'
 }finally{save.disabled=false}
 }
 const timer=setInterval(()=>{if(!host.isConnected)document.documentElement.append(host);if(live===replay()||desk()!==id){observer.disconnect();window.removeEventListener("resize",layout);host.remove();host=null;currentTable=null;clearInterval(timer)}},400)
}
