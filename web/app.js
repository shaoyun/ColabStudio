const CHIP_ICON='<svg class="" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="5" y="5" width="14" height="14" rx="3"/><rect x="9" y="9" width="6" height="6" rx="1"/><path d="M9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3"/></svg>';

const $=id=>document.getElementById(id);
// Keep the navigation fixed; long connection panels belong to the scrolling workspace.
const sidebarPanels=[];
document.querySelectorAll('aside details').forEach((details,index)=>{
 const summary=details.querySelector('summary'),label=summary.textContent,nav=document.createElement('button'),panel=document.createElement('section');
 nav.className='sidebar-link';nav.textContent=(index===0?'连接说明':'高级设置');nav.setAttribute('aria-expanded','false');panel.id='connection-panel-'+index;nav.setAttribute('aria-controls',panel.id);panel.className='section sidebar-content';panel.dataset.workspaceView=panel.id;panel.hidden=true;
 const toolbar=document.createElement('div'),title=document.createElement('h2'),close=document.createElement('button');toolbar.className='toolbar';title.textContent=label;close.textContent='返回总览';close.className='panel-close';toolbar.append(title,close);panel.append(toolbar);
 Array.from(details.childNodes).forEach(node=>{if(node!==summary)panel.append(node)});
 details.remove();$('accountPanel').append(nav);$('overviewPanel').before(panel);sidebarPanels.push({nav,panel});
 nav.onclick=()=>setView(panel.id);
 close.onclick=()=>{setView('overview');$('overviewNav').focus()};
});
let currentView='overview';
function setView(view){
 const destination=view==='profile'?$('profilePanel'):view==='services'?$('servicesPanel'):view==='automation'?$('automationPanel'):view==='overview'?$('overviewPanel'):view==='account'?$('accountPanel'):view==='logs'?$('logViewer'):sidebarPanels.find(item=>item.panel.id===view)?.panel;
 if(!destination)return;
 if(view!=='logs')closeLogs();if(view!=='services'){$('toyboxAccessPassword').value='';$('toyboxAccessPassword').type='password';$('showToyboxPassword').textContent='查看密码';$('toyboxAPIToken').value='';$('toyboxAPIToken').type='password';$('showToyboxAPIToken').textContent='查看 Token';$('tunnelTokenInput').value='';$('tunnelTokenInput').type='password';$('toggleTunnelToken').textContent='显示'}
 currentView=view;
 document.querySelectorAll('[data-workspace-view]').forEach(panel=>{panel.hidden=panel!==destination});
 const overviewSelected=view==='overview'||view==='logs';
 $('overviewNav').classList.toggle('active',overviewSelected);$('accountSettingsNav').classList.toggle('active',view==='account');
 for(const [nav,selected] of [[$('profileNav'),view==='profile'],[$('servicesNav'),view==='services'],[$('automationNav'),view==='automation'],[$('overviewNav'),overviewSelected],[$('accountSettingsNav'),view==='account'||view.startsWith('connection-panel-')]]){nav.classList.toggle('active',selected);if(selected)nav.setAttribute('aria-current','page');else nav.removeAttribute('aria-current')}
 sidebarPanels.forEach(item=>{const selected=item.panel===destination;item.nav.classList.toggle('active',selected);item.nav.setAttribute('aria-expanded',String(selected));if(selected)item.nav.setAttribute('aria-current','page');else item.nav.removeAttribute('aria-current')});
 const title=view==='profile'?'账号':view==='services'?'服务':view==='automation'?'自动化':view==='overview'?'实例总览':view==='account'?'连接设置':view==='logs'?'实例日志':sidebarPanels.find(item=>item.panel===destination).nav.textContent;
 document.querySelector('.page-header h1').textContent=title;
 $('refresh').hidden=view!=='overview';$('serviceRefresh').hidden=view!=='services';
 document.querySelector('main').scrollTop=0;
 queueMicrotask(()=>{if(typeof scheduleResourceRefresh==='function')scheduleResourceRefresh()});
}
let compatible=false,remote=false,connected=false,busy=false;const call=(m,...args)=>mygo.call('Studio.'+m,...args);function note(t){const n=$('notice');clearTimeout(note.timer);if(/实例列表.*已更新|实例列表与资源信息已更新/.test(t)){n.textContent='';return}n.dataset.tone=/失败|错误|HTTP|无法|超时|无效/.test(t)?'error':'info';n.textContent=t;if(n.dataset.tone!=='error'&&!/正在|请|等待|申请|Operation/.test(t))note.timer=setTimeout(()=>{n.textContent=''},4000)}function empty(title,description){const div=document.createElement('div');div.className='empty';const strong=document.createElement('strong');strong.textContent=title;const p=document.createElement('p');p.textContent=description;div.append(strong,p);return div}let profileGeneration=0;
async function refreshProfile(isConnected){const generation=++profileGeneration;$('accountName').textContent='Google Colab';$('accountEmail').textContent='';$('accountEmail').hidden=!isConnected;$('accountEmail').removeAttribute('title');delete $('accountEmail').dataset.unavailable;if(!isConnected)return;$('accountEmail').textContent='正在读取账号…';try{const p=await call('Profile');if(generation!==profileGeneration)return;$('accountName').textContent=p.name||'Google 账号';$('accountEmail').textContent=p.email;$('accountEmail').title=p.email}catch(e){if(generation!==profileGeneration)return;$('accountEmail').textContent='邮箱暂未获取';$('accountEmail').dataset.unavailable='true';$('accountEmail').title=String(e.message||e)}}
async function status(){const s=await call('Status');connected=s.connected;remote=s.remote;$('client').value=s.clientID||'';$('status').textContent=connected?'已连接':'尚未连接';$('status').classList.toggle('connected',connected);document.querySelector('.side-description').textContent=connected?'凭据已加密保存，下次自动连接。':'连接账号后管理云端实例。';await refreshProfile(connected)}
function confirmAction(title,text){
 const dlg=$('confirm');
 if(!dlg||dlg.open)return Promise.resolve(false);
 return new Promise(resolve=>{
  let settled=false;
  const finish=v=>{if(settled)return;settled=true;if(dlg.open)dlg.close();resolve(v)};
  $('confirmTitle').textContent=title;$('confirmText').textContent=text;
  $('cancel').onclick=()=>finish(false);$('approve').onclick=()=>finish(true);
  dlg.oncancel=ev=>{ev.preventDefault();finish(false)};
  dlg.showModal();
 });
}
async function run(fn){
 if(busy)return;
 busy=true;
 const lockedByRun=[];
 document.querySelectorAll('button').forEach(b=>{
  if(b.closest('dialog'))return;
  if(b.matches('.nav-item,.sidebar-link,.panel-close,#closeAccount,#closeLogs,#connectDrive,#cancelDriveLogin'))return;
  if(!b.disabled){lockedByRun.push(b);b.disabled=true}
 });
 try{await fn()}catch(e){note(String(e.message||e))}
 finally{
  busy=false;
  lockedByRun.forEach(b=>{if(b.isConnected)b.disabled=false});
  if(typeof applyServiceControls==='function')applyServiceControls();
  if(typeof applyDriveAuthControls==='function')applyDriveAuthControls();
 }
}

function numeric(v){return typeof v==='number'&&Number.isFinite(v)}
let usageGeneration=0,lastUsageSnapshot=null;function resetUsage(){usageGeneration++;lastUsageSnapshot=null;for(const id of ['balance','burnRate','activeAssignments'])$(id).textContent='—';$('usageStatus').textContent='连接后查看账号算力。'}
async function refreshUsage(){resetUsage();const generation=usageGeneration;$('usageStatus').textContent='正在更新算力…';try{const u=await call('Usage');if(generation!==usageGeneration)return;lastUsageSnapshot=u;$('balance').textContent=numeric(u.currentBalance)?u.currentBalance.toFixed(2):'未提供';$('burnRate').textContent=numeric(u.consumptionRateHourly)?u.consumptionRateHourly.toFixed(2):'未提供';$('activeAssignments').textContent=numeric(u.assignmentsCount)?String(u.assignmentsCount):'未提供';$('usageStatus').textContent='更新于 '+new Date().toLocaleTimeString('zh-CN')+' · 算力单位 CU'}catch(e){$('usageStatus').textContent='算力信息暂不可用：'+String(e.message||e)}}
function resourceItem(parent,label,used,total,extra){const cell=document.createElement('div'),name=document.createElement('div'),value=document.createElement('div');name.className='account-label';name.textContent=label;value.className='resource-value';const valid=numeric(used)&&numeric(total)&&total>0;value.textContent=valid?(used/1073741824).toFixed(1)+' / '+(total/1073741824).toFixed(1)+' GiB':'未提供';cell.append(name,value);if(valid){const meter=document.createElement('progress');meter.className='usage-meter';meter.max=100;meter.value=Math.max(0,Math.min(100,used/total*100));meter.setAttribute('aria-label',label);cell.append(meter)}if(extra){const line=document.createElement('p');line.className='resource-message';if(extra.includes(' · ')){const parts=extra.split(' · '),model=document.createElement('span'),usage=document.createElement('span');model.className='gpu-model';usage.className='gpu-utilization';model.textContent=parts[0];usage.textContent=parts.slice(1).join(' · ');line.append(model,usage)}else line.textContent=extra;cell.append(line)}parent.append(cell)}
function renderResources(r,panel){panel.replaceChildren();panel.className='resource-grid';const m=r.memory;resourceItem(panel,'内存 RAM',numeric(m?.totalBytes)&&numeric(m?.freeBytes)?m.totalBytes-m.freeBytes:null,m?.totalBytes);for(const gpu of (r.gpus||[])){resourceItem(panel,'GPU 显存',gpu.memoryUsedBytes,gpu.memoryTotalBytes,(gpu.name||'GPU')+' · '+(numeric(gpu.gpuUtilization)?'占用 '+(gpu.gpuUtilization*100).toFixed(1)+'%':'占用率未提供'))}for(const disk of (r.disks||[])){resourceItem(panel,'磁盘空间',disk.filesystem?.usedBytes,disk.filesystem?.totalBytes)}}
async function fillResources(name,panel){await Promise.resolve();const target=registerResourceTarget(name,panel);return updateResourceTarget(target)}
const cpuSnapshots=new Map();function cpuPanel(name){const box=document.createElement('div'),fields=document.createElement('dl');box.className='cpu-block';fields.className='cpu-fields';const values=[];for(const label of ['CPU 型号','CPU 逻辑核数','CPU 采样占用']){const c=document.createElement('div'),dt=document.createElement('dt'),dd=document.createElement('dd');dt.textContent=label;dd.textContent='尚未检测';dd.dataset.empty='true';values.push(dd);c.append(dt,dd);fields.append(c)}const button=document.createElement('button');button.className='cpu-detect';button.textContent='检测 CPU';const hint=document.createElement('p');hint.className='resource-message';hint.textContent='只在 kernel 空闲时检测，不写入 notebook；没有 kernel 时才临时创建并清理。';const saved=cpuSnapshots.get(name);if(saved){values.forEach(v=>delete v.dataset.empty);values[0].textContent=saved.cpu.model||'未提供';values[1].textContent=String(saved.cpu.cores||'未提供');values[2].textContent=numeric(saved.cpu.utilization)?saved.cpu.utilization.toFixed(1)+'%':'未提供';hint.textContent='上次采样于 '+saved.time;button.textContent='重新检测 CPU'}button.onclick=()=>run(async()=>{hint.textContent='正在读取 CPU 信息，忙碌的 kernel 不会被中断…';try{const cpu=await call('CPU',name);cpuSnapshots.set(name,{cpu,time:new Date().toLocaleTimeString('zh-CN')});button.textContent='重新检测 CPU';values.forEach(v=>delete v.dataset.empty);values[0].textContent=cpu.model||'未提供';values[1].textContent=cpu.cores>0?String(cpu.cores):'未提供';values[2].textContent=numeric(cpu.utilization)?cpu.utilization.toFixed(1)+'%':'未提供';hint.textContent='CPU 采样于 '+new Date().toLocaleTimeString('zh-CN')+'；诊断完成，已释放本次诊断资源。'}catch(e){hint.textContent=String(e.message||e)}});const toolbar=document.createElement('div');toolbar.className='cpu-toolbar';const heading=document.createElement('span');heading.textContent='CPU 信息';toolbar.append(heading,button);box.append(toolbar,fields,hint);return box}

let overviewLoaded=false;
async function refresh(){const usagePromise=refreshUsage();const resourcePromises=[];note('正在获取已分配实例…');const rows=await call('Runtimes');const backend=await call('Backend');compatible=backend.compatible;overviewLoaded=true;$('backendInfo').hidden=!compatible;$('backendInfo').textContent='EasyColab 兼容连接 · 使用本机已有登录';$('runtimes').replaceChildren();$('count').textContent=rows.length;$('updated').textContent='更新于 '+new Date().toLocaleTimeString('zh-CN');if(!rows.length)$('runtimes').append(empty('暂无已分配实例','可在“服务”页按需选择并启动服务。'));for(const r of rows){const item=document.createElement('article');item.className='runtime';const head=document.createElement('div');head.className='runtime-head';const identity=document.createElement('div');identity.className='runtime-identity';const chip=document.createElement('div');chip.className='runtime-icon';chip.innerHTML=CHIP_ICON;const nameBlock=document.createElement('div'),title=document.createElement('div'),endpoint=document.createElement('div');title.className='runtime-title';title.textContent=(r.runtimeSpec?.variant||'').replace('VARIANT_','')+' 运行实例';endpoint.className='runtime-endpoint';endpoint.textContent=r.displayName||r.name;nameBlock.append(title,endpoint);identity.append(chip,nameBlock);head.append(identity);item.append(head);const dl=document.createElement('dl');for(const [label,value] of [['类型',(r.runtimeSpec?.variant||'').replace('VARIANT_','')],['加速器',r.runtimeSpec?.accelerator],['内存规格',({SHAPE_STANDARD:'标准内存',SHAPE_HIGHMEM:'高内存'})[r.runtimeSpec?.shape]||r.runtimeSpec?.shape],['镜像版本',r.version||'未提供']]){const div=document.createElement('div'),dt=document.createElement('dt'),dd=document.createElement('dd');dt.textContent=label;dd.textContent=value||'未提供';div.append(dt,dd);dl.append(div)}item.append(dl);const resourcePanel=document.createElement('div');resourcePanel.className='resource-panel';const metrics=document.createElement('div');metrics.className='resource-message';metrics.textContent='正在读取内存、GPU 与磁盘…';resourcePanel.append(metrics,cpuPanel(r.name));item.append(resourcePanel);resourcePromises.push(fillResources(r.name,metrics));const actions=document.createElement('div');actions.className='actions';const open=document.createElement('button');open.textContent='打开实例';open.onclick=()=>run(async()=>{await call('Open',r.name);note('已交由默认浏览器打开实例连接地址。')});const logs=document.createElement('button');logs.className='view-logs';logs.textContent='查看日志';logs.onclick=()=>openLogs(r.name,r.displayName||r.name);const release=document.createElement('button');release.className='danger';release.textContent='释放实例';release.onclick=async()=>{if(await confirmAction('释放此实例？',(r.displayName||r.name)+' 将被解除分配，未保存的运行数据可能丢失。'))run(async()=>{if(logInstance===r.name)closeLogs();await call('Release',r.name,true);await refresh();note('实例已释放。')})};actions.append(open,logs,release);head.append(actions);$('runtimes').append(item)}await Promise.allSettled([usagePromise,...resourcePromises]);note(compatible?'实例列表与资源信息已更新（EasyColab 兼容接口）。':'实例列表与资源信息已更新。')}
let logInstance='',logGeneration=0,logTimer=null,logPending=false;
function stopLogTimer(){clearTimeout(logTimer);logTimer=null}
function closeLogs(){stopLogTimer();logGeneration++;logInstance='';logPending=false;$('logViewer').hidden=true;$('autoLogs').checked=false;$('logText').textContent='';$('logStatus').textContent='选择实例后读取日志。';$('refreshLogs').disabled=false}
function scheduleLogs(){stopLogTimer();if(logInstance&&!$('logViewer').hidden&&$('autoLogs').checked&&!document.hidden)logTimer=setTimeout(()=>loadLogs(),5000)}
async function openLogs(name,label){closeLogs();logInstance=name;$('logInstance').textContent=label;setView('logs');await loadLogs()}
async function loadLogs(){if(!logInstance||logPending)return;stopLogTimer();const generation=logGeneration,name=logInstance;logPending=true;$('refreshLogs').disabled=true;$('logLines').disabled=true;$('logStatus').dataset.error='false';$('logStatus').textContent='正在读取实例日志…';try{const result=await call('Logs',name,Number($('logLines').value));if(generation!==logGeneration)return;$('logText').textContent=result.text||'';const timestamp=new Date(result.updated).toLocaleTimeString('zh-CN');$('logStatus').textContent=result.message||('更新于 '+timestamp+' · '+result.lines+' 行'+(result.truncated?' · 已截取尾部':'')+' · 常见凭据已脱敏');if($('followLogs').checked)$('logText').scrollTop=$('logText').scrollHeight;if(result.missing)$('autoLogs').checked=false}catch(e){if(generation!==logGeneration)return;$('logStatus').dataset.error='true';$('logStatus').textContent='读取失败：'+String(e.message||e)+'。'+($('logText').textContent?'当前保留上次读取内容。':'');$('autoLogs').checked=false}finally{if(generation===logGeneration){logPending=false;$('refreshLogs').disabled=false;$('logLines').disabled=false;scheduleLogs()}}}
$('closeLogs').onclick=()=>{setView('overview');$('overviewNav').focus()};$('refreshLogs').onclick=()=>loadLogs();$('logLines').onchange=()=>loadLogs();$('autoLogs').onchange=()=>{if($('autoLogs').checked)loadLogs();else stopLogTimer()};$('followLogs').onchange=()=>{if($('followLogs').checked)$('logText').scrollTop=$('logText').scrollHeight};document.addEventListener('visibilitychange',()=>{if(document.hidden){stopLogTimer()}else{scheduleLogs();if(typeof updateOffPeakBanner==='function')updateOffPeakBanner()}});
$('reuseLogin').onclick=()=>run(async()=>{note('正在读取本机已有登录并验证 Colab 访问权限…');closeLogs();await call('ReuseExistingLogin');clearResourceMonitoring();ruleDirty=false;guardDirty=false;overviewLoaded=false;$('codeArea').hidden=true;await status();await refresh();note('已复用已有登录，无需浏览器授权；实例列表已更新。')});$('importConfig').onclick=()=>run(async()=>{closeLogs();await call('ImportEasyColabConfig');clearResourceMonitoring();await status();$('runtimes').replaceChildren(empty('配置已导入','点击浏览器授权连接账号。'));note('已导入客户端配置，未读取现有账号凭据。请点击浏览器授权。')});$('remoteLogin').onclick=()=>run(async()=>{closeLogs();await call('BeginRemoteLogin');$('codeArea').hidden=false;$('authCode').value='';note('请在浏览器选择账号并允许访问，将结果页上的授权码粘贴回应用。')});$('submitCode').onclick=()=>run(async()=>{const code=$('authCode').value;$('authCode').value='';closeLogs();await call('SubmitRemoteCode',code);clearResourceMonitoring();ruleDirty=false;guardDirty=false;overviewLoaded=false;$('codeArea').hidden=true;await status();await refresh()});$('save').onclick=()=>run(async()=>{closeLogs();await call('SaveConfig',$('client').value,$('secret').value);clearResourceMonitoring();resetUsage();ruleDirty=false;guardDirty=false;overviewLoaded=false;serviceSnapshot=null;$('secret').value='';$('runtimes').replaceChildren(empty('未连接','设置已更新，请重新授权。'));await status();note('设置已保存。请点击浏览器授权。')});$('login').onclick=()=>run(async()=>{note('请在浏览器完成 Google 授权，最多等待 3 分钟…');closeLogs();await call('Login');clearResourceMonitoring();ruleDirty=false;guardDirty=false;overviewLoaded=false;await status();await refresh()});$('logout').onclick=()=>run(async()=>{setView('profile');await call('Disconnect');clearResourceMonitoring();cpuSnapshots.clear();resetUsage();ruleDirty=false;guardDirty=false;overviewLoaded=false;serviceSnapshot=null;lastDriveStatus=null;readinessProgress=null;readinessInstance='';webAccessReady=false;webAccessRuntime='';$('codeArea').hidden=true;$('authCode').value='';await status();$('count').textContent='—';$('updated').textContent='尚未刷新';$('runtimes').replaceChildren(empty('已断开连接','本机授权已清除。'));$('toyboxURL').value='';$('serviceRuntime').textContent='尚未分配';$('serviceHeartbeat').textContent='尚未记录';$('serviceBackup').textContent='尚未保存';$('serviceNext').textContent='未启用';applyServiceControls();note('已断开连接；Google 侧授权可在账号设置中撤销。')});$('accountSettingsNav').onclick=()=>setView('account');$('closeAccount').onclick=()=>{setView('overview');$('overviewNav').focus()};$('overviewNav').onclick=()=>{setView('overview');if(connected&&!overviewLoaded)run(refresh)};$('refresh').onclick=()=>run(refresh);

