# -*- coding: utf-8 -*-
"""cat_push.py — 淘宝发品 HTTP 直推（流水线核心）

设计原则
--------
1. **模板按 catId 存**：`tpl_push/<catId>.json` 存一次成功提交的报文骨架。
2. **用前先校验**：开页面读 window.Json，比对 catProp 键集合 + 类目路径。
   一致 → 直接用；不一致 → 拒绝提交并报「模板过期，需重新抓」。
3. **风控感知**：提交返回 RGV587 / FAIL_SYS_USER_VALIDATE → 立刻整批停止，
   不回退重试（探测会让冷却时间重新计时）。由调用方等待后再跑。
4. **自愈**：所有失败记入 heal/problems.json 的同类条目，命中已知问题直接给处置建议。

用法
----
    import cat_push
    res = cat_push.run(browser_ctx, items, cat_id='201746501', plan=True)   # 只体检
    res = cat_push.run(browser_ctx, items, cat_id='201746501')              # 真跑
"""
import asyncio
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
# scripts → pipeline → plugins → workbench → 工具 → OH-WorkSpace（五层）
ROOT = os.path.normpath(os.path.join(HERE, '..', '..', '..', '..', '..'))
TPL_DIR = os.path.join(ROOT, '_工程_workbench', 'tpl_push')
HEAL_DIR = os.path.join(ROOT, '_工程_workbench', 'heal')

# 同目录依赖（视频上传可单独用，也可在这里被流水线调起）
if HERE not in sys.path:
    sys.path.insert(0, HERE)
try:
    from tb_video_upload import AsyncVideoUploader, build_auction_videos
except Exception:                       # 缺这个模块时降级：不发视频，不影响出图出价
    AsyncVideoUploader = None
    build_auction_videos = None

PUBLISH_URL = 'https://item.upload.taobao.com/sell/v2/publish.htm?catId=%s'
SUBMIT_URL = 'https://item.upload.taobao.com/sell/v2/submit.htm'
UPLOAD_URL = ('https://stream-upload.taobao.com/api/upload.api?'
              '_input_charset=utf-8&appkey=tu&folderId=0&picCompress=false&watermark=false')

# 风控特征：命中即整批停
RISK_MARKS = ('RGV587', 'FAIL_SYS_USER_VALIDATE', '被挤爆', 'punish', 'x5secdata')


# ══════════ 模板存取 ══════════
def tpl_path(cat_id):
    return os.path.join(TPL_DIR, 'cat_%s.json' % cat_id)


def load_tpl(cat_id):
    p = tpl_path(cat_id)
    if not os.path.exists(p):
        return None
    with open(p, encoding='utf-8') as f:
        return json.load(f)


def save_tpl(cat_id, tpl):
    os.makedirs(TPL_DIR, exist_ok=True)
    tpl['catId'] = str(cat_id)
    tpl.setdefault('captured_at', time.strftime('%Y-%m-%d %H:%M'))
    with open(tpl_path(cat_id), 'w', encoding='utf-8') as f:
        json.dump(tpl, f, ensure_ascii=False, indent=1)
    return tpl_path(cat_id)


def tpl_from_submit(body_form, cat_id, cat_path=''):
    """从一次真实提交的表单 body 生成模板。"""
    from urllib.parse import parse_qs
    q = parse_qs(body_form)
    jb = json.loads(q['jsonBody'][0])
    return {
        'catId': str(cat_id),
        'catPath': cat_path,
        'catProp_keys': sorted((jb.get('catProp') or {}).keys()),
        'brand_enum': (jb.get('catProp') or {}).get('p-20000'),
        'freight': jb.get('tbExtractWay'),
        'template': jb,
        'source_itemId': jb.get('id'),
    }


# ══════════ 页面探测 ══════════
PROBE_JS = r"""
() => {
  const s = JSON.stringify(window.Json || {});
  const mi = s.match(/"id"\s*:\s*"?(\d{9,})"?/);
  // 当前类目下的属性项 label
  const props = [...document.querySelectorAll('div.sell-catProp-item')].map(function(b){
    const lab = b.querySelector('.left-wrap');
    return ((lab ? lab.innerText : '') || '').trim().slice(0, 12);
  }).filter(Boolean);
  return {itemId: mi ? mi[1] : null, props: props,
          ready: document.querySelectorAll('div.sell-catProp-item').length};
}
"""


