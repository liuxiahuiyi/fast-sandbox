"use strict";
// All server data is inserted with textContent; no HTML is built from strings.

const $ = (id) => document.getElementById(id);
const state = { me: null, path: "/", expanded: new Set(["/"]), previewing: null, editor: null };
// Responses can arrive out of order. Each load takes a number; only the newest one is shown.
const latest = { directory: 0, preview: 0 };

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function notify(message, isError) {
  const box = $("notice");
  box.textContent = message;
  box.className = "ov-notice" + (isError ? " ov-notice--error" : "");
  box.hidden = false;
  clearTimeout(notify.timer);
  notify.timer = setTimeout(() => { box.hidden = true; }, 5000);
}

async function api(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (options.method && options.method !== "GET") headers["X-CSRF-Token"] = state.me.csrf_token;
  if (options.json !== undefined) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(options.json);
  }
  const response = await fetch("/api/v1/" + path, { ...options, headers, credentials: "same-origin" });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.message || response.statusText);
    error.status = response.status;
    error.code = data.error;
    if (response.status === 401) showLogin();
    throw error;
  }
  return data;
}

const run = (task) => task().catch((error) => notify(error.message, true));
const q = encodeURIComponent;
const parentOf = (path) => path.slice(0, path.lastIndexOf("/")) || "/";
const childOf = (dir, name) => (dir === "/" ? "/" : dir + "/") + name;
const formatTime = (seconds) => (seconds ? new Date(seconds * 1000).toLocaleString() : "-");

function formatSize(bytes) {
  if (bytes < 1024) return bytes + " B";
  if (bytes < 1048576) return (bytes / 1024).toFixed(1) + " KB";
  return (bytes / 1048576).toFixed(1) + " MB";
}

function actionButton(label, handler, danger) {
  const button = el("button", "ov-button ov-button--link" + (danger ? " ov-button--danger" : ""), label);
  button.addEventListener("click", (event) => { event.stopPropagation(); run(handler); });
  return button;
}

async function treeNode(path, name) {
  const node = el("div");
  const open = state.expanded.has(path);
  const row = el("button", "ov-file-tree__row" + (path === state.path ? " ov-file-tree__row--active" : ""),
    (open ? "▾ " : "▸ ") + name);
  row.addEventListener("click", () => run(async () => {
    if (open && path === state.path && path !== "/") state.expanded.delete(path);
    else state.expanded.add(path);
    await openDirectory(path);
  }));
  node.append(row);
  if (open) {
    const children = el("div", "ov-file-tree__children");
    const { entries } = await api("list?path=" + q(path));
    for (const entry of entries.filter((item) => item.type === "dir")) {
      children.append(await treeNode(entry.path, entry.name));
    }
    node.append(children);
  }
  return node;
}

const within = (path, base) => path === base || path.startsWith(base + "/");

function canWrite(path) {
  return !within(path, "/shared");
}

// Where an administrator may upload a folder into shared content.
function isSharedArea(path) {
  return within(path, "/shared") || within(path, "/skills") || within(path, state.me.home);
}

async function openDirectory(path) {
  const load = ++latest.directory;
  const { entries } = await api("list?path=" + q(path));
  const current = path === "/" ? { read_only: false } : await api("stat?path=" + q(path));
  if (load !== latest.directory) return;
  state.path = path;
  const writable = canWrite(path) && !current.read_only;
  $("upload").hidden = $("new-folder").hidden = !writable;
  const shareable = state.me.admin && isSharedArea(path);
  $("shared-option").hidden = !shareable;
  // /shared only accepts shared uploads; elsewhere personal is the default.
  $("upload-shared").checked = shareable && within(path, "/shared");
  $("upload-shared").disabled = within(path, "/shared");
  $("upload-folder").hidden = !(writable || shareable);

  const crumbs = $("breadcrumb");
  crumbs.replaceChildren(actionButton("/", () => openDirectory("/")));
  let walked = "";
  for (const part of path.split("/").filter(Boolean)) {
    walked += "/" + part;
    const target = walked;
    crumbs.append(actionButton(part, () => openDirectory(target)), "/");
  }

  const body = $("entries");
  body.replaceChildren();
  for (const entry of entries) body.append(entryRow(entry));
  if (!entries.length) {
    const cell = el("td", "ov-empty", "空目录");
    cell.colSpan = 4;
    const row = el("tr");
    row.append(cell);
    body.append(row);
  }
  const tree = await treeNode("/", "/");
  if (load === latest.directory) $("tree").replaceChildren(tree);
}

