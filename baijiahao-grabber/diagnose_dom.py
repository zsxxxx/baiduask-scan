#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读诊断：打开真实抢单页，dump 所有 frame 的题目/按钮结构，排查"没抢到题"。
用法：先 Ctrl+C 停止主程序（释放浏览器 profile），再运行：
      E:\\python.exe diagnose_dom.py
"""
import sys, os, time, json
sys.stdout.reconfigure(line_buffering=True)
for k in ("HTTP_PROXY","HTTPS_PROXY","http_proxy","https_proxy","ALL_PROXY","all_proxy"):
    os.environ.pop(k, None)
from playwright.sync_api import sync_playwright

GRAB = "https://baijiahao.baidu.com/builder/rc/consult/consultorders"
PROFILE = os.path.join(os.environ.get("LOCALAPPDATA", "C:/"), "Google", "Chrome", "User Data")
CHROME = r"C:/Users/Administrator/AppData/Local/Google/Chrome/Bin/chrome.exe"

DUMP_JS = r"""() => {
  const kws = ['抢单','领取','接单','抢题','马上抢','立即抢','抢','题目','订单'];
  const hits = [];
  const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, {
    acceptNode(n){
      const t=(n.nodeValue||'').replace(/\s+/g,' ').trim();
      if(!t || t.length>40) return NodeFilter.FILTER_REJECT;
      if(!kws.some(k=>t.indexOf(k)!==-1)) return NodeFilter.FILTER_REJECT;
      return NodeFilter.FILTER_ACCEPT;
    }
  });
  let n;
  while((n=w.nextNode()) && hits.length<60){
    let el=n.parentElement, cur=el, tagPath='';
    for(let i=0;i<5&&cur&&cur!==document.body;i++){
      tagPath += cur.tagName.toLowerCase()+(typeof cur.className==='string'?'.'+cur.className.split(' ').slice(0,2).join('.'):'')+' > ';
      if(cur.matches('button,a,[role="button"],[class*="btn"],[class*="Btn"],[class*="button"]')){el=cur;break;}
      cur=cur.parentElement;
    }
    const r=el.getBoundingClientRect();
    const st=getComputedStyle(el);
    hits.push({
      text:(n.nodeValue||'').trim().slice(0,40),
      elTag:el.tagName.toLowerCase(),
      cls:(typeof el.className==='string'?el.className:'').slice(0,60),
      vis:(r.width>1&&r.height>1&&st.display!=='none'&&st.visibility!=='hidden'),
      rect:[Math.round(r.width),Math.round(r.height)],
      path:tagPath.slice(0,160)
    });
  }
  const txt=(document.body.innerText||'');
  return {
    url:location.href,
    bodyLen:txt.length,
    bodyHead:txt.slice(0,600),
    hasRefresh:txt.indexOf('刷新')!==-1,
    keywordCounts:Object.fromEntries(kws.map(k=>[k,(txt.split(k).length-1)])),
    hits:hits
  };
}"""

with sync_playwright() as pw:
    kw = dict(headless=False, viewport=None, chromium_sandbox=True,
              args=["--start-maximized","--force-device-scale-factor=1","--no-first-run",
                    "--disable-session-crashed-bubble","--no-default-browser-check"])
    if os.path.exists(CHROME):
        kw["executable_path"] = CHROME
    print("启动浏览器（复用真实 profile）...")
    ctx = pw.chromium.launch_persistent_context(PROFILE, **kw)
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto(GRAB, wait_until="domcontentloaded", timeout=60000)
    print("等待抢单页加载 12 秒...")
    page.wait_for_timeout(12000)

    print("\n=== 所有 frame ===")
    for i, fr in enumerate(page.frames):
        try:
            print(f"\n--- frame[{i}] url={fr.url[:120]} ---")
            d = fr.evaluate(DUMP_JS)
            print(f"body文字长度={d['bodyLen']} 有刷新={d['hasRefresh']}")
            print(f"关键词计数={d['keywordCounts']}")
            print(f"正文开头: {d['bodyHead'][:300]}")
            print(f"命中元素 {len(d['hits'])} 个:")
            for h in d['hits']:
                flag = "可见" if h['vis'] else "隐藏"
                print(f"  [{flag}] '{h['text']}' <{h['elTag']}> cls={h['cls']} size={h['rect']}")
        except Exception as e:
            print(f"  frame[{i}] 读取失败: {str(e)[:100]}")

    ctx.close()
    print("\n诊断完成。")
