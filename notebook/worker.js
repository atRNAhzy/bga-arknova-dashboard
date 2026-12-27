chrome.runtime.onMessage.addListener((msg,sender,reply)=>{
 const url=new URL(sender.url)
 if( !['/gamereview','/tablereplay','/tablereview'].includes(url.pathname)||url.searchParams.get('table')!==msg.id)return
 const key='table:'+msg.id
 if(msg.table && msg.table.game_name==='arknova' && String(msg.table.id)===msg.id){
   chrome.storage.session.set({[key]:msg.table})
 }
 chrome.storage.session.get(key).then(cache=>{
 if(!msg.table && !cache[key] && url.pathname==="/gamereview"){
   reply({skip:true})
   return
 }
 if('notes' in msg){
   msg.table=msg.table||cache[key]
   msg.perspective=url.searchParams.get('player')
   if(!msg.table){
     reply({error:'尚未取得统计，请从选择视角页进入并重试'})
     return
   }
 }
 fetch('http://127.0.0.1:8754/review',{signal:AbortSignal.timeout('notes' in msg?12000:1800),method:'POST',headers:{'Content-Type':'application/json','X-Ark-Notebook':'1'},body:JSON.stringify(msg)})
 .then(r=>r.json()).then(reply).catch(()=>reply('notes' in msg?{error:'未同步，草稿已暂存'}:{offline:true,notes:'',steps:[]}))
 })
 return true
})
async function toggleNote(tab){
 if(!tab?.id)return
 const message={kind:'toggle-note'}
 try{
   await chrome.tabs.sendMessage(tab.id,message)
 }catch{
   await chrome.scripting.executeScript({target:{tabId:tab.id},files:['note.js']})
   await chrome.tabs.sendMessage(tab.id,message)
 }
}
chrome.action.onClicked.addListener(toggleNote)
chrome.commands.onCommand.addListener(async (command,tab)=>{
 if(command==='toggle-note')await toggleNote(tab || (await chrome.tabs.query({active:true,currentWindow:true}))[0])
})
