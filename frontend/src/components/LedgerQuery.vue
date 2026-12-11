<template>
  <section class="query-panel" aria-label="账本助手">
    <div class="section-head"><h2>账本助手</h2><button v-if="context && !draft" class="text-button" :disabled="busy" @click="reset">新对话</button></div>
    <form class="query-row" @submit.prevent="ask">
      <input v-model.trim="question" :disabled="busy" maxlength="1000" placeholder="记一笔礼金，或比较两个月的支出" aria-label="账本助手问题" />
      <button class="primary-btn" :disabled="busy || !enabled || !question">{{ busy ? '处理中…' : '发送' }}</button>
    </form>
    <p v-if="!enabled" class="query-helper">添加支持工具调用的默认 API Key 后可使用助手。</p>
    <p v-if="error" class="error-text" role="alert">{{ error }}</p>
    <p v-if="draftError" class="error-text" role="alert">{{ draftError }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <div v-if="answer" class="ledger-answer">
      <p class="query-answer-text">{{ answer.summary }}</p>
      <p v-if="answer.agents" class="query-helper">由{{ answer.agents.map(a => agentNames[a]).join(' → ') }}处理<template v-if="answer.number_check === 'revised'"> · 金额已按账单核对</template></p>
      <details v-if="answer.steps.length"><summary>执行步骤 · {{ answer.steps.length }}</summary>
        <ol><li v-for="(step, i) in answer.steps" :key="i"><template v-if="step.agent">{{ agentNames[step.agent] }} · </template>{{ toolNames[step.tool] || '未知工具' }} · {{ step.status === 'ok' ? '完成' : '参数待修正' }}</li></ol>
      </details>
      <template v-if="answer.query">
        <p>匹配 {{ answer.query.matched_count }} 笔 · 收入 {{ money(answer.query.income) }} · 支出 {{ money(answer.query.expense) }} · 结余 {{ money(answer.query.balance) }}</p>
        <ul class="record-list compact-list"><li v-for="row in answer.query.records" :key="row.id"><span>{{ row.counterparty || row.category }} {{ row.event }}</span><b>{{ money(row.amount) }}</b><small>{{ formatDateTime(row.createdAt) }} {{ row.note }}</small></li></ul>
        <p v-if="answer.query.truncated">仅显示 {{ answer.query.records.length }} 笔明细，统计包含全部匹配账单。</p>
      </template>
      <template v-if="answer.comparison">
        <p>基期 {{ period(answer.comparison.baseline) }} · 本期 {{ period(answer.comparison.current) }}</p>
        <p v-if="answer.comparison.exclude_id">已临时排除选中的一笔账单。</p>
        <table><thead><tr><th>支出分类</th><th>基期</th><th>本期</th><th>变化</th></tr></thead>
          <tbody><tr v-for="row in answer.comparison.categories" :key="row.category"><th>{{ row.category }}</th><td>{{ cents(row.baseline_cents) }}</td><td>{{ cents(row.current_cents) }}</td><td>{{ cents(row.delta_cents) }}</td></tr></tbody>
          <tfoot><tr><th>合计</th><td>{{ cents(answer.comparison.baseline_cents) }}</td><td>{{ cents(answer.comparison.current_cents) }}</td><td>{{ cents(answer.comparison.delta_cents) }}</td></tr></tfoot>
        </table>
      </template>
      <p v-if="answer.projection">已入账{{ answer.projection.type === 'income' ? '收入' : '支出' }} {{ cents(answer.projection.booked_cents) }} · 含草稿预计 {{ cents(answer.projection.projected_cents) }}</p>
    </div>
    <div v-if="draft" class="ledger-answer">
      <strong>待确认{{ draft.type === 'expense' ? '支出' : '收入' }} · {{ money(draft.amount) }}</strong>
      <p>{{ draft.createdAt.slice(0, 10) }} · {{ draft.category }} {{ draft.counterparty }} {{ draft.event }} {{ draft.note }}</p>
      <button class="primary-btn" :disabled="busy" @click="confirmDraft">确认记账</button>
      <button class="text-button" :disabled="busy" @click="reset">放弃草稿并结束对话</button>
    </div>
  </section>
</template>

<script setup>
import { onUnmounted, ref, watch } from "vue";
import { api, currentUser } from "../services/api";
import { deleteDraft, draftError, readDraft, saveDraft } from "../services/drafts";
import { formatDateTime } from "../services/storage";

const props = defineProps({ enabled: Boolean, ledgerVersion: { type: String, default: "" } });
const emit = defineEmits(["saved"]);
const answer = defineModel({ default: null });
const slot = "ledger-assistant", owner = currentUser.value?.id;
const restored = readDraft(slot)?.data;
const context = ref(restored?.context || null), draft = ref(restored?.draft || null);
const question = ref(""), busy = ref(false), error = ref(""), notice = ref("");
const toolNames = { draft_entry: "记账草稿", query_ledger: "查账", compare_spending: "分类对比" };
const agentNames = { record: "记账 Agent", analyst: "分析 Agent" };
const money = value => '¥' + Number(value).toFixed(2);
const cents = value => money(value / 100);
const period = value => value.start + " 至 " + value.end;
let controller;

function reset() {
  context.value = null;
  draft.value = null;
  answer.value = null;
  error.value = notice.value = "";
  deleteDraft(slot, owner);
}
watch(() => props.ledgerVersion, () => { answer.value = null; controller?.abort(); });
watch(() => readDraft(slot), item => {
  if (item) { context.value = item.data.context; draft.value = item.data.draft; }
  else if (draft.value) { draft.value = null; context.value = null; answer.value = null; }
});
onUnmounted(() => controller?.abort());

async function ask() {
  if (busy.value || !question.value || !props.enabled) return;
  busy.value = true;
  error.value = notice.value = "";
  controller = new AbortController();
  const timeout = setTimeout(() => controller?.abort(), 70000);
  try {
    const result = await api("/api/agent/chat", { method: "POST", signal: controller.signal,
      body: { question: question.value, context: context.value } });
    if (controller.signal.aborted || owner !== currentUser.value?.id) return;
    answer.value = result;
    context.value = result.context;
    draft.value = result.draft;
    if (draft.value) {
      saveDraft(slot, { draft: draft.value, context: context.value }, { kind: "ai", title: "账本助手 · " + draft.value.category, path: "/" }, owner);
    } else deleteDraft(slot, owner);
    question.value = "";
  } catch (err) { if (!controller.signal.aborted) error.value = err.message; else error.value = "请求已中断，请重试。"; }
  finally { clearTimeout(timeout); busy.value = false; controller = null; }
}

async function confirmDraft() {
  if (busy.value || !draft.value) return;
  busy.value = true;
  error.value = "";
  try {
    await api("/api/ledger", { method: "POST", body: [draft.value] });
    if (owner !== currentUser.value?.id) return;
    draft.value = null;
    answer.value = null;
    deleteDraft(slot, owner);
    notice.value = "已确认记账。";
    emit("saved");
  } catch (err) { error.value = err.message; }
  finally { busy.value = false; }
}
</script>

<style scoped>
.query-helper, details { color: var(--muted); font-size: .85rem; }
table { width: 100%; font-size: .85rem; border-collapse: collapse; }
th, td { text-align: right; padding: .4rem .15rem; }
th:first-child { text-align: left; }
.query-answer-text { white-space: pre-wrap; }
</style>