// Service management owns no generation UI; service web UI opens in the system browser.
const SERVICE_CATALOG={
 toybox:{
  id:'toybox',shortTag:'H3',name:'H3 Toybox',subtitle:'MiniMax H3 · ComfyUI',requiresDrive:true,
  defaultModelName:'MiniMaxAI/MiniMax-H3',
  accelerators:['L4','A100','H100','G4'],defaultGPU:'L4',
  gpuMatrix:[
   {gpu:'L4',fit:'recommended',badge:'默认 · 性价比',speed:'720P / 480P 标准生成速度',contextSweetSpot:'常规图文与短视频工作流',summary:'22.5 GB 显存满足 H3 + ComfyUI 按需装载，CU 消耗最低、日常首选。'},
   {gpu:'A100',fit:'recommended',badge:'高速 · 1080P 充裕',speed:'高分辨率 / 长视频生成明显提速',contextSweetSpot:'1080P 出图与连续多节点视频任务',summary:'40 GB 显存大幅减少权重频繁换入换出，适合 1080P 及高频批量工作流。'},
   {gpu:'H100',fit:'supported',badge:'旗舰 · 极速生成',speed:'FP8 / BF16 算力吞吐极高',contextSweetSpot:'高密度批量生成与重度工作流',summary:'80 GB 显存算力强劲但 CU 费率明显更高，仅建议重负载集中渲染时启用。'},
   {gpu:'G4',fit:'supported',badge:'大显存 · 性价比偏低',speed:'可稳定运行',contextSweetSpot:'超大显存多任务工作流',summary:'96 GB RTX PRO 6000 可运行 Toybox，但音视频渲染性价比不如 L4/A100。'}
  ],
  deployDesc:'首次启动下载约 60 GB 模型，默认 L4，需要 CUDA 13 驱动和至少 72 GiB 可用磁盘。申请失败不自动升级 GPU；结果不明时阻止重复创建。继续部署只操作已记录的原实例。',
  apiEndpoints:'支持 <code>/v1/models</code>、<code>/v1/chat/completions</code>、<code>/v1/images/generations</code>、<code>/v1/images/edits</code> 与 <code>/v1/videos</code>。API 接口仅使用独立 Token 鉴权（<code>Authorization: Bearer</code>、<code>x-api-key</code> 等），不触发网页登录。',
  logs:[['deployment','部署'],['toybox','Toybox'],['comfyui','ComfyUI'],['tunnel','网页连接']]
 },
 glm53:{
  id:'glm53',shortTag:'GLM',name:'GLM-5.3-Flash',subtitle:'Project Maya · EXL3 + DFlash2 (~102 tok/s)',requiresDrive:false,
  defaultModelName:'glm-5.3-flash-uncensored-2.51bpw',
  accelerators:['G4'],defaultGPU:'G4',
  variantLabel:'量化档位',
  variants:[
   {id:'2.51',label:'2.51 bpw · 极速推荐 (98.1 GiB · ~102 tok/s)',accelerators:['G4']},
   {id:'3.05',label:'3.05 bpw · 均衡推荐 (117.5 GiB · ~93 tok/s)',accelerators:['G4']},
   {id:'4.05',label:'4.05 bpw · Q4 高精度 (153.8 GiB · ~72 tok/s)',accelerators:['G4']}
  ],
  contexts:[[131072,'131K (k8v4 KV · 推荐)'],[262144,'262K (int8 KV 流式)']],defaultContext:131072,
  gpuMatrix:[
   {gpu:'L4',fit:'unsupported',badge:'显存不足',speed:'不可运行',contextSweetSpot:'需 96 GB 显存',summary:'最小 2.51bpw EXL3 权重打包空间即需约 98.1 GiB，L4 (22.5 GB) 无法装载。'},
   {gpu:'A100',fit:'unsupported',badge:'显存不足',speed:'不可运行',contextSweetSpot:'需 96 GB 显存',summary:'Colab A100 (40 GB) 显存不足以加载 GLM-5.3-Flash EXL3 权重与 KV Cache。'},
   {gpu:'H100',fit:'unsupported',badge:'显存与架构不匹配',speed:'不可运行',contextSweetSpot:'仅支持 G4 Blackwell',summary:'H100 80 GB 仍无法完整容纳最小 98.1 GiB 权重需求，且 Maya 引擎按 G4 sm_120 编译。'},
   {gpu:'G4',fit:'recommended',badge:'唯一推荐 · ~102 tok/s',recommendedVariant:'2.51',recommendedContext:131072,speed:'2.51bpw ~102.3 tok/s · 3.05bpw ~93 tok/s · 4.05bpw ~71.8 tok/s',contextSweetSpot:'131K (k8v4 KV) 速度最佳，可升至 262K',summary:'96 GB RTX PRO 6000 + 176 GiB 内存独家支持 EXL3 + DFlash2 极速推理。'}
  ],
  modelHint:'GLM-5.3-Flash 需 Colab G4 (96 GB 显存 + 176 GiB 内存)，无需连接 Drive。',
  deployDesc:'冷启动将编译 Project Maya (sm_120) 并下载 DFlash2 + 所选 EXL3 权重（98~154 GiB，约 10~20 分钟），无需 Google Drive 授权。',
  apiEndpoints:'支持 OpenAI (<code>/v1/chat/completions</code>、<code>/v1/responses</code>、<code>/v1/models</code>) 与 Anthropic (<code>/v1/messages</code>)。API 接口仅使用独立 Token 鉴权，不触发网页登录。',
  logs:[['deployment','部署'],['engine','Maya 引擎'],['gateway','API 网关'],['tunnel','网页连接']]
 },
 qwen38:{
  id:'qwen38',shortTag:'Q38',name:'Qwen3.8-27B',subtitle:'Unsloth GGUF + DFlash2 + 查找加速 / 原生 BF16 · 多模态推理',requiresDrive:false,
  defaultModelName:'Qwen3.8-27B-UD-Q4_K_M',
  accelerators:['L4','A100','H100','G4'],defaultGPU:'L4',
  variantLabel:'模型版本',
  variants:[
   {id:'gguf',label:'UD-Q4_K_M GGUF + DFlash2 (18.6 GB · L4/A100/H100/G4)',accelerators:['L4','A100','H100','G4']},
   {id:'bf16',label:'BF16 原生满血 (51.8 GB · 需 H100 / G4)',accelerators:['H100','G4']}
  ],
  contexts:[[32768,'32K'],[65536,'65K'],[131072,'131K (默认)'],[262144,'262K']],defaultContext:131072,
  gpuMatrix:[
   {gpu:'L4',fit:'recommended',badge:'日常推荐 · GGUF+DFlash2',recommendedVariant:'gguf',recommendedContext:131072,speed:'单路常驻 80~140 tok/s，代码/文档查找场景可达 300+ tok/s',contextSweetSpot:'65K ~ 131K（显存吃紧时自动降级 q4_0 KV/部分层卸载）',summary:'22.5 GB 显存刚好装入 18.6 GB UD-Q4_K_M + mmproj + DFlash2，综合性价比最优；不支持 BF16。'},
   {gpu:'A100',fit:'recommended',badge:'全层常驻 · q8_0 KV',recommendedVariant:'gguf',recommendedContext:131072,speed:'GGUF 全层 GPU 常驻，大上下文不掉速',contextSweetSpot:'131K ~ 262K（40 GB 空间充裕，无需卸载模型层）',summary:'40 GB 显存同时容纳权重、q8_0 KV Cache 与视觉编码器，长文档与多轮代码首选；不支持 BF16。'},
   {gpu:'H100',fit:'supported',badge:'满血原生 BF16',recommendedVariant:'bf16',recommendedContext:131072,speed:'BF16 (51.8 GB) 原生全精度推理 + Triton 融合算子',contextSweetSpot:'131K 原生精度优先，亦可切 GGUF 跑 262K 高并发',summary:'80 GB 显存可运行无损 BF16 原生权重，适合对量化极其敏感的代码与数学推演。'},
   {gpu:'G4',fit:'supported',badge:'262K 满血 BF16',recommendedVariant:'bf16',recommendedContext:262144,speed:'BF16 262K 全上下文满血直出',contextSweetSpot:'262K 超长上下文满血运行',summary:'96 GB 显存可让 BF16 在 262K 上下文仍留出充裕空间；日常使用更推荐 L4/A100 跑 GGUF 省 CU。'}
  ],
  modelHint:'GGUF 支持 L4 (22.5 GB) 及以上全系 GPU，叠加 DFlash2 + 上下文查找 + KV 复用；BF16 需 H100/G4。',
  deployDesc:'GGUF 模式自动安装官方 llama.cpp CUDA 12 引擎与 Unsloth UD-Q4_K_M + mmproj + DFlash2 权重（约 18.6 GB），并开启 ngram 查找与 KV 复用；BF16 模式加载原生权重并启用 Triton 融合算子，均无需 Drive。',
  apiEndpoints:'支持 OpenAI (<code>/v1/chat/completions</code>、<code>/v1/models</code>) 与 Anthropic (<code>/v1/messages</code>)，支持视觉图片与思考模式。API 接口仅使用独立 Token 鉴权。',
  logs:[['deployment','部署'],['engine','推理引擎'],['gateway','API 网关'],['tunnel','网页连接']]
 },
 qwen4:{
  id:'qwen4',shortTag:'Q4',name:'Qwen4-35B-A3B',subtitle:'Strata 0.2.27 (q4_lite 三档 + MTP) · Unsloth GGUF 1M/视觉',requiresDrive:false,
  defaultModelName:'qwen4-35b-a3b-balanced',
  accelerators:['T4','L4','A100','H100','G4'],defaultGPU:'L4',
  variantLabel:'量化与引擎',
  variants:[
   {id:'strata_balanced',label:'Strata 0.2.27 Balanced + MTP (22.6 GB · 96.8% 甜点推荐 · 512K)',accelerators:['L4','A100','H100','G4'],defaultGPU:'L4',contextValues:[65536,131072,262144,524288],defaultContext:131072,supportsLoop:true},
   {id:'strata_ultra',label:'Strata 0.2.27 Ultra + MTP (28.1 GB · 97.6% 近无损 · 512K)',accelerators:['L4','A100','H100','G4'],defaultGPU:'A100',contextValues:[65536,131072,262144,524288],defaultContext:262144,supportsLoop:true},
   {id:'strata_compact',label:'Strata 0.2.27 Compact + MTP (11.5 GB · 89.3% · T4 15GB 可启)',accelerators:['T4','L4','A100','H100','G4'],defaultGPU:'T4',contextValues:[65536,131072,262144,524288],defaultContext:131072,supportsLoop:true},
   {id:'gguf_iq4xs',label:'Unsloth UD-IQ4_XS + Engram/MTP + 视觉 (20.5 GB · 1M 上下文)',accelerators:['L4','A100','H100','G4'],defaultGPU:'L4',contextValues:[65536,131072,262144,524288,1048576],defaultContext:131072},
   {id:'gguf_q4xl',label:'Unsloth UD-Q4_K_XL + Engram/MTP + 视觉 (24.7 GB · 1M 上下文)',accelerators:['L4','A100','H100','G4'],defaultGPU:'A100',contextValues:[65536,131072,262144,524288,1048576],defaultContext:262144},
   {id:'gguf_q3xl',label:'Unsloth UD-Q3_K_XL + Engram/MTP + 视觉 (19.4 GB · 1M 上下文)',accelerators:['L4','A100','H100','G4'],defaultGPU:'L4',contextValues:[65536,131072,262144,524288,1048576],defaultContext:131072}
  ],
  contexts:[[65536,'65K'],[131072,'131K (默认)'],[262144,'262K'],[524288,'524K'],[1048576,'1M (原生)']],defaultContext:131072,
  gpuMatrix:[
   {gpu:'T4',fit:'supported',badge:'轻量保底 · Compact',recommendedVariant:'strata_compact',recommendedContext:131072,speed:'11.49 GB Compact + MTP (0.38 GB) 可装入 15 GB 显存，11.52 GB PLE-Q4 零显存驻留/按需读取',contextSweetSpot:'65K ~ 131K（仅支持 strata_compact；追求高精度建议 L4+ 跑 Balanced/Ultra）',summary:'约 1.24 CU/h 即可启动 Qwen4-35B-A3B，仅支持 strata_compact。'},
   {gpu:'L4',fit:'recommended',badge:'性价比推荐 · Balanced',recommendedVariant:'strata_balanced',recommendedContext:131072,speed:'Strata Balanced (96.8% 一致率) + MTP 无损提速；超出显存部分自动由内存/硬盘按需加载',contextSweetSpot:'65K ~ 262K（最高 512K）；若需 1M 上下文或识图请选 Unsloth UD-IQ4_XS',summary:'22.5 GB 显存配 Strata Balanced (22.64 GB) + PLE-Q4 效果与性价比最佳，免编译秒级就绪。'},
   {gpu:'A100',fit:'recommended',badge:'全速推荐 · Ultra / 全 GPU Engram',recommendedVariant:'strata_ultra',recommendedContext:262144,speed:'Strata Ultra (97.6%) + PLE-Q8_0 常驻（可选 Loop 2 steps），或 Unsloth UD-Q4_K_XL @ 262K 自动全 GPU Engram + --no-mmproj-offload + MTP×3',contextSweetSpot:'131K ~ 512K（需 1M 或识图选 Unsloth GGUF；与 G4 仅差 ~1.8 CU/h，长上下文首选 G4）',summary:'40 GB 显存下 Strata Ultra 全常驻且 PLE 升级 Q8_0；GGUF 通过卸载 mmproj 腾出 1.24 GB 稳装全 GPU Engram 与 CUDA Graph。'},
   {gpu:'H100',fit:'supported',badge:'旗舰 · Ultra 512K',recommendedVariant:'strata_ultra',recommendedContext:524288,speed:'Strata Ultra + PLE-Q8_0 + MTP 满带宽极速首字与长文吞吐',contextSweetSpot:'262K ~ 512K（或切 Unsloth UD-Q4_K_XL 跑 1M 上下文与视觉识图）',summary:'80 GB 显存全常驻 Ultra 与 512K int8 KV Cache 无压力。'},
   {gpu:'G4',fit:'recommended',badge:'同成本强推荐 · 96GB 全显存 1M',recommendedVariant:'gguf_q4xl',recommendedContext:1048576,speed:'Blackwell 1792 GB/s 带宽：UD-Q4_K_XL + Engram 全显存常驻 + q8_0 KV + MTP×3 + batch 4096 预填充',contextSweetSpot:'262K ~ 1M 原生上下文 / 视觉，或 Strata Ultra 512K（~10 CU/h，比 A100 更高性价比）',summary:'CU 费率与 A100 (~8.16 CU/h) 接近但显存翻倍至 96 GB、带宽高 ~15%，长上下文重负载比 A100 更值。'}
  ],
  modelHint:'Strata 0.2.27 预编译 strata-q4-lite（免编译）：Compact/Balanced/Ultra + MTP 最高 512K（可选 Loop 2 steps 提升复杂推理但会关闭 MTP 提速，T4 可跑 Compact）；需 1M 上下文或识图请选 Unsloth GGUF。',
  deployDesc:'Strata 模式下载官方预编译 strata-q4-lite-0.1.74、三档 .strata 权重、PLE-Q4/Q8_0（60GB+ 内存自动选 Q8_0）与 MTP.strata 或可选 Loop (2 steps) 适配器；GGUF 模式使用 llama.cpp CUDA 12（b12977+）+ mmproj + MTP（A100/G4/H100 全 GPU Engram 跑满 CUDA Graph + MTP×3/p-min 0.50，A100/L4 自动启用 --no-mmproj-offload 省 1.24 GB 显存），全部免 Drive。',
  apiEndpoints:'支持 OpenAI (<code>/v1/chat/completions</code>、<code>/v1/models</code>) 与 Anthropic (<code>/v1/messages</code>)，支持 Hybrid Thinking（<code>xhigh</code>/<code>high</code>/<code>low</code>/<code>off</code>）；Unsloth GGUF 档位还支持视觉识图与 1M 上下文。API 接口仅使用独立 Token 鉴权。',
  logs:[['deployment','部署'],['engine','Strata / llama.cpp'],['gateway','API 网关'],['tunnel','网页连接']]
 },
 inkling2:{
  id:'inkling2',shortTag:'IK2',name:'Inkling-2-Mini',subtitle:'Strata 0.2.27 (SQ-20/15 + DFlash2) · GGUF + DSpark · 视觉推理',requiresDrive:false,
  defaultModelName:'inkling-2-mini-sq-20',
  accelerators:['L4','A100','H100','G4'],defaultGPU:'A100',
  variantLabel:'引擎与权重',
  variants:[
   {id:'sq20',label:'Strata SQv2-20 + DFlash2 (19.4 GB · A100/H100/G4)',accelerators:['A100','H100','G4']},
   {id:'sq15',label:'Strata SQ-15 + DFlash2 (14.3 GB · L4 推荐)',accelerators:['L4','A100','H100','G4']},
   {id:'gguf',label:'Unsloth UD-Q4_K_XL + DSpark (18.8 GB · llama.cpp)',accelerators:['L4','A100','H100','G4']}
  ],
  contexts:[[32768,'32K'],[65536,'65K (推荐)'],[131072,'131K'],[262144,'262K']],defaultContext:65536,
  gpuMatrix:[
   {gpu:'L4',fit:'recommended',badge:'L4 推荐 · SQ-15 / GGUF',recommendedVariant:'sq15',recommendedContext:65536,speed:'SQ-15 Strata 原生加速 / UD-Q4_K_XL ~43 tok/s',contextSweetSpot:'32K ~ 65K（SQ-20 19.4 GB 对 L4 偏紧已禁用）',summary:'优先选 Strata SQ-15 (14.3 GB) 或 Unsloth GGUF+DSpark，22.5 GB 显存稳定不爆显存。'},
   {gpu:'A100',fit:'recommended',badge:'最佳性能拍档 · SQv2-20',recommendedVariant:'sq20',recommendedContext:65536,speed:'Strata SQv2-20 + DFlash2 在 Colab A100 80GB 实测中位 ~320 tok/s，40GB 稳定高速',contextSweetSpot:'32K ~ 65K（长上下文超过 ~60K 后接受率下降会掉速）',summary:'Inkling-2-Mini 综合速度与 CU 成本的最佳搭配，默认一键首选。'},
   {gpu:'H100',fit:'supported',badge:'长上下文极速 · 131K',recommendedVariant:'sq20',recommendedContext:131072,speed:'300+ tok/s 档位且 65K~131K 掉速明显更缓',contextSweetSpot:'65K ~ 131K 长上下文稳定高速',summary:'80 GB 显存提供极充裕 KV Cache 与带宽余量，适合长上下文连续交互。'},
   {gpu:'G4',fit:'supported',badge:'96GB 极限长上下文',recommendedVariant:'sq20',recommendedContext:131072,speed:'Strata SQv2-20 与 GGUF+DSpark 均全速运行',contextSweetSpot:'131K ~ 262K 超长上下文余量充裕',summary:'适合极端长上下文场景；单路常规使用 A100 性价比更高。'}
  ],
  modelHint:'A100 80GB 选 Strata SQv2-20 极速最高；L4 选 Strata SQ-15 或 GGUF+DSpark，无需 Drive。',
  deployDesc:'Strata 模式下载官方 Strata 0.2.27（控制面 0.1.74.4 / 引擎 0.1.73）与 SQv2-20/SQ-15 + Vision + DFlash2 权重；GGUF 模式使用官方 llama.cpp CUDA 12 + Unsloth UD-Q4_K_XL + mmproj + DSpark + ngram 查找，全部免 Drive。',
  apiEndpoints:'支持 OpenAI (<code>/v1/chat/completions</code>、<code>/v1/models</code>) 与 Anthropic (<code>/v1/messages</code>)，支持视觉输入，API 接口仅使用独立 Token 鉴权。',
  logs:[['deployment','部署'],['engine','Strata / 推理引擎'],['gateway','API 网关'],['tunnel','网页连接']]
 },
 whisper:{
  id:'whisper',shortTag:'ASR',name:'Faster-Whisper',subtitle:'批量音视频转写 · ~10x 速 · SRT/VTT/TXT/API',requiresDrive:false,
  defaultModelName:'faster-whisper-large-v3-turbo',
  accelerators:['T4','L4','A100','H100','G4'],defaultGPU:'T4',
  variantLabel:'识别模型',
  variants:[
   {id:'large-v3-turbo',label:'large-v3-turbo · 极速推荐 (~1.6 GB)',accelerators:['T4','L4','A100','H100','G4']},
   {id:'large-v3',label:'large-v3 · 最高精度 (~3.1 GB)',accelerators:['T4','L4','A100','H100','G4']},
   {id:'medium',label:'medium · 超轻量 (~1.5 GB)',accelerators:['T4','L4','A100','H100','G4']}
  ],
  gpuMatrix:[
   {gpu:'T4',fit:'recommended',badge:'保底秒开 · 性价比之王',cuHourly:'~1.24 CU/h',recommendedVariant:'large-v3-turbo',speed:'约 10x 实时速转写（100h 音频约 11~12 CU）',contextSweetSpot:'字幕制作、播客/会议转写与双卡保底',summary:'15 GB 显存秒开且费用最低，日常转写首选。'},
   {gpu:'L4',fit:'recommended',badge:'更高吞吐 · ~15x 速',cuHourly:'~2.33 CU/h',recommendedVariant:'large-v3-turbo',speed:'FP16 并发提速',contextSweetSpot:'large-v3 大批量音视频字幕库',summary:'22.5 GB 显存轻松容纳 large-v3，长片转写更快。'},
   {gpu:'A100',fit:'supported',badge:'高速吞吐',cuHourly:'~8.16 CU/h',recommendedVariant:'large-v3',speed:'ultra-fast 批量处理',contextSweetSpot:'大规模媒体文件快速批转',summary:'抢到 A100 后可复用顺带批处理音视频；单独转写选 T4/L4 更省 CU。'},
   {gpu:'H100',fit:'supported',badge:'Ultra 高并发',cuHourly:'~18 CU/h',recommendedVariant:'large-v3',speed:'Ultra 旗舰高速批转',contextSweetSpot:'已开 H100 时复用批量字幕处理',summary:'Ultra 账号若已开启 H100 可直接复用转写；日常选 T4/L4 更划算。'},
   {gpu:'G4',fit:'supported',badge:'大模型顺带可用',cuHourly:'~10 CU/h',recommendedVariant:'large-v3',speed:'满速批量转写',contextSweetSpot:'已开 G4 时复用',summary:'适合已开 G4 后顺带运行。'}
  ],
  modelHint:'支持网页拖拽上传生成 SRT/VTT/TXT，也兼容 OpenAI Audio API，全部免 Drive。',
  deployDesc:'自动安装 faster-whisper 并加载所选权重到临时盘，直接暴露网页工作台与 /v1/audio/transcriptions 接口，无需 Google Drive。',
  apiEndpoints:'支持 <code>/v1/models</code> 与 <code>POST /v1/audio/transcriptions</code>（multipart 上传，支持 <code>json/srt/vtt/text</code>），仅使用独立 Token 鉴权。',
  logs:[['deployment','部署'],['gateway','服务与 API'],['tunnel','网页连接']]
 },
 upscaler:{
  id:'upscaler',shortTag:'SR',name:'视频超分修复',subtitle:'Real-ESRGAN x4v3 + NVENC 管道零落盘直出 1080p/4K',requiresDrive:false,
  defaultModelName:'realesr-general-x4v3',
  accelerators:['T4','L4','A100','H100','G4'],defaultGPU:'L4',
  variantLabel:'超分模型',
  variants:[
   {id:'x4v3',label:'realesr-general-x4v3 · 通用写实/人像（可调降噪）',accelerators:['T4','L4','A100','H100','G4']},
   {id:'anime',label:'realesr-animevideov3 · 动漫与二创线条增强',accelerators:['T4','L4','A100','H100','G4']}
  ],
  gpuMatrix:[
   {gpu:'T4',fit:'supported',badge:'轻量保底 · 480p',cuHourly:'~1.24 CU/h',recommendedVariant:'x4v3',speed:'720p→1080p 较 L4 慢，适合先保底或 2 秒试跑',contextSweetSpot:'短片段测试、轻量放大',summary:'内建 batch=1 显存保守策略不 OOM，重活建议换 L4 反而更省 CU。'},
   {gpu:'L4',fit:'recommended',badge:'综合最省 · 实测 ~0.12 CU/条',cuHourly:'~2.33 CU/h',recommendedVariant:'x4v3',speed:'30 秒 720p→1080p 约 98 秒，NVENC 管道直出',contextSweetSpot:'720p→1080p / 4K 流水线修复',summary:'速度比 T4 快 5 倍以上，单位产出单元更低，综合首选。'},
   {gpu:'A100',fit:'recommended',badge:'4K 批量高速',cuHourly:'~8.16 CU/h',recommendedVariant:'x4v3',speed:'更高 FP16 吞吐，4K 高帧率加速显著',contextSweetSpot:'4K 超分、60fps 视频批修',summary:'40 GB 显存轻松处理高分辨率高帧率素材。'},
   {gpu:'H100',fit:'supported',badge:'Ultra 极速精修',cuHourly:'~18 CU/h',recommendedVariant:'x4v3',speed:'FP16 极限吞吐，4K 60fps 大批量提速明显',contextSweetSpot:'Ultra 账号高分辨率长片批量精修',summary:'Ultra 旗舰显存与算力充沛；日常 1080p 修复用 L4 单位成本更低。'},
   {gpu:'G4',fit:'supported',badge:'高分辨率充裕',cuHourly:'~10 CU/h',recommendedVariant:'x4v3',speed:'96 GB 显存连续直出无压力',contextSweetSpot:'长片连续修复',summary:'单价较高，适合已抢到 G4 后快速批处理。'}
  ],
  modelHint:'通过 ffmpeg 逐帧流进显存再直接 h264_nvenc 编码保留原音轨，零中间帧落地且支持 2 秒试跑，免 Drive。',
  deployDesc:'下载官方 Real-ESRGAN .pth 权重，使用轻量纯 PyTorch SRVGGNetCompact + ffmpeg/NVENC 管道推流编码，无需 Drive。',
  apiEndpoints:'支持 <code>/v1/models</code>、<code>POST /v1/upscale/jobs</code>、<code>GET /v1/upscale/jobs/{id}</code> 与 <code>/download</code>，仅使用独立 Token 鉴权。',
  logs:[['deployment','部署'],['gateway','超分与编码'],['tunnel','网页连接']]
 },
 h3image:{
  id:'h3image',shortTag:'H3I',name:'MiniMax-H3-Image',subtitle:'33B · 6步原生4K (16MP) · 135 GB (与 H3 共享省 67G)',requiresDrive:false,
  defaultModelName:'MiniMaxAI/MiniMax-H3-Image',
  accelerators:['L4','A100','H100','G4'],defaultGPU:'G4',
  gpuMatrix:[
   {gpu:'L4',fit:'supported',badge:'分层卸载可用 · 2K',speed:'22.5 GB 显存自动开启 Group Offloading + NVMe 分层卸载，出图较慢可出 2K',contextSweetSpot:'2048×2048 轻量试画与偶发单张修图',summary:'L4 可借助 Diffusers leaf_level NVMe 分层卸载运行 33B 管线；重度 4K 商业出图强烈建议 G4。'},
   {gpu:'A100',fit:'supported',badge:'40GB 稳定运行 · 4K 块解码',speed:'40 GB 显存启用分层卸载 + VAE Tiling 防 OOM，支持原生 4K 多参考图编辑',contextSweetSpot:'2K ~ 4K 原生生成与双图指令修图',summary:'40 GB 显存明显加快 DiT 推理；G4 仅高 ~1.8 CU/h 但享 96 GB 显存 + 176 GB 内存热备更值。'},
   {gpu:'H100',fit:'supported',badge:'80GB 旗舰内存热备',speed:'80 GB 显存 + 大内存触发官方 ComponentsManager 内存热备轮换，6 步极速直出',contextSweetSpot:'大批量 4K/16MP 商业海报与高并发',summary:'High-RAM H100 跑满 BF16 ComponentsManager，CU 单价高于 G4。'},
   {gpu:'G4',fit:'recommended',badge:'官方推荐 · ComponentsManager',speed:'96 GB Blackwell + 176 GB DDR5 内存开启官方 ComponentsManager 自动热备轮换，6 步原生 4K 秒级切换',contextSweetSpot:'4K/16MP 超宽海报、双语排版与 1~2 张参考图指令修图',summary:'最适合 33B DiT + 32B VLM 编码器的主机配置，若本地/云盘已存在 MiniMax-H3 权重自动零拷贝复用 66.7 GB 编码器。'}
  ],
  deployDesc:'自动升级 diffusers>=0.43.0 并构建本地零拷贝软链组装目录，G4 启用官方 ComponentsManager 内存热备，A100/L4 启用 leaf_level 分层卸载与 VAE Tiling，无需 Drive。',
  apiEndpoints:'支持 <code>/v1/models</code>、<code>POST /v1/images/generations</code> 与 <code>POST /v1/images/edits</code>（6 步原生 2K/4K，支持 1~2 张参考图 <code><Picture 1></code> / <code><Picture 2></code>），仅使用独立 Token 鉴权。',
  logs:[['deployment','部署'],['gateway','生图与 API'],['tunnel','网页连接']]
 },
 qwenimage:{
  id:'qwenimage',shortTag:'QWI',name:'Qwen-Image-2.1',subtitle:'旗舰文生图与多图指令修图 · 30.9 GB BF16',requiresDrive:false,
  defaultModelName:'Qwen/Qwen-Image-2.1',
  accelerators:['L4','A100','H100','G4'],defaultGPU:'A100',
  gpuMatrix:[
   {gpu:'L4',fit:'supported',badge:'分层加载 · 省 CU',speed:'DiffSynth 自动按 22.5 GB 显存上限按需换入 DiT/编码器，适合低成本出图',contextSweetSpot:'1024×1024 文生图与单/双图自然语言修图',summary:'30.9 GB BF16 在 L4 上通过 DiffSynth 分层显存管理稳跑，换图时略有换入开销。'},
   {gpu:'A100',fit:'recommended',badge:'全量常驻推荐 · ~40 步极快',speed:'40 GB 显存一次性容纳 30.9 GB 全权重与激活，激活大显存常驻加速 0 卸载',contextSweetSpot:'高频文生图、双语排版与双图主体融合修图',summary:'权重全驻留显存免去模块反复换出，出图速度与 CU 成本平衡最佳；默认推荐。'},
   {gpu:'H100',fit:'supported',badge:'80GB 旗舰吞吐',speed:'BF16 算力峰值极快，全模块显存锁定',contextSweetSpot:'批量商业海报渲染与 API 高并发',summary:'算力最强但 CU 单价高；单人常规创作推荐 A100 或 G4。'},
   {gpu:'G4',fit:'recommended',badge:'96GB 充裕全速',speed:'Blackwell 高带宽全显存常驻 + 大分辨率充裕激活空间',contextSweetSpot:'3:2 / 16:9 商业大图与多图融合批处理',summary:'CU 费率与 A100 接近，显存更宽裕、高分辨率修图无压力。'}
  ],
  deployDesc:'自动安装 DiffSynth-Studio 并以 16 线程 aria2c 拉取 Qwen/Qwen-Image-2.1（30.9 GB BF16），暴露中文生图工作台与 OpenAI Images API，无需 Drive。',
  apiEndpoints:'支持 <code>/v1/models</code>、<code>POST /v1/images/generations</code> 与 <code>POST /v1/images/edits</code>（支持 multipart 多图上传及 base64），仅使用独立 Token 鉴权。',
  logs:[['deployment','部署'],['gateway','生图与 API'],['tunnel','网页连接']]
 },
 zimage:{
  id:'zimage',shortTag:'ZIT',name:'Z-Image-Turbo',subtitle:'8 步极速写实生图与重绘 · 30.6 GB BF16',requiresDrive:false,
  defaultModelName:'Tongyi-MAI/Z-Image-Turbo',
  accelerators:['L4','A100','H100','G4'],defaultGPU:'L4',
  gpuMatrix:[
   {gpu:'L4',fit:'recommended',badge:'日常推荐 · 8步省 CU',speed:'8 步蒸馏采样极其轻量，22.5 GB 显存配 DiffSynth 分层管理即可快速出片',contextSweetSpot:'1024×1024 人像摄影、中英文海报与图生图重绘',summary:'约 2.33 CU/h 即可跑 Z-Image-Turbo 8 步极速出图，性价比首选。'},
   {gpu:'A100',fit:'recommended',badge:'全常驻 · 秒级连抽',speed:'40 GB 显存完全容纳 30.6 GB BF16 权重，8 步单张秒级完成',contextSweetSpot:'连续批量抽卡与实时 OpenAI Images API 网关',summary:'全常驻无换入开销，连抽多张或对外提供 API 响应最快。'},
   {gpu:'H100',fit:'supported',badge:'Ultra 极速连抽',speed:'8 步极限算力吞吐',contextSweetSpot:'高并发 API 服务或批量物料生产',summary:'Ultra 账号高并发首选；个人日常开 L4 或 A100 更划算。'},
   {gpu:'G4',fit:'supported',badge:'96GB 全常驻',speed:'Blackwell 96 GB 显存全常驻秒级出图',contextSweetSpot:'高分辨率图生图重绘与并发调用',summary:'性能充沛，抢不到 L4/A100 时可作为高性价比大显存替代。'}
  ],
  deployDesc:'自动安装 DiffSynth-Studio 并拉取 Tongyi-MAI/Z-Image-Turbo（30.6 GB BF16），暴露中文生图工作台与 OpenAI Images API，无需 Drive。',
  apiEndpoints:'支持 <code>/v1/models</code>、<code>POST /v1/images/generations</code> 与 <code>POST /v1/images/edits</code>（支持 denoising_strength 重绘幅度），仅使用独立 Token 鉴权。',
  logs:[['deployment','部署'],['gateway','生图与 API'],['tunnel','网页连接']]
 }
};
const MACHINE_SPECS={
 T4:{vram:'15 GB',cuHourly:'~1.24 CU/h',badge:'15 GB · ~1.24 CU/h · 秒开'},
 L4:{vram:'22.5 GB',cuHourly:'~2.33 CU/h',badge:'22.5 GB · ~2.33 CU/h · 首选'},
 A100:{vram:'40 GB',cuHourly:'~8.16 CU/h',badge:'40 GB · ~8.16 CU/h · 高速'},
 H100:{vram:'80 GB',cuHourly:'~18 CU/h',badge:'80 GB · ~18 CU/h · Ultra 旗舰'},
 G4:{vram:'96 GB',cuHourly:'~10 CU/h',badge:'96 GB · ~10 CU/h · Blackwell'}
};
function serviceSpec(id){return SERVICE_CATALOG[id||'toybox']||SERVICE_CATALOG.toybox}
function currentServiceSpec(r){return serviceSpec(r?.serviceType)}
function renderInlineCode(el,markup){
 if(!el)return;
 el.replaceChildren();
 const text=String(markup||'').replace(/<\/?code>/g,'`');
 const parts=text.split('`');
 parts.forEach((part,idx)=>{
  if(!part)return;
  if(idx%2===1){const c=document.createElement('code');c.textContent=part;el.append(c)}
  else el.append(document.createTextNode(part));
 });
}
let serviceSnapshot=null,servicePollBusy=false,servicePollPromise=null,ruleDirty=false,guardDirty=false,confirmPending=false,machineConfigGeneration=0,driveAuthGeneration=0,driveAuthPending=false,driveAuthPreparing=false,driveAuthID='',driveIsConnected=false,driveAccountMismatch=false,driveFolderID='',lastDriveStatus=null,webAccessReady=false,webAccessRuntime='',tunnelURLDirty=false,tunnelStatusLoaded=false,tunnelFeedbackAt=0;
function setSelectValue(sel,val,formatLabel){
 if(!sel)return;
 const s=String(val);
 if(typeof sel.addOption==='function'){
  sel.addOption(s,formatLabel?formatLabel(s):s);
  if(sel.value!==s)sel.value=s;
  return;
 }
 if(!Array.from(sel.options).some(o=>o.value===s)){const o=document.createElement('option');o.value=s;o.textContent=formatLabel?formatLabel(s):s;sel.append(o)}
 sel.value=s;
}
const serviceStates={stopped:'未启动',allocated:'机器已唤醒',allocating:'申请中',uncertain:'申请待核对',installing:'部署中',starting:'启动中',online:'在线',draining:'等待任务完成',backing_up:'保存中',backup_ready:'备份就绪',releasing:'释放中',failed:'部署失败',disconnected:'连接异常',lost:'实例已结束'};
function serviceDate(value){const d=new Date(value);return !value||d.getFullYear()<2000?'尚未记录':d.toLocaleString('zh-CN')}
let serviceRead=call,driveStatusPollBusy=false,webAccessPollBusy=false,progressPollBusy=false;
async function syncServiceCatalog(){
 try{
  const list=await serviceRead('ServiceCatalog');
  if(!Array.isArray(list)||!list.length)return;
  for(const item of list){
   if(!item||!item.id)continue;
   const cur=SERVICE_CATALOG[item.id]||{id:item.id};
   cur.name=item.name||cur.name;
   cur.shortTag=item.shortTag||cur.shortTag;
   cur.subtitle=item.subtitle||cur.subtitle;
   if(item.requiresDrive!==undefined)cur.requiresDrive=!!item.requiresDrive;
   if(Array.isArray(item.accelerators)&&item.accelerators.length)cur.accelerators=item.accelerators;
   if(item.defaultGPU)cur.defaultGPU=item.defaultGPU;
   if(Array.isArray(item.variants)&&item.variants.length)cur.variants=item.variants;
   if(Array.isArray(item.contextValues)&&item.contextValues.length){
    const labelMap=new Map((cur.contexts||[]).map(([v,l])=>[v,l]));
    cur.contexts=item.contextValues.map(v=>[v,labelMap.get(v)||formatCtxLabel(v)]);
   }
   if(item.defaultContext)cur.defaultContext=item.defaultContext;
   if(Array.isArray(item.gpuMatrix)&&item.gpuMatrix.length)cur.gpuMatrix=item.gpuMatrix;
   if(Array.isArray(item.logs)&&item.logs.length)cur.logs=item.logs.map(l=>[l.id,l.label]);
   SERVICE_CATALOG[item.id]=cur;
  }
  if(serviceSnapshot)applyServiceControls();
 }catch{}
}
async function serviceStatus(force=false){if(servicePollBusy){if(!force||!servicePollPromise)return;try{await servicePollPromise}catch{}if(servicePollBusy)return}servicePollBusy=true;const task=(async()=>{const machineGeneration=machineConfigGeneration,driveGeneration=driveAuthGeneration;try{const r=await serviceRead('ServiceStatus');const staleConfig=machineGeneration!==machineConfigGeneration;if(staleConfig&&serviceSnapshot){r.accelerator=serviceSnapshot.accelerator||'L4';r.serviceType=serviceSnapshot.serviceType||'toybox';r.variant=serviceSnapshot.variant||'';r.contextLength=serviceSnapshot.contextLength||0;r.loopEnabled=!!serviceSnapshot.loopEnabled;r.allocPolicy=serviceSnapshot.allocPolicy;r.guard=serviceSnapshot.guard;r.rule=serviceSnapshot.rule;r.requiresDrive=serviceSnapshot.requiresDrive;r.modelName=serviceSnapshot.modelName;r.anthropicURL=serviceSnapshot.anthropicURL}serviceSnapshot=r;const spec=currentServiceSpec(r),reqDrive=r.requiresDrive!==undefined?!!r.requiresDrive:spec.requiresDrive;$('serviceState').textContent=serviceStates[r.state]||r.state||'未启动';$('serviceState').dataset.state=r.state;$('serviceMessage').textContent=r.message||(reqDrive?'先选择机器类型并唤醒，再连接 Drive 并部署服务。机器唤醒后即开始计费。':'选择机器类型与模型参数后即可唤醒并部署 '+spec.name+'。机器唤醒后即开始计费。');$('serviceRuntime').textContent=r.runtime||'尚未分配';$('serviceHeartbeat').textContent=serviceDate(r.heartbeat);$('serviceBackup').textContent=reqDrive?serviceDate(r.backupTime):'无需 Drive 备份';$('serviceNext').textContent=r.next||'未启用';if(lastDriveStatus)applyDriveStatus(lastDriveStatus);else if(!reqDrive&&$('driveBadge'))$('driveBadge').textContent='当前服务无需 Drive';$('openToybox').disabled=!r.url||!r.runtime||r.stopRequested;$('stopToybox').disabled=!r.runtime||r.stopRequested;$('startToybox').disabled=!r.manager||(reqDrive&&!r.drive);$('retryToybox').disabled=!r.runtime||r.stopRequested;if(!ruleDirty&&!staleConfig){$('ruleStart').value=r.rule.start;$('ruleEnd').value=r.rule.end;$('ruleZone').value=r.rule.zone;$('ruleEnabled').checked=r.rule.enabled;document.querySelectorAll('[name=weekday]').forEach(el=>el.checked=r.rule.days?.includes(Number(el.value)))}if(!guardDirty&&!staleConfig&&$('guardIdleEnabled')){const g=r.guard||{};$('guardIdleEnabled').checked=!!g.idleStopEnabled;setSelectValue($('guardIdleMinutes'),g.idleStopMinutes||30,v=>`空闲满 ${v} 分钟自动释放`);$('guardMaxEnabled').checked=!!g.maxRuntimeEnabled;setSelectValue($('guardMaxHours'),g.maxRuntimeHours||6,v=>`开机满 ${v} 小时自动释放`)}renderGuardSummary(r.guard);$('rulePreview').textContent=r.next||'规则未启用';applyServiceControls();if(currentView==='services'&&typeof ensureServiceResources==='function')ensureServiceResources();renderStartupDiagnostics(r);
 if(!driveStatusPollBusy){driveStatusPollBusy=true;serviceRead('DriveStatus').then(d=>{if(driveGeneration===driveAuthGeneration)applyDriveStatus(d)}).catch(e=>{$('driveMessage').textContent='Drive 状态读取失败：'+String(e.message||e)}).finally(()=>{driveStatusPollBusy=false})}
 if(currentView==='services'&&!document.hidden){
  if(!webAccessPollBusy){webAccessPollBusy=true;updateWebAccessStatus(r).finally(()=>{webAccessPollBusy=false})}
  updateDeploymentProgress(r);
  if($('serviceAutoLogs').checked&&!$('servicePaneLogs').hidden)loadServiceLogs(true);
 }
 }catch(e){$('serviceMessage').textContent=String(e.message||e)}finally{servicePollBusy=false;if(servicePollPromise===task)servicePollPromise=null}})();servicePollPromise=task;return task}

