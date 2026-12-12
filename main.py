"""Sinoglot —— 给已安装的 Decky 插件注入中文词条。

工作方式：
1. 面板列出本机「全部已安装插件」，逐个标注已汉化 / 未汉化
   （每次打开面板都重新扫描插件目录，新装的插件自动出现在列表里）
2. 面板最下方一个「汉化」按钮 → 弹出未汉化插件列表 → 勾选 → 确定，立即注入

设计约束：
- 首次改动某个插件的 bundle 前，把原版备份到 data/Sinoglot/backup/，
  并提供 restore 接口回滚原版（可单个插件，也可全部）。
- 注入是在 bundle 上原地替换词条块，重复执行幂等。
- 可汉化插件 = 已安装插件 ∩ 有词库（i18n/manifest.json 或 i18n/user/），
  不再写死名单；新装插件只要词库就位就会自动出现在列表里。

后端以 root 运行（plugin.json 的 flags 里有 root）：
/home/deck/homebrew/plugins 下的文件属 root，以 deck 身份写不进去。
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time

try:
    import decky

    logger = decky.logger
except Exception:  # 脱离 Loader 单独跑时（手工调试用）
    import logging

    logging.basicConfig(level=logging.INFO)
    logger = logging.getLogger("Sinoglot")


SELF_DIR = os.path.dirname(os.path.abspath(__file__))
SELF_PLUGIN = os.path.basename(SELF_DIR)
ZH_DIR = os.path.join(SELF_DIR, "i18n")
PLUGIN_ROOT = "/home/deck/homebrew/plugins"
DATA_DIR = "/home/deck/homebrew/data/Sinoglot"
STATE_FILE = os.path.join(DATA_DIR, "last.json")
# 原版 bundle 备份：文件名沿用「绝对路径把 / 换成 __」+ .orig 的老规则，
# 早期脚本留下的备份也能直接用于还原。
BACKUP_DIR = os.path.join(DATA_DIR, "backup")
# 旧插件名留下的数据目录：首次以 Sinoglot 启动时把状态搬过来，不回写旧目录。
LEGACY_DATA_DIR = "/home/deck/homebrew/data/DeckyL10n"
# 后台监听插件目录的轮询间隔（秒）：新装的插件在这个间隔内被发现并落草稿
WATCH_INTERVAL = 30
# 词库只从本地 i18n/ 与 i18n/user/ 读，不做在线更新（更新功能已移除）。


def _migrate_legacy_data():
    """从旧目录名 DeckyL10n 搬一次运行状态（TM 库 / 设置 / 备份），只补缺不覆盖。"""
    if os.path.abspath(LEGACY_DATA_DIR) == os.path.abspath(DATA_DIR):
        return
    if not os.path.isdir(LEGACY_DATA_DIR):
        return
    moved = 0
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        for name in ("tm.json", "settings.json", "backfill.json", "last.json"):
            src = os.path.join(LEGACY_DATA_DIR, name)
            dst = os.path.join(DATA_DIR, name)
            if os.path.isfile(src) and not os.path.exists(dst):
                shutil.copy2(src, dst)
                moved += 1
        for sub in ("backup", "snapshots"):
            src_dir = os.path.join(LEGACY_DATA_DIR, sub)
            dst_dir = os.path.join(DATA_DIR, sub)
            if not os.path.isdir(src_dir):
                continue
            os.makedirs(dst_dir, exist_ok=True)
            for fn in os.listdir(src_dir):
                s, d = os.path.join(src_dir, fn), os.path.join(dst_dir, fn)
                if os.path.isfile(s) and not os.path.exists(d):
                    shutil.copy2(s, d)
                    moved += 1
        if moved:
            logger.info(f"旧数据已迁移到 {DATA_DIR}（{moved} 个文件）")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"旧数据迁移失败（忽略，继续启动）：{e}")

NODE_CANDIDATES = (
    "/home/deck/MeidoSpace/.dev/bin/node",
    "/usr/bin/node",
    "/usr/local/bin/node",
    "/usr/bin/nodejs",
)

# 判断 bundle 是否已被汉化注入过。两套标记都要认：
# decky-zh 是旧脚本留下的，decky-l10n 是本插件的。
PATCH_MARKS = ("/* decky-l10n:patched v1 */", "/* decky-zh:patched v1 */")
PATCH_MARK = PATCH_MARKS[0]

# 没有词条的插件：bundle 里中文字符超过这个数，就认为它本来就带中文
CJK_HINT = 20

# ---------------------------------------------------------------- 词库清单

MANIFEST_FILE = os.path.join(ZH_DIR, "manifest.json")
USER_DIR = os.path.join(ZH_DIR, "user")  # 外部/草稿词库：<插件目录名>.json

# 三层词库：插件专属层（manifest / i18n/user/<目录名>.json）> 公共层（common.json）
# > 噪声黑名单（noise.json）。公共层只在专属层没命中时兜底；噪声黑名单只用于
# 剔除草稿/CSV 里的源码噪声，绝不参与注入过滤（已译条目照样替换）。
COMMON_FILE = os.path.join(ZH_DIR, "common.json")
NOISE_FILE = os.path.join(ZH_DIR, "noise.json")

# 增量提取快照与翻译记忆库放 data 目录，不放 i18n/user/——那里的 <名字>.json
# 会被 discover_targets 当成正式词库加载，放进去等于拿空值注入。
SNAP_DIR = os.path.join(DATA_DIR, "snapshots")
TM_FILE = os.path.join(DATA_DIR, "tm.json")

# 命中统计：plugin -> {"dict": 词库条数, "hit": 实际命中处数}
_LAST_STATS = {}


def _stat(plugin, dict_n, hit_n, skipped=False):
    # skipped=True 表示「本来就不需要动手」（已是汉化版 / 上游自带中文），
    # 这类命中 0 不是异常，不该进零命中 warning。
    _LAST_STATS[plugin] = {
        "dict": int(dict_n),
        "hit": int(hit_n),
        "skipped": bool(skipped),
    }


def _plain_fs(name):
    """词库文件名 -> 实际路径（i18n/ 下，或 i18n/user/ 下）。"""
    for p in (os.path.join(ZH_DIR, name), os.path.join(USER_DIR, name)):
        if os.path.exists(p):
            return p
    return ""


# ---------------------------------------------------------------- 三层词库


def load_common():
    """公共层词库：跨插件语义一致的通用 UI 词（Save / Cancel / Retry…）。

    只收「翻成什么都一样」的词；专属层永远优先，公共层只补专属层没有的
    英文原文。同词异义（如 Frame 是「帧」还是「边框」）不要放这里。
    """
    try:
        with open(COMMON_FILE, encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        return {}
    except Exception:  # noqa: BLE001
        logger.exception("公共层词库解析失败")
        return {}
    if not isinstance(d, dict):
        return {}
    return {k: v for k, v in d.items() if isinstance(v, str) and not k.startswith("_")}


def load_noise():
    """噪声黑名单：草稿提取阶段直接丢掉的英文串，返回 (exact 集合, 正则列表)。

    支持两种写法：平铺数组（全部当整串匹配）或 {"exact": [...], "regex": [...]}。
    只影响「草稿里出现什么」，不影响注入——词库里已有的条目照常替换。
    """
    try:
        with open(NOISE_FILE, encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        return set(), []
    except Exception:  # noqa: BLE001
        logger.exception("噪声黑名单解析失败")
        return set(), []
    if isinstance(d, list):
        d = {"exact": d}
    exact, pats = set(), []
    if isinstance(d, dict):
        exact = {str(x) for x in (d.get("exact") or []) if isinstance(x, str)}
        for pat in d.get("regex") or []:
            try:
                pats.append(re.compile(pat))
            except re.error as e:  # noqa: BLE001
                logger.warning(f"噪声黑名单正则无效 {pat!r}: {e}")
    return exact, pats


def _noise_hit(val, noise=None):
    """一个英文字面量是否属于源码噪声（CSS / 正则 / console / 选择器）。"""
    exact, pats = noise or (set(), [])
    if val in exact:
        return True
    return any(p.search(val) for p in pats)


def _merged_table(table):
    """公共层打底 + 专属层覆盖：返回注入用的完整对照表。

    顺序不能反——专属层里同一个单词的译法是按插件语境定的，被公共层盖掉
    就会出现「这个词明明翻过却不生效」。
    """
    common = load_common()
    if not common:
        return dict(table)
    out = dict(common)
    out.update(table)
    return out


def _sha1_file(path):
    """文件内容哈希：增量提取靠它判断源 bundle 是否真的变了。"""
    h = hashlib.sha1()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def _snap_path(name):
    return os.path.join(SNAP_DIR, f"{name}.json")


def _read_snap(name):
    """读某插件上次提取的快照：{"hash":..., "keys":[...], "lits":[...]}。"""
    try:
        with open(_snap_path(name), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_snap(name, src_path, keys, lits):
    """记下这次提取的源哈希与集合，下次只算差集。"""
    data = {
        "src": src_path,
        "hash": _sha1_file(src_path),
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "keys": sorted(keys),
        "lits": sorted(lits),
    }
    try:
        os.makedirs(SNAP_DIR, exist_ok=True)
        with open(_snap_path(name), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
    except OSError as e:  # noqa: BLE001
        logger.warning(f"{name}: 快照写入失败 {e}")
    return data


def _snap_delta(snap, keys, lits):
    """本次提取相对上次快照的 (新增, 消失) 条目数。"""
    old = set(snap.get("keys") or []) | set(snap.get("lits") or [])
    new = set(keys) | set(lits)
    return len(new - old), len(old - new)


def _build_tm_raw():
    """聚合现成词库里的「英文 -> 中文」，作为翻译记忆库预填草稿建议。

    （真正的聚合主体；由 build_tm 负责缓存与落盘，别直接调这个。）

    只读正式词库（i18n/*.json + i18n/user/<目录名>.json），草稿不算——
    草稿里的是自己填的，回灌会自我强化。
    TM 命中的译文只进「建议」字段，不会自动变成正式词库，避免未审校的
    译法直接上线。
    """
    votes = {}  # 英文原文 -> {译文: 出现次数}
    files = []
    skip = {"manifest.json", "sources.json", "common.json", "noise.json"}
    try:
        for fn in sorted(os.listdir(ZH_DIR)):
            if fn.endswith(".json") and fn not in skip:
                files.append(os.path.join(ZH_DIR, fn))
    except OSError:
        pass
    try:
        for fn in sorted(os.listdir(USER_DIR)):
            if fn.endswith(".json") and not fn.endswith(".draft.json"):
                files.append(os.path.join(USER_DIR, fn))
    except OSError:
        pass

    for p in files:
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(d, dict):
            continue
        for k, v in d.items():
            if not isinstance(v, str) or not v.strip() or k.startswith("_"):
                continue
            if not _CJK_RE.search(v) or _CJK_RE.search(k):
                continue
            votes.setdefault(k, {})
            votes[k][v.strip()] = votes[k].get(v.strip(), 0) + 1

    entries = {}
    for k, cnt in votes.items():
        # 同一原文在多个词库里有不同译法时取票数最高的，其余记进 conflict 供人工统一
        ranked = sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))
        entries[k] = {
            "zh": ranked[0][0],
            "n": sum(cnt.values()),
            "conflict": [z for z, _c in ranked[1:]][:3],
        }
    return entries


# ---------------------------------------------------------------- TM 库持久化

_TM_CACHE = {"sig": None, "tm": {}}
_TM_SKIP = {"manifest.json", "sources.json", "common.json", "noise.json"}


def _tm_sources():
    """参与聚合的词库文件清单：i18n/*.json + i18n/user 下非草稿词库。"""
    out = []
    try:
        for fn in sorted(os.listdir(ZH_DIR)):
            if fn.endswith(".json") and fn not in _TM_SKIP:
                out.append(os.path.join(ZH_DIR, fn))
    except OSError:
        pass
    try:
        for fn in sorted(os.listdir(USER_DIR)):
            if fn.endswith(".json") and not fn.endswith(".draft.json"):
                out.append(os.path.join(USER_DIR, fn))
    except OSError:
        pass
    return out


def _tm_signature(sources):
    """词库签名：文件名 + 大小 + mtime 拼串哈希。词库一动签名就变，缓存自动失效。"""
    parts = []
    for p in sources:
        try:
            st = os.stat(p)
        except OSError:
            continue
        parts.append(f"{os.path.basename(p)}:{st.st_size}:{int(st.st_mtime)}")
    return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()


def _tm_load():
    """读 tm.json 缓存。缺失或坏了都返回 {}，交给上层重建。"""
    try:
        with open(TM_FILE, encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        return {}
    except Exception:  # noqa: BLE001
        logger.exception("TM 库读取失败，改为重建")
        return {}
    return d if isinstance(d, dict) else {}


def _tm_save(sig, tm, sources, cost=0.0):
    """把 TM 库写进 tm.json（先写临时文件再原子替换，避免半截文件）。"""
    data = {
        "_note": (
            "翻译记忆库缓存，由 build_tm 自动生成：把现成词库的已译条目聚合去重。"
            "词库改动后签名不符会自动重建，不要手改本文件。"
        ),
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "signature": sig,
        "sources": len(sources),
        "count": len(tm),
        "conflicts": sum(1 for v in tm.values() if v.get("conflict")),
        "entries": tm,
    }
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = TM_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, TM_FILE)
    except OSError as e:  # noqa: BLE001
        logger.warning(f"TM 库写入失败：{e}")
        return False
    logger.info(
        f"TM 库已重建：{len(tm)} 条 / 冲突 {data['conflicts']} 条"
        f"（来源 {len(sources)} 个词库，耗时 {cost:.2f}s）"
    )
    return True


def build_tm(force=False):
    """翻译记忆库入口，带三级缓存：进程内 → tm.json → 重新聚合。

    命中条件是词库签名一致（文件清单 + 大小 + mtime）。词库改了签名就变，
    自动重建并把新结果写回 tm.json。force=True 无条件重建。

    返回 {英文原文: {"zh": 译文, "n": 票数, "conflict": [其它译法]}}。
    """
    sources = _tm_sources()
    sig = _tm_signature(sources)
    if not force:
        if _TM_CACHE.get("sig") == sig and _TM_CACHE.get("tm"):
            return _TM_CACHE["tm"]
        cached = _tm_load()
        entries = cached.get("entries") if isinstance(cached.get("entries"), dict) else None
        if entries is not None and cached.get("signature") == sig:
            _TM_CACHE["sig"] = sig
            _TM_CACHE["tm"] = entries
            return entries
    t0 = time.time()
    tm = _build_tm_raw()
    _TM_CACHE["sig"] = sig
    _TM_CACHE["tm"] = tm
    _tm_save(sig, tm, sources, time.time() - t0)
    return tm


def tm_stats():
    """TM 库概况，供面板与日志显示。"""
    d = _tm_load()
    sources = _tm_sources()
    return {
        "path": TM_FILE,
        "exists": os.path.exists(TM_FILE),
        "count": int(d.get("count") or 0),
        "conflicts": int(d.get("conflicts") or 0),
        "generated": d.get("generated") or "",
        "sources": len(sources),
        "fresh": bool(d) and d.get("signature") == _tm_signature(sources),
    }


def _tm_norm(v):
    """TM 匹配用的归一化：大小写、空白、句尾标点不敏感。"""
    return re.sub(r"\s+", " ", str(v).strip().lower()).strip(" .,:;!?-…")


def _tm_suggest(values, tm):
    """给一批待译英文套 TM 建议，返回 {英文: 建议译文}（只含命中项）。

    先精确匹配，再按归一化（忽略大小写/空白/句尾标点）兜一次——
    「Restore Failed」和「restore failed.」这种同一句话不同写法能命中。
    """
    out = {}
    if not tm:
        return out
    norm = {}
    for k, hit in tm.items():
        nk = _tm_norm(k)
        if nk and nk not in norm:
            norm[nk] = hit
    for v in values:
        hit = tm.get(v) or norm.get(_tm_norm(v))
        if hit and hit.get("zh"):
            out[v] = hit["zh"]
    return out


def _draft_prev(name):
    """读上一版草稿（含人工译文），重新提取时用来继承已翻内容。"""
    try:
        with open(os.path.join(USER_DIR, f"{name}.draft.json"), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _prev_zh(prev, grp, key):
    """上一版草稿里这一条已有的译文（没有就空串）。"""
    v = (prev.get(grp) or {}).get(key)
    return v if isinstance(v, str) else ""


def load_manifest():
    """读 i18n/manifest.json，返回 {插件目录名: 条目}。

    清单是唯一的内置登记处：新增插件汉化只要加一条，或在 i18n/user/
    放 <插件目录名>.json 草稿，不必改 main.py。
    """
    try:
        with open(MANIFEST_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        logger.warning(f"词库清单不存在: {MANIFEST_FILE}")
        return {}
    except Exception:  # noqa: BLE001
        logger.exception("词库清单解析失败")
        return {}

    entries = data.get("entries") if isinstance(data, dict) else data
    out = {}
    for e in entries or []:
        if not isinstance(e, dict) or not e.get("plugin"):
            continue
        t = dict(e)
        t.setdefault("key", t["plugin"])
        t.setdefault("label", t["plugin"])
        t.setdefault("mode", "simple" if t.get("var") else "literal")
        t["source"] = "manifest"
        out[t["plugin"]] = t
    return out


def discover_targets():
    """可汉化目标 = 已安装插件 ∩ 有词库（每次调用重新读盘）。

    词库来源优先级：manifest 登记 > i18n/user/<插件目录名>.json 草稿。
    新装的插件只要词库就位就自动进入列表，不再依赖写死的名单——这是
    「装了插件却不汉化、面板反复提示未处理」那个死循环的根因修复。
    """
    targets = []
    manifest = load_manifest()
    try:
        names = sorted(os.listdir(PLUGIN_ROOT))
    except OSError as e:
        logger.warning(f"读取插件目录失败: {e}")
        return targets

    for name in names:
        if name == SELF_PLUGIN:
            continue
        pdir = os.path.join(PLUGIN_ROOT, name)
        bundle = os.path.join(pdir, "dist", "index.js")
        if not os.path.isdir(pdir) or not os.path.exists(bundle):
            continue

        t = manifest.get(name)
        if t:
            if not _plain_fs(t.get("file") or ""):
                logger.warning(f"{name}: 词库文件缺失（{t.get('file')}），跳过")
                continue
            targets.append(t)
            continue

        # 没有 manifest 条目：有 i18n/user/<目录名>.json 就按 literal 处理
        if _plain_fs(f"{name}.json"):
            targets.append(
                {
                    "key": name,
                    "plugin": name,
                    "label": _plugin_label(pdir, name),
                    "mode": "literal",
                    "file": f"{name}.json",
                    "source": "user",
                }
            )
    return targets


def _patched_plugins():
    """bundle 已被汉化（或存在原版备份）的插件目录名，还原时兜底用。"""
    out = []
    try:
        names = sorted(os.listdir(PLUGIN_ROOT))
    except OSError:
        return out
    for name in names:
        if name == SELF_PLUGIN:
            continue
        bundle = os.path.join(PLUGIN_ROOT, name, "dist", "index.js")
        if not os.path.exists(bundle):
            continue
        if looks_patched(bundle) or os.path.exists(backup_path(bundle)):
            out.append(name)
    return out

# PyInstaller 打包的 plugin_loader 会往环境里塞 LD_LIBRARY_PATH=/tmp/_MEIxxxx，
# 子进程（node）继承后可能去加载 _MEI 里的库而报 GLIBC 版本不符，所以要先剔掉。
_POISON_KEYS = (
    "LD_LIBRARY_PATH",
    "LD_PRELOAD",
    "PYTHONHOME",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "PYTHONEXECUTABLE",
)


# ---------------------------------------------------------------- 基础工具


def _env():
    """给子进程用的干净环境。"""
    env = {k: v for k, v in os.environ.items() if k not in _POISON_KEYS}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin")
    env.setdefault("HOME", "/home/deck")
    return env


def _node_bin():
    for path in NODE_CANDIDATES:
        if os.path.exists(path) and os.access(path, os.X_OK):
            return path
    return shutil.which("node", path=_env()["PATH"]) or ""


def _bundle_path(t):
    return os.path.join(PLUGIN_ROOT, t["plugin"], "dist", "index.js")


def js_object(data, indent="\t"):
    """把 dict 渲染成 JS 对象字面量（字符串全部 JSON 转义）。"""
    lines = ["{"]
    items = list(data.items())
    for i, (k, v) in enumerate(items):
        comma = "," if i < len(items) - 1 else ""
        lines.append(
            f"{indent}{json.dumps(k, ensure_ascii=False)}: "
            f"{json.dumps(v, ensure_ascii=False)}{comma}"
        )
    lines.append("}")
    return "\n".join(lines)


def find_block(src, start):
    """src[start] 必须是 '{'，返回与之配对的 '}' 的下标。"""
    if src[start] != "{":
        raise ValueError("起点不是左花括号")
    depth = 0
    i = start
    quote = None
    while i < len(src):
        c = src[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in "\"'`":
            quote = c
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError("花括号未闭合")


def replace_var(src, var, obj_src):
    """把 `var NAME = {...}` 整块替换为 obj_src，返回 (新文本, 是否命中)。"""
    m = re.search(r"var %s = \{" % re.escape(var), src)
    if not m:
        return src, False
    start = src.index("{", m.start())
    end = find_block(src, start)
    return src[:start] + obj_src + src[end + 1:], True


def insert_before(src, anchor, text):
    idx = src.find(anchor)
    if idx < 0:
        raise ValueError(f"找不到锚点: {anchor!r}")
    return src[:idx] + text + src[idx:]


def looks_patched(path):
    """bundle 是否已被汉化注入过（看补丁标记）。"""
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            head = f.read(4096)
    except OSError:
        return False
    return any(mark in head for mark in PATCH_MARKS)


def mark_source(src):
    """在注入产物开头打标记（幂等；旧标记升级成新标记）。"""
    for mark in PATCH_MARKS:
        if mark in src[:4096]:
            if mark == PATCH_MARK:
                return src
            return src.replace(mark, PATCH_MARK, 1)
    return PATCH_MARK + "\n" + src


def count_cjk(path):
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            return len(re.findall(r"[\u4e00-\u9fff]", f.read()))
    except OSError:
        return 0


def count_zh(zh):
    return sum(1 for v in zh.values() if re.search(r"[\u4e00-\u9fff]", str(v)))


def write_bundle(bundle, text):
    """原子写入；以 root 跑时把属主还原，保持与原文件一致。

    写之前先确认原版备份存在——所有注入路径最终都走这里，备份只需在
    这一处兜底，不会漏。
    """
    backup_bundle(bundle)
    st = os.stat(bundle)
    tmp = bundle + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.chmod(tmp, 0o755)
    os.replace(tmp, bundle)
    if os.geteuid() == 0:
        try:
            os.chown(bundle, st.st_uid, st.st_gid)
        except OSError:
            pass


def load_zh(fname):
    """读词库：支持 i18n/ 下的文件名，也支持 i18n/user/ 下的草稿与绝对路径。"""
    path = fname if os.path.isabs(fname) else (_plain_fs(fname) or os.path.join(ZH_DIR, fname))
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------- 注入逻辑


def patch_simple(t):
    """hltb / protondb：替换整块 var zhCn。"""
    bundle = _bundle_path(t)
    if not os.path.exists(bundle):
        return f"✗ {t['label']}: 未安装，跳过"
    zh = load_zh(t["file"])
    with open(bundle, encoding="utf-8", newline="") as f:
        src = f.read()
    new_src, hit = replace_var(src, t["var"], js_object(zh))
    if not hit:
        _stat(t["plugin"], len(zh), 0)
        return f"✗ {t['label']}: bundle 里没有 var {t['var']}（上游可能改了实现）"
    write_bundle(bundle, mark_source(new_src))
    _stat(t["plugin"], len(zh), len(zh))
    return f"✓ {t['label']}: 写入 {len(zh)} 条（中文 {count_zh(zh)} 条）"


def patch_lsfg(t):
    """Decky LSFG-VK：i18n/zh.json + bundle 语言映射与 zh 对象。"""
    pdir = os.path.join(PLUGIN_ROOT, t["plugin"])
    bundle = os.path.join(pdir, "dist", "index.js")
    if not os.path.exists(bundle):
        return f"✗ {t['label']}: 未安装，跳过"

    zh = load_zh(t["file"])
    with open(bundle, encoding="utf-8", newline="") as f:
        src = f.read()
    notes = []

    # 1) Steam 语言 -> 插件语言 的映射：只补充 zh，绝不重建
    #    重建会丢掉 korean/english/japanese 等原有条目，导致非中文界面空白
    m = re.search(r"var steam_language_map = \{", src)
    if not m:
        return f"✗ {t['label']}: bundle 里没有 steam_language_map"
    st = src.index("{", m.start())
    en = find_block(src, st)
    block = src[st:en + 1]
    add = [
        f'\t{json.dumps(k)}: "zh"'
        for k in ("zh-cn", "zh-tw")
        if not re.search(r"""["']?%s["']?\s*:""" % re.escape(k), block)
    ]
    if add:
        body = block[:-1].rstrip()
        if not body.endswith("{"):
            body += ","
        src = src[:st] + body + "\n" + ",\n".join(add) + "\n}" + src[en + 1:]
        notes.append(f"映射补充 {len(add)} 条")
    else:
        notes.append("映射已含 zh")

    # 2) var zh 对象（存在则替换，不存在则插在 var languages 前）
    zh_obj = js_object(zh)
    if re.search(r"var zh = \{", src):
        src, _ = replace_var(src, "zh", zh_obj)
        notes.append("替换 var zh")
    else:
        src = insert_before(src, "var languages = {", f"var zh = {zh_obj};\n\n")
        notes.append("插入 var zh")

    # 3) var languages 对象登记 zh
    m = re.search(r"var languages = \{", src)
    if not m:
        return f"✗ {t['label']}: bundle 里没有 var languages"
    st = src.index("{", m.start())
    en = find_block(src, st)
    if not re.search(r"\bzh\s*:", src[st:en + 1]):
        src = src[:en] + ",\n\tzh: zh" + src[en:]
        notes.append("languages 登记 zh")

    # 4) Object.freeze 包装对象登记 zh（getLangs 遍历的是这个对象）
    fm = re.search(r"Object\.freeze\(\{", src)
    if fm:
        st = src.index("{", fm.start())
        en = find_block(src, st)
        if not re.search(r"\bzh\s*:", src[st:en + 1]):
            src = src[:en] + ",\n    zh: zh" + src[en:]
            notes.append("freeze 登记 zh")

    zh_json_path = os.path.join(pdir, "i18n", "zh.json")
    os.makedirs(os.path.dirname(zh_json_path), exist_ok=True)
    try:
        st_orig = os.stat(zh_json_path)
    except OSError:
        st_orig = None
    with open(zh_json_path, "w", encoding="utf-8") as f:
        json.dump(zh, f, ensure_ascii=False, indent=2)
        f.write("\n")
    if st_orig is not None and os.geteuid() == 0:
        try:
            os.chown(zh_json_path, st_orig.st_uid, st_orig.st_gid)
        except OSError:
            pass

    # 5) 写死在 JSX 里的英文（面板标题、开关 label、toast / 错误文案）
    lit_name = t.get("lit")
    lit_hits = 0
    if lit_name:
        try:
            lit = load_zh(lit_name)
        except Exception as e:  # noqa: BLE001
            notes.append(f"硬编码词库读取失败（{e}）")
        else:
            src2, hits = apply_literals(
                src, lit, t.get("keep") or (), t.get("shield") or ()
            )
            if hits:
                src = src2
                lit_hits = hits
                notes.append(f"补译硬编码文案 {hits} 处")
            else:
                notes.append("硬编码文案无新增")

    write_bundle(bundle, mark_source(src))
    _stat(t["plugin"], len(zh), len(zh) + lit_hits)
    return (
        f"✓ {t['label']}: 词条 {len(zh)} 条（中文 {count_zh(zh)}）+ i18n/zh.json；"
        + "；".join(notes)
    )


# ---------------------------------------------------------------- literal 模式

# 正则字面量可能紧跟在哪些符号后面（用于跳过 /re/g 里的斜杠）
_REGEX_AFTER = set("=(,:;[!&|?{}+-*%<>~^")
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]")

# 字面量前面出现这些，说明它参与逻辑比较/查找/日志，不是 UI 文本
_LIT_BAD_CALL = (
    ".includes(", ".indexOf(", ".startsWith(", ".endsWith(", ".test(",
    ".match(", ".search(", ".split(", ".replace(", ".join(",
    ".log(", ".warn(", ".error(", ".debug(", ".info(",
    "getElementById(", "querySelector(", "querySelectorAll(",
    "import(", "require(",
)

_UNESC = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "'": "'", "\\": "\\", "`": "`", "/": "/"}


def _scan_regex(src, i):
    """i 指向 /，按 JS 正则字面量跳过（含字符类 [...]），返回结束位置。

    正则里常见 {}、[]、转义斜杠，不单独跳过的话括号深度会被打乱，
    模板插值扫描就会一路吞到文件尾，导致整段 UI 文案被当成一个字面量。
    不是合法正则（跨行/没闭合）时返回 None。
    """
    n = len(src)
    j = i + 1
    in_cls = False
    while j < n:
        ch = src[j]
        if ch == "\\":
            j += 2
            continue
        if ch == "\n":
            return None
        if in_cls:
            if ch == "]":
                in_cls = False
            j += 1
            continue
        if ch == "[":
            in_cls = True
            j += 1
            continue
        if ch == "/":
            j += 1
            while j < n and src[j].isalpha():
                j += 1
            return j
        j += 1
    return None


def _scan_expr(src, i):
    """i 指向模板插值 ${ 之后，返回表达式结束（右花括号后一位）位置。

    表达式里可能有嵌套花括号、引号、甚至嵌套模板，都要跳过。
    """
    n = len(src)
    depth = 1
    while i < n and depth:
        c = src[i]
        if c == "{":
            depth += 1
            i += 1
        elif c == "}":
            depth -= 1
            i += 1
        elif c in "'\"`":
            i = _scan_str(src, i)[0]
        elif c == "/" and i + 1 < n and src[i + 1] in "/*":
            if src[i + 1] == "/":
                j = src.find("\n", i)
                i = n if j < 0 else j
            else:
                j = src.find("*/", i + 2)
                i = n if j < 0 else j + 2
        elif c == "/":
            k = _scan_regex(src, i)
            i = k if k else i + 1
        else:
            i += 1
    return i