def open_publish_page(ctx, cat_id, timeout_s=45):
    """新开一个发品页并等属性区渲染。返回 (page, itemId, props)。"""
    pg = ctx.new_page()
    pg.goto(PUBLISH_URL % cat_id, wait_until='domcontentloaded', timeout=90000)
    t0 = time.time()
    info = {'itemId': None, 'props': [], 'ready': 0}
    while time.time() - t0 < timeout_s:
        info = pg.evaluate(PROBE_JS)
        if info.get('ready', 0) >= 1:
            break
        pg.wait_for_timeout(1000)
    return pg, info.get('itemId'), info.get('props') or []


def check_tpl(tpl, page_props):
    """校验模板是否仍适用。返回 (ok, reason)。

    1202 修：原判据拿 catProp_keys（实际填写的属性，3 个）去比页面属性项（含选填，5 个），
    必然误报。正确比法：拿模板记录的页面属性项清单（page_props）去比。
    """
    if not tpl:
        return False, '没有模板，需先抓一次真实报文'
    if not tpl.get('template'):
        return False, '模板里没有 jsonBody'
    keys = tpl.get('catProp_keys') or []
    got = list(page_props or [])
    rec = tpl.get('page_props')
    if rec:
        if set(rec) != set(got):
            added = sorted(set(got) - set(rec))
            removed = sorted(set(rec) - set(got))
            return False, '页面属性项变化（新增 %s / 消失 %s），需重抓报文' % (added or '-', removed or '-')
        return True, 'ok（%d 项属性一致）' % len(got)
    # 旧模板没记 page_props：只要页面属性项数量 >= 已填属性数，就不判过期
    if got and len(got) < len(keys):
        return False, '页面属性项(%d)少于模板已填项(%d)，需重抓' % (len(got), len(keys))
    return True, 'ok（旧模板，未记录页面属性清单，已按包容性放行；建议重抓补记录）'


# ══════════ token ══════════
async def get_tokens(ctx):
    cookies = await ctx.cookies()
    xsrf = next((c['value'] for c in cookies if c['name'].upper() == 'XSRF-TOKEN'
                 and (c.get('domain') or '').lstrip('.') == 'item.upload.taobao.com'), '')
    gpfs = [c['value'] for c in cookies if c['name'] == 'x-gpf-render-trace-id'
            and (c.get('domain') or '').lstrip('.') == 'item.upload.taobao.com']
    gpf = gpfs[-1] if gpfs else ''
    return xsrf, gpf


# ══════════ 图片上传 ══════════
# ══════════ 图片上传缓存 ══════════
IMG_CACHE = os.path.join(TPL_DIR, '_img_cache.json')


def _load_img_cache():
    if os.path.exists(IMG_CACHE):
        try:
            return json.load(open(IMG_CACHE, encoding='utf-8'))
        except Exception:
            return {}
    return {}


def _save_img_cache(c):
    os.makedirs(os.path.dirname(IMG_CACHE), exist_ok=True)
    try:
        json.dump(c, open(IMG_CACHE, 'w', encoding='utf-8'), ensure_ascii=False, indent=0)
    except Exception:
        pass


def _img_key(path):
    st = os.stat(path)
    return '%s|%d|%d' % (os.path.basename(path), st.st_size, int(st.st_mtime))


class RiskHit(Exception):
    """命中阿里风控（验证码/RGV587），调用方应停批冷却。"""
    pass


async def upload_image(ctx, path, use_cache=True):
    """上传到淘宝图片空间，返回 (url, pix)。

    1201 两个坑：
      1) 返回体前带空白/BOM，r.json() 会 JSONDecodeError → 用 text+strip+json.loads
      2) 短时间多次上传会触发 nocaptcha 验证页（HTML，不是 JSON）→ 抛 RiskHit
    同一张图按 (文件名|大小|mtime) 缓存，重跑不重复上传——这是最有效的降频手段。
    """
    key = _img_key(path)
    if use_cache:
        c = _load_img_cache()
        hit = c.get(key)
        if hit and hit.get('url'):
            return hit['url'], hit.get('pix', '750x750')

    data = open(path, 'rb').read()
    r = await ctx.request.post(UPLOAD_URL, multipart={
        'file': {'name': os.path.basename(path), 'mimeType': 'image/png', 'buffer': data}},
        timeout=120000)
    raw = (await r.text()).strip().lstrip('\ufeff')
    if raw[:1] != '{':
        if 'nocaptcha' in raw or 'punish' in raw or 'x5secdata' in raw:
            raise RiskHit('上传接口触发 nocaptcha 验证页')
        raise ValueError('上传返回非 JSON（%d 字节，%s...）' % (len(raw), raw[:60]))
    j = json.loads(raw)
    o = j['object']
    url, pix = o['url'], o.get('pix', '750x750')
    if use_cache:
        c = _load_img_cache()
        c[key] = {'url': url, 'pix': pix}
        _save_img_cache(c)
    return url, pix


