import { reactive } from 'vue'
import { ElMessageBox } from 'element-plus'
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter, routerKey } from 'vue-router'
import ProfileDialog from '../src/components/admin/ProfileDialog.vue'
import AdminOverview from '../src/views/AdminOverview.vue'
import RecordPagination from '../src/components/RecordPagination.vue'
import OperationsPanel from '../src/components/admin/OperationsPanel.vue'
import ReviewsPanel from '../src/components/admin/ReviewsPanel.vue'
import SettingsPanel from '../src/components/admin/SettingsPanel.vue'
import MigrationPanel from '../src/components/admin/MigrationPanel.vue'

const {request,notifyError}=vi.hoisted(()=>({request:vi.fn(),notifyError:vi.fn()}))
vi.mock('../src/api/client',()=>({request,notifyError}))
const session = reactive({ user: { is_root: true } })
vi.mock('../src/stores/session',()=>({useSessionStore:()=>session}))
const accepted = 'confirm' as Awaited<ReturnType<typeof ElMessageBox.confirm>>
afterEach(()=>{vi.restoreAllMocks();request.mockReset();notifyError.mockReset()})

async function mountSettings(tab: string) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/admin/settings', component: SettingsPanel }] })
  await router.push({ path: '/admin/settings', query: { tab } })
  return mount(SettingsPanel, { global: { plugins: [router] } })
}

it('shows the server-selected AIP mode and submits only editable identity fields',async()=>{
  const settings = {
    registry_url: 'https://registry.example.org', certificate_authority_url: '',
    registry_entity_mtls_url: '', public_url: '', web_app_url_template: 'avatars.example.org'
  }
  request.mockImplementation(async (path: string, method?: string, body?: unknown) => {
    if (path === '/admin/settings') return method === 'PUT' ? body : {
      settings: {...settings, aip_mode: 'ip_port'}, mode: 'acps-direct',
      aip_mode: 'dual', aip_domain_port: 10443, aip_domain_public_port: 443
    }
    if (path.endsWith('/registration')) return {enabled: false, phase: 'initial'}
    return {certificate: null, renewal: {}}
  })
  const wrapper = await mountSettings('identity')
  await flushPromises()
  try {
    const input = wrapper.get<HTMLInputElement>('#web-app-root-domain')
    expect(wrapper.get('label[for=web-app-root-domain]').text()).toBe('根域名')
    expect(input.element.value).toBe(settings.web_app_url_template)
    const modes = wrapper.get('[role=radiogroup][data-locked=true]').findAll('button[role=radio]')
    expect(modes.map(mode => [mode.text(), mode.attributes('aria-checked'), mode.attributes('disabled') !== undefined]))
      .toEqual([['仅模板','false',true],['域名访问','true',true]])
    await modes[0]!.trigger('click')
    expect(wrapper.get('#web-app-template-hint').text()).toContain('双模并行')
    expect(wrapper.get('#web-app-template-hint').text()).toContain('AVATAR_AIP_MODE')
    await input.setValue('example.org')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(request).toHaveBeenCalledWith('/admin/settings','PUT',{...settings, web_app_url_template: 'example.org'})
  } finally {
    wrapper.unmount()
  }
})

it.each([
  ['ip_port','IP+端口',true,false],
  ['domain','域名共享端口',false,true],
  ['dual','双模并行',true,true]
])('shows the matching %s listeners and counters in the entry card',async(aip_mode,label,fixed,shared)=>{
  request.mockResolvedValue({
    items: [], total: 0, offset: 0, mode: 'acps-direct', entity_registration_enabled: true,
    entity_port_pool: {
      aip_mode, domain: 'avatars.example.org', domain_port: 10443, domain_public_port: 443,
      host: '192.0.2.10', start: 10001, end: 10442, allocated: 4, registered: 3, online: 2
    }
  })
  const wrapper = mount(OperationsPanel,{props:{page:'agents'}})
  await flushPromises()
  const card = wrapper.get('.info-card').text()
  expect(card).toContain('个人分身通信入口')
  expect(card).toContain(label)
  expect(card).toContain('avatars.example.org')
  if (fixed) expect(card).toContain('10001–10442')
  else expect(card).not.toContain('192.0.2.10')
  if (shared) expect(card).toContain('10443')
  else expect(card).not.toContain('10443')
  expect(card).toContain('已分配 4')
  expect(card).toContain('正式身份 3')
  expect(card).toContain('在线监听 2')
  wrapper.unmount()
})

