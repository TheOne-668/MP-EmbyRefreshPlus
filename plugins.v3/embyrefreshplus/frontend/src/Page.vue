<template>
  <div class="erp-wrap">
    <!-- 顶部玻璃态头部 -->
    <div class="erp-hero">
      <div class="erp-hero-left">
        <div class="erp-title-row">
          <span class="erp-dot" :class="st.enabled ? 'is-on' : 'is-off'"></span>
          <h2 class="erp-title">Emby 精准刷新增强</h2>
          <v-chip size="x-small" variant="tonal" :color="st.enabled ? 'success' : 'warning'" class="font-weight-medium">
            {{ st.enabled ? '运行中' : '已停用' }}
          </v-chip>
          <v-chip size="x-small" variant="outlined" class="erp-ver">v{{ st.version || '1.9.0' }}</v-chip>
        </div>
        <div class="erp-sub">
          服务器：{{ (st.servers || []).join('、') || '未选择 Emby 服务器' }}
          <span v-if="st.external_refresh_enabled" class="erp-badge-ext">外部精准接口已开启</span>
        </div>
      </div>
      <div class="erp-hero-actions">
        <v-btn size="small" variant="tonal" prepend-icon="mdi-sync" :loading="loading" @click="loadStatus">
          刷新状态
        </v-btn>
        <v-btn size="small" color="primary" variant="flat" prepend-icon="mdi-flash-outline" :loading="acting === 'refresh'" @click="triggerRefresh('')">
          立即刷新最近整理
        </v-btn>
      </div>
    </div>

    <v-alert v-if="notice" :type="notice.ok ? 'success' : 'error'" variant="tonal" density="compact" closable class="mb-3 erp-alert" @click:close="notice = null">
      {{ notice.text }}
    </v-alert>

    <!-- 4 格核心 KPI -->
    <div class="erp-kpi-grid">
      <div class="erp-kpi" style="--accent: #38bdf8">
        <div class="erp-kpi-label">近 {{ st.retention_days || 7 }} 天事件</div>
        <div class="erp-kpi-val">{{ st.recent_total ?? 0 }}</div>
        <div class="erp-kpi-sub">展示最近 {{ (st.recent || []).length }} 条明细</div>
      </div>
      <div class="erp-kpi" style="--accent: #34d399">
        <div class="erp-kpi-label">近期成功率</div>
        <div class="erp-kpi-val erp-ok">{{ successRate }}%</div>
        <div class="erp-kpi-sub">成功 {{ okCount }} · 回查 {{ verifyCount }}</div>
      </div>
      <div class="erp-kpi" :style="{ '--accent': (st.retry_queue || 0) > 0 ? '#fb923c' : '#94a3b8' }">
        <div class="erp-kpi-label">重试 / 回查队列</div>
        <div class="erp-kpi-val" :class="{ 'erp-warn': (st.retry_queue || 0) > 0 }">{{ st.retry_queue ?? 0 }}</div>
        <div class="erp-kpi-sub">防抖合并中 {{ st.pending ?? 0 }} 条</div>
      </div>
      <div class="erp-kpi" style="--accent: #a78bfa">
        <div class="erp-kpi-label">精准时序策略</div>
        <div class="erp-kpi-val">{{ st.delay ?? 10 }}s</div>
        <div class="erp-kpi-sub">最长等 {{ st.max_delay ?? 60 }}s · {{ st.verify_delay ?? 90 }}s 回查</div>
      </div>
    </div>

    <!-- 5 阶段可视化流水线 -->
    <div class="erp-card">
      <div class="erp-flow">
        <div v-for="(step, idx) in flowSteps" :key="step.n" class="erp-flow-item">
          <span class="erp-step-num">{{ step.n }}</span>
          <span class="erp-step-txt">{{ step.label }}</span>
          <v-icon v-if="idx < flowSteps.length - 1" size="14" class="erp-step-arrow">mdi-chevron-right</v-icon>
        </div>
      </div>
    </div>

    <!-- 页内手动测映射 & 精准刷新工具条（告别切回设置页） -->
    <div class="erp-card">
      <div class="erp-card-head">
        <span class="erp-card-title"><v-icon size="16" class="mr-1">mdi-map-search-outline</v-icon>页内路径映射诊断与手动刷新</span>
        <span class="erp-card-hint">{{ (st.mappings || []).length }} 条映射规则</span>
      </div>
      <div class="erp-tool-row">
        <v-text-field
          v-model="manualPath"
          density="compact"
          variant="outlined"
          hide-details
          clearable
          placeholder="输入 MP 路径或 Emby 目录（留空默认最近一次整理路径）"
          class="erp-input"
        />
        <v-btn size="small" variant="tonal" color="info" prepend-icon="mdi-routes" :loading="acting === 'test'" @click="testMapping(manualPath)">
          测试映射
        </v-btn>
        <v-btn size="small" variant="flat" color="primary" prepend-icon="mdi-refresh" :loading="acting === 'manual'" @click="triggerRefresh(manualPath)">
          精准刷新
        </v-btn>
      </div>
      <div v-if="mappingResult" class="erp-map-res">
        <v-chip size="x-small" :color="mappingResult.matched ? 'success' : 'warning'" variant="tonal" class="mr-2">
          {{ mappingResult.matched ? '映射命中' : '未命中映射' }}
        </v-chip>
        <span class="erp-mono">{{ mappingResult.text }}</span>
      </div>
    </div>

    <!-- 重试与回查队列（有数据时展示） -->
    <div v-if="(st.queue || []).length" class="erp-card">
      <div class="erp-card-head">
        <span class="erp-card-title"><v-icon size="16" class="mr-1" color="warning">mdi-timer-sand</v-icon>重试 / 回查队列（{{ st.queue.length }}）</span>
      </div>
      <div class="erp-queue-list">
        <div v-for="q in st.queue" :key="q.id || q.path" class="erp-queue-item">
          <div class="erp-queue-info">
            <div class="erp-queue-title">
              <v-chip size="x-small" variant="tonal" color="warning" class="mr-2">{{ q.kind || '等待中' }}</v-chip>
              <span>{{ shortName(q.path) }}</span>
            </div>
            <div class="erp-queue-meta">{{ q.path }} · {{ q.next_in || '' }}</div>
          </div>
          <div class="erp-queue-ops">
            <v-btn size="x-small" variant="tonal" color="primary" @click="queueAction(q.id, 'retry')">立即重试</v-btn>
            <v-btn size="x-small" variant="text" color="error" @click="queueAction(q.id, 'cancel')">取消</v-btn>
          </div>
        </div>
      </div>
    </div>

    <!-- 最近事件（支持实时筛选页签 + 搜索，彻底打破 PageRender 限制） -->
    <div class="erp-card">
      <div class="erp-card-head erp-events-head">
        <div class="erp-tabs">
          <button
            v-for="tab in tabs"
            :key="tab.key"
            class="erp-tab"
            :class="{ 'is-active': activeTab === tab.key }"
            @click="activeTab = tab.key"
          >
            {{ tab.label }} <span class="erp-tab-cnt">{{ tab.count }}</span>
          </button>
        </div>
        <v-text-field
          v-model="keyword"
          density="compact"
          variant="outlined"
          hide-details
          clearable
          prepend-inner-icon="mdi-magnify"
          placeholder="搜索片名 / 路径 / 结果..."
          class="erp-search"
        />
      </div>

      <div v-if="loading && !(st.recent || []).length" class="erp-empty">
        <v-progress-circular indeterminate size="24" width="2" color="primary" />
        <span class="ml-2">正在加载刷新记录...</span>
      </div>
      <div v-else-if="!filteredEvents.length" class="erp-empty">
        当前筛选条件下暂无刷新记录
      </div>
      <div v-else class="erp-event-list">
        <div v-for="(ev, idx) in filteredEvents" :key="idx + (ev.at || '') + (ev.path || '')" class="erp-ev" :class="{ 'is-open': openIdx === idx }">
          <div class="erp-ev-head" @click="openIdx = openIdx === idx ? -1 : idx">
            <v-chip size="x-small" variant="tonal" :color="evColor(ev)" class="erp-ev-chip">{{ evTag(ev) }}</v-chip>
            <div class="erp-ev-main">
              <div class="erp-ev-name" :title="ev.path">{{ shortName(ev.path) }}</div>
              <div class="erp-ev-sub">{{ ev.method || '精准刷新' }} · {{ ev.detail || '完成' }}</div>
            </div>
            <div class="erp-ev-time">{{ ev.at || '' }}</div>
            <v-icon size="16" class="erp-ev-chevron">{{ openIdx === idx ? 'mdi-chevron-up' : 'mdi-chevron-down' }}</v-icon>
          </div>
          <div v-if="openIdx === idx" class="erp-ev-body">
            <div class="erp-kv"><span>MP 路径</span><code class="erp-mono">{{ ev.path || '-' }}</code></div>
            <div v-if="ev.mapped" class="erp-kv"><span>Emby 目录</span><code class="erp-mono">{{ ev.mapped }}</code></div>
            <div v-if="ev.detail" class="erp-kv"><span>回执详情</span><span>{{ ev.detail }}</span></div>
            <div class="erp-ev-ops">
              <v-btn size="x-small" variant="flat" color="primary" prepend-icon="mdi-refresh" @click.stop="triggerRefresh(ev.path)">重刷此目录</v-btn>
              <v-btn size="x-small" variant="tonal" prepend-icon="mdi-routes" @click.stop="testMapping(ev.path)">测试此路径映射</v-btn>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'