# ══════════ 提交 ══════════
def build_body(tpl, item):
    """item = {itemId, title, price, qty, model, url, pix, name}"""
    p = json.loads(json.dumps(tpl['template']))
    p.update({'id': int(item['itemId']), 'title': item['title'],
              'price': str(item['price']), 'quantity': int(item['qty']),
              'catId': int(tpl['catId'])})
    cp = dict(p.get('catProp') or {})
    if tpl.get('brand_enum'):
        cp['p-20000'] = tpl['brand_enum']
    cp['p-21299'] = {'value': -1, 'text': '中国大陆'}
    cp['p-10016'] = item['model']
    p['catProp'] = cp
    p['mainImagesGroup'] = {'images': [
        {'url': item['url'], 'pix': item.get('pix', '750x750'), 'name': item.get('name', 'main.png')},
        {'url': ''}, {'url': ''}, {'url': ''}, {'url': ''}]}
    # 视频：有 contentId 才写进去。auctionVideos 为空时视频是选填项；
    # 一旦有元素，videoType 就变必填（缺了报 CHK_VIDEO_TYPE_MUST_REQUIRED_ERROR）。
    if item.get('videoId') and build_auction_videos:
        av = build_auction_videos(item['videoId'], item.get('videoCover', ''),
                                  item.get('videoUrl', ''))
        if item.get('videoDuration'):
            av[0]['videoInfo']['duration'] = int(item['videoDuration'])
        p['auctionVideos'] = av
    if isinstance(p.get('frontDataLog'), dict):
        p['frontDataLog']['trueItemId'] = int(item['itemId'])
    return p


async def submit_one(ctx, tpl, item, xsrf, gpf, timeout=180000):
    """提交单个。返回 dict(status, itemId, raw)。status ∈ ok / risk / err"""
    p = build_body(tpl, item)
    form = {'catId': tpl['catId'], 'itemId': item['itemId'],
            'jsonBody': json.dumps(p, ensure_ascii=False), 'copyItemMode': '0',
            'globalExtendInfo': json.dumps({'startTraceId': 'dp' + str(item['itemId']),
                                            'skuDecoupling': 'true', 'noIcmp': 'true'})}
    headers = {'accept': 'application/json, text/plain, */*',
               'x-requested-with': 'XMLHttpRequest', 'x-xsrf-token': xsrf,
               'x-gpf-renderid': gpf, 'x-gpf-type': '0',
               'referer': PUBLISH_URL % tpl['catId'],
               'origin': 'https://item.upload.taobao.com'}
    try:
        r = await ctx.request.post(SUBMIT_URL, form=form, headers=headers, timeout=timeout)
        txt = await r.text()
    except Exception as e:
        return {'status': 'err', 'itemId': item.get('itemId'), 'raw': 'EXC %s' % str(e)[:120]}

    if any(m in txt for m in RISK_MARKS):
        return {'status': 'risk', 'itemId': item.get('itemId'), 'raw': txt[:300]}
    m = re.search(r'primaryId=(\d+)', txt)
    if m:
        return {'status': 'ok', 'itemId': item.get('itemId'), 'newId': m.group(1), 'raw': txt[:300]}
    return {'status': 'err', 'itemId': item.get('itemId'), 'raw': txt[:400]}


# ══════════ 自愈：把失败挂到已知问题 ══════════
def _fingerprints_of(it):
    """从一条问题里取出所有可用于匹配的指纹串。

    问题库的 symptom 是字典（where / error_text_contains / …），不是列表。
    直接当列表遍历会得到键名（where、error_text_contains…），键名永远不可能
    出现在错误文本里 → 匹配永远失败。这里把真正的值拆成指纹。
    """
    out = []
    for f in (it.get('fingerprints') or []):
        if isinstance(f, str) and f.strip():
            out.append(f.strip())
    sym = it.get('symptom')
    if isinstance(sym, str):
        if sym.strip():
            out.append(sym.strip())
    elif isinstance(sym, dict):
        for k, v in sym.items():
            if not (k.startswith('error_text_contains')
                    or k in ('error_text', 'fingerprint', 'msg_contains')):
                continue
            if isinstance(v, str):
                # 一个字段里可能写了多个候选词（空格/竖线分隔），任一命中即算
                out.extend([x for x in re.split(r'[\s|｜]+', v) if x])
            elif isinstance(v, (list, tuple)):
                # 老条目把候选词写成列表，别跳过了
                out.extend([str(x).strip() for x in v if str(x).strip()])
    return out