it('reports each health result once, including a stale list and an unsuccessful probe',async()=>{
  const agent={user_id:'u',username:'alice',aic:'real',identity_status:'active',certificate:{id:'cert'},profile:{}}
  const results=[{message:'探测成功'},{ok:false,message:'探测未通过'},new Error('无法连接')]
  request.mockImplementation(async(path:string)=>{
    if(path.endsWith('/health')){const next=results.shift();if(next instanceof Error)throw next;return next}
    return {entity_registration_enabled:true,items:[agent],total:1,offset:0}
  })
  const wrapper=mount(OperationsPanel,{props:{page:'agents'}});await flushPromises()
  const row=wrapper.get('tbody tr'), health=row.findAll('button').find(button=>button.text()==='Health 检查')!
  for(const message of ['探测成功','探测未通过']){
    await health.trigger('click');await flushPromises()
    expect(row.findAll('td')[3]!.text()).toContain(message)
    expect(row.findAll('td')[4]!.text()).not.toContain(message)
  }
  expect(row.find('[role=alert]').text()).toContain('探测未通过')
  await health.trigger('click');await flushPromises()
  expect(notifyError).toHaveBeenCalledWith(expect.objectContaining({message:'无法连接'}))
  wrapper.unmount()
})

it('confirms each task list selection and only offers eligible rows',async()=>{
  const confirm=vi.spyOn(ElMessageBox,'confirm').mockRejectedValue('cancel')
  const rows=(statuses:string[])=>statuses.map(status=>({id:status,status,username:status,updated_at:'2026-11-18',action:'renew'}))
  request.mockImplementation(async(_path:string,method?:string)=>method==='POST'?{}:{
    items:rows(['done','failed','waiting']),offset:0,total:3})
  const wrapper=mount(OperationsPanel,{props:{page:'jobs'}});await flushPromises()
  for(const [index,collection,ids] of [[0,'identity_jobs',['done','failed']],[1,'jobs',['done']]] as const){
    const card=wrapper.findAll('section.card')[index]!
    expect(card.findAll('input[type=checkbox]')).toHaveLength(ids.length+1)
    await card.get('input[type=checkbox]').setValue(true)
    const remove=card.findAll('button').find(button=>button.text()==='删除所选')!
    await remove.trigger('click');await flushPromises()
    expect(request.mock.calls.some(([p])=>p==='/admin/records/'+collection+'/delete')).toBe(false)
    let accept!: () => void
    confirm.mockImplementationOnce(() => new Promise(resolve => { accept = () => resolve(accepted) }))
    const prompts = confirm.mock.calls.length
    await remove.trigger('click'); await remove.trigger('click')
    expect(confirm).toHaveBeenCalledTimes(prompts + 1)
    await card.get('input[type=checkbox]').setValue(false)
    accept(); await flushPromises()
    expect(request.mock.calls.some(([p])=>p==='/admin/records/'+collection+'/delete')).toBe(false)
    await card.get('input[type=checkbox]').setValue(true)
    confirm.mockImplementationOnce(() => new Promise(resolve => { accept = () => resolve(accepted) }))
    await remove.trigger('click')
    session.user.is_root = false
    session.user.is_root = true
    accept(); await flushPromises()
    expect(request.mock.calls.some(([p])=>p==='/admin/records/'+collection+'/delete')).toBe(false)
    confirm.mockResolvedValueOnce(accepted)
    await remove.trigger('click');await flushPromises()
    expect(request).toHaveBeenCalledWith('/admin/records/'+collection+'/delete','POST',{ids:[...ids]})
  }
  wrapper.unmount()
})