const props = defineProps({ api: { type: Object, required: true } })

const loading = ref(false)
const acting = ref('')
const notice = ref(null)
const st = ref({})
const activeTab = ref('all')
const keyword = ref('')
const manualPath = ref('')
const mappingResult = ref(null)
const openIdx = ref(-1)

const eventKind = (item) => {
  const method = String(item?.method || '')
  if (method.includes('回查')) return 'verify'
  if (!item?.ok || method.includes('异常') || method.includes('未匹配')) return 'retry'
  return 'ok'
}

const evColor = (item) => {
  const k = eventKind(item)
  if (k === 'ok') return 'success'
  if (k === 'verify') return item?.ok ? 'info' : 'warning'
  return 'error'
}

const evTag = (item) => {
  const k = eventKind(item)
  if (k === 'ok') return '成功'
  return String(item?.method || (k === 'verify' ? '回查' : '异常'))
}

const shortName = (p) => {
  const s = String(p || '').replace(/\/+$/, '')
  if (!s) return '刷新事件'
  const parts = s.split('/').filter(Boolean)
  const last = parts[parts.length - 1] || s
  if (/^season\s*\d+/i.test(last) && parts.length >= 2) {
    return `${parts[parts.length - 2]} / ${last}`
  }
  return last
}

const okCount = computed(() => (st.value.recent || []).filter((x) => x.ok).length)
const verifyCount = computed(() => (st.value.recent || []).filter((x) => eventKind(x) === 'verify').length)
const retryCount = computed(() => (st.value.recent || []).filter((x) => eventKind(x) === 'retry').length)
const successRate = computed(() => {
  const arr = st.value.recent || []
  if (!arr.length) return 100
  return Math.round((okCount.value * 100) / arr.length)
})

