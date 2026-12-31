"use strict";
// All server data is inserted with textContent; no HTML is built from strings.

const $ = (id) => document.getElementById(id);
const state = {
  me: null, projects: [], project: null, view: "files", secret: null, shownFolder: null,
  path: "/", expanded: new Set(["/"]), previewing: null, editor: null,
};
// Responses can arrive out of order. Each load takes a number; only the newest one is shown.
const latest = { directory: 0, preview: 0, settings: 0, projects: 0 };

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
  if (options.blob && response.ok) return response.blob();  // a file, not an answer
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(data.message || response.statusText);
    error.status = response.status;
    error.code = data.error;
    const expired = response.status === 401 ||
      (response.status === 403 && data.message === "missing or wrong CSRF token");
    // The session may have been renewed by a gateway or by signing in from another tab.
    if (expired && state.me && !options.renewed && await renewSession()) {
      return api(path, { ...options, renewed: true });
    }
    if (response.status === 401) {
      // Hiding the page would hide the unsaved text with it.
      if (isDirty()) error.message = "登录已过期。编辑内容已保留，请在新标签页重新登录，再回来保存";
      else showLogin();
    }
    // Removed from the current project, or it was deleted, while the page was open. A request
    // of another project, such as one that was just joined or left, says nothing about this one.
    if (data.message === "no such project" && state.project && path.startsWith(base())) {
      // Unsaved text stays on screen so that it can be copied elsewhere.
      if (isDirty()) error.message = `项目 ${state.project.name} 已不可访问，请先复制未保存的内容`;
      else run(() => reloadProjects(null));
    }
    throw error;
  }
  return data;
}

async function renewSession() {
  const response = await fetch("/api/v1/me", { credentials: "same-origin" });
  if (!response.ok) return false;
  const me = await response.json();
  if (me.username !== state.me.username) {  // someone else now: start over
    if (!isDirty()) location.reload();
    return false;
  }
  state.me = me;
  return true;
}

const run = (task) => task().catch((error) => notify(error.message, true));
// The API of the current project. Operations that take several requests keep the one they began with.
const base = () => `projects/${encodeURIComponent(state.project.name)}/`;
const manages = () => state.me.system_admin || state.project.role === "admin";
// Only system administrators create projects. The button stays, so the header does not change.
function allowCreating() {
  const allowed = state.me.system_admin;
  $("project-new").disabled = !allowed;
  $("project-new").title = allowed ? "" : "只有系统管理员可以创建项目";
  $("no-project-message").textContent = allowed
    ? "没有任何项目权限，需要先创建或者加入已有项目。"
    : "没有任何项目权限，需要加入已有项目；创建项目请联系系统管理员。";
}
// Whether an operation that began in ``project`` (a value of base()) is still being looked at.
const stillIn = (project) => Boolean(state.project) && base() === project;
const projectName = (project) => decodeURIComponent(project.split("/")[1]);
const refresh = async (project) => { if (stillIn(project)) await openDirectory(state.path); };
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
    const { entries } = await api(base() + "list?path=" + q(path));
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

// Where the caller may upload a folder into shared content. The shared HOME is seen by every
// project, so only system administrators change it.
function isSharedArea(path) {
  if (within(path, state.me.home)) return state.me.system_admin;
  return manages() && (within(path, "/shared") || within(path, "/skills"));
}

// Entries of this directory that shared content covers: the caller's own copies.
async function shadowedIn(project, path) {
  if (path !== "/skills" && path !== state.me.home) return [];
  const { entries } = await api(project + "shadowed");
  return entries.filter((entry) => parentOf(entry.path) === path);
}

async function openDirectory(path) {
  const load = ++latest.directory;
  const project = base();
  const { entries, truncated } = await api(project + "list?path=" + q(path));
  const current = path === "/" ? { read_only: false } : await api(project + "stat?path=" + q(path));
  const shadowed = await shadowedIn(project, path);
  if (load !== latest.directory) return;
  state.path = path;
  const writable = canWrite(path) && !current.read_only;
  const shareable = isSharedArea(path);
  $("shared-option").hidden = !shareable;
  $("upload-shared-text").textContent = within(path, state.me.home)
    ? "上传和新建到共享 HOME（所有项目的所有用户可见）"
    : "上传和新建到本项目的共享内容（项目成员可见）";
  // Where the caller's own files cannot go only shared uploads are left; elsewhere personal
  // is the default, and a choice made here lasts while this folder stays open.
  const chosen = state.shownFolder === project + path && $("upload-shared").checked;
  state.shownFolder = project + path;
  $("upload-shared").checked = shareable && (!writable || chosen);
  $("upload-shared").disabled = !writable;
  $("new-folder").hidden = $("upload").hidden = $("upload-folder").hidden =
    !(writable || shareable);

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
  for (const entry of shadowed) body.append(shadowedRow(entry));
  if (truncated) body.append(noteRow(`条目过多，仅显示前 ${entries.length} 项`));
  if (!entries.length && !shadowed.length) body.append(noteRow("空目录"));
  const tree = await treeNode("/", "/");
  if (load === latest.directory) $("tree").replaceChildren(tree);
}