it('pauses registration polling and preserves the edited resource policy across settings tabs',async()=>{
  const state={policy:{max_jobs:20,sandbox:{storage_mib:64,memory_mib:256,concurrency:4,per_user:1}},enforcement:{mode:'soft'},effective_cpu_cores:2,effective_memory_bytes:1073741824,active_jobs:1,waiting:0}
  request.mockImplementation(async (path: string) => {
    if (path === '/admin/settings') return { settings: {}, environment: { registration_mode: 'demo' } }
    if (path === '/admin/system/registration') return { enabled: false, phase: 'active', aic: 'AIC-1' }
    if (path === '/admin/system/certificate') return { certificate: null, renewal: {} }
    return state
  })
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  const wrapper = await mountSettings('identity')
  const select = async (label: string) => {
    await wrapper.findAll('nav button').find(button => button.text() === label)!.trigger('click')
    await flushPromises()
  }
  const registrationReads = () => request.mock.calls.filter(([path]) => path === '/admin/system/registration').length
  const jobs = () => wrapper.findAll('label').find(label => label.text().includes('全局活跃工作上限'))!.get('input')
  try {
    await flushPromises()
    expect(wrapper.text()).toContain('身份与证书就绪')
    expect(wrapper.text()).toContain('平台证书')
    expect(registrationReads()).toBe(1)
    await select('资源与并发')
    expect(wrapper.text()).not.toContain('平台证书')
    expect(wrapper.findAll('legend').map(el => el.text())).toEqual(['主机与缓存','检索与索引','任务与排队','代码与命令沙箱'])
    const total = wrapper.findAll('label').find(label => label.text().includes('沙箱总并发上限'))!.get('input')
    expect(total.attributes('max')).toBeUndefined()
    expect(total.element.value).toBe('4')
    await total.setValue('64')
    expect(total.element.checkValidity()).toBe(true)
    const perUser = wrapper.findAll('label').find(label => label.text().includes('单账户沙箱并发'))!.get('input')
    expect(perUser.attributes('max')).toBe('256')
    const storage = wrapper.findAll('label').find(label => label.text().includes('单容器磁盘上限'))!.get('input')
    await storage.setValue('5120')
    expect(storage.attributes('aria-invalid')).toBe('false')
    expect(wrapper.get('button[type=submit]').attributes('disabled')).toBeUndefined()
    await storage.setValue('128')
    expect(state.policy.sandbox.storage_mib).toBe(64)
    await jobs().setValue('12')
    await wrapper.findAll('button').find(button => button.text() === '刷新状态')!.trigger('click')
    await flushPromises()
    expect(jobs().element.value).toBe('12')
    expect(storage.element.value).toBe('128')
    await vi.advanceTimersByTimeAsync(10000)
    expect(registrationReads()).toBe(1)
    await select('注册与身份')
    expect(registrationReads()).toBe(2)
    await select('资源与并发')
    expect(jobs().element.value).toBe('12')
    await wrapper.get('form').trigger('submit')
    expect(request).toHaveBeenCalledWith('/admin/rag-resources','PUT',expect.objectContaining({
      sandbox:expect.objectContaining({concurrency:64,per_user:1}),
    }))
  } finally { wrapper.unmount(); vi.useRealTimers() }
})

it('shows migrated subjects and names the account kept or removed in a preview',async()=>{
  request.mockImplementation(async(path:string)=>path.endsWith('/preview')?{preview_token:'token',issuer:'issuer',subject:'new-id',target:{account:{username:'retained'},files:9},empty_account:{account:{username:'placeholder'}},oidc_enabled:true}:{items:[{id:'u',username:'retained',migration_status:'unlinked',previous_identity:{subject:'former-id'}}],total:1,offset:0,issuer:'issuer'})
  const wrapper=mount(MigrationPanel);await flushPromises()
  expect(wrapper.text()).toContain('former-id')
  await wrapper.findAll('button').find(button=>button.text()==='绑定小镇 ID')!.trigger('click')
  await wrapper.findAll('input').find(input=>input.attributes('maxlength')==='255')!.setValue('new-id')
  await wrapper.findAll('button').find(button=>button.text()==='预览迁移')!.trigger('click');await flushPromises()
  expect(wrapper.text()).toContain('9 个文件')
  expect(wrapper.text()).toContain('placeholder')
  expect(wrapper.find('pre').exists()).toBe(false)
  wrapper.unmount()
})

it('deletes one processed review independently of the current selection',async()=>{
  vi.spyOn(ElMessageBox,'confirm').mockResolvedValue(accepted)
  request.mockImplementation(async(path:string)=>path.includes('?')?{items:['a','b'].map(id=>({id,kind:'profile',username:id,category:'update',status:'approved'})),total:2,offset:0}:{})
  const wrapper=mount(ReviewsPanel);await flushPromises()
  await wrapper.findAll('tbody tr')[0]!.get('input[type=checkbox]').setValue(true)
  const row=wrapper.findAll('tbody tr')[1]!
  expect(row.text()).toContain('资料更新')
  await row.findAll('button').find(button=>button.text()==='删除记录')!.trigger('click');await flushPromises()
  expect(request).toHaveBeenCalledWith('/admin/review-queue/delete','POST',{items:[{kind:'profile',id:'b'}]})
  wrapper.unmount()
})