$('servicesNav').onclick=()=>{setView('services');serviceStatus()};$('automationNav').onclick=()=>{setView('automation');serviceStatus()};
$('serviceRefresh').onclick=()=>run(async()=>{await call('RefreshService');await serviceStatus()});
function selectServiceTab(name){for(const tab of document.querySelectorAll('.services-tab')){const on=tab.dataset.tab===name;tab.classList.toggle('active',on);tab.setAttribute('aria-selected',String(on))}for(const pane of document.querySelectorAll('[data-service-pane]'))pane.hidden=pane.dataset.servicePane!==name;if(name==='logs')loadServiceLogs(true)}
document.querySelectorAll('.services-tab').forEach(tab=>tab.onclick=()=>selectServiceTab(tab.dataset.tab));
function updateOffPeakBanner(){
 const utc8=new Date(Date.now()+8*3600*1000);
 let h=utc8.getUTCHours(),m=utc8.getUTCMinutes();
 try{
  const parts=new Intl.DateTimeFormat('en-US',{timeZone:'Asia/Shanghai',hour:'2-digit',minute:'2-digit',hour12:false}).formatToParts(new Date());
  const ph=Number(parts.find(p=>p.type==='hour')?.value);
  const pm=Number(parts.find(p=>p.type==='minute')?.value);
  if(Number.isFinite(ph)&&Number.isFinite(pm)){h=ph%24;m=pm}
 }catch{}
 const mins=h*60+m,hhmm=String(h).padStart(2,'0')+':'+String(m).padStart(2,'0');
 const inMorning=mins>=360&&mins<660;
 const inAfternoon=mins>=840&&mins<1200;
 const good=inMorning||inAfternoon;
 const nextHint=mins<360?'06:00':(mins<840?'14:00':'次日 06:00');
 const banner=$('offPeakBanner'),badge=$('offPeakBadge'),text=$('offPeakText'),autoHint=$('autoOffPeakHint');
 const msg=good
  ?`北京时间 ${hhmm}（错峰窗口）：对应欧美深夜，L4 / A100 / G4 抢卡成功率高；建议先抢到卡再部署服务。`
  :`北京时间 ${hhmm}（非错峰高峰）：建议开启多卡顺位队列或 T4 保底，下一个高成功率错峰窗口为 ${nextHint}。`;
 if(banner){banner.dataset.window=good?'good':'peak'}
 if(badge){badge.textContent=good?'错峰好抢':'高峰建议队列'}
 if(text){text.textContent=msg}
 if(autoHint){autoHint.textContent=(good?'当前处于错峰好抢窗口（06:00–11:00 / 14:00–20:00）。':'当前处于欧美高峰，建议配合多卡队列或等待 '+nextHint+'。')+' 错峰窗口：北京时间 06:00–11:00、14:00–20:00。'}
}
function renderGuardSummary(guard){
 const g=guard||{};
 const parts=[];
 if(g.idleStopEnabled)parts.push(`空闲 ${g.idleStopMinutes||30} 分自动回收`);
 if(g.maxRuntimeEnabled)parts.push(`满 ${g.maxRuntimeHours||6} 小时封顶`);
 const active=parts.length>0;
 const label=active?parts.join(' · '):'常驻保活（防回收）';
 if($('guardStatusBadge')){
  $('guardStatusBadge').textContent=active?('保险丝: '+label):'常驻保活';
  $('guardStatusBadge').dataset.active=String(active);
 }
 if($('guardPreview')){
  $('guardPreview').textContent=active?('已开启防漏电保险丝：'+parts.join('；')): '当前：常驻保活（空闲自动回收与最长时长均已关闭，保持一直可用）';
 }
}
function policyQueueAccels(acc,policy){
 const p=policy?.preset||'single';
 const map={l4_a100_g4:['L4','A100','G4'],t4_l4_a100_g4:['T4','L4','A100','G4'],l4_to_g4:['L4','A100','H100','G4'],a100_to_g4:['A100','H100','G4'],g4_to_l4:['G4','H100','A100','L4']};
 return map[p]||[acc];
}
async function fetchWakeUsageNote(acc,policy){
 const queue=policyQueueAccels(acc,policy);
 const isMulti=(policy?.preset||'single')!=='single';
 const rateText=isMulti
  ?`队列（${queue.join(' → ')}）参考消耗 ${queue.map(g=>`${g} ${MACHINE_SPECS[g]?.cuHourly||'未知'}`).join('、')}`
  :`${acc} 参考消耗 ${(MACHINE_SPECS[acc]?.cuHourly)||'以账号为准'}`;
 let u=lastUsageSnapshot,timerId=null;
 try{
  const timeoutPromise=new Promise((_,rej)=>{timerId=setTimeout(()=>rej(new Error('timeout')),1500)});
  const fresh=await Promise.race([serviceRead('Usage'),timeoutPromise]);
  if(fresh&&typeof fresh==='object'){u=fresh;lastUsageSnapshot=fresh}
 }catch{}finally{if(timerId!==null)clearTimeout(timerId)}
 if(u&&numeric(u.currentBalance)){
  const bal=u.currentBalance.toFixed(2);
  const low=u.currentBalance<5?`⚠️ 账号剩余算力仅 ${bal} CU（已偏低），请注意余量。`:`当前账号剩余 ${bal} CU。`;
  return `\n\n${low}${rateText}（扣费展示通常有数分钟延迟）。`;
 }
 return `\n\n${rateText}（计费展示通常有数分钟延迟）。`;
}
$('startToybox').onclick=async()=>{if(busy||confirmPending)return;confirmPending=true;try{const spec=currentServiceSpec(serviceSnapshot),reqDrive=serviceSnapshot?.requiresDrive!==undefined?!!serviceSnapshot.requiresDrive:spec.requiresDrive,outdated=isRemoteOutdated(serviceSnapshot),tunnelOnly=outdated&&serviceSnapshot?.remoteVersion===serviceSnapshot?.version&&!!serviceSnapshot?.namedTunnel,acc=serviceSnapshot?.accelerator||spec.defaultGPU,policy=serviceSnapshot?.allocPolicy||{preset:'single',maxRounds:1,intervalSec:30},isMultiPolicy=(policy.preset||'single')!=='single'||(policy.maxRounds||1)>1;const usageExtra=(!serviceSnapshot?.runtime)?await fetchWakeUsageNote(acc,policy):'';const title=tunnelOnly?'热升级并切换固定隧道？':outdated?'热升级原实例 '+spec.name+'？':(!serviceSnapshot?.runtime&&isMultiPolicy)?'按策略申请并启动 '+spec.name+'？':'启动 '+spec.name+'？';const detail=(tunnelOnly?'将原地热替换远端监督进程并切换为 Cloudflare Named Tunnel（不中断运行中的模型与服务），不申请新实例。':outdated?'将在任务空闲时原地热替换监督进程并更新网关（保留已下载模型与引擎），不申请新实例。':(!serviceSnapshot?.runtime&&isMultiPolicy?`尚无机器时将按队列【${allocPresetDisplay(policy)}】最多尝试 ${policy.maxRounds||3} 轮申请计费 GPU（自动跳过已占型号与无资格卡）；若抢到与当前服务不兼容的卡，可先在上方切换兼容服务再部署。`:'将使用 '+acc+'，尚无机器时会申请计费实例，并部署 '+spec.name+(reqDrive?'（下载约 60 GB 模型）':'')+'。已有同服务实例时复用；不会自动升级 GPU。网页与 API 均启用独立鉴权。'))+usageExtra;if(await confirmAction(title,detail))run(async()=>{await call('StartToybox',true);note(tunnelOnly?'正在热替换远端监督进程并切换 Cloudflare Named Tunnel；具体阶段会显示在部署区域。':outdated?'正在热升级原实例监督进程与网关；具体阶段会显示在部署区域。':'正在检查启动条件；具体阶段和错误会显示在部署区域。');await serviceStatus();if(currentView==='services')$('progressPhase').closest('.deployment-progress').scrollIntoView({block:'center'})})}finally{confirmPending=false}};
$('openToybox').onclick=()=>run(async()=>{await call('OpenToybox')});
$('copyToyboxURL').onclick=()=>run(async()=>{await call('CopyToyboxURL');note('服务访问地址已复制，登录时使用访问密码。')});
$('stopToybox').onclick=async()=>{const spec=currentServiceSpec(serviceSnapshot),reqDrive=serviceSnapshot?.requiresDrive!==undefined?!!serviceSnapshot.requiresDrive:spec.requiresDrive,empty=serviceSnapshot?.runtime&&!serviceSnapshot?.remoteRoot;const title=empty?'释放已唤醒的机器？':(reqDrive?'保存作品并释放 '+spec.name+'？':'停止并释放 '+spec.name+'？');const detail=empty?'这台机器尚未部署服务，正在计费。释放会丢失机器上的临时数据，确认释放？':(reqDrive?'停止接收新任务，等待已有任务完成，再保存到 Google Drive。只有校验成功才释放；失败时实例仍可能计费。':'停止接收新推理请求，等待活跃请求结束后立即释放计费实例。');if(await confirmAction(title,detail))run(async()=>{await call('StopToybox',true);await serviceStatus()})};
$('retryToybox').onclick=async()=>{const outdated=isRemoteOutdated(serviceSnapshot);const tunnelOnly=outdated&&serviceSnapshot?.remoteVersion===serviceSnapshot?.version&&!!serviceSnapshot?.namedTunnel;const title=tunnelOnly?'在原实例切换固定隧道？':outdated?'在原实例热升级部署？':'在原实例继续部署？';const detail=tunnelOnly?'将仅热替换远端监督进程并切换为 Cloudflare Named Tunnel，不中断运行中的模型与任务，不申请第二台实例。':outdated?'仅在任务空闲时热替换旧版监督进程并更新网关，保留已下载模型，不申请第二台实例。':'仅使用已记录的实例，不申请第二台。同版本监督进程仍在线时会拒绝重复部署；可先查看日志。';if(await confirmAction(title,detail))run(async()=>{await call('RetryToybox',true);await serviceStatus()})};
$('connectDrive').onclick=()=>beginDriveAuth();$('useEasyColabDrive').onclick=()=>run(async()=>{await call('UseEasyColabDrive');applyDriveStatus(await call('DriveStatus'));await serviceStatus();note('已使用 EasyColab 的 Drive 授权，可以唤醒并启动。')});$('cancelDriveLogin').onclick=()=>cancelDriveAuth();$('submitDriveCode').onclick=()=>submitDriveAuthCode();
$('openDriveFolder').onclick=()=>run(async()=>{note('正在定位或创建 Drive 保存目录…');await call('OpenDriveFolder');applyDriveStatus(await call('DriveStatus'));note('已打开保存目录。')});
$('serviceLogsRefresh').onclick=()=>run(()=>loadServiceLogs(false));
for(const id of ['ruleStart','ruleEnd','ruleZone','ruleEnabled']){if($(id))$(id).addEventListener('change',()=>{ruleDirty=true})}
document.querySelectorAll('[name=weekday]').forEach(el=>el.addEventListener('change',()=>{ruleDirty=true}));
for(const id of ['guardIdleEnabled','guardIdleMinutes','guardMaxEnabled','guardMaxHours']){if($(id))$(id).addEventListener('change',()=>{guardDirty=true})}
$('ruleForm').onsubmit=async e=>{e.preventDefault();const spec=currentServiceSpec(serviceSnapshot),reqDrive=serviceSnapshot?.requiresDrive!==undefined?!!serviceSnapshot.requiresDrive:spec.requiresDrive,isWeb=document.documentElement.dataset.mode==='web';const r={enabled:$('ruleEnabled').checked,days:Array.from(document.querySelectorAll('[name=weekday]:checked'),el=>Number(el.value)),start:$('ruleStart').value,end:$('ruleEnd').value,zone:$('ruleZone').value};if(r.enabled&&!await confirmAction('启用自动运行规则？','按选定日期和时区自动申请计费 '+(serviceSnapshot?.accelerator||spec.defaultGPU)+' 运行 '+spec.name+'，结束时等待任务'+(reqDrive?'并保存 Drive ':'')+'后释放。'+(isWeb?'仅 ColabStudio Web 服务运行且服务器可联网时执行':'仅 App 在菜单栏运行且 Mac 可联网时执行')+'，不补开错过的时段。'))return;machineConfigGeneration++;await run(async()=>{await call('SaveServiceRule',r,true);ruleDirty=false;await serviceStatus(true);note('规则已保存，从下一个开始时间执行。')})};
if($('guardStatusBadge'))$('guardStatusBadge').onclick=()=>{setView('automation');serviceStatus()};
if($('guardForm'))$('guardForm').onsubmit=async e=>{
 e.preventDefault();
 const g={
  idleStopEnabled:$('guardIdleEnabled').checked,
  idleStopMinutes:Number($('guardIdleMinutes').value)||30,
  maxRuntimeEnabled:$('guardMaxEnabled').checked,
  maxRuntimeHours:Number($('guardMaxHours').value)||6,
 };
 machineConfigGeneration++;
 await run(async()=>{
  await call('SaveServiceGuard',g);
  guardDirty=false;
  await serviceStatus(true);
  note(g.idleStopEnabled||g.maxRuntimeEnabled?'费用保险丝已生效。':'已关闭自动回收保险丝，保持常驻保活。');
 });
};
updateOffPeakBanner();
setInterval(updateOffPeakBanner,60000);
setView('services');
(async()=>{
 try{
  await status();
  await syncServiceCatalog();
  if(connected){await serviceStatus()}
  else{setView('account')}
 }catch(e){note(String(e))}
})();
let servicePollTick=0;
setInterval(()=>{servicePollTick++;if(!connected||document.hidden)return;const fast=!!(serviceSnapshot&&(serviceSnapshot.operating||serviceSnapshot.state==='allocating'));if((currentView==='services'||currentView==='automation')&&(fast||servicePollTick%2===0))serviceStatus()},2500);

