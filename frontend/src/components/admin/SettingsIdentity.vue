<script setup lang="ts">
import { onActivated, onBeforeUnmount, onDeactivated, onMounted, ref, shallowRef } from 'vue'
import { ElMessage } from 'element-plus'
import { request, notifyError } from '../../api/client'
import { usePolling } from '../../composables/usePolling'
import { useSessionStore } from '../../stores/session'
import { date } from '../../utils/format'

interface PlatformCert {certificate:{id:string;aic:string;generation:number;issuer:string;expires_at:string}|null;renewal:{state?:string;updated_at?:string}}
const cert=ref<PlatformCert|null>(null), certError=ref(''), certBusy=ref(false)
const certStates:Record<string,string>={queued:'已排队',running:'正在续签',done:'新证书已核验',changed:'证书已更换',unconfirmed:'续签结果待核对，请先刷新证书详情'}
interface Registration {enabled:boolean;phase:string;registration_id?:string;aic?:string;aip?:{endpoint?:string;serving?:boolean};updated_at?:string;message?:string;reason?:string;personal_registration_mode?:string}
const session=useSessionStore(), registration=ref<Registration|null>(null), registrationError=ref(''), checking=ref(false)
const phases:Record<string,string>={initial:'尚未提交',pending_review:'等待 Registry 人工审核',approved:'审核通过，正在签发证书',active:'身份与证书就绪',blocked:'流程受阻',rejected:'申请被拒绝'}
const urls = {
  registry_url: 'Registry 注册中心 URL',
  certificate_authority_url: 'CA 证书颁发机构 URL',
  registry_entity_mtls_url: '实体注册 mTLS URL（可选）',
  public_url: '系统对外访问 URL'
}
type IdentitySettings = Record<keyof typeof urls | 'web_app_url_template', string>
type AipMode = 'ip_port' | 'domain' | 'dual'
interface AipRuntime { aip_mode: AipMode; aip_domain_port: number; aip_domain_public_port: number }
interface SettingsResponse extends AipRuntime {
  settings: Partial<IdentitySettings>
  environment?: { registration_mode?: string }
  mode?: string
}
const aipLabels: Record<AipMode, string> = { ip_port: '仅模板（IP+端口）', domain: '域名访问', dual: '双模并行' }
const settings = ref(editableSettings({}))
const aip = shallowRef<AipRuntime | null>(null)
const mode=ref(''), busy=ref(false), active=ref(true)

function editableSettings(values: Partial<IdentitySettings>): IdentitySettings {
  return {
    registry_url: values.registry_url ?? '',
    certificate_authority_url: values.certificate_authority_url ?? '',
    registry_entity_mtls_url: values.registry_entity_mtls_url ?? '',
    public_url: values.public_url ?? '',
    web_app_url_template: values.web_app_url_template ?? ''
  }
}
let disposed=false
const renewing=()=>['queued','running'].includes(cert.value?.renewal?.state || '')