function entryRow(entry) {
  const row = el("tr");
  const icon = { dir: "📁 ", file: "📄 ", symlink: "🔗 " }[entry.type] || "❔ ";
  const name = el("td");
  const open = actionButton(icon + entry.name, async () => {
    if (entry.type === "dir") {
      state.expanded.add(entry.path);
      await openDirectory(entry.path);
    } else if (entry.type === "file") {
      await preview(entry);
    }
  });
  open.disabled = entry.type !== "dir" && entry.type !== "file";
  name.append(open);
  if (entry.read_only) name.append(el("span", "ov-badge", "只读"));
  if (entry.problem) {
    const badge = el("span", "ov-badge ov-badge--error", "skill 无效");
    badge.title = entry.problem;
    name.append(badge);
  }
  const actions = el("td", "ov-table__actions");
  if (entry.type === "file") {
    const link = el("a", "ov-button ov-button--link", "下载");
    link.href = "/api/v1/download?path=" + q(entry.path);
    actions.append(link);
  }
  const required = ["/skills", "/shared", "/tmp"].includes(entry.path) ||
    within(state.me.home, entry.path);
  if (!required && (!entry.read_only || state.me.admin)) {
    actions.append(actionButton("删除", () => remove(entry), true));
  }
  row.append(name, el("td", "", entry.type === "file" ? formatSize(entry.size) : "-"),
    el("td", "", formatTime(entry.modified_at)), actions);
  return row;
}

const isImage = (name) => /\.(png|jpe?g|gif|webp)$/i.test(name);
const isDirty = () => Boolean(state.editor) && state.editor.area.value !== state.editor.initial;
const mayDiscard = () => !isDirty() || confirm("放弃未保存的修改？");

function setEditing(editor) {
  state.editor = editor;
  const entry = state.previewing;
  const editable = Boolean(entry) && !entry.read_only && !isImage(entry.name) &&
    entry.size <= state.me.read_max_bytes;
  $("preview-edit").hidden = Boolean(editor) || !editable;
  $("preview-save").hidden = $("preview-cancel").hidden = !editor;
}

function closePreview() {
  latest.preview++;
  state.previewing = null;
  setEditing(null);
  $("preview").hidden = true;
}

async function startEditing() {
  const { path } = state.previewing;
  const load = latest.preview;
  const { text, version } = await api("content?path=" + q(path));
  if (load !== latest.preview || state.editor) return;
  // A text area only keeps "\n"; remember the file's line ending so saving does not change it.
  const crlf = text.split("\r\n").length - 1;
  const lines = text.split("\n").length - 1;
  const mixed = crlf > 0 && crlf < lines;
  if (mixed && !confirm("此文件混用了两种换行符，保存后会统一为 LF。继续编辑？")) return;
  const area = el("textarea", "ov-preview__editor");
  area.spellcheck = false;
  area.value = text;
  $("preview-body").replaceChildren(area);
  setEditing({ path, version, area, initial: area.value, newline: crlf && !mixed ? "\r\n" : "\n" });
  area.focus();
}

async function save() {
  const editor = state.editor;
  if (!editor) return;
  const value = editor.area.value;
  const content = value.replace(/\n/g, editor.newline);
  const send = (version) => api(`content?path=${q(editor.path)}&version=${q(version)}`, {
    method: "PUT", headers: { "Content-Type": "text/plain; charset=utf-8" }, body: content,
  });
  let saved;
  try {
    saved = await send(editor.version);
  } catch (error) {
    if (error.code !== "CONFLICT") throw error;
    if (!confirm("文件在你编辑期间被修改或删除。要用你的内容覆盖吗？\n选择取消会保留编辑内容。")) return;
    saved = await send((await api("content?path=" + q(editor.path))).version);
  }
  editor.version = saved.version;
  editor.initial = value;
  if (state.editor === editor && state.previewing) state.previewing.size = saved.size;
  notify("已保存");
  await openDirectory(state.path);
}