// A row of the file table that only says something.
function noteRow(text) {
  const cell = el("td", "ov-empty", text);
  cell.colSpan = 4;
  const row = el("tr");
  row.append(cell);
  return row;
}

// The stored name is unchanged; ".old" only marks the row as the covered copy.
function shadowedRow(entry) {
  const row = el("tr", "ov-table__shadowed");
  const name = el("td");
  const label = entry.path.slice(entry.path.lastIndexOf("/") + 1) + ".old";
  name.append(el("span", "", (entry.type === "dir" ? "📁 " : "📄 ") + label),
    el("span", "ov-badge", "已被共享内容替换，只能删除"));
  const actions = el("td", "ov-table__actions");
  const project = base();
  actions.append(actionButton("删除", async () => {
    const where = `项目 ${projectName(project)} 中`;
    if (!confirm(`删除${where}你被遮住的 ${entry.path}？共享内容不受影响。此操作无法撤销。`)) return;
    await api(project + "shadowed?path=" + q(entry.path), { method: "DELETE" });
    await refresh(project);
  }, true));
  row.append(name, el("td", "", formatSize(entry.size)),
    el("td", "", formatTime(entry.modified_at)), actions);
  return row;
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
    link.href = "/api/v1/" + base() + "download?path=" + q(entry.path);
    actions.append(link);
  } else if (entry.type === "dir") {
    const project = base();
    actions.append(actionButton("下载", () => downloadFolder(project, entry)));
  }
  const required = ["/skills", "/shared", "/tmp"].includes(entry.path) ||
    within(state.me.home, entry.path);
  const removable = !entry.read_only || isSharedArea(entry.path);
  if (!required && removable) {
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
  // Shared content is read-only, except to those who may upload there.
  const editable = Boolean(entry) && (!entry.read_only || isSharedArea(entry.path)) &&
    !isImage(entry.name) && entry.size <= state.me.read_max_bytes;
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
  const { path, read_only: shared } = state.previewing;
  const load = latest.preview;
  const project = base();
  const { text, version } = await api(project + "content?path=" + q(path));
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
  setEditing({
    project, path, shared, version, area, initial: area.value,
    newline: crlf && !mixed ? "\r\n" : "\n",
  });
  area.focus();
}

async function save() {
  const editor = state.editor;
  if (!editor || editor.saving) return;  // a second request would conflict with the first
  editor.saving = true;
  let saved;
  try {
    saved = await store(editor);
  } finally {
    editor.saving = false;
  }
  if (saved) await refresh(editor.project);
}

async function store(editor) {
  const value = editor.area.value;
  const content = value.replace(/\n/g, editor.newline);
  const where = `项目 ${projectName(editor.project)} 中的 ${editor.path}`;
  const scope = editor.shared ? "shared" : "personal";
  if (editor.shared) {
    const who = within(editor.path, state.me.home) ? "所有项目的所有用户" : "项目成员";
    if (!confirm(`保存共享内容 ${where}？${who}看到的都会改变。`)) return;
    if (state.editor !== editor) return;  // closed while being asked
  }
  const url = `${editor.project}content?scope=${scope}&path=${q(editor.path)}`;
  const send = (version) => api(`${url}&version=${q(version)}`, {
    method: "PUT", headers: { "Content-Type": "text/plain; charset=utf-8" }, body: content,
  });
  let saved;
  try {
    saved = await send(editor.version);
  } catch (error) {
    if (error.code !== "CONFLICT") throw error;
    // The editor was closed meanwhile: the user no longer wants this text.
    if (state.editor !== editor) return notify(where + " 没有保存：它已被修改", true);
    let current;
    try {
      current = await api(editor.project + "content?path=" + q(editor.path));
    } catch (failure) {
      if (failure.code !== "NOT_FOUND") throw failure;
      return notify(where + " 已被删除，请复制内容后新建文件", true);
    }
    if (!confirm(`${where} 在你编辑期间被修改。要用你的内容覆盖吗？\n选择取消会保留编辑内容。`)) return;
    saved = await send(current.version);
  }
  editor.version = saved.version;
  editor.initial = value;
  if (state.editor === editor && state.previewing) state.previewing.size = saved.size;
  notify("已保存");
  return true;
}

