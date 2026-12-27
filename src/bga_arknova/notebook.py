from contextlib import closing
import json
import sqlite3
import threading
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .db import connect, upsert_game
from .scraper import table_features


def save_table(root, tid, data, notes, perspective=None, steps=None):
    if int(data["id"]) != tid or data["game_name"] != "arknova":
        raise ValueError("桌号或游戏不匹配")
    players = data["result"]["player"]
    if len(players) != 2:
        raise ValueError("仅支持双人对局")
    players = sorted(players, key=lambda p: int(p.get("playorder") or 99))
    if perspective:
        players.sort(key=lambda player: str(player["player_id"]) != str(perspective))
        if str(players[0]["player_id"]) != str(perspective):
            raise ValueError("所选视角不属于本桌")
    with connect(root / "data" / "notebook.sqlite3") as con:
        own, other = players
        pid = int(own["player_id"])
        row = table_features(data, tid, pid)
        after = float(own.get("rank_after_game") or 0) or None
        delta = float(own.get("point_win") or 0)
        start = datetime.fromtimestamp(int(data["gamestart"]), timezone(timedelta(hours=8)))
        duration = int(data.get("duration") or 0)
        row.update(player_id=pid, player_name=own["name"], opponent_name=other["name"],
                   opponent_id=int(other["player_id"]), player_score=float(own["score"]),
                   opponent_score=float(other["score"]), won=int(str(own["gamerank"]) == "1"),
                   played_at=(start + timedelta(minutes=duration)).replace(tzinfo=None).isoformat(),
                   duration_minutes=duration, surrendered=int(data.get("outcome") == "concede"),
                   player_elo_after=after, player_elo_before=after-delta if after else None,
                   arena_rating_after=own.get("arena_after_game"),
                   arena_rating_before=float(own["arena_after_game"]) - float(own.get("arena_points_win") or 0)
                   if own.get("arena_after_game") else None)
        upsert_game(con, row)
    with closing(sqlite3.connect(root / "data" / "replay_reviews.sqlite3")) as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS note_steps(table_id INTEGER PRIMARY KEY, steps TEXT)")
        con.execute("INSERT OR REPLACE INTO note_steps VALUES (?,?)", (tid,json.dumps(steps or [])))
        con.execute("INSERT OR REPLACE INTO reviews(player_id,table_id,watched,notes) VALUES (0,?,1,?)",
                    (tid, notes))
        con.execute("UPDATE reviews SET watched=1,notes=? WHERE table_id=?", (notes, tid))


def serve(root):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if (self.path != "/review" or self.headers.get("Host") != "127.0.0.1:8754"
                    or self.headers.get("X-Ark-Notebook") != "1"
                    or not self.headers.get("Origin", "").startswith("chrome-extension://")):
                self.send_error(403)
                return
            try:
                size = int(self.headers["Content-Length"])
                if not 0 < size <= 2000000:
                    raise ValueError()
                msg = json.loads(self.rfile.read(size))
                tid = int(msg["id"])
                if "notes" in msg:
                    save_table(root, tid, msg["table"], msg["notes"], msg.get("perspective"), msg.get("steps"))
                with closing(sqlite3.connect(root / "data" / "replay_reviews.sqlite3")) as con, con:
                    row = con.execute("SELECT notes FROM reviews WHERE table_id=? ORDER BY player_id LIMIT 1",
                                      (tid,)).fetchone()
                    con.execute("CREATE TABLE IF NOT EXISTS note_steps(table_id INTEGER PRIMARY KEY, steps TEXT)")
                    meta = con.execute("SELECT steps FROM note_steps WHERE table_id=?", (tid,)).fetchone()
                result = {"notes": row[0] if row else "", "steps": json.loads(meta[0]) if meta else []}
            except Exception as exc:
                result = {"error": f"保存或读取失败，请检查 BGA 登录和统计权限。{exc}"}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 8754), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


async def import_notes(root, entries, overwrite, progress):
    from playwright.async_api import async_playwright
    from .scraper import _request_json_with_retry
    import asyncio

    skipped, failed, saved = [], [], 0
    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(root / "data" / "browser-profile", headless=True)
        try:
            page = await context.new_page()
            await page.goto("https://boardgamearena.com/", wait_until="domcontentloaded")
            token = await page.evaluate("()=>window.bgaConfig?.requestToken")
            if not token:
                raise ValueError("请在玩家战绩页更新 BGA 登录会话")
            for i, item in enumerate(entries):
                tid = int(item["id"])
                progress.progress(i/len(entries), text=f"读取复盘 {i+1}/{len(entries)} · #{tid}")
                try:
                    with closing(sqlite3.connect(root / "data" / "replay_reviews.sqlite3")) as con:
                        existing = con.execute("SELECT 1 FROM reviews WHERE table_id=? AND (watched=1 OR notes!='')", (tid,)).fetchone()
                    if existing and not overwrite:
                        skipped.append(tid)
                        continue
                    status, payload = await _request_json_with_retry(
                        context, f"https://boardgamearena.com/table/table/tableinfos.html?id={tid}",
                        headers={"x-request-token":token, "x-requested-with":"XMLHttpRequest",
                                 "referer":f"https://boardgamearena.com/gamereview?table={tid}"},
                        label=f"#{tid}")
                    if status != 200 or payload.get("status") != 1:
                        raise ValueError("无法读取该桌")
                    data = payload["data"]
                    data["outcome"] = (data.get("gameResult") or {}).get("outcome")
                    save_table(root, tid, data, item["notes"], item.get("perspective"), item.get("steps"))
                    saved += 1
                except Exception as exc:
                    failed.append(f"#{tid} · {exc}")
                await asyncio.sleep(0.25)
        finally:
            await context.close()
    progress.progress(1.0, text=f"导入 {saved} 局，跳过 {len(skipped)} 局，失败 {len(failed)} 局")
    return failed