def heal_lookup(raw):
    """在 heal/problems.json 里按指纹找匹配问题。返回 (name, advice)。

    advice 可以是 dict（fix 对象）也可以是字符串，调用方自行截断展示。
    """
    p = os.path.join(HEAL_DIR, 'problems.json')
    if not os.path.exists(p):
        return None, None
    try:
        db = json.load(open(p, encoding='utf-8'))
    except Exception:
        return None, None
    probs = db.get('problems') if isinstance(db, dict) else db
    if not probs:
        return None, None

    low = (raw or '').lower()
    if not low:
        return None, None

    for it in probs:
        for fp in _fingerprints_of(it):
            if fp.lower() in low:
                fix = it.get('fix') or {}
                advice = fix.get('note') or fix.get('action') if isinstance(fix, dict) else str(fix)
                return it.get('title') or it.get('id'), advice
    # 品牌不一致这条是字符串匹配容易漏，单独兜
    if '品牌不一致' in (raw or ''):
        return '品牌未真正选中', '品牌是枚举值：必须从下拉点选，见 _经验_1201_淘宝发品HTTP直推.md 第六节'
    return None, None


# ══════════ 批处理驱动 ══════════
async def _open_page(ctx, cat_id, timeout_s=45):
    """异步打开一个发品页，等属性区渲染。返回 (page, itemId, props)。"""
    pg = await ctx.new_page()
    await pg.goto(PUBLISH_URL % cat_id, wait_until='domcontentloaded', timeout=90000)
    t0 = time.time()
    info = {'itemId': None, 'props': [], 'ready': 0}
    while time.time() - t0 < timeout_s:
        info = await pg.evaluate(PROBE_JS)
        if info.get('ready', 0) >= 1:
            break
        await pg.wait_for_timeout(1000)
    return pg, info.get('itemId'), info.get('props') or []