it('shows audience-specific visibility and ACS capabilities while omitting certificate bodies',async()=>{
  const agent={user_id:'u',username:'alice',aic:'real',identity_status:'active',certificate:{id:'cert'},
    profile:{person_type:'teacher',employee_id:'T-42',visibility:{employee_id:'private'}},
    acs_document:{name:'示例能力',skills:[{name:'研究问答'}],certificate:{public_pem:'CERT_BODY_EXAMPLE'}}}
  let finish!: (value:unknown)=>void
  request.mockImplementation(async(path:string)=>path.endsWith('/detail')?new Promise(resolve=>{finish=resolve}):path==='/profile-fields'?
    [{key:'employee_id',label:'教师工号',audience:'teacher',visibility:'public'},{key:'student_id',label:'学生学号',audience:'student',visibility:'private'}]:
    {entity_registration_enabled:true,items:[{...agent,profile:{avatar_name:'摘要'},acs_document:{version:'1.0'}}],total:1,offset:0})
  const wrapper=mount(OperationsPanel,{props:{page:'agents'},attachTo:document.body});await flushPromises()
  await wrapper.findAll('button').find(button=>button.text()==='详情')!.trigger('click');await flushPromises()
  const dialog=document.body.querySelector('[role=dialog]')!
  expect(dialog.textContent).toContain('正在读取分身详情')
  expect(request).toHaveBeenCalledWith('/admin/agents/u/detail')
  const late=finish
  wrapper.getComponent(ProfileDialog).vm.$emit('close')
  await wrapper.findAll('button').find(button=>button.text()==='详情')!.trigger('click');await flushPromises()
  late(agent);await flushPromises()
  expect(dialog.textContent).toContain('正在读取分身详情')
  finish(agent);await flushPromises()
  expect(dialog.textContent).toContain('教师工号')
  expect(dialog.textContent).toContain('私密')
  expect(dialog.textContent).not.toContain('学生学号')
  expect(dialog.textContent).toContain('研究问答')
  expect(dialog.textContent).not.toContain('CERT_BODY_EXAMPLE')
  wrapper.unmount()
})

it('refreshes only the overview counts and ignores a superseded response',async()=>{
  let first!: (value:unknown)=>void
  request.mockImplementation((path:string)=>{
    if(path.startsWith('/admin/records/submissions?'))return {items:[],offset:0,total:0}
    if(path==='/admin/overview'){
      if(!first)return new Promise(resolve=>{first=resolve})
      return {counts:{users:72}}
    }
    throw new Error(path)
  })
  const wrapper=mount(AdminOverview,{global:{provide:{[routerKey as symbol]:{push:vi.fn()}},stubs:{MessageRecent:true}}})
  try{
    await wrapper.get('button').trigger('click');await flushPromises()
    expect(wrapper.get('.stats').text()).toContain('72')
    first({counts:{users:34}});await flushPromises()
    expect(wrapper.get('.stats').text()).not.toContain('34')
    expect(notifyError).not.toHaveBeenCalled()
  }finally{wrapper.unmount()}
})

it('renders the current operations page and its row-specific waiting job when responses arrive out of order',async()=>{
  let first!: (value:unknown)=>void
  const agent={user_id:'u',username:'newer',profile:{},aic:'real',identity_status:'active',identity_job:{id:'job-u',action:'renew',status:'waiting'}}
  request.mockImplementation((path:string)=>{
    if(!path.startsWith('/admin/agents/operations?'))throw new Error(path)
    const offset=Number(new URLSearchParams(path.split('?')[1]).get('offset'))
    if(offset===0)return new Promise(resolve=>{first=resolve})
    return {entity_registration_enabled:true,items:[agent],offset,total:11}
  })
  const wrapper=mount(OperationsPanel,{props:{page:'agents'}})
  try {
    wrapper.getComponent(RecordPagination).vm.$emit('update:offset',10);await flushPromises()
    const row=wrapper.get('tbody tr')
    expect(row.text()).toContain('newer')
    expect(row.text()).toContain('等待恢复')
    expect(row.findAll('button').find(b=>b.text()==='立即检查')).toBeTruthy()
    first({entity_registration_enabled:false,items:[],offset:0,total:0});await flushPromises()
    expect(wrapper.get('tbody tr').text()).toContain('等待恢复')
    expect(notifyError).not.toHaveBeenCalled()
  }finally{wrapper.unmount()}
})

it('reads runtime registration and resource status as escaped text', async () => {
  request.mockImplementation(async (path: string) => path === '/admin/settings' ? {
    settings: {}, environment: { registration_adapter: 'Actual-ACPS', manual_path: '/deployment/manual.md', communication: [{ name: 'Web', value: '<script>test</script>' }] },
  } : { policy: {}, effective_cpu_cores: 4, effective_memory_bytes: 8 * 1024 ** 3, active_jobs: 2, waiting: 3, pressure: true, enforcement: { mode: 'soft' } })
  const panel = await mountSettings('environment')
  try {
    await flushPromises()
    for (const text of ['Actual-ACPS', '/deployment/manual.md', '<script>test</script>']) expect(panel.text()).toContain(text)
    expect(panel.find('script').exists()).toBe(false)
    await panel.findAll('nav button').find(button => button.text() === '资源与并发')!.trigger('click')
    await flushPromises()
    for (const text of ['4 核', '8.0 GiB', '活跃 2', '等待 3', '资源压力', '软预算']) expect(panel.text()).toContain(text)
  } finally { panel.unmount() }
})
