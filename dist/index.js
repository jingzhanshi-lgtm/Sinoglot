// Sinoglot —— Decky 插件前端
//
// 手写 bundle：本机没有能跑 rollup 的工具链，所以直接用 Loader 注入的
// window.SP_REACT 和全局 DFL 拼 React 元素。产物格式与 rollup 一致：
// 导出一个 default（definePlugin 的结果）。
//
// 面板结构（按主人定的需求）：
//   1. 上半部分：列出本机全部已安装插件 + 各自「已汉化 / 未汉化」
//   2. 最下方：「汉化」按钮 → 弹出未汉化插件勾选列表 → 确定即执行

const manifest = {
  name: "Sinoglot",
  author: "DeckMeido",
  api_version: 1,
  flags: ["root"],
};

const internals =
  window.__DECKY_SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED_deckyLoaderAPIInit;

let _api = null;

function getApi() {
  if (_api) return _api;
  if (!internals) throw new Error("Loader API 未初始化（Decky 版本过旧？）");
  try {
    _api = internals.connect(2, manifest.name);
  } catch (e) {
    _api = internals.connect(1, manifest.name);
  }
  return _api;
}

// 统一处理两种返回形态：新版直接返回结果，旧版返回 {success, result}
async function call(method, ...args) {
  const res = await getApi().call(method, ...args);
  if (res && typeof res === "object" && "success" in res) {
    if (!res.success) throw new Error(res.result || "调用失败");
    return res.result;
  }
  return res;
}

const SP = window.SP_REACT;
const h = SP.createElement;

const COLOR = {
  ok: "#59d98e",
  warn: "#ffcc66",
  off: "#8b8b8b",
  bad: "#e06c75",
};

function Dot({ state }) {
  return h(
    "span",
    { style: { color: COLOR[state] || COLOR.off, marginRight: 6, flex: "0 0 auto" } },
    state === "ok" ? "●" : state === "warn" ? "◐" : "○"
  );
}

function Note({ children, opacity }) {
  return h(
    "div",
    {
      style: {
        fontSize: 11,
        lineHeight: 1.5,
        opacity: opacity === undefined ? 0.65 : opacity,
        wordBreak: "break-all",
      },
    },
    children
  );
}

function statusText(p) {
  if (p.self) return "本插件";
  if (p.translatable) {
    const base = p.translated ? "已汉化" : "未汉化";
    return p.strings ? base + " · " + p.strings + " 条" : base;
  }
  // 没有正式词库：有草稿就把待译条数标出来
  const d = p.draft;
  if (d && d.exists && d.total > 0) {
    return d.todo > 0
      ? "缺词库 · 草稿 " + d.todo + " 条待译"
      : "缺词库 · 草稿 " + d.total + " 条已译完";
  }
  // 没有词条也没有草稿：只能说明它自身是否带中文
  return p.translated ? "已含中文" : "无中文";
}

// 单插件「还原」小按钮：只在有汉化标记时可用，未汉化的置灰占位
function RestoreBtn({ p, busy, onRestore }) {
  const can = !!p.marked && !p.self;
  return h(
    DFL.Focusable,
    {
      onActivate: () => {
        if (can && !busy) onRestore(p);
      },
      onOKActionDescription: can ? "还原" : undefined,
      style: {
        flex: "0 0 auto",
        marginLeft: 8,
        padding: "1px 8px",
        borderRadius: 4,
        fontSize: 10,
        lineHeight: 1.7,
        border:
          "1px solid " +
          (can ? "rgba(255,255,255,0.28)" : "rgba(255,255,255,0.10)"),
        background: can ? "rgba(255,255,255,0.08)" : "transparent",
        color: can ? "#fff" : "rgba(255,255,255,0.28)",
        whiteSpace: "nowrap",
      },
    },
    busy ? "还原中…" : "还原"
  );
}

