(()=>{
let last='', opened=''
setInterval(async()=>{
 const url=new URL(location.href), id=url.searchParams.get('table')
 if( !['/gamereview','/tablereplay','/tablereview'].includes(url.pathname)||!/^\d+$/.test(id)){last='';return}
 if(last===id)return
 if(url.pathname!='/gamereview' && opened!==id){
   opened=id
   window.postMessage({kind:'ark-table',id},location.origin)
 }
 if(!window.bgaConfig?.requestToken && url.pathname==='/gamereview')return
 last=id
 try{
 const res=await fetch('/table/table/tableinfos.html?id='+id,{headers:{'x-request-token':window.bgaConfig?.requestToken||'','x-requested-with':'XMLHttpRequest'}})
 const {data:d}=await res.json()
 if(d.game_name!=='arknova')return
 const players=d.result.player.map(({player_id,name,score,gamerank,rank_after_game,point_win,arena_after_game,arena_points_win,playorder})=>({player_id,name,score,gamerank,rank_after_game,point_win,arena_after_game,arena_points_win,playorder}))
 window.postMessage({kind:'ark-table',id,table:{id:d.id,game_name:d.game_name,gamestart:d.gamestart,duration:d.duration,outcome:d.gameResult?.outcome,result:{player:players,stats:d.result.stats}}},location.origin)
 }catch{setTimeout(()=>{if(last===id)last=''},10000)}
},1500)
})()