def _scan_str(src, i):
    """i 指向引号（' " `），返回 (结束位置, 原样内容)。模板串会正确跨过插值。"""
    n = len(src)
    q = src[i]
    j = i + 1
    buf = []
    while j < n:
        ch = src[j]
        if ch == "\\":
            buf.append(src[j:j + 2])
            j += 2
            continue
        if ch == q:
            return j + 1, "".join(buf)
        if q == "`" and ch == "$" and j + 1 < n and src[j + 1] == "{":
            k = _scan_expr(src, j + 2)
            buf.append(src[j:k])
            j = k
            continue
        buf.append(ch)
        j += 1
    return n, "".join(buf)


def scan_literals(src):
    """扫描 JS 字符串字面量，返回 [(start, end, raw_content)]，跳过注释。"""
    out = []
    i, n = 0, len(src)
    prev = ""
    while i < n:
        c = src[i]
        if c == "/" and i + 1 < n:
            if src[i + 1] == "/":
                j = src.find("\n", i)
                i = n if j < 0 else j
                continue
            if src[i + 1] == "*":
                j = src.find("*/", i + 2)
                i = n if j < 0 else j + 2
                continue
        if c in "'\"`":
            j, raw = _scan_str(src, i)
            out.append((i, j, raw))
            i = j
            prev = c
            continue
        if c == "/" and prev in _REGEX_AFTER:
            k = _scan_regex(src, i)
            if k:
                i = k
                prev = "/"
                continue
        if not c.isspace():
            prev = c
        i += 1
    return out