function PluginRow({ p, restoreBusy, onRestore }) {
  const state = p.translated ? "ok" : p.translatable ? "warn" : "off";
  return h(
    "div",
    {
      style: {
        display: "flex",
        justifyContent: "space-between",
        alignItems: "center",
        gap: 8,
        padding: "5px 0",
        fontSize: 12,
        borderTop: "1px solid rgba(255,255,255,0.07)",
      },
    },
    h(
      "span",
      {
        style: {
          display: "flex",
          alignItems: "center",
          minWidth: 0,
          opacity: p.self ? 0.6 : 1,
        },
      },
      h(Dot, { state }),
      h(
        "span",
        { style: { overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" } },
        p.label
      )
    ),
    h(
      "span",
      {
        style: {
          display: "flex",
          alignItems: "center",
          flex: "0 0 auto",
        },
      },
      h(
        "span",
        {
          style: {
            fontSize: 10,
            opacity: 0.7,
            textAlign: "right",
            whiteSpace: "nowrap",
          },
          title: p.draft && p.draft.exists ? p.draft.path : undefined,
        },
        statusText(p)
      ),
      h(RestoreBtn, { p, busy: !!restoreBusy, onRestore })
    )
  );
}

// ---------------------------------------------------------------- 汉化选择弹窗

function Picker({ items, busy, onCancel, onConfirm }) {
  const selectable = items.filter((i) => i.translatable);
  const [sel, setSel] = SP.useState(() => selectable.map((i) => i.key));

  const toggle = (k) => {
    setSel((prev) =>
      prev.indexOf(k) >= 0 ? prev.filter((x) => x !== k) : prev.concat([k])
    );
  };

  const chosen = sel.length;

  return h(
    "div",
    {
      style: {
        display: "block",
        width: "100%",
        boxSizing: "border-box",
      },
    },
    h(
      "div",
      {
        style: {
          width: "100%",
          maxWidth: "100%",
          maxHeight: "60vh",
          boxSizing: "border-box",
          display: "flex",
          flexDirection: "column",
          background: "#1b1d22",
          border: "1px solid rgba(255,255,255,0.16)",
          borderRadius: 8,
          padding: 12,
          color: "#e8e8e8",
          boxShadow: "0 8px 28px rgba(0,0,0,0.6)",
        },
      },
      h(
        "div",
        { style: { fontSize: 13, fontWeight: 600, marginBottom: 6 } },
        "选择要汉化的插件"
      ),
      h(
        "div",
        { style: { flex: "1 1 auto", overflowY: "auto", minHeight: 40 } },
        items.length === 0
          ? h(Note, null, "没有未汉化的插件")
          : items.map((p) =>
              h(
                "div",
                {
                  key: p.key,
                  onClick: p.translatable ? () => toggle(p.key) : undefined,
                  style: {
                    display: "flex",
                    alignItems: "center",
                    gap: 8,
                    padding: "7px 2px",
                    fontSize: 12,
                    borderTop: "1px solid rgba(255,255,255,0.07)",
                    opacity: p.translatable ? 1 : 0.4,
                    cursor: p.translatable ? "pointer" : "default",
                  },
                },
                h(
                  "span",
                  {
                    style: {
                      flex: "0 0 auto",
                      width: 15,
                      height: 15,
                      lineHeight: "15px",
                      textAlign: "center",
                      fontSize: 11,
                      borderRadius: 3,
                      border: "1px solid rgba(255,255,255,0.45)",
                      background:
                        sel.indexOf(p.key) >= 0 ? COLOR.ok : "transparent",
                      color: "#12141a",
                    },
                  },
                  sel.indexOf(p.key) >= 0 ? "✓" : ""
                ),
                h(
                  "span",
                  {
                    style: {
                      flex: "1 1 auto",
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                      whiteSpace: "nowrap",
                    },
                  },
                  p.label
                ),
                h(
                  "span",
                  { style: { fontSize: 10, opacity: 0.6, flex: "0 0 auto" } },
                  p.translatable ? (p.strings ? p.strings + " 条" : "") : "无词条"
                )
              )
            )
      ),
      h(
        "div",
        {
          style: {
            display: "flex",
            gap: 8,
            marginTop: 10,
            alignItems: "center",
            justifyContent: "flex-end",
          },
        },
        h("div", { style: { flex: "1 1 auto", fontSize: 10, opacity: 0.55 } }, chosen ? "已选 " + chosen + " 项" : "未选择"),
        h(DFL.ButtonItem, { onClick: onCancel, disabled: !!busy }, "取消"),
        h(
          DFL.ButtonItem,
          { onClick: () => onConfirm(sel), disabled: !!busy || chosen === 0 },
          busy ? "汉化中…" : "确定"
        )
      )
    )
  );
}

// ---------------------------------------------------------------- 主面板

function Content() {
  const [st, setSt] = SP.useState(null);
  const [msg, setMsg] = SP.useState("");
  const [err, setErr] = SP.useState("");
  const [busy, setBusy] = SP.useState(false);
  const [picker, setPicker] = SP.useState(false);
  const [scanning, setScanning] = SP.useState(false);
  const [scanMsg, setScanMsg] = SP.useState("");
  const [busy2, setBusy2] = SP.useState("");
  const [csvPath, setCsvPath] = SP.useState("");

  const refresh = async () => {
    try {
      const s = await call("get_status");
      setSt(s);
      if (s && s.last && s.last.lines) setMsg(s.last.lines.join("\n"));
      if (s && s.error) setErr(String(s.error));
      else setErr("");
    } catch (e) {
      setErr(String((e && e.message) || e));
    }
  };

  SP.useEffect(() => {
    refresh();
  }, []);

  const scan = async () => {
    setScanning(true);
    setErr("");
    try {
      const s = await call("scan");
      setSt(s);
      if (s && s.last && s.last.lines) setMsg(s.last.lines.join("\n"));
      if (s && s.error) setErr(String(s.error));
      setScanMsg(
        "已扫描 " +
          (s.count || 0) +
          " 个插件 · 已汉化 " +
          (s.translated || 0) +
          " · 可汉化待处理 " +
          (s.pending || 0) +
          (s.drafts ? " · 新增草稿 " + s.drafts : "") +
          (s.draft_todo ? " · 草稿待译 " + s.draft_todo + " 条" : "") +
          (s.time ? " · " + s.time : "")
      );
      if (s && s.draft_lines && s.draft_lines.length) {
        setMsg(s.draft_lines.join("\n"));
      }
    } catch (e) {
      setErr(String((e && e.message) || e));
    } finally {
      setScanning(false);
    }
  };

  const confirm = async (keys) => {
    setBusy(true);
    setErr("");
    try {
      const r = await call("apply_selected", keys);
      setMsg((r.lines || []).join("\n"));
      setPicker(false);
      await refresh();
      if (!r.ok) setErr("有失败项，详见下方结果");
    } catch (e) {
      setErr(String((e && e.message) || e));
    } finally {
      setBusy(false);
    }
  };

  // 用备份的原版 bundle 覆盖回去
  const doRestoreAll = async () => {
    setBusy2("restore");
    setErr("");
    try {
      const r = await call("restore_all");
      setMsg((r.lines || []).join("\n"));
      await refresh();
      if (!r.ok) setErr("有失败项，详见下方结果");
    } catch (e) {
      setErr(String((e && e.message) || e));
    } finally {
      setBusy2("");
    }
  };

  // 只还原某一个插件（用它的原版备份覆盖）
  const doRestoreOne = async (p) => {
    if (!p || !p.marked) return;
    setBusy2("restore:" + p.plugin);
    setErr("");
    try {
      const r = await call("restore_selected", [p.key]);
      setMsg((r.lines || []).join("\n"));
      await refresh();
      if (!r.ok) setErr("有失败项，详见下方结果");
    } catch (e) {
      setErr(String((e && e.message) || e));
    } finally {
      setBusy2("");
    }
  };

  // 反向提取：从插件原版 bundle 里捞英文文案，生成 i18n/user/*.draft.json
  const doExtract = async () => {
    setBusy2("extract");
    setErr("");
    try {
      const r = await call("extract_dict", null, true);
      setMsg((r.lines || []).join("\n"));
      if (!r.ok) setErr("有失败项，详见下方结果");
    } catch (e) {
      setErr(String((e && e.message) || e));
    } finally {
      setBusy2("");
    }
  };

  // 草稿导出成 CSV，方便在电脑上逐条翻译后回填
  const doExport = async () => {
    setBusy2("export");
    setErr("");
    try {
      const r = await call("export_drafts", null);
      setMsg((r.lines || []).join("\n"));
      setCsvPath(r.path || "");
      if (!r.ok) setErr("没有导出成功，详见下方结果");
    } catch (e) {
      setErr(String((e && e.message) || e));
    } finally {
      setBusy2("");
    }
  };

  // TM 自动回填：开/关。开启后提取草稿时，TM 命中的建议译文直接落正式词库
  const doBackfillToggle = async () => {
    setBusy2("backfill-mode");
    setErr("");
    try {
      const on = !(st && st.settings && st.settings.auto_backfill);
      const r = await call("set_auto_backfill", on);
      setMsg((r.lines || []).join("\n"));
      await refresh();
    } catch (e) {
      setErr(String((e && e.message) || e));
    } finally {
      setBusy2("");
    }
  };

  // 立即回填：对现有草稿跑一轮 TM 回填
  const doBackfillNow = async () => {
    setBusy2("backfill");
    setErr("");
    try {
      const r = await call("backfill_tm_now", null, false);
      setMsg((r.lines || []).join("\n"));
      if (!r.ok) setErr("有失败项，详见下方结果");
    } catch (e) {
      setErr(String((e && e.message) || e));
    } finally {
      setBusy2("");
    }
  };

  const plugins = (st && st.plugins) || [];
  const pending = plugins.filter((p) => !p.translated);

  if (picker) {
    return h(
      "div",
      null,
      h(
        DFL.PanelSection,
        null,
        h(
          DFL.PanelSectionRow,
          null,
          h(Picker, {
            items: pending,
            busy: busy,
            onCancel: () => setPicker(false),
            onConfirm: confirm,
          })
        )
      )
    );
  }

  return h(
    "div",
    null,
    picker
      ? h(Picker, {
          items: pending,
          busy: busy,
          onCancel: () => setPicker(false),
          onConfirm: confirm,
        })
      : null,
    h(
      DFL.PanelSection,
      { title: "插件汉化状态" },
      h(
        DFL.PanelSectionRow,
        null,
        h(
          DFL.ButtonItem,
          { onClick: scan, disabled: !!busy || scanning },
          scanning ? "扫描中…" : "扫描插件"
        )
      ),
      h(
        DFL.PanelSectionRow,
        null,
        h(
          Note,
          { opacity: 0.6 },
          scanMsg || "点「扫描插件」重新读盘：现有的和新装的插件都会刷新状态"
        )
      ),
      h(
        DFL.PanelSectionRow,
        null,
        h(
          "div",
          { style: { width: "100%" } },
          st
            ? plugins.length
              ? h(
                  "div",
                  { style: { maxHeight: 300, overflowY: "auto" } },
                  plugins.map((p) =>
                    h(PluginRow, {
                      key: p.plugin,
                      p,
                      restoreBusy: busy2 === "restore:" + p.plugin,
                      onRestore: doRestoreOne,
                    })
                  )
                )
              : h(Note, null, "没有扫描到已安装插件")
            : h(Note, null, "读取中…"),
          h(
            "div",
            { style: { marginTop: 6 } },
            h(Note, null, "● 已汉化　◐ 可汉化但未处理　○ 无词条（插件自带中文会标「已含中文」）")
          ),
          h(
            "div",
            { style: { marginTop: 4 } },
            h(
              Note,
              { opacity: 0.55 },
              "缺词库的插件扫描时会自动落草稿，右侧标「缺词库 · 草稿 N 条待译」，长按/悬停可看草稿路径"
            )
          )
        )
      )
    ),
    h(
      DFL.PanelSection,
      null,
      h(
        DFL.PanelSectionRow,
        null,
        h(
          DFL.ButtonItem,
          { onClick: () => setPicker(true), disabled: !!busy },
          busy ? "汉化中…" : "汉化"
        )
      )
    ),
    h(
      DFL.PanelSection,
      { title: "备份与还原" },
      h(
        DFL.PanelSectionRow,
        null,
        h(
          DFL.ButtonItem,
          { onClick: doRestoreAll, disabled: !!busy || !!busy2 },
          busy2 === "restore" ? "还原中…" : "还原全部汉化"
        )
      ),
      h(
        DFL.PanelSectionRow,
        null,
        h(
          Note,
          { opacity: 0.6 },
          "用首次汉化前备份的原版 bundle 覆盖回去；早期脚本汉化、没有备份的插件无法还原"
        )
      )
    ),
    h(
      DFL.PanelSection,
      { title: "词库草稿" },
      h(
        DFL.PanelSectionRow,
        null,
        h(
          DFL.ButtonItem,
          { onClick: doExtract, disabled: !!busy || !!busy2 },
          busy2 === "extract" ? "提取中…" : "从已装插件提取词库草稿"
        )
      ),
      h(
        DFL.PanelSectionRow,
        null,
        h(
          Note,
          { opacity: 0.6 },
          "读每个插件首次汉化前的原版 bundle，把英文文案和 t(key) 键提成 i18n/user/<插件名>.draft.json；补完中文另存为 <插件名>.json 即自动生效"
        )
      ),
      h(
        DFL.PanelSectionRow,
        null,
        h(
          DFL.ButtonItem,
          { onClick: doExport, disabled: !!busy || !!busy2 },
          busy2 === "export" ? "导出中…" : "导出草稿 CSV"
        )
      ),
      h(
        DFL.PanelSectionRow,
        null,
        h(
          Note,
          { opacity: 0.6 },
          csvPath
            ? "CSV 路径：" + csvPath
            : "列：plugin / label / kind / source / zh_suggestion / status / lex_file；填 zh_suggestion 后另存为 i18n/user/<插件目录名>.json"
        )
      ),
      h(
        DFL.PanelSectionRow,
        null,
        h(
          DFL.ButtonItem,
          { onClick: doBackfillNow, disabled: !!busy || !!busy2 },
          busy2 === "backfill" ? "回填中…" : "立即回填（TM 跑一轮）"
        )
      ),
      h(
        DFL.PanelSectionRow,
        null,
        h(
          DFL.ButtonItem,
          { onClick: doBackfillToggle, disabled: !!busy || !!busy2 },
          "自动回填：" +
            (st && st.settings && st.settings.auto_backfill ? "开" : "关")
        )
      ),
      h(
        DFL.PanelSectionRow,
        null,
        h(
          Note,
          { opacity: 0.6 },
          "开着时提取草稿就把 TM 命中的建议译文直接写进 i18n/user 下对应正式词库；未命中、占位符不一致或多种译法冲突的条目留空等人工"
        )
      )
    ),
    err
      ? h(
          DFL.PanelSection,
          null,
          h(DFL.PanelSectionRow, null, h(Note, { opacity: 0.95 }, "⚠ " + err))
        )
      : null,
    msg
      ? h(
          DFL.PanelSection,
          { title: "最近一次操作" },
          h(
            DFL.PanelSectionRow,
            null,
            h(
              "div",
              {
                style: {
                  fontSize: 11,
                  lineHeight: 1.45,
                  whiteSpace: "pre-wrap",
                  wordBreak: "break-all",
                  opacity: 0.85,
                  maxHeight: 160,
                  overflowY: "auto",
                },
              },
              msg
            )
          )
        )
      : null,
    st
      ? h(
          DFL.PanelSection,
          { title: "说明" },
          h(
            DFL.PanelSectionRow,
            null,
            h(
              "div",
              { style: { fontSize: 11, lineHeight: 1.55, opacity: 0.65 } },
              h("div", null, "列表包含全部已安装插件，新装的插件会自动出现"),
              h(
                "div",
                null,
                (function () {
                  const names = plugins
                    .filter((p) => p.translatable && !p.self)
                    .map((p) => p.label || p.plugin);
                  return names.length
                    ? "只有带中文词条的插件能汉化：" + names.join(" / ")
                    : "当前没有插件带中文词条：在 i18n/manifest.json 登记一条，或放 i18n/user/<插件目录名>.json 草稿";
                })()
              ),
              h(
                "div",
                { style: { marginTop: 4 } },
                "列表里每个插件右侧的「还原」只回滚这一个插件；已汉化的才可点，未汉化的置灰"
              ),
              h("div", { style: { marginTop: 4 } }, "汉化前自动备份原版 bundle，随时可还原；改完需重启 Decky 插件加载器才生效"),
              h("div", { style: { marginTop: 4 } }, "语法校验："),
              h(Note, null, st.node ? st.node + " --check" : "未找到 node，将跳过校验")
            )
          )
        )
      : null
  );
}

var index = DFL.definePlugin(() => {
  return {
    title: h("div", { className: DFL.staticClasses.Title }, "Sinoglot"),
    content: h(Content, null),
    icon: h("div", { style: { fontSize: 18, lineHeight: 1 } }, "汉"),
  };
});

export { index as default };