function isRemoteOutdated(r){return !!(r&&r.runtime&&r.remoteRoot&&(r.remoteOutdated||(r.remoteVersion&&r.version&&r.remoteVersion!==r.version)))}
function syncLogKindSelect(spec){
 const sel=$('serviceLogKind'),cur=sel.value,wanted=spec.logs||SERVICE_CATALOG.toybox.logs;
 const curKey=Array.from(sel.options).map(o=>o.value).join(',');
 const nextKey=wanted.map(x=>x[0]).join(',');
 if(curKey!==nextKey){
  if(typeof sel.setOptions==='function'){
   sel.setOptions(wanted.map(([val,label])=>({value:val,label})));
  }else{
   sel.replaceChildren(...wanted.map(([val,label])=>{const o=document.createElement('option');o.value=val;o.textContent=label;return o}));
  }
  const nextVal=wanted.some(([val])=>val===cur)?cur:wanted[0][0];
  if(sel.value!==nextVal)sel.value=nextVal;
  serviceLogInstance='';
 }
}
function serviceSupportsGPU(serviceID,acc){
 const spec=serviceSpec(serviceID);
 return Array.isArray(spec.accelerators)?spec.accelerators.includes(acc):true;
}
function isServiceConfigCompatible(r,spec){
 const acc=r?.accelerator||spec.defaultGPU;
 if(!serviceSupportsGPU(spec.id,acc))return false;
 if(spec.variants?.length){
  const curVar=r?.variant||spec.variants[0].id;
  const v=spec.variants.find(item=>item.id===curVar);
  if(v&&Array.isArray(v.accelerators)&&!v.accelerators.includes(acc))return false;
 }
 return true;
}
function allocPresetDisplay(p){
 const preset=p?.preset||'single';
 if(preset==='l4_a100_g4')return 'Pro 友好：L4 → A100 → G4';
 if(preset==='t4_l4_a100_g4')return '含 T4 保底：T4 → L4 → A100 → G4';
 if(preset==='l4_to_g4')return 'L4 → A100 → H100 → G4';
 if(preset==='a100_to_g4')return 'A100 → H100 → G4';
 if(preset==='g4_to_l4')return 'G4 → H100 → A100 → L4';
 return '仅所选单卡';
}
function renderAllocPolicy(r,machineLocked){
 const p=r?.allocPolicy||{preset:'single',maxRounds:1,intervalSec:30};
 const preset=p.preset||'single';
 const acc=r?.accelerator||'L4';
 const maxRounds=String(p.maxRounds||(preset==='single'?1:3));
 const intervalSec=String(p.intervalSec||30);
 if($('allocPreset')){$('allocPreset').value=preset;$('allocPreset').disabled=machineLocked}
 if($('allocMaxRounds')){setSelectValue($('allocMaxRounds'),maxRounds,v=>`${v} 轮`);$('allocMaxRounds').disabled=machineLocked}
 if($('allocIntervalSec')){setSelectValue($('allocIntervalSec'),intervalSec,v=>`${v} 秒`);$('allocIntervalSec').disabled=machineLocked}
 if($('allocPolicyHint')){
  $('allocPolicyHint').textContent=preset==='single'&&Number(maxRounds)<=1
   ?'当前仅申请上方所选单卡；推荐 Pro 账号用「Pro 友好：L4 → A100 → G4」，无资格卡自动跳过，错峰（06–11/14–20 点）更稳。'
   :preset==='single'
    ?`仅重试所选单卡 ${acc}，最多 ${maxRounds} 轮、间隔 ${intervalSec} 秒；若 412 已占或无货可切换多卡队列。`
    :`按队列 ${allocPresetDisplay(p)} 抢卡，最多 ${maxRounds} 轮、间隔 ${intervalSec} 秒；自动跳过已占型号与 400 无资格卡，总请求封顶 20 次。`;
 }
}
function syncModelConfigUI(r,spec){
 const box=$('serviceModelConfig'),serviceLocked=busy||!r.manager||!!r.operation||!!r.remoteRoot||!!r.stopRequested,acc=r.accelerator||spec.defaultGPU;
 if(!spec.variants){box.hidden=true;return}
 box.hidden=false;
 $('serviceVariantLabel').textContent=spec.variantLabel||'版本';
 const vSel=$('serviceVariant'),cSel=$('serviceContextLength');
 const vItems=spec.variants.map(v=>({
  value:v.id,
  label:v.label,
  disabled:!!(r.runtime&&Array.isArray(v.accelerators)&&!v.accelerators.includes(acc))
 }));
 const vSig=vItems.map(item=>`${item.value}:${item.disabled?1:0}:${item.label}`).join('|');
 const curVSig=Array.from(vSel.options).map(o=>`${o.value}:${o.disabled?1:0}:${o.textContent}`).join('|');
 if(curVSig!==vSig){
  if(typeof vSel.setOptions==='function'){
   vSel.setOptions(vItems);
  }else{
   vSel.replaceChildren(...vItems.map(item=>{const o=document.createElement('option');o.value=item.value;o.textContent=item.label;o.disabled=item.disabled;return o}));
  }
 }
 const targetVar=r.variant||spec.variants[0].id;
 if(vSel.value!==targetVar)vSel.value=targetVar;
 vSel.disabled=serviceLocked;
 const activeVar=(spec.variants||[]).find(v=>v.id===targetVar);
 const ctxList=(Array.isArray(activeVar?.contextValues)&&activeVar.contextValues.length)
  ?activeVar.contextValues.map(val=>{
    const matched=(spec.contexts||[]).find(([c])=>c===val);
    return [val,matched?matched[1]:formatCtxLabel(val)];
   })
  :(spec.contexts||[]);
 const ctxField=cSel.closest('.model-config-field');
 if(!ctxList.length){
  if(ctxField)ctxField.hidden=true;
 }else{
  if(ctxField)ctxField.hidden=false;
  const cKey=ctxList.map(c=>c[0]+':'+c[1]).join('|');
  const curCKey=Array.from(cSel.options).map(o=>o.value+':'+o.textContent).join('|');
  if(curCKey!==cKey){
   if(typeof cSel.setOptions==='function'){
    cSel.setOptions(ctxList.map(([val,lbl])=>({value:String(val),label:lbl})));
   }else{
    cSel.replaceChildren(...ctxList.map(([val,lbl])=>{const o=document.createElement('option');o.value=String(val);o.textContent=lbl;return o}));
   }
  }
  const rawCtx=Number(r.contextLength||activeVar?.defaultContext||spec.defaultContext||0);
  const allowedCtx=ctxList.map(([v])=>v);
  const resolvedCtx=allowedCtx.includes(rawCtx)?rawCtx:(activeVar?.defaultContext||allowedCtx[0]||rawCtx);
  const targetCtx=String(resolvedCtx);
  if(cSel.value!==targetCtx)cSel.value=targetCtx;
  cSel.disabled=serviceLocked;
 }
 const loopField=$('serviceLoopField'),loopCheck=$('serviceLoopEnabled'),supportsLoop=Boolean(activeVar?.supportsLoop);
 if(loopField){
  loopField.hidden=!supportsLoop;
  if(loopCheck){
   loopCheck.checked=supportsLoop&&Boolean(r.loopEnabled);
   loopCheck.disabled=serviceLocked||!supportsLoop;
  }
 }
 $('serviceModelHint').textContent=spec.modelHint||'';
}
function formatCtxLabel(ctx){
 if(ctx>=1048576&&ctx%1048576===0)return (ctx/1048576)+'M';
 return ctx>=1024?Math.round(ctx/1024)+'K':String(ctx||'');
}
async function applyGPUAdviceChoice(r,spec,adv){
 if(!adv||adv.fit==='unsupported'||busy||!r.manager||!!r.runtime||!!r.operation)return;
 const nextGPU=adv.gpu;
 const nextVariant=adv.recommendedVariant||r.variant||(spec.variants?.[0]?.id||'');
 const nextCtx=adv.recommendedContext||r.contextLength||spec.defaultContext||0;
 const desc=nextGPU+(nextVariant?' + '+nextVariant.toUpperCase():'')+(nextCtx?' + '+formatCtxLabel(nextCtx):'');
 if(r.rule?.enabled&&nextGPU!==(r.accelerator||'L4')&&!await confirmAction('更改定时启动的 GPU 与规格？','后续定时启动将改为 '+spec.name+'（'+desc+'），可能改变 CU 消耗。当前不会申请实例。'))return;
 if(await saveServiceConfigUpdate({serviceType:spec.id,accelerator:nextGPU,variant:nextVariant,contextLength:nextCtx,confirmed:true})){
  note('已切换到 '+spec.name+' 推荐搭配：'+desc+'。');
 }
}
function renderGPUAdvisor(r,spec){
 const panel=$('gpuAdvisorPanel'),grid=$('gpuAdvisorGrid'),summary=$('gpuAdvisorSummary'),recBtn=$('applyRecommendedCombo');
 if(!panel||!grid)return;
 const matrix=spec.gpuMatrix||[];
 if(!matrix.length){panel.hidden=true;return}
 panel.hidden=false;
 grid.dataset.count=String(matrix.length);
 const locked=busy||!r.manager||!!r.runtime||!!r.operation;
 const currentAcc=r.accelerator||spec.defaultGPU;
 const currentVariant=r.variant||(spec.variants?.[0]?.id||'');
 const currentCtx=r.contextLength||spec.defaultContext||0;
 const currentAdv=matrix.find(item=>item.gpu===currentAcc)||null;
 const recAdv=matrix.find(item=>item.gpu===spec.defaultGPU&&item.fit!=='unsupported')||matrix.find(item=>item.fit==='recommended')||currentAdv;
 const currentVariantObj=(spec.variants||[]).find(v=>v.id===currentVariant);
 const loopSuffix=(currentVariantObj?.supportsLoop&&r.loopEnabled)?' + LOOP':'';
 const selectedDesc=currentAcc+(currentVariant?' + '+currentVariant.toUpperCase():'')+(currentCtx?' + '+formatCtxLabel(currentCtx):'')+loopSuffix;
 if(summary){
  summary.textContent=currentAdv
   ?('当前搭配：'+selectedDesc+' · '+currentAdv.speed+' · 适用：'+currentAdv.contextSweetSpot)
   :('当前实例 GPU 为 '+currentAcc+'，暂不兼容 '+spec.name+'；请在上方切换兼容服务或更换 GPU。');
 }
 const needsRec=!!(recAdv&&recAdv.fit!=='unsupported'&&(currentAcc!==recAdv.gpu||(recAdv.recommendedVariant&&currentVariant!==recAdv.recommendedVariant)||(recAdv.recommendedContext&&currentCtx!==recAdv.recommendedContext)));
 if(recBtn){
  recBtn.hidden=!needsRec||locked;
  recBtn.disabled=locked;
  recBtn.textContent=recAdv?('切到推荐 ('+recAdv.gpu+(recAdv.recommendedVariant?'/'+recAdv.recommendedVariant.toUpperCase():'')+')'):'一键切到推荐配置';
  recBtn.onclick=()=>applyGPUAdviceChoice(r,spec,recAdv);
 }
 grid.replaceChildren(...matrix.map(adv=>{
  const card=document.createElement('button');
  card.type='button';
  card.className='gpu-card'+(adv.gpu===currentAcc?' is-selected':'');
  card.dataset.gpu=adv.gpu;
  card.dataset.fit=adv.fit;
  card.disabled=locked||adv.fit==='unsupported';
  const top=document.createElement('div');
  top.className='gpu-card-top';
  const left=document.createElement('div');
  const title=document.createElement('strong');
  title.textContent=adv.gpu;
  const vram=document.createElement('span');
  vram.className='gpu-card-vram';
  vram.textContent=' · '+((MACHINE_SPECS[adv.gpu]||{}).vram||'');
  left.append(title,vram);
  const badge=document.createElement('span');
  badge.className='gpu-card-badge';
  badge.dataset.fit=adv.fit;
  badge.textContent=adv.badge;
  top.append(left,badge);
  const speed=document.createElement('div');
  speed.className='gpu-card-speed';
  speed.textContent=adv.speed;
  const rateVal=adv.cuHourly||(MACHINE_SPECS[adv.gpu]?.cuHourly)||'';
  const rate=document.createElement('div');
  rate.className='gpu-card-rate';
  rate.textContent=rateVal?('参考费率：'+rateVal):'';
  const ctx=document.createElement('div');
  ctx.className='gpu-card-ctx';
  ctx.textContent='甜点：'+adv.contextSweetSpot;
  const sum=document.createElement('div');
  sum.className='gpu-card-summary';
  sum.textContent=sumText(adv);
  if(rateVal)card.append(top,rate,speed,ctx,sum);
  else card.append(top,speed,ctx,sum);
  card.onclick=()=>applyGPUAdviceChoice(r,spec,adv);
  return card;
 }));
}
function sumText(adv){
 const parts=[];
 if(adv.recommendedVariant)parts.push('建议 '+adv.recommendedVariant.toUpperCase());
 if(adv.recommendedContext)parts.push(formatCtxLabel(adv.recommendedContext));
 return (parts.length?parts.join(' · ')+'：':'')+adv.summary;
}
function applyServiceControls(){
 const r=serviceSnapshot;
 if(!r){
  for(const id of ['openToybox','stopToybox','startToybox','retryToybox','wakeToybox','cancelWake','applyToyboxAccess','rotateToyboxAPIToken','copyToyboxURL','copyToyboxAPIBaseURL','copyAnthropicBaseURL','copyClaudeCodeCmd','saveTunnelConfig','clearTunnelConfig','machineType','allocPreset','allocMaxRounds','allocIntervalSec','serviceVariant','serviceContextLength','serviceLoopEnabled']){
   if($(id))$(id).disabled=true;
  }
  document.querySelectorAll('.service-option,.gpu-card,#ruleForm button[type=submit],#guardForm button[type=submit]').forEach(el=>{el.disabled=true});
  return;
 }
 document.querySelectorAll('#ruleForm button[type=submit],#guardForm button[type=submit]').forEach(el=>{el.disabled=busy||!r.manager});
 const spec=currentServiceSpec(r),reqDrive=r.requiresDrive!==undefined?!!r.requiresDrive:spec.requiresDrive;
 const outdated=isRemoteOutdated(r),acc=r.accelerator||spec.defaultGPU,ms=MACHINE_SPECS[acc]||{vram:'',badge:acc};
 const machineLocked=busy||!r.manager||!!r.runtime||!!r.operation;
 const allocatedOnly=!!r.runtime&&!r.remoteRoot;
 const serviceLocked=busy||!r.manager||!!r.operation||!!r.remoteRoot||!!r.stopRequested;
 const policy=r.allocPolicy||{preset:'single',maxRounds:1,intervalSec:30};
 const isMultiPolicy=(policy.preset||'single')!=='single'||(policy.maxRounds||1)>1;
 document.querySelectorAll('.service-option').forEach(btn=>{
  const st=btn.dataset.serviceType;
  btn.classList.toggle('active',st===spec.id);
  btn.setAttribute('aria-pressed',String(st===spec.id));
  btn.disabled=serviceLocked||(allocatedOnly&&!serviceSupportsGPU(st,acc));
 });
 if($('serviceIcon'))$('serviceIcon').textContent=spec.shortTag;
 if($('serviceTitle'))$('serviceTitle').textContent=spec.name;
 if($('serviceSubtitle'))$('serviceSubtitle').textContent=spec.subtitle;
 if($('serviceAddressLabel'))$('serviceAddressLabel').textContent=spec.id==='toybox'?'Toybox 访问地址':spec.name+' 访问地址';
 if($('serviceDeployDesc'))$('serviceDeployDesc').textContent=spec.deployDesc;
 if($('serviceBackupLabel'))$('serviceBackupLabel').textContent=reqDrive?'上次 Drive 保存':'备份策略';
 if($('driveServiceNotice'))$('driveServiceNotice').hidden=reqDrive;
 if($('apiEndpointsDesc'))renderInlineCode($('apiEndpointsDesc'),spec.apiEndpoints);
 if($('automationScopeDesc'))$('automationScopeDesc').textContent='规则只管理当前账号绑定的 '+spec.name+'。启用后按服务页所选机器与规格自动申请计费 GPU，'+(reqDrive?'任务完成且 Drive 保存成功后释放。':'到达结束时间或无活跃请求后释放。')+'错过的启动不补开。';
 const allowedGPUs=(spec.variants&&spec.variants.find(v=>v.id===(r.variant||spec.variants[0].id))?.accelerators)||spec.accelerators;
 const mSel=$('machineType');
 const gpuList=['T4','L4','A100','H100','G4'];
 const mItems=gpuList.map(gpu=>{
  const dis=!allowedGPUs.includes(gpu);
  const adv=(spec.gpuMatrix||[]).find(item=>item.gpu===gpu);
  const specMeta=MACHINE_SPECS[gpu]||{};
  const vram=specMeta.vram||'';
  const rate=adv?.cuHourly||specMeta.cuHourly||'';
  const label=(adv&&vram)
   ?(gpu+' · '+vram+'（'+adv.badge+(rate?' · '+rate:'')+'）')
   :(vram?(gpu+' · '+vram+(dis?'（当前服务不支持）':(rate?'（'+rate+'）':''))):(gpu+(dis?'（当前服务不支持）':'')));
  const title=vram?(gpu+' · '+vram):gpu;
  const sub=dis?'当前服务或所选版本不支持':(adv?(adv.badge+(rate?' · '+rate:'')):(rate||''));
  return {value:gpu,label,title,sub,disabled:dis};
 });
 const mSig=mItems.map(item=>`${item.value}:${item.disabled?1:0}:${item.label}:${item.sub}`).join('|');
 if(mSel.dataset.optSig!==mSig){
  mSel.dataset.optSig=mSig;
  if(typeof mSel.setOptions==='function'){
   mSel.setOptions(mItems);
  }else{
   Array.from(mSel.options).forEach(opt=>{
    const item=mItems.find(x=>x.value===opt.value);
    if(item){opt.disabled=item.disabled;opt.textContent=item.label}
   });
  }
 }
 if(mSel.value!==acc)mSel.value=acc;
 $('selectedMachineName').textContent=ms.vram?(acc+' GPU · '+ms.vram):(acc+' GPU');
 const curAdv=(spec.gpuMatrix||[]).find(item=>item.gpu===acc);
 if($('machineVramBadge')){
  $('machineVramBadge').textContent=(curAdv&&curAdv.badge)?(ms.vram?ms.vram+' · '+curAdv.badge:curAdv.badge):ms.badge;
  $('machineVramBadge').dataset.tier=acc;
 }
 $('machineType').disabled=machineLocked;
 $('machineTypeHint').textContent=allocatedOnly
  ?('已唤醒 '+acc+' 实例（尚未部署）：不可换卡，但可在上方自由绑定兼容 '+acc+' 的服务后再部署。')
  :(r.runtime||r.operation?'机器已分配或申请待确认，类型已锁定。':(spec.id==='glm53'?'GLM-5.3-Flash 仅支持 G4 (96 GB)，若抢其他卡请用下方多卡策略。':'手动和定时启动均使用此类型；也可在下方使用多卡队列抢卡。'));
 renderAllocPolicy(r,machineLocked);
 syncModelConfigUI(r,spec);
 renderGPUAdvisor(r,spec);
 syncLogKindSelect(spec);
 $('openToybox').disabled=busy||!r.url||!r.runtime||r.stopRequested||!webAccessReady;
 $('stopToybox').disabled=busy||!r.runtime||r.stopRequested;
 const incompatibleAllocated=allocatedOnly&&!isServiceConfigCompatible(r,spec);
 $('startToybox').disabled=busy||!!r.operating||!r.manager||incompatibleAllocated||(reqDrive&&!r.drive);
 const wakingActive=!r.runtime&&(r.state==='allocating'||(!!r.operating&&!r.remoteRoot));
 $('wakeToybox').disabled=busy||!r.manager||!!r.runtime||!!r.operating;
 $('wakeToybox').textContent=isMultiPolicy?'按策略申请机器':'唤醒机器';
 if($('cancelWake')){
  $('cancelWake').hidden=!wakingActive;
  $('cancelWake').disabled=busy||!wakingActive;
 }
 $('stopToybox').textContent=r.runtime&&!r.remoteRoot?'释放机器':'停止并释放';
 $('startToybox').textContent=!r.runtime?(isMultiPolicy?'按策略申请并启动':'唤醒并启动'):outdated?'热升级服务':'部署并启动';
 $('retryToybox').textContent=outdated?'在原实例热升级部署':'在原实例继续部署';
 $('retryToybox').disabled=busy||!!r.operating||!r.runtime||!r.remoteRoot||(reqDrive&&!r.drive)||r.stopRequested;
 $('applyToyboxAccess').disabled=busy||!r.runtime||!r.remoteRoot||r.stopRequested;
 $('rotateToyboxAPIToken').disabled=busy||!r.runtime||!r.remoteRoot||r.stopRequested;
 $('copyToyboxAPIBaseURL').disabled=busy||!$('toyboxAPIBaseURL').value;
 renderGuardSummary(r.guard);
 if($('anthropicAPIBlock')){
  $('anthropicAPIBlock').hidden=['toybox','whisper','upscaler','h3image','qwenimage','zimage'].includes(spec.id);
  if($('serviceModelNameBadge'))$('serviceModelNameBadge').textContent=r.modelName?('模型: '+r.modelName):'';
  const antURL=r.anthropicURL||($('toyboxAPIBaseURL').value?$('toyboxAPIBaseURL').value.replace(/\/v1$/,''):'');
  if($('anthropicBaseURL'))$('anthropicBaseURL').value=antURL;
  if($('copyAnthropicBaseURL'))$('copyAnthropicBaseURL').disabled=busy||!antURL;
  if($('copyClaudeCodeCmd'))$('copyClaudeCodeCmd').disabled=busy||!antURL;
 }
 renderTunnelConfig(r);renderServiceReadiness(r)
}