def decode_js(raw):
    """还原 JS 字符串转义（够用版，含 \\uXXXX）。"""
    out = []
    i = 0
    n = len(raw)
    while i < n:
        c = raw[i]
        if c == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == "u" and i + 6 <= n:
                try:
                    out.append(chr(int(raw[i + 2:i + 6], 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
            if nxt == "x" and i + 4 <= n:
                try:
                    out.append(chr(int(raw[i + 2:i + 4], 16)))
                    i += 4
                    continue
                except ValueError:
                    pass
            out.append(_UNESC.get(nxt, "\\" + nxt))
            i += 2
            continue
        out.append(c)
        i += 1
    # JS 里非 BMP 字符（emoji 等）写成两个 \uXXXX 代理，逐个 chr() 出来会变成
    # 两个孤立代理字符，和词条里的真 emoji 永远匹配不上；这里按 UTF-16 重新
    # 组合一次，把代理对并回单码点（孤立代理原样保留，不影响其它串）。
    s = "".join(out)
    try:
        return s.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return s


def literal_ctx_ok(src, start, end):
    """判断这个字面量是不是「UI 文本」位置；不是就放过，避免改坏逻辑。"""
    before = src[max(0, start - 60):start].rstrip()
    after = src[end:end + 24].lstrip()

    for bad in _LIT_BAD_CALL:
        if before.endswith(bad.rstrip()):
            return False
    for op in ("===", "!==", "==", "!=", "=>"):
        if before.endswith(op) or after.startswith(op):
            return False
    if re.search(r"(?:^|[^\w$.])case\s*$", before):
        return False
    # 对象字面量的 key：前面是 { 或 , 且后面紧跟 :
    if after.startswith(":") and not after.startswith("::"):
        if before.endswith("{") or before.endswith(",") or before == "":
            return False
    return True


def _quote_literal(text, q):
    """按原字面量类型重新包裹。

    模板串里的 ${...} 与嵌套模板都是代码结构，必须原样保留——不能转义
    反引号，否则插值表达式里出现 \\` 直接语法错误。
    """
    if q == "`":
        return "`" + text + "`"
    return json.dumps(text, ensure_ascii=False)


def _shield_ranges(src, pats):
    """把 shield 正则命中的整段算成受保护区，区内的字面量一律不动。

    和 keep 的区别：keep 只看字面量前面 60 个字符的上下文，够不着「这个串
    属于上方某个数组」这种判断。像 NSL 的 TERMINATION_EXCLUDED_GAMES 是一组
    启动器名，会和 Steam 快捷方式名做小写精确比对，翻了功能就坏——但同一批
    名字在别处又是 label 显示文案，必须翻。只能按区间区分。
    """
    out = []
    for pat in pats or ():
        try:
            for mt in re.finditer(pat, src, re.S):
                out.append((mt.start(), mt.end()))
        except re.error as e:  # noqa: BLE001
            logger.warning(f"shield 正则无效 {pat!r}: {e}")
    return out


def apply_literals(src, table, keep=(), shield=(), report=None):
    """把 src 里出现在 UI 位置的英文字面量替换成词条中文，返回 (新文本, 替换处数)。

    keep 是一组正则：字面量所在位置的上下文命中任一正则时跳过（当参数用、
    值会传给后端的字符串，不能翻）。
    shield 是一组正则：命中区间内的字面量全部跳过（逻辑比对用的名单、枚举表）。
    report 传入 list 时，命中的英文原文会追加进去，用来分辨命中来自专属层还是公共层。
    """
    guards = _shield_ranges(src, shield)
    picks = []
    for start, end, raw in scan_literals(src):
        val = decode_js(raw)
        if val not in table:
            continue
        if _CJK_RE.search(val):  # 已经是中文，别二次替换
            continue
        if guards and any(a <= start < b for a, b in guards):
            continue
        if keep:
            before_ctx = src[max(0, start - 60):start]
            if any(re.search(pat, before_ctx) for pat in keep):
                continue
        if not literal_ctx_ok(src, start, end):
            continue
        picks.append((start, end, src[start], table[val]))
        if report is not None:
            report.append(val)
    for start, end, q, zh in reversed(picks):
        src = src[:start] + _quote_literal(zh, q) + src[end:]
    return src, len(picks)


def patch_literal(t):
    """literal 模式：按英文原文替换 bundle 里的 UI 字面量。

    对照表 = 公共层打底 + 插件专属层覆盖。专属层永远优先，公共层只补这个
    插件没单独收的通用词；命中里来自公共层的处数单独报出来，方便审校。
    """
    bundle = _bundle_path(t)
    if not os.path.exists(bundle):
        return f"✗ {t['label']}: 未安装，跳过"
    try:
        base = load_zh(t["file"])
    except Exception as e:  # noqa: BLE001
        return f"✗ {t['label']}: 词条读取失败（{e}）"
    zh = _merged_table(base)
    with open(bundle, encoding="utf-8", newline="") as f:
        src = f.read()
    hit_vals = []
    new_src, hits = apply_literals(
        src, zh, t.get("keep") or (), t.get("shield") or (), hit_vals
    )
    common_hits = sum(1 for v in hit_vals if v not in base)
    tail = f"，公共层 {common_hits} 处" if common_hits else ""
    if hits == 0:
        # 已注入过的 bundle 里英文原文基本都换掉了，再点一次会命中 0 处；
        # 这不是失败，词条若有新增才需要真替换，所以按提示处理。
        if looks_patched(bundle):
            _stat(t["plugin"], len(base), 0, skipped=True)
            return f"· {t['label']}: 已是汉化版，无新增词条可注入"
        if count_cjk(bundle) >= CJK_HINT:
            _stat(t["plugin"], len(base), 0, skipped=True)
            return f"· {t['label']}: 已是中文，无需注入"
        _stat(t["plugin"], len(base), 0)
        return f"✗ {t['label']}: 一条都没命中（{len(base)} 条词条，上游可能已改文案）"
    write_bundle(bundle, mark_source(new_src))
    _stat(t["plugin"], len(base), hits)
    return f"✓ {t['label']}: 替换 {hits} 处（词条 {len(base)} 条{tail}）"


# ---------------------------------------------------------------- 备份与还原


def backup_path(bundle):
    """原版 bundle 的备份路径。

    兼容两种命名：本插件写的「绝对路径把 / 换成 __」（开头会带 __），以及
    早期脚本写下的去掉前导 __ 的旧名。两种都认，才能还原老插件。
    """
    name = bundle.replace(os.sep, "__") + ".orig"
    p = os.path.join(BACKUP_DIR, name)
    if os.path.exists(p):
        return p
    if name.startswith("__"):
        legacy = os.path.join(BACKUP_DIR, name.lstrip("_"))
        if os.path.exists(legacy):
            return legacy
    return p


def backup_bundle(bundle):
    """首次改动前存一份原版 bundle，返回 (路径, 状态)。

    状态：new 新建 / kept 已有备份未动 / patched 当前已是汉化版且没有
    历史备份（拿不到原版）/ error 写盘失败。
    已存在的备份绝不覆盖，否则还原点会被汉化版顶掉。
    """
    bp = backup_path(bundle)
    if os.path.exists(bp):
        return bp, "kept"
    if looks_patched(bundle):
        return "", "patched"
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        shutil.copy2(bundle, bp)
        if os.geteuid() == 0:
            try:
                st = os.stat(bundle)
                os.chown(bp, st.st_uid, st.st_gid)
            except OSError:
                pass
        return bp, "new"
    except OSError as e:  # noqa: BLE001
        logger.warning(f"备份失败 {bundle}: {e}")
        return "", "error"


def restore_one(t):
    """把某个插件还原成原版，返回结果行。"""
    bundle = _bundle_path(t)
    if not os.path.exists(bundle):
        return f"· {t['label']}: 未安装，跳过"
    if not looks_patched(bundle):
        return f"· {t['label']}: 已是原版，无需还原"
    bp = backup_path(bundle)
    if not os.path.exists(bp):
        return f"✗ {t['label']}: 没有原版备份，无法还原"
    try:
        with open(bp, encoding="utf-8", newline="") as f:
            text = f.read()
        write_bundle(bundle, text)
    except OSError as e:  # noqa: BLE001
        return f"✗ {t['label']}: 还原失败（{e}）"
    return f"✓ {t['label']}: 已还原成原版"


def _resolve_restore_targets(wanted):
    """还原目标：wanted 为空 -> 所有有词库的 + 已汉化但词库已被删的插件。

    后者很关键：词库被同步掉/删掉后，插件仍然是汉化状态，如果还原只认
    词库清单，这些插件就再也退不回原版了。
    """
    targets = discover_targets()
    if wanted is None:
        known = {t["plugin"] for t in targets}
        for name in _patched_plugins():
            if name not in known:
                targets.append(
                    {
                        "key": name,
                        "plugin": name,
                        "label": _plugin_label(os.path.join(PLUGIN_ROOT, name), name),
                    }
                )
        return targets

    out, seen = [], set()
    for name in sorted(wanted):
        t = next((x for x in targets if name in (x["key"], x["plugin"])), None)
        t = t or {"key": name, "plugin": name, "label": name}
        if t["plugin"] in seen:
            continue
        seen.add(t["plugin"])
        out.append(t)
    return out


def run_restore(wanted):
    """还原指定插件；wanted 为 None 表示全部。返回结果摘要。"""
    lines, ok, done = [], True, 0
    for t in _resolve_restore_targets(wanted):
        try:
            line = restore_one(t)
        except Exception as e:  # noqa: BLE001
            ok = False
            line = f"✗ {t['label']}: {e}"
            logger.exception(f"{t['plugin']} 还原失败")
        if line.startswith("✗"):
            ok = False
        if line.startswith("✓"):
            done += 1
        lines.append(line)
    if not lines:
        lines = ["没有匹配到任何插件"]
        ok = False
    state = {
        "ok": ok,
        "lines": lines,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "need_reload": done > 0,
        "count": done,
    }
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)
    except OSError as e:  # noqa: BLE001
        logger.warning(f"状态写入失败: {e}")
    return state


def _norm_keys(keys):
    """把前端传来的 key 列表统一成 set。"""
    if isinstance(keys, str):
        return {k.strip() for k in keys.split(",") if k.strip()}
    if keys is None:
        return set()
    try:
        return {str(k).strip() for k in keys if str(k).strip()}
    except TypeError:
        return set()


# ---------------------------------------------------------------- 校验与状态


def verify(plugins):
    """用 node --check 校验指定插件的 bundle 语法；node 不在则跳过。"""
    node = _node_bin()
    if not node:
        return {"ok": True, "skipped": True, "msg": "未找到 node，跳过语法校验"}
    lines = []
    ok = True
    for p in plugins:
        bundle = os.path.join(PLUGIN_ROOT, p["plugin"], "dist", "index.js")
        if not os.path.exists(bundle):
            continue
        try:
            r = subprocess.run(
                [node, "--check", bundle],
                capture_output=True,
                text=True,
                timeout=120,
                env=_env(),
            )
        except Exception as e:  # noqa: BLE001
            ok = False
            lines.append(f"✗ {p['label']}: 校验没跑起来（{e}）")
            continue
        if r.returncode == 0:
            lines.append(f"✓ {p['label']}: 语法正常")
        else:
            ok = False
            head = (r.stderr or r.stdout).strip().splitlines()
            lines.append(f"✗ {p['label']}: {head[0] if head else '未知错误'}")
    return {"ok": ok, "skipped": False, "msg": "\n".join(lines)}


def _plugin_label(pdir, fallback):
    try:
        with open(os.path.join(pdir, "plugin.json"), encoding="utf-8") as f:
            d = json.load(f)
        name = d.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    except Exception:  # noqa: BLE001
        pass
    return fallback


def list_plugins():
    """扫描插件目录，返回全部已安装插件及其汉化状态。

    每次调用都重新读盘，所以新装的插件会自动出现在面板列表里。
    """
    items = []
    targets = {t["plugin"]: t for t in discover_targets()}
    try:
        names = sorted(os.listdir(PLUGIN_ROOT))
    except OSError as e:
        logger.warning(f"读取插件目录失败: {e}")
        return items

    for name in names:
        pdir = os.path.join(PLUGIN_ROOT, name)
        if not os.path.isdir(pdir):
            continue
        bundle = os.path.join(pdir, "dist", "index.js")
        if not os.path.exists(bundle):
            continue

        t = targets.get(name)
        label = t["label"] if t else _plugin_label(pdir, name)
        cjk = count_cjk(bundle)
        marked = looks_patched(bundle)
        strings = 0
        error = ""
        if t:
            try:
                strings = len(load_zh(t["file"]))
            except Exception as e:  # noqa: BLE001
                error = f"词条读取失败: {e}"
            translated = marked
        else:
            # 没有词条的插件：只能看 bundle 里本来有没有中文
            translated = cjk >= CJK_HINT

        # 没有正式词库的插件：带一份草稿状态，面板上标「缺词库 · 草稿 N 条待译」。
        # 有正式词库的（t 命中）不需要草稿提示，省掉这次读盘。
        draft = None
        if not t:
            try:
                draft = _draft_info(name)
            except Exception:  # noqa: BLE001
                draft = None

        items.append(
            {
                "key": t["key"] if t else name,
                "plugin": name,
                "label": label,
                "translatable": bool(t),
                "translated": bool(translated),
                "marked": bool(marked),
                "strings": strings,
                "cjk": cjk,
                "self": name == SELF_PLUGIN,
                "error": error,
                "draft": draft,
            }
        )

    # 可汉化的排前面；同组里未汉化在前，方便一眼看到要处理的
    items.sort(key=lambda i: (0 if i["translatable"] else 1, i["translated"], i["label"].lower()))
    return items


def _scan_summary(plugins):
    """给扫描结果算几个汇总数，前端直接显示。"""
    translated = sum(1 for p in plugins if p["translated"])
    pending = sum(1 for p in plugins if p["translatable"] and not p["translated"])
    drafts = [p.get("draft") for p in plugins if (p.get("draft") or {}).get("exists")]
    return {
        "count": len(plugins),
        "translated": translated,
        "pending": pending,
        "draft_files": len(drafts),
        "draft_todo": sum(d.get("todo", 0) for d in drafts),
        "time": time.strftime("%H:%M:%S"),
    }


def load_last():
    """读上一次汉化结果（没有则 None）。"""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def run_selected(wanted):
    """只汉化 wanted 里的插件（key 或目录名都认），返回结果摘要。"""
    lines = []
    ok = True
    done = []
    dict_total = hit_total = 0
    zero = []
    for t in discover_targets():
        if t["key"] not in wanted and t["plugin"] not in wanted:
            continue
        try:
            fn = {"lsfg": patch_lsfg, "literal": patch_literal}.get(t["mode"], patch_simple)
            line = fn(t)
            if line.startswith("✗"):
                ok = False
            lines.append(line)
            done.append({"plugin": t["plugin"], "label": t["label"]})
            s = _LAST_STATS.get(t["plugin"]) or {}
            # 跳过类（已是汉化版/上游自带中文）不计入词库与零命中统计，
            # 否则重复点一次就会把「无新增」误报成「词库对不上」。
            if not s.get("skipped"):
                dict_total += s.get("dict", 0)
                hit_total += s.get("hit", 0)
                # 零命中不一定返回 ✓：literal / simple 模式一条都没替换时返回的是 ✗，
                # 只看 ✓ 会把「词库整体对不上当前版本」的插件漏报，所以按统计数字判定。
                if s.get("dict", 0) > 0 and s.get("hit", 0) == 0:
                    zero.append(t["label"])
        except Exception as e:  # noqa: BLE001
            ok = False
            lines.append(f"✗ {t['label']}: {e}")
            logger.exception(f"{t['plugin']} 注入失败")

    if not done:
        return {
            "ok": False,
            "lines": ["没有选中可汉化的插件（未汉化列表里勾选后再点确定）"],
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "need_reload": False,
            "count": 0,
        }

    # 命中统计：词库再多，一条对不上也是白注（比如上游改了文案），
    # 静默失败比报错更难查，所以每次都在结果里亮出来。
    lines.append(f"命中统计：注入 {hit_total} 处 / 词库 {dict_total} 条")
    if zero:
        lines.append(f"⚠ {', '.join(zero)}: 一条都没命中，词库可能已对不上当前版本")
        logger.warning(f"零命中插件: {', '.join(zero)}")
    ver = verify(done)
    if not ver["ok"]:
        ok = False
    lines.append(ver["msg"])

    state = {
        "ok": ok,
        "lines": lines,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "need_reload": ok,
        "count": len(done),
    }
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        logger.warning(f"状态写入失败: {e}")
    return state


# ---------------------------------------------------------------- 词库草稿提取

# 一眼像人写的英文 UI 文案（不是路径、变量名、常量名、URL）
_EN_UI_RE = re.compile(
    r"^[A-Za-z][A-Za-z0-9 \t'\"“”,.!?:;()\[\]/&%+*#@<>_\-–—…|·]{1,119}$"
)
_EN_SKIP_RE = re.compile(
    r"^(?:https?://|www\.|#|\d)"
    r"|\.(?:png|jpe?g|svg|gif|webp|css|js|json|ts|tsx|py|sh|log)$"
    r"|^[a-z][a-z0-9_]*$",  # 纯小写标识符：变量名 / 键名，不当文案
    re.I,
)
# UI 属性名后面的字面量才算强证据（打包后的 JSX 也保留这些键）
_UI_ATTR_RE = re.compile(
    r"(?:children|label|title|placeholder|description|desc|text|tooltip|"
    r"message|msg|heading|caption|alt|aria-label)\s*:\s*$"
)
# 打包进 bundle 的依赖库错误信息 / 元数据，不是 UI 文案
_LIB_NOISE_RE = re.compile(
    r"constructor|prototype|undefined|null|use strict|deserialize|"
    r"paramtypes|design:|__proto__|Symbol\.|is not a function|"
    r"Invariant|precision limit|class as a function|Expected a function",
    re.I,
)
# 带变音符号 / 西里尔字母的串多是插件自带的法德西俄词条，不是英文原文
_NON_EN_RE = re.compile(r"[\u00c0-\u024f\u0400-\u04ff]")
# 代码片段混进草稿很常见（`return this;`、`a = b`、箭头函数），一律当噪声
_CODE_LIKE_RE = re.compile(
    r"^(?:return|const|let|var|function|if|else|for|while|do|import|export|"
    r"class|new|typeof|await|yield|switch|case|break|continue|try|catch|"
    r"finally|throw|delete|void)\b"
    r"|[;{}]\s*$|=>|\s=\s|\)\s*;"
)
_KEY_CALL_RE = re.compile(
    r"\b(?:t|lang|translate|i18next\.t)\(\s*(['\"])([A-Za-z0-9_.\-]{1,80})\1"
)


def _en_ui_candidate(val, src=None, start=None, end=None):
    """这个字面量看起来是不是一条可翻的英文 UI 文案。

    src/start/end 给了就看上下文：属性名（label/title/children…）后面
    是强证据；抛错语句、库元数据直接排除；剩下只收短句，长技术串丢掉。
    """
    v = val.strip()
    if len(v) < 2 or v != val:
        return False
    if not _EN_UI_RE.match(v) or _EN_SKIP_RE.match(v):
        return False
    if not re.search(r"[A-Za-z]{2}", v) or _LIB_NOISE_RE.search(v):
        return False
    if _NON_EN_RE.search(v):
        return False
    if _CODE_LIKE_RE.search(v):
        return False
    # 纯大写常量名（CONFIG_XXX / MAX_COUNT）不是文案
    if re.match(r"^[A-Z][A-Z0-9_]*$", v):
        return False
    if src is None:
        return True

    before = src[max(0, start - 64):start]
    if re.search(r"(?:throw\s+new|new\s+Error)\s*\([^()]*$", before):
        return False
    if _UI_ATTR_RE.search(before):
        return True
    # 没有属性名上下文时只收短句/首字母大写的短语，长串多为技术文本
    return len(v) <= 40 and (" " in v or v[:1].isupper())


def _extract_source(name):
    """提取用的英文源：优先原版备份（已汉化的 bundle 里英文已被换掉）。"""
    bundle = os.path.join(PLUGIN_ROOT, name, "dist", "index.js")
    bp = backup_path(bundle)
    if os.path.exists(bp):
        return bp, "orig"
    return bundle, "current"


def extract_one(name, table=None, mode=None, prev=None, noise=None, tm=None):
    """从一个插件的 bundle 里提词库草稿，返回 (草稿, 统计, 源类型)。

    能提到两类：
    · key_entries：t("KEY") / lang("KEY") / translate("KEY") 的字符串字面量键
    · literal_entries：UI 位置上的英文字面量（面板标题、按钮、toast 等）
    来源优先取「首次汉化前的原版备份」——已汉化的 bundle 里英文原文已经
    被中文顶掉，直接扫当前文件只能扫到打包进来的依赖库代码。

    三个可选输入决定草稿「不重复劳动」：
    · table：正式词库（含 lit 补译），命中的直接算已译
    · prev：上一版草稿，人工填过的译文原样继承，不会被重提冲掉
    · tm：翻译记忆库，其中条目给建议值放在 tm_suggest，不算已译
    噪声（CSS / 正则 / console 日志等）按 noise.json 剔除，不进草稿。

    模板字符串、变量拼接出来的 key、独立打包的 i18n 资源提不到，这类插件
    只能人工补，所以草稿是「降低录入量」的辅助，不是全自动建模。
    """
    path, source = _extract_source(name)
    with open(path, encoding="utf-8", newline="") as f:
        src = f.read()

    table = table or {}
    prev = prev or {}
    noise = load_noise() if noise is None else noise
    tm = build_tm() if tm is None else tm

    keys, lits = {}, {}
    for m in _KEY_CALL_RE.finditer(src):
        k = m.group(2)
        if _noise_hit(k, noise):
            continue
        keys.setdefault(k, table.get(k) or _prev_zh(prev, "key_entries", k))
    # simple 模式的词库是 key->中文（整体替换插件自带 var），原文段对它没用
    literals = scan_literals(src) if mode != "simple" else ()
    for start, end, raw in literals:
        val = decode_js(raw)
        if _CJK_RE.search(val):
            continue
        if _noise_hit(val, noise):
            continue
        if not _en_ui_candidate(val, src, start, end):
            continue
        if not literal_ctx_ok(src, start, end):
            continue
        lits.setdefault(val, table.get(val) or _prev_zh(prev, "literal_entries", val))

    # TM 建议只填空缺项：已有译文（词库或上次草稿）的条目不再套建议
    tm_suggest = {
        "key_entries": _tm_suggest([k for k, v in keys.items() if not v], tm),
        "literal_entries": _tm_suggest([v for v, z in lits.items() if not z], tm),
    }
    if not tm_suggest["key_entries"]:
        tm_suggest.pop("key_entries")
    if not tm_suggest["literal_entries"]:
        tm_suggest.pop("literal_entries")

    draft = {
        "_note": (
            "词库草稿（自动生成）：literal_entries 补完中文后另存为 "
            "i18n/user/<插件目录名>.json（平铺 英文->中文，literal 模式直接可用）；"
            "key_entries 供 t(key) 型插件做 key 词库。值为空表示还没翻；"
            "tm_suggest 是从现成词库套来的建议译文，仅供参照，不会自动生效。"
        ),
        "plugin": name,
        "source": source,
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "key_entries": dict(sorted(keys.items())),
        "literal_entries": dict(sorted(lits.items())),
    }
    if tm_suggest:
        draft["tm_suggest"] = tm_suggest

    def _done(grp):
        return sum(1 for v in grp.values() if v)

    return draft, {
        "keys": len(keys),
        "keys_done": _done(keys),
        "lits": len(lits),
        "lits_done": _done(lits),
        "tm": sum(len(v) for v in tm_suggest.values()),
    }, source


def run_extract(wanted=None, write=True):
    """给已装插件反向提取词库草稿；write=False 只统计不落盘。

    草稿写到 i18n/user/<插件目录名>.draft.json，后缀 .draft 不会被
    discover_targets 当正式词库加载（空值注入会把英文替换成空串）。
    """
    lines, ok, count, scanned = [], True, 0, 0
    targets = {t["plugin"]: t for t in discover_targets()}
    noise = load_noise()
    tm = build_tm()
    for p in list_plugins():
        name = p["plugin"]
        if p["self"]:
            continue
        if wanted and name not in wanted and p["key"] not in wanted:
            continue

        # 主词库 + lit 词库一起当已知译文，草稿里就能标出哪些已经翻过
        table = {}
        t = targets.get(name)
        for fn in ((t.get("file"), t.get("lit")) if t else ()):
            if not fn:
                continue
            try:
                table.update(load_zh(fn))
            except Exception:  # noqa: BLE001
                logger.warning(f"{name}: 词库读取失败 {fn}")
        try:
            draft, st, _src_kind = extract_one(
                name, table, (t or {}).get("mode"),
                prev=_draft_prev(name), noise=noise, tm=tm,
            )
        except Exception as e:  # noqa: BLE001
            ok = False
            lines.append(f"✗ {p['label']}: 提取失败（{e}）")
            logger.exception(f"{name} 提取失败")
            continue

        scanned += 1
        if st["keys"] == 0 and st["lits"] == 0:
            lines.append(f"· {p['label']}: 没提到可翻文案（文案可能在独立语言包里）")
            continue

        snap = _read_snap(name)
        add, gone = _snap_delta(snap, draft["key_entries"], draft["literal_entries"])
        head = (
            f"key {st['keys']} 条（已译 {st['keys_done']}）"
            f" / 原文 {st['lits']} 条（已译 {st['lits_done']}）"
            f" [源:{_src_kind}]"
        )
        if add or gone:
            head += f" · 较上次新增 {add} 条、消失 {gone} 条"
        if st.get("tm"):
            head += f" · TM 建议 {st['tm']} 条"
        if not write:
            lines.append(f"· {p['label']}: {head}")
            continue

        try:
            os.makedirs(USER_DIR, exist_ok=True)
            path = os.path.join(USER_DIR, f"{name}.draft.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(draft, f, ensure_ascii=False, indent=2)
                f.write("\n")
        except OSError as e:
            ok = False
            lines.append(f"✗ {p['label']}: 草稿写入失败（{e}）")
            continue
        _write_snap(
            name, _extract_source(name)[0],
            draft["key_entries"], draft["literal_entries"],
        )
        count += 1
        lines.append(f"✓ {p['label']}: {head} → i18n/user/{name}.draft.json")
        # 开了自动回填的：TM 命中的建议当场落正式词库，未命中留空等人工
        if load_settings().get("auto_backfill"):
            try:
                r = backfill_tm(name, draft, tm=tm)
            except Exception as e:  # noqa: BLE001
                ok = False
                logger.exception(f"{name} TM 回填失败")
                lines.append(f"  ↳ TM 回填异常（{e}）")
            else:
                if r["written"]:
                    files = ", ".join(sorted(set(r["files"])))
                    lines.append(f"  ↳ TM 自动回填 {r['written']} 条 → {files}")
                if r["skipped"]:
                    lines.append(f"  ↳ 跳过 {len(r['skipped'])} 条（留人工）")

    if not lines:
        lines = ["没有可提取的插件"]
    return {
        "ok": ok,
        "lines": lines,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "need_reload": False,
        "count": count,
        "scanned": scanned,
    }


# ---------------------------------------------------------------- 草稿流转

DRAFT_SUFFIX = ".draft.json"
OUT_DIR = os.path.join(SELF_DIR, "out")


def _draft_path(name):
    """<插件目录名>.draft.json 的绝对路径（.draft 后缀不会被当正式词库加载）。"""
    return os.path.join(USER_DIR, f"{name}{DRAFT_SUFFIX}")


def _draft_info(name):
    """读一份草稿的状态：条目总数、待译数、是否比源码旧（stale）。"""
    path = _draft_path(name)
    info = {
        "path": path,
        "exists": False,
        "total": 0,
        "todo": 0,
        "done": 0,
        "tm": 0,
        "generated": "",
        "stale": False,
    }
    if not os.path.exists(path):
        return info
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:  # noqa: BLE001
        return info

    total = todo = done = 0
    for grp in ("key_entries", "literal_entries"):
        for v in (d.get(grp) or {}).values():
            total += 1
            if isinstance(v, str) and v.strip():
                done += 1
            else:
                todo += 1
    tmn = 0
    tms = d.get("tm_suggest") or {}
    if isinstance(tms, dict):
        for grp in tms.values():
            if isinstance(grp, dict):
                tmn += len(grp)
    info.update(
        exists=True,
        total=total,
        todo=todo,
        done=done,
        tm=tmn,
        generated=d.get("generated", ""),
    )
    # 源 bundle（优先原版备份）比草稿新 → 上游改了文案，草稿要重提
    try:
        src = _extract_source(name)[0]
        info["stale"] = os.path.getmtime(path) < os.path.getmtime(src)
    except OSError:
        pass
    return info


def auto_drafts(plugins=None, force_backfill=False):
    """给「已安装但没有正式词库」的插件自动落草稿。

    已存在且不比源码旧的草稿跳过；上游更新导致 stale 的会重提一次，但：
    · 源文件内容哈希没变（只是 mtime 变）→ 不重提
    · 重提时继承旧草稿里人工填过的译文，只补新增条目，不清空已有成果
    force_backfill：True 时不管 auto_backfill 设置都跑一轮 TM 回填
    （后台监听走这条路，新插件落草稿后当轮就回填）。
    返回值 (新建名单, 结果行)。
    """
    made, lines = [], []
    targets = {t["plugin"]: t for t in discover_targets()}
    noise = load_noise()
    tm = build_tm()
    for p in plugins if plugins is not None else list_plugins():
        name = p["plugin"]
        if p.get("self") or name in targets:
            continue
        info = _draft_info(name)
        if info["exists"] and info["total"] > 0 and not info["stale"]:
            continue
        snap = _read_snap(name)
        if info["exists"] and info["total"] > 0 and snap.get("hash"):
            if snap["hash"] == _sha1_file(_extract_source(name)[0]):
                continue
        try:
            draft, st, _src_kind = extract_one(
                name, {}, None, prev=_draft_prev(name), noise=noise, tm=tm,
            )
        except Exception as e:  # noqa: BLE001
            lines.append(f"✗ {p['label']}: 草稿提取失败（{e}）")
            logger.exception(f"{name} 草稿提取失败")
            continue
        n = st["keys"] + st["lits"]
        if n == 0:
            continue
        try:
            os.makedirs(USER_DIR, exist_ok=True)
            with open(_draft_path(name), "w", encoding="utf-8") as f:
                json.dump(draft, f, ensure_ascii=False, indent=2)
                f.write("\n")
        except OSError as e:  # noqa: BLE001
            lines.append(f"✗ {p['label']}: 草稿写入失败（{e}）")
            continue
        add, gone = _snap_delta(snap, draft["key_entries"], draft["literal_entries"])
        _write_snap(
            name, _extract_source(name)[0],
            draft["key_entries"], draft["literal_entries"],
        )
        made.append(name)
        tail = ""
        if snap and (add or gone):
            tail += f"，较上次新增 {add} 条、消失 {gone} 条"
        if st.get("tm"):
            tail += f"，TM 建议 {st['tm']} 条"
        lines.append(f"＋ {p['label']}: 缺词库，已落草稿 {n} 条（待译{tail}）")
        if force_backfill or load_settings().get("auto_backfill"):
            try:
                r = backfill_tm(name, draft, tm=tm)
            except Exception as e:  # noqa: BLE001
                logger.exception(f"{name} TM 回填失败")
                lines.append(f"  ↳ TM 回填异常（{e}）")
            else:
                if r["written"]:
                    files = ", ".join(sorted(set(r["files"])))
                    lines.append(f"  ↳ TM 自动回填 {r['written']} 条 → {files}")
                if r["skipped"]:
                    lines.append(f"  ↳ 跳过 {len(r['skipped'])} 条（留人工）")
    return made, lines


# ---------------------------------------------------------------- 插件目录监听
# 后台任务：启动先扫一遍，之后每 WATCH_INTERVAL 秒比对一次插件目录签名，
# 目录有变动（新装插件 / 上游更新）就重扫：缺词库的落草稿，并当轮 TM 回填。
_WATCH_LOCK = threading.Lock()
_WATCH_STATE = {
    "last": "",
    "ticks": 0,
    "checks": 0,
    "made": [],
    "error": "",
    "sig": {},
}


def _watch_signature():
    """插件目录签名：{插件目录名: plugin.json|dist/index.js 的大小与 mtime}。

    体积/mtime 任一变化都算变动，所以插件被上游更新后也会重扫一轮。
    """
    sig, err = {}, ""
    try:
        names = os.listdir(PLUGIN_ROOT)
    except OSError as e:  # noqa: BLE001
        return sig, f"读取插件目录失败: {e}"
    for name in sorted(names):
        pdir = os.path.join(PLUGIN_ROOT, name)
        if not os.path.isdir(pdir):
            continue
        marks = []
        for rel in ("plugin.json", os.path.join("dist", "index.js")):
            try:
                st = os.stat(os.path.join(pdir, rel))
                marks.append(f"{st.st_size}:{int(st.st_mtime)}")
            except OSError:
                marks.append("-")
        sig[name] = "|".join(marks)
    return sig, err


def _watch_tick(reason="定时"):
    """扫一轮：缺词库的插件落草稿 → 当轮 TM 回填。返回本轮摘要。"""
    if not _WATCH_LOCK.acquire(False):
        return {"ok": True, "busy": True, "made": [], "lines": ["上一轮扫描仍在进行，跳过"]}
    try:
        sig, err = _watch_signature()
        plugins = list_plugins()
        made, lines = auto_drafts(plugins, force_backfill=True)
        _WATCH_STATE["last"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _WATCH_STATE["ticks"] += 1
        _WATCH_STATE["error"] = err
        _WATCH_STATE["sig"] = sig
        _WATCH_STATE["made"] += [n for n in made if n not in _WATCH_STATE["made"]]
        if made:
            logger.info(f"插件目录监听（{reason}）：{len(made)} 个插件落草稿 → {', '.join(made)}")
        else:
            logger.info(f"插件目录监听（{reason}）：{len(plugins)} 个插件，无需落草稿")
        for line in lines:
            logger.info("  " + line.replace("\n", " | "))
        return {
            "ok": True,
            "busy": False,
            "made": made,
            "lines": lines,
            "plugins": len(plugins),
            "error": err,
        }
    finally:
        _WATCH_LOCK.release()


def watch_status():
    """监听现状：上次扫描时间、轮数、检查次数、本次运行自动落草稿的插件。"""
    st = load_settings()
    return {
        "enabled": bool(st.get("auto_watch", True)),
        "interval": WATCH_INTERVAL,
        "last": _WATCH_STATE["last"],
        "ticks": _WATCH_STATE["ticks"],
        "checks": _WATCH_STATE["checks"],
        "made": list(_WATCH_STATE["made"]),
        "count": len(_WATCH_STATE["sig"]),
        "error": _WATCH_STATE["error"],
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


# ---------------------------------------------------------------- 自动回填

SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
BACKFILL_LOG = os.path.join(DATA_DIR, "backfill.json")
DEFAULT_SETTINGS = {"auto_backfill": False, "auto_watch": True}

# 占位符与标签：%s、{0}、{name}、${x}、<b> 这类必须原样保留。一条建议是从
# 别的插件词库套来的，少一个占位符运行时就会报格式错，标签少了会把 HTML
# 吐到界面上，所以这一关必须过。
_PH_RE = re.compile(
    r"%[sdifg@]|\{[A-Za-z0-9_.]*\}|\$\{[^}]*\}|\$[A-Za-z_]\w*|</?[A-Za-z][^<>]*>"
)


def load_settings():
    """读插件设置（目前只有 auto_backfill 一项），缺文件按默认值。"""
    d = dict(DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            got = json.load(f)
    except FileNotFoundError:
        return d
    except Exception:  # noqa: BLE001
        logger.warning(f"设置读取失败，按默认值处理: {SETTINGS_FILE}")
        return d
    if isinstance(got, dict):
        for k in d:
            if k in got:
                d[k] = bool(got[k])
    return d


def save_settings(**patch):
    """改设置并落盘，只认 DEFAULT_SETTINGS 里登记过的键。"""
    d = load_settings()
    d.update({k: v for k, v in patch.items() if k in DEFAULT_SETTINGS})
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, SETTINGS_FILE)
    except OSError as e:  # noqa: BLE001
        logger.warning(f"设置写入失败: {e}")
    return d


def _ph_tokens(s):
    return sorted(_PH_RE.findall(str(s)))


def _backfill_reject(en, zh):
    """返回 None 表示这条 TM 建议可以落库，否则返回跳过原因。"""
    zh = zh.strip() if isinstance(zh, str) else ""
    en = en.strip() if isinstance(en, str) else ""
    if not zh:
        return "空译文"
    if not _CJK_RE.search(zh):
        return "没有中文"
    if zh == en:
        return "与原文相同"
    if _ph_tokens(en) != _ph_tokens(zh):
        return "占位符与原文不一致"
    if len(zh) > max(60, len(en) * 5):
        return "译文长度异常"
    return None


def _tm_hit(tm, en):
    """在 TM 里找一条：先精确，再按归一化（大小写/空白/句尾标点）兜一次。"""
    hit = tm.get(en)
    if hit:
        return hit
    nk = _tm_norm(en)
    for k, v in tm.items():
        if _tm_norm(k) == nk:
            return v
    return None


def _dict_targets(name):
    """草稿两组条目各自落哪个正式词库：{组名: 绝对路径}。

    manifest 登记过的插件写回自己那份词库（simple 的 key 条目回主词库、
    literal 的原文条目回 lit 词库）；没登记的插件回 i18n/user/<目录名>.json，
    也就是 discover_targets 认的默认位置。
    """
    t = load_manifest().get(name) or {}
    mode = t.get("mode") or ""

    def _p(fn):
        if not fn:
            return ""
        return _plain_fs(fn) or os.path.join(USER_DIR, fn)

    out = {}
    p = _p(t.get("file"))
    if p and mode in ("simple", "lsfg"):
        out["key_entries"] = p
    p = _p(t.get("lit") or (t.get("file") if mode == "literal" else ""))
    if p:
        out["literal_entries"] = p
    if not out:
        # 没登记的插件：平铺词库只用于英文原文替换，key 条目留人工确认
        # （t("KEY") 里的 KEY 被当字面量换掉会查不到词条，比不翻更糟）。
        out["literal_entries"] = os.path.join(USER_DIR, f"{name}.json")
    return out


def _draft_set(draft, grp, key, zh):
    grp_d = draft.get(grp)
    if isinstance(grp_d, dict):
        grp_d[key] = zh


def _backup_dict(path):
    """落库前把原词库整份拷进备份目录。"""
    if not os.path.exists(path):
        return ""
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        dst = os.path.join(
            BACKUP_DIR,
            f"dict-{os.path.basename(path)}.{time.strftime('%Y%m%d-%H%M%S')}.bak",
        )
        shutil.copy2(path, dst)
        return dst
    except OSError as e:  # noqa: BLE001
        logger.warning(f"词库备份失败 {path}: {e}")
        return ""


def _log_backfill(rows):
    """把这一轮落库的条目记一笔，便于日后审校/回滚。"""
    if not rows:
        return
    data = []
    try:
        with open(BACKFILL_LOG, encoding="utf-8") as f:
            got = json.load(f)
        if isinstance(got, list):
            data = got
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001
        logger.warning("回填记录读取失败，本轮覆盖写入")
    data.extend(rows)
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = BACKFILL_LOG + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data[-4000:], f, ensure_ascii=False, indent=1)
            f.write("\n")
        os.replace(tmp, BACKFILL_LOG)
    except OSError as e:  # noqa: BLE001
        logger.warning(f"回填记录写入失败: {e}")


def backfill_tm(name, draft=None, tm=None, dry_run=False):
    """把一份草稿里 TM 命中的建议译文直接落进正式词库。

    规则：
    · 只填词库还空着的条目，词库已有非空译文一律不动（人工译法优先）
    · 同一原文在 TM 里有多种译法（conflict）→ 不落库，留人工统一
    · 占位符/标签不一致、非中文、译文长度离谱 → 跳过留人工
    · 落库前备份原词库；落库后在草稿里把对应值填上，草稿剩的空值就是
      真正还需要人工的条目
    """
    draft = draft if isinstance(draft, dict) else _draft_prev(name)
    sug = draft.get("tm_suggest") or {}
    if not isinstance(sug, dict) or not sug:
        return {"plugin": name, "written": 0, "kept": 0, "skipped": [], "files": []}
    tm = build_tm() if tm is None else tm
    targets = _dict_targets(name)

    res = {"plugin": name, "written": 0, "kept": 0, "skipped": [], "files": []}
    plan, filled = {}, []  # 目标文件 -> {英文:中文}；已落库的 (组, 英文, 中文)
    for grp in ("key_entries", "literal_entries"):
        items = sug.get(grp) or {}
        if not isinstance(items, dict):
            continue
        for en, zh in items.items():
            path = targets.get(grp)
            if not path:
                res["skipped"].append((en, f"{grp} 没有可写入的词库"))
                continue
            reason = _backfill_reject(en, zh)
            if reason:
                res["skipped"].append((en, reason))
                continue
            hit = _tm_hit(tm, en) or {}
            if hit.get("conflict"):
                res["skipped"].append((en, "TM 有多种译法，待统一"))
                continue
            plan.setdefault(path, {})[en] = zh.strip()

    rows = []
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    for path, entries in plan.items():
        cur = {}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    got = json.load(f)
                cur = got if isinstance(got, dict) else {}
            except Exception as e:  # noqa: BLE001
                res["skipped"].append((path, f"词库读取失败（{e}）"))
                continue
        changed = {}
        for en, zh in entries.items():
            old = cur.get(en)
            if isinstance(old, str) and old.strip():
                if old.strip() == zh:
                    res["kept"] += 1
                else:
                    res["skipped"].append((en, "词库已有不同译文"))
                continue
            changed[en] = zh
        if not changed:
            continue
        if dry_run:
            res["written"] += len(changed)
            res["files"].append(os.path.basename(path))
            continue
        bak = _backup_dict(path)
        cur.update(changed)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(dict(sorted(cur.items())), f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, path)
        except OSError as e:  # noqa: BLE001
            res["skipped"].append((path, f"词库写入失败（{e}）"))
            continue
        res["written"] += len(changed)
        res["files"].append(os.path.basename(path))
        for en, zh in changed.items():
            rows.append(
                {"time": now, "plugin": name, "file": os.path.basename(path),
                 "en": en, "zh": zh, "src": "tm", "backup": bak}
            )
            for grp in ("key_entries", "literal_entries"):
                if (sug.get(grp) or {}).get(en) == zh:
                    _draft_set(draft, grp, en, zh)
                    filled.append((grp, en, zh))
    _log_backfill(rows)

    # 掉回草稿：已落库的条目填上值，草稿里剩下的空值就是待人工的
    if filled and not dry_run:
        auto = draft.get("auto_filled")
        auto = auto if isinstance(auto, dict) else {}
        for grp, en, zh in filled:
            auto.setdefault(grp, {})[en] = {"zh": zh, "src": "tm", "time": now}
        draft["auto_filled"] = auto
        try:
            os.makedirs(USER_DIR, exist_ok=True)
            with open(_draft_path(name), "w", encoding="utf-8") as f:
                json.dump(draft, f, ensure_ascii=False, indent=2)
                f.write("\n")
        except OSError as e:  # noqa: BLE001
            logger.warning(f"{name}: 草稿回写失败 {e}")
    return res


def run_backfill(wanted=None, dry_run=False):
    """对现有草稿跑一轮 TM 自动回填（wanted 里的插件名/目录名优先）。"""
    lines, wrote, skipped, files, ok = [], 0, 0, set(), True
    tm = build_tm()
    try:
        names = sorted(
            fn[: -len(DRAFT_SUFFIX)]
            for fn in os.listdir(USER_DIR)
            if fn.endswith(DRAFT_SUFFIX)
        )
    except OSError:
        names = []
    if not names:
        return {"ok": True, "lines": ["没有草稿，先提取词库草稿"], "written": 0,
                "skipped": 0, "files": [], "time": time.strftime("%Y-%m-%d %H:%M:%S")}

    for name in names:
        if wanted and name not in wanted:
            continue
        label = _plugin_label(os.path.join(PLUGIN_ROOT, name), name)
        try:
            r = backfill_tm(name, tm=tm, dry_run=dry_run)
        except Exception as e:  # noqa: BLE001
            ok = False
            lines.append(f"✗ {label}: 回填失败（{e}）")
            logger.exception(f"{name} TM 回填失败")
            continue
        if not r["written"] and not r["skipped"]:
            continue
        wrote += r["written"]
        skipped += len(r["skipped"])
        files.update(r["files"])
        head = f"{'（试跑）' if dry_run else ''}TM 落库 {r['written']} 条"
        if r["files"]:
            head += f" → {', '.join(sorted(set(r['files'])))}"
        if r["kept"]:
            head += f"，已是同译法 {r['kept']} 条"
        if r["skipped"]:
            cnt = {}
            for _en, why in r["skipped"]:
                cnt[why] = cnt.get(why, 0) + 1
            head += "，跳过 " + "、".join(f"{why} {n}" for why, n in cnt.items())
        lines.append(f"✓ {label}: {head}")

    if not lines:
        lines = ["草稿里没有 TM 命中的条目（未命中部分留空等人工）"]
    return {
        "ok": ok,
        "lines": lines,
        "written": wrote,
        "skipped": skipped,
        "files": sorted(files),
        "dry": bool(dry_run),
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _csv_cell(v):
    s = "" if v is None else str(v)
    if any(c in s for c in ('"', ",", "\n", "\r")):
        s = '"' + s.replace('"', '""') + '"'
    return s


def export_drafts_csv(wanted=None):
    """把词库草稿导成 CSV 供人工翻译（UTF-8 BOM，Excel 直接打开）。

    列：plugin, label, kind(key|literal), source(英文原文/key),
        zh_suggestion(现有译文), status(FILLED|EMPTY), lex_file(草稿路径)
    补完 zh_suggestion 后另存为 i18n/user/<插件目录名>.json 即生效。
    """
    rows, seen = [], 0
    targets = {t["plugin"]: t for t in discover_targets()}
    try:
        plugins = list_plugins()
    except Exception:  # noqa: BLE001
        plugins = []

    for p in plugins:
        name = p["plugin"]
        if p.get("self"):
            continue
        if wanted and name not in wanted and p.get("key") not in wanted:
            continue
        info = _draft_info(name)
        if not info["exists"]:
            continue
        path = info["path"]
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"{name}: 草稿读取失败 {e}")
            continue
        seen += 1
        tms = d.get("tm_suggest") or {}
        if not isinstance(tms, dict):
            tms = {}
        for kind, grp in (("key", "key_entries"), ("literal", "literal_entries")):
            tmgrp = tms.get(grp) if isinstance(tms.get(grp), dict) else {}
            for en, zh in (d.get(grp) or {}).items():
                zh = zh if isinstance(zh, str) else ""
                origin = "lex"
                if zh.strip():
                    status = "FILLED"
                else:
                    # 空条目套 TM 建议：只作为待确认的译文出现在 CSV 里，
                    # status=TM 标明「机器建议、需人工过一眼」，origin 留痕。
                    sug = tmgrp.get(en) or ""
                    if sug.strip():
                        zh, status, origin = sug, "TM", "tm"
                    else:
                        status, origin = "EMPTY", "empty"
                rows.append(
                    [
                        name,
                        p["label"],
                        kind,
                        en,
                        zh,
                        status,
                        path,
                        origin,
                    ]
                )

    if not rows:
        return {
            "ok": False,
            "lines": ["没有可导出的草稿：先点「提取词库草稿」或「扫描插件」"],
            "path": "",
            "count": 0,
            "files": 0,
            "empty": 0,
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    os.makedirs(OUT_DIR, exist_ok=True)
    fn = "draft-export-" + time.strftime("%Y%m%d-%H%M%S") + ".csv"
    out = os.path.join(OUT_DIR, fn)
    empty = sum(1 for r in rows if r[5] == "EMPTY")
    tm_n = sum(1 for r in rows if r[5] == "TM")
    try:
        with open(out, "w", encoding="utf-8-sig", newline="") as f:
            f.write("plugin,label,kind,source,zh_suggestion,status,lex_file,origin\n")
            for r in rows:
                f.write(",".join(_csv_cell(c) for c in r) + "\n")
    except OSError as e:  # noqa: BLE001
        return {
            "ok": False,
            "lines": [f"✗ CSV 写入失败（{e}）"],
            "path": "",
            "count": 0,
            "files": seen,
            "empty": 0,
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    head = f"✓ 已导出 {len(rows)} 条（待译 {empty}"
    if tm_n:
        head += f"，其中 TM 建议 {tm_n} 条待确认"
    head += f"）· {seen} 份草稿"
    return {
        "ok": True,
        "lines": [head, f"路径: {out}"],
        "path": out,
        "count": len(rows),
        "files": seen,
        "empty": empty,
        "tm": tm_n,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


# ---------------------------------------------------------------- Decky 接口


async def _thread(fn, *args):
    """在后台线程跑阻塞任务（兼容没有 asyncio.to_thread 的 Python）。"""
    import asyncio

    try:
        return await asyncio.to_thread(fn, *args)
    except AttributeError:
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, fn, *args)


class Plugin:
    async def get_status(self):
        plugins = []
        try:
            plugins = list_plugins()
        except Exception as e:  # noqa: BLE001
            logger.exception("扫描插件列表失败")
            return {"plugins": [], "error": str(e), "last": None, "node": ""}

        return {
            "plugins": plugins,
            "last": load_last(),
            "node": _node_bin(),
            "writable": os.access(PLUGIN_ROOT, os.W_OK),
            "root": os.geteuid() == 0,
            "settings": load_settings(),
            "error": "",
        }

    async def scan(self):
        """重新扫描插件目录：现有的和新装的都会重新读盘，刷新状态供汉化。"""
        try:
            plugins = list_plugins()
        except Exception as e:  # noqa: BLE001
            logger.exception("扫描插件列表失败")
            return {
                "plugins": [],
                "last": load_last(),
                "node": _node_bin(),
                "writable": False,
                "root": os.geteuid() == 0,
                "error": str(e),
                "count": 0,
                "translated": 0,
                "pending": 0,
                "time": time.strftime("%H:%M:%S"),
            }

        info = _scan_summary(plugins)
        # 扫到「已安装但没有正式词库」的插件：自动落草稿（已有且不旧的跳过）
        try:
            made, draft_lines = await _thread(auto_drafts, plugins)
        except Exception as e:  # noqa: BLE001
            made, draft_lines = [], [f"✗ 自动落草稿失败（{e}）"]
            logger.exception("自动落草稿失败")
        for line in draft_lines:
            logger.info("  " + line)

        logger.info(
            f"扫描完成：{info['count']} 个插件，已汉化 {info['translated']}，"
            f"可汉化待处理 {info['pending']}，自动落草稿 {len(made)}"
        )
        return {
            "plugins": plugins,
            "last": load_last(),
            "node": _node_bin(),
            "writable": os.access(PLUGIN_ROOT, os.W_OK),
            "root": os.geteuid() == 0,
            "error": "",
            "drafts": len(made),
            "draft_lines": draft_lines,
            **info,
        }

    async def apply_selected(self, keys=None):
        """keys：插件 key 列表（前端传数组，也认逗号分隔字符串）。"""
        import asyncio

        if isinstance(keys, str):
            keys = [k.strip() for k in keys.split(",") if k.strip()]
        wanted = set(keys or [])
        try:
            state = await asyncio.to_thread(run_selected, wanted)
        except AttributeError:
            loop = asyncio.get_event_loop()
            state = await loop.run_in_executor(None, run_selected, wanted)
        logger.info(f"汉化完成: ok={state['ok']} 数量={state.get('count', 0)}")
        for line in state["lines"]:
            logger.info("  " + line.replace("\n", " | "))
        return state

    async def restore_selected(self, keys=None):
        """把选中的插件还原成原版（用备份覆盖）。"""
        wanted = _norm_keys(keys)
        if not wanted:
            return {
                "ok": False,
                "lines": ["没有选中要还原的插件"],
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "need_reload": False,
                "count": 0,
            }
        state = await _thread(run_restore, wanted)
        logger.info(f"还原完成: ok={state['ok']} 数量={state.get('count', 0)}")
        for line in state["lines"]:
            logger.info("  " + line.replace("\n", " | "))
        return state

    async def restore_all(self):
        """把所有汉化过的插件一次性还原成原版。"""
        state = await _thread(run_restore, None)
        logger.info(f"全部还原: ok={state['ok']} 数量={state.get('count', 0)}")
        for line in state["lines"]:
            logger.info("  " + line.replace("\n", " | "))
        return state

    async def extract_dict(self, keys=None, write=True):
        """从已装插件反向提取词库草稿，写到 i18n/user/*.draft.json（不注入）。"""
        wanted = _norm_keys(keys)
        state = await _thread(run_extract, wanted or None, bool(write))
        logger.info(
            f"词库草稿: 扫描 {state.get('scanned', 0)} 个插件，"
            f"生成 {state.get('count', 0)} 份"
        )
        for line in state["lines"]:
            logger.info("  " + line.replace("\n", " | "))
        return state

    async def export_drafts(self, keys=None):
        """把 i18n/user/*.draft.json 导成 CSV（UTF-8 BOM）供人工翻译。"""
        wanted = _norm_keys(keys)
        state = await _thread(export_drafts_csv, wanted or None)
        logger.info(
            f"草稿导出: 文件 {state.get('files', 0)} 份，条目 {state.get('count', 0)}，"
            f"待译 {state.get('empty', 0)}"
        )
        for line in state["lines"]:
            logger.info("  " + line)
        return state

    async def auto_draft(self):
        """给缺正式词库的插件补草稿（面板「扫描插件」也会自动做一次）。"""
        made, lines = await _thread(auto_drafts, None)
        return {
            "ok": True,
            "lines": lines or ["没有需要补草稿的插件"],
            "count": len(made),
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    async def set_auto_backfill(self, enabled=None):
        """开/关 TM 自动回填；enabled 省略时只报当前状态。

        开启后 TM 命中的建议译文会直接落正式词库，未命中的条目留在草稿里
        等人工（占位符不一致、多种译法冲突、词库已有不同译法的都不自动落）。
        """
        if enabled is None:
            st = load_settings()
            lines = [
                f"TM 自动回填：{'已开启' if st.get('auto_backfill') else '已关闭'}。"
                "开启后 TM 命中的建议译文直接写进 i18n/user 下对应正式词库，"
                "未命中/有冲突的条目留在草稿里等人工。"
            ]
        else:
            st = save_settings(auto_backfill=bool(enabled))
            lines = [
                "TM 自动回填已开启：提取草稿时命中的建议译文直接落正式词库，"
                "未命中留空等人工"
                if st.get("auto_backfill")
                else "TM 自动回填已关闭：TM 建议只留在草稿里供参照"
            ]
        logger.info(lines[0])
        return {
            "ok": True,
            "lines": lines,
            "settings": st,
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    async def backfill_tm_now(self, keys=None, dry_run=False):
        """对现有草稿立即跑一轮 TM 自动回填（dry_run 只统计不写盘）。"""
        wanted = _norm_keys(keys)
        state = await _thread(run_backfill, wanted or None, bool(dry_run))
        logger.info(
            f"TM 自动回填: 落库 {state.get('written', 0)} 条，"
            f"跳过 {state.get('skipped', 0)} 条"
        )
        for line in state["lines"]:
            logger.info("  " + line.replace("\n", " | "))
        return state

    async def rebuild_tm(self, force=True):
        """重建 TM 库：把现成词库的已译条目重新灌进 tm.json。"""

        def work():
            t0 = time.time()
            tm = build_tm(force=bool(force))
            st = tm_stats()
            st["cost"] = round(time.time() - t0, 3)
            st["ok"] = True
            return st

        try:
            st = await _thread(work)
            logger.info(
                f"TM 库重建完成：{st['count']} 条（冲突 {st['conflicts']}），"
                f"{st['path']}"
            )
            return st
        except Exception as e:  # noqa: BLE001
            logger.exception("TM 库重建失败")
            return {"ok": False, "error": str(e)}

    async def tm_status(self):
        """查 TM 库现状：条数、冲突数、来源词库数、是否与词库同步。"""
        return tm_stats()

    async def _watch_loop(self):
        """启动先扫一次，之后定时比对插件目录签名，有变动就重扫。"""
        import asyncio

        try:
            await _thread(_watch_tick, "启动")
        except Exception:  # noqa: BLE001
            logger.exception("启动扫描失败")
        while True:
            await asyncio.sleep(WATCH_INTERVAL)
            try:
                if not load_settings().get("auto_watch", True):
                    continue
                _WATCH_STATE["checks"] += 1
                sig, err = _watch_signature()
                if err:
                    logger.warning(f"插件目录监听：{err}")
                if sig == _WATCH_STATE.get("sig"):
                    # 每 20 次（约 10 分钟）报一条心跳，日志里能看出定时器还活着
                    if _WATCH_STATE["checks"] % 20 == 0:
                        logger.info(
                            f"插件目录监听：已检查 {_WATCH_STATE['checks']} 次，"
                            f"{len(sig)} 个插件无变动"
                        )
                    continue
                logger.info(f"插件目录有变动（{len(sig)} 个插件），重扫")
                await _thread(_watch_tick, "目录变动")
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("插件目录监听本轮失败")

    async def watch_status(self):
        """查监听状态（上次扫描时间、轮数、自动落草稿的插件）。"""
        return watch_status()

    async def watch_now(self):
        """立刻手动扫一轮（不等定时器）。"""
        return await _thread(_watch_tick, "手动")

    async def set_auto_watch(self, enabled=None):
        """开/关插件目录后台监听；enabled 省略时只报当前状态。"""
        if enabled is None:
            st = load_settings()
        else:
            st = save_settings(auto_watch=bool(enabled))
        on = bool(st.get("auto_watch"))
        lines = [
            f"插件目录监听：{'已开启' if on else '已关闭'}，间隔 {WATCH_INTERVAL} 秒。"
            "开启时启动会先扫一遍，之后目录有变动（新装/更新插件）就重扫，"
            "缺词库的自动落草稿并当轮 TM 回填。"
        ]
        logger.info(lines[0])
        return {"ok": True, "lines": lines, "settings": st, "watch": watch_status(),
                "time": time.strftime("%Y-%m-%d %H:%M:%S")}

    async def _main(self):
        import asyncio

        _migrate_legacy_data()
        logger.info(
            f"Sinoglot 已加载（uid={os.geteuid()}，node={_node_bin() or '未找到'}，"
            f"扫描到 {len(list_plugins())} 个插件）"
        )
        # 启动扫一次 + 后台定时监听插件目录：新装的插件自动落草稿并回填
        try:
            self._watch_task = asyncio.create_task(self._watch_loop())
            logger.info(
                f"插件目录监听已启动（间隔 {WATCH_INTERVAL} 秒，"
                f"{'开启' if load_settings().get('auto_watch', True) else '已关闭'}）"
            )
        except Exception:  # noqa: BLE001
            self._watch_task = None
            logger.exception("插件目录监听启动失败")

    async def _unload(self):
        import asyncio

        task = getattr(self, "_watch_task", None)
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._watch_task = None
        logger.info("Sinoglot 已卸载")
