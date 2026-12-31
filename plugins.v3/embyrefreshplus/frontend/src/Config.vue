<template>
  <div class="erp-cfg">
    <div class="erp-cfg-head">
      <div>
        <div class="erp-cfg-title">Emby 精准刷新增强 · 设置</div>
        <div class="erp-cfg-sub">只通知 Emby 扫描新入库目录，避免全库扫描卡顿；带「推荐」标记的为实测最佳默认值</div>
      </div>
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
      <div class="erp-cfg-tabs">
        <button v-for="t in tabs" :key="t.k" class="erp-ctab" :class="{ 'is-on': tab === t.k }" @click="tab = t.k">
          {{ t.label }}
        </button>
      </div>
      <v-btn icon="mdi-close" size="small" variant="text" @click="emit('close')" />
      </div>
    </div>

    <div v-show="tab === 'basic'" class="erp-cfg-panel">
      <div class="erp-tip-bar">
        <v-icon size="16" color="info">mdi-lightbulb-on-outline</v-icon>
        <span>推荐组合：开启插件 + 勾选主力 Emby + 填写 MP 到 Emby 的路径映射（与网盘挂载一致），其余保持默认即可稳态运行。</span>
      </div>
      <v-row dense class="mt-2">
        <v-col cols="12" sm="4">
          <v-switch v-model="form.enabled" label="启用插件" color="primary" density="compact" hide-details />
          <div class="erp-fhint"><span class="erp-rec">推荐：开</span> 整理完成后自动防抖通知 Emby 精准扫描对应目录</div>
        </v-col>
        <v-col cols="12" sm="4">
          <v-switch v-model="form.notify" label="发送异常通知" color="primary" density="compact" hide-details />
          <div class="erp-fhint"><span class="erp-rec">推荐：开</span> 多次重试仍未入库或路径映射失败时发消息提醒</div>
        </v-col>
        <v-col cols="12" sm="4">
          <v-switch v-model="form.refresh_now" label="保存后立即刷新最近一条" color="primary" density="compact" hide-details />
          <div class="erp-fhint"><span class="erp-rec">推荐：关</span> 仅调试验证时临时打开，执行一次后会自动复位</div>
        </v-col>
      </v-row>
      <v-row dense class="mt-3">
        <v-col cols="12">
          <v-select
            v-model="form.servers"
            :items="serverOptions"
            label="目标 Emby 服务器（多选）"
            multiple
            chips
            closable-chips
            variant="outlined"
            density="compact"
            hint="【推荐】仅勾选需要实时追新入库的主力 Emby，避免向备份服发多余请求"
            persistent-hint
          />
        </v-col>
        <v-col cols="12" class="mt-3">
          <v-textarea
            v-model="form.path_mappings"
            label="路径映射（每行一条：MP路径 => Emby路径）"
            rows="4"
            variant="outlined"
            density="compact"
            placeholder="/media => /media
