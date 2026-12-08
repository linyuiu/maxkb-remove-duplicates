<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted, defineAsyncComponent, watch } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { parseRoute, routeHash } from "./navigation";
const initialRoute = parseRoute(window.location.hash);
import { PreviewCache } from "./previewCache";
import RunTimingDialog from "./components/RunTimingDialog.vue";
import type { ScanTiming, TextDetectionTiming } from "./scanTiming";
const previewCache = new PreviewCache();
const KnowledgeIngestion=defineAsyncComponent(()=>import("./components/KnowledgeIngestion.vue"));
type Row = Record<string, any>;
type ScanKnowledge = {
  id: string;
  name: string;
  workspace_id: string;
  workspace_name: string | null;
  embedding_model_id: string | null;
  model_name: string | null;
};
const user = ref(""),
  ready = ref(false),
  tab = ref(initialRoute.feature === "duplicates" ? initialRoute.page : "runs"),
  busy = ref(false);
const runPage = ref(1),
  operationPage = ref(1);
const sidebarOpen = ref(window.innerWidth > 900);
const feature=ref(initialRoute.feature);
const ingestionLoaded=ref(initialRoute.feature === "ingestion");
watch(feature,value=>{if(value==='ingestion')ingestionLoaded.value=true});
const ingestionPage=ref(initialRoute.feature === "ingestion" ? initialRoute.page : "workbench");
const ingestionPages:Row={workbench:'文档入库',mineru:'MinerU 解析记录',sources:'文件同步',history:'入库历史',settings:'入库设置'};
const ingestionIcons:Row={workbench:'◫',mineru:'◷',sources:'⇄',history:'≡',settings:'⚙︎'};
const loginForm = ref({ username: "admin", password: "" });
const passwordOpen = ref(false), changingPassword = ref(false), passwordError = ref("");
const passwordForm = ref({current_password:"", new_password:"", confirm_password:""});
function clearPasswordForm() {
  passwordForm.value = {current_password:"", new_password:"", confirm_password:""};
  passwordError.value = "";
}
function openPassword() { clearPasswordForm(); passwordOpen.value = true; }
async function changePassword() {
  if(changingPassword.value)return;
  const form = passwordForm.value;
  passwordError.value = "";
  if(!form.current_password){passwordError.value="请输入原密码";return;}
  if(form.new_password.length<12){passwordError.value="新密码至少需要 12 个字符";return;}
  if(form.new_password!==form.confirm_password){passwordError.value="两次输入的新密码不一致";return;}
  if(form.current_password===form.new_password){passwordError.value="新密码不能与原密码相同";return;}
  changingPassword.value=true;
  try {
    await post("/me/password", {...form});
    passwordOpen.value=false;
    clearPasswordForm();
    user.value="";
    selectedRun.value=null;
    loginForm.value.password="";
    ElMessage.success("密码已修改，请使用新密码重新登录");
  } catch(e:any) { passwordError.value=e.message||"修改密码失败"; }
  finally { changingPassword.value=false; }
}

const sources = ref<Row[]>([]),
  tasks = ref<Row[]>([]),
  runs = ref<Row[]>([]),
  operations = ref<Row[]>([]);
const testingSourceIds = ref(new Set<string>());
const estimateOpen = ref(false),
  scanEstimate = ref<Row | null>(null),
  estimateContext = ref<Row>({});
const documentOpen = ref(false),
  documentData = ref<Row>({ records: [] });
const sourceOpen = ref(false),
  taskOpen = ref(false),
  sourceForm = ref<Row>({}),
  taskForm = ref<Row>({});
const knowledge = ref<ScanKnowledge[]>([]),
  taskWorkspaceIds = ref<string[]>([]),
  taskModelId = ref(""),
  loadingKnowledge = ref(false);
let knowledgeRequest = 0;
const resultKnowledge = ref<Row[]>([]);
const resultWorkspaceNames = ref<Record<string, string>>({});
const loadingResultKnowledge = ref(false);
const selectedRun = ref<Row | null>(null),
  results = ref<Row[]>([]),
  total = ref(0),
  page = ref(1);
const timingOpen = ref(false);
const timingTarget = ref<Row | null>(null);
const timingDetails = ref<{ vector: ScanTiming | null; text: TextDetectionTiming | null } | null>(null);
const timingRun = computed(() => {
  const id = timingTarget.value?.id;
  return (
    runs.value.find((run) => run.id === id) ||
    (selectedRun.value?.id === id ? selectedRun.value : timingTarget.value)
  );
});
const timingProfile = computed<ScanTiming | null>(() => {
  const profile = timingDetails.value?.vector ?? (timingRun.value?.config?.timings as ScanTiming | undefined);
  return profile?.version === 1 && profile.run_id === timingRun.value?.id
    ? profile
    : null;
});
async function refreshTiming() {
  const runId = timingTarget.value?.id;
  if (!runId) return;
  const detail = await api("/runs/" + runId + "/timing");
  if (timingTarget.value?.id === runId) timingDetails.value = detail;
}
function openTiming(run: Row) {
  timingTarget.value = run;
  timingDetails.value = null;
  timingOpen.value = true;
  void action(refreshTiming);
}
const defaultPairFilter = {
  status: "",
  knowledge_id: "",
  document: "",
  min_score: 0,
  hide_single_chunk: true,
  hide_text_local: true,
  text_view: "duplicate",
};
const filter = ref({ ...defaultPairFilter });
const textRefinement = computed(() => selectedRun.value?.text_refinement);
const textReady = computed(() => textRefinement.value?.state === "succeeded" && textRefinement.value?.version >= 2);
const textPending = computed(() =>
  selectedRun.value?.phase === "text" || textRefinementActive(textRefinement.value?.state),
);
const textProgress = computed(() => {
  const job = textRefinement.value;
  if (!job || job.state === "queued") return "向量扫描完成，正在等待正文检测";
  const supplement = selectedRun.value?.config?.text_search ? "模糊正文" : "相同正文";
  if (job.phase === "index") return `建立${supplement}索引 · 已处理 ${job.paragraphs_processed} 段`;
  if (job.phase === "discover") return `补查${supplement} · 已检查 ${job.paragraphs_processed} 段`;
  return `正文检测 ${job.processed} / ${selectedRun.value?.pair_count ?? 0} 对`;
});
const textReviewLabels: Record<string, string> = {
  exact: "正文一致",
  contains: "正文包含",
  near: "原文高度重合 · 待核对",
  difference: "关键文字差异 · 待核对",
  conflict: "可能冲突",
  review: "待人工核对",
  local: "原文重合较低",
};
const editOpen = ref(false),
  editTarget = ref<Row>({}),
  live = ref<Row | null>(null),
  editForm = ref({ title: "", content: "" });
const operationOpen = ref(false),
  operationDetail = ref<Row>({});
const stateLabels: Row = {
  queued: "排队中",
  running: "扫描中",
  succeeded: "已完成",
  failed: "失败",
  cancelled: "已取消",
  pending: "待处理",
  ignored: "已忽略",
  resolved: "已处理",
  source_changed: "内容已变化，需重新扫描",
  unconfigured: "待配置接口",
  draft: "待提交",
  executing: "执行中",
  unknown: "待核实",
  conflict: "源内容冲突",
};
const knowledgeById = computed(
  () => new Map(knowledge.value.map((k) => [k.id, k])),
);
function workspaceName(
  k: Pick<ScanKnowledge, "workspace_id" | "workspace_name">,
) {
  if (k.workspace_name?.trim()) return k.workspace_name.trim();
  if (k.workspace_id === "default") return "默认工作空间";
  if (!k.workspace_id || k.workspace_id === "None") return "未分配工作空间";
  return k.workspace_id;
}
function resultWorkspaceName(item: Row) {
  return workspaceName({
    workspace_id: item.workspace_id,
    workspace_name:
      item.workspace_name || resultWorkspaceNames.value[item.workspace_id],
  });
}
function selectedKnowledgeLabel(id: string) {
  const k = knowledgeById.value.get(id);
  return k ? `${k.name} · ${workspaceName(k)}` : "不可用知识库";
}
const modelGroups = computed(() => {
  const groups = new Map<string, { id: string; name: string; count: number }>();
  for (const k of knowledge.value) {
    const id = k.embedding_model_id;
    if (!id) continue;
    const group = groups.get(id);
    if (group) group.count++;
    else groups.set(id, { id, name: k.model_name || id, count: 1 });
  }
  const nameCounts = new Map<string, number>();
  for (const { name } of groups.values()) {
    nameCounts.set(name, (nameCounts.get(name) ?? 0) + 1);
  }
  return [...groups.values()].map(({ id, name, count }) => {
    const displayName =
      (nameCounts.get(name) ?? 0) > 1 ? `${name} · ${id.slice(0, 8)}` : name;
    return { id, label: `${displayName}（${count}）` };
  });
});
const workspaceGroups = computed(() => {
  const groups = new Map<
    string,
    { id: string; name: string; items: ScanKnowledge[] }
  >();
  for (const k of knowledge.value) {
    if (k.embedding_model_id !== taskModelId.value) continue;
    const group = groups.get(k.workspace_id);
    if (group) group.items.push(k);
    else
      groups.set(k.workspace_id, {
        id: k.workspace_id,
        name: workspaceName(k),
        items: [k],
      });
  }
  const nameCounts = new Map<string, number>();
  for (const { name } of groups.values()) {
    nameCounts.set(name, (nameCounts.get(name) ?? 0) + 1);
  }
  return [...groups.values()]
    .map((group) => ({
      ...group,
      label:
        (nameCounts.get(group.name) ?? 0) > 1
          ? `${group.name} · ${group.id.slice(0, 8)}`
          : group.name,
    }))
    .sort((a, b) => a.label.localeCompare(b.label, "zh-CN"));
});
const availableWorkspaceGroups = computed(() => {
  const selected = new Set(taskWorkspaceIds.value);
  return workspaceGroups.value.filter(
    (group) => !selected.size || selected.has(group.id),
  );
});
const taskKnowledgeTree = computed(() =>
  availableWorkspaceGroups.value.map((group) => ({
    value: `workspace:${group.id}`,
    label: group.label,
    children: group.items.map((k) => ({ value: k.id, label: k.name })),
  })),
);
const availableKnowledge = computed(() =>
  availableWorkspaceGroups.value.flatMap((group) => group.items),
);
const selectedKnowledgeIds = computed<string[]>(
  () => taskForm.value.knowledge_ids ?? [],
);
const allAvailableSelected = computed(() => {
  const selected = new Set(selectedKnowledgeIds.value);
  return (
    availableKnowledge.value.length > 0 &&
    availableKnowledge.value.every((k) => selected.has(k.id))
  );
});
function matchesModel(ids: string[], modelId: string) {
  return (
    !!modelId &&
    ids.length > 0 &&
    ids.every(
      (id) => knowledgeById.value.get(id)?.embedding_model_id === modelId,
    )
  );
}
const taskScopeValid = computed(() =>
  matchesModel(selectedKnowledgeIds.value, taskModelId.value),
);
const taskName = (id: string) =>
  tasks.value.find((t) => t.id === id)?.name || id.slice(0, 8);
