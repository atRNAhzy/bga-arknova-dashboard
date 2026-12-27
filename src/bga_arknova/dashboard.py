from __future__ import annotations

import asyncio
import hashlib
import json
import math
import sqlite3
import tempfile
from collections.abc import Callable, Mapping
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.express as px
import plotly.io as pio
import plotly.graph_objects as go
import streamlit as st

from .db import connect
from .parser import performance_rating
from .scraper import BgaLoginRequiredError, login_bga, scrape
from .seasons import ARENA_SEASONS, season_code_for_date

ACTIONS = {
    "action_animals": "动物",
    "action_build": "建造",
    "action_cards": "卡牌",
    "action_association": "协会",
    "action_sponsors": "赞助商",
}

# Blue-led palette with distinct supporting colours for multi-series charts.
CHART_COLORS = ["#2563EB", "#38BDF8", "#6366F1", "#14B8A6", "#F59E0B",
                "#A78BFA", "#EC4899", "#64748B", "#0C4A6E"]
pio.templates["arknova"] = go.layout.Template(
    layout=dict(colorway=CHART_COLORS, paper_bgcolor="#FFFFFF", plot_bgcolor="#FFFFFF",
                font=dict(color="#334155"),
                xaxis=dict(gridcolor="#EDF2FA", zerolinecolor="#DBE5F2"),
                yaxis=dict(gridcolor="#EDF2FA", zerolinecolor="#DBE5F2"))
)
px.defaults.template = "plotly_white+arknova"
px.defaults.color_discrete_sequence = CHART_COLORS
px.defaults.color_continuous_scale = ["#EFF6FF", "#93C5FD", "#3B82F6", "#1E40AF"]

PERSISTED_PREFERENCE_KEYS = (
    "filter_seasons",
    "filter_date_range",
    "filter_date_follow_latest",
    "filter_rating_mode",
    "filter_use_elo",
    "filter_elo_min",
    "filter_elo_max",
    "filter_maps",
    "filter_clean_only",
    "filter_axis_mode",
    "filter_window",
    "chart_win_rate",
    "chart_opponent_elo",
    "chart_show_turn_order",
    "chart_map_summary",
    "chart_map_trend",
    "chart_moves",
    "chart_score_per_move",
    "chart_actions",
    "matchup_exclude_reviewed",
)