async function reg(manual=false, signal?: AbortSignal){
  if(!session.user?.is_root||checking.value)return
  checking.value=true
  try {
    const value=await request<Registration>('/admin/system/registration'+(manual?'/refresh':''),manual?'POST':'GET', undefined, signal)
    if(!disposed && !signal?.aborted){registration.value=value;registrationError.value=''}
  }catch(e){if(!disposed && !signal?.aborted)registrationError.value=e instanceof Error?e.message:'注册状态读取失败'}finally{checking.value=false}
}
async function certificate(renew=false, signal?: AbortSignal){
  if(certBusy.value)return
  certBusy.value=true
  try{
    if(renew && cert.value?.certificate){
      await request('/admin/system/certificate/'+encodeURIComponent(cert.value.certificate.id)+'/renew','POST')
    }
    const value=await request<PlatformCert>('/admin/system/certificate','GET',undefined,signal)
    if(!disposed && !signal?.aborted){cert.value=value;certError.value=''}
  }catch(e){if(!disposed && !signal?.aborted)certError.value=e instanceof Error?e.message:'平台证书操作失败'}
  finally{if(!disposed)certBusy.value=false}
}
async function loadSettings(){
  try{
    const data = await request<SettingsResponse>('/admin/settings')
    if(disposed)return
    settings.value = editableSettings(data.settings)
    aip.value = data.aip_mode ? {
      aip_mode: data.aip_mode,
      aip_domain_port: data.aip_domain_port,
      aip_domain_public_port: data.aip_domain_public_port
    } : null
    mode.value=data.environment?.registration_mode||data.mode||'未配置'
  }catch(e){if(!disposed)notifyError(e)}
}
async function save(){
  if(busy.value || !mode.value)return
  busy.value=true
  try{
    const saved = await request<IdentitySettings>('/admin/settings','PUT',editableSettings(settings.value))
    if(!disposed){
      settings.value = editableSettings(saved)
      ElMessage.success('配置已保存')
    }
  }catch(e){if(!disposed)notifyError(e)}finally{busy.value=false}
}
onMounted(loadSettings)
onActivated(()=>{active.value=true})
onDeactivated(()=>{active.value=false})
usePolling(async signal => {
  await Promise.all([
    reg(false, signal),
    !cert.value || renewing() ? certificate(false, signal) : undefined,
  ])
}, () => 5000, { enabled: () => active.value && (!!session.user?.is_root || !cert.value || renewing()) })
onBeforeUnmount(() => { disposed = true })
</script>

