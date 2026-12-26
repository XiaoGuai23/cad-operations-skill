/* CAD Studio · local, parameter-driven part editor. No external libraries. */
(function () {
'use strict';
const $ = id => document.getElementById(id);
const all = (q, root=document) => Array.from(root.querySelectorAll(q));
const safe = value => String(value == null ? '' : value).replace(/[&<>"']/g, c => ({
  '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'
})[c]);
const copy = v => JSON.parse(JSON.stringify(v));
const clamp = (x,a,b) => Math.max(a, Math.min(x,b));
const number = (v,d=2) => Number(v).toLocaleString('zh-CN', {maximumFractionDigits:d});
const round = v => Math.round(v * 1000)/1000;
const paths = {
  part:'M3 7 12 2l9 5v10l-9 5-9-5ZM3 7l9 5 9-5M12 12v10M7 5l9 5',
  cube:'M3 7 12 2l9 5v10l-9 5-9-5ZM3 7l9 5 9-5M12 12v10',
  model:'M3 9l9-5 9 5v9l-9 4-9-4ZM3 9l9 4 9-4M12 13v9M12 1v8m-3-3 3 3 3-3',
  edit:'M4 16 17 3l4 4L8 20l-5 1 1-5ZM14 6l4 4M14 21h7',
  back:'M20 12H4l6-6M4 12l6 6',
  new:'M5 3h9l5 5v13H5ZM14 3v6h5M9 14h6M12 11v6',
  down:'m6 9 6 6 6-6',folder:'M2 7V5h8l2 3h9v3M2 7v12h17l3-8H5l-3 8',
  save:'M4 3h13l4 4v14H3V3ZM8 3v6h8V3M7 21v-8h10v8',
  undo:'M8 5 3 10l5 5M3 10h11a6 6 0 0 1 6 6v3', redo:'m16 5 5 5-5 5M21 10H10a6 6 0 0 0-6 6v3',
  boss:'M2 13l4-2m12 0 4 2-10 5-10-5v4l10 5 10-5v-4M6 12V5l6-3 6 3v7l-6 3-6-3M6 5l6 3 6-3M12 8v7M12 18v4',
  cut:'m2 8 10-5 10 5v8l-10 5-10-5ZM2 8l10 5 10-5M12 13v8M8 8a4 1.9 0 1 0 8 0 4 1.9 0 1 0-8 0Z',
  rebuild:'M20 11a8 8 0 0 0-14-5L3 9m0-6v6h6m-5 4a8 8 0 0 0 14 5l3-3m0 6v-6h-6',
  download:'M12 3v12m-5-5 5 5 5-5M3 15v5h18v-5',
  expand:'m7 7 5-5 5 5M7 17l5 5 5-5M3 12h18', collapse:'m7 2 5 5 5-5M7 22l5-5 5 5M3 12h18',
  close:'M5 5l14 14M5 19 19 5',
  history:'M4 8V3M4 8h5M4 8a9 9 0 1 1-.6 6M12 7v5l3 2',
  upArr:'M12 20V4m-6 6 6-6 6 6', downArr:'M12 4v16m-6-6 6 6 6-6',
  hide:'M3 3l18 18M5.5 6.5Q3 8 1 12q8 12 17 5M10 5q8-1 13 7l-2.7 3.3M9 9a4 4 0 0 0 6 6',
  eye:'M1 12Q12-3 23 12 12 27 1 12M8 12a4 4 0 1 0 8 0 4 4 0 1 0-8 0',
  trash:'M3 6h18M9 6V3h6v3m-10 0 1 15h12l1-15M10 10v7m4-7v7',
  shade:'M2 12a10 10 0 1 0 20 0 10 10 0 1 0-20 0M7 19 19 7M12 21l9-9m-4 8 3-3',
  measure:'M3 5v14M21 5v14M3 12h18M7 8l-4 4 4 4m10-8 4 4-4 4',
  grid:'M3 3h7v7H3ZM14 3h7v7h-7ZM3 14h7v7H3ZM14 14h7v7h-7Z',
  plus:'M4 12h16M12 4v16',minus:'M4 12h16',fit:'M3 9V3h6m6 0h6v6M3 15v6h6m6 0h6v-6M8 8h8v8H8Z',
  alert:'M12 2 1 21h22ZM12 9v5m0 3v.5', reset:'M4 3v6h6M4 9a9 9 0 1 1-1 5',
  check:'m4 12 5 5L20 6',tree:'M5 2v16h5M5 7h5M11 4h10v6H11Zm0 11h10v6H11Z',
  settings:'M4 6h6m4 0h6M4 18h8m4 0h4M8 12h12M4 12h.1M10 4h4v4h-4ZM4 10h4v4H4Zm8 6h4v4h-4Z',
  help:'M2 12a10 10 0 1 0 20 0 10 10 0 1 0-20 0M9 9a3 3 0 1 1 4.5 2.6Q12 12.5 12 14M12 17v.2',
  dots:'M5 11.75v.5M12 11.75v.5M19 11.75v.5',
  sketch:'M18 4H3v16h15v-4M20 3l2 2L11 16l-4 1 1-4L19 2Z',
  plane:'M2 16 9 6h13l-7 10ZM4 19h11M12 3v16',
  origin:'M4 20 12 12V2m0 10h10M9 5l3-3 3 3M19 9l3 3-3 3M9 20H4v-5',
  circle:'M3 12a9 9 0 1 0 18 0 9 9 0 1 0-18 0M12 12h.2',
  rect:'M2 5h20v14H2Z',slot:'M8 6h8a6 6 0 0 1 0 12H8A6 6 0 0 1 8 6Z',
  polygon:'m12 2 10 8-4 11H6L2 10Z',
  diameter:'M4 12a8 8 0 1 0 16 0 8 8 0 1 0-16 0M4 22 20 2',
  polar:'M10 4a2 2 0 1 0 4 0 2 2 0 1 0-4 0ZM10 20a2 2 0 1 0 4 0 2 2 0 1 0-4 0ZM2 12a2 2 0 1 0 4 0 2 2 0 1 0-4 0ZM18 12a2 2 0 1 0 4 0 2 2 0 1 0-4 0ZM5 8l3-3m8 0 3 3m0 8-3 3M5 16l3 3'
};
const iconSvg = name => '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="'+paths[name]+'"/></svg>';
const icon = name => '<i data-ico="'+name+'">'+iconSvg(name)+'</i>';
all('i[data-ico]').forEach(el=>{el.innerHTML=iconSvg(el.dataset.ico);});
const API = '/api/v1/solidworks/';
const SCHEMA='cad-skill.sw/1';
const profiles={circle:'圆形',rect:'矩形',slot:'长圆槽',polygon:'多边形'};
const role = f => f.op === 'boss' ? '拉伸凸台' : '拉伸切除';
const own = (o,k) => Object.prototype.hasOwnProperty.call(o,k);
const shortName = /^[A-Za-z0-9_\- .\u3400-\u9fff]{1,36}$/u;
const validName = s => typeof s==='string'&&shortName.test(s)&&s===s.trim()&&/[^ .]/.test(s);
const fields=['id','name','op','profile','support','x','y','depth','through','diameter','width','height','radius','pattern','points','suppressed','counterbore_of'];
const isPilot=f=>f?.op==='cut'&&f.profile==='circle'&&f.through===true;
function requireKeys(obj,allowed) {
  if(!obj || typeof obj!=='object' || Array.isArray(obj))throw Error('文件中的对象格式不正确。');
  const unknown=Object.keys(obj).find(k=>!allowed.includes(k));
  if(unknown!==undefined)throw Error('文件包含未知字段 “'+unknown.slice(0,50)+'”。');
}
function featureError(f,txt){const e=Error('“'+f.name+'”'+txt); e.featureId=f.id;throw e;}
function validateModel(m) {
  requireKeys(m,['schema','name','units','features']);
  if(m.schema!==SCHEMA||m.units!=='mm'||!Array.isArray(m.features)||!m.features.length||m.features.length>64)throw Error('请选择以毫米为单位、含 1 至 64 个特征的工作树 JSON。');
  if(!validName(m.name))throw Error('零件名称限 1 至 36 个中英文字符、数字、空格、点、下划线或短横线。');
  const ids=new Map(),names=new Set();
  for(const f of m.features){
    requireKeys(f,fields);
    if(typeof f.id!=='string'||!/^[A-Za-z][A-Za-z0-9_-]{0,31}$/.test(f.id)||ids.has(f.id.toLowerCase()))throw Error('特征 ID 无效或重复。');
    if(!validName(f.name))throw Error('特征名称限 1 至 36 个中英文字符、数字、空格、点、下划线或短横线。');
    if(names.has(f.name.toLowerCase()))featureError(f,'的名称与其他特征重复。');
    if(typeof f.profile!=='string'||!own(profiles,f.profile)||!['boss','cut'].includes(f.op))featureError(f,'的特征类型或草图轮廓不支持。');
    const validFields=sketchDims(f);
    if(['width','height','radius','diameter','points'].some(k=>own(f,k)&&!validFields.includes(k)))featureError(f,'包含不适用于当前草图轮廓的参数。');
    if(['suppressed','through'].some(k=>own(f,k)&&typeof f[k]!=='boolean'))featureError(f,'的开关值无效。');
    if(!ids.size&&(f.suppressed||f.op!=='boss'))featureError(f,'必须是未压缩的基体凸台。');
    if(own(f,'support')&&typeof f.support!=='string')featureError(f,'的支撑面引用无效。');
    if(f.support){
      const base=ids.get(f.support.toLowerCase());
      if(!base||base.id!==f.support||base.op!=='boss')featureError(f,'需要一个位于它之前的支撑凸台。');
      if(base.suppressed&&!f.suppressed)featureError(f,'依赖已压缩的 “'+base.name+'”。请先解除压缩或修改支撑面。');
    }
    if(f.op==='cut'&&!f.through&&!f.support)featureError(f,'需要选择盲切的起始面。');
    if(f.through&&(f.op!=='cut'||f.support||own(f,'depth')))featureError(f,'的贯穿设置不能指定深度或支撑面。');
    if(own(f,'counterbore_of')){
      if(typeof f.counterbore_of!=='string'||f.profile!=='circle'||f.op!=='cut'||f.through)featureError(f,'仅限圆形盲切关联通孔。');
      if(f.counterbore_of){
        const pilot=ids.get(f.counterbore_of.toLowerCase());
        if(!isPilot(pilot)||pilot.id!==f.counterbore_of)featureError(f,'必须关联排在前面的圆形通孔。');
        if(pilot.suppressed&&!f.suppressed)featureError(f,'的配对通孔已压缩，请先解除压缩。');
        if(['x','y','pattern'].some(k=>own(f,k)))featureError(f,'已继承通孔中心和阵列，不能另设孔位。');
        if(!(f.diameter>pilot.diameter+1e-6))featureError(f,'的沉孔直径必须大于配对通孔。');
      }
    }
    const positive=(v)=>Number.isFinite(v)&&v>0;
    if(!f.through&&!positive(f.depth))featureError(f,'的深度必须大于零。');
    if(['x','y','radius','width','height','diameter','depth'].some(k=>own(f,k)&&!Number.isFinite(f[k])))featureError(f,'的尺寸必须是有效数字。');
    if(f.profile==='circle'&&!positive(f.diameter))featureError(f,'的直径必须大于零。');
    if(['slot','rect'].includes(f.profile)&&(!positive(f.width)||!positive(f.height)))featureError(f,'的宽度和高度必须大于零。');
    if(f.profile==='slot'&&f.width<=f.height)featureError(f,'的槽长必须大于槽宽。');
    if(f.profile==='rect'&&f.radius&&(f.radius<.005||2*f.radius>=Math.min(f.width,f.height)-.000001))featureError(f,'的圆角半径应为零，或至少 0.005 mm 且小于短边的一半。');
    if(f.profile==='polygon'&&(!Array.isArray(f.points)||f.points.length<3||f.points.length>128||f.points.some(a=>!Array.isArray(a)||a.length!==2||!a.every(Number.isFinite))))featureError(f,'的多边形需要 3 到 128 组有效坐标。');
    if(own(f,'pattern')){
      const p=f.pattern;
      if(f.profile!=='circle'||!p||!['polar','grid'].includes(p.kind))featureError(f,'只能为圆形轮廓设置环形或矩形阵列。');
      if(p.kind==='polar'){
        requireKeys(p,['kind','count','pcd','angle']);
        if(!Number.isInteger(p.count)||p.count<2||p.count>64||!positive(p.pcd)||p.pcd<=f.diameter||own(p,'angle')&&!Number.isFinite(p.angle))featureError(f,'需设置 2 至 64 个轮廓，分布圆直径应大于单个轮廓直径。');
      }else{
        requireKeys(p,['kind','nx','ny','pitch_x','pitch_y']);
        if(![p.nx,p.ny].every(v=>Number.isInteger(v)&&v>=1&&v<=64)||p.nx*p.ny<2||p.nx*p.ny>64||!positive(p.pitch_x)||!positive(p.pitch_y))featureError(f,'的阵列数量应为正整数，合计 2 到 64 个，间距应大于零。');
      }
    }
    ids.set(f.id.toLowerCase(),f);names.add(f.name.toLowerCase());
  }
  return m;
}
function errorText(o) {
  if(o==null)return '';
  if(typeof o==='string')return o;
  if(Array.isArray(o))return o.map(errorText).join('；');
  if(typeof o==='object')return errorText(o.message || o.msg || o.detail || o.error || JSON.stringify(o));
  return String(o);
}
async function request(endpoint,body,signal,file=false) {
  const opt={method:body?'POST':'GET',credentials:'same-origin',mode:'same-origin',redirect:'error',signal,
    cache:'no-store',headers:{'X-CAD-Skill':'solidworks'}};
  if(body){opt.headers['Content-Type']='application/json';opt.body=body instanceof Blob?body:JSON.stringify(body);}
  let r;
  try {r=await fetch(API+endpoint,opt);}
  catch(e){if(e.name==='AbortError')throw e; throw Error('无法连接本机建模服务，请确认工作台仍在运行。');}
  if(r.ok&&file&&!/json|text\/html/i.test(r.headers.get('Content-Type')||'')){
    const blob=await r.blob();if(!blob.size)throw Error('没有收到完整文件。');
    const receipt=r.headers.get('X-CAD-Readback');
    return {blob,receipt:receipt?JSON.parse(receipt):null};
  }
  let data;
  try{data=await r.json();}catch(e){throw Error('服务返回了无法识别的结果（HTTP '+r.status+'）。');}
  if(!r.ok||file){
    const err=Error(errorText(data.detail||data.error||data.message||data)||'请求失败（HTTP '+r.status+'）。');
    err.featureId=data.feature_id||data.detail?.feature_id||null;
    err.sw1Conflict=data.sw1_conflict===true;throw err;
  }
  return data;
}
const narrow=window.matchMedia('(max-width:940px)');
const tree=$('tree'),editor=$('editor'),canvas=$('mesh'),ctx=canvas.getContext('2d');
let model=null, selected='',draft=null,changed=false,creating=false,cutoff=null,examples=[],nativeOK=false;
let state='working',serial=0,pending=null,lastGood='',badId='',saved='',exporting='',revision=0,sourceSeq=0;
const openIds=new Set(), openSketch=new Set(), undo=[], redo=[];
let openedRoot=true,showPlanes=false,menuOwner=null,timer,rollTimer;
let active = ()=>model?.features.find(f=>f.id===selected);
const index = ()=>model?model.features.findIndex(f=>f.id===selected):-1;
const treeString=()=>JSON.stringify(model);
const key=()=>treeString()+'#'+cutoff;
const dirty=()=>changed||!!model&&treeString()!==saved;
const canOutput=()=>!!model&&!changed&&cutoff===null&&state==='ready'&&lastGood===key()&&!exporting;
function notify(message,ms=3000){
  clearTimeout(timer);$('toast').textContent=message;$('toast').hidden=false;
  timer=setTimeout(()=>{$('toast').hidden=true;},ms);
}
function errorBox(title,message){
  $('problem').querySelector('b').textContent=title;
  $('problem').querySelector('p').textContent=message;
  $('problem').hidden=false;
}
function status(){
  let k=state,label={working:'重建中',ready:'重建完成',error:'重建失败'}[k];
  if(exporting){k='working';label=exporting==='sldprt'?'等待 SOLIDWORKS':'导出中';}
  else if(!model)label=state==='error'?'加载失败':'读取示例';
  else if(changed){k='dirty';label='参数待应用';}
  else if(cutoff!==null&&state==='ready'){k='dirty';label='回滚预览';}
  $('status').className='status '+k;
  $('status').querySelector('b').textContent=label;
  const idx=index(), len=model?.features.length||0,root=idx<=0,blocked=!!exporting;
  $('build').disabled=!model||blocked;
  $('apply').disabled=!model||blocked||(!changed&&state==='working');
  $('apply').querySelector('span').textContent=creating?'创建并重建':changed?'应用并重建':'重新生成';
  $('cancelEdit').disabled=!changed||blocked;
  $('save').disabled=!model||blocked;
  $('rename').disabled=!model||blocked;
  $('examples').disabled=blocked;
  $('formats').disabled=!canOutput();
  $('native').disabled=!canOutput();
  const unavailable=cutoff!==null?'请恢复至末尾，再导出完整零件。':changed?'请先应用编辑并等待重建完成。':state!=='ready'?'请先完成重建。':'';
  $('formats').title=unavailable||'导出 STEP、STL 或 GLB';
  $('native').title=unavailable||(nativeOK?'通过本机 SOLIDWORKS 生成原生零件':'了解本机 SOLIDWORKS 要求');
  $('undo').disabled=blocked||(!undo.length&&!changed);
  $('redo').disabled=blocked||!redo.length||changed;
  $('moveUp').disabled=blocked||idx<=1||changed;
  $('moveDown').disabled=blocked||root||idx===len-1||changed;
  $('suppress').disabled=$('delete').disabled=blocked||root||changed;
  $('suppress').innerHTML=active()?.suppressed?icon('eye')+'<span>解除压缩</span>':icon('hide')+'<span>压缩</span>';
  $('suppress').title=active()?.suppressed?'解除特征压缩':'压缩特征，保留其参数';
  $('addBoss').disabled=$('addCut').disabled=blocked||!model||len>=64||cutoff!==null||creating;
  $('timeline').disabled=blocked||len<=1||changed;
  $('timeline').max=String(Math.max(1,len));$('timeline').value=String(cutoff||len||1);
  $('stageLabel').textContent=len?(cutoff||len)+' / '+len:'—';
  $('toEnd').hidden=$('rollflag').hidden=cutoff===null;
  if(cutoff!==null)$('rollflag').textContent='已回滚至第 '+cutoff+' 步  ·  恢复至末尾';
  $('unsaved').hidden=!dirty();
  $('partName').textContent=model?.name||'未命名零件';
  document.title=(dirty()?'* ':'')+$('partName').textContent+' · CAD Studio';
  editor.inert=blocked;
  $('timeline').setAttribute('aria-valuetext',len?'第 '+(cutoff||len)+' 步，共 '+len+' 步':'无特征');
  $('mesh').style.opacity=state==='error'?'.42':state==='working'?'.66':'1';
  if(changed||state!=='ready'||!showLabels)$('dimension').hidden=true;
}
function mobile(panel=''){
  $('workspace').classList.toggle('show-tree',panel==='tree'&&narrow.matches);
  $('workspace').classList.toggle('show-props',panel==='props'&&narrow.matches);
  $('scrim').hidden=!panel||!narrow.matches;
}
function actionButton(name,text,ico,attr=''){
  return '<button type="button" data-act="'+name+'" '+attr+'>'+(ico?icon(ico):'')+text+'</button>';
}
function modal(title,html,confirm='确定',options={}){
  const d=$('dialog'),body=$('dlgBody');
  $('dlgTitle').textContent=title;body.innerHTML=html;
  $('dlgConfirm').textContent=confirm;
  $('dlgConfirm').classList.toggle('destructive',!!options.destructive);
  $('dlgCancel').hidden=!!options.notice;$('dlgError').hidden=true;
  d.returnValue='cancel';
  return new Promise(resolve=>{
    const close=()=>{d.removeEventListener('close',close);$('dialogForm').onsubmit=null;resolve(d.returnValue==='ok'?((options.input||options.choice)?$('dlgValue').value.trim():true):false);};
    d.addEventListener('close',close);
    $('dialogForm').onsubmit=e=>{
      e.preventDefault();
      if(options.input&&!validName($('dlgValue').value.trim())){
        $('dlgError').hidden=false;$('dlgError').textContent='请输入 1 至 36 个中英文字符、数字、空格、点、下划线或短横线。';return;
      }
      d.close('ok');
    };
    d.showModal();
    if(options.input){$('dlgValue').focus();$('dlgValue').select();}
    else if(options.destructive)$('dlgCancel').focus();else $('dlgConfirm').focus();
  });
}
function notice(title,text){
  return modal(title,'<p>'+safe(text)+'</p>','知道了',{notice:true});
}
async function discardQuestion(){
  if(!changed)return true;
  const answer=await modal('还有未应用的修改','<p>放弃当前编辑，继续下一步？已应用的特征不会被删除。</p>','放弃编辑',{destructive:true});
  if(answer)resetEdit();
  return !!answer;
}

/* Feature tree. The rollback cursor is a viewing aid and never changes the JSON. */
const labels={x:'中心 X',y:'中心 Y',diameter:'直径',width:'宽度',height:'高度',radius:'圆角半径',
  depth:'深度',points:'顶点',count:'数量',pcd:'分布圆直径',angle:'起始角',nx:'X 数量',ny:'Y 数量',pitch_x:'X 间距',pitch_y:'Y 间距'};
const unit=k=>['count','nx','ny','points'].includes(k)?'':k==='angle'?'°':'mm';
const fieldTitle=(f,k)=>f.profile==='slot'&&k==='width'?'槽长':f.profile==='slot'&&k==='height'?'槽宽':labels[k];
const mainDim=f=>f.profile==='circle'?'diameter':f.profile==='polygon'?(f.through?'points':'depth'):'width';
const sketchDims=f=>({circle:['diameter'],rect:['width','height','radius'],slot:['width','height'],polygon:['points']})[f.profile];
const groupDims=f=>!f.pattern?[]:f.pattern.kind==='polar'?['count','pcd','angle']:['nx','ny','pitch_x','pitch_y'];
const fieldValue=(f,k)=>groupDims(f).includes(k)?(f.pattern[k]??0):f[k]??0;
const groupSize=f=>f.pattern?(f.pattern.count||f.pattern.nx*f.pattern.ny):1;
// Placement has one owner. A linked recess never serializes its own pattern.
const placement=f=>f.counterbore_of?model.features.find(item=>item.id===f.counterbore_of):f;
function setPilot(f,id){
  const old=placement(f);
  for(const k of ['x','y','pattern']){
    if(id)delete f[k];
    else if(old&&own(old,k))f[k]=copy(old[k]);
  }
  f.counterbore_of=id;
}
function drawTree(reveal=false){
  if(!model)return;
  const features=model.features;
  $('count').textContent=String(features.length);
  const expanded=openedRoot&&features.every(f=>openIds.has(f.id)&&openSketch.has(f.id));
  $('expand').innerHTML=icon(expanded?'collapse':'expand');
  $('expand').title=expanded?'折叠全部特征':'展开全部特征';
  $('expand').setAttribute('aria-label',$('expand').title);
  $('stops').innerHTML='<b></b>'.repeat(features.length);
  const twist=(name,on,id='')=>'<button class="twist" data-act="'+name+'" data-id="'+id+'" aria-label="'+(on?'折叠':'展开')+'" aria-expanded="'+on+'">'+icon('down')+'</button>';
  const spacer='<span class="space"></span>';
  function row(cls,left,key,ico,title,attrs='',hint='',tail='',expanded=null){
    return '<div class="node '+cls+'" role="treeitem"'+(expanded===null?'':' aria-expanded="'+expanded+'"')+'>'+left+
      actionButton(key,'<span>'+safe(title)+'</span>'+(hint?'<span class="mini">'+safe(hint)+'</span>':''),ico,
        'class="tree-choice" title="'+safe(title)+'" '+attrs)+tail+'</div>';
  }
  let html=row('parent',twist('root',openedRoot),'root','part',model.name,'','','',openedRoot);
  if(openedRoot){
    const branch='<div class="branch" role="group">';
    html+=branch+row('',twist('planes',showPlanes),'planes','origin','基准几何体','','','',''+showPlanes);
    if(showPlanes){
      html+=branch;
      for(const [v,n] of [['front','前视基准面 · XY'],['top','上视基准面 · XZ'],['side','右视基准面 · YZ']])
        html+=row('child',spacer,'plane','plane',n,'data-plane="'+v+'"');
      html+='</div>';
    }
    features.forEach((f,i)=>{
      const id=f.id,attr='data-id="'+id+'"',open=openIds.has(id),sketch=openSketch.has(id);
      const muted=f.suppressed||(cutoff!==null&&i>=cutoff);
      const cls=(id===selected&&!creating?'active ':'')+(muted?'muted ':'')+(id===badId?'error ':'');
      const owner=placement(f),count=groupSize(owner);
      const hint=id===badId?'有误':f.suppressed?'压缩':muted?'回滚后':f.counterbore_of?'联动 × '+count:count>1?'× '+count:'';
      const more=actionButton('feature-menu','','dots',attr+' class="dots" aria-label="特征操作" aria-haspopup="true"');
      html+=row(cls,twist('toggle',open,id),'select',f.op,f.name,attr+' aria-pressed="'+(id===selected&&!creating)+'"',hint,more,open);
      function dim(k){
        const v=k==='points'?f.points.length+' 点':number(fieldValue(f,k),5)+(unit(k)?' '+unit(k):'');
        return row('child',spacer,'field','measure',fieldTitle(f,k),attr+' data-field="'+k+'"',v);
      }
      if(open){
        html+=branch+row('child',twist('sketch',sketch,id),'field','sketch','草图 '+(i+1)+' · '+profiles[f.profile],attr+' data-field="'+sketchDims(f)[0]+'"','','',sketch);
        if(sketch){
          html+=branch+sketchDims(f).map(dim).join('');
          html+=f.counterbore_of?row('child',spacer,'select','polar','跟随 '+owner.name,'data-id="'+owner.id+'"'):
            ['x','y',...groupDims(f)].map(dim).join('');
          html+='</div>';
        }
        html+=f.through?row('child',spacer,'field','measure','完全贯穿',attr+' data-field="through"'):dim('depth');
        html+='</div>';
      }
      if(cutoff===i+1)html+='<div class="rollback-marker" title="回滚位置"></div>';
    });
    html+='</div>';
  }
  tree.innerHTML=html;
  if(reveal)tree.querySelector('.active')?.scrollIntoView({block:'nearest'});
}
function toggleSet(set,id){if(set.has(id))set.delete(id);else set.add(id);}
function availableBases(){
  return model.features.slice(0,creating?model.features.length:index()).filter(f=>f.op==='boss'&&(!f.suppressed||f.id===draft.support));
}
function drawEditor(resetScroll=false){
  if(!draft)return;
  const f=draft;
  function input(k){
    const v=fieldValue(f,k),suffix=unit(k);
    return '<label class="field"><span>'+fieldTitle(f,k)+'</span><input type="number" required name="'+k+'" '+
      (suffix?'class="has-unit" ':'')+'step="'+(suffix?'any':'1')+'" value="'+safe(v)+'">'+
      (suffix?'<span class="marker">'+suffix+'</span>':'')+'</label>';
  }
  function select(k,title,value,options){
    return '<label class="field"><span>'+title+'</span><select name="'+k+'">'+options.map(([v,s])=>
      '<option value="'+safe(v)+'"'+(value===v?' selected':'')+'>'+safe(s)+'</option>').join('')+'</select></label>';
  }
  const two=(keys)=>'<div class="two">'+keys.map(input).join('')+'</div>';
  const block=(ico,name)=>'<section class="edit-block"><h3>'+icon(ico)+name+'</h3>';
  let html='<div class="edit-top"><span class="edit-pic '+f.op+'">'+icon(f.op)+'</span><div><strong>'+
    (creating?'新建':'')+role(f)+'</strong><small>'+(creating?'添加至特征树末尾':'特征 '+(index()+1)+'  /  '+model.features.length)+
    (f.suppressed?' · 已压缩':cutoff!==null&&index()>=cutoff?' · 回滚范围外':'')+'</small></div></div>'+
    '<section class="edit-block"><label class="field"><span>特征名称</span><input name="name" required maxlength="36" value="'+safe(f.name)+'"></label></section>';
  html+=block('sketch','草图轮廓')+'<div class="profile-buttons">'+Object.entries(profiles).map(([k,v])=>
    actionButton('profile',v,k,'data-profile="'+k+'" aria-pressed="'+(k===f.profile)+'" class="'+(f.profile===k?'selected':'')+'"')).join('')+'</div>';
  if(f.profile==='polygon'){
    html+='<label class="field"><span>相对坐标 X, Y</span><textarea required name="points" spellcheck="false">'+safe(
      f.points.map(p=>p.join(', ')).join('\n'))+'</textarea></label><p class="subtle">按逆时针顺序每行填一个顶点，末行无需重复起点。</p>';
  }else if(f.profile==='circle')html+=input('diameter');
  else html+=two(['width','height'])+(f.profile==='rect'?input('radius'):'');
  if(!f.counterbore_of)html+=two(['x','y']);
  html+='</section>';
  html+=block(f.op,f.op==='boss'?'拉伸设置':'切除设置');
  if(f.op==='cut')html+=select('through','终止条件',f.through?'yes':'no',[['yes','完全贯穿'],['no','指定深度']]);
  if(f.op==='cut'&&!f.through&&f.profile==='circle'){
    const pilots=model.features.slice(0,creating?model.features.length:index())
      .filter(p=>isPilot(p)&&(!p.suppressed||p.id===f.counterbore_of));
    if(pilots.length)html+=select('counterbore_of','沉孔配对',f.counterbore_of||'',
      [['','独立盲孔'],...pilots.map(p=>[p.id,'跟随 '+p.name])]);
    if(f.counterbore_of){
      const p=placement(f);
      html+='<p class="subtle">与“'+safe(p.name)+'”的 '+groupSize(p)+' 个通孔同轴。孔位、数量和阵列参数请在通孔特征中修改。</p>';
    }
  }
  if(!f.through){
    const bases=availableBases().map(b=>[b.id,b.name+' · 顶面'+(b.suppressed?'（已压缩）':'')]);
    if(f.op==='boss')bases.unshift(['','前视基准面 · Z = 0']);
    html+=select('support','起始面',f.support||'',bases)+input('depth');
  }
  html+='</section>';
  if(f.profile==='circle'&&!f.counterbore_of){
    html+=block('polar','草图阵列')+select('pattern','排列方式',f.pattern?.kind||'none',[['none','单个轮廓'],['polar','环形阵列'],['grid','矩形阵列']]);
    if(f.pattern)html+=(f.pattern.kind==='polar'?input('pcd')+two(['count','angle']):two(groupDims(f)))+
      '<p class="subtle">各圆形轮廓位于同一张草图内，共用切除或拉伸参数。</p>';
    html+='</section>';
  }
  html+='<p id="editError" class="bad" role="alert" hidden></p>';
  editor.innerHTML=html;
  if(resetScroll)editor.scrollTop=0;
}
function focusField(k){
  mobile('props');
  const target=editor.elements.namedItem(k);
  if(target){target.focus();if(target.select)target.select();}
}
function resetEdit(){
  changed=creating=false;
  draft=active()?copy(active()):null;
  drawEditor(true);drawTree();status();schedule();
}
async function selectFeature(id,field='',openProps=false){
  if(!model||exporting||!model.features.some(f=>f.id===id))return false;
  if((creating||selected!==id)&&!await discardQuestion())return false;
  if(id!==selected){
    selected=id;draft=copy(active());drawEditor(true);
  }
  openedRoot=true;openIds.add(id);if(field&&field!=='depth')openSketch.add(id);
  drawTree(true);status();schedule();
  if(field)focusField(field);else if(openProps)mobile('props');
  return true;
}
function readEditor(){
  for(const el of editor.elements){
    const k=el.name;if(!k||el.tagName==='SELECT')continue;
    if(k==='name')draft.name=el.value.trim();
    else if(k==='points')draft.points=el.value.trim().split(/\r?\n/).filter(row=>row.trim()).map(row=>
      row.trim().split(/\s*[,，]\s*|\s+/).map(v=>v===''?NaN:Number(v)));
    else (groupDims(draft).includes(k)?draft.pattern:draft)[k]=el.valueAsNumber;
  }
  const support=editor.elements.namedItem('support');
  if(support)draft.support=support.value;
}
function editChanged(){
  changed=true;
  $('editError').hidden=true;
  status();schedule();
}
function reshape(profile){
  if(!draft||profile===draft.profile)return;
  readEditor();
  const f=draft,w=f.width||f.diameter||20,h=f.height||round(w*.65);
  if(f.counterbore_of)setPilot(f,'');
  for(const k of ['width','height','diameter','radius','points','pattern','counterbore_of'])delete f[k];
  f.profile=profile;
  if(profile==='circle')f.diameter=w;
  else if(profile==='polygon')f.points=[[-w/2,-h/2],[w/2,-h/2],[w/2,h/2],[-w/2,h/2]];
  else {f.width=w;f.height=profile==='slot'&&h>=w?round(w*.55):h;}
  drawEditor();editChanged();focusField(sketchDims(f)[0]);
}
editor.addEventListener('input',e=>{
  if(!draft||e.target.tagName==='SELECT')return;
  readEditor();editChanged();
});
editor.addEventListener('change',e=>{
  const t=e.target;
  if(!draft||t.tagName!=='SELECT')return;
  readEditor();
  if(t.name==='through'){
    draft.through=t.value==='yes';
    if(draft.through){
      if(draft.counterbore_of)setPilot(draft,'');
      delete draft.counterbore_of;delete draft.depth;delete draft.support;
    }
    else {const b=availableBases().filter(b=>!b.suppressed)[0];draft.support=b?.id;draft.depth=round((b?.depth||10)/2);}
  }else if(t.name==='counterbore_of'){
    setPilot(draft,t.value);
  }else if(t.name==='pattern'){
    const d=draft.diameter||10;
    if(t.value==='none')delete draft.pattern;
    if(t.value==='polar')draft.pattern={kind:'polar',count:6,pcd:round(4*d),angle:0};
    if(t.value==='grid')draft.pattern={kind:'grid',nx:2,ny:2,pitch_x:round(d*3),pitch_y:round(d*3)};
  }
  if(t.name!=='support'){drawEditor();focusField(t.name);}
  editChanged();
});
editor.addEventListener('submit',e=>{e.preventDefault();applyEdit();});
editor.addEventListener('keydown',e=>{
  if(!e.isComposing&&e.key==='Enter'&&e.target.tagName==='INPUT'){e.preventDefault();applyEdit();}
});


/* Edits are transactional. Keep the last successful mesh clearly marked on failure. */
function snapshot(){return {model:copy(model),selected,cutoff};}
function remember(list){list.push(snapshot());if(list.length>70)list.shift();}
function syncModel(reveal=true){
  if(!active())selected=model.features[0].id;
  changed=creating=false;draft=copy(active());
  if(cutoff>=model.features.length)cutoff=null;
  if(reveal){openedRoot=true;openIds.add(selected);}
  badId='';
  drawTree(reveal);drawEditor(true);status();
}
function commit(m,id,upto=cutoff){
  validateModel(m);
  remember(undo);redo.length=0;
  model=m;selected=id;cutoff=upto;revision++;
  syncModel();rebuild();
}
function historyStep(back){
  if(exporting)return;
  if(changed){if(back)resetEdit();return;}
  const list=back?undo:redo;
  if(!list.length)return;
  remember(back?redo:undo);
  const snap=list.pop();model=snap.model;selected=snap.selected;cutoff=snap.cutoff;
  revision++;syncModel();rebuild();
}
async function rebuild(){
  if(!model||exporting)return;
  clearTimeout(rollTimer);
  const seq=++serial,hash=key();
  pending?.abort();pending=new AbortController();
  state='working';$('problem').hidden=true;badId='';
  $('placeholder').hidden=!!mesh;
  $('placeholder').querySelector('span').textContent='正在重建零件…';
  $('bounds').textContent='—';$('volume').textContent=$('surface').textContent='';
  status();schedule();
  try{
    const data=await request('preview',{model,upto:cutoff},pending.signal);
    if(seq!==serial||hash!==key())return;
    const previous=mesh;
    mesh=prepareMesh(data);
    if(previous){
      const ratio=mesh.span/previous.span;
      if(ratio>2.5||ratio<.4)fit();
    }
    lastGood=hash;state='ready';
    $('placeholder').hidden=true;
    const b=data.bounds;
    $('bounds').textContent=[0,1,2].map(k=>number(b[k+3]-b[k],3)).join(' × ')+' mm';
    $('bounds').title='包围盒 · X × Y × Z';
    $('volume').textContent='体积  '+number(data.volume_mm3/1000,3)+' cm³';
    $('surface').textContent='表面积  '+number(data.area_mm2/100,2)+' cm²';
  }catch(err){
    if(seq!==serial||hash!==key()||err.name==='AbortError')return;
    state='error';badId=err.featureId||'';
    $('placeholder').querySelector('span').textContent='暂无可用预览';
    if(mesh)$('bounds').textContent='显示上次成功的模型';
    const feature=model.features.find(f=>f.id===badId);
    errorBox('重建失败'+(feature?' · '+feature.name:''),err.message+(mesh?' 画面保留上次成功的模型。':''));
    if(narrow.matches)notify('重建失败 · '+err.message,5000);
  }finally{
    if(seq===serial){pending=null;status();drawTree();schedule();}
  }
}
function editError(message){
  const el=$('editError');
  if(el){el.hidden=false;el.textContent=message;el.scrollIntoView({block:'nearest'});}
  if(narrow.matches)mobile('props');
}
function applyEdit(){
  if(!model||exporting)return false;
  if(!changed){rebuild();mobile();return true;}
  readEditor();
  const m=copy(model);
  const target=creating?m.features.length:index();
  m.features[target]=draft;
  try{
    validateModel(m);
    if(!editor.reportValidity())return false;
    const id=draft.id;
    openSketch.add(id);commit(copy(m),id,cutoff!==null&&target>=cutoff?target+1:cutoff);
    mobile();return true;
  }catch(e){editError(e.message);return false;}
}
function addFeature(op){
  if(!model||creating||cutoff!==null||model.features.length>=64)return;
  const boss=op==='boss',items=model.features;
  let i=1;
  const label=boss?'凸台':'切除';
  while(items.some(f=>f.id.toLowerCase()==='f'+i||f.name===label+i))i++;
  const b=boss?items.filter(f=>f.op==='boss'&&!f.suppressed).pop():items[0];
  const x=b.x||0,y=b.y||0,w=b.diameter||b.width||70,size=Math.min(w,b.height||w);
  draft={id:'f'+i,name:label+i,op,profile:'circle',diameter:Math.max(.1,round(size*(boss ? .84 : .065))),x,y};
  if(boss){draft.support=b.id;draft.depth=Math.max(.1,round(size*.12));}
  else{draft.through=true;draft.x=round(x+w*.31);}
  creating=changed=true;drawEditor(true);drawTree();status();schedule();focusField('diameter');
}
function setCutoff(n,delay=false){
  if(!model||changed||exporting)return;
  n=clamp(n,1,model.features.length);
  const k=n===model.features.length?null:n;
  if(k===cutoff)return;
  serial++;pending?.abort();clearTimeout(rollTimer);
  cutoff=k;state='working';
  if(index()>=n)selected=model.features[n-1].id;
  syncModel(false);schedule();
  if(delay)rollTimer=setTimeout(rebuild,140);else rebuild();
}
$('timeline').addEventListener('input',e=>setCutoff(Number(e.target.value),true));
async function treeAction(action){
  if(!model||exporting||changed)return;
  const i=index(),m=copy(model),items=m.features,f=items[i];
  if(i<=0)return;
  let id=selected,upto=cutoff;
  if(action==='delete'){
    const children=items.filter(item=>item.support===id||item.counterbore_of===id);
    if(children.length)return notice('此特征仍被引用','请先修改或删除依赖此特征的 '+children.map(c=>c.name).join('、')+'。');
    if(!await modal('删除特征','<p>确认删除 “'+safe(f.name)+'” 及其草图？可通过撤销恢复。</p>','删除',{destructive:true}))return;
    items.splice(i,1);id=items[Math.min(i,items.length-1)].id;
    if(upto!==null&&i<upto)upto--;
  }else if(action==='suppress'){
    if(!f.suppressed){
      const ids=new Set([id]),children=[];
      items.forEach(item=>{
        if(!item.suppressed&&(ids.has(item.support)||ids.has(item.counterbore_of))){ids.add(item.id);children.push(item);}
      });
      if(children.length){
        if(!await modal('同时压缩依赖特征','<p>'+safe(children.map(c=>c.name).join('、'))+
          ' 依赖此特征。确认同时压缩？参数将保留，之后可逐项解除压缩。</p>','同时压缩'))return;
        children.forEach(item=>item.suppressed=true);
      }
      f.suppressed=true;
    }else delete f.suppressed;
  }else{
    const j=i+(action==='up'?-1:1);if(j<=0||j>=items.length)return;
    [items[i],items[j]]=[items[j],items[i]];
  }
  commit(m,id,upto);
}
function loadModel(m,clean){
  validateModel(m);
  serial++;sourceSeq++;pending?.abort();clearTimeout(rollTimer);revision++;
  model=copy(m);saved=clean?treeString():'';
  undo.length=redo.length=0;cutoff=null;badId='';lastGood='';mesh=null;
  openIds.clear();openSketch.clear();openedRoot=true;showPlanes=false;
  selected=(model.features[1]&&!model.features[1].suppressed?model.features[1]:model.features[0]).id;
  openIds.add(selected);openSketch.add(selected);state='working';
  setView('iso');syncModel();mobile();rebuild();
}
async function replaceModel(m,clean){
  validateModel(m);
  if(dirty()&&!await modal('替换当前工作树','<p>当前零件有尚未保存的修改。继续将清空修改与撤销记录。</p>','继续替换',{destructive:true}))return;
  loadModel(m,clean);
}
function newDocument(shape){
  return {name:'未命名零件',units:'mm',schema:SCHEMA,features:[
    {id:'f1',name:'基体',op:'boss',profile:shape,depth:12,...(shape==='circle'?{diameter:90}:{width:120,height:80,radius:5})}
  ]};
}
async function importJSON(file){
  if(!file||exporting)return;
  const token=++sourceSeq;
  try{
    if(file.size>262144)throw Error('文件超过 256 KiB，请拆分零件。');
    // Send unparsed bytes so duplicates, malformed UTF-8 and legacy templates
    // are checked by exactly the same reader used for a CLI file.
    let result;
    try{result=await request('import',file);}
    catch(e){
      if(!e.sw1Conflict||token!==sourceSeq||exporting)throw e;
      const action=await modal('旧版沉孔位置不一致','<p>'+safe(e.message)+'</p>'+
        '<label class="field"><span>本次导入如何处理错位的沉孔</span><select id="dlgValue">'+
        '<option value="link">按通孔修正并联动</option><option value="independent">保留原位置，作为独立盲孔</option></select></label>'+
        '<p>只修改导入的工作副本，原文件保留。</p>','按所选方式导入',{choice:true});
      if(!action||token!==sourceSeq||exporting)return;
      result=await request('import?sw1='+encodeURIComponent(action),file);
    }
    if(token!==sourceSeq||exporting)return;
    const before=revision;
    await replaceModel(result.model,!result.converted&&!result.upgraded);
    if(revision!==before)notify(result.upgraded?'已处理旧版沉孔配对，请检查并另存工作树。':
      result.converted?'已转换旧版模型，请保存新的工作树。':'已导入工作树');
  }catch(e){
    if(token===sourceSeq)notice('无法导入',e instanceof SyntaxError?'请选择 UTF-8 编码的有效 JSON 文件。':e.message);
  }
}
$('file').addEventListener('change',e=>{
  const file=e.target.files[0];e.target.value='';importJSON(file);
});
function download(blob,suffix){
  let base=model.name.replace(/[^\u3400-\u9fffA-Za-z0-9 _.~-]/gu,'_').replace(/^[. ]+|[. ]+$/g,'').slice(0,70)||'零件';
  if(/^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\.|$)/i.test(base))base='_'+base;
  const a=document.createElement('a'),src=URL.createObjectURL(blob);
  a.download=base+suffix;a.href=src;
  document.body.appendChild(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(src),30000);
}
async function saveJSON(){
  if(!model||exporting||changed&&!applyEdit())return;
  let data=JSON.stringify(model,null,2)+'\n';
  if(new Blob([data]).size>262144)data=JSON.stringify(model);
  if(new Blob([data]).size>262144)return notice('无法保存工作树','工程超过 256 KiB，请拆分零件后重试。');
  const blob=new Blob([data],{type:'application/json;charset=utf-8'}),current=revision;
  if(!canOutput()){
    // During rollback or pending edits, check the whole tree before declaring it saved.
    try{await request('import',blob);}
    catch(e){return notice('无法保存工作树',e.message);}
    if(current!==revision||changed||exporting)return notify('参数已更改，请重新保存。');
  }
  download(blob,'.swmodel.json');
  saved=treeString();status();
  notify('已请求下载完整工作树 · .swmodel.json');
}
async function exportPart(format){
  if(!canOutput()||!['step','stl','glb','sldprt'].includes(format))return;
  const native=format==='sldprt';
  if(native&&!nativeOK)return notice('需要 Windows 本机版','生成 SLDPRT 需使用 Windows 本机整合包，并在本机启动已授权的 SOLIDWORKS。当前可保存工作树，或导出 STEP、STL 和 GLB。');
  if(native&&!await modal('生成原生零件','<p>请先在本机打开 SOLIDWORKS，再继续。系统将请求确认，并按当前特征顺序创建新零件。</p><p>已压缩的特征不会写入零件。建议同时保存 JSON 工作树，以保留全部编辑参数。</p>','继续生成'))return;
  if(!canOutput())return;
  exporting=format;sourceSeq++;status();
  try{
    const {blob,receipt}=await request('export',{model,format},undefined,true);
    if(native&&(!receipt||!receipt.features||!receipt.dimensions))throw Error('未收到原生特征与尺寸的验证信息。');
    download(blob,native?'.SLDPRT':'.'+format);
    if(native){
      const path='workspace/tasks/'+receipt.task+'/output/';
      const summary='已回读 '+receipt.features+' 个特征、'+receipt.dimensions+' 个驱动尺寸和 '+receipt.centers+' 个固定圆心。'+
        (receipt.paired_centers?'已核对 '+receipt.paired_centers+' 处配对沉孔。':'');
      await modal('原生零件已验证','<p>'+safe(summary)+'</p><p>已请求下载一份副本。在 SOLIDWORKS 中继续修改时，请将打开的零件另存到项目目录。</p><p>'+
        (receipt.warnings?'有 '+safe(receipt.warnings)+' 条提示，请检查报告。':'')+'安装目录内的核验记录</p><p style="overflow-wrap:anywhere"><code>'+safe(path)+'sw-report.json</code></p>','知道了',{notice:true});
    }else notify('已请求下载 '+format.toUpperCase()+' 文件');
  }catch(e){await notice('生成 '+format.toUpperCase()+' 失败',e.message);}
  finally{exporting='';status();}
}