$('importDriveClient').onclick=()=>run(async()=>{await call('ImportDriveClient');applyDriveStatus(await call('DriveStatus'));note('Drive client 已导入，请重新点击连接 Google Drive。')});

$('profileNav').onclick=()=>{setView('profile');refreshProfile(connected)};$('profileConnect').onclick=()=>setView('account');

$('wakeToybox').onclick=async()=>{
 if(busy||confirmPending)return;
 confirmPending=true;
 try{
  const spec=currentServiceSpec(serviceSnapshot),reqDrive=serviceSnapshot?.requiresDrive!==undefined?!!serviceSnapshot.requiresDrive:spec.requiresDrive,acc=serviceSnapshot?.accelerator||spec.defaultGPU;
  const p=serviceSnapshot?.allocPolicy||{preset:'single',maxRounds:1,intervalSec:30},isMulti=(p.preset||'single')!=='single'||(p.maxRounds||1)>1;
  const usageExtra=await fetchWakeUsageNote(acc,p);
  const title=isMulti?'按策略申请计费 GPU？':('唤醒 '+acc+' 机器？');
  const desc=(isMulti
   ?`将按队列【${allocPresetDisplay(p)}】最多尝试 ${p.maxRounds||3} 轮（每轮间隔 ${p.intervalSec||30} 秒，自动跳过已占型号与无资格卡，总请求封顶 20 次）。抢到机器后可再绑定兼容服务并部署，申请途中可随时点击「停止申请」。`
   :('将申请计费 '+acc+' 实例（用于 '+spec.name+'）。此操作只唤醒机器，不安装服务'+(reqDrive?'，也不要求 Drive 授权':'')+'。唤醒后请部署并启动，或及时释放机器。'))+usageExtra;
  if(await confirmAction(title,desc))run(async()=>{await call('WakeToybox',true);await serviceStatus();note('已提交机器申请请求，正在排队分配；可在页面查看实时轮次进度。')});
 }finally{confirmPending=false}
};
if($('cancelWake'))$('cancelWake').onclick=()=>run(async()=>{await call('CancelWake');await serviceStatus();note('已请求停止本次机器申请。')});