async function preview(entry) {
  if (!mayDiscard()) return;
  const load = ++latest.preview;
  state.previewing = entry;
  setEditing(null);
  const body = $("preview-body");
  body.replaceChildren();
  $("preview-name").textContent = entry.path;
  if (isImage(entry.name)) {
    const image = el("img");
    image.alt = entry.name;
    image.src = "/api/v1/raw?path=" + q(entry.path);
    body.append(image);
  } else {
    const page = await api("read?path=" + q(entry.path) + "&limit=2000");
    if (load !== latest.preview) return;
    let text = "二进制文件，请下载查看。";
    if (!page.binary) {
      const lines = page.total_lines ? page.text.split("\n") : [];
      text = lines.map((line, i) => String(page.first_line + i).padStart(5) + "  " + line).join("\n");
      if (page.total_lines > lines.length) text += "\n… 仅显示前 " + lines.length + " 行";
    }
    body.append(el("pre", "ov-preview__text", text));
    if (page.binary) $("preview-edit").hidden = true;
  }
  $("preview").hidden = false;
}

async function remove(entry) {
  const what = entry.type === "dir" ? "文件夹及其全部内容" : "文件";
  const scope = entry.read_only ? "这是共享内容，删除后所有用户都不再可见。" : "";
  if (!confirm(`删除${what} ${entry.path}？${scope}此操作无法撤销。`)) return;
  await api("tree?path=" + q(entry.path), { method: "DELETE" });
  if (state.previewing && within(state.previewing.path, entry.path)) closePreview();
  await openDirectory(state.path);
}

async function uploadFiles(files) {
  const directory = state.path;
  const tooLarge = [];
  for (const file of files) {
    if (file.size > state.me.upload_max_bytes) {
      tooLarge.push(file.name);
      continue;
    }
    const send = (overwrite) => {
      const form = new FormData();
      form.append("file", file);
      return api(`upload?path=${q(directory)}&overwrite=${overwrite}`, { method: "POST", body: form });
    };
    try {
      await send(false);
    } catch (error) {
      if (error.code !== "ALREADY_EXISTS") throw error;
      if (confirm(childOf(directory, file.name) + " 已存在，覆盖？")) await send(true);
    }
  }
  await openDirectory(directory);
  if (tooLarge.length) notify("超过上传大小上限，未上传：" + tooLarge.join("、"), true);
  else notify("上传完成");
}

async function uploadFolder(files) {
  if (!files.length) return;
  const directory = state.path;
  const shared = !$("shared-option").hidden && $("upload-shared").checked;
  const total = files.reduce((sum, file) => sum + file.size, 0);
  if (total > state.me.upload_max_bytes) return notify("文件夹超过上传大小上限", true);
  const name = files[0].webkitRelativePath.split("/")[0];
  const what = shared ? "共享目录" : "你的目录";
  if (!confirm(`上传文件夹 ${name} 到${what} ${directory}？同名文件夹会被整体替换。`)) return;
  const entries = [];
  for (const file of files) {
    entries.push({ name: file.webkitRelativePath, data: new Uint8Array(await file.arrayBuffer()) });
  }
  const scope = shared ? "shared" : "personal";
  await api(`tree?scope=${scope}&path=${q(directory)}`, {
    method: "POST", headers: { "Content-Type": "application/zip" }, body: makeZip(entries),
  });
  await openDirectory(directory);
  notify("上传完成");
}

// How each tool is told about this server. The formats differ, so copy them exactly (docs/MCP.md).
function clientSetups(url, secret) {
  const headers = { Authorization: "Bearer " + secret };
  const header = `--header "Authorization: Bearer ${secret}"`;
  return [
    ["Claude Code", "在终端运行：",
      `claude mcp add --transport http sandbox ${url} ${header}`],
    ["Codex", "添加到 ~/.codex/config.toml：",
      `[mcp_servers.sandbox]\nurl = "${url}"\nhttp_headers = { Authorization = "Bearer ${secret}" }`],
    ["OpenCode", "在终端运行：",
      `opencode mcp add sandbox --url ${url} --header "Authorization=Bearer ${secret}"`],
    ["Trae CLI", "在终端运行：",
      `trae-cli mcp add-json sandbox '${JSON.stringify({ type: "http", url, headers })}'`],
  ];
}

function showSetups(setups) {
  const tabs = setups.map(([name, hint, snippet]) => {
    const tab = el("button", "ov-tabs__item", name);
    tab.type = "button";
    tab.addEventListener("click", () => {
      for (const other of tabs) other.classList.toggle("ov-tabs__item--active", other === tab);
      $("token-hint").textContent = hint;
      $("token-command").textContent = snippet;
    });
    return tab;
  });
  $("token-clients").replaceChildren(...tabs);
  tabs[0].click();
}