def _review_connection(root: Path):
    path = root / "data" / "replay_reviews.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE IF NOT EXISTS reviews (
        player_id INTEGER NOT NULL, table_id INTEGER NOT NULL,
        watched INTEGER NOT NULL DEFAULT 0, notes TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (player_id, table_id))""")
    return con


def _load_reviews(root: Path, player_id: int) -> dict:
    con = _review_connection(root)
    try:
        return {int(tid): (bool(watched), notes) for tid, watched, notes in con.execute(
            "SELECT table_id, watched, notes FROM reviews WHERE player_id IN (?, 0) ORDER BY player_id DESC", (player_id,)
        )}
    finally:
        con.close()


def _save_review_edits(root: Path, player_id: int, editor_key: str, table_ids: list[int]) -> None:
    edits = st.session_state.get(editor_key, {}).get("edited_rows", {})
    con = _review_connection(root)
    try:
        for index, changes in edits.items():
            table_id = table_ids[int(index)]
            if con.execute("SELECT 1 FROM reviews WHERE table_id=? AND player_id=0", (table_id,)).fetchone():
                player_id_for_row = 0
            else:
                player_id_for_row = player_id
            con.execute("INSERT OR IGNORE INTO reviews(player_id,table_id) VALUES (?,?)", (player_id_for_row, table_id))
            for label, field in (("已看", "watched"), ("复盘备注", "notes")):
                if label in changes:
                    value = int(bool(changes[label])) if field == "watched" else str(changes[label] or "")
                    con.execute(f"UPDATE reviews SET {field}=? WHERE (player_id=? OR ?=0) AND table_id=?",
                                (value, player_id_for_row, player_id_for_row, table_id))
        con.commit()
    finally:
        con.close()


def _preferences_path(root: Path) -> Path:
    return root / "data" / "dashboard_preferences.json"


def _load_preferences(root: Path) -> dict:
    path = _preferences_path(root)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    result = {key: payload[key] for key in PERSISTED_PREFERENCE_KEYS if key in payload}
    date_range = result.get("filter_date_range")
    if isinstance(date_range, list) and 1 <= len(date_range) <= 2:
        try:
            result["filter_date_range"] = tuple(date.fromisoformat(value) for value in date_range)
        except (TypeError, ValueError):
            result.pop("filter_date_range", None)
    return result


def _normalize_date_range(value, default_start: date, default_end: date) -> tuple[date, date]:
    """Migrate Streamlit/persisted date values to a safe two-date range."""
    values = value if isinstance(value, (tuple, list)) else (value,)
    parsed: list[date] = []
    for item in values[:2]:
        if isinstance(item, datetime):
            parsed.append(item.date())
        elif isinstance(item, date):
            parsed.append(item)
        elif isinstance(item, str):
            try:
                parsed.append(date.fromisoformat(item[:10]))
            except ValueError:
                pass
    if not parsed:
        return default_start, default_end
    start = parsed[0]
    end = parsed[1] if len(parsed) > 1 else default_end
    return (start, end) if start <= end else (end, start)


def _save_preferences(root: Path, state: Mapping) -> None:
    payload: dict = {}
    for key in PERSISTED_PREFERENCE_KEYS:
        if key not in state:
            continue
        value = state[key]
        if key == "filter_date_range" and isinstance(value, (tuple, list)):
            value = [item.isoformat() if isinstance(item, date) else str(item) for item in value]
        payload[key] = value
    path = _preferences_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _restore_preferences(root: Path) -> None:
    if st.session_state.get("_dashboard_preferences_restored"):
        return
    for key, value in _load_preferences(root).items():
        if key not in st.session_state:
            st.session_state[key] = value
    st.session_state["_dashboard_preferences_restored"] = True


def _rolling(df: pd.DataFrame, col: str, window: int) -> pd.Series:
    return df[col].rolling(window, min_periods=max(3, window // 4)).mean()


def _opponent_rating_summary(games: pd.DataFrame, band_size: int = 100) -> pd.DataFrame:
    """Summarize win rate by fixed BGA-displayed opponent rating bands."""
    values = games[["opponent_bga_rating", "won"]].copy()
    values["opponent_bga_rating"] = pd.to_numeric(values["opponent_bga_rating"], errors="coerce")
    values["won"] = pd.to_numeric(values["won"], errors="coerce")
    values = values.dropna()
    if values.empty:
        return pd.DataFrame(columns=["分段起点", "对手BGA分段", "对局", "胜率", "平均对手BGA分"])
    values["分段起点"] = (values["opponent_bga_rating"] // band_size).astype(int) * band_size
    summary = (
        values.groupby("分段起点", as_index=False)
        .agg(对局=("won", "size"), 胜率=("won", "mean"), 平均对手BGA分=("opponent_bga_rating", "mean"))
        .sort_values("分段起点")
    )
    summary["对手BGA分段"] = summary["分段起点"].map(
        lambda start: f"{start}–{start + band_size - 1}"
    )
    return summary


def _valid_map(value) -> str:
    if pd.isna(value):
        return "未识别"
    text = str(value).strip()
    if not text or text.lower() in {"bonus", "map", "none", "null"} or text.startswith(("{", "[")):
        return "未识别"
    return text


def _stacked_win_rate_figure(games: pd.DataFrame, category: str, label: str):
    """Stack wins/total by starting position; hover shows conditional win rates."""
    category_order = games[category].dropna().unique().tolist()
    if category == "对手BGA分段":
        category_order.sort(key=lambda band: int(band.split("–")[0]))
    rows = []
    for name, group in games.groupby(category, sort=False):
        group = group[group.won.notna()]
        if group.empty:
            continue
        positions = pd.to_numeric(group.get("starting_position", pd.Series(index=group.index, dtype=float)), errors="coerce")
        for side, mask in (("先手", positions.eq(1)), ("后手", positions.eq(2)),
                           ("顺位未知", ~positions.isin([1, 2]))):
            subset = group[mask]
            if subset.empty:
                continue
            rows.append({category: name, "顺位": side, "胜率贡献": subset.won.sum() / len(group),
                         "该顺位胜率": subset.won.mean(), "该顺位对局": len(subset),
                         "总体胜率": group.won.mean(), "总对局": len(group)})
    fig = px.bar(pd.DataFrame(rows), x=category, y="胜率贡献", color="顺位",
                 barmode="stack", labels={category: label, "胜率贡献": "总体胜率"},
                 category_orders={category: category_order, "顺位": ["先手", "后手", "顺位未知"]},
                 color_discrete_map={"先手": "#2563EB", "后手": "#7DD3FC", "顺位未知": "#CBD5E1"},
                 custom_data=["该顺位胜率", "该顺位对局", "总体胜率", "总对局"])
    fig.update_traces(hovertemplate="%{x}<br>%{fullData.name}胜率：%{customdata[0]:.1%}<br>该顺位对局：%{customdata[1]}<br>总体胜率：%{customdata[2]:.1%}<br>总对局：%{customdata[3]}<extra></extra>")
    fig.update_yaxes(tickformat=".0%", range=[0, 1])
    return fig


def _filter_matchups(
    games: pd.DataFrame,
    *,
    opponent_query: str = "",
    opponent_rating_col: str | None = None,
    opponent_rating_range: tuple[int, int] | None = None,
    moves_range: tuple[int, int] | None = None,
    results: set[int] | None = None,
    ending: str = "全部",
    action_filters: dict[str, str] | None = None,
) -> pd.DataFrame:
    """Apply the advanced matchup-search filters used by the dashboard."""
    result = games.copy()
    query = opponent_query.strip()
    if query:
        result = result[result["opponent_name"].fillna("").str.contains(query, case=False, regex=False)]
    if opponent_rating_col and opponent_rating_range:
        rating = pd.to_numeric(result[opponent_rating_col], errors="coerce")
        result = result[rating.between(*opponent_rating_range)]
    if moves_range:
        moves = pd.to_numeric(result["moves"], errors="coerce")
        result = result[moves.between(*moves_range)]
    if results is not None:
        result = result[pd.to_numeric(result["won"], errors="coerce").isin(results)]
    if ending == "正常完成":
        result = result[(result["surrendered"] == 0) & (result["unfinished"] == 0)]
    elif ending == "有认输":
        result = result[result["surrendered"] == 1]
    elif ending == "未完成":
        result = result[result["unfinished"] == 1]
    for column, state in (action_filters or {}).items():
        values = pd.to_numeric(result[column], errors="coerce")
        if state == "已升级":
            result = result[values == 1]
        elif state == "未升级":
            result = result[values == 0]
        elif state == "数据缺失":
            result = result[values.isna()]
    return result


def _database_identity(path: Path) -> tuple[int, str] | None:
    try:
        with sqlite3.connect(path) as con:
            row = con.execute(
                "SELECT player_id, player_name FROM games WHERE player_id IS NOT NULL "
                "ORDER BY played_at DESC LIMIT 1"
            ).fetchone()
        if row and row[0] is not None:
            return int(row[0]), str(row[1] or row[0])
    except (sqlite3.Error, TypeError, ValueError):
        pass
    return None


def _db_for_player(root: Path, player_id: int) -> Path:
    legacy = root / "data" / "arknova.sqlite3"
    identity = _database_identity(legacy) if legacy.exists() else None
    if identity and identity[0] == player_id:
        return legacy
    return root / "data" / "players" / f"player_{player_id}.sqlite3"


def _stored_players(root: Path) -> list[dict]:
    candidates: list[tuple[int, Path]] = []
    legacy = root / "data" / "arknova.sqlite3"
    if legacy.exists():
        identity = _database_identity(legacy)
        if identity:
            candidates.append((identity[0], legacy))
    players_dir = root / "data" / "players"
    if players_dir.exists():
        for path in players_dir.glob("player_*.sqlite3"):
            try:
                candidates.append((int(path.stem.removeprefix("player_")), path))
            except ValueError:
                pass
    players = []
    for player_id, path in sorted(dict(candidates).items()):
        name = str(player_id)
        try:
            with sqlite3.connect(path) as con:
                row = con.execute(
                    "SELECT player_name FROM games WHERE player_name IS NOT NULL AND player_name <> '' "
                    "ORDER BY played_at DESC LIMIT 1"
                ).fetchone()
                if row and row[0]:
                    name = str(row[0])
        except sqlite3.Error:
            pass
        players.append({"id": player_id, "name": name, "label": f"{name}（{player_id}）", "path": path})
    return players


def _read_games(db: Path) -> pd.DataFrame:
    with connect(db):
        pass
    with sqlite3.connect(db) as con:
        return pd.read_sql_query("SELECT * FROM games WHERE is_arena=1", con)


async def _scrape_with_login_fallback(root: Path, player_id: int, **kwargs) -> Path:
    """Scrape headlessly, opening an integrated login window only when needed."""
    progress_callback = kwargs.get("progress_callback")
    kwargs["headless"] = True
    try:
        return await scrape(root, player_id, **kwargs)
    except BgaLoginRequiredError:
        if progress_callback:
            progress_callback("login", 0, 1, "BGA 会话已失效，请在弹出的窗口中登录…")
        await login_bga(root, player_id)
        if progress_callback:
            progress_callback("login", 1, 1, "登录成功，正在继续读取数据…")
        return await scrape(root, player_id, **kwargs)


async def _refresh_all_stored_players(
    root: Path,
    players: list[dict],
    progress_callback: Callable[[float, int, str], None] | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Incrementally refresh every saved player, continuing after individual failures."""
    successes: list[str] = []
    failures: list[str] = []
    warnings: list[str] = []
    total_players = len(players)
    for index, player in enumerate(players):
        player_id = int(player["id"])
        player_name = str(player.get("name") or player_id)
        db = Path(player["path"])
        db.parent.mkdir(parents=True, exist_ok=True)

        def update_player_progress(phase: str, current: int, total: int, message: str) -> None:
            if phase == "warning":
                warnings.append(f"{player_name}：{message}")
                if progress_callback:
                    progress_callback(float(index), total_players, f"{player_name}：{message}")
                return
            ratio = (current / total) if total else 1.0
            player_ratio = ratio * 0.2 if phase == "history" else 0.2 + ratio * 0.8
            if progress_callback:
                progress_callback(index + min(max(player_ratio, 0.0), 1.0), total_players,
                                  f"[{index + 1}/{total_players}] {player_name}：{message}")

        try:
            await _scrape_with_login_fallback(
                root,
                player_id,
                workers=10,
                delay=0.05,
                db_path_override=db,
                progress_callback=update_player_progress,
            )
            successes.append(player_name)
            if progress_callback:
                progress_callback(index + 1.0, total_players,
                                  f"[{index + 1}/{total_players}] {player_name}：读取完成")
        except Exception as exc:
            failures.append(f"{player_name}（{player_id}）：{exc}")
            if progress_callback:
                progress_callback(index + 1.0, total_players,
                                  f"[{index + 1}/{total_players}] {player_name}：读取失败，继续下一位")
    return successes, failures, warnings