var readinessProgress=null,readinessInstance='',readinessUnavailable=false;
function readinessLabel(id,text,tone){$(id).textContent=text;$(id).dataset.state=tone||'waiting'}
function validToyboxURL(value){if(typeof value!=='string'||!value)return '';if(/^https:\/\/[a-z0-9-]+\.trycloudflare\.com$/.test(value))return value;const custom=serviceSnapshot?.namedTunnel?serviceSnapshot.tunnelURL||'':'';return custom&&/^https:\/\/[a-z0-9-]+(\.[a-z0-9-]+)+$/.test(custom)&&value===custom?value:''}
function renderTunnelConfig(r){
 r=r||{};const named=!!(r.namedTunnel&&r.tunnelURL),hasAny=!!(r.tunnelURL||r.tunnelHasToken),pendingUpgrade=named&&!!r.runtime&&!!r.remoteRoot&&(!!r.remoteOutdated||/\.trycloudflare\.com$/.test(r.url||''));
 $('monitorTunnelBadge').textContent=pendingUpgrade?'Named Tunnel · 待热升级切换':named?'Named Tunnel 固定域名':'默认临时隧道';
 $('tunnelModeBadge').textContent=named?'Named Tunnel · 已启用':'默认临时隧道';
 $('tunnelModeBadge').dataset.active=String(named);
 $('toyboxURL').placeholder=named&&r.tunnelURL?('Named Tunnel 固定域名 '+r.tunnelURL):'网页连接启动后自动显示 https://…trycloudflare.com';
 $('tunnelTokenInput').placeholder=r.tunnelHasToken?'已加密保存 Tunnel Token（留空保持不变，粘贴新值可覆盖）':'粘贴 eyJ… 令牌或完整 install 命令';
 if(!tunnelURLDirty&&document.activeElement!==$('tunnelCustomURL')){$('tunnelCustomURL').value=r.tunnelURL||'';tunnelURLDirty=false}
 tunnelStatusLoaded=true
 $('saveTunnelConfig').disabled=busy||!!r.operating;
 $('clearTunnelConfig').disabled=busy||!!r.operating||!hasAny;
 if(Date.now()-tunnelFeedbackAt>15000){
  $('tunnelConfigMessage').textContent=named?('已配置 Cloudflare Named Tunnel（'+r.tunnelURL+'），部署或启动时优先使用；已运行新版监督进程时保存新配置将平滑热切换隧道。'):(r.tunnelURL&&!r.tunnelHasToken)?'已保存固定域名，请补充 Tunnel Token 后保存；当前仍走默认 *.trycloudflare.com 临时隧道。':'当前使用默认 *.trycloudflare.com 临时隧道；填写你的固定域名与 Tunnel Token 后将自动切换为 Named Tunnel。';
 }
}
function markServiceReadinessUnavailable(key){if(key===readinessInstance){readinessUnavailable=true;renderServiceReadiness(serviceSnapshot)}}
function renderServiceReadiness(r,result){
 r=r||{};const spec=currentServiceSpec(r),isToybox=spec.id==='toybox',isTool=spec.id==='whisper'||spec.id==='upscaler',isImage=['h3image','qwenimage','zimage'].includes(spec.id);
 const key=(r.runtime||'')+'/'+(r.remoteRoot||'');
 if(readinessInstance!==key){readinessInstance=key;readinessProgress=null;readinessUnavailable=false;$('modelMemoryEvidence').textContent='显存占用尚未获取'}
 if(result&&Object.keys(result).length){readinessProgress=result;readinessUnavailable=false}
 const p=readinessProgress?.transfer,model=readinessProgress?.model||{},remote=readinessProgress?.remote;
 const age=remote?Date.now()/1000-remote.heartbeat:Infinity,fresh=!!remote?.fresh&&age>=-10&&age<=90&&!readinessUnavailable;
 const hasMachine=!!r.runtime;
 if(!hasMachine){readinessProgress=null;readinessLabel('weightsState','等待部署');$('weightsDetail').textContent='尚未分配机器。'}
 else if(readinessProgress?.weightsReady){readinessLabel('weightsState','权重已下载并校验','ready');$('weightsDetail').textContent=readinessProgress.weightsEvidence==='installation'?(remote?.outdated?'原实例安装记录确认已完成下载与校验（远端运行旧版本，空闲时可热升级）。':'同版本安装记录确认已完成下载与校验。'):(p?.verifiedFiles||0)+' / '+(p?.totalFiles||0)+' 个模型文件通过校验。'}
 else if(p?.phase==='error'){readinessLabel('weightsState','下载或校验未完成','error');$('weightsDetail').textContent='已校验 '+(p.verifiedFiles||0)+' / '+(p.totalFiles||0)+' 个文件，请查看部署日志。'}
 else if(p?.totalFiles>0){readinessLabel('weightsState',p.phase==='verifying'?'正在校验权重':'权重下载中');$('weightsDetail').textContent='已校验 '+(p.verifiedFiles||0)+' / '+p.totalFiles+' 个文件；下载 100% 后仍需完成校验。'}
 else {readinessLabel('weightsState',r.startupError?'尚未确认完成':r.remoteRoot?'等待下载记录':'尚未开始下载');$('weightsDetail').textContent=readinessProgress?.legacy?'此部署只提供日志，不能确认全部权重已校验。':'环境与依赖准备完成后开始下载。'}
 const modelLabels={on_demand:'尚无装载事件',loading:'正在装载模型',loaded:'最近一次装载完成',partial:'最近一次部分装载',error:'显存不足，装载失败',unknown:'装载状态暂不可读'};
 readinessLabel('modelReadyState',hasMachine?(model.phase==='on_demand'&&remote?.stage!=='online'?'尚未装载':modelLabels[model.phase]||'尚未装载'):'尚未装载',model.phase==='error'?'error':model.phase==='loaded'?'ready':'waiting');
 $('modelReadyDetail').textContent=(model.requested?model.requested+' · ':'')+(numeric(model.loadedMiB)?model.loadedMiB.toFixed(0)+' MiB · ':'')+(model.phase==='loading'?'等待引擎完成事件，不伪造装载百分比。':(isToybox?'模型按需装载或卸载；最近事件不等于当前全部常驻显卡。':isTool?'服务按任务请求加载权重，单任务空闲后即可安全释放。':isImage?'扩散管线按显存策略常驻或分组/NVMe 分层卸载，就绪后可直接出图。':'大模型常驻显存提供低延迟推理服务。'));
 let address=hasMachine?validToyboxURL(remote?remote.url:r.url):'';
 const healthy=hasMachine&&fresh&&remote.health&&remote.stage==='online'&&!r.stopRequested;
 let title='尚未启动',detail=isToybox?'等待 ComfyUI、Toybox 与网页连接。':isTool?('等待 '+spec.name+' 服务、安全网关与网页连接。'):isImage?('等待 '+spec.name+' 生图服务、安全网关与网页连接。'):'等待推理引擎、API 网关与网页连接。',tone='waiting';
 if(!hasMachine&&r.state==='lost'){title='实例已结束';detail='重新唤醒并部署后，会生成新的访问地址。'}
 else if(r.startupError&&!healthy){title='启动失败';detail=r.startupError;tone='error'}
 else if(hasMachine&&!r.remoteRoot){title='机器已唤醒，尚未部署';detail='请部署并启动；当前还不能访问服务。'}
 else if(hasMachine&&remote&&!fresh){title='状态待重新确认';detail='保留最后状态与地址，尚未确认当前在线。'}
 else if(remote?.stage==='failed'){title='部署失败';detail='请查看部署日志；机器可能仍在计费。';tone='error'}
 else if(healthy&&address&&webAccessReady){title='服务就绪，可打开网页';detail=isToybox?'ComfyUI 与 Toybox 健康检查通过，访问密码已启用。':(isTool||isImage)?(spec.name+' 服务与安全网关健康检查通过，Web 与 API 鉴权已启用。'):spec.name+' 推理引擎与安全网关健康检查通过，Web 与 API 鉴权已启用。';tone='ready'}
 else if(healthy&&!address){title='服务已启动，等待访问地址';detail=r.namedTunnel?'正在等待 Cloudflare Named Tunnel 建立固定域名连接。':'正在等待网页隧道生成 HTTPS 地址。'}
 else if(healthy){title='服务已启动，待确认网页鉴权';detail='地址已生成，等待网关确认密码与 API Token 保护。'}
 else if(remote?.stage==='online'){title='服务已启动，健康状态待确认';detail='尚未取得服务健康检查通过记录，暂不确认可用。'}
 else if(hasMachine){title='服务准备中';detail=startupPhases?.[r.startupPhase]||deploymentPhases?.[p?.phase]||'等待远端健康检查与网页连接。'}
 if(healthy){$('serviceState').textContent='服务在线';$('serviceState').dataset.state='online'}
 readinessLabel('readinessState',title,tone);$('readinessDetail').textContent=detail;
 if($('toyboxURL').value!==address)$('toyboxURL').value=address;
 const baseURL=address?address+'/v1':'';
 if($('toyboxAPIBaseURL').value!==baseURL)$('toyboxAPIBaseURL').value=baseURL;
 const antBase=address||'';
 if($('anthropicBaseURL')&&$('anthropicBaseURL').value!==antBase)$('anthropicBaseURL').value=antBase;
 $('copyToyboxURL').disabled=busy||!address||!hasMachine||!fresh;
 $('copyToyboxAPIBaseURL').disabled=busy||!baseURL;
 if($('copyAnthropicBaseURL'))$('copyAnthropicBaseURL').disabled=busy||!antBase;
 if($('copyClaudeCodeCmd'))$('copyClaudeCodeCmd').disabled=busy||!antBase;
 $('openToybox').disabled=busy||!healthy||!address||!webAccessReady;
 $('toyboxURLHint').textContent=!address?(r.namedTunnel&&r.tunnelURL?'已配置 Named Tunnel 固定域名 '+r.tunnelURL+'，等待远端隧道上线。':'地址尚未生成；网页连接启动后自动显示。'):!fresh?(r.namedTunnel?'Named Tunnel 上次固定地址，当前在线状态尚未确认。登录时使用访问密码。':'上次生成的地址，当前在线状态尚未确认。登录时使用访问密码。'):(r.namedTunnel?'Cloudflare Named Tunnel 固定地址，可复制或直接打开；需要访问密码，重建实例地址不变。':'可复制地址到浏览器访问；需要访问密码。重建实例后地址可能改变。');
}
function updateModelMemoryEvidence(name,r){if(serviceSnapshot?.runtime!==name)return;const gpu=r.gpus?.[0];$('modelMemoryEvidence').textContent=numeric(gpu?.memoryUsedBytes)&&numeric(gpu?.memoryTotalBytes)?'显存采样 '+(gpu.memoryUsedBytes/1073741824).toFixed(1)+' / '+(gpu.memoryTotalBytes/1073741824).toFixed(1)+' GiB · '+new Date().toLocaleTimeString('zh-CN'):'当前显存占用未提供'}