async def push_batch(ctx, items, cat_id,
                     prepare_concurrency=2, submit_concurrency=1, gap=1.0,
                     plan=False, log=print, with_video=False, video_concurrency=3):
    """流水线主入口。items: [{code,title,price,qty,img[,video]}]

    with_video=True 时会多跑一段发视频；每项需带 'video' 字段（mp4 路径）。
    视频只是锦上添花，失败只记一笔不阻断发品。
    """
    res = {'ok': [], 'failed': [], 'skipped': [], 'risk': False, 'tpl_ok': False, 'notes': []}

    tpl = load_tpl(cat_id)
    if plan:
        log('[计划] 模板: %s' % (tpl_path(cat_id) if tpl else '缺失'))
        if tpl:
            log('       抓取于 %s，属性键 %s' % (tpl.get('captured_at'), tpl.get('catProp_keys')))
        log('       待处理 %d 个' % len(items))
        for it in items:
            log('         %-16s ¥%-9s 库存%-6s %s%s' % (it['code'], it['price'], it['qty'],
                                                    os.path.basename(it.get('img', '')),
                                                    '   [有视频]' if it.get('video') else ''))
        return res

    # 1. 首开一页：校验模板 + 顺带发一个 itemId
    pg, first_id, props = await _open_page(ctx, cat_id)
    ok, reason = check_tpl(tpl, props)
    res['tpl_ok'] = ok
    res['notes'].append('模板校验: %s' % reason)
    log('[1] 模板校验: %s' % reason)
    await pg.close()
    if not ok:
        for it in items:
            res['skipped'].append(dict(it, why=reason))
        return res

    # 2. 传图（低并发 + 间隔 + 缓存；captcha 即熔断）
    sem = asyncio.Semaphore(max(1, prepare_concurrency))
    risk_up = {'hit': False}

    async def _up(it):
        if risk_up['hit']:
            it['url'] = None
            it['why'] = '上传熔断'
            return
        async with sem:
            if risk_up['hit']:
                it['url'] = None
                it['why'] = '上传熔断'
                return
            try:
                url, pix = await upload_image(ctx, it['img'])
                it['url'], it['pix'] = url, pix
                it['name'] = os.path.basename(it['img'])
            except RiskHit as e:
                risk_up['hit'] = True
                it['url'] = None
                it['why'] = '上传风控: %s' % str(e)
                log('    ✗ 上传触发验证码 → 停止传图')
            except Exception as e:
                it['url'] = None
                it['why'] = '传图失败: %s' % str(e)[:60]
            await asyncio.sleep(0.8)      # 传图间隔，避免 nocaptcha

    t = time.time()
    await asyncio.gather(*[_up(it) for it in items])
    log('[2] 传图 %d/%d  %.1fs%s' % (sum(1 for it in items if it.get('url')), len(items),
                                     time.time() - t, '  ★风控' if risk_up['hit'] else ''))

    # 2.5 传视频（可并发：每个 uploadId 独立，互不干扰）
    if with_video:
        vtodo = [it for it in items if it.get('video')]
        if vtodo and AsyncVideoUploader is None:
            res['notes'].append('视频模块不可用，本批不发视频')
            log('[2.5] 视频模块不可用，跳过')
        elif vtodo:
            vup = AsyncVideoUploader(ctx)
            vsem = asyncio.Semaphore(max(1, video_concurrency))
            vrisk = {'hit': False}

            async def _vid(it):
                if vrisk['hit']:
                    it['videoWhy'] = '视频风控熔断'
                    return
                async with vsem:
                    if vrisk['hit']:
                        it['videoWhy'] = '视频风控熔断'
                        return
                    try:
                        cid = await vup.upload(it['video'], verbose=False)
                        if cid:
                            it['videoId'], it['videoCover'] = cid, vup.last_cover
                        else:
                            it['videoWhy'] = 'upload 返回空'
                    except Exception as e:
                        msg = str(e)
                        it['videoWhy'] = '视频失败: %s' % msg[:60]
                        if any(m in msg for m in RISK_MARKS):
                            vrisk['hit'] = True
                    await asyncio.sleep(0.5)

            t = time.time()
            await asyncio.gather(*[_vid(it) for it in vtodo])
            vok = sum(1 for it in vtodo if it.get('videoId'))
            log('[2.5] 传视频 %d/%d  %.1fs%s' % (vok, len(vtodo), time.time() - t,
                                                '  ★风控' if vrisk['hit'] else ''))
            for it in vtodo:
                if not it.get('videoId'):
                    res['notes'].append('%s 无视频: %s' % (it['code'], it.get('videoWhy', '-')))

    # 3. 并发拿 itemId
    todo = [it for it in items if it.get('url')]
    if todo and first_id:
        todo[0]['itemId'] = first_id

    async def _gid(it):
        if it.get('itemId'):
            return
        try:
            p, iid, _ = await _open_page(ctx, cat_id)
            it['itemId'] = iid
            await p.close()
        except Exception as e:
            it['why'] = '拿id失败: %s' % str(e)[:60]

    t = time.time()
    await asyncio.gather(*[_gid(it) for it in todo])
    log('[3] 拿 itemId %d/%d  %.1fs' % (sum(1 for it in items if it.get('itemId')), len(items), time.time() - t))

    # 4. 提交（默认串行 + gap，风控即熔断）
    xsrf, gpf = await get_tokens(ctx)
    if not xsrf or not gpf:
        res['notes'].append('token 缺失（xsrf=%s gpf=%s）→ 检查该店铺 profile 的登录态'
                            % (xsrf[:8] or '-', gpf[:8] or '-'))
        log('[4] token 缺失，停止（不盲试，会拖长风控）')
        return res

    ready = [it for it in items if it.get('itemId') and it.get('url')]
    sem2 = asyncio.Semaphore(max(1, submit_concurrency))
    risk_flag = {'hit': False}

    async def _sub(it):
        if risk_flag['hit']:
            res['skipped'].append(dict(it, why='风控熔断'))
            return
        async with sem2:
            if risk_flag['hit']:
                res['skipped'].append(dict(it, why='风控熔断'))
                return
            r = await submit_one(ctx, tpl, it, xsrf, gpf)
            if r['status'] == 'ok':
                res['ok'].append(dict(it, newId=r.get('newId')))
                log('    ✓ %-16s → %s' % (it['code'], r.get('newId')))
            elif r['status'] == 'risk':
                risk_flag['hit'] = True
                res['failed'].append(dict(it, why='RGV587 风控'))
                res['notes'].append('RGV587 熔断：本批停止。冷却期不要探测，探测会重新计时')
                log('    ✗ %-16s 风控命中 → 整批熔断' % it['code'])
            else:
                name, advice = heal_lookup(r['raw'])
                it2 = dict(it, why=r['raw'][:150])
                if name:
                    it2['heal'] = name
                if advice:
                    it2['advice'] = advice
                res['failed'].append(it2)
                log('    ✗ %-16s %s%s' % (it['code'], r['raw'][:70],
                                          ('  [已知问题] ' + str(name)) if name else ''))
            await asyncio.sleep(gap)

    t = time.time()
    await asyncio.gather(*[_sub(it) for it in ready])
    res['risk'] = risk_flag['hit']
    log('[4] 提交: %d ok / %d failed / %d skipped  %.1fs'
        % (len(res['ok']), len(res['failed']), len(res['skipped']), time.time() - t))

    done = {x.get('code') for x in res['ok'] + res['failed'] + res['skipped']}
    for it in items:
        if it['code'] not in done:
            res['skipped'].append(dict(it, why=it.get('why', '缺图或 id')))
    return res