const sourceName = (id: string) =>
  sources.value.find((t) => t.id === id)?.name || id.slice(0, 8);
const date = (v: string) =>
  v ? new Date(v).toLocaleString("zh-CN", { hour12: false }) : "—";
async function api(path: string, options: RequestInit = {}) {
  if (options.method && options.method !== "GET") previewCache.clear();
  const res = await fetch("/api" + path, {
    credentials: "include",
    ...options,
    headers: {
      "Content-Type": "application/json",
      "X-Requested-With": "dedup",
      ...options.headers,
    },
  });
  const data = await res.json();
  if (!res.ok) {
    previewCache.clear();
    if (res.status === 401) user.value = "";
    throw new Error(
      typeof data.detail === "string"
        ? data.detail
        : JSON.stringify(data.detail),
    );
  }
  return data;
}
const post = (path: string, body: Row = {}) =>
  api(path, { method: "POST", body: JSON.stringify(body) });
async function action(fn: () => Promise<void>) {
  busy.value = true;
  try {
    await fn();
  } catch (e: any) {
    if (e !== "cancel" && e !== "close") {
      const message = e.message || String(e);
      if (message.startsWith("未执行扫描：")) {
        await ElMessageBox.alert(message, "向量未就绪", {
          confirmButtonText: "知道了", customClass: "vector-readiness-dialog",
        }).catch(() => {});
      } else ElMessage.error(message);
    }
  } finally {
    busy.value = false;
  }
}
async function refresh() {
  [sources.value, tasks.value, runs.value] = await Promise.all([
    api("/sources"),
    api("/tasks"),
    api("/runs?page=" + runPage.value),
  ]);
}
async function login() {
  await action(async () => {
    const me = await post("/login", loginForm.value);
    user.value = me.username;
    loginForm.value.password = "";
    await refresh();
    await restoreRoute();
  });
}
async function logout() {
  await action(async () => {
    await post("/logout");
    user.value = "";
    selectedRun.value = null;
  });
}
function openSource(row?: Row) {
  sourceForm.value = row
    ? { ...row, password: "", api_key: "", port: Number(row.port) }
    : {
        api_base_url: "http://maxkb.example.com:18080/admin/api",
        api_key: "",
        name: "",
        host: "",
        port: 5432,
        dbname: "maxkb",
        user: "",
        password: "",
        sslmode: "prefer",
        enabled: true,
      };
  sourceOpen.value = true;
}
async function saveSource() {
  await action(async () => {
    const f = sourceForm.value;
    await api("/sources" + (f.id ? "/" + f.id : ""), {
      method: f.id ? "PUT" : "POST",
      body: JSON.stringify(f),
    });
    sourceOpen.value = false;
    await refresh();
    ElMessage.success("数据源已保存");
  });
}
async function testSourceConnection(sourceId: string) {
  if (testingSourceIds.value.has(sourceId)) return;
  testingSourceIds.value.add(sourceId);
  try {
    const result = await post("/sources/" + sourceId + "/test");
    ElMessage.success(
      result.read_only ? "连接成功，读取事务为只读" : "连接成功",
    );
  } catch (error: unknown) {
    ElMessage.error(error instanceof Error ? error.message : String(error));
  } finally {
    testingSourceIds.value.delete(sourceId);
  }
}
async function deleteSource(row: Row) {
  await action(async () => {
    await ElMessageBox.confirm(
      `确定删除数据源“${row.name}”？已有扫描记录和操作历史会保留，MaxKB 源数据不会删除。`,
      "删除数据源",
      {
        type: "warning",
        confirmButtonText: "删除数据源",
        cancelButtonText: "取消",
      },
    );
    await api("/sources/" + row.id, { method: "DELETE" });
    await refresh();
    ElMessage.success("数据源已删除");
  });
}
async function loadKnowledge() {
  const request = ++knowledgeRequest;
  const sourceId = taskForm.value.source_id;
  knowledge.value = [];
  taskModelId.value = "";
  loadingKnowledge.value = !!sourceId;
  if (!sourceId) return;
  try {
    const options = await api("/sources/" + sourceId + "/knowledge");
    if (request !== knowledgeRequest) return;
    knowledge.value = options;
    const ids = selectedKnowledgeIds.value;
    const modelId = knowledgeById.value.get(ids[0])?.embedding_model_id;
    if (modelId && matchesModel(ids, modelId)) taskModelId.value = modelId;
    else if (!ids.length && modelGroups.value.length === 1)
      taskModelId.value = modelGroups.value[0].id;
  } catch (error) {
    if (request === knowledgeRequest) throw error;
  } finally {
    if (request === knowledgeRequest) loadingKnowledge.value = false;
  }
}
function taskModelChanged(modelId: string) {
  taskWorkspaceIds.value = [];
  taskForm.value.knowledge_ids = selectedKnowledgeIds.value.filter(
    (id) => knowledgeById.value.get(id)?.embedding_model_id === modelId,
  );
}
function toggleAvailableKnowledge() {
  const available = availableKnowledge.value.map((k) => k.id);
  const selected = new Set(selectedKnowledgeIds.value);
  const remove = allAvailableSelected.value;
  for (const id of available) {
    if (remove) selected.delete(id);
    else selected.add(id);
  }
  taskForm.value.knowledge_ids = [...selected];
}
async function openTask(row?: Row) {
  await action(async () => {
    taskForm.value = row
      ? {
          ...row,
          knowledge_ids: [...row.knowledge_ids],
          min_coverage: row.min_coverage ?? 0.8,
          text_search: row.text_search ?? false,
          include_inactive_documents: row.include_inactive_documents ?? true,
        }
      : {
          name: "",
          source_id: "",
          knowledge_ids: [],
          threshold: 0.9,
          min_coverage: 0.8,
          text_search: false,
          exclude_same_document: false,
          include_inactive_documents: true,
          batch_size: 1024,
          cron: "0 0 * * *",
          timezone: "Asia/Shanghai",
          enabled: false,
        };
    taskWorkspaceIds.value = [];
    taskOpen.value = true;
    await loadKnowledge();
  });
}
async function sourceChanged() {
  taskForm.value.knowledge_ids = [];
  taskWorkspaceIds.value = [];
  await action(loadKnowledge);
}
async function persistTask(form: Row, token?: string) {
  await api("/tasks" + (form.id ? "/" + form.id : ""), {
    method: form.id ? "PUT" : "POST",
    body: JSON.stringify({ ...form, save_estimate: token || null }),
  });
  estimateOpen.value = false;
  taskOpen.value = false;
  await refresh();
  ElMessage.success("任务已保存");
}
async function saveTask() {
  await action(async () => {
    const form = JSON.parse(JSON.stringify(taskForm.value));
    if (!taskScopeValid.value) throw new Error("请选择同一向量模型下的知识库");
    if (form.enabled) {
      scanEstimate.value = await post(
        "/tasks" + (form.id ? "/" + form.id : "") + "/preview",
        form,
      );
      estimateContext.value = { mode: "schedule", form };
      estimateOpen.value = true;
    } else await persistTask(form);
  });
}
async function refreshEstimate() {
  if (estimateContext.value.mode === "schedule") {
    await action(async () => {
      const form = estimateContext.value.form;
      scanEstimate.value = await post(
        "/tasks" + (form.id ? "/" + form.id : "") + "/preview",
        form,
      );
    });
  } else
    await previewScan(
      estimateContext.value.taskId,
      estimateContext.value.retryRunId,
    );
}
function duration(seconds: number) {
  if (seconds < 60) return Math.ceil(seconds) + " 秒";
  if (seconds < 3600) return Math.ceil(seconds / 60) + " 分钟";
  if (seconds < 86400) return (seconds / 3600).toFixed(1) + " 小时";
  return (seconds / 86400).toFixed(1) + " 天";
}
async function previewScan(taskId: string, retryRunId?: string) {
  await action(async () => {
    const result = await post("/tasks/" + taskId + "/estimate", {
      retry_run_id: retryRunId || null,
    });
    estimateContext.value = { taskId, retryRunId };
    scanEstimate.value = result;
    estimateOpen.value = true;
  });
}
async function startTask(row: Row) {
  await previewScan(row.id);
}
async function confirmScan() {
  await action(async () => {
    if (!scanEstimate.value) return;
    if (estimateContext.value.mode === "schedule") {
      await persistTask(
        estimateContext.value.form,
        scanEstimate.value.save_estimate,
      );
      return;
    }
    const { taskId, retryRunId } = estimateContext.value;
    await post(
      retryRunId
        ? "/runs/" + retryRunId + "/resume"
        : "/tasks/" + taskId + "/run",
      { estimate_id: scanEstimate.value.estimate_id },
    );
    estimateOpen.value = false;
    selectedRun.value = null;
    tab.value = "runs";
    runPage.value = 1;
    await refresh();
    ElMessage.success("已确认，扫描已排队");
  });
}
async function runAction(row: Row, kind: string) {
  if (kind === "resume") {
    await previewScan(row.task_id, row.id);
    return;
  }
  await action(async () => {
    await post("/runs/" + row.id + "/" + kind);
    await refresh();
    if (selectedRun.value?.id === row.id) await loadPairs();
  });
}
async function deleteTask(row: Row) {
  await action(async () => {
    await ElMessageBox.confirm(
      `确定删除任务“${row.name}”？删除后停止定时调度，并取消该任务排队中或执行中的扫描。已有扫描记录和结果会保留。`,
      "删除扫描任务",
      {
        type: "warning",
        confirmButtonText: "删除任务",
        cancelButtonText: "取消",
      },
    );
    await api("/tasks/" + row.id, { method: "DELETE" });
    await refresh();
    ElMessage.success("任务已删除");
  });
}
async function deleteRun(row: Row) {
  await action(async () => {
    await ElMessageBox.confirm(
      `确定删除“${row.config.task_name || '扫描记录'}”的本次扫描记录、相似段落结果和原文快照？此操作不可恢复。修改前后文本的操作历史会保留，MaxKB 源数据不会删除。`,
      "删除扫描记录", {type:"warning", confirmButtonText:"删除本次扫描", cancelButtonText:"取消"},
    );
    await api("/runs/"+row.id, {method:"DELETE"});
    if(selectedRun.value?.id===row.id){selectedRun.value=null;results.value=[];total.value=0;}
    await refresh();
    if(!runs.value.length&&runPage.value>1){runPage.value--;await refresh();}
    ElMessage.success("扫描记录及结果已删除");
  });
}
function pairQueryParams(filters: typeof defaultPairFilter, pageNumber: number) {
  return new URLSearchParams({
    ...filters,
    min_score: String(filters.min_score),
    hide_single_chunk: String(filters.hide_single_chunk),
    hide_text_local: String(filters.hide_text_local),
    page: String(pageNumber),
  });
}
let pairRequest = 0;
async function loadPairs() {
  if (!selectedRun.value) return;
  const request = ++pairRequest;
  const params = pairQueryParams(filter.value, page.value);
  const runId = selectedRun.value.id;
  const data = await api("/runs/" + runId + "/pairs?" + params);
  if (selectedRun.value?.id !== runId || request !== pairRequest) return;
  selectedRun.value = { ...data.run, text_refinement: data.text_refinement };
  results.value = data.items;
  total.value = data.total;
}
async function openRun(row: Row, initialPairs?: Row) {
  selectedRun.value = { ...row, text_refinement: initialPairs?.text_refinement };
  page.value = 1;
  filter.value = { ...defaultPairFilter };
  resultKnowledge.value = [];
  resultWorkspaceNames.value = {};
  // Optional labels load independently of the result page.
  void api("/runs/" + row.id + "/workspaces")
    .then((names) => {
      if (selectedRun.value?.id === row.id) resultWorkspaceNames.value = names;
    })
    .catch(() => {});
  await action(async () => {
    loadingResultKnowledge.value = true;
    try {
      await Promise.all([
        initialPairs ? Promise.resolve().then(() => {
          if (selectedRun.value?.id === row.id) {
            results.value = initialPairs.items;
            total.value = initialPairs.total;
          }
        }) : loadPairs(),
        api("/runs/" + row.id + "/knowledge").then((options) => {
          if (selectedRun.value?.id === row.id) resultKnowledge.value = options;
        }),
      ]);
    } finally {
      loadingResultKnowledge.value = false;
    }
  });
}
async function selectTextView(view: string) {
  filter.value.text_view = view;
  filter.value.min_score = 0;
  page.value = 1;
  await action(loadPairs);
}
function textRefinementActive(state?: string) {
  return state === "queued" || state === "running";
}
async function startTextRefinement(row = selectedRun.value) {
  if (!row) return;
  await action(async () => {
    await post("/runs/" + row.id + "/text-refinement");
    if (selectedRun.value?.id === row.id) await refreshRunProgress(row);
    else runs.value = await api("/runs?page=" + runPage.value);
  });
}
async function refreshRunProgress(run: Row) {
  const progress = await api("/runs/" + run.id + "/progress");
  const selected = selectedRun.value;
  if (!selected || selected.id !== run.id) return;
  const finished = progress.state !== "running" && progress.state !== "queued"
    && !textRefinementActive(progress.text_refinement?.state);
  if (finished) {
    page.value = 1;
    await loadPairs();
  } else {
    selectedRun.value = {
      ...selected, ...progress,
      config: {
        ...selected.config,
        actual_comparisons: progress.comparisons_total,
        processed_comparisons: progress.comparisons_done,
      },
    };
  }
}
function formatTextCoverage(value: number) {
  const percent = Number((value * 100).toFixed(2));
  return value < 1 && percent === 100 ? ">99.99%" : `${percent}%`;
}
function formatPairSimilarity(pair: Row) {
  const similarity = pair.similarity;
  if (similarity === 1 && (pair.text_comparison ? pair.text_comparison.kind !== "exact" : pair.left.content !== pair.right.content)) {
    return "满分（正文不同）";
  }
  const percent = (similarity * 100).toFixed(2);
  return similarity < 1 && percent === "100.00" ? ">99.99%" : `${percent}%`;
}
async function review(pair: Row, status: string) {
  await action(async () => {
    await post("/pairs/" + pair.id + "/review", { status });
    await loadPairs();
  });
}
function previewKey(pair: Row, side: string) {
  const target = pair[side];
  return JSON.stringify([selectedRun.value?.config.source_id, target.workspace_id,
    target.knowledge_id, target.document_id]);
}
async function readDocument(pair: Row, side: string) {
  const key = previewKey(pair, side);
  const cached = previewCache.get(key);
  if (cached) return cached;
  const doc = await api("/pairs/" + pair.id + "/document/" + side);
  previewCache.set(key, doc);
  return doc;
}
async function readParagraph(pair: Row, side: string, force = false) {
  const target = pair[side];
  const key = previewKey(pair, side);
  const paragraphKey = key + ":" + target.paragraph_id;
  if (force) previewCache.clear();
  let result = previewCache.get(paragraphKey);
  if (!result) {
    const doc = previewCache.get(key);
    if (doc) {
      const row = doc.records.find((r: Row) => r.id === target.paragraph_id);
      result = {api_configured: true, current: row ? {...target, ...row} : null};
    } else {
      result = await api("/pairs/" + pair.id + "/current/" + side);
    }
    previewCache.set(paragraphKey, result);
  }
  return {...result, changed: !result.current || result.current.content_hash !== target.content_hash};
}
async function edit(pair: Row, side: string, kind = "update_paragraph", force = false) {
  await action(async () => {
    if (kind === "delete_document") {
      const doc = await readDocument(pair, side);
      editTarget.value = {
        pair,
        side,
        kind,
        configured: true,
        changed: false,
        document: doc,
      };
      live.value = {
        ...doc,
        title: doc.document_name,
        content: "",
        content_hash: "",
      };
      editForm.value = { title: "", content: "" };
      editOpen.value = true;
      return;
    }
    const result = await readParagraph(pair, side, force);
    live.value = result.current;
    if (!live.value) throw new Error("该段落已从源系统删除");
    editTarget.value = {
      pair,
      side,
      kind,
      changed: result.changed,
      configured: result.api_configured,
    };
    editForm.value = { title: live.value.title, content: live.value.content };
    editOpen.value = true;
  });
}
async function saveDraft() {
  await action(async () => {
    if (!live.value) return;
    if (editTarget.value.configured)
      await ElMessageBox.confirm(
        editTarget.value.kind === "delete_document"
          ? `确认删除整篇文档“${live.value.document_name}”及其 ${editTarget.value.document.records.length} 个段落？删除前全文会保存在操作记录中。`
          : editTarget.value.kind === "delete_paragraph"
            ? "确认删除源系统中的这个段落？删除前全文会保存在操作记录中。"
            : "确认将当前编辑内容提交到源系统？修改前后文本会保存在操作记录中。",
        "确认源系统操作",
        { type: "warning" },
      );
    const operation = await post(
      "/pairs/" + editTarget.value.pair.id + "/operations",
      {
        side: editTarget.value.side,
        kind: editTarget.value.kind,
        ...editForm.value,
        expected_hash: live.value.content_hash,
        expected_document_hash: editTarget.value.document?.document_hash || "",
      },
    );
    editOpen.value = false;
    if (operation.state === "draft") {
      const result = await post("/operations/" + operation.id + "/execute");
      if (result.state === "succeeded") {
        if (editTarget.value.kind === "update_paragraph") {
          const key = previewKey(editTarget.value.pair, editTarget.value.side);
          previewCache.set(key + ":" + result.target.paragraph_id,
            {api_configured: true, current: result.actual});
        }
        ElMessage.success("源系统操作已回读确认，前后文本已保存");
      }
      else ElMessage.warning(result.error || stateLabels[result.state]);
      await loadPairs();
    } else ElMessage.success("接口未配置，已保存草稿");
  });
}
async function viewDocument(pair: Row, side: string) {
  await action(async () => {
    documentData.value = await readDocument(pair, side);
    documentOpen.value = true;
  });
}
async function operateHistory(row: Row, kind: string) {
  await action(async () => {
    if (kind === "execute")
      await ElMessageBox.confirm("提交该操作到源系统？", "确认提交");
    const r = await post("/operations/" + row.id + "/" + kind);
    ElMessage.info(stateLabels[r.state] || r.state);
    operations.value = await api("/operations?page=" + operationPage.value);
  });
}
async function showOperations() {
  tab.value = "operations";
  await action(async () => {
    operations.value = await api("/operations?page=" + operationPage.value);
  });
}
let applyingRoute = false;
let routeRequest = 0;
let appliedHash = "";
function currentHash() {
  return routeHash({
    feature: feature.value,
    page: feature.value === "ingestion" ? ingestionPage.value : tab.value,
    runId: feature.value === "duplicates" && tab.value === "runs" ? selectedRun.value?.id : undefined,
  });
}
async function restoreRoute() {
  const request = ++routeRequest;
  const route = parseRoute(window.location.hash);
  appliedHash = routeHash(route);
  window.history.replaceState(null, "", appliedHash);
  applyingRoute = true;
  feature.value = route.feature;
  if (route.feature === "ingestion") ingestionPage.value = route.page;
  else tab.value = route.page;
  selectedRun.value = null;
  applyingRoute = false;
  if (!user.value || route.feature === "ingestion") return;
  try {
    if (route.runId) {
      const params = pairQueryParams(defaultPairFilter, 1);
      const data = await api("/runs/" + route.runId + "/pairs?" + params);
      if (request !== routeRequest || window.location.hash !== appliedHash) return;
      await openRun(data.run, data);
    } else if (route.page === "operations") {
      const data = await api("/operations?page=" + operationPage.value);
      if (request === routeRequest) operations.value = data;
    }
  } catch (error: any) {
    if (request !== routeRequest) return;
    ElMessage.error(error.message || "页面加载失败");
    if (route.runId) {
      appliedHash = routeHash({feature: "duplicates", page: "runs"});
      window.history.replaceState(null, "", appliedHash);
    }
  }
}
function browserNavigation() {
  if (window.location.hash !== appliedHash) void restoreRoute();
}
watch([feature, ingestionPage, tab, () => selectedRun.value?.id], () => {
  if (applyingRoute || !ready.value || !user.value) return;
  const hash = currentHash();
  if (hash === window.location.hash) return;
  ++routeRequest;
  appliedHash = hash;
  window.history.pushState(null, "", hash);
}, {flush: "sync"});
let timer: ReturnType<typeof setInterval>;
onMounted(async () => {
  window.addEventListener("popstate", browserNavigation);
  window.addEventListener("hashchange", browserNavigation);
  try {
    user.value = (await api("/me")).username;
    await refresh();
    await restoreRoute();
  } catch {
  } finally {
    ready.value = true;
  }
  timer = setInterval(async () => {
    if (!user.value || busy.value) return;
    try {
      if (selectedRun.value) {
        if (["queued", "running"].includes(selectedRun.value.state) || textRefinementActive(textRefinement.value?.state)) {
          await refreshRunProgress(selectedRun.value);
        }
      } else {
        runs.value = await api("/runs?page=" + runPage.value);
      }
    } catch {}
  }, 5000);
});
onUnmounted(() => {
  clearInterval(timer);
  window.removeEventListener("popstate", browserNavigation);
  window.removeEventListener("hashchange", browserNavigation);
});
</script>