/* Orthographic software renderer. The preview API supplies the real indexed solid.
   A depth buffer preserves holes, blind pockets and interlocking projected faces. */
const dot=(a,b)=>a[0]*b[0]+a[1]*b[1]+a[2]*b[2];
const sub=(a,b)=>[a[0]-b[0],a[1]-b[1],a[2]-b[2]];
const cross=(a,b)=>[a[1]*b[2]-a[2]*b[1],a[2]*b[0]-a[0]*b[2],a[0]*b[1]-a[1]*b[0]];
function normal(v){const r=Math.hypot(...v)||1;return v.map(n=>n/r);}
const cameras={
  iso:[normal([1,1,0]),normal([-1,1,2]),normal([1,-1,1])],
  front:[[1,0,0],[0,1,0],[0,0,1]],top:[[1,0,0],[0,0,-1],[0,1,0]],side:[[0,0,-1],[0,1,0],[1,0,0]]
};
let basis=cameras.iso,fitBasis=cameras.iso,mesh=null,zoom=1,pan=[0,0],display='edges',showLabels=true,frame=0,fast=false,idle=0;
let image=null,ids,depth,unitScale=1,renderScale=1,centerX=0,centerY=0,shownMesh=null;
function centers(f){
  const x=f.x||0,y=f.y||0,p=f.pattern;
  if(!p)return [[x,y]];
  if(p.kind==='polar')return Array.from({length:p.count},(_,i)=>{
    const a=(p.angle||0)*Math.PI/180+Math.PI*2*i/p.count;
    return [x+p.pcd*.5*Math.cos(a),y+p.pcd*.5*Math.sin(a)];
  });
  const pts=[];
  for(let j=0;j<p.ny;j++)for(let i=0;i<p.nx;i++)pts.push([x+(i-(p.nx-1)/2)*p.pitch_x,y+(j-(p.ny-1)/2)*p.pitch_y]);
  return pts;
}
function signedDistance(s,x,y){
  const f=s.f;
  if(f.profile==='circle'){
    let nearest=Infinity;
    for(const c of s.centers){const dx=x-c[0],dy=y-c[1];nearest=Math.min(nearest,dx*dx+dy*dy);}
    return Math.sqrt(nearest)-f.diameter/2;
  }
  x-=f.x||0;y-=f.y||0;
  if(f.profile==='polygon'){
    let d=Infinity,inside=false;
    for(let i=0,j=f.points.length-1;i<f.points.length;j=i++){
      const a=f.points[i],b=f.points[j],dx=b[0]-a[0],dy=b[1]-a[1],u=x-a[0],v=y-a[1];
      const t=clamp((dx*u+dy*v)/(dx*dx+dy*dy||1),0,1);
      d=Math.min(d,(u-t*dx)**2+(v-t*dy)**2);
      if((a[1]>y)!==(b[1]>y)&&x<dx*v/dy+a[0])inside=!inside;
    }
    return Math.sqrt(d)*(inside?-1:1);
  }
  const r=f.profile==='slot'?f.height*.5:f.radius||0,dx=Math.abs(x)-f.width*.5+r,dy=Math.abs(y)-f.height*.5+r;
  return Math.hypot(Math.max(0,dx),Math.max(0,dy))+Math.min(0,Math.max(dx,dy))-r;
}
/* Feature highlighting is visual only. The backend owns all geometric decisions. */
function faceOwner(sketches,a,b,c,n){
  const x=(a[0]+b[0]+c[0])/3,y=(a[1]+b[1]+c[1])/3,z=(a[2]+b[2]+c[2])/3;
  const flat=Math.abs(n[2])>.9999;
  for(let i=sketches.length-1;i>=0;i--){
    const s=sketches[i],f=s.f;
    if(flat){
      const plane=n[2]>0?s.step.top:s.step.z;
      if(f.through||Math.abs(plane-z)>.00001||n[2]<0&&f.op==='cut')continue;
    }else if(!f.through&&(z<s.low-.00001||z>s.high+.00001))continue;
    const dist=signedDistance(s,x,y);
    if(flat?dist<.00001:Math.abs(dist)<=s.tol)return i;
  }
  return -1;
}
function prepareMesh(data){
  const {vertices,faces,bounds:b,steps}=data;
  if(!vertices?.length||!faces?.length||b?.length!==6||!steps?.length||!b.every(Number.isFinite))
    throw Error('网格数据不完整，请重新生成。');
  if(!cutoff&&data.complete===false)throw Error('仅收到回滚预览，请恢复至末尾再重建。');
  const center=[0,1,2].map(k=>(b[k]+b[k+3])/2);
  const span=Math.max(...[0,1,2].map(k=>b[k+3]-b[k]));
  const points=vertices.map(v=>sub(v,center)),normals=[],owners=new Int16Array(faces.length);
  const sketches=steps.map(step=>{
    const feature=model.features.find(f=>f.id===step.id),p=placement(feature);
    const f=feature.counterbore_of?{...feature,x:p.x,y:p.y,pattern:p.pattern}:feature;
    return {f,step,centers:centers(f),low:Math.min(step.top,step.z),high:Math.max(step.top,step.z),
      tol:.00001+.0006*(f.diameter||f.radius||(f.profile==='slot'?f.height:0))};
  });
  for(let i=0;i<faces.length;i++){
    const face=faces[i],a=vertices[face[0]],p=vertices[face[1]],q=vertices[face[2]];
    const n=normal(cross(sub(p,a),sub(q,a)));
    normals.push(n);owners[i]=faceOwner(sketches,a,p,q,n);
  }
  return {points,faces,center,span,normals,owners,sketches,bounds:b,
    px:new Float64Array(points.length),py:new Float64Array(points.length),pz:new Float64Array(points.length),
    colors:new Uint8ClampedArray(faces.length*3)};
}
function setPressed(el,on){el.classList.toggle('selected',on);el.setAttribute('aria-pressed',String(on));}
function viewButtons(view){all('[data-view]').forEach(b=>setPressed(b,b.dataset.view===view));}
function fit(){fitBasis=basis;pan=[0,0];zoom=1;schedule();}
function setView(name){basis=cameras[name];fit();viewButtons(name);}
function schedule(moving=false){
  if(moving){
    fast=true;clearTimeout(idle);
    idle=setTimeout(()=>{fast=false;schedule();},125);
  }
  if(!frame)frame=requestAnimationFrame(()=>{frame=0;render();});
}
function orbit(dx,dy){
  let [u,v,n]=basis;
  const mix=(a,b,t)=>normal(a.map((k,i)=>k*Math.cos(t)+b[i]*Math.sin(t)));
  u=mix(u,n,dx*.009);n=normal(cross(u,v));
  v=mix(v,n,-dy*.009);n=normal(cross(u,v));
  basis=[u,v,n];viewButtons('');schedule(true);
}
function zoomAt(amount,x=0,y=0){
  const old=zoom;zoom=clamp(zoom*amount,.12,25);
  pan=[x-(x-pan[0])*zoom/old,y-(y-pan[1])*zoom/old];schedule(true);
}
function project(x,y,z){
  const p=sub([x,y,z],mesh.center);
  return [centerX+unitScale*dot(p,basis[0]),centerY-unitScale*dot(p,basis[1])];
}
function rasters(w,h){
  if(image&&image.width===w&&image.height===h)return;
  canvas.width=w;canvas.height=h;image=ctx.createImageData(w,h);
  ids=new Int32Array(w*h);depth=new Float32Array(w*h);
}
function rasterize(m,w,h,highlight){
  const {points,faces,normals,owners,px,py,pz,colors}=m;
  const [u,v,n]=basis,scale=unitScale*renderScale;
  ids.fill(-1);depth.fill(-Infinity);
  for(let i=0;i<points.length;i++){
    const p=points[i];
    px[i]=centerX*renderScale+dot(p,u)*scale;
    py[i]=centerY*renderScale-dot(p,v)*scale;
    pz[i]=dot(p,n)*scale;
  }
  for(let id=0;id<faces.length;id++){
    const norm=normals[id],nz=dot(norm,n);
    if(nz<=.0000001)continue;
    const nx=dot(norm,u),ny=dot(norm,v),sel=highlight>=0&&owners[id]===highlight;
    const diffuse=Math.max(0,-.42*nx+.78*ny+.46*nz),fill=Math.max(0,.9*nx-.17*ny+.28*nz);
    const spec=Math.pow(Math.max(0,-.275*nx+.44*ny+.854*nz),31);
    const sheen=Math.exp(-(((nx-.56)*9)**2))*16+Math.exp(-(((nx+.78)*6)**2))*20;
    const light=clamp(60+104*diffuse+33*fill+33*nz+spec*24+sheen+7*norm[2],48,225);
    const k=3*id;
    if(display==='lines'){
      colors[k]=sel?216:248;colors[k+1]=sel?232:251;colors[k+2]=255;
    }else if(sel){
      colors[k]=light*.69-7;colors[k+1]=light*.91+20;colors[k+2]=light*.93+52;
    }else{
      colors[k]=light-9;colors[k+1]=light+3;colors[k+2]=light+19;
    }
    const f=faces[id];
    let a=f[0],b=f[1],c=f[2];
    if(py[a]>py[b])[a,b]=[b,a];
    if(py[b]>py[c])[b,c]=[c,b];
    if(py[a]>py[b])[a,b]=[b,a];
    const ax=px[a],ay=py[a],az=pz[a],bx=px[b],by=py[b],bz=pz[b],cx=px[c],cy=py[c],cz=pz[c];
    const start=Math.max(0,Math.ceil(ay-.5)),end=Math.min(h,Math.ceil(cy-.5));
    if(end<=start)continue;
    const dx=(cx-ax)/(cy-ay),dz=(cz-az)/(cy-ay);
    for(let y=start;y<end;y++){
      const sy=y+.5,upper=sy<by;
      const d1=sy-ay,d2=upper?d1/(by-ay):(sy-by)/(cy-by);
      let xl=ax+d1*dx,zl=az+d1*dz,xr=upper?ax+d2*(bx-ax):bx+d2*(cx-bx),zr=upper?az+d2*(bz-az):bz+d2*(cz-bz);
      if(xr<xl){[xl,xr]=[xr,xl];[zl,zr]=[zr,zl];}
      const left=Math.max(0,Math.ceil(xl-.5)),right=Math.min(w,Math.ceil(xr-.5));
      if(left>=right)continue;
      const slope=(zr-zl)/(xr-xl);
      let z=zl+(left+.5-xl)*slope;
      for(let i=y*w+left,to=y*w+right;i<to;i++,z+=slope){
        if(z>depth[i]){depth[i]=z;ids[i]=id;}
      }
    }
  }
  const rgba=image.data,outline=display!=='plain',lines=display==='lines';
  const edge=(i,j,id)=>{
    const next=ids[j];
    if(id===next)return false;
    if(next<0)return true;
    if(next===undefined)return false;
    return dot(normals[id],normals[next])<.85||Math.abs(depth[i]-depth[j])>5&&Math.abs(dot(normals[id],n))>.24;
  };
  for(let i=0,k=0;i<ids.length;i++,k+=4){
    const id=ids[i];
    if(id<0){rgba[k+3]=0;continue;}
    const a=3*id;
    const stroke=outline&&(edge(i,i-1,id)||edge(i,i+1,id)||edge(i,i-w,id)||edge(i,i+w,id));
    if(stroke){
      const accent=highlight>=0&&owners[id]===highlight;
      rgba[k]=accent?26:45;rgba[k+1]=accent?86:65;rgba[k+2]=accent?164:90;
    }else{
      const grad=lines?0:(.5-i/ids.length)*19;
      rgba[k]=colors[a]+grad;rgba[k+1]=colors[a+1]+grad;rgba[k+2]=colors[a+2]+grad;
    }
    rgba[k+3]=255;
  }
  ctx.putImageData(image,0,0);
}
function axes(width,height){
  if(height<208)return;
  ctx.save();ctx.translate(width<460?48:58,height-57);ctx.lineCap='round';
  ctx.font='600 11px "Segoe UI",sans-serif';ctx.textAlign='center';ctx.textBaseline='middle';
  const [u,v,n]=basis;
  for(const i of [0,1,2].sort((a,b)=>n[a]-n[b])){
    const a=u[i],b=-v[i],d=Math.hypot(a,b),t=d>.01?Math.atan2(b,a):0;
    ctx.strokeStyle=ctx.fillStyle=['#cd5260','#239665','#3677dc'][i];
    if(d<.15){
      ctx.beginPath();ctx.arc(0,0,5,0,Math.PI*2);ctx.stroke();
      ctx.fillText('XYZ'[i],-9,10);continue;
    }
    const len=28*Math.sqrt(d);
    ctx.save();ctx.rotate(t);ctx.lineWidth=1.8;
    ctx.beginPath();ctx.moveTo(0,0);ctx.lineTo(len,0);ctx.stroke();
    ctx.beginPath();ctx.moveTo(len+3,0);ctx.lineTo(len-4,-3.2);ctx.lineTo(len-4,3.2);ctx.closePath();ctx.fill();ctx.restore();
    ctx.fillText('XYZ'[i],Math.cos(t)*(len+13),Math.sin(t)*(len+13));
  }
  ctx.beginPath();ctx.fillStyle='#526985';ctx.arc(0,0,2.7,0,Math.PI*2);ctx.fill();ctx.restore();
}
function dimension(width,height,sketch){
  const label=$('dimension');
  if(!showLabels||changed||state!=='ready'||!sketch||height<245||width<260){label.hidden=true;return;}
  const f=sketch.f,k=mainDim(f),sizes=k==='points'?f.points.length+' 点':number(f[k],5)+' mm';
  const desc=(groupSize(f)>1?groupSize(f)+' × ':'')+(k==='depth'?'深 ':'');
  const xdir=basis[0][0],ydir=basis[0][1],c=sketch.centers.reduce((a,b)=>a[0]*xdir+a[1]*ydir>b[0]*xdir+b[1]*ydir?a:b);
  const z=f.through?mesh.bounds[5]:f.op==='boss'?sketch.step.top:sketch.step.z;
  let [x,y]=c,pt;
  if(f.profile==='circle'){
    const angle=Math.atan2(ydir,xdir)+.38,r=f.diameter/2;
    x+=Math.cos(angle)*r;y+=Math.sin(angle)*r;
  }else if(f.profile==='polygon'){
    const p=f.points.reduce((a,b)=>a[0]*xdir+a[1]*ydir>b[0]*xdir+b[1]*ydir?a:b);
    x+=p[0];y+=p[1];
  }else x+=Math.sign(xdir||1)*f.width/2;
  let heightAt=z;
  if(f.through){
    const surfaces=mesh.sketches.filter(s=>s.f.op==='boss'&&signedDistance(s,x,y)<.001).map(s=>s.step.top);
    if(surfaces.length)heightAt=Math.max(...surfaces);
  }
  pt=project(x,y,heightAt);
  if(pt[0]<4||pt[0]>width-4||pt[1]<63||pt[1]>height-12){label.hidden=true;return;}
  const text=desc+(k==='diameter'?icon('diameter'):'')+sizes;
  if(label.dataset.content!==text){label.innerHTML=text;label.dataset.content=text;}
  label.dataset.field=k;label.title='编辑'+fieldTitle(f,k);label.hidden=false;
  const lw=label.offsetWidth,lh=label.offsetHeight;
  const left=clamp(pt[0]+Math.min(55,width*.07),12,width-lw-18);
  const top=clamp(pt[1]-Math.max(56,Math.min(height*.18,130)),cutoff!==null?108:71,height-lh-20);
  label.style.transform='translate('+Math.round(left)+'px,'+Math.round(top)+'px)';
  const tx=left+lw*.5,ty=top+lh;
  ctx.save();ctx.strokeStyle=ctx.fillStyle='#2369cb';ctx.lineWidth=1.3;
  ctx.beginPath();ctx.moveTo(...pt);ctx.lineTo(tx,ty-1);ctx.stroke();
  ctx.beginPath();ctx.arc(...pt,3.2,0,2*Math.PI);ctx.fill();ctx.strokeStyle='white';ctx.lineWidth=1;ctx.stroke();
  ctx.restore();
}
function render(){
  const width=canvas.clientWidth,height=canvas.clientHeight;
  if(!width||!height||!ctx)return;
  renderScale=Math.min(fast?1:Math.max(2,window.devicePixelRatio||1),Math.sqrt((fast?900000:2900000)/(width*height)));
  const w=Math.ceil(width*renderScale),h=Math.ceil(height*renderScale);
  rasters(w,h);shownMesh=mesh;
  if(!mesh){ctx.clearRect(0,0,w,h);$('dimension').hidden=true;return;}
  const hi=lastGood===key()&&!changed?mesh.sketches.findIndex(s=>s.f.id===selected):-1;
  const [u,v]=fitBasis;
  let extentX=0,extentY=0;
  for(const p of mesh.points){
    extentX=Math.max(extentX,Math.abs(dot(p,u)));extentY=Math.max(extentY,Math.abs(dot(p,v)));
  }
  unitScale=Math.min(width*.39/(extentX||1),Math.max(20,height-115)*.405/(extentY||1))*zoom;
  centerX=width*.5+pan[0];centerY=height*.5+12+pan[1];
  rasterize(mesh,w,h,hi);
  ctx.save();ctx.scale(renderScale,renderScale);
  axes(width,height);dimension(width,height,mesh.sketches[hi]);ctx.restore();
}