async function loadTokens() {
  const { tokens } = await api("tokens");
  const body = $("token-list");
  body.replaceChildren();
  for (const token of tokens) {
    const row = el("tr");
    const actions = el("td", "ov-table__actions");
    const expired = token.expires_at * 1000 < Date.now();
    if (token.revoked_at || expired) {
      actions.append(el("span", "ov-badge", token.revoked_at ? "已撤销" : "已过期"));
    } else {
      actions.append(actionButton("撤销", async () => {
        if (!confirm("撤销令牌 " + token.name + "？")) return;
        await api(`tokens/${q(token.id)}/revoke`, { method: "POST" });
        await loadTokens();
      }, true));
    }
    row.append(el("td", "", token.name),
      el("td", "", token.scopes.map((s) => s.replace("sandbox:", "")).join(", ")),
      el("td", "", token.never_expires ? "永不过期" : formatTime(token.expires_at)),
      el("td", "", formatTime(token.last_used_at)), actions);
    body.append(row);
  }
}

function showView(view) {
  for (const tab of document.querySelectorAll(".ov-header .ov-tabs__item")) {
    tab.classList.toggle("ov-tabs__item--active", tab.dataset.view === view);
  }
  $("files").hidden = view !== "files";
  $("tokens").hidden = view !== "tokens";
  run(() => (view === "files" ? openDirectory(state.path) : loadTokens()));
}

function showLogin() {
  $("files").hidden = $("tokens").hidden = true;
  $("login").hidden = false;
}

for (const tab of document.querySelectorAll(".ov-header .ov-tabs__item")) {
  tab.addEventListener("click", () => { if (state.me) showView(tab.dataset.view); });
}
$("token-forever").addEventListener("change", (event) => { $("token-days").disabled = event.target.checked; });
$("refresh").addEventListener("click", () => run(() => openDirectory(state.path)));
$("preview-close").addEventListener("click", () => { if (mayDiscard()) closePreview(); });
$("preview-edit").addEventListener("click", () => run(startEditing));
$("preview-save").addEventListener("click", () => run(save));
$("preview-cancel").addEventListener("click", () => {
  if (!mayDiscard()) return;
  setEditing(null);
  run(() => preview(state.previewing));
});
document.addEventListener("keydown", (event) => {
  if (state.editor && (event.metaKey || event.ctrlKey) && event.key === "s") {
    event.preventDefault();
    run(save);
  }
});
window.addEventListener("beforeunload", (event) => { if (isDirty()) event.preventDefault(); });
$("upload").addEventListener("click", () => $("upload-input").click());
$("upload-input").addEventListener("change", (event) => {
  const files = [...event.target.files];
  event.target.value = "";
  run(() => uploadFiles(files));
});
$("upload-folder").addEventListener("click", () => $("folder-input").click());
$("folder-input").addEventListener("change", (event) => {
  const files = [...event.target.files];
  event.target.value = "";
  run(() => uploadFolder(files));
});
$("new-folder").addEventListener("click", () => run(async () => {
  const name = prompt("文件夹名称");
  if (!name) return;
  await api("dirs", { method: "POST", json: { path: childOf(state.path, name) } });
  await openDirectory(state.path);
}));
$("logout").addEventListener("click", () => run(async () => {
  await api("logout", { method: "POST" });
  location.reload();
}));
$("token-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = new FormData(event.target);
  run(async () => {
    const token = await api("tokens", { method: "POST", json: {
      name: form.get("name"), scopes: form.getAll("scope"),
      expires_days: $("token-forever").checked ? null : Number(form.get("days")),
    } });
    $("token-value").textContent = token.secret;
    showSetups(clientSetups(state.me.mcp_url, token.secret));
    $("token-secret").hidden = false;
    await loadTokens();
  });
});

run(async () => {
  try {
    state.me = await api("me");
  } catch (error) {
    if (error.status === 401) return showLogin();
    throw error;
  }
  $("user").textContent = state.me.username + "（租户 " + state.me.tenant + "）" +
    (state.me.admin ? " · 管理员" : "");
  $("logout").hidden = false;
  $("token-forever-option").hidden = !state.me.token_never_allowed;
  showView("files");
});