let progressInstance='',serviceLogInstance='',serviceLogPending=false,modelObservedKey='',modelObservedSince=0;
const deploymentPhases={preparing:'检查运行环境',repositories:'安装 ComfyUI 与插件',dependencies:'安装 Python / CUDA 依赖',building:'编译 Project Maya 引擎 (sm_120)',packing:'打包 EXL3 权重 (零拷贝)',engine_setup:'安装推理引擎',downloading:'下载模型',verifying:'校验模型 SHA-256',configs:'同步模型配置与分词器',guides:'下载提示词指南',download_complete:'模型下载与校验完成',tunnel_setup:'配置网页连接',restoring:'恢复作品',starting_engine:'启动推理引擎',starting_web:'启动网页与 API 网关',loading_model:'装载模型至显存',ready:'部署完成 · 服务已就绪',error:'部署失败，保留最后进度',legacy_download:'下载模型 · 旧版仅报告文件序号'};
function progressBytes(n){if(!numeric(n)||n<0)return '未知';if(n>=1073741824)return (n/1073741824).toFixed(2)+' GiB';if(n>=1048576)return (n/1048576).toFixed(1)+' MiB';if(n>=1024)return (n/1024).toFixed(1)+' KiB';return Math.floor(n)+' B'}
function progressDuration(n){if(!numeric(n)||n<0)return '未知';n=Math.floor(n);return n>=3600?Math.floor(n/3600)+' 小时 '+Math.floor(n%3600/60)+' 分':n>=60?Math.floor(n/60)+' 分 '+n%60+' 秒':n+' 秒'}
function renderDeploymentProgress(result){renderServiceReadiness(serviceSnapshot,result);const p=result.transfer;$('progressError').textContent=result.message||'';$('progressError').dataset.tone=/失败|过期/.test(result.message||'')?'error':'info';
 if(!p){$('progressPhase').textContent=result.legacy?'实时部署日志':'下载与模型加载';$('progressFile').textContent=result.legacy?'此实例暂无结构化进度，见下方自动日志。':'部署后显示文件进度、速度和校验状态。';$('progressMeters').hidden=true;$('progressSpeed').textContent='';$('progressFreshness').textContent='每 5 秒自动更新'}else{
 $('progressPhase').textContent=deploymentPhases[p.phase]||'等待进度信息';$('progressFile').textContent=p.currentFile?('文件 '+p.fileIndex+' / '+p.totalFiles+' · '+p.currentFile):(p.totalFiles?'已校验 '+(p.verifiedFiles||0)+' / '+p.totalFiles+' 个模型文件':'当前步骤暂无字节百分比');
 $('progressMeters').hidden=!(p.totalBytes>0);const fileKnown=p.fileBytes>0;$('fileProgress').hidden=!fileKnown;$('progressFileLabel').parentElement.hidden=!fileKnown;
 $('progressFileLabel').textContent=p.phase==='verifying'?'当前文件校验':'当前文件下载';if(fileKnown){$('fileProgress').value=Math.max(0,Math.min(100,p.currentBytes/p.fileBytes*100));$('progressFileValue').textContent=progressBytes(p.currentBytes)+' / '+progressBytes(p.fileBytes)+' · '+$('fileProgress').value.toFixed(1)+'%'}
 const extra=p.phase==='downloading'?p.currentBytes:p.phase==='verifying'?p.fileBytes:0;const bytes=Math.min(p.totalBytes||0,(p.completedBytes||0)+(extra||0));$('totalProgress').value=p.totalBytes?Math.max(0,Math.min(100,bytes/p.totalBytes*100)):0;$('progressTotalValue').textContent=progressBytes(bytes)+' / '+progressBytes(p.totalBytes)+' · '+$('totalProgress').value.toFixed(1)+'%';
 const timing=[];if(p.speedBytes>0)timing.push((p.phase==='verifying'?'校验速度 ':'下载速度 ')+progressBytes(p.speedBytes)+'/s');if(p.phase==='downloading'&&numeric(p.etaSeconds))timing.push('当前文件预计剩余 '+progressDuration(p.etaSeconds));if(p.startedAt&&!['ready','download_complete'].includes(p.phase))timing.push('本阶段已用 '+progressDuration(Math.max(0,Date.now()/1000-p.startedAt)));$('progressSpeed').textContent=timing.join(' · ');
 $('progressFreshness').textContent=p.updatedAt?'进度更新于 '+new Date(p.updatedAt*1000).toLocaleTimeString('zh-CN'):'每 5 秒自动更新';
 }
 const spec=currentServiceSpec(serviceSnapshot);
 const model=result.model||{};const observationKey=(model.phase||'')+'/'+(model.requested||'');if(observationKey!==modelObservedKey){modelObservedKey=observationKey;modelObservedSince=Date.now()}const labels={on_demand:'尚无装载事件 · 首次任务时按需装载',loading:'引擎请求装载'+(model.requested?' '+model.requested:''),loaded:'引擎报告一次装载完成',partial:'引擎报告部分装载，其他权重按需使用',error:'显存不足，装载失败',unknown:'装载状态暂不可读'};$('modelLoadState').textContent=labels[model.phase]||labels.on_demand;if(model.phase==='loading')$('modelLoadState').textContent+=' · 此状态已观察 '+progressDuration((Date.now()-modelObservedSince)/1000);if(numeric(model.loadedMiB))$('modelLoadState').textContent+=' · '+model.loadedMiB.toFixed(0)+' MiB';$('modelLoadNote').textContent=model.phase==='loading'?(spec.id==='toybox'?'ComfyUI 未报告装载字节百分比，等待完成事件；可查看 ComfyUI 日志。':(spec.logs||[]).some(([k])=>k==='engine')?spec.name+' 正在向显存装载权重，可查看引擎日志。':spec.name+' 正在向显存装载权重，可查看服务/网关日志。'):(spec.id==='toybox'?'模型按任务装载。这里显示最近的引擎事件，不代表全部模型常驻显存。':'服务在线后整模权重常驻显存或按策略装载，这里显示最近状态事件。');
}
const startupPhases={queued:'启动请求已接收',checking_account:'检查 Colab 账号',checking_drive:'检查 Drive 授权与 API',checking_runtime:'连接已唤醒机器',preparing:'准备远端部署目录',replacing:'替换旧版监督进程',uploading:'上传部署脚本',restoring:'恢复 Drive 作品',launching:'启动远端安装进程',done:'等待远端安装状态',failed:'启动失败'};
function renderStartupDiagnostics(r){
 renderServiceReadiness(r);
 const remoteNow=readinessProgress?.remote,remoteAge=remoteNow?Date.now()/1000-remoteNow.heartbeat:Infinity;
 const confirmedOnline=!!r.runtime&&!!remoteNow?.health&&remoteNow?.fresh&&remoteNow?.stage==='online'&&remoteAge>=-10&&remoteAge<=90&&!readinessUnavailable&&!r.stopRequested;
 const startupError=confirmedOnline?'':r.startupError;
 if(startupError&&r.runtime){$('serviceState').textContent='启动失败';$('serviceState').dataset.state='failed'}else if(r.operating&&r.startupPhase&&!['done','failed'].includes(r.startupPhase)){$('serviceState').textContent='正在准备部署';$('serviceState').dataset.state='installing'}
 if(r.startupPhase&&!startupError){$('progressError').textContent='';$('progressError').dataset.tone='info'}
 if(startupError)$('serviceMessage').textContent='启动失败：'+r.startupError+'。'+(r.message&&!r.message.includes(r.startupError)?r.message:'');
 if(!r.remoteRoot||r.startupPhase&&!['done','failed'].includes(r.startupPhase)){
  $('progressPhase').textContent=startupPhases[r.startupPhase]||(r.runtime?'机器已唤醒，尚未开始部署':'尚未启动');
  $('progressFile').textContent=r.startupError||r.message||'等待启动检查，无下载进度时不显示百分比。';
  $('progressMeters').hidden=true;$('progressSpeed').textContent='';$('progressFreshness').textContent=r.updated?'状态更新于 '+serviceDate(r.updated):'每 5 秒自动更新';
  $('modelLoadState').textContent='尚未进入模型装载阶段';$('modelLoadNote').textContent='部署检查和脚本上传完成后，才会安装依赖、下载模型并启动引擎。';
 }
 if(startupError){$('progressError').dataset.tone='error';$('progressError').textContent='启动失败：'+r.startupError}
 if(confirmedOnline&&r.startupError){$('serviceMessage').textContent='远端健康检查已确认在线。上次启动请求提示：'+r.startupError;$('progressError').textContent='上次启动请求曾返回错误，当前远端已确认在线。';$('progressError').dataset.tone='info'}
 if($('serviceLogKind').value==='deployment'&&!r.remoteRoot)$('serviceLogText').textContent=r.startupLog||'尚未创建远端部署目录。启动检查的阶段与错误会记录在此，不需要等待模型下载。';
}
async function updateDeploymentProgress(r){
 const key=(r.runtime||'')+'/'+(r.remoteRoot||'');
 if(progressInstance!==key){progressInstance=key;modelObservedKey='';serviceLogInstance='';$('serviceLogText').textContent=r.startupLog||'正在等待部署日志…';renderDeploymentProgress({})}
 renderStartupDiagnostics(r);
 if(!r.runtime||!r.remoteRoot||progressPollBusy)return;
 progressPollBusy=true;
 try{const result=await serviceRead('DeploymentProgress');if(progressInstance!==key||currentView!=='services')return;if(r.startupError)result.message=result.remote?.fresh&&result.remote?.health&&result.remote?.stage==='online'?'远端现已在线；上次启动请求曾返回错误。':'启动失败：'+r.startupError;renderDeploymentProgress(result);if(r.startupPhase&&!['done','failed'].includes(r.startupPhase))renderStartupDiagnostics(r)}
 catch(e){if(progressInstance!==key||currentView!=='services')return;$('progressError').dataset.tone='error';$('progressError').textContent=(r.startupError?'启动失败：'+r.startupError+'；':'')+'远端进度暂不可读：'+String(e.message||e)+'。启动阶段与日志仍会独立更新。';markServiceReadinessUnavailable(key)}
 finally{progressPollBusy=false}
}
async function loadServiceLogs(automatic){
 const r=serviceSnapshot;if(!r||serviceLogPending)return;
 if(automatic&&(document.hidden||currentView!=='services'||$('servicePaneLogs').hidden))return;
 if(!r.remoteRoot){renderStartupDiagnostics(r);if($('serviceLogKind').value!=='deployment')$('serviceLogText').textContent='此阶段尚无该服务日志，请切换“部署”查看启动检查记录。';return}
 const key=r.runtime+'/'+r.remoteRoot+'/'+$('serviceLogKind').value;
 if(serviceLogInstance!==key){serviceLogInstance=key;$('serviceLogText').textContent=$('serviceLogKind').value==='deployment'&&r.startupLog?r.startupLog:'正在读取日志…'}
 serviceLogPending=true;
 try{const text=await serviceRead('ToyboxLogs',$('serviceLogKind').value);if(key!==serviceLogInstance||currentView!=='services')return;$('serviceLogText').textContent=text||'日志为空';if($('serviceFollowLogs').checked)$('serviceLogText').scrollTop=$('serviceLogText').scrollHeight}
 catch(e){if(key===serviceLogInstance&&currentView==='services')$('serviceLogText').textContent=($('serviceLogKind').value==='deployment'&&r.startupLog?r.startupLog+'\n':'')+'远端日志读取失败：'+String(e.message||e)}
 finally{serviceLogPending=false}
}

$('serviceLogKind').onchange=()=>{serviceLogInstance='';loadServiceLogs(false)};$('serviceAutoLogs').onchange=()=>{if($('serviceAutoLogs').checked)loadServiceLogs(true)};$('serviceFollowLogs').onchange=()=>{if($('serviceFollowLogs').checked)$('serviceLogText').scrollTop=$('serviceLogText').scrollHeight};

$('machineType').onchange=async()=>{const previous=serviceSnapshot?.accelerator||'L4',value=$('machineType').value;if(busy){$('machineType').value=previous;return}if(serviceSnapshot?.rule?.enabled&&value!==previous&&!await confirmAction('更改定时启动的机器类型？','后续定时启动将使用 '+value+'，可能改变 CU 消耗。当前不会申请实例。')){$('machineType').value=previous;return}$('machineType').disabled=true;machineConfigGeneration++;await run(async()=>{await call('SaveMachineType',value,true);if(serviceSnapshot)serviceSnapshot.accelerator=value;await serviceStatus(true)});applyServiceControls()};