async function preview(entry) {
  if (!mayDiscard()) return;
  const load = ++latest.preview;
  state.previewing = entry;
  setEditing(null);
  $("preview-edit").hidden = true;  // offered once the content is here
  const body = $("preview-body");
  body.replaceChildren();
  $("preview-name").textContent = entry.path;
  if (isImage(entry.name)) {
    const image = el("img");
    image.alt = entry.name;
    image.src = "/api/v1/" + base() + "raw?path=" + q(entry.path);
    body.append(image);
  } else {
    const page = await api(base() + "read?path=" + q(entry.path) + "&limit=2000");
    if (load !== latest.preview) return;
    let text = "二进制文件，请下载查看。";
    if (!page.binary) {
      const lines = page.total_lines ? page.text.split("\n") : [];
      text = lines.map((line, i) => String(page.first_line + i).padStart(5) + "  " + line).join("\n");
      if (page.total_lines > lines.length) text += "\n… 仅显示前 " + lines.length + " 行";
    }
    body.append(el("pre", "ov-preview__text", text));
    setEditing(null);
    if (page.binary) $("preview-edit").hidden = true;
  }
  $("preview").hidden = false;
}

// Fetched rather than linked to, so that a refusal is shown here instead of replacing the page.
async function downloadFolder(project, entry) {
  notify("正在打包 " + entry.name + "…");
  const archive = await api(project + "download?path=" + q(entry.path), { blob: true });
  const link = el("a");
  link.href = URL.createObjectURL(archive);
  link.download = entry.name + ".zip";
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 60000);
  notify("已下载 " + entry.name + ".zip");
}

async function remove(entry) {
  const what = entry.type === "dir" ? "文件夹及其全部内容" : "文件";
  const scope = !entry.read_only ? "" : within(entry.path, state.me.home)
    ? "这是共享内容，删除后所有项目的所有用户都不再可见。"
    : "这是项目共享内容，删除后项目成员都不再可见。";
  const project = base();
  const where = `项目 ${projectName(project)} 中的`;
  if (!confirm(`删除${where}${what} ${entry.path}？${scope}此操作无法撤销。`)) return;
  await api(project + "tree?path=" + q(entry.path), { method: "DELETE" });
  // The same path in another project is a different file.
  if (stillIn(project) && state.previewing && within(state.previewing.path, entry.path)) {
    closePreview();
  }
  await refresh(project);
}

// Where an upload from the open directory goes, and how to say so.
function uploadTarget() {
  const directory = state.path;
  const project = base();
  const shared = !$("shared-option").hidden && $("upload-shared").checked;
  const what = !shared ? "你的目录"
    : within(directory, state.me.home) ? "共享 HOME" : "项目共享内容";
  const scope = shared ? "shared" : "personal";
  return { directory, project, shared, scope, where: `项目 ${projectName(project)} 的${what} ${directory}` };
}

async function uploadFiles(files) {
  if (!files.length) return;
  const { directory, project, shared, scope, where: target } = uploadTarget();
  if (shared && !confirm(`上传 ${files.map((file) => file.name).join("、")} 到${target}？`)) return;
  const tooLarge = [];
  for (const file of files) {
    if (file.size > state.me.upload_max_bytes) {
      tooLarge.push(file.name);
      continue;
    }
    const send = (overwrite) => {
      const form = new FormData();
      form.append("file", file);
      return api(`${project}upload?scope=${scope}&path=${q(directory)}&overwrite=${overwrite}`,
        { method: "POST", body: form });
    };
    try {
      await send(false);
    } catch (error) {
      if (error.code !== "ALREADY_EXISTS") throw error;
      const where = `项目 ${projectName(project)} 中的 ${childOf(directory, file.name)}`;
      if (confirm(where + " 已存在，覆盖？")) await send(true);
    }
  }
  await refresh(project);  // the folder now open, which may not be the one uploaded into
  if (tooLarge.length) notify("超过上传大小上限，未上传：" + tooLarge.join("、"), true);
  else notify("上传完成");
}