/CloudNAS/115 => /media-115-CD2"
            hint="【必填·最长前缀优先】MP 整理后的目录必须映射为 Emby 容器内可见路径；支持 => 或 -> 分隔"
            persistent-hint
          />
        </v-col>
        <v-col cols="12" class="mt-3">
          <v-textarea
            v-model="form.ignore_patterns"
            label="忽略路径关键字 / 正则（每行一条，可选）"
            rows="2"
            variant="outlined"
            density="compact"
            hint="【推荐留空】如不希望特定目录（如临时目录/成人库）触发 Emby 扫描，可逐行填写关键字"
            persistent-hint
          />
        </v-col>
      </v-row>
    </div>

    <div v-show="tab === 'timing'" class="erp-cfg-panel">
      <div class="erp-tip-bar">
        <v-icon size="16" color="info">mdi-clock-check-outline</v-icon>
        <span>推荐时序：10s 防抖合并 → 最长等 60s → 90s 回查确认 → 失败按 1/5/15 分钟阶梯重试。CD2/115 网盘挂载建议保留 90s 回查，防止挂载延迟漏扫。</span>
      </div>
      <v-row dense class="mt-3">
        <v-col cols="12" sm="6">
          <v-text-field v-model.number="form.delay" type="number" label="防抖合并延迟（秒）" variant="outlined" density="compact" hint="【推荐 10 秒】同剧多集连续整理时合并为一次通知，减少 Emby I/O 抖动" persistent-hint />
        </v-col>
        <v-col cols="12" sm="6">
          <v-text-field v-model.number="form.max_delay" type="number" label="最长等待上限（秒）" variant="outlined" density="compact" hint="【推荐 60 秒】批量整理整季剧集时，达到上限立即发一次扫描" persistent-hint />
        </v-col>
        <v-col cols="12" sm="6" class="mt-3">
          <v-text-field v-model.number="form.verify_delay" type="number" label="入库回查延迟（秒）" variant="outlined" density="compact" hint="【推荐 90 秒】刷新后核验 Emby 是否出现条目，未出现自动入重试队列（0=关闭）" persistent-hint />
        </v-col>
        <v-col cols="12" sm="6" class="mt-3">
          <v-text-field v-model="form.retry_delays" label="失败重试退避（秒）" variant="outlined" density="compact" placeholder="60,300,900" hint="【推荐 60,300,900】依次间隔 1 / 5 / 15 分钟自动重试，应对挂载延迟" persistent-hint />
        </v-col>
        <v-col cols="12" sm="6" class="mt-3">
          <v-text-field v-model.number="form.retention_days" type="number" label="历史记录保留天数" variant="outlined" density="compact" hint="【推荐 7 天】控制详情页事件历史与数据库体积，推荐 7~14 天" persistent-hint />
        </v-col>
      </v-row>
    </div>

    <div v-show="tab === 'external'" class="erp-cfg-panel">
      <div class="erp-tip-bar">
        <v-icon size="16" color="info">mdi-link-variant</v-icon>
        <span>MpTtdLink 联动专用：开启后，MpTtdLink 在网盘转存/洗版/删旧文件后会统一调用本接口精准刷新 Emby，不再各自乱扫。</span>
      </div>
      <v-row dense class="mt-2">
        <v-col cols="12" sm="6">
          <v-switch v-model="form.external_refresh_enabled" label="启用外部批量精准刷新接口" color="primary" density="compact" hide-details />
          <div class="erp-fhint"><span class="erp-rec">推荐：开</span> 允许 MpTtdLink 批量推送 Created / Deleted 精准变更</div>
        </v-col>
        <v-col cols="12" sm="6">
          <v-switch v-model="form.external_item_refresh" label="追加位置目录条目刷新" color="primary" density="compact" hide-details />
          <div class="erp-fhint"><span class="erp-rec">推荐：开（CD2 必开）</span> FUSE 挂载无实时监控事件时，强制扫最深子目录</div>
        </v-col>
        <v-col cols="12" sm="6" class="mt-2">
          <v-switch v-model="form.external_bypass_ignore" label="外部请求跳过忽略规则" color="primary" density="compact" hide-details />
          <div class="erp-fhint"><span class="erp-rec">推荐：关</span> 保持与本地忽略清单口径一致；仅排查漏刷时开启</div>
        </v-col>
        <v-col cols="12" sm="6" class="mt-2">
          <v-text-field v-model.number="form.external_max_updates" type="number" label="单次批量更新上限" variant="outlined" density="compact" hint="【推荐 200 条】防止一次推送过多路径阻塞 Emby，超过自动分批" persistent-hint />
        </v-col>
      </v-row>
    </div>

    <div class="erp-cfg-foot">
      <v-btn variant="text" color="warning" size="small" prepend-icon="mdi-restore" @click="resetRecommended">恢复推荐默认值</v-btn>
      <div class="erp-cfg-foot-right">
        <v-btn variant="outlined" @click="emit('close')">关闭</v-btn>
        <v-btn color="primary" variant="flat" prepend-icon="mdi-content-save-outline" @click="save">保存设置</v-btn>
      </div>
    </div>
  </div>
