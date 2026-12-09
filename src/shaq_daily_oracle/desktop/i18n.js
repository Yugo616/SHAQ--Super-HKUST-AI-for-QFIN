// Interface-only localization. Original reports, code and form values stay intact.
window.SHAQI18n=(()=>{
  const languages=['zh-CN','zh-TW','en'], storageKey='shaq.interface-language';
  const catalog=window.SHAQ_LOCALES||{messages:{},templates:[]};
  const records=new WeakMap(), attributes=['title','placeholder','aria-label','aria-valuetext','label'];
  const excluded='[translate="no"],script,style,textarea,pre,code,[contenteditable="true"]';
  const escapeRegex=value=>value.replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
  const templates=(catalog.templates||[]).map(row=>{
    const names=[],source=row[0];let offset=0,pattern='';
    for(const match of source.matchAll(/\{(\w+)\}/g)){
      pattern+=escapeRegex(source.slice(offset,match.index))+'([\\s\\S]+?)';
      names.push(match[1]);offset=match.index+match[0].length;
    }
    return {row,names,pattern:new RegExp('^'+pattern+escapeRegex(source.slice(offset))+'$')};
  }).sort((a,b)=>b.row[0].replace(/\{\w+\}/g,'').length-a.row[0].replace(/\{\w+\}/g,'').length);
  let language='zh-CN',initialized=false;
  try{const saved=localStorage.getItem(storageKey);if(languages.includes(saved))language=saved;}catch{}

  function text(value,locale=language,depth=0){
    const raw=String(value??'');
    if(locale==='zh-CN'||!languages.includes(locale)||depth>3)return raw;
    const source=raw.trim(),index=locale==='zh-TW'?0:1;
    let translated=source;
    if(Object.hasOwn(catalog.messages,source))translated=catalog.messages[source][index];
    else{
      let matched=false;
      for(const template of templates){
        const match=template.pattern.exec(source);if(!match)continue;
        const values=Object.fromEntries(template.names.map((name,i)=>[name,text(match[i+1],locale,depth+1)]));
        translated=template.row[index+1].replace(/\{(\w+)\}/g,(_,name)=>values[name]??'');
        matched=true;break;
      }
      if(!matched){
        const parts=source.split(/( · |；|：)/);
        if(parts.length>1)translated=parts.map((part,i)=>i%2?(locale==='en'?({'；':'; ','：':': '}[part]||part):part):text(part,locale,depth+1)).join('');
      }
    }
    return raw.slice(0,raw.indexOf(source))+translated+raw.slice(raw.indexOf(source)+source.length);
  }

  function localizeValue(node,key,current,write){
    let record=records.get(node);if(!record){record={};records.set(node,record);}
    const previous=record[key];
    const source=previous&&current===previous.rendered?previous.source:current;
    const rendered=text(source);record[key]={source,rendered};
    if(rendered!==current)write(rendered);
  }
  function sourceText(node){
    if(!node)return '';
    if(node.nodeType===3){
      const previous=records.get(node)?.text;
      return previous&&node.nodeValue===previous.rendered?previous.source:node.nodeValue;
    }
    return node.childNodes?[...node.childNodes].map(sourceText).join(''):node.textContent||'';
  }
  function visit(node){
    if(node.nodeType===3){
      if(node.parentElement&&!node.parentElement.closest(excluded))
        localizeValue(node,'text',node.nodeValue,value=>{node.nodeValue=value;});
      return;
    }
    if(node.nodeType!==1)return;
    if(node.getAttribute('translate')==='no'||node.parentElement?.closest('[translate="no"]'))return;
    // An option without a value derives it from its label. Freeze that original
    // value before translating, so language never changes a submitted selection.
    if(node.tagName==='OPTION'&&!node.hasAttribute('value'))node.setAttribute('value',node.value);
    for(const key of attributes){
      const value=node.getAttribute(key);
      if(value!==null)localizeValue(node,key,value,translated=>node.setAttribute(key,translated));
    }
    if(['SCRIPT','STYLE','TEXTAREA','PRE','CODE'].includes(node.tagName)||node.getAttribute('contenteditable')==='true')return;
    for(const child of node.childNodes)visit(child);
  }
  function setLanguage(value){
    if(!languages.includes(value))throw new Error('Unsupported interface language');
    language=value;document.documentElement?.setAttribute('lang',value);
    try{localStorage.setItem(storageKey,value);}catch{}
    if(document.documentElement)visit(document.documentElement);
    const selector=document.getElementById?.('interface-language');if(selector)selector.value=value;
  }
  function initialize(value){
    if(initialized)return;initialized=true;
    setLanguage(languages.includes(value)?value:'zh-CN');
  }
  function start(){
    setLanguage(language);
    new MutationObserver(changes=>{
      for(const change of changes){
        if(change.type==='childList')for(const node of change.addedNodes)visit(node);
        else visit(change.target);
      }
    }).observe(document.body,{subtree:true,childList:true,characterData:true,attributes:true,attributeFilter:attributes});
  }
  if(document.readyState==='loading'||!document.documentElement)document.addEventListener('DOMContentLoaded',start,{once:true});else start();
  return {text,sourceText,setLanguage,initialize,get language(){return language;}};
})();