const flowSteps = computed(() => [
  { n: 1, label: 'MP 整理完成' },
  { n: 2, label: `防抖合并 ${st.value.delay ?? 10}s` },
  { n: 3, label: '路径映射' },
  { n: 4, label: 'Emby 精准扫目录' },
  { n: 5, label: `${st.value.verify_delay ?? 90}s 回查确认` },
])

const tabs = computed(() => [
  { key: 'all', label: '全部', count: (st.value.recent || []).length },
  { key: 'ok', label: '成功', count: (st.value.recent || []).filter((x) => eventKind(x) === 'ok').length },
  { key: 'verify', label: '回查', count: verifyCount.value },
  { key: 'retry', label: '异常/重试', count: retryCount.value },
])

const filteredEvents = computed(() => {
  const kw = String(keyword.value || '').trim().toLowerCase()
  return (st.value.recent || []).filter((ev) => {
    if (activeTab.value !== 'all' && eventKind(ev) !== activeTab.value) return false
    if (!kw) return true
    const hay = `${ev.path || ''} ${ev.mapped || ''} ${ev.method || ''} ${ev.detail || ''}`.toLowerCase()
    return hay.includes(kw)
  })
})

async function loadStatus() {
  loading.value = true
  try {
    const res = await props.api.get('plugin/EmbyRefreshPlus/status')
    if (res?.success && res?.data) {
      st.value = res.data
    }
  } catch (e) {
    notice.value = { ok: false, text: `读取状态失败：${e?.message || e}` }
  } finally {
    loading.value = false
  }
}