/* Viewport pointer controls and picking. */
const pointers=new Map();
function pointerPair(){
  const [a,b]=Array.from(pointers.values());
  return [(a.x+b.x)/2,(a.y+b.y)/2,Math.hypot(a.x-b.x,a.y-b.y)];
}
function pickFace(x,y){
  if(!mesh||shownMesh!==mesh||state!=='ready'||lastGood!==key()||exporting)return;
  const rect=canvas.getBoundingClientRect();
  const pixel=Math.floor((y-rect.top)*renderScale)*canvas.width+Math.floor((x-rect.left)*renderScale);
  const target=mesh.sketches[mesh.owners[ids[pixel]]];
  if(target&&target.f.id!==selected)selectFeature(target.f.id);
}
canvas.addEventListener('pointerdown',e=>{
  if(!mesh)return;
  canvas.setPointerCapture(e.pointerId);
  const move=e.button===1||e.button===2||e.shiftKey;
  pointers.set(e.pointerId,{x:e.clientX,y:e.clientY,move,dragged:false,d:0});
  if(pointers.size>1)pointers.forEach(v=>v.dragged=true);
  canvas.classList.add(move?'panning':'dragging');
});
canvas.addEventListener('pointermove',e=>{
  const p=pointers.get(e.pointerId);if(!p)return;
  const pair=pointers.size>1?pointerPair():null;
  const dx=e.clientX-p.x,dy=e.clientY-p.y;
  p.x=e.clientX;p.y=e.clientY;p.d+=Math.abs(dx)+Math.abs(dy);
  if(p.d>4)p.dragged=true;
  if(pair){
    const [x,y,d]=pointerPair(),rect=canvas.getBoundingClientRect();
    pan[0]+=x-pair[0];pan[1]+=y-pair[1];
    zoomAt(d/Math.max(1,pair[2]),x-rect.left-rect.width/2,y-rect.top-rect.height/2-12);
  }else if(p.move){pan[0]+=dx;pan[1]+=dy;schedule(true);}
  else if(p.dragged)orbit(dx,dy);
});
function pointerEnd(e){
  const p=pointers.get(e.pointerId);
  if(!p)return;
  pointers.delete(e.pointerId);
  if(!pointers.size)canvas.classList.remove('dragging','panning');
  if(e.type==='pointerup'&&!p.dragged&&!p.move)pickFace(p.x,p.y);
}
for(const name of ['pointerup','pointercancel','lostpointercapture'])canvas.addEventListener(name,pointerEnd);
canvas.addEventListener('contextmenu',e=>e.preventDefault());
canvas.addEventListener('dblclick',()=>setView('iso'));
canvas.addEventListener('wheel',e=>{
  e.preventDefault();
  const rect=canvas.getBoundingClientRect();
  zoomAt(Math.exp(-clamp(e.deltaY*(e.deltaMode===1?16:1)*.0013,-.5,.5)),
         e.clientX-rect.left-rect.width/2,e.clientY-rect.top-rect.height/2-12);
},{passive:false});
new ResizeObserver(()=>schedule()).observe($('viewport'));
/* One focusable popover shared by the three menus and each tree node. */
const menu=$('menu');
function closeMenu(focus=false){
  const button=menuOwner;
  if(button){button.setAttribute('aria-expanded','false');if(focus)button.focus();}
  menuOwner=null;menu.hidden=true;
}
function popup(owner,html){
  if(owner===menuOwner){closeMenu(true);return;}
  closeMenu();menuOwner=owner;owner.setAttribute('aria-expanded','true');
  menu.innerHTML=html;menu.hidden=false;
  const r=owner.getBoundingClientRect(),w=menu.offsetWidth,h=menu.offsetHeight;
  menu.style.left=clamp(r.left,8,window.innerWidth-w-8)+'px';
  menu.style.top=clamp(r.bottom+5+h>window.innerHeight-6?r.top-h-4:r.bottom+5,8,window.innerHeight-h-8)+'px';
  menu.querySelector('button:not(:disabled)')?.focus({preventScroll:true});
}
function featureMenu(btn){
  const f=model.features.find(f=>f.id===btn.dataset.id),idx=model.features.indexOf(f);
  const action=(k,text,ico,off=false)=>actionButton('node-action',text,ico,'data-id="'+f.id+'" data-do="'+k+'" '+(off?'disabled':''));
  popup(btn,action('edit','编辑特征','edit')+action('rollback','回滚至此处','history',idx===model.features.length-1)+
    '<hr>'+action('up','上移','upArr',idx<=1)+action('down','下移','downArr',!idx||idx===model.features.length-1)+
    action('suppress',f.suppressed?'解除压缩':'压缩特征',f.suppressed?'eye':'hide',!idx)+action('delete','删除特征','trash',!idx));
}
function examplesMenu(btn){
  let html='<div class="menu-title">新建零件</div>'+actionButton('new-doc','矩形基体','rect','data-shape="rect"')+
    actionButton('new-doc','圆形基体','circle','data-shape="circle"');
  if(examples.length)html+='<hr><div class="menu-title">从示例开始</div>'+examples.map((m,i)=>
    actionButton('example',safe(m.name)+'<span class="subtle">'+m.features.length+' 个特征</span>','part','data-example="'+i+'"')).join('');
  else html+='<hr>'+actionButton('retry','重新读取示例','rebuild');
  popup(btn,html);
}
function formatsMenu(btn){
  popup(btn,'<div class="menu-title">导出当前实体</div>'+
    [['step','STEP','实体交换'],['stl','STL','三角网格'],['glb','GLB','三维展示']].map(([k,a,b])=>
      actionButton('export',a+'<span class="subtle">'+b+'</span>','cube','data-format="'+k+'"')).join(''));
}
function moreMenu(btn){
  const commands=[['addBoss','add-boss','拉伸凸台','boss'],['addCut','add-cut','拉伸切除','cut'],
    ['build','build','重建','rebuild'],['undo','undo','撤销','undo'],['redo','redo','重做','redo']];
  popup(btn,commands.map(([id,key,title,ico])=>actionButton(key,title,ico,$(id).disabled?'disabled':'')).join(''));
}
function styleMenu(btn){
  popup(btn,[['edges','带边线上色'],['plain','上色'],['lines','消除隐藏线']].map(([k,name])=>
    actionButton('display',name,k===display?'check':'shade','data-style="'+k+'" class="'+(k===display?'chosen':'')+'"')).join(''));
}
function help(){
  return modal('零件建模指南',
    '<p><b>编辑与重建</b><br>在特征树中展开草图并点选尺寸，修改后按 Enter 或 Ctrl+B 重建。点选模型表面可定位相关特征。</p>'+
    '<p><b>草图与实体</b><br>草图与前视基准面平行。凸台沿 +Z 拉伸，盲切从选定顶面向下。每一步都应形成单个相连实体。</p>'+
    '<p><b>配对沉孔</b><br>为圆形盲切选择前面的通孔，孔位、数量和阵列将跟随通孔。改为独立盲孔会保留当前孔位并解除联动。</p>'+
    '<p><b>回滚与压缩</b><br>回滚只查看指定步骤。压缩保留参数，后续重建与导出会跳过它。恢复至末尾才能导出完整实体。</p>'+
    '<p><b>保存与导出</b><br>Ctrl+S 保存可继续编辑的 JSON 工作树。STEP、STL、GLB 不含工作树。生成 SLDPRT 需 Windows 本机版和运行中的 SOLIDWORKS。</p>'+
    '<p><b>快捷操作</b><br>Ctrl+Z 撤销，Ctrl+Y 重做。拖动旋转，右键或 Shift 拖动平移，滚轮缩放。F 适合窗口，双击回到等轴测。</p>',
    '知道了',{notice:true});
}
async function dispatch(button){
  if(button.disabled)return;
  const d=button.dataset,action=d.act,id=d.id;
  if(action==='cancel-dialog'){$('dialog').close('cancel');return;}
  if(menuOwner!==button)closeMenu();
  if(d.view){setView(d.view);return;}
  if(exporting&&!['zoom-in','zoom-out','fit','close-panel','style','display','labels','grid'].includes(action))return;
  switch(action){
    case 'examples':examplesMenu(button);break;
    case 'more':moreMenu(button);break;
    case 'new-doc':await replaceModel(newDocument(d.shape),false);break;
    case 'example':await replaceModel(examples[Number(d.example)],true);break;
    case 'retry':await boot();break;
    case 'rename':{
      if(!model||!await discardQuestion())return;
      const result=await modal('重命名零件','<label>零件名称<input id="dlgValue" required maxlength="36" value="'+safe(model.name)+'"></label>','重命名',{input:true});
      if(result&&result!==model.name)commit({...copy(model),name:result},selected);
      break;
    }
    case 'import':$('file').click();break;
    case 'save':await saveJSON();break;
    case 'formats':formatsMenu(button);break;
    case 'export':await exportPart(d.format);break;
    case 'native':await exportPart('sldprt');break;
    case 'undo':historyStep(true);break;
    case 'redo':historyStep(false);break;
    case 'add-boss':case 'add-cut':if(await discardQuestion())addFeature(action.slice(4));break;
    case 'apply':case 'build':applyEdit();break;
    case 'reset':resetEdit();break;
    case 'root':openedRoot=!openedRoot;drawTree();break;
    case 'planes':showPlanes=!showPlanes;drawTree();break;
    case 'plane':setView(d.plane);mobile();break;
    case 'expand':{
      if(!model)break;
      const expand=!openedRoot||!model.features.every(f=>openIds.has(f.id)&&openSketch.has(f.id));
      openIds.clear();openSketch.clear();openedRoot=true;
      if(expand)model.features.forEach(f=>{openIds.add(f.id);openSketch.add(f.id);});
      drawTree(true);break;
    }
    case 'toggle':toggleSet(openIds,id);drawTree();break;
    case 'sketch':toggleSet(openSketch,id);drawTree();break;
    case 'field':await selectFeature(id,d.field);break;
    case 'select':await selectFeature(id,'',true);break;
    case 'feature-menu':featureMenu(button);break;
    case 'node-action':
      if(!await discardQuestion()||!await selectFeature(id))break;
      if(d.do==='edit'){focusField('name');break;}
      if(d.do==='rollback'){setCutoff(index()+1);mobile();break;}
      await treeAction(d.do);break;
    case 'up':case 'down':case 'delete':case 'suppress':await treeAction(action);break;
    case 'to-end':if(await discardQuestion()){setCutoff(model.features.length);mobile();}break;
    case 'profile':reshape(d.profile);break;
    case 'style':styleMenu(button);break;
    case 'display':display=d.style;schedule();break;
    case 'labels':showLabels=!showLabels;setPressed(button,showLabels);schedule();break;
    case 'dimension':focusField(d.field);break;
    case 'grid':$('dots').hidden=!$('dots').hidden;button.setAttribute('aria-pressed',String(!$('dots').hidden));break;
    case 'zoom-in':zoomAt(1.25);break;
    case 'zoom-out':zoomAt(.8);break;
    case 'fit':fit();break;
    case 'dismiss':$('problem').hidden=true;break;
    case 'tree':case 'props':mobile(action);break;
    case 'close-panel':mobile();break;
    case 'help':await help();break;
  }
}
function handleFailure(error){
  if($('dialog').open){notify(error.message,4500);return;}
  notice('操作未完成',error.message);
}
document.addEventListener('click',e=>{
  const target=e.target.closest('button[data-act],button[data-view]');
  if(target)dispatch(target).catch(handleFailure);
  else if(!menu.contains(e.target))closeMenu();
});
document.addEventListener('pointerdown',e=>{
  if(!menu.hidden&&!menu.contains(e.target)&&!menuOwner?.contains(e.target))closeMenu();
});
document.addEventListener('focusin',e=>{
  if(!menu.hidden&&!menu.contains(e.target)&&!menuOwner?.contains(e.target))closeMenu();
});
document.addEventListener('keydown',e=>{
  if(e.isComposing||$('dialog').open)return;
  if(e.key==='Escape'){
    if(!menu.hidden)closeMenu(true);else mobile();
    return;
  }
  if(!menu.hidden&&['ArrowDown','ArrowUp','Home','End'].includes(e.key)){
    e.preventDefault();
    const items=all('button:not(:disabled)',menu),i=items.indexOf(document.activeElement);
    const next=e.key==='Home'?0:e.key==='End'?items.length-1:(i+(e.key==='ArrowUp'?-1:1)+items.length)%items.length;
    items[next]?.focus();return;
  }
  const k=e.key.toLowerCase(),typing=e.target.matches('input:not([type=range]),textarea,select,[contenteditable=true]');
  if(e.ctrlKey||e.metaKey){
    if(k==='s'){e.preventDefault();saveJSON().catch(handleFailure);}
    if(k==='b'){e.preventDefault();applyEdit();}
    if(k==='o'){e.preventDefault();if(!exporting)$('file').click();}
    if(!typing&&['z','y'].includes(k)){e.preventDefault();historyStep(k==='z'&&!e.shiftKey);}
    return;
  }
  if(typing||e.altKey)return;
  if(k==='f')fit();
  if(e.target===canvas&&k.startsWith('arrow')){
    e.preventDefault();orbit(k==='arrowleft'?-15:k==='arrowright'?15:0,k==='arrowup'?-15:k==='arrowdown'?15:0);
  }
});
window.addEventListener('resize',()=>{closeMenu();if(!narrow.matches)mobile();});
window.addEventListener('beforeunload',e=>{if(dirty()||exporting){e.preventDefault();e.returnValue='';}});
async function boot(){
  const token=++sourceSeq;status();
  try{
    const data=await request('examples');
    if(token!==sourceSeq)return;
    nativeOK=data.native_enabled===true;
    examples=data.examples.map(validateModel);
    if(!examples.length)throw Error('本机工作台未返回可用的示例。');
    if(!model)loadModel(examples[0],true);else{status();notify('可在“新建”中选择示例。');}
  }catch(e){
    if(token!==sourceSeq)return;
    if(!model){
      state='error';status();$('placeholder').querySelector('span').textContent='在“新建”中重试，或导入 JSON 工作树。';
      errorBox('无法读取示例',e.message);
    }else notify(e.message,4800);
  }
}
boot();
})();