async function uploadFolder(files) {
  if (!files.length) return;
  const { directory, project, scope, where } = uploadTarget();
  const total = files.reduce((sum, file) => sum + file.size, 0);
  if (total > state.me.upload_max_bytes) return notify("文件夹超过上传大小上限", true);
  const name = files[0].webkitRelativePath.split("/")[0];
  if (!confirm(`上传文件夹 ${name} 到${where}？同名文件夹会被整体替换。`)) return;
  const entries = [];
  for (const file of files) {
    entries.push({ name: file.webkitRelativePath, data: new Uint8Array(await file.arrayBuffer()) });
  }
  await api(`${project}tree?scope=${scope}&path=${q(directory)}`, {
    method: "POST", headers: { "Content-Type": "application/zip" }, body: makeZip(entries),
  });
  await refresh(project);
  notify("上传完成");
}

// How each tool is told about this server. The formats differ, so copy them exactly (docs/MCP.md).
function clientSetups(url, secret, project) {
  const headers = { Authorization: "Bearer " + secret, "X-Project": project };
  const header = `--header "Authorization: Bearer ${secret}" --header "X-Project: ${project}"`;
  return [
    ["Claude Code", "在终端运行：",
      `claude mcp add --transport http sandbox ${url} ${header}`],
    ["Codex", "添加到 ~/.codex/config.toml：",
      `[mcp_servers.sandbox]\nurl = "${url}"\nhttp_headers = ` +
      `{ Authorization = "Bearer ${secret}", X-Project = "${project}" }`],
    ["OpenCode", "在终端运行：",
      `opencode mcp add sandbox --url ${url} --header "Authorization=Bearer ${secret}" ` +
      `--header "X-Project=${project}"`],
    ["Trae CLI", "在终端运行：",
      `trae-cli mcp add-json sandbox '${JSON.stringify({ type: "http", url, headers })}'`],
  ];
}

function showSetups(setups) {
  const tabs = setups.map(([name, hint, snippet]) => {
    const tab = el("button", "ov-tabs__item", name);
    tab.type = "button";
    tab.addEventListener("click", () => {
      state.client = name;
      for (const other of tabs) other.classList.toggle("ov-tabs__item--active", other === tab);
      $("token-hint").textContent = hint;
      $("token-command").textContent = snippet;
    });
    return tab;
  });
  const chosen = tabs.find((tab) => tab.textContent === state.client) || tabs[0];
  $("token-clients").replaceChildren(...tabs);
  chosen.click();
}