</template>

<script setup>
import { onMounted, reactive, ref } from 'vue'

const props = defineProps({ initialConfig: { type: Object, default: () => ({}) }, api: { type: Object, default: null } })
const emit = defineEmits(['save', 'close', 'layout'])
emit('layout', { maxWidth: '54rem' })

const tab = ref('basic')
const tabs = [
  { k: 'basic', label: '基础与映射' },
  { k: 'timing', label: '防抖与回查' },
  { k: 'external', label: '外部联动接口' },
]

const recommended = {
  enabled: true,
  notify: true,
  delay: 10,
  max_delay: 60,
  verify_delay: 90,
  retry_delays: '60,300,900',
  retention_days: 7,
  external_refresh_enabled: true,
  external_bypass_ignore: false,
  external_max_updates: 200,
  external_item_refresh: true,
  refresh_now: false,
}

const defaults = {
  enabled: false,
  notify: false,
  servers: [],
  path_mappings: '',
  ignore_patterns: '',
  delay: 10,
  max_delay: 60,
  verify_delay: 90,
  retry_delays: '60,300,900',
  retention_days: 7,
  external_refresh_enabled: true,
  external_bypass_ignore: false,
  external_max_updates: 200,
  external_item_refresh: true,
  refresh_now: false,
  refresh_path: '',
}

const form = reactive({ ...defaults, ...(props.initialConfig || {}) })
const serverOptions = ref(Array.isArray(form.servers) ? [...form.servers] : [])

function resetRecommended() {
  Object.assign(form, recommended)
}

onMounted(async () => {
  if (!props.api) return
  try {
    const res = await props.api.get('plugin/EmbyRefreshPlus/status')
    const avail = res?.data?.available_servers
    if (Array.isArray(avail) && avail.length) {
      serverOptions.value = Array.from(new Set([...avail, ...(form.servers || [])]))
    }
  } catch (_) {}
})

function save() {
  emit('save', { ...form })
}
</script>

<style scoped>
.erp-cfg { display: flex; flex-direction: column; gap: 14px; padding: 20px 24px 22px; box-sizing: border-box; }
.erp-cfg-head {
  display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px;
  padding-bottom: 10px; border-bottom: 1px solid rgba(var(--v-border-color), 0.14);
}
.erp-cfg-title { font-size: 16px; font-weight: 700; }
.erp-cfg-sub { font-size: 12px; opacity: 0.68; margin-top: 2px; }
.erp-cfg-tabs { display: flex; gap: 6px; flex-wrap: wrap; }
.erp-ctab {
  border: 1px solid rgba(var(--v-border-color), 0.16); background: transparent; color: inherit;
  border-radius: 999px; padding: 5px 13px; font-size: 12.5px; font-weight: 500; cursor: pointer;
}
.erp-ctab.is-on { background: rgb(var(--v-theme-primary)); color: #fff; border-color: transparent; }
.erp-cfg-panel {
  padding: 14px 16px; border-radius: 13px;
  background: rgba(var(--v-theme-surface-variant), 0.12);
  border: 1px solid rgba(var(--v-border-color), 0.12);
}
.erp-tip-bar {
  display: flex; align-items: center; gap: 8px; padding: 9px 12px; border-radius: 10px;
  background: rgba(56, 189, 248, 0.1); border: 1px solid rgba(56, 189, 248, 0.24);
  font-size: 12px; line-height: 1.5;
}
.erp-fhint { font-size: 11.5px; opacity: 0.72; margin-top: 2px; padding-left: 4px; line-height: 1.45; }
.erp-rec {
  display: inline-block; font-size: 10.5px; font-weight: 600; padding: 0 6px; border-radius: 999px;
  background: rgba(52, 211, 153, 0.16); color: #34d399; margin-right: 4px;
}
.erp-cfg-foot { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding-top: 6px; flex-wrap: wrap; }
.erp-cfg-foot-right { display: flex; gap: 10px; }
</style>