async function triggerRefresh(path) {
  acting.value = path ? 'manual' : 'refresh'
  try {
    const res = await props.api.post('plugin/EmbyRefreshPlus/refresh', { path: path || '' })
    notice.value = { ok: !!res?.success, text: res?.message || (res?.success ? '已提交 Emby 精准刷新' : '刷新失败') }
    await loadStatus()
  } catch (e) {
    notice.value = { ok: false, text: `触发刷新失败：${e?.message || e}` }
  } finally {
    acting.value = ''
  }
}

async function testMapping(path) {
  const target = String(path || '').trim() || String(st.value.recent?.[0]?.path || '')
  if (!target) {
    notice.value = { ok: false, text: '请先输入要测试的路径' }
    return
  }
  acting.value = 'test'
  try {
    const res = await props.api.post('plugin/EmbyRefreshPlus/test_mapping', { path: target })
    const d = res?.data || {}
    const mapped = d.mapped || d.emby_path || ''
    mappingResult.value = {
      matched: !!mapped,
      text: mapped ? `${target}  →  ${mapped}` : (res?.message || `未命中任何路径映射规则（${target}）`),
    }
  } catch (e) {
    mappingResult.value = { matched: false, text: `测试失败：${e?.message || e}` }
  } finally {
    acting.value = ''
  }
}

async function queueAction(id, action) {
  try {
    const res = await props.api.post('plugin/EmbyRefreshPlus/queue_action', { id, action })
    notice.value = { ok: !!res?.success, text: res?.message || '已执行队列操作' }
    await loadStatus()
  } catch (e) {
    notice.value = { ok: false, text: `操作失败：${e?.message || e}` }
  }
}

onMounted(loadStatus)
</script>