// The commands name the project that is selected, so they follow the selection.
function renderSetups() {
  if (!state.secret) return;
  showSetups(clientSetups(state.me.mcp_url, state.secret,
    state.project ? state.project.name : "<project>"));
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

async function loadSettings() {
  const load = ++latest.settings;
  const project = base();
  const { members } = await api(project + "members");
  if (load !== latest.settings || !stillIn(project)) return;
  $("settings-title").textContent = "项目 " + state.project.name;
  $("auto-join").checked = state.project.auto_join;
  const body = $("member-list");
  body.replaceChildren();
  for (const member of members) {
    const role = el("select", "ov-input");
    for (const [value, label] of [["member", "普通成员"], ["admin", "项目管理员"]]) {
      const option = el("option", "", label);
      option.value = value;
      role.append(option);
    }
    role.value = member.role;
    role.addEventListener("change", () => run(async () => {
      try {
        await setRole(project, member.username, role.value);
      } finally {
        await reloadProjects(state.project.name);
      }
    }));
    const actions = el("td", "ov-table__actions");
    actions.append(actionButton("移除", async () => {
      const open = state.project.auto_join ? "项目允许自动加入，对方下次访问会重新成为成员。" : "";
      if (!confirm(`从项目 ${projectName(project)} 移除成员 ${member.username}？${open}`)) return;
      await api(project + "members/" + q(member.username), { method: "DELETE" });
      await reloadProjects(state.project.name);
    }, true));
    const cell = el("td");
    cell.append(role);
    const row = el("tr");
    row.append(el("td", "", member.username), cell, actions);
    body.append(row);
  }
}

const setRole = (project, username, role) =>
  api(project + "members/" + q(username), { method: "PUT", json: { role } });

function showView(view) {
  if (view === "settings" && !(state.project && manages())) view = "files";
  state.view = view;
  for (const tab of document.querySelectorAll(".ov-header .ov-tabs__item")) {
    tab.classList.toggle("ov-tabs__item--active", tab.dataset.view === view);
  }
  $("files").hidden = view !== "files" || !state.project;
  $("no-project").hidden = view !== "files" || Boolean(state.project);
  $("tokens").hidden = view !== "tokens";
  $("settings").hidden = view !== "settings";
  if (view === "tokens") run(loadTokens);
  else if (view === "settings") run(loadSettings);
  else if (state.project) run(() => openDirectory(state.path));
}

// Selecting a project starts at its root with nothing open.
function selectProject(name) {
  const project = state.projects.find((item) => item.name === name) || state.projects[0] || null;
  if (!state.project || !project || state.project.name !== project.name) {
    latest.directory++;
    closePreview();
    state.path = "/";
    state.expanded = new Set(["/"]);
    $("entries").replaceChildren();
    $("tree").replaceChildren();
    latest.settings++;
    $("member-list").replaceChildren();
    $("settings-title").textContent = "";
  }
  state.project = project;
  if (project) localStorage.setItem("fs_project", project.name);
  $("project").value = project ? project.name : "";
  $("project").disabled = !project;
  $("settings-tab").hidden = !(project && manages());
  renderSetups();
  showView(state.view);
}

async function reloadProjects(name) {
  const load = ++latest.projects;
  const before = state.project && state.project.name;
  const { projects } = await api("projects");
  if (load !== latest.projects) return;  // a newer reload is on its way
  state.projects = projects;
  // The user may have switched while waiting; that choice wins.
  const now = state.project && state.project.name;
  if (now !== before) name = now;
  $("project").replaceChildren(...projects.map((project) => {
    const option = el("option", "", project.name);
    option.value = project.name;
    return option;
  }));
  selectProject(name);
}

function showLogin() {
  $("files").hidden = $("tokens").hidden = $("settings").hidden = $("no-project").hidden = true;
  $("project-form").hidden = true;
  // The header stays as it is after signing in; its project controls wait for that.
  $("project-bar").hidden = false;
  for (const id of ["project", "project-new", "project-join"]) $(id).disabled = true;
  $("settings-tab").hidden = $("logout").hidden = true;
  $("user").textContent = "";
  $("login").hidden = false;
}

for (const tab of document.querySelectorAll(".ov-header .ov-tabs__item")) {
  tab.addEventListener("click", () => {
    if (state.me && $("login").hidden) showView(tab.dataset.view);
  });
}
$("project").addEventListener("change", () => {
  if (mayDiscard()) selectProject($("project").value);
  else $("project").value = state.project.name;
});
$("project-new").addEventListener("click", () => { $("project-form").hidden = false; });
$("project-cancel").addEventListener("click", () => { $("project-form").hidden = true; });
$("project-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = new FormData(event.target);
  run(async () => {
    if (!mayDiscard()) return;
    const made = await api("projects", { method: "POST", json: {
      name: form.get("name"), auto_join: form.get("auto_join") !== null,
    } });
    $("project-form").hidden = true;
    event.target.reset();
    await reloadProjects(made.name);
    notify("已创建项目 " + made.name);
  });
});
$("project-join").addEventListener("click", () => run(async () => {
  const name = prompt("要加入的项目名");
  if (!name || !mayDiscard()) return;
  const joined = await api(`projects/${q(name)}/join`, { method: "POST" });
  await reloadProjects(joined.name);
}));
$("auto-join").addEventListener("change", () => run(async () => {
  try {
    await api(base().slice(0, -1), { method: "PATCH", json: { auto_join: $("auto-join").checked } });
  } finally {
    await reloadProjects(state.project.name);
  }
}));
$("project-delete").addEventListener("click", () => run(async () => {
  const name = state.project.name;
  const typed = prompt(`删除项目 ${name} 及其中所有用户的文件。输入项目名确认：`);
  if (typed === null) return;
  if (typed !== name) return notify("项目名不一致，没有删除", true);
  const project = base();
  await api(project.slice(0, -1), { method: "DELETE" });
  if (stillIn(project)) state.view = "files";
  // Stay in a project switched to meanwhile; only from the deleted one go elsewhere.
  await reloadProjects(stillIn(project) ? null : state.project.name);
  notify("已删除项目 " + name);
}));
$("member-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const form = new FormData(event.target);
  run(async () => {
    await setRole(base(), form.get("username"), form.get("role"));
    event.target.reset();
    await reloadProjects(state.project.name);
  });
});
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
  const { directory, project, shared, scope, where } = uploadTarget();
  const name = prompt(shared ? `文件夹名称（创建到${where}）` : "文件夹名称");
  if (!name) return;
  const path = childOf(directory, name);
  await api(project + "dirs", { method: "POST", json: { path, scope } });
  await refresh(project);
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
    state.secret = token.secret;
    renderSetups();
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
    (state.me.system_admin ? " · 系统管理员" : "");
  $("logout").hidden = false;
  $("project-bar").hidden = false;
  allowCreating();
  $("token-forever-option").hidden = !state.me.token_never_allowed;
  await reloadProjects(localStorage.getItem("fs_project"));
});