def run(root: Path) -> None:
    st.set_page_config(page_title="BGA 方舟动物园 JJC", page_icon="🦁", layout="wide")
    from .notebook import serve
    _review_connection(root).close()
    try:
        st.cache_resource(serve)(root)
    except OSError as exc:
        st.warning(f"复盘插件连接失败：{exc}")
    _restore_preferences(root)
    st.markdown(
        """
        <style>
        div[data-testid="stHorizontalBlock"]:has(.chart-sidebar-marker) > div[data-testid="stColumn"]:last-child {
            position: sticky;
            top: 1rem;
            align-self: flex-start;
            max-height: calc(100vh - 5rem);
            overflow-y: auto;
            padding: 0 0.4rem;
        }
        div[data-testid="stSidebar"] [data-testid="stWidgetLabel"] p { font-weight: 600; }
        </style>
        """,
        unsafe_allow_html=True,
    )
    stored_players = _stored_players(root)
    library = st.sidebar.radio("导航", ["玩家战绩", "已看复盘"], key="page_navigation") == "已看复盘"
    if library:
        st.title("已看复盘")
        st.button("重新加载复盘")

        with st.expander("导入独立版复盘笔记"):
            upload = st.file_uploader("选择插件导出的 JSON 文件", type=["json"])
            overwrite = st.checkbox("覆盖已有备注和视角", value=False)
            if st.button("一键导入", disabled=upload is None):
                from .notebook import import_notes
                try:
                    payload = json.loads(upload.getvalue())
                    entries = payload["entries"]
                    if payload["format"] != "ark-notes-1" or not isinstance(entries, list) or not entries:
                        raise ValueError("请选择插件导出的笔记文件")
                    for entry in entries:
                        if not str(entry["id"]).isascii() or not str(entry["id"]).isdigit() or not isinstance(entry["notes"], str):
                            raise ValueError("桌号或备注格式有误")
                        if not isinstance(entry.get("steps", []), list):
                            raise ValueError("行动号格式有误")
                    failures = asyncio.run(import_notes(root, entries, overwrite, st.progress(0.0)))
                    for failure in failures:
                        st.warning(failure)
                except Exception as exc:
                    st.error(f"导入失败：{exc}")
        frames = []
        for pid, path in [(0, root / "data" / "notebook.sqlite3")] + [(p["id"], p["path"]) for p in stored_players]:
            watched = {tid: note for tid, (flag, note) in _load_reviews(root, pid).items() if flag}
            if not watched or not path.exists():
                continue
            with connect(path) as con:
                part = pd.read_sql_query("SELECT * FROM games", con)
            part = part[part.table_id.isin(watched)].copy()
            part["复盘备注"] = part.table_id.map(watched)
            part["review_owner"] = pid
            frames.append(part)
        if not frames:
            st.info("尚无已看复盘。")
            return
        df = pd.concat(frames, ignore_index=True).drop_duplicates("table_id")
        st.caption("全部玩家 · 每桌显示一次，插件导入按保存时所选视角。")
    else:
        title_area, refresh_area = st.columns([4, 1], vertical_alignment="center")
        title_area.title("方舟动物园 · JJC 数据面板")
        stored_ids = [p["id"] for p in stored_players]
        stored_by_id = {p["id"]: p for p in stored_players}
        player_id = st.session_state.get("active_player_id", stored_ids[0] if stored_ids else 99618532)
        refresh_clicked = refresh_area.button("刷新当前玩家", type="primary", use_container_width=True)
        with st.sidebar:
            with st.popover("添加新玩家", use_container_width=True):
                with st.form("open_player"):
                    player_text = st.text_input("BGA 玩家 ID", help="输入数字 ID 后点击切换，再刷新读取数据。")
                    if st.form_submit_button("切换到此玩家"):
                        try:
                            new_id = int(player_text.strip())
                            if new_id <= 0:
                                raise ValueError
                            st.session_state["active_player_id"] = new_id
                            st.rerun()
                        except ValueError:
                            st.error("玩家 ID 必须是正整数。")
            refresh_all_clicked = st.button(
                "一键刷新全部已保存玩家", use_container_width=True,
                disabled=not stored_players,
                help="为全部已保存玩家增量读取最新对局。",
            )
            persist_data = st.toggle("将读取的数据保存到本机", value=True)
            login_clicked = st.button(
                "登录 / 更新 BGA 会话",
                use_container_width=True,
                help="在面板内打开 BGA 登录窗口；登录完成后会自动保存会话并关闭窗口。",
            )
            if stored_players:
                st.caption(f"已保存 {len(stored_players)} 位玩家")
            st.divider()
            st.header("玩家列表")
            for saved in stored_players:
                if st.button(saved["label"], key=f"player_nav_{saved['id']}",
                             type="primary" if saved["id"] == player_id else "secondary",
                             use_container_width=True):
                    st.session_state["active_player_id"] = saved["id"]
                    st.rerun()
            if not stored_players:
                st.caption("暂无已保存玩家，请点击上方“添加新玩家”。")
    
        if login_clicked:
            try:
                with st.spinner("请在弹出的浏览器窗口中完成 BGA 登录…"):
                    asyncio.run(login_bga(root, player_id))
                st.success("BGA 登录会话已更新，之后可直接在面板内刷新数据。")
            except Exception as exc:
                st.error(f"登录失败：{exc}")
    
        volatile_key = f"volatile_player_{player_id}"
        if refresh_all_clicked:
            with st.spinner("正在依次刷新全部已保存玩家…"):
                all_progress = st.progress(0.0, text="准备刷新已保存玩家…")
    
                def update_all_progress(current: float, total: int, message: str) -> None:
                    ratio = current / total if total else 1.0
                    all_progress.progress(min(max(ratio, 0.0), 1.0), text=message)
    
                successes, failures, refresh_warnings = asyncio.run(
                    _refresh_all_stored_players(root, stored_players, update_all_progress)
                )
                all_progress.progress(1.0, text="全部玩家刷新任务完成")
            for saved_player in stored_players:
                st.session_state.pop(f"volatile_player_{saved_player['id']}", None)
            if successes:
                st.success(f"已刷新 {len(successes)}/{len(stored_players)} 位玩家：" + "、".join(successes))
            for warning in refresh_warnings:
                st.warning(warning + "。后续刷新仍会尝试补齐。")
            for failure in failures:
                st.error("刷新失败：" + failure)
    
        if refresh_clicked:
            try:
                with st.spinner("正在读取 BGA 最新历史与每桌统计资料…"):
                    progress = st.progress(0.0, text="正在连接 BGA…")
                    refresh_warnings: list[str] = []
    
                    def update_progress(phase: str, current: int, total: int, message: str) -> None:
                        if phase == "warning":
                            refresh_warnings.append(message)
                            progress.progress(0.2, text=message)
                            return
                        if phase == "login":
                            progress.progress(0.05 if current == 0 else 0.1, text=message)
                            return
                        ratio = (current / total) if total else 1.0
                        overall = ratio * 0.2 if phase == "history" else 0.2 + ratio * 0.8
                        progress.progress(min(max(overall, 0.0), 1.0), text=message)
    
                    if persist_data:
                        db = _db_for_player(root, player_id)
                        db.parent.mkdir(parents=True, exist_ok=True)
                        asyncio.run(_scrape_with_login_fallback(
                            root, player_id, workers=10, delay=0.05, db_path_override=db,
                            progress_callback=update_progress,
                        ))
                        st.session_state.pop(volatile_key, None)
                    else:
                        temp_parent = root / "data" / "session-temp"
                        temp_parent.mkdir(parents=True, exist_ok=True)
                        with tempfile.TemporaryDirectory(dir=temp_parent) as temp_dir:
                            temp_db = Path(temp_dir) / "session.sqlite3"
                            asyncio.run(_scrape_with_login_fallback(
                                root, player_id, workers=10, delay=0.05, db_path_override=temp_db,
                                progress_callback=update_progress,
                            ))
                            st.session_state[volatile_key] = _read_games(temp_db)
                    st.session_state["active_player_id"] = player_id
                    progress.progress(1.0, text="读取完成")
                st.success("最新数据读取完成。")
                for warning in refresh_warnings:
                    st.warning(warning + "。后续刷新仍会尝试补齐。")
            except Exception as exc:
                st.error(f"刷新失败：{exc}")
                return
    
        if volatile_key in st.session_state:
            df = st.session_state[volatile_key].copy()
            source_label = "当前会话（未保存）"
        else:
            db = _db_for_player(root, player_id)
            if not db.exists():
                st.info("该玩家尚无数据。点击主面板右上角“刷新当前玩家”。")
                return
            df = _read_games(db)
            source_label = str(db)
    if df.empty:
        st.warning("数据库中尚无竞技场对局。")
        return
    if not library:
        player_name = next((str(v) for v in df.player_name.dropna() if str(v)), str(player_id))
        st.caption(f"玩家：{player_name}（{player_id}） · 数据源：{source_label}")
    df["played_at"] = pd.to_datetime(df["played_at"], errors="coerce")
    df["arena_season"] = df["played_at"].map(season_code_for_date).fillna("未匹配")
    for col in ("won", "player_score", "opponent_score", "player_elo_before", "player_elo_after", "opponent_elo",
                "arena_before", "arena_after", "arena_rating_before", "arena_rating_after", "moves"):
        if col in df:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    df["map_label"] = df["map_name"].map(_valid_map)
    df["bga_rating_before"] = df["player_elo_before"] - 1300
    df["bga_rating_after"] = df["player_elo_after"] - 1300
    df["opponent_bga_rating"] = df["opponent_elo"] - 1300
    df["arena_points_before"] = df["arena_rating_before"].map(
        lambda v: round((v - math.floor(v)) * 10000) if pd.notna(v) else pd.NA
    )
    df["arena_points_after"] = df["arena_rating_after"].map(
        lambda v: round((v - math.floor(v)) * 10000) if pd.notna(v) else pd.NA
    )
    df = df.sort_values("played_at").reset_index(drop=True)
    min_date, max_date = df.played_at.min().date(), df.played_at.max().date()
    if library:
        main_col = st.container()
        f = df.copy()
        axis_mode = "对局数量"
        player_id = 0
    else:
        main_col, chart_sidebar = st.columns([4.5, 1.5], gap="large")
        with chart_sidebar:
            st.markdown('<span class="chart-sidebar-marker"></span>', unsafe_allow_html=True)
            st.header("统计筛选")
            st.caption("筛选设置会保留；切换玩家不会重置。赛季和地图留空表示全部。")
            season_options = [season.code for season in ARENA_SEASONS]
            if (df.arena_season == "未匹配").any():
                season_options.append("未匹配")
            remembered_seasons = list(st.session_state.get("filter_seasons", []))
            season_options = list(dict.fromkeys([*season_options, *remembered_seasons]))
            selected_seasons = st.multiselect(
                "竞技场赛季",
                season_options,
                key="filter_seasons",
                placeholder="全部赛季",
                help="留空表示全部赛季。S1 对应 BGA 全站 Arena Season 14。",
            )
            with st.popover("查看赛季时间表", use_container_width=True):
                st.dataframe(
                    pd.DataFrame(
                        {
                            "赛季": [season.code for season in ARENA_SEASONS],
                            "BGA赛季": [f"Season {season.bga_season}" for season in ARENA_SEASONS],
                            "时间段": [season.period_label for season in ARENA_SEASONS],
                        }
                    ),
                    hide_index=True,
                    use_container_width=True,
                )
            st.session_state.setdefault("filter_date_follow_latest", True)
            follow_latest = st.toggle(
                "结束日期跟随今天",
                key="filter_date_follow_latest",
                help="开启后，日期范围会自动延长到今天，不会停在上次保存筛选条件的日期。",
            )
            today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
            latest_date = max(max_date, today)
            normalized_dates = _normalize_date_range(
                st.session_state.get("filter_date_range"), min_date, latest_date
            )
            if follow_latest:
                normalized_dates = (normalized_dates[0], latest_date)
            st.session_state["filter_date_range"] = normalized_dates
            dates = st.date_input("日期范围", key="filter_date_range")
            rating_mode = st.radio("本人等级筛选口径", ["BGA 显示分", "原始 Elo"], horizontal=True,
                                   key="filter_rating_mode",
                                   help="BGA 显示分 = 原始 Elo − 1300；竞技场分是另一套独立数值")
            rating_col = "bga_rating_before" if rating_mode == "BGA 显示分" else "player_elo_before"
            elo_valid = df[rating_col].dropna()
            use_elo_filter = st.toggle("限制本人赛前等级分", key="filter_use_elo")
            if use_elo_filter and elo_valid.empty:
                elo_range = None
                st.caption("当前数据没有本人赛前 ELO")
            elif use_elo_filter:
                lo, hi = int(elo_valid.min()), int(elo_valid.max())
                st.session_state.setdefault("filter_elo_min", lo)
                st.session_state.setdefault("filter_elo_max", hi)
                elo_left, elo_right = st.columns(2)
                with elo_left:
                    elo_min = st.number_input("最低", step=1, key="filter_elo_min")
                with elo_right:
                    elo_max = st.number_input("最高", step=1, key="filter_elo_max")
                elo_range = (min(elo_min, elo_max), max(elo_min, elo_max))
            else:
                elo_range = None
            maps = sorted(df.map_label.unique(), key=lambda x: (x == "未识别", x))
            remembered_maps = list(st.session_state.get("filter_maps", []))
            map_options = list(dict.fromkeys([*maps, *remembered_maps]))
            selected_maps = st.multiselect("地图", map_options, key="filter_maps", placeholder="全部地图")
            with st.expander("趋势与数据清理", expanded=False):
                clean_only = st.toggle("动数/效率图排除认输和未完成局", value=True, key="filter_clean_only")
                axis_mode = st.radio("趋势横轴", ["对局数量", "时间"], horizontal=True, key="filter_axis_mode")
                window = st.slider("滚动窗口（局）", 5, 100, 30, 5, key="filter_window")
        _save_preferences(root, st.session_state)
        start, end = (dates if isinstance(dates, (tuple, list)) and len(dates) == 2 else (min_date, max_date))
        f = df[(df.played_at.dt.date >= start) & (df.played_at.dt.date <= end)].copy()
        if selected_seasons:
            f = f[f.arena_season.isin(selected_seasons)]
        if elo_range:
            f = f[f[rating_col].between(*elo_range) | f[rating_col].isna()]
        if selected_maps:
            f = f[f.map_label.isin(selected_maps)]
        f = f.sort_values("played_at").reset_index(drop=True)
        f["game_no"] = range(1, len(f) + 1)
        x = "game_no" if axis_mode == "对局数量" else "played_at"
        x_label = "对局序号" if x == "game_no" else "时间"
        with chart_sidebar:
            with st.container(border=True):
                st.subheader("显示图表")
                st.caption("设置会在切换玩家后保留")
                show_win_rate = st.toggle("胜率趋势", value=True, key="chart_win_rate")
                show_opponent_elo = st.toggle("对手分段胜率", value=True, key="chart_opponent_elo")
                show_map_summary = st.toggle("地图胜率与表现分", value=True, key="chart_map_summary")
                show_map_trend = st.toggle("地图表现趋势", value=True, key="chart_map_trend")
                show_moves = st.toggle("平均动数", value=True, key="chart_moves")
                show_score_per_move = st.toggle("平均每动得分", value=True, key="chart_score_per_move")
                show_actions = st.toggle("行动卡升级率", value=True, key="chart_actions")
        _save_preferences(root, st.session_state)
    
    if f.empty:
        main_col.warning("当前筛选条件下没有对局。")
        return

    if not library:
        c1, c2, c3, c4, c5, c6 = main_col.columns(6)
        c1.metric("对局", f"{len(f):,}")
        c2.metric("胜率", f"{f.won.mean():.1%}")
        c3.metric("BGA 显示分", f"{f.bga_rating_after.dropna().iloc[-1]:.0f}" if f.bga_rating_after.notna().any() else "—",
                  help="BGA 页面显示的等级分，等于原始 Elo − 1300")
        c4.metric("原始 Elo", f"{f.player_elo_after.dropna().iloc[-1]:.0f}" if f.player_elo_after.notna().any() else "—")
        c5.metric("竞技场分", f"{float(f.arena_points_after.dropna().iloc[-1]):.0f}" if f.arena_points_after.notna().any() else "—",
                  help="独立于 Elo 的竞技场积分")
        c6.metric("平均对手 BGA分", f"{f.opponent_bga_rating.mean():.0f}" if f.opponent_bga_rating.notna().any() else "—",
                  help="对手原始 Elo − 1300")
        f["rolling_win_rate"] = _rolling(f, "won", window)
        fig = px.line(f, x=x, y="rolling_win_rate", labels={x: x_label, "rolling_win_rate": "滚动胜率"}, title=f"胜率趋势（最近 {window} 局）")
        fig.update_yaxes(tickformat=".0%", range=[0, 1])
        if show_win_rate:
            main_col.plotly_chart(fig, use_container_width=True, theme=None)
        if show_opponent_elo:
            opponent_summary = _opponent_rating_summary(f)
            main_col.subheader("对战不同 BGA 显示分段对手的胜率")
            if opponent_summary.empty:
                main_col.info("当前筛选范围内没有可用的对手 BGA 显示分。")
            else:
                band_games = f[f.opponent_bga_rating.notna()].sort_values("opponent_bga_rating").copy()
                band_games["对手BGA分段"] = (band_games.opponent_bga_rating // 100 * 100).astype(int).map(
                    lambda start: f"{start}–{start + 99}"
                )
                opponent_fig = _stacked_win_rate_figure(band_games, "对手BGA分段", "对手 BGA 显示分")
                opponent_fig.add_hline(
                    y=f.won.mean(), line_dash="dot", line_color="#888",
                    annotation_text=f"筛选范围总胜率 {f.won.mean():.1%}", annotation_position="top left",
                )
                main_col.plotly_chart(opponent_fig, use_container_width=True, theme=None)
                main_col.caption("柱高为总体胜率，颜色按先后手获胜局数拆分；悬浮查看各顺位胜率和样本数。灰色顺位未知数据可通过刷新补读。")
        map_rows = []
        for name, g in f[f.map_label != "未识别"].groupby("map_label"):
            opp = g.opponent_bga_rating.mean()
            wins, losses = int(g.won.sum()), int((1 - g.won).sum())
            map_rows.append({"地图": name, "对局": len(g), "胜率": wins / len(g), "平均对手BGA分": opp,
                             "表现分": performance_rating(wins, losses, opp) if pd.notna(opp) else None})
        map_df = pd.DataFrame(map_rows).sort_values("表现分", ascending=False) if map_rows else pd.DataFrame()
        if show_map_summary:
            map_heading, map_options = main_col.columns([3, 2])
            map_heading.subheader("地图胜率与表现分")
            with map_options:
                show_turn_order = st.toggle("显示先后手胜率", value=False, key="chart_show_turn_order")
            _save_preferences(root, st.session_state)
            if not map_df.empty:
                a, b = main_col.columns([1, 1.4])
                shown = map_df.copy()
                shown["胜率"] = shown["胜率"].map(lambda v: f"{v:.1%}")
                shown["平均对手BGA分"] = shown["平均对手BGA分"].map(lambda v: f"{v:.0f}" if pd.notna(v) else "—")
                shown["表现分"] = shown["表现分"].map(lambda v: f"{v:.0f}" if pd.notna(v) else "—")
                a.dataframe(shown, hide_index=True, use_container_width=True)
                if show_turn_order:
                    map_games = f[f.map_label != "未识别"].copy()
                    map_fig = _stacked_win_rate_figure(map_games, "map_label", "地图")
                    map_fig.update_xaxes(categoryorder="array", categoryarray=map_df["地图"].tolist())
                    b.plotly_chart(map_fig, use_container_width=True, theme=None)
                    b.caption("柱高为总体胜率，深蓝为先手、浅蓝为后手；悬浮查看实际胜率和对局数。")
                elif map_df["表现分"].notna().any():
                    b.plotly_chart(px.bar(map_df, x="地图", y="表现分", color="胜率", hover_data=["对局", "平均对手BGA分"]), use_container_width=True, theme=None)
                else:
                    b.info("尚未取得对手历史 Elo；地图表现分会在回放元数据补齐后显示。")
            else:
                main_col.info("当前筛选范围内没有可识别的地图数据。")
        if show_map_trend:
            trend = f[(f.map_label != "未识别") & f.opponent_bga_rating.notna()].copy()
            if not trend.empty:
                trend["perf_proxy"] = trend.opponent_bga_rating + trend.won.map({1: 200, 0: -200})
                trend["地图滚动表现"] = trend.groupby("map_label")["perf_proxy"].transform(lambda s: s.rolling(window, min_periods=3).mean())
                main_col.plotly_chart(px.line(trend, x=x, y="地图滚动表现", color="map_label", labels={x: x_label, "map_label": "地图"}, title="各地图表现随时间变化（滚动近似）"), use_container_width=True, theme=None)
            else:
                main_col.info("当前筛选范围内没有可计算地图表现趋势的数据。")
        valid = f.copy()
        if clean_only:
            valid = valid[(valid.surrendered == 0) & (valid.unfinished == 0)]
        valid = valid[valid.moves.notna() & (valid.moves > 0)].copy()
        if not valid.empty:
            valid["平均动数"] = _rolling(valid, "moves", window)
            valid["score_per_move"] = valid.player_score / valid.moves
            valid["平均每动得分"] = _rolling(valid, "score_per_move", window)
            visible_efficiency_charts = int(show_moves) + int(show_score_per_move)
            efficiency_columns = main_col.columns(visible_efficiency_charts) if visible_efficiency_charts else []
            chart_index = 0
            if show_moves:
                efficiency_columns[chart_index].plotly_chart(
                    px.line(valid, x=x, y="平均动数", labels={x: x_label}, title="平均动数趋势"),
                    use_container_width=True, theme=None,
                )
                chart_index += 1
            if show_score_per_move:
                efficiency_columns[chart_index].plotly_chart(
                    px.line(valid, x=x, y="平均每动得分", labels={x: x_label}, title="平均每动得分趋势", color_discrete_sequence=[CHART_COLORS[2]]),
                    use_container_width=True, theme=None,
                )
        if show_actions:
            main_col.subheader("行动卡升级率")
            action_long = []
            for col, label in ACTIONS.items():
                series = pd.to_numeric(valid[col], errors="coerce")
                rolling = series.rolling(window, min_periods=max(3, window // 4)).mean()
                for idx, value in rolling.items():
                    action_long.append({x: valid.loc[idx, x], "行动卡": label, "升级率": value})
            action_df = pd.DataFrame(action_long).dropna()
            if not action_df.empty:
                af = px.line(action_df, x=x, y="升级率", color="行动卡", labels={x: x_label}, title=f"行动卡升级率（最近 {window} 局）")
                af.update_yaxes(tickformat=".0%", range=[0, 1])
                main_col.plotly_chart(af, use_container_width=True, theme=None)
            else:
                main_col.info("当前筛选范围内没有行动卡升级数据。")
    main_col.subheader("对局检索与直达")
    if not library:
        main_col.caption("以下条件会叠加在右侧的日期、本人等级分和地图筛选之上。")
    search_left, search_mid, search_right = main_col.columns(3)
    with search_left:
        opponent_query = st.text_input("对手名称包含", placeholder="留空表示不限")
        result_labels = st.multiselect("对局结果", ["胜", "负"], default=["胜", "负"])
        ending = st.selectbox("结束方式", ["全部", "正常完成", "有认输", "未完成"])
    with search_mid:
        opponent_rating_mode = st.radio("对手等级分口径", ["BGA 显示分", "原始 Elo"], horizontal=True)
        opponent_rating_col = "opponent_bga_rating" if opponent_rating_mode == "BGA 显示分" else "opponent_elo"
        use_opponent_rating = st.toggle("启用对手等级分筛选")
        opponent_values = f[opponent_rating_col].dropna()
        opponent_range = None
        if use_opponent_rating and not opponent_values.empty:
            opponent_lo, opponent_hi = int(opponent_values.min()), int(opponent_values.max())
            opponent_range = st.slider(f"对手{opponent_rating_mode}", opponent_lo, opponent_hi,
                                       (opponent_lo, opponent_hi), key="matchup_opponent_rating")
        elif use_opponent_rating:
            st.caption("当前数据没有对手等级分。")
    with search_right:
        use_moves = st.toggle("启用动数筛选")
        move_values = f.moves.dropna()
        moves_range = None
        if use_moves and not move_values.empty:
            moves_lo, moves_hi = int(move_values.min()), int(move_values.max())
            moves_range = st.slider("动数", moves_lo, moves_hi, (moves_lo, moves_hi), key="matchup_moves")
        elif use_moves:
            st.caption("当前数据没有动数。")

    main_col.markdown("**行动卡终局状态**")
    action_filters: dict[str, str] = {}
    for container, (column, label) in zip(main_col.columns(len(ACTIONS)), ACTIONS.items()):
        with container:
            action_filters[column] = st.selectbox(label, ["不限", "已升级", "未升级", "数据缺失"],
                                                   key=f"matchup_{column}")
    result_values = {"胜": 1, "负": 0}
    games = _filter_matchups(
        f,
        opponent_query=opponent_query,
        opponent_rating_col=opponent_rating_col if use_opponent_rating and opponent_range else None,
        opponent_rating_range=opponent_range,
        moves_range=moves_range,
        results={result_values[label] for label in result_labels},
        ending=ending,
        action_filters=action_filters,
    ).sort_values("played_at", ascending=False).copy()
    if library:
        games["已看"] = True
    else:
        reviews = _load_reviews(root, player_id)
        games["已看"] = games.table_id.map(lambda tid: reviews.get(int(tid), (False, ""))[0])
        games["复盘备注"] = games.table_id.map(lambda tid: reviews.get(int(tid), (False, ""))[1])
        with main_col:
            exclude_reviewed = st.toggle("排除已看复盘", key="matchup_exclude_reviewed")
        _save_preferences(root, st.session_state)
        if exclude_reviewed:
            games = games[~games["已看"]].copy()
    main_col.caption(f"找到 {len(games):,} 局")
    if games.empty:
        main_col.info("没有符合这些检索条件的对局。")
        return
    games["直达"] = games.table_id.map(lambda value: f"https://boardgamearena.com/table?table={int(value)}")
    games["日期"] = games.played_at.dt.strftime("%Y-%m-%d %H:%M")
    games["赛季"] = games.arena_season
    games["结果"] = games.won.map({1: "胜", 0: "负"})
    games["比分"] = games.apply(
        lambda r: f"{r.player_score:g}–{r.opponent_score:g}" if pd.notna(r.player_score) and pd.notna(r.opponent_score) else "—", axis=1
    )
    games["BGA显示分"] = games.apply(
        lambda r: f"{r.bga_rating_before:.0f} → {r.bga_rating_after:.0f}" if pd.notna(r.bga_rating_before) and pd.notna(r.bga_rating_after) else "—", axis=1
    )
    games["原始Elo"] = games.apply(
        lambda r: f"{r.player_elo_before:.0f} → {r.player_elo_after:.0f}" if pd.notna(r.player_elo_before) and pd.notna(r.player_elo_after) else "—", axis=1
    )
    games["竞技场分"] = games.apply(
        lambda r: f"{float(r.arena_points_before):.0f} → {float(r.arena_points_after):.0f}" if pd.notna(r.arena_points_before) and pd.notna(r.arena_points_after) else "—", axis=1
    )
    games["对手BGA分"] = games.opponent_bga_rating.map(lambda value: f"{value:.0f}" if pd.notna(value) else "—")
    games["动数"] = games.moves.map(lambda value: f"{value:.0f}" if pd.notna(value) else "—")
    for column, label in ACTIONS.items():
        games[f"{label}升级"] = pd.to_numeric(games[column], errors="coerce").map({1: "是", 0: "否"}).fillna("—")
    table_ids = games.table_id.astype(int).tolist()
    editor_key = f"review_editor_{player_id}_" + hashlib.sha256(str(table_ids).encode()).hexdigest()[:16]
    display_games = games[["直达", "已看", "复盘备注", "日期", "赛季", "table_id", "opponent_name", "结果", "比分", "对手BGA分", "map_label", "动数",
               "动物升级", "建造升级", "卡牌升级", "协会升级", "赞助商升级", "BGA显示分", "竞技场分", "surrendered"]].rename(
            columns={"table_id": "桌号", "opponent_name": "对手", "map_label": "地图", "surrendered": "有认输"}
        ).reset_index(drop=True)
    if library:
        display_games.insert(3, "玩家", games.player_name.tolist())
        display_games["直达"] = games.table_id.map(lambda tid: f"https://boardgamearena.com/gamereview?table={int(tid)}").tolist()
        selection = main_col.dataframe(display_games, hide_index=True, on_select="rerun", selection_mode="single-row", column_config={
            "直达": st.column_config.LinkColumn("直达", display_text="打开复盘")})
        if not selection.selection.rows:
            main_col.caption("点击对局行阅读或修改备注")
            return
        chosen = table_ids[selection.selection.rows[0]]
        selected = games.loc[games.table_id == chosen].iloc[0]
        owner = int(selected.review_owner)
        original = selected["复盘备注"]
        con = _review_connection(root)
        try:
            con.execute("CREATE TABLE IF NOT EXISTS note_steps(table_id INTEGER PRIMARY KEY, steps TEXT)")
            meta = con.execute("SELECT steps FROM note_steps WHERE table_id=?", (chosen,)).fetchone()
            steps = json.loads(meta[0]) if meta else []
        finally:
            con.close()
        import html
        lines = original.split("\n")
        body = "".join(f'<div style="display:flex"><span style="min-width:42px;color:#94a3b8;font-family:monospace">{html.escape("#"+str(steps[i])) if i<len(steps) and steps[i] is not None else "—"}</span><span style="white-space:pre-wrap;overflow-wrap:anywhere">{html.escape(line) or "&nbsp;"}</span></div>' for i,line in enumerate(lines))
        reader, _ = main_col.columns([3, 7])
        with reader.container(border=True):
            st.markdown(f"**复盘笔记 · #{chosen}**")
            st.html(f'<div style="line-height:28px;min-height:140px">{body}</div>')
        if not main_col.toggle("编辑备注", key=f"edit_{chosen}"):
            return
        draft = main_col.text_area("复盘备注", value=original, height=240,
                                   key=f"note_{chosen}_{hashlib.sha256(original.encode()).hexdigest()}")
        if main_col.button("保存备注", type="primary"):
            con = _review_connection(root)
            try:
                with con:
                    from difflib import SequenceMatcher
                    updated = draft.split("\n")
                    aligned = [None] * len(updated)
                    for op, a, b, c, d in SequenceMatcher(None, lines, updated, autojunk=False).get_opcodes():
                        if op in ("equal", "replace"):
                            for i, j in zip(range(a, b), range(c, d)):
                                if i < len(steps):
                                    aligned[j] = steps[i]
                    con.execute("INSERT OR REPLACE INTO note_steps VALUES (?,?)", (chosen, json.dumps(aligned)))
                    con.execute("UPDATE reviews SET notes=? WHERE table_id=? AND (player_id=? OR ?=0)",
                                (draft, chosen, owner, owner))
            finally:
                con.close()
            st.rerun()
        return
    main_col.caption("打开对局后可勾选第二列“已看”；第三列可直接编辑复盘备注，确认编辑后自动保存到本机。")
    main_col.data_editor(
        display_games,
        key=editor_key,
        on_change=_save_review_edits,
        args=(root, player_id, editor_key, table_ids),
        disabled=[column for column in display_games.columns if column not in ("已看", "复盘备注")],
        column_config={"直达": st.column_config.LinkColumn("直达", display_text="打开对局"),
                       "已看": st.column_config.CheckboxColumn("已看"),
                       "复盘备注": st.column_config.TextColumn("复盘备注", width="large")},
        hide_index=True,
        use_container_width=True,
        height=420,
    )
    coverage = {"地图": (f.map_label != "未识别").mean(), "动数": f.moves.notna().mean(), "对手ELO": f.opponent_elo.notna().mean(),
                "行动卡": f[list(ACTIONS)].notna().any(axis=1).mean()}
    main_col.caption("数据覆盖率：" + " · ".join(f"{k} {v:.0%}" for k, v in coverage.items()))