# ══════════ CLI ══════════
def _cli():
    import argparse
    from playwright.async_api import async_playwright

    ap = argparse.ArgumentParser(description='淘宝发品 HTTP 直推')
    ap.add_argument('--cat', required=True, help='类目 ID，如 201746501')
    ap.add_argument('--pool', required=True, help='品池 JSON（含 code/title/price/qty/img）')
    ap.add_argument('--limit', type=int, default=0, help='只跑前 N 个')
    ap.add_argument('--cdp', default='9222', help='CDP 端口')
    ap.add_argument('--plan', action='store_true', help='只体检不提交')
    ap.add_argument('--gap', type=float, default=1.0, help='提交间隔秒（对接人 1201 定：1s）')
    ap.add_argument('--submit-concurrency', type=int, default=1,
                    help='提交并发（实测 5 并发必被 RGV587，建议保持 1）')
    ap.add_argument('--video', action='store_true',
                    help='同步发视频（items 里带 video 字段就传）')
    ap.add_argument('--video-concurrency', type=int, default=3,
                    help='视频上传并发（uploadId 独立，可高并发）')
    ap.add_argument('--video-only', action='store_true',
                    help='只发视频不提交商品（输出 contentId 到 --out）')
    ap.add_argument('--out', default='', help='--video-only 时的结果 json 路径')
    args = ap.parse_args()

    items = json.load(open(args.pool, encoding='utf-8'))
    if args.limit:
        items = items[:args.limit]

    # ── 只用视频这一段（给已上架商品补视频，不碰发品额度）──
    if args.video_only:
        if AsyncVideoUploader is None:
            print('视频模块不可用')
            return 1

        async def _vonly():
            async with async_playwright() as pw:
                b = await pw.chromium.connect_over_cdp('http://127.0.0.1:' + args.cdp)
                ctx = b.contexts[0]
                up = AsyncVideoUploader(ctx)
                out = {}
                todo = [it for it in items if it.get('video')]
                for i, it in enumerate(todo, 1):
                    key = it.get('code') or os.path.basename(it['video'])
                    print('\n=== [%d/%d] %s ===' % (i, len(todo), key), flush=True)
                    try:
                        cid = await up.upload(it['video'], verbose=True)
                    except Exception as e:
                        print('  ✗ 异常 %s' % str(e)[:80], flush=True)
                        cid = None
                    out[key] = {'contentId': cid, 'cover': up.last_cover, 'video': it['video']}
                return out

        res_v = asyncio.run(_vonly())
        okv = sum(1 for v in res_v.values() if v['contentId'])
        print('\n视频完成：%d/%d' % (okv, len(res_v)))
        if args.out:
            json.dump(res_v, open(args.out, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
            print('写入 %s' % args.out)
        return 0 if okv == len(res_v) else 1

    async def _run():
        async with async_playwright() as pw:
            b = await pw.chromium.connect_over_cdp('http://127.0.0.1:' + args.cdp)
            ctx = b.contexts[0]
            r = await push_batch(ctx, items, args.cat, plan=args.plan,
                                 gap=args.gap, submit_concurrency=args.submit_concurrency,
                                 with_video=args.video,
                                 video_concurrency=args.video_concurrency)
            print('\n结果: ok=%d failed=%d skipped=%d risk=%s'
                  % (len(r['ok']), len(r['failed']), len(r['skipped']), r['risk']))
            for n in r['notes']:
                print('  注:', n)
            for f in r['failed'][:10]:
                print('  失败 %-16s %s%s' % (f['code'], f.get('why', '')[:70],
                                             ('  → ' + str(f.get('advice'))[:60]) if f.get('advice') else ''))

    asyncio.run(_run())


if __name__ == '__main__':
    _cli()