function applyDriveAuthControls(){$('cancelDriveLogin').hidden=!driveAuthPending;$('cancelDriveLogin').disabled=false;$('connectDrive').disabled=false;$('connectDrive').textContent=driveAuthPending?'重新发起授权':driveIsConnected?'重新授权':driveAccountMismatch?'重新选择 Drive 账号':'连接 Google Drive';$('openDriveFolder').disabled=!driveIsConnected||busy;$('openDriveFolder').textContent=driveFolderID?'打开保存目录':'创建并打开保存目录'}
function applyDriveStatus(d){d=d||lastDriveStatus||{};lastDriveStatus=d;driveIsConnected=!!d.connected;driveAccountMismatch=d.status==='account_mismatch';driveFolderID=d.folder||'';driveAuthPending=!!d.pending||driveAuthPreparing;if(d.pending&&d.id)driveAuthID=d.id;$('driveMessage').textContent=d.message||'';$('driveClient').textContent=d.client||'';$('driveExpectedAccount').textContent=d.expectedEmail||'请先连接 Colab 账号';$('driveSavedAccount').textContent=d.email?(d.email+(driveIsConnected?' · 已连接':'')):'尚未连接';$('driveAttemptRow').hidden=!d.attemptEmail||d.attemptEmail===d.email;$('driveAttemptAccount').textContent=d.attemptEmail||'';const spec=currentServiceSpec(serviceSnapshot),reqDrive=serviceSnapshot?.requiresDrive!==undefined?!!serviceSnapshot.requiresDrive:spec.requiresDrive;$('driveBadge').textContent=driveIsConnected?'Drive 已连接 · '+d.email:driveAuthPending?'Drive 授权中':driveAccountMismatch?'账号不匹配 · 本次授权未保存':(reqDrive?'Drive 尚未连接':'当前服务无需 Drive');if(driveFolderID)$('driveLocationState').textContent='保存目录已创建，可直接打开。停止服务时打包保存并校验；下次启动恢复，API key 不进入备份。';else $('driveLocationState').textContent='首次备份或点击“创建并打开保存目录”时创建。停止时打包保存，并非实时挂载；保存失败保留实例，仍可能计费。';if(!driveAuthPending){$('driveCodeArea').hidden=true;$('driveCode').value=''}else if(d.phase==='browser')$('driveCodeArea').hidden=!d.remote;applyDriveAuthControls()}
async function beginDriveAuth(){const oldID=driveAuthID,generation=++driveAuthGeneration;driveAuthID=Date.now().toString(36)+'-'+Math.random().toString(36).slice(2);const id=driveAuthID;driveAuthPending=true;driveAuthPreparing=true;$('driveCodeArea').hidden=true;$('driveCode').value='';$('submitDriveCode').disabled=false;$('driveMessage').textContent='正在准备并打开授权页面，可以取消或重新发起。';applyDriveAuthControls();try{if(oldID)await call('CancelDriveLogin',oldID);if(generation!==driveAuthGeneration)return;const remote=await call('BeginDriveLogin',id);if(generation!==driveAuthGeneration)return;driveAuthPreparing=false;$('driveCodeArea').hidden=!remote;$('driveMessage').textContent=remote?'请在浏览器授权，将本次结果页授权码填回应用。':'请在浏览器完成授权，完成后返回应用。';applyDriveStatus(await call('DriveStatus'))}catch(e){if(generation!==driveAuthGeneration)return;driveAuthPreparing=false;driveAuthPending=false;$('driveMessage').textContent=String(e.message||e);applyDriveAuthControls()}}
async function cancelDriveAuth(){const id=driveAuthID,generation=++driveAuthGeneration;driveAuthPreparing=false;driveAuthPending=false;driveAuthID='';$('driveCodeArea').hidden=true;$('driveCode').value='';$('driveMessage').textContent='正在取消本次授权…';applyDriveAuthControls();try{if(id)await call('CancelDriveLogin',id);if(generation!==driveAuthGeneration)return;applyDriveStatus(await call('DriveStatus'));$('driveMessage').textContent='已取消本次授权，可重新发起。已有 Drive 登录保留。'}catch(e){if(generation===driveAuthGeneration)$('driveMessage').textContent=String(e.message||e)}}
async function submitDriveAuthCode(){const id=driveAuthID,generation=driveAuthGeneration,code=$('driveCode').value;$('driveCode').value='';$('submitDriveCode').disabled=true;$('driveMessage').textContent='正在验证授权，可取消后重新发起。';try{await call('SubmitDriveCode',id,code);if(generation!==driveAuthGeneration)return;applyDriveStatus(await call('DriveStatus'));await serviceStatus()}catch(e){if(generation===driveAuthGeneration){$('driveMessage').textContent=String(e.message||e);applyDriveStatus(await call('DriveStatus'))}}finally{if(generation===driveAuthGeneration)$('submitDriveCode').disabled=false}}

async function updateWebAccessStatus(r){r=r||{};const key=(r.runtime||'')+'/'+(r.remoteRoot||'');if(webAccessRuntime!==key){webAccessRuntime=key;webAccessReady=false;$('toyboxAccessPassword').value='';$('toyboxAccessPassword').type='password';$('showToyboxPassword').textContent='查看密码';$('toyboxAPIToken').value='';$('toyboxAPIToken').type='password';$('showToyboxAPIToken').textContent='查看 Token';$('apiSecurityBadge').textContent='新部署默认开启'}try{const status=await serviceRead('ToyboxAccessStatus');if(webAccessRuntime!==key||currentView!=='services')return;webAccessReady=!!status.protected;$('webSecurityBadge').textContent=webAccessReady?'访问密码已启用':status.runtime?'需要确认网页鉴权':'新部署默认开启';$('apiSecurityBadge').textContent=status.apiProtected?'API Token 已启用':status.runtime?'需要确认 API 鉴权':'新部署默认开启';if(status.apiBaseURL)$('toyboxAPIBaseURL').value=status.apiBaseURL;$('webSecurityMessage').textContent=status.message;applyServiceControls()}catch(e){if(webAccessRuntime!==key)return;webAccessReady=false;$('apiSecurityBadge').textContent='未确认';$('webSecurityMessage').textContent='鉴权状态未确认：'+String(e.message||e);applyServiceControls()}}
$('showToyboxPassword').onclick=()=>run(async()=>{const field=$('toyboxAccessPassword');if(field.type==='text'){field.type='password';$('showToyboxPassword').textContent='查看密码';return}const password=await call('ToyboxPassword');if(currentView!=='services')return;field.value=password;field.type='text';$('showToyboxPassword').textContent='隐藏密码'});
$('copyToyboxPassword').onclick=()=>run(async()=>{await call('CopyToyboxPassword');note((currentServiceSpec(serviceSnapshot)?.name||'服务')+' 访问密码已复制。')});
$('showToyboxAPIToken').onclick=()=>run(async()=>{const field=$('toyboxAPIToken');if(field.type==='text'){field.type='password';$('showToyboxAPIToken').textContent='查看 Token';return}const token=await call('ToyboxAPIToken');if(currentView!=='services')return;field.value=token;field.type='text';$('showToyboxAPIToken').textContent='隐藏 Token'});
$('copyToyboxAPIToken').onclick=()=>run(async()=>{await call('CopyToyboxAPIToken');note('OpenAI API Token 已复制。')});
$('copyToyboxAPIBaseURL').onclick=()=>run(async()=>{await call('CopyToyboxAPIBaseURL');note('OpenAI API Base URL 已复制。')});
$('rotateToyboxAPIToken').onclick=async()=>{const st=currentServiceSpec(serviceSnapshot)?.id;const singleProc=['whisper','upscaler','h3image','qwenimage','zimage'].includes(st);const warn=singleProc?'将生成新 API Token 并重启远程服务网关进程（单进程图像/媒体服务会重新装载权重到显存）。旧 Token 将立即失效，网页登录密码保持不变。':'将生成新 API Token 并同步到远程实例（仅在任务空闲时操作，必要时短暂重启远程网关进程）。旧 Token 将立即失效，网页登录密码保持不变。';if(await confirmAction('轮换 OpenAI API Token？',warn))run(async()=>{note('正在轮换 API Token，请稍候…');await call('RotateToyboxAPIToken',true);$('toyboxAPIToken').value='';$('toyboxAPIToken').type='password';$('showToyboxAPIToken').textContent='查看 Token';await updateWebAccessStatus(serviceSnapshot);note('OpenAI API Token 已轮换并同步。')})};
$('applyToyboxAccess').onclick=async()=>{const st=currentServiceSpec(serviceSnapshot)?.id;const singleProc=['whisper','upscaler','h3image','qwenimage','zimage'].includes(st);const warn=singleProc?'仅在任务空闲时操作，重启远程网关进程应用新鉴权（单进程图像/媒体服务将重新装载权重到显存）。已有浏览器会话可能需要重新登录；有任务时会拒绝更新。':'仅在任务空闲时操作，必要时短暂重启远程网关进程，后端引擎和机器不重建。已有浏览器会话可能需要重新登录；有任务时会拒绝更新。';if(await confirmAction('启用或更新网页与 API 鉴权？',warn))run(async()=>{note('正在启用鉴权配置，请稍候…');await call('ApplyToyboxAccess',true);await updateWebAccessStatus(serviceSnapshot);note('鉴权配置已应用，等待服务确认。')})};
$('tunnelCustomURL').oninput=()=>{tunnelURLDirty=true};
$('gotoTunnelConfig').onclick=()=>{setView('services');selectServiceTab('assets');const panel=$('tunnelConfigPanel');panel.scrollIntoView({behavior:'smooth',block:'center'});$('tunnelCustomURL').focus()};
$('toggleTunnelToken').onclick=()=>{const field=$('tunnelTokenInput');if(field.type==='text'){field.type='password';$('toggleTunnelToken').textContent='显示';return}field.type='text';$('toggleTunnelToken').textContent='隐藏'};
$('saveTunnelConfig').onclick=async()=>{
 if(serviceSnapshot?.runtime&&serviceSnapshot?.remoteRoot&&!await confirmAction('保存并同步 Cloudflare Named Tunnel？','将加密保存 Tunnel Token 与固定域名；若远端运行新版监督进程，会平滑重启 cloudflared 隧道（约 1-2 秒，不影响后端引擎与网关进程）。'))return;
 run(async()=>{
  const res=await call('SaveTunnelConfig',$('tunnelCustomURL').value,$('tunnelTokenInput').value);
  tunnelURLDirty=false;tunnelFeedbackAt=Date.now();
  $('tunnelTokenInput').value='';$('tunnelTokenInput').type='password';$('toggleTunnelToken').textContent='显示';
  if(res.url)$('tunnelCustomURL').value=res.url;
  $('tunnelConfigMessage').textContent=res.message||'固定隧道配置已保存。';
  note(res.message||'固定隧道配置已保存。');
  await serviceStatus();
 });
};
$('clearTunnelConfig').onclick=async()=>{
 const msg=serviceSnapshot?.runtime&&serviceSnapshot?.remoteRoot?'将删除本机保存的 Tunnel Token 与固定域名，并通知运行中的实例切换回 *.trycloudflare.com 临时隧道（约 1-2 秒，不影响已加载模型与任务）。':'将删除本机保存的 Tunnel Token 与固定域名，后续启动恢复使用默认 *.trycloudflare.com 临时隧道。';
 if(!await confirmAction('恢复默认临时隧道？',msg))return;
 run(async()=>{
  const res=await call('ClearTunnelConfig');
  tunnelURLDirty=false;tunnelFeedbackAt=Date.now();
  $('tunnelCustomURL').value='';$('tunnelTokenInput').value='';$('tunnelTokenInput').type='password';$('toggleTunnelToken').textContent='显示';
  $('tunnelConfigMessage').textContent=res.message||'已恢复默认临时隧道。';
  note(res.message||'已恢复默认临时隧道。');
  await serviceStatus();
 });
};
const copyLocalText=async text=>{
 if(!text)throw new Error('没有可复制的内容。');
 try{
  await call('CopyText',text);
  return;
 }catch{}
 if(navigator.clipboard?.writeText){
  try{
   await navigator.clipboard.writeText(text);
   return;
  }catch{}
 }
 const ta=document.createElement('textarea');
 ta.value=text;ta.style.position='fixed';ta.style.opacity='0';
 document.body.appendChild(ta);ta.select();
 let copied=false;
 try{copied=document.execCommand('copy')}finally{document.body.removeChild(ta)}
 if(!copied)throw new Error('无法写入系统剪贴板，请手动选中复制。');
};
const saveServiceConfigUpdate=async patch=>{
 if(busy)return false;
 const allocatedAcc=(serviceSnapshot?.runtime&&!serviceSnapshot?.remoteRoot)?serviceSnapshot.accelerator:'';
 const st=patch.serviceType||(serviceSnapshot?.serviceType||'toybox');
 const targetSpec=serviceSpec(st);
 const next={
  serviceType:st,
  accelerator:allocatedAcc||(patch.accelerator!==undefined?patch.accelerator:$('machineType').value),
  variant:patch.variant!==undefined?patch.variant:($('serviceVariant')?.value||''),
  contextLength:targetSpec.contexts?.length?(patch.contextLength!==undefined?patch.contextLength:(Number($('serviceContextLength')?.value)||0)):0,
  confirmed:Boolean(patch.confirmed),
 };
 if(patch.loopEnabled!==undefined)next.loopEnabled=Boolean(patch.loopEnabled);
 machineConfigGeneration++;
 let ok=false;
 await run(async()=>{
  await call('SaveServiceConfig',next);
  await serviceStatus(true);
  ok=true;
 });
 applyServiceControls();
 return ok;
};
const saveAllocPolicyChange=async(presetChanged)=>{
 if(busy){applyServiceControls();return}
 const preset=$('allocPreset')?.value||'single';
 let maxRounds=Number($('allocMaxRounds')?.value)||1;
 if(presetChanged&&preset!=='single'&&maxRounds<=1)maxRounds=3;
 else if(presetChanged&&preset==='single'&&maxRounds===3)maxRounds=1;
 const policy={
  preset,
  maxRounds,
  intervalSec:Number($('allocIntervalSec')?.value)||30,
 };
 machineConfigGeneration++;
 await run(async()=>{
  await call('SaveAllocationPolicy',policy);
  if(serviceSnapshot)serviceSnapshot.allocPolicy=policy;
  await serviceStatus(true);
 });
 applyServiceControls();
};
if($('allocPreset'))$('allocPreset').onchange=()=>saveAllocPolicyChange(true);
if($('allocMaxRounds'))$('allocMaxRounds').onchange=()=>saveAllocPolicyChange(false);
if($('allocIntervalSec'))$('allocIntervalSec').onchange=()=>saveAllocPolicyChange(false);
document.querySelectorAll('.service-option').forEach(btn=>{
 btn.onclick=async()=>{
  const nextType=btn.dataset.serviceType;
  const currentType=serviceSnapshot?.serviceType||'toybox';
  if(!nextType||nextType===currentType||busy)return;
  if(serviceSnapshot?.rule?.enabled&&!await confirmAction('切换定时启动的服务？','后续定时启动将改为部署 '+serviceSpec(nextType).name+'，并自动匹配兼容规格。当前不会申请实例。'))return;
  if(await saveServiceConfigUpdate({serviceType:nextType,accelerator:'',variant:'',contextLength:0,confirmed:true})){
   const boundAcc=(serviceSnapshot?.runtime&&!serviceSnapshot?.remoteRoot)?serviceSnapshot.accelerator:'';
   note(boundAcc?('已为当前 '+boundAcc+' 实例绑定 '+serviceSpec(nextType).name+'，点击「部署并启动」开始安装。'):('已切换服务为 '+serviceSpec(nextType).name+'。'));
  }
 };
});
if($('serviceVariant'))$('serviceVariant').onchange=async()=>{
 const st=serviceSnapshot?.serviceType||'toybox';
 const variant=$('serviceVariant').value;
 if(busy){applyServiceControls();return}
 const spec=serviceSpec(st);
 let accel=$('machineType').value;
 const vSpec=(spec.variants||[]).find(v=>v.id===variant);
 if(vSpec&&vSpec.accelerators&&!vSpec.accelerators.includes(accel)){
  accel=vSpec.defaultGPU||vSpec.accelerators[0]||accel;
 }
 let nextCtx=Number($('serviceContextLength')?.value)||0;
 if(vSpec&&Array.isArray(vSpec.contextValues)&&vSpec.contextValues.length&&!vSpec.contextValues.includes(nextCtx)){
  const sorted=[...vSpec.contextValues].sort((a,b)=>a-b);
  const capped=sorted.filter(v=>v<=nextCtx);
  nextCtx=capped.length?capped[capped.length-1]:(vSpec.defaultContext||sorted[0]);
 }
 if(serviceSnapshot?.rule?.enabled&&!await confirmAction('更改定时启动的模型规格？','后续定时启动将使用 '+variant+'（'+accel+'）。当前不会申请实例。')){applyServiceControls();return}
 await saveServiceConfigUpdate({serviceType:st,accelerator:accel,variant,contextLength:nextCtx,confirmed:true});
};
if($('serviceContextLength'))$('serviceContextLength').onchange=async()=>{
 const st=serviceSnapshot?.serviceType||'toybox';
 const ctx=Number($('serviceContextLength').value)||0;
 if(busy){applyServiceControls();return}
 if(serviceSnapshot?.rule?.enabled&&!await confirmAction('更改定时启动的上下文长度？','后续定时启动将使用上下文长度 '+ctx+'。当前不会申请实例。')){applyServiceControls();return}
 await saveServiceConfigUpdate({serviceType:st,accelerator:$('machineType').value,variant:$('serviceVariant')?.value||'',contextLength:ctx,confirmed:true});
};
if($('serviceLoopEnabled'))$('serviceLoopEnabled').onchange=async()=>{
 const st=serviceSnapshot?.serviceType||'toybox';
 const loopEnabled=Boolean($('serviceLoopEnabled').checked);
 if(busy){applyServiceControls();return}
 if(serviceSnapshot?.rule?.enabled&&!await confirmAction('更改定时启动的 Loop (2 steps) 设置？','后续定时启动将'+(loopEnabled?'启用 Loop (2 steps)（关闭 MTP 提速）':'关闭 Loop（启用 MTP 提速）')+'。当前不会申请实例。')){applyServiceControls();return}
 await saveServiceConfigUpdate({serviceType:st,accelerator:$('machineType').value,variant:$('serviceVariant')?.value||'',contextLength:Number($('serviceContextLength')?.value)||0,loopEnabled,confirmed:true});
};
if($('copyAnthropicBaseURL'))$('copyAnthropicBaseURL').onclick=()=>run(async()=>{await copyLocalText($('anthropicBaseURL').value);note('Anthropic Base URL 已复制。')});
if($('copyClaudeCodeCmd'))$('copyClaudeCodeCmd').onclick=()=>run(async()=>{
 const base=$('anthropicBaseURL').value||'$ANTHROPIC_BASE_URL';
 const model=serviceSnapshot?.modelName||serviceSpec(serviceSnapshot?.serviceType).defaultModelName||'glm-5.3';
 await copyLocalText(`ANTHROPIC_BASE_URL="${base}" ANTHROPIC_AUTH_TOKEN="<在上方查看API Token>" ANTHROPIC_MODEL="${model}" claude`);
 note('Claude Code 启动命令模板已复制。');
});