<style scoped>
.erp-wrap { display: flex; flex-direction: column; gap: 14px; padding: 6px 2px 18px; }
.erp-hero {
  display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px;
  padding: 16px 18px; border-radius: 14px;
  background: rgba(var(--v-theme-surface-variant), 0.16);
  border: 1px solid rgba(var(--v-border-color), 0.14);
}
.erp-title-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.erp-title { font-size: 17px; font-weight: 700; margin: 0; letter-spacing: -0.01em; }
.erp-dot { width: 9px; height: 9px; border-radius: 50%; flex-shrink: 0; }
.erp-dot.is-on { background: #34d399; box-shadow: 0 0 8px rgba(52, 211, 153, 0.7); }
.erp-dot.is-off { background: #f59e0b; }
.erp-ver { opacity: 0.75; }
.erp-sub { margin-top: 5px; font-size: 12.5px; opacity: 0.76; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.erp-badge-ext {
  font-size: 11px; padding: 1px 8px; border-radius: 999px;
  background: rgba(56, 189, 248, 0.15); color: #38bdf8; border: 1px solid rgba(56, 189, 248, 0.3);
}
.erp-hero-actions { display: flex; gap: 8px; flex-wrap: wrap; }

.erp-kpi-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
.erp-kpi {
  position: relative; padding: 14px 16px; border-radius: 13px; overflow: hidden;
  background: rgba(var(--v-theme-surface-variant), 0.14);
  border: 1px solid rgba(var(--v-border-color), 0.12);
  border-top: 2px solid var(--accent, #38bdf8);
  transition: transform 0.16s ease, border-color 0.16s ease;
}
.erp-kpi:hover { transform: translateY(-1px); border-color: rgba(var(--v-border-color), 0.24); }
.erp-kpi-label { font-size: 12px; opacity: 0.72; font-weight: 500; }
.erp-kpi-val { font-size: 24px; font-weight: 700; margin-top: 4px; font-variant-numeric: tabular-nums; line-height: 1.2; }
.erp-kpi-sub { font-size: 11.5px; opacity: 0.65; margin-top: 5px; }
.erp-ok { color: #34d399; }
.erp-warn { color: #fb923c; }

.erp-card {
  padding: 14px 16px; border-radius: 14px;
  background: rgba(var(--v-theme-surface-variant), 0.12);
  border: 1px solid rgba(var(--v-border-color), 0.12);
}
.erp-card-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 12px; flex-wrap: wrap; }
.erp-card-title { font-size: 13.5px; font-weight: 600; display: inline-flex; align-items: center; }
.erp-card-hint { font-size: 12px; opacity: 0.65; }

.erp-flow { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
.erp-flow-item { display: inline-flex; align-items: center; gap: 6px; }
.erp-step-num {
  width: 20px; height: 20px; border-radius: 999px; font-size: 11px; font-weight: 700;
  display: inline-flex; align-items: center; justify-content: center;
  background: rgba(56, 189, 248, 0.18); color: #38bdf8;
}
.erp-step-txt { font-size: 12.5px; font-weight: 500; opacity: 0.9; }
.erp-step-arrow { opacity: 0.45; margin-left: 2px; }

.erp-tool-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.erp-input { flex: 1 1 280px; }
.erp-map-res {
  margin-top: 10px; padding: 9px 12px; border-radius: 10px; font-size: 12.5px;
  background: rgba(var(--v-theme-surface-variant), 0.22); word-break: break-all;
}
.erp-mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; word-break: break-all; }

.erp-queue-list { display: flex; flex-direction: column; gap: 8px; }
.erp-queue-item {
  display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
  padding: 10px 12px; border-radius: 10px; background: rgba(var(--v-theme-surface-variant), 0.18);
}
.erp-queue-title { font-size: 13px; font-weight: 600; }
.erp-queue-meta { font-size: 11.5px; opacity: 0.68; margin-top: 3px; word-break: break-all; }
.erp-queue-ops { display: flex; gap: 6px; }

.erp-events-head { gap: 10px; }
.erp-tabs { display: flex; gap: 6px; flex-wrap: wrap; }
.erp-tab {
  border: 1px solid rgba(var(--v-border-color), 0.16); background: transparent; color: inherit;
  border-radius: 999px; padding: 4px 12px; font-size: 12.5px; font-weight: 500; cursor: pointer;
  display: inline-flex; align-items: center; gap: 5px; transition: all 0.15s ease;
}
.erp-tab.is-active {
  background: rgb(var(--v-theme-primary)); color: #fff; border-color: transparent;
}
.erp-tab-cnt { font-size: 11px; opacity: 0.8; font-variant-numeric: tabular-nums; }
.erp-search { max-width: 260px; min-width: 180px; }

.erp-empty {
  padding: 28px 12px; text-align: center; font-size: 13px; opacity: 0.65;
  display: flex; align-items: center; justify-content: center;
}
.erp-event-list { display: flex; flex-direction: column; gap: 8px; }
.erp-ev {
  border-radius: 11px; border: 1px solid rgba(var(--v-border-color), 0.12);
  background: rgba(var(--v-theme-surface-variant), 0.1); overflow: hidden;
  transition: border-color 0.15s ease;
}
.erp-ev:hover, .erp-ev.is-open { border-color: rgba(var(--v-border-color), 0.25); }
.erp-ev-head {
  display: flex; align-items: center; gap: 10px; padding: 10px 12px; cursor: pointer;
}
.erp-ev-chip { flex-shrink: 0; font-weight: 600; }
.erp-ev-main { flex: 1 1 auto; min-width: 0; }
.erp-ev-name { font-size: 13.5px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.erp-ev-sub { font-size: 11.5px; opacity: 0.68; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-top: 2px; }
.erp-ev-time { font-size: 11.5px; opacity: 0.62; flex-shrink: 0; font-variant-numeric: tabular-nums; }
.erp-ev-chevron { opacity: 0.55; flex-shrink: 0; }
.erp-ev-body {
  padding: 10px 14px 12px; border-top: 1px solid rgba(var(--v-border-color), 0.1);
  background: rgba(var(--v-theme-surface-variant), 0.14); display: flex; flex-direction: column; gap: 6px;
}
.erp-kv { display: flex; gap: 10px; font-size: 12.5px; align-items: baseline; }
.erp-kv > span:first-child { width: 70px; flex-shrink: 0; opacity: 0.65; }
.erp-ev-ops { display: flex; gap: 8px; margin-top: 6px; flex-wrap: wrap; }

@media (max-width: 768px) {
  .erp-kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .erp-search { max-width: 100%; width: 100%; }
  .erp-ev-time { display: none; }
}
</style>