<template>
  <div>
    <section v-if="session.user?.is_root" class="card"><div class="cardhead"><h2>管理系统与个人实体注册</h2><button class="button small" :disabled="checking" @click="reg(true)">立即检查</button></div>
      <p class="sub">注册审核每小时检查一次，正式证书每 30 分钟检查一次。管理系统提供协议端点，个人分身独立维护身份与证书。</p>
      <p v-if="registrationError" class="notice error" role="alert">{{ registrationError }}</p>
      <div v-if="registration" role="status">
        <section>
          <h3>管理系统服务</h3>
          <dl class="kv"><dt>自动注册</dt><dd>{{ registration.enabled?'已启用':'未启用' }}</dd><dt>注册阶段</dt><dd>{{ phases[registration.phase] || registration.phase }}</dd>
            <dt>注册记录</dt><dd>{{ registration.registration_id || '尚未取得' }}</dd><dt>系统 AIC</dt><dd>{{ registration.aic || '由 Registry 分配' }}</dd>
            <dt>管理平台端点</dt><dd>{{ registration.aip?.endpoint || '尚未配置' }}</dd><dt>AIP 接入</dt><dd>{{ registration.aip?.serving?'正在监听':'尚未接入' }}</dd>
            <dt>最近检查</dt><dd>{{ registration.updated_at?date(registration.updated_at):'尚未运行' }}</dd></dl>
          <p v-if="registration.message" class="sub">{{ registration.message }}</p><p v-if="registration.reason" class="notice">审核原因：{{ registration.reason }}</p>
        </section>
        <p class="sub">{{ registration.personal_registration_mode==='acps-direct'?'个人实体由本人填写技能，平台审核后提交 Registry，审核通过后签发证书。':'当前使用 Demo 注册器。' }}</p>
        <a class="button small" href="/api/system/acs" target="_blank" rel="noopener">管理系统 ACS</a>
      </div>
    </section>
    <section class="card"><div class="cardhead"><h2>注册与证书服务</h2><span class="tag">{{ mode }}</span></div>
      <p class="notice">此处 URL 用于业务设置。正式 ATR 身份配置由服务器管理。</p>
      <form @submit.prevent="save">
        <div class="formgrid">
          <label v-for="(label,key) in urls" :key="key" class="field">{{ label }}<input placeholder=" " class="form-control" v-model="settings[key]" type="url" maxlength="500"></label>
          <div class="field wide">
            <label for="web-app-root-domain">根域名</label>
            <div class="root-domain-control">
              <input id="web-app-root-domain" class="form-control" v-model.trim="settings.web_app_url_template"
                placeholder="avatars.example.org" maxlength="251" autocomplete="off" autocapitalize="none" :spellcheck="false"
                aria-describedby="web-app-template-hint">
              <div v-if="aip" class="domain-mode-capsule" data-locked="true" role="radiogroup"
                aria-label="AIP 运行模式（只读）" aria-describedby="web-app-template-hint">
                <button type="button" class="domain-mode-option" role="radio" :aria-checked="aip.aip_mode === 'ip_port'" disabled>仅模板</button>
                <button type="button" class="domain-mode-option" role="radio" :aria-checked="aip.aip_mode !== 'ip_port'" disabled>域名访问</button>
              </div>
              <span v-if="aip?.aip_mode === 'dual'" class="tag">双模并行</span>
            </div>
            <small id="web-app-template-hint">
              根域名是个人分身 Web App URL 与域名型 AIP 端点的共同后缀。例如，前缀 alice 对应 alice.avatars.example.org。
              <template v-if="aip">
                当前运行模式为 {{ aipLabels[aip.aip_mode] }}。
                <template v-if="aip.aip_mode !== 'ip_port'">共享监听端口 {{ aip.aip_domain_port }}，对外端口 {{ aip.aip_domain_public_port }}。</template>
              </template>
              调整模式需修改服务器 .env 中的 AVATAR_AIP_MODE 并重启服务。
            </small>
          </div>
        </div>
        <button class="button primary" :disabled="busy || !mode">保存配置</button>
      </form>
    </section>
    <section class="card">
      <div class="cardhead"><h2>平台证书</h2><div>
        <button class="button small" :disabled="certBusy" @click="certificate()">刷新状态</button>
        <button class="button small" :disabled="certBusy || !cert?.certificate || renewing()" @click="certificate(true)">立即续签</button>
      </div></div>
      <p v-if="certError" class="notice error" role="alert">{{ certError }}</p>
      <dl v-if="cert?.certificate" class="kv">
        <dt>系统 AIC</dt><dd>{{ cert.certificate.aic }}</dd><dt>签发者</dt><dd>{{ cert.certificate.issuer }}</dd>
        <dt>客户端指纹</dt><dd>{{ cert.certificate.id }}</dd><dt>证书代次</dt><dd>{{ cert.certificate.generation }}</dd>
        <dt>最早到期时间</dt><dd>{{ date(cert.certificate.expires_at) }}</dd>
      </dl><p v-else-if="cert" class="sub">暂无可核验的平台证书。</p>
      <p v-if="cert?.renewal?.state" class="sub" role="status">{{ certStates[cert.renewal.state] }} · {{ date(cert.renewal.updated_at || '') }}</p>
    </section>
  </div>
</template>

<style scoped>
.root-domain-control {
  display: flex;
  align-items: center;
  gap: 0.75rem;
  flex-wrap: wrap;
}
.root-domain-control .form-control {
  flex: 1 1 16rem;
  min-width: 0;
}
.root-domain-control .form-control:focus-visible {
  outline: 2px solid var(--accent);
}
.domain-mode-capsule {
  display: inline-flex;
  flex: 0 0 auto;
  align-items: center;
  padding: 3px;
  gap: 2px;
  border-radius: 999px;
  background: var(--surface-alt);
  border: 1px solid var(--border);
}
.domain-mode-option:disabled {
  border: 0;
  border-radius: 999px;
  padding: 0.4375rem 0.875rem;
  font-family: inherit;
  font-size: var(--type-control);
  line-height: 1.25;
  color: var(--text-secondary);
  background: transparent;
  cursor: not-allowed;
  opacity: 1;
}
.domain-mode-option[aria-checked="true"]:disabled {
  background: var(--accent);
  color: var(--on-accent);
  font-weight: 500;
  box-shadow: 0 1px 3px color-mix(in srgb, var(--shadow-color) 18%, transparent);
}
</style>