<template>
  <div v-if="!ready" class="loading">正在连接系统…</div>
  <main v-else-if="!user" class="login-shell">
    <el-card class="login-card">
      <h2>登录治理工作台</h2>
      <el-form label-position="top" @submit.prevent="login"
        ><el-form-item label="用户名"
          ><el-input
            v-model="loginForm.username"
            autocomplete="username" /></el-form-item
        ><el-form-item label="密码"
          ><el-input
            v-model="loginForm.password"
            type="password"
            show-password
            autocomplete="current-password" /></el-form-item
        ><el-button
          type="primary"
          native-type="submit"
          :loading="busy"
          class="wide"
          >登录</el-button
        ></el-form
      ></el-card
    >
  </main>
  <div v-else class="shell" :class="{ 'sidebar-open': sidebarOpen }">
    <button
      v-if="sidebarOpen"
      class="sidebar-scrim"
      aria-label="关闭侧栏"
      @click="sidebarOpen = false"
    ></button>
    <aside>
      <div class="brand">
        <div class="brand-icon">M</div>
        <div>MaxKB <small>知识库治理平台</small></div>
      </div>
      <el-select
        v-model="feature"
        aria-label="切换功能"
        style="margin-bottom: 16px"
        ><el-option label="知识入库" value="ingestion" /><el-option
          label="重复片段"
          value="duplicates"
      /></el-select>
      <template v-if="feature==='ingestion'">
        <button v-for="(label,page) in ingestionPages" :key="page"
          :class="{active:ingestionPage===page}" :aria-current="ingestionPage===page?'page':undefined"
          @click="ingestionPage=String(page)">
          <span class="nav-icon" aria-hidden="true">{{ingestionIcons[page]}}</span>
          <span>{{label}}</span>
        </button>
      </template>
      <template v-else>
      <button
        class="new-scan"
        @click="
          tab = 'tasks';
          selectedRun = null;
          openTask();
        "
      >
        <span>＋</span> 新建扫描
      </button>
      <button
        :class="{ active: tab === 'runs' }"
        @click="
          tab = 'runs';
          selectedRun = null;
        "
      >
        <span class="nav-icon" aria-hidden="true">◫</span> <span>扫描记录</span></button
      ><button
        :class="{ active: tab === 'tasks' }"
        @click="
          tab = 'tasks';
          selectedRun = null;
        "
      >
        <span class="nav-icon" aria-hidden="true">◷</span> <span>扫描任务</span></button
      ><button
        :class="{ active: tab === 'sources' }"
        @click="
          tab = 'sources';
          selectedRun = null;
        "
      >
        <span class="nav-icon" aria-hidden="true">▤</span> <span>数据源</span></button
      ><button
        :class="{ active: tab === 'operations' }"
        @click="showOperations"
      >
        <span class="nav-icon" aria-hidden="true">≡</span> <span>操作历史</span>
      </button>
      <div v-if="runs.length" class="recent-runs">
        <div class="nav-label">最近扫描</div>
        <button
          v-for="run in runs.slice(0, 5)"
          :key="run.id"
          @click="
            tab = 'runs';
            openRun(run);
          "
        >
          <span class="recent-dot" :class="run.state"></span
          ><span>{{ run.config.task_name }}</span>
        </button>
      </div>
      </template>
    </aside>
    <div class="workspace">
      <header>
        <button
          class="sidebar-toggle"
          :aria-expanded="sidebarOpen"
          aria-label="切换侧栏"
          @click="sidebarOpen = !sidebarOpen"
        >
          <svg
            width="19"
            height="19"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="1.6"
          >
            <rect x="3" y="4" width="18" height="16" rx="4" />
            <path d="M9 4v16" />
          </svg>
        </button>
        <span
          >{{feature==='ingestion'?'知识入库':'重复片段'}}
          <span class="muted"
            >/
            {{
              feature==='ingestion'?ingestionPages[ingestionPage]:selectedRun
                ? "相似段落"
                : (
                    {
                      runs: "扫描记录",
                      tasks: "扫描任务",
                      sources: "数据源",
                      operations: "操作历史",
                    } as Row
                  )[tab]
            }}</span
          ></span
        >
        <div>
          <el-dropdown trigger="click" @command="openPassword">
            <button class="user-menu-trigger" aria-label="用户菜单" type="button">
              <span class="avatar">{{ user[0].toUpperCase() }}</span>
              <span>{{ user }}</span><span aria-hidden="true">⌄</span>
            </button>
            <template #dropdown>
              <el-dropdown-menu><el-dropdown-item command="password">修改密码</el-dropdown-item></el-dropdown-menu>
            </template>
          </el-dropdown>
          <el-button text @click="logout">退出</el-button>
        </div>
      </header>
      <section class="content">
        <KnowledgeIngestion v-if="ingestionLoaded" v-show="feature==='ingestion'" :active="feature==='ingestion'" :page="ingestionPage" @navigate="ingestionPage=$event"/>
        <template v-if="feature === 'duplicates'">
          <template v-if="tab === 'sources'"
            ><div class="page-heading">
              <h1>数据源</h1>
              <el-button type="primary" @click="openSource()"
                >＋ 添加数据源</el-button
              >
            </div>
            <el-empty
              v-if="!sources.length"
              description="添加第一个 MaxKB 数据源"
            />
            <div class="source-grid">
              <el-card v-for="source in sources" :key="source.id"
                ><div class="card-top">
                  <div class="db-icon">DB</div>
                  <el-tag :type="source.enabled ? 'success' : 'info'">{{
                    source.enabled ? "已启用" : "已停用"
                  }}</el-tag>
                </div>
                <h3>{{ source.name }}</h3>
                <p v-if="source.api_only">MaxKB API 连接 · 仅知识入库</p>
                <p v-else>
                  {{ source.host }}:{{ source.port }} / {{ source.dbname }}
                </p>
                <p class="muted">
                  {{
                    source.api_only
                      ? source.api_base_url
                      : "数据库用户：" + source.user
                  }}
                </p>
                <div class="card-actions source-card-actions">
                  <el-button
                    v-if="!source.api_only"
                    class="source-test-button"
                    :loading="testingSourceIds.has(source.id)"
                    :aria-busy="testingSourceIds.has(source.id)"
                    @click="testSourceConnection(source.id)"
                    >测试连接</el-button
                  ><el-button :disabled="busy" @click="openSource(source)">编辑</el-button>
                  <el-button text type="danger" :disabled="busy" @click="deleteSource(source)"
                    >删除</el-button
                  >
                </div></el-card
              >
            </div></template
          >

          <template v-else-if="tab === 'tasks'"
            ><div class="page-heading">
              <h1>扫描任务</h1>
              <el-button type="primary" @click="openTask()"
                >＋ 新建任务</el-button
              >
            </div>
            <el-card
              ><el-table
                class="scan-task-table"
                :data="tasks"
                empty-text="暂无任务，请先配置数据源并创建任务"
                ><el-table-column
                  prop="name"
                  label="任务"
                  min-width="144"
                  show-overflow-tooltip
                /><el-table-column
                  label="数据源"
                  min-width="128"
                  show-overflow-tooltip
                  ><template #default="{ row }">{{
                    sourceName(row.source_id)
                  }}</template></el-table-column
                ><el-table-column
                  label="范围"
                  width="112"
                  class-name="task-single-line"
                  ><template #default="{ row }"
                    >{{ row.knowledge_ids.length }} 个知识库</template
                  ></el-table-column
                ><el-table-column
                  prop="threshold"
                  label="相似度"
                  width="82"
                /><el-table-column
                  prop="min_coverage"
                  label="覆盖率"
                  width="82"
                /><el-table-column
                  label="定时"
                  min-width="180"
                  class-name="task-single-line"
                  ><template #default="{ row }"
                    ><el-tag :type="row.enabled ? 'success' : 'info'">{{
                      row.enabled ? row.cron : "手动 / 已暂停"
                    }}</el-tag>
                    <div v-if="row.enabled" class="muted small">
                      下次 {{ date(row.next_fire) }}
                    </div>
                    <div v-if="row.skipped_fires" class="muted small">
                      已跳过 {{ row.skipped_fires }} 次重叠或停用触发
                    </div></template
                  ></el-table-column
                ><el-table-column
                  label="创建时间"
                  width="176"
                  class-name="task-single-line"
                  ><template #default="{ row }">{{
                    date(row.created_at)
                  }}</template></el-table-column
                ><el-table-column label="操作" width="224" fixed="right"
                  ><template #default="{ row }">
                    <div class="task-row-actions">
                      <el-button
                        type="primary"
                        plain
                        size="small"
                        :disabled="busy"
                        @click="startTask(row)"
                        >预估并扫描</el-button
                      >
                      <el-button
                        text
                        size="small"
                        :disabled="busy"
                        @click="openTask(row)"
                        >编辑</el-button
                      >
                      <el-button
                        text
                        type="danger"
                        size="small"
                        :disabled="busy"
                        @click="deleteTask(row)"
                        >删除</el-button
                      >
                    </div>
                  </template></el-table-column
                ></el-table
              ></el-card
            ></template
          >

          <template v-else-if="tab === 'runs' && !selectedRun"
            ><div class="page-heading">
              <h1>扫描记录</h1>
              <el-button @click="action(refresh)">刷新</el-button>
            </div>
            <div class="stats">
              <div>
                <span>最近运行</span><strong>{{ runs.length }}</strong>
              </div>
              <div>
                <span>执行中 / 排队</span
                ><strong>{{
                  runs.filter((r) => ["running", "queued"].includes(r.state))
                    .length
                }}</strong>
              </div>
              <div>
                <span>发现相似段落对</span
                ><strong>{{
                  runs.reduce((n, r) => n + r.pair_count, 0)
                }}</strong>
              </div>
            </div>
            <el-card
              ><el-table
                :data="runs"
                empty-text="暂无扫描记录，在扫描任务中点击预估并扫描"
                ><el-table-column label="任务 / 时间" min-width="210"
                  ><template #default="{ row }"
                    ><strong>{{
                      row.config.task_name || taskName(row.task_id)
                    }}</strong>
                    <div class="muted small">
                      {{ date(row.created_at) }}
                    </div></template
                  ></el-table-column
                ><el-table-column label="状态" width="110"
                  ><template #default="{ row }"
                    ><el-tag
                      :type="
                        row.state === 'succeeded'
                          ? 'success'
                          : row.state === 'failed'
                            ? 'danger'
                            : 'info'
                      "
                      >{{ stateLabels[row.state] }}</el-tag
                    >
                    <div v-if="row.cancel_requested && row.state === 'running'" class="small muted">
                      正在取消
                    </div></template
                  ></el-table-column
                >
                <el-table-column label="进度" min-width="180">
                  <template #default="{ row }">
                    <span v-if="row.phase === 'text'" class="small muted">正文检测</span>
                    <template v-else>
                      <el-progress :percentage="row.state === 'succeeded'
                        ? 100
                        : row.total
                          ? Math.min(99, Math.round((row.config.actual_comparisons
                              ? (row.config.processed_comparisons || 0) / row.config.actual_comparisons
                              : row.processed / row.total) * 100))
                          : 0" />
                      <span class="small muted">
                        {{ row.phase === "snapshot" ? "提取快照" : row.phase === "done" ? "完成" : "比较向量" }}
                        · {{ row.processed }} / {{ row.total }} chunks
                      </span>
                    </template>
                  </template>
                </el-table-column>
                <el-table-column
                  prop="pair_count"
                  label="向量候选对"
                  width="115"
                /><el-table-column label="操作" min-width="240"
                  ><template #default="{ row }"
                    ><el-button text type="primary" @click="openRun(row)"
                      >查看结果</el-button
                    ><el-button text @click="openTiming(row)">耗时分析</el-button
                    ><el-button
                      v-if="['queued', 'running'].includes(row.state)"
                      text
                      type="danger"
                      @click="runAction(row, 'cancel')"
                      >取消</el-button
                    ><el-button
                      v-if="
                        ['failed', 'cancelled'].includes(row.state) &&
                        tasks.some((task) => task.id === row.task_id)
                      "
                      text
                      @click="row.state === 'failed' && row.phase === 'text' ? startTextRefinement(row) : runAction(row, 'resume')"
                      >{{ row.state === 'failed' && row.phase === 'text' ? '重试正文检测' : '重新扫描' }}</el-button
                    >
                    <el-button
                      v-if="
                        ['succeeded', 'failed', 'cancelled'].includes(row.state)
                      "
                      text
                      type="danger"
                      :disabled="busy"
                      @click="deleteRun(row)"
                      >删除记录</el-button
                    >
                  </template></el-table-column
                ></el-table
              ></el-card
            >
            <div class="history-pager">
              <el-button
                :disabled="runPage === 1"
                @click="
                  runPage--;
                  action(refresh);
                "
                >上一页</el-button
              ><span>第 {{ runPage }} 页</span
              ><el-button
                :disabled="runs.length < 50"
                @click="
                  runPage++;
                  action(refresh);
                "
                >下一页</el-button
              >
            </div></template
          >

          <template v-else-if="tab === 'runs' && selectedRun"
            ><el-button text @click="selectedRun = null"
              >← 返回扫描记录</el-button
            >
            <div class="page-heading">
              <div>
                <h1>
                  {{ selectedRun.config.task_name }}
                  <el-tag>{{ textRefinementActive(textRefinement?.state) ? "正文检测中" : stateLabels[selectedRun.state] }}</el-tag>
                </h1>
              </div>
              <div>
                <el-button @click="openTiming(selectedRun)">耗时分析</el-button>
                <el-button @click="action(loadPairs)">刷新结果</el-button>
                <el-button
                  v-if="selectedRun.config.chunk_first && (
                    (selectedRun.state === 'failed' && selectedRun.phase === 'text') ||
                    (selectedRun.state === 'succeeded' && (!textRefinement || textRefinement.state === 'failed'))
                  )"
                  type="primary"
                  :loading="busy"
                  @click="startTextRefinement()"
                  >{{ textRefinement?.state === "failed" ? "重试正文检测" : "继续正文检测" }}</el-button
                >
              </div>
            </div>
            <el-alert
              v-if="selectedRun.error"
              :title="selectedRun.error"
              type="error"
              :closable="false" /><el-alert
              v-if="selectedRun.state !== 'succeeded' && !textPending"
              title="当前结果尚不完整，仅供查看；扫描成功后可进行人工处理。"
              type="warning"
              :closable="false" />
            <el-alert v-if="textRefinement?.error && !selectedRun.error" :title="textRefinement.error" type="error" :closable="false" />
            <el-alert
              v-else-if="textPending && selectedRun.state !== 'failed' && selectedRun.state !== 'cancelled'"
              :title="textProgress"
              type="info"
              :closable="false" />
            <template v-if="!textPending">
            <el-tabs v-if="textReady" :model-value="filter.text_view" @update:model-value="selectTextView">
              <el-tab-pane label="重复正文" name="duplicate" />
              <el-tab-pane label="可能冲突" name="conflict" />
              <el-tab-pane label="全部候选" name="all" />
            </el-tabs>
            <div class="filters">
              <el-select
                v-model="filter.status"
                placeholder="全部状态"
                clearable
                ><el-option
                  v-for="s in [
                    'pending',
                    'ignored',
                    'resolved',
                    'source_changed',
                  ]"
                  :key="s"
                  :value="s"
                  :label="stateLabels[s]" /></el-select
              ><el-input
                v-model="filter.document"
                placeholder="文档名称"
                clearable
              /><el-select
                v-model="filter.knowledge_id"
                class="knowledge-filter"
                placeholder="全部知识库"
                filterable
                clearable
                :loading="loadingResultKnowledge"
                aria-label="按知识库名称筛选"
              >
                <el-option
                  v-for="k in resultKnowledge"
                  :key="k.id"
                  :value="k.id"
                  :label="k.name"
                >
                  <span>{{ k.name }}</span
                  ><small
                    class="muted"
                    style="float: right; margin-left: 16px"
                    >{{ resultWorkspaceName(k) }}</small
                  >
                </el-option> </el-select
              ><el-input-number
                v-if="!textReady || filter.text_view === 'all'"
                v-model="filter.min_score"
                aria-label="最低相似度"
                title="最低相似度"
                :min="0"
                :max="1"
                :step="0.01"
                :precision="2"
              /><el-checkbox
                v-if="textRefinement?.state === 'succeeded' && (!textReady || filter.text_view === 'all')"
                v-model="filter.hide_text_local">隐藏原文重合较低的结果</el-checkbox
              ><el-checkbox
                v-else-if="textRefinement?.state !== 'succeeded'"
                v-model="filter.hide_single_chunk"
                title="仅命中 1 对时，保留正文一致或一侧完整包含另一侧的结果"
                >隐藏单 chunk 疑似误报</el-checkbox
              ><el-button
                type="primary"
                @click="
                  page = 1;
                  action(loadPairs);
                "
                >筛选</el-button
              >
            </div>
            <div class="result-count">
              共 {{ total }} 对{{ textReady && filter.text_view === "conflict" ? "可能冲突的段落" : "段落" }}
              <span v-if="textRefinement?.state === 'succeeded'" class="muted"
                >· 已复核 {{ textRefinement.processed }} 对向量候选</span
              >
              <span class="muted"
                >· 相似度阈值 {{ selectedRun.config.threshold }}</span
              >
              <span v-if="selectedRun.config.min_coverage != null" class="muted"
                >· 最低覆盖率 {{ selectedRun.config.min_coverage }}</span
              >
            </div>
            <el-empty
              v-if="!results.length"
              :description="textRefinement?.state === 'succeeded' ? '当前筛选下没有原文结果' : '当前范围没有相似段落对'" />
            <article v-for="pair in results" :key="pair.id" class="pair">
              <div class="pair-heading">
                <div v-if="pair.similarity != null">
                  <span class="muted">最高 chunk 相似度</span>
                  <el-tag v-if="pair.conflict_only" size="small" effect="plain">局部 chunk 命中</el-tag>
                  <span class="score" title="正文 chunk 两两比较所得的最高余弦相似度"
                    >{{ formatPairSimilarity(pair) }}</span
                  >
                </div>
                <div v-else class="muted">由原文检索发现</div>
                <div>
                  <el-tag>{{ stateLabels[pair.status] }}</el-tag
                  ><el-button
                    text
                    :disabled="
                      selectedRun.state !== 'succeeded' ||
                      pair.status === 'source_changed'
                    "
                    @click="
                      review(
                        pair,
                        pair.status === 'ignored' ? 'pending' : 'ignored',
                      )
                    "
                    >{{
                      pair.status === "ignored" ? "恢复待处理" : "忽略"
                    }}</el-button
                  ><el-button
                    text
                    :disabled="
                      selectedRun.state !== 'succeeded' ||
                      pair.status === 'source_changed'
                    "
                    @click="
                      review(
                        pair,
                        pair.status === 'resolved' ? 'pending' : 'resolved',
                      )
                    "
                    >{{
                      pair.status === "resolved" ? "恢复待处理" : "标记已处理"
                    }}</el-button
                  >
                </div>
              </div>
              <div v-if="pair.text_comparison" class="pair-text-review">
                <div class="pair-text-summary">
                  <strong>{{ textReviewLabels[pair.text_comparison.kind] }}</strong>
                  <span v-if="pair.text_comparison.left_coverage != null" class="muted">
                    原文覆盖 · 左 {{ formatTextCoverage(pair.text_comparison.left_coverage) }}
                    · 右 {{ formatTextCoverage(pair.text_comparison.right_coverage) }}
                  </span>
                  <span v-if="pair.text_comparison.reason === 'limit'" class="muted">正文较长或差异较多，请核对原文</span>
                  <span v-else-if="pair.text_comparison.reason === 'empty'" class="muted">一侧正文为空</span>
                </div>
                <div v-if="pair.text_comparison.kind === 'contains'">
                  <p>{{ pair.containing_side === "left" ? "左" : "右" }}侧正文从第 {{ pair.text_comparison.location[0] + 1 }} 个字符起包含另一侧。核对前后文后，建议保留包含方。</p>
                  <pre class="text-match-preview" dir="auto">{{ pair.text_comparison.before }}<mark>{{ pair.text_comparison.match }}</mark>{{ pair.text_comparison.after }}</pre>
                </div>
                <ul v-if="pair.text_comparison.conflicts?.length" class="text-differences">
                  <li v-for="(conflict, index) in pair.text_comparison.conflicts" :key="index" class="critical-difference">
                    <div>{{ conflict.reason }}<template v-if="conflict.source !== 'model'">
                      · <mark>{{ conflict.left_change }}</mark> / <mark>{{ conflict.right_change }}</mark>
                    </template></div>
                    <small class="muted">左「{{ conflict.left }}」 · 右「{{ conflict.right }}」</small>
                  </li>
                </ul>
                <ul v-else-if="pair.text_comparison.differences?.length" class="text-differences">
                  <li v-for="(difference, index) in pair.text_comparison.differences" :key="index"
                    :class="{ 'critical-difference': index < pair.text_comparison.critical }">
                    <div><mark>{{ difference.left_change || "（空）" }}</mark> → <mark>{{ difference.right_change || "（空）" }}</mark></div>
                    <small v-if="difference.left || difference.right" class="muted">
                      左「{{ difference.left }}」 · 右「{{ difference.right }}」
                    </small>
                  </li>
                </ul>
              </div>
              <p v-else-if="pair.containing_side" class="pair-retention">
                <template v-if="pair.containing_side === 'left'">
                  左侧正文完整包含右侧正文，建议保留左侧。
                </template>
                <template v-else>右侧正文完整包含左侧正文，建议保留右侧。</template>
              </p>
              <p
                v-else-if="
                  pair.matched_chunks != null &&
                  pair.left_chunks !== pair.right_chunks &&
                  pair.matched_chunks === Math.min(pair.left_chunks, pair.right_chunks)
                "
                class="pair-retention">
                chunk 较少的一侧全部命中。请核对{{ pair.left_chunks > pair.right_chunks ? "左" : "右" }}侧未命中的内容，保留独有信息。
              </p>
              <div class="paragraphs">
                <section v-for="side in ['left', 'right']" :key="side">
                  <div class="crumb">
                    {{ [resultWorkspaceName(pair[side]), pair[side].knowledge_name, pair[side].document_name]
                      .filter(Boolean).join(" / ") }}
                  </div>
                  <h3 v-if="pair[side].title">{{ pair[side].title }}</h3>
                  <pre>{{ pair[side].content }}</pre>
                  <div class="paragraph-footer">
                    <small>
                      段落 {{ pair[side].paragraph_id }}
                      <span v-if="pair.matched_chunks != null">
                        · chunk 命中 {{ pair.matched_chunks }}/{{ pair[side + "_chunks"] }}
                      </span>
                    </small>
                    <div>
                      <el-button
                        text
                        type="primary"
                        :disabled="selectedRun.state !== 'succeeded'"
                        @click="edit(pair, side)"
                        >查看当前 / 编辑</el-button
                      ><el-button text @click="viewDocument(pair, side)"
                        >查看整篇文档</el-button
                      ><el-dropdown
                        :disabled="selectedRun.state !== 'succeeded'"
                        @command="(kind: string) => edit(pair, side, kind)"
                        ><el-button text>删除 ▾</el-button
                        ><template #dropdown
                          ><el-dropdown-menu
                            ><el-dropdown-item command="delete_paragraph"
                              >删除此段落</el-dropdown-item
                            ><el-dropdown-item command="delete_document"
                              >删除整个文档</el-dropdown-item
                            ></el-dropdown-menu
                          ></template
                        ></el-dropdown
                      >
                    </div>
                  </div>
                </section>
              </div>
            </article>
            <el-pagination
              v-model:current-page="page"
              :page-size="20"
              :total="total"
              layout="prev,pager,next,total"
              @current-change="action(loadPairs)"
          /></template></template>

          <template v-else-if="tab === 'operations'"
            ><div class="page-heading">
              <h1>操作历史</h1>
              <el-button @click="showOperations">刷新</el-button>
            </div>
            <el-alert
              v-if="
                operations.some((operation) =>
                  ['executing', 'unknown'].includes(operation.state),
                )
              "
              title="核实结果只读取源系统状态。"
              type="info"
              :closable="false"
            /><el-card
              ><el-table :data="operations" empty-text="暂无操作记录"
                ><el-table-column label="时间" width="180"
                  ><template #default="{ row }">{{
                    date(row.created_at)
                  }}</template></el-table-column
                ><el-table-column
                  prop="kind"
                  label="操作类型"
                /><el-table-column label="文档" min-width="160"
                  ><template #default="{ row }">{{
                    row.before?.document_name
                  }}</template></el-table-column
                ><el-table-column label="状态"
                  ><template #default="{ row }"
                    ><el-tag>{{
                      stateLabels[row.state] || row.state
                    }}</el-tag></template
                  ></el-table-column
                ><el-table-column label="文本记录"
                  ><template #default="{ row }"
                    ><el-button
                      text
                      type="primary"
                      @click="
                        operationDetail = row;
                        operationOpen = true;
                      "
                      >查看前后文本</el-button
                    ><el-button
                      v-if="['executing', 'unknown'].includes(row.state)"
                      text
                      @click="operateHistory(row, 'reconcile')"
                      >核实结果</el-button
                    ><el-button
                      v-if="row.state === 'draft' && row.pair_id"
                      text
                      @click="operateHistory(row, 'execute')"
                      >提交</el-button
                    >
                    ></template
                  ></el-table-column
                ></el-table
              ></el-card
            >
            <div class="history-pager">
              <el-button
                :disabled="operationPage === 1"
                @click="
                  operationPage--;
                  showOperations();
                "
                >上一页</el-button
              ><span>第 {{ operationPage }} 页</span
              ><el-button
                :disabled="operations.length < 50"
                @click="
                  operationPage++;
                  showOperations();
                "
                >下一页</el-button
              >
            </div></template
          >
        </template>
      </section>
    </div>
  </div>

  <el-dialog
    align-center
    v-model="passwordOpen"
    title="修改密码"
    width="min(440px, calc(100vw - 28px))"
    :close-on-click-modal="!changingPassword"
    :close-on-press-escape="!changingPassword"
    :show-close="!changingPassword"
    @closed="clearPasswordForm"
  >
    <el-form
      id="change-password-form"
      label-position="top"
      @submit.prevent="changePassword"
    >
      <el-form-item label="原密码">
        <el-input v-model="passwordForm.current_password" type="password" show-password
          autocomplete="current-password" :maxlength="1024" :disabled="changingPassword" />
      </el-form-item>
      <el-form-item label="新密码">
        <el-input v-model="passwordForm.new_password" type="password" show-password
          autocomplete="new-password" placeholder="至少 12 个字符" :maxlength="1024" :disabled="changingPassword" />
      </el-form-item>
      <el-form-item label="确认新密码">
        <el-input v-model="passwordForm.confirm_password" type="password" show-password
          autocomplete="new-password" :maxlength="1024" :disabled="changingPassword" />
      </el-form-item>
      <el-alert v-if="passwordError" :title="passwordError" type="error" :closable="false" show-icon role="alert" />
      <p class="small muted">修改成功后，所有已登录会话将退出，请使用新密码重新登录。</p>
    </el-form>
    <template #footer>
      <el-button :disabled="changingPassword" @click="passwordOpen = false"
        >取消</el-button
      >
      <el-button
        type="primary"
        native-type="submit"
        form="change-password-form"
        :loading="changingPassword"
        >确认修改</el-button
      >
    </template>
  </el-dialog>

  <el-dialog
    align-center
    v-model="estimateOpen"
    :title="
      estimateContext.mode === 'schedule'
        ? '定时任务预估与保存确认'
        : '扫描预估与确认'
    "
    width="760px"
  >
    <template v-if="scanEstimate">
      <h3>{{ scanEstimate.task_name }}</h3>
      <el-alert
        v-if="estimateContext.mode === 'schedule'"
        :title="
          '确认后保存并启用定时任务，不立即扫描。规则：' +
          scanEstimate.cron +
          ' · ' +
          scanEstimate.timezone +
          '，下次执行：' +
          date(scanEstimate.next_fire)
        "
        type="info"
        :closable="false"
      />
      <div class="stats">
        <div>
          <span>正文 chunk 数</span
          ><strong>{{ scanEstimate.chunks.toLocaleString() }}</strong>
        </div>
        <div>
          <span>段落 / 文档</span
          ><strong
            >{{ scanEstimate.paragraphs.toLocaleString() }} /
            {{ scanEstimate.documents.toLocaleString() }}</strong
          >
        </div>
        <div>
          <span>预计处理时间</span
          ><strong style="font-size: 20px">
            <template
              v-if="
                scanEstimate.seconds_low != null &&
                scanEstimate.seconds_high != null
              "
            >
              {{ duration(scanEstimate.seconds_low) }} ～
              {{ duration(scanEstimate.seconds_high) }}
            </template>
            <template v-else>—</template>
          </strong>
        </div>
      </div>
      <el-table :data="scanEstimate.knowledge" max-height="min(360px, 38dvh)"
        ><el-table-column prop="name" label="知识库" /><el-table-column
          prop="documents"
          label="文档"
          width="85" /><el-table-column
          prop="paragraphs"
          label="段落"
          width="85" /><el-table-column prop="chunks" label="chunk" width="100"
      /></el-table>
      <p>
        需要精确比较约
        <strong>{{ scanEstimate.comparisons.toLocaleString() }}</strong> 对
        chunk · 向量维度 {{ scanEstimate.dimensions || "—" }}
      </p>
      <el-alert
        :title="
          scanEstimate.basis === 'history'
            ? '根据 ' +
              scanEstimate.history_samples +
              ' 次同配置扫描的阶段计时估算'
            : scanEstimate.basis === 'reference'
              ? '参考 ' +
                scanEstimate.history_samples +
                ' 次同范围历史阶段计时；执行配置有差异，范围较宽'
              : scanEstimate.basis === 'empty'
                ? '当前范围没有可比较的段落'
                : '根据默认性能规则初始估算，完成扫描后按实测校准'
        "
        type="info"
        :closable="false"
      />
      <p class="small muted">
        预计耗时不含排队。预估有效至
        {{ date(scanEstimate.expires_at) }}。
      </p>
      <el-alert
        v-if="!scanEstimate.comparisons"
        :title="
          estimateContext.mode === 'schedule'
            ? '当前没有可比较的不同段落，可保存定时任务等待后续数据。'
            : '当前范围没有可比较的不同段落，无需启动扫描。'
        "
        type="warning"
        :closable="false"
      />
    </template>
    <template #footer
      ><el-button @click="estimateOpen = false">取消</el-button
      ><el-button :loading="busy" @click="refreshEstimate">重新统计</el-button
      ><el-button
        type="primary"
        :loading="busy"
        :disabled="
          !scanEstimate ||
          (estimateContext.mode !== 'schedule' && !scanEstimate.comparisons)
        "
        @click="confirmScan"
        >{{
          estimateContext.mode === "schedule"
            ? "确认保存定时任务"
            : "确认开始扫描"
        }}</el-button
      ></template
    >
  </el-dialog>
  <el-dialog
    align-center
    v-model="sourceOpen"
    :title="sourceForm.id ? '编辑数据源' : '添加 MaxKB 数据源'"
    width="560px"
    ><el-form label-position="top"
      ><el-form-item label="显示名称"
        ><el-input v-model="sourceForm.name"
      /></el-form-item>
      <div class="form-row">
        <el-form-item label="数据库主机（仅入库可留空）"
          ><el-input
            v-model="sourceForm.host"
            :disabled="sourceForm.database_target_locked ?? (!!sourceForm.id && !sourceForm.api_only)" /></el-form-item
        ><el-form-item label="端口"
          ><el-input-number
            v-model="sourceForm.port"
            :disabled="sourceForm.database_target_locked ?? (!!sourceForm.id && !sourceForm.api_only)"
            :min="1"
            :max="65535"
        /></el-form-item>
      </div>
      <el-form-item label="数据库"
        ><el-input v-model="sourceForm.dbname" :disabled="sourceForm.database_target_locked ?? (!!sourceForm.id && !sourceForm.api_only)"
      /></el-form-item>
      <p v-if="sourceForm.database_target_locked" class="small muted">
        已关联扫描任务或历史记录。如需更换数据库主机、端口或库名，请新建数据源。
      </p>
      <div class="form-row">
        <el-form-item label="数据库用户"
          ><el-input v-model="sourceForm.user" /></el-form-item
        ><el-form-item :label="sourceForm.id ? '密码（留空保留原值）' : '密码'"
          ><el-input
            v-model="sourceForm.password"
            type="password"
            show-password
            autocomplete="new-password"
        /></el-form-item>
      </div>
      <p v-if="sourceForm.id && !sourceForm.api_only && !sourceForm.database_target_locked" class="small muted">
        更换数据库主机、端口或库名时，请重新填写数据库密码。
      </p>
      <el-form-item label="SSL"
        ><el-select v-model="sourceForm.sslmode"
          ><el-option
            v-for="mode in [
              'disable',
              'prefer',
              'require',
              'verify-ca',
              'verify-full',
            ]"
            :key="mode"
            :value="mode" /></el-select></el-form-item
      ><el-divider>MaxKB 管理接口</el-divider>
      <el-form-item label="API 地址"
        ><el-input
          v-model="sourceForm.api_base_url"
          placeholder="http://maxkb.example.com:18080/admin/api"
      /></el-form-item>
      <el-form-item
        :label="
          sourceForm.api_configured
            ? 'Bearer Key（留空保留原值）'
            : 'Bearer Key'
        "
        ><el-input
          v-model="sourceForm.api_key"
          type="password"
          show-password
          autocomplete="new-password"
      /></el-form-item>
      <p class="small muted">
        更换 API 地址时，请重新填写 Bearer Key。
      </p>
      <el-switch
        v-model="sourceForm.enabled"
        active-text="启用数据源" /></el-form
    ><template #footer
      ><el-button @click="sourceOpen = false">取消</el-button
      ><el-button type="primary" :loading="busy" @click="saveSource"
        >保存</el-button
      ></template
    ></el-dialog
  >
  <el-dialog
    align-center
    v-model="taskOpen"
    :title="taskForm.id ? '编辑扫描任务' : '新建扫描任务'"
    width="680px"
    ><el-form label-position="top"
      ><el-form-item label="任务名称"
        ><el-input v-model="taskForm.name" /></el-form-item
      ><el-form-item label="MaxKB 数据源"
        ><el-select v-model="taskForm.source_id" @change="sourceChanged"
          ><el-option
            v-for="s in sources.filter((s) => s.enabled && !s.api_only)"
            :key="s.id"
            :value="s.id"
            :label="s.name" /></el-select></el-form-item
      >
      <div class="form-row">
        <el-form-item label="向量模型" for="task-model">
          <el-select
            id="task-model"
            v-model="taskModelId"
            filterable
            :loading="loadingKnowledge"
            :disabled="!taskForm.source_id"
            :placeholder="taskForm.source_id ? '选择向量模型' : '先选择数据源'"
            @change="taskModelChanged"
          >
            <el-option
              v-for="group in modelGroups"
              :key="group.id"
              :value="group.id"
              :label="group.label"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="工作空间筛选" for="task-workspace">
          <el-select
            id="task-workspace"
            v-model="taskWorkspaceIds"
            multiple
            filterable
            clearable
            collapse-tags
            collapse-tags-tooltip
            :tag-tooltip="{ popperClass: 'task-knowledge-tooltip' }"
            placeholder="全部工作空间"
            :disabled="!taskModelId"
          >
            <el-option
              v-for="group in workspaceGroups"
              :key="group.id"
              :value="group.id"
              :label="group.label"
            />
          </el-select>
        </el-form-item>
      </div>
      <el-form-item label="扫描知识库" for="task-knowledge">
        <div class="task-knowledge-picker">
          <el-tree-select
            id="task-knowledge"
            v-model="taskForm.knowledge_ids"
            :data="taskKnowledgeTree"
            multiple
            show-checkbox
            :expand-on-click-node="false"
            filterable
            clearable
            collapse-tags
            collapse-tags-tooltip
            :tag-tooltip="{ popperClass: 'task-knowledge-tooltip' }"
            :disabled="!taskModelId || loadingKnowledge"
            :placeholder="taskModelId ? '选择知识库' : '先选择向量模型'"
          >
            <template #label="{ value }">{{
              selectedKnowledgeLabel(value)
            }}</template>
          </el-tree-select>
          <el-button
            :disabled="!availableKnowledge.length"
            @click="toggleAvailableKnowledge"
            >{{ allAvailableSelected ? "取消全选" : "全选" }}</el-button
          >
        </div>
      </el-form-item>
      <p
        v-if="!loadingKnowledge && !taskModelId && selectedKnowledgeIds.length"
        class="small muted"
      >
        原有选择无法归入同一向量模型，请选择一个模型后确认扫描范围。
      </p>
      <div class="form-row">
        <el-form-item label="相似度阈值"
          ><el-input-number
            v-model="taskForm.threshold"
            :min="0"
            :max="1"
            :step="0.01"
            :precision="3" /></el-form-item
        ><el-form-item label="最低 chunk 覆盖率">
          <el-input-number
            v-model="taskForm.min_coverage"
            aria-label="最低 chunk 覆盖率，按 chunk 较少的一侧计算"
            :min="0"
            :max="1"
            :step="0.01"
            :precision="3" />
          <div class="muted small">
            按 chunk 较少的一侧计算。该侧有 2～4 个 chunk 时，所需匹配数四舍五入。
          </div>
        </el-form-item
        ><el-form-item label="矩阵块大小"
          ><el-input-number v-model="taskForm.batch_size" :min="1" :max="4096"
        /></el-form-item>
      </div>
      <el-form-item
        ><el-switch
          v-model="taskForm.exclude_same_document"
          active-text="排除同一文档内的比较" /></el-form-item
      ><el-form-item>
        <el-switch
          v-model="taskForm.include_inactive_documents"
          active-text="包含停用文档"
        />
      </el-form-item>
      <el-form-item>
        <el-switch v-model="taskForm.text_search" active-text="补查切分错位的正文" />
        <div class="muted small">开启后额外查找字面相近的正文，会增加扫描耗时。</div>
      </el-form-item>
      <el-divider /><el-form-item
        ><el-switch v-model="taskForm.enabled" active-text="启用定时扫描"
      /></el-form-item>
      <div class="form-row">
        <el-form-item label="Cron（5 段，例如每天 00:00）"
          ><el-input
            v-model="taskForm.cron"
            placeholder="0 0 * * *" /></el-form-item
        ><el-form-item label="时区"
          ><el-input v-model="taskForm.timezone"
        /></el-form-item></div></el-form
    ><template #footer
      ><el-button @click="taskOpen = false">取消</el-button
      ><el-button
        type="primary"
        :loading="busy"
        :disabled="loadingKnowledge || !taskScopeValid"
        @click="saveTask"
        >保存任务</el-button
      ></template
    ></el-dialog
  >
  <el-dialog
    align-center
    v-model="editOpen"
    :title="
      editTarget.kind === 'update_paragraph'
        ? '查看当前文本 / 修改段落'
        : editTarget.kind === 'delete_document'
          ? '确认删除整篇文档'
          : '删除源段落'
    "
    width="850px"
    ><el-alert
      :title="
        editTarget.configured
          ? '提交后将调用源系统接口，并保存操作前后文本。'
          : '数据源尚未配置 API 地址和 Bearer Key，当前仅能保存草稿。'
      "
      type="info"
      :closable="false"
    /><el-alert
      v-if="editTarget.changed"
      title="已读取的源内容与扫描快照不同，请重新核对；提交前会再次校验。"
      type="warning"
      :closable="false"
    /><template v-if="live"
      ><p>{{ live.knowledge_name }} / {{ live.document_name }}</p>
      <el-button v-if="editTarget.kind !== 'delete_document'" text :disabled="busy"
        @click="edit(editTarget.pair, editTarget.side, editTarget.kind, true)">
        重新读取原文（覆盖未保存编辑）
      </el-button>
      <el-form v-if="editTarget.kind !== 'delete_document'" label-position="top"
        ><el-form-item label="标题"
          ><el-input
            v-model="editForm.title"
            :readonly="editTarget.kind !== 'update_paragraph'" /></el-form-item
        ><el-form-item label="完整正文"
          ><el-input
            v-model="editForm.content"
            type="textarea"
            :rows="15"
            :readonly="editTarget.kind !== 'update_paragraph'" /></el-form-item
      ></el-form>
      <p v-if="editTarget.kind === 'delete_document'" class="danger">
        将删除整个文档及其全部
        {{ editTarget.document.records.length }}
        个段落，以下全文会保存到删除记录。
      </p>
      <section v-if="editTarget.kind === 'delete_document'">
        <article v-for="p in editTarget.document.records" :key="p.id">
          <h3>{{ p.title || "无标题段落" }}</h3>
          <pre>{{ p.content }}</pre>
          <el-divider />
        </article></section></template
    ><template #footer
      ><el-button @click="editOpen = false">关闭</el-button
      ><el-button type="primary" :loading="busy" @click="saveDraft">{{
        editTarget.configured
          ? editTarget.kind === "update_paragraph"
            ? "保存并提交"
            : editTarget.kind === "delete_document"
              ? "确认删除整篇文档"
              : "确认删除段落"
          : "保存操作草稿"
      }}</el-button></template
    ></el-dialog
  >
  <el-dialog
    align-center
    v-model="documentOpen"
    :title="documentData.document_name || '文档内容'"
    width="850px"
    ><section v-for="p in documentData.records" :key="p.id">
      <h3>{{ p.title || "无标题段落" }}</h3>
      <pre>{{ p.content }}</pre>
      <el-divider /></section
  ></el-dialog>
  <el-dialog
    align-center
    v-model="operationOpen"
    title="操作文本记录"
    width="90%"
    ><p>
      {{ date(operationDetail.created_at) }} · {{ operationDetail.kind }} ·
      {{ stateLabels[operationDetail.state] || operationDetail.state }}
    </p>
    <el-alert
      v-if="operationDetail.error"
      :title="operationDetail.error"
      :closable="false"
    />
    <div class="history-texts">
      <section v-for="field in ['before', 'proposed', 'actual']" :key="field">
        <h3>
          {{
            (
              {
                before: "修改 / 删除前",
                proposed: "拟修改后",
                actual: "源系统最终文本",
              } as Row
            )[field]
          }}
        </h3>
        <template v-if="operationDetail[field]"
          ><h4>{{ operationDetail[field].title }}</h4>
          <pre>{{ operationDetail[field].content }}</pre>
          <template
            v-for="p in operationDetail[field].paragraphs || []"
            :key="p.paragraph_id"
            ><h4>{{ p.title || p.paragraph_id }}</h4>
            <pre>{{ p.content }}</pre>
          </template></template
        >
        <p v-else class="muted">
          {{
            field === "actual"
              ? operationDetail.state === "succeeded" &&
                ["delete_paragraph", "delete_document"].includes(
                  operationDetail.kind,
                )
                ? operationDetail.kind === "delete_document"
                  ? "源文档已删除"
                  : "源段落已删除"
                : "尚未执行或核实"
              : "无（删除操作）"
          }}
        </p>
      </section>
    </div>
    <p class="small muted">
      操作人 ID：{{ operationDetail.user_id }}
    </p></el-dialog
  >
  <RunTimingDialog
    v-model="timingOpen"
    :run-id="timingRun?.id || ''"
    :task-name="timingRun?.config?.task_name || ''"
    :profile="timingProfile"
    :text-profile="timingDetails?.text || null"
    @refresh="action(refreshTiming)"
  />
</template>